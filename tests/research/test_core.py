"""撮合核心手算对数，和三样不看未来。数全是编的，不碰行情，不连网。"""
import pytest

COST = .001


@pytest.fixture
def s(monkeypatch):
    monkeypatch.syspath_prepend("ops/research")
    import screen
    return screen


def market(s, monkeypatch, price, low=None, high=None, paid=None, rank=None):
    """price 是 币×小时 的开盘价，不给高低就和开盘一样。paid 是每小时交收的 费率×标记价。"""
    np, n = s.np, price.shape[1] // s.STEP
    low, high = (price if x is None else x for x in (low, high))
    fee = np.cumsum(np.zeros_like(price) if paid is None else paid, axis=1)
    rank = np.tile(np.arange(1., len(price) + 1)[:, None], n) if rank is None else rank
    monkeypatch.setattr(s, "DATA", dict(rank=rank, o=price, h=high, l=low, f=fee, at=price[:, 1::s.STEP].copy(), paid_at=fee[:, ::s.STEP].copy(), vol=np.full((len(price), n), .01),
                                        tick=np.full((len(price), n), .01), low=s.block(low, np.minimum), high=s.block(high, np.maximum), first=np.arange(n) == 0, cost=COST))
    return np.zeros((len(price), n), int)


def test_control_warmup(s, monkeypatch):
    # 单边涨、方向恒为多。预热前没有信号，只改这部分波动率，真题和错位对照都不能变。
    np, n = s.np, len(s.YEAR) * 3
    market(s, monkeypatch, 100 * np.exp(.0002 * np.arange(n * s.STEP)[None, :]))
    d = s.DATA
    d["first"] = np.isin(np.arange(n), s.SEG // s.STEP)
    e = np.ones((1, n), np.int8)
    for start in np.flatnonzero(d["first"]): e[:, start:start+21] = 0
    strength = np.where(e, 2., np.nan)
    spins = np.arange(s.K+1) * n // (s.K+1)
    ref = s.fight(e, strength, [(0, 72)], spins)[0]
    d["vol"][e == 0] = np.nan
    np.testing.assert_array_equal(s.fight(e, strength, [(0, 72)], spins)[0], ref)
    d["vol"][:] = .01  # 正式出题有原料覆盖表，指标未算出前也不能借用那段行情。
    d.update(z=np.broadcast_to(strength, (1, 1, 2, 1, n)), cover=np.ones((1, n), bool), lack=np.zeros((1, n), bool))
    np.testing.assert_array_equal(s.play(("动量顺", 1, 0, 0, 2, 0, 0), spins)[0], ref[:, 0])


def flat(s, coins=1):
    return s.np.full((coins, len(s.HOURS)), 100.)


@pytest.mark.parametrize("way", [1, -1])
def test_one_trade_by_hand(s, monkeypatch, way):
    # 第 10 格判单，第 81 小时开盘 100 进，拿 24 小时，第 105 小时开盘 110 出。中间第 88 小时交收一次：费率 0.1%，标记价 104。
    price, paid = flat(s), s.np.zeros((1, len(s.HOURS)))
    price[:, 105:], paid[0, 88] = 110, .001 * 104
    e = market(s, monkeypatch, price, paid=paid)
    e[0, 10] = way
    out, stat, seen = (x[0, 0] for x in s.fight(e, e.astype(float), [(0, 24)], s.np.zeros(1, int)))
    net = way * .1 - way * .00104 - .001 - .0011  # 毛利，资金费（做多付、做空收），进场一边，出场一边按出场价算
    assert out.sum() == pytest.approx(net, abs=1e-12) and stat[:4].tolist() == pytest.approx([1, way * .1, net, 0], abs=1e-12)
    s.np.testing.assert_array_equal(stat[4:], s.np.bincount([3, 3, 4], minlength=out.size) * way)
    assert out[3] == pytest.approx(-.001 - way * .00104, abs=1e-12)  # 第 10 格在第 3 天：进场成本和那次资金费
    assert seen.nonzero()[0].tolist() == [3] and seen[3] == 1


@pytest.mark.parametrize("way,reach,gap,fill", [
    (1, 75.01, 100, None),  # 差一档，不碰
    (1, 75, 100, 75), (1, 70, 100, 75),  # 碰到 25% 止损价，按止损价成交，不按最低价
    (1, 60, 65, 65),  # 整根都在止损价下面，按那根开盘价，不许成交在更好的价
    (-1, 124.99, 100, None), (-1, 130, 100, 125), (-1, 140, 135, 135),
])
def test_stop_price(s, monkeypatch, way, reach, gap, fill):
    price = flat(s)
    price[0, 90] = gap
    low, high = s.np.minimum(price, 100).copy(), s.np.maximum(price, 100).copy()
    if way > 0: low[0, 90], high[0, 90] = reach, gap
    else: high[0, 90], low[0, 90] = reach, gap
    e = market(s, monkeypatch, price, low, high)
    e[0, 10] = way
    log = s.np.zeros((9, 8))
    out, stat, _ = (x[0, 0] for x in s.fight(e, e.astype(float), [(0, 24)], s.np.zeros(1, int), log=log))
    end = 100 if fill is None else fill
    assert log[0, 3:5].tolist() == [105 if fill is None else 90, end]
    assert out.sum() == pytest.approx(way * (end / 100 - 1) - COST * (1 + end / 100), abs=1e-12) == stat[2]
    assert stat[4:].sum() * s.STEP == way * (log[0, 3] - log[0, 2])


def test_last_hour_exposure(s, monkeypatch):
    e = market(s, monkeypatch, flat(s))
    e[0, -1] = 1
    log = s.np.zeros((2, 8))
    _, stat, _ = s.fight(e, e.astype(float), [(0, 24)], s.np.zeros(1, int), log=log)
    assert stat[0, 0, 4:].sum() * s.STEP == log[0, 3] - log[0, 2] == 6


def test_control_is_shifted(s, monkeypatch):
    # 对照错开 30 格：同一个信号、同一个名次，换成第 40 格那时排第一的币，账还记在信号那天。
    price, rank = flat(s, 2), s.np.tile([[1.], [2.]], len(s.HOURS) // s.STEP)
    rank[:, 30:] = [[2.], [1.]]  # 第 30 格起两个币换了名次
    price[0, 105:200], price[1, 345:] = 110, 90  # 甲在真题那段涨一成，乙在错开那段跌一成
    e = market(s, monkeypatch, price, rank=rank)
    e[0, 10] = 1
    out, stat, seen = (x[:, 0] for x in s.fight(e, e.astype(float), [(0, 24)], s.np.array([0, 30])))
    assert out.sum(1).tolist() == pytest.approx([.1 - .001 - .0011, -.1 - .001 - .0009], abs=1e-12) and stat[:, 0].tolist() == [1, 1]
    assert [x.nonzero()[0].tolist() for x in seen] == [[3], [3]]


@pytest.mark.parametrize("vol,close", [(.01, 9), (float("nan"), 25)])
def test_reversal_needs_volatility(s, monkeypatch, vol, close):
    # 第 9 小时反向。波动率缺失时原生方向为零，仍要到 3 倍持有期才平。
    e = market(s, monkeypatch, s.np.full((1, 48), 100.))
    e[0, :2], s.DATA["vol"][0, 1] = [1, -1], vol
    log = s.np.zeros((3, 8))
    s.fight(e, e.astype(float), [(2, 8)], s.np.zeros(1, int), log=log)
    assert log[0, 3] == close


def test_fight_ignores_later_data(s, monkeypatch):
    # 换掉某天以后的全部行情和信号，那天以前的逐日净收益一个数不变；以后的要变，不然等于没查。
    np, dice, day = s.np, s.np.random.default_rng(2), 350
    price = 100 * np.exp(dice.normal(0, .004, (3, len(s.HOURS))).cumsum(1) * .3)
    e = dice.integers(-1, 2, (3, price.shape[1] // s.STEP))
    def net(price, e):
        market(s, monkeypatch, price, price * .995, price * 1.005, price * 1e-5 * (np.arange(price.shape[1]) % 8 == 0))
        return s.fight(e, e.astype(float), [(0, 24), (4, 72)], np.zeros(1, int))[0][0]
    old, cut = net(price, e), day * 24 + 2  # 那天 1 点开盘是最后一个用得到的价：前一天的仓在这一刻结算，新的一段从这一刻进场
    late, turn = price.copy(), e.copy()
    late[:, cut:] *= np.exp(dice.normal(0, .05, late[:, cut:].shape))
    turn[:, day * 3:] = dice.integers(-1, 2, turn[:, day * 3:].shape)
    new = net(late, turn)
    assert old[:, :day].any(1).all() and np.array_equal(new[:, :day], old[:, :day]) and (new[:, day:] != old[:, day:]).any(1).all()


def test_today_turnover_waits_for_tomorrow(s):
    turn = s.pd.DataFrame({"AUSDT": 5., "BUSDT": 3.}, s.pd.date_range("2024-04-01", periods=24 * 5, freq="h"))
    turn.loc["2024-04-03", "BUSDT"] = 1000.
    rank = s.ranks(turn)["BUSDT"]
    assert (rank["2024-04-02":"2024-04-03"] == 2).all() and (rank["2024-04-04":] == 1).all() and rank[:"2024-04-01"].isna().all()


def test_control_owns_target_coin(s, monkeypatch):
    """错开 12 格后，先来的信号持有甲，换名次后只能借另一空位，不能再开甲。先来的是第二行。"""
    np = s.np
    rank = np.tile([[2.], [1.]], 36)
    rank[:, 15:] = [[1.], [2.]]
    price = np.full((2, 36 * s.STEP), 100.)
    price[1, 17 * s.STEP + 1:] = 110
    e = market(s, monkeypatch, price, rank=rank)
    e[1, 0] = e[0, 3] = 1
    _, stat, seen = s.fight(e, e.astype(float), [(0, 72)], np.array([0, 12]))
    assert stat[:, 0, 0].tolist() == [2, 2] and seen[1, 0, :2].tolist() == [1, 1]
    np.testing.assert_allclose(stat[:, 0, 1], [0., .1])


def test_pair_skips_only_full_band(s, monkeypatch):
    """对照一在同档撞仓，对照二没有。只扣第一份真题的第二笔，不动原题和第二份。"""
    np = s.np
    rank = np.tile([[2.], [1.]], 36)
    rank[:, 3:12] = rank[:, 27:] = [[1.], [2.]]
    price = np.full((2, 36 * s.STEP), 100.)
    price[0, 6 * s.STEP + 1:] = 110.
    e = market(s, monkeypatch, price, rank=rank)
    e[1, 0] = e[0, 3] = 1
    paired = np.empty((3, len(s.YEAR)))
    out, stat, _ = s.fight(e, e.astype(float), [(0, 72)], np.array([0, 12, 24]), band=(1, 1), paired=paired)
    assert stat[:, 0, 0].tolist() == [2, 1, 2] and stat[:, 0, 3].tolist() == [0, 1, 0]
    assert out[0].sum() == pytest.approx(.1 - 4.1 * COST)
    assert paired[1].sum() == pytest.approx(-2 * COST)
    assert not paired[0].any() and not paired[2].any()


def test_control_stops_with_feed(s, monkeypatch):
    """67 天后断料。只改 69 天以后的行情，不能影响真题和 199 份对照，已开仓仍按时走完。"""
    np, n = s.np, len(s.HOURS) // s.STEP
    price = 100 * np.exp(np.random.default_rng(38).normal(.0006, .002, (8, n * s.STEP)).cumsum(1))
    def go():
        e = market(s, monkeypatch, price)
        e[:, 21:67 * 3] = 1
        return s.fight(e, np.where(e, 2., np.nan), [(0, 24)], np.arange(s.K + 1) * n // (s.K + 1))
    before = go()
    price[:, 69 * 24:] = price[:, 69 * 24 - 1:69 * 24]
    for a, b in zip(before, go()):
        np.testing.assert_array_equal(a, b)


def test_control_preserves_nonevents(s, monkeypatch):
    """有料、无事件的格可作对照，断料的格不能入选，已有仓照常离场。"""
    np, n = s.np, 60
    price = np.full((1, n * s.STEP), 100.)
    price[:, 31 * s.STEP + 1:] = 110
    market(s, monkeypatch, price)
    z = np.full((1, 1, 2, 1, n), np.nan)
    z[0, 0, 0, 0, 0] = 0.  # 起点已经预热完，没有进场事件
    z[0, 0, 0, 0, 4] = 2.
    s.DATA.update(z=z, cover=(np.arange(n) < 30)[None], lack=np.zeros((1, n), bool))
    # 有料 30 格，错 48/60 即 24 格，进在第 28 格，定时在第 31 格出。
    _, stat, _ = s.play(("动量顺", 1, 0, 0, 1, 0, 0), np.array([0, 48]))
    np.testing.assert_allclose(stat[:, 1], [0., .1])


def test_control_lagged_signal(s, monkeypatch):
    """每周一次原料，96 小时后信号有效。不能因为这时没有新原料，让对照一笔也不开。"""
    np, n = s.np, 210
    market(s, monkeypatch, np.full((1, n * s.STEP), 100.))
    z = np.full((1, 1, 2, 1, n), np.nan)
    z[0, 0, 0, 0, 12::21] = 2.
    s.DATA.update(z=z, cover=(np.arange(n) % 21 == 0)[None], lack=np.zeros((1, n), bool))
    _, stat, _ = s.play(("动量顺", 1, 0, 0, 1, 0, 0), np.arange(s.K + 1) * n // (s.K + 1))
    np.testing.assert_array_equal(stat[:, 0], 10)


@pytest.mark.parametrize("a,b,second,spin,jump,count", [
    (1, 6, 6, 8, 14, 1),    # 第 0、6 格进场，行情落在 12、13，不能吃两回同一跳。
    (20, 30, 19, 9, 7, 1),  # 行情落在 6、5，绕回去的一笔拿满会撞上先来的仓。
    (20, 30, 15, 9, 7, 2),  # 行情落在 6、1，绕回去的一笔已经平了。
])
def test_control_market_time(s, monkeypatch, a, b, second, spin, jump, count):
    np = s.np
    price, cover = np.full((1, 30 * s.STEP), 100.), np.ones(30, bool)
    price[:, jump * s.STEP + 1:], cover[a:b] = 110, False
    e = market(s, monkeypatch, price)
    e[0, [0, second]] = 1
    out, stat, seen = s.fight(e, np.where(e, 2., np.nan), [(0, 24)], np.array([0, spin]), cover=cover)
    assert stat[:, 0, 0].tolist() == [2, count] and seen[1].sum() == count
    np.testing.assert_allclose(stat[1, 0, 1], .1)
    np.testing.assert_allclose(out[1].sum(), stat[1, 0, 2])


def test_wrap_does_not_pick_by_stop(s, monkeypatch):
    """行情落在第 6、3 格，两笔都想用第 6 格。第 5 格是否触发止损不能改写第 3 格的开仓。"""
    np = s.np
    price = np.full((1, 30 * s.STEP), 100.)
    for low in (100., 74.):
        bottom = price.copy()
        bottom[0, 5 * s.STEP + 2] = low
        e = market(s, monkeypatch, price, low=bottom)
        e[0, [0, 17]] = 1
        _, stat, _ = s.fight(e, np.where(e, 2., np.nan), [(0, 24)], np.array([0, 9]), cover=np.arange(30) < 20)
        assert stat[:, 0, 0].tolist() == [2, 1]


def test_control_lagged_nonevent(s, monkeypatch):
    """原料都在决策格之间，滞后到第 34、55 格才有强度。第二个没到进场线，仍作对照。"""
    np, n = s.np, 90
    price = np.full((1, n * s.STEP), 100.)
    price[:, 56 * s.STEP + 1:] = 110
    market(s, monkeypatch, price)
    z = np.full((1, 1, 2, 1, n), np.nan)
    z[0, 0, 0, 0, [34, 55]] = [2., 0.]
    s.DATA.update(z=z, cover=np.zeros((1, n), bool), lack=np.zeros((1, n), bool))
    def gross():
        return s.play(("动量顺", 1, 0, 0, 1, 0, 0), np.array([0, 17]))[1][:, 1]
    np.testing.assert_allclose(gross(), [0., .1])
    s.DATA["lack"][0, 55] = True  # 依赖的数据缺报，不能把这一格补进来。
    np.testing.assert_allclose(gross(), [0., 0.])


@pytest.mark.parametrize("n,cut,spin", [(20, 0, 6), (30, 18, 9), (30, 6, 9)])
def test_control_reservation_ends_at_segment(s, monkeypatch, n, cut, spin):
    """第 0、17 格分别落到行情第 6、3 格。样本、信号段或行情段先结束，两笔就碰不到。"""
    np = s.np
    e = market(s, monkeypatch, np.full((1, n * s.STEP), 100.))
    e[0, [0, 17]] = 1
    s.DATA["first"][cut] = True
    cover = np.arange(n) < 20
    _, stat, _ = s.fight(e, np.where(cover, e, np.nan), [(0, 24)], np.array([0, spin]), cover=cover)
    assert stat[:, 0, 0].tolist() == [2, 2]


@pytest.mark.parametrize("case", ["无合约", "复牌", "上市"])
def test_control_first_observation(s, monkeypatch, tmp_path, case):
    """中间一段全空，末段才恢复。空值比较出的零，不能让没有原料的时段也参与错位。"""
    np, n = s.np, 36 * 3 * s.STEP
    price = np.ones((n, 9)) * 100
    price[-10 * s.STEP:] = 110
    raw = np.ones_like(price)
    raw[36 * s.STEP:96 * s.STEP] = np.nan
    raw[96 * s.STEP:, :2] = 2
    price[:, 8], raw[:, 8] = np.nan, 1.  # 第九个币没有合约行情，它独有的原料不能让其余八币开仓。
    volume, rank = price.copy(), np.tile([*range(1, 9), np.nan], (n, 1))
    if case == "复牌":  # 480 小时只有补出来的收盘价，482 小时复牌不能让 480 小时的原料变得可用。
        price[479:483, 8], volume[479:483, 8] = 100., [1., 0., 0., 1.]
        raw[:, 8], raw[480, 8] = np.nan, 1.
    if case == "上市":  # 191 小时最后报数，192 上市，216 入池。到 263 小时仍在 72 小时内。
        price[192:288, 8], volume[192:288, 8], rank[216:288, 8] = 100., 1., 9.
        raw[192:, 8] = np.nan
    grid = dict(coins=list("ABCDEFGHI"), rank=rank, mark_open=price, 甲=raw, v=volume,
                f=np.zeros_like(price), **dict.fromkeys("ohlcp", price))
    monkeypatch.setattr(s.cf, "ProcessPoolExecutor", s.cf.ThreadPoolExecutor)
    for k, v in dict(HOURS=s.HOURS[:n], SEG=np.arange(3) * 36 * s.STEP, KEYS="甲", WORKERS=1, DATA={},
                     SIG={"动量": ("合成", 0, lambda p, n: p.甲.gt(1).astype(float) * 2 - 1)},
                     letters=lambda _: {"甲"}, panel=lambda _: grid).items():
        monkeypatch.setattr(s, k, v)
    s.press(tmp_path, tmp_path)
    s.load(tmp_path, COST)
    if case == "上市":
        assert s.DATA["lack"][0, 27:33].all() and not s.DATA["lack"][0, 33]
    spins = np.arange(s.K + 1) * (n // s.STEP) // (s.K + 1)
    # 中段没料，末段头 24 格还没来料。空值变成 -1 也不能让真题或对照开空。
    _, _, seen = s.play(("动量顺", 5, 0, 0, 1, 0, 2), spins)
    assert seen[0, :12].any() and not seen[:, 12:32].any()
    def go():
        return s.play(("动量顺", 0, 0, 0, 1, 0, 1), spins)
    before = go()
    s.DATA["z"] = s.DATA["z"].copy()
    s.DATA["z"][..., 36:96] = np.nan
    assert before[1][0, 0] > 0
    for x, y in zip(before, go()):
        np.testing.assert_array_equal(x, y)


def test_feed_gap_expires(s):
    """末根以前只有一份原料。它刚滑出实盘可见范围时，整段回测也不能用。"""
    x = s.pd.DataFrame({"甲": [1.] + [s.np.nan] * s.WARM})
    def gaps(data):
        return s.recent_gap(data, data.notna(), data.notna(), s.WARM)[0]
    gap = gaps(x)
    assert not gap[-2] and gap[-1] and gap[-1] == gaps(x.iloc[1:])[-1]


def test_feed_owns_warm(s, monkeypatch, tmp_path):
    """料里的 WARM 是公式参数，不能被生成策略的取数窗口覆盖。"""
    import runpy
    for key in ("KIND", "KEYS", "TEXT", "OWN", "SIG", "NAMES", "PARTS", "LINES"):
        monkeypatch.setattr(s, key, getattr(s, key))
    s.wear("合成.py", """字 = "甲"
WARM = 24
def 取数(*args): pass
def 实盘(*args): pass
SIG = {"均值": ("合成", 0, lambda p, n: p.甲.rolling(WARM).mean())}
""")
    spec = ("均值顺", 1, 0, 0, 1, 0, 1)
    s.write(tmp_path, spec)
    made = runpy.run_path(str(tmp_path / (s.name(spec) + ".py")))
    p = s.types.SimpleNamespace(甲=s.pd.DataFrame({"A": range(1, 25)}))
    assert made["SIG"]["均值"][2](p, 24).iat[-1, 0] == s.SIG["均值"][2](p, 24).iat[-1, 0] == 12.5


@pytest.mark.parametrize("reported", [True, False])
def test_zero_volume_still_ranked(s, monkeypatch, tmp_path, reported):
    """零量币仍参与截面排名，缺报会把另一币从 0.25 抬到 0.3125，不能据此开多。"""
    from test_screen import STATE, live
    for key in STATE:
        monkeypatch.setattr(s, key, getattr(s, key))
    s.wear("合成.py", """字 = "甲"
def 取数(*args): pass
def 实盘(*args): pass
SIG = {"截面数": ("合成", 0, lambda p, n: p.甲.gt(1).astype(float) * 2 - 1)}
""")
    dates = s.pd.date_range("2020-01-01", periods=241, freq="h", tz="UTC")
    pairs = list("ABCDEFGH")
    bars = {q: s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.)) for q in pairs}
    bars["D"].loc[240, "volume"] = 0.
    bot = live(s, tmp_path, pairs, bars, ("截面数顺", 0, 2, 0, 1, 0, 0))
    bot.extra["合成"] = {q: {int(t.timestamp() * 1000): {"甲": 2. if q <= "D" else 1.} for t in dates
                         if q != "D" or reported and t != dates[-1]} for q in pairs}
    frame = bot.board(0)["A"]
    if reported: assert frame.score.iat[-2] == .25
    assert frame.score.iat[-1] == .3125 and frame.way.iat[-1] == (0 if reported else 1)
    assert not bot.populate_entry_trend(frame, {})["enter_long"].iat[-1]
    bot.dp.get_analyzed_dataframe = lambda *_: (frame, None)
    note, now = {}, dates[-1] + s.pd.Timedelta("1h")
    trade = s.types.SimpleNamespace(is_short=True, open_rate=1., date_entry_fill_utc=now - s.pd.Timedelta("8h"),
                                    get_custom_data=lambda k, d=None: note.get(k, d), set_custom_data=note.__setitem__)
    assert bot.custom_exit("A", trade, now, 1., 0.) == "反向信号"


def test_gap_reversal_exit(s, monkeypatch):
    """断报时仍按反向信号平空，不能反手开多。"""
    np, log = s.np, s.np.zeros((2, 8))
    market(s, monkeypatch, np.full((1, 48), 100.))
    z = np.zeros((1, 1, 2, 1, 6))
    z[0, 0, 0, 0, :2] = [-2., 2.]
    s.DATA.update(z=z, lack=np.arange(6)[None, :] == 1)
    _, stats, _ = s.play(("动量顺", 1, 2, 0, 1, 0, 0), np.array([0]), log)
    assert stats[0, 0] == 1 and log[0, 2:4].tolist() == [1, 9]


def test_gap_without_candle(s, monkeypatch, tmp_path):
    """九币中一个在零点同时缺 K 线和原料，中午复牌与否不能改变另一个币凌晨的入场。"""
    from freqtrade.enums import RunMode
    from test_screen import STATE, live
    for key in STATE:
        monkeypatch.setattr(s, key, getattr(s, key))
    s.wear("合成.py", """字 = "甲"
def 取数(*args): pass
def 实盘(*args): pass
SIG = {"截面数": ("合成", 0, lambda p, n: p.甲)}
""")
    pairs = list("ABCDEFGHI")
    dates = s.pd.date_range("2020-01-01", periods=264, freq="h", tz="UTC")
    turn = s.pd.DataFrame(1., dates, pairs)
    raw = s.pd.DataFrame({q: 9. - i for i, q in enumerate(pairs)}, dates)
    raw.iloc[240:, -1] = s.np.nan
    for end in (264, 252):
        turn.iloc[240:, -1] = 1.
        turn.iloc[240:end, -1] = s.np.nan
        bars = {q: s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=turn[q])).dropna() for q in pairs}
        bot = live(s, tmp_path, pairs, bars, ("截面数顺", 0, 0, 0, 0, 0, 1))
        bot.extra["合成"] = {q: {int(t.timestamp() * 1000): {"甲": x} for t, x in raw[q].dropna().items()} for q in pairs}
        frame = bot.board(0)["A"]
        assert frame.score.iat[30] == .4375 and frame.way.iat[30] == 1
        assert not s.recent_gap(raw, s.ranks(turn) <= s.TOP, turn > 0, s.WARM)[0][240]
    # 原生回测会把中间缺的 K 线补成零量，仍须区分确有零量 K 线的币。
    (tmp_path / "futures").mkdir()
    # 独验归档可能留着这一小时的时间，但缺成交量，同样不算有线。
    for q in pairs:
        bars["A"].assign(volume=turn[q].values).to_feather(tmp_path / f"futures/{q}-1h-futures.feather")
    bars["I"] = bars["A"].assign(volume=turn.I.fillna(0).values)
    raw.rename_axis("date").reset_index().to_feather(tmp_path / "甲.feather")
    bot.config.update(runmode=RunMode.BACKTEST, datadir=tmp_path)
    assert bot.board(1)["A"].way.iat[30] == 1


def test_feed_helper_not_local(s, monkeypatch, tmp_path):
    """recent_gap 的局部变量 present 和第二个信号的函数同名，不能让第一个信号多依赖一列。"""
    from test_screen import STATE
    for key in STATE:
        monkeypatch.setattr(s, key, getattr(s, key))
    s.wear("合成.py", """字 = "甲乙"
def 取数(*args): pass
def 实盘(*args): pass
def present(p): return p.乙
BASE = "首"
def read(SIG): return SIG[BASE]
def mixed(p):
    return (lambda SIG: SIG["首"])({"首": p.乙}) + (lambda BASE: SIG[BASE][2](p, 1))("次") + SIG["次"][2](p, 1) + len(BASE)
SIG = {"首": ("合成", 0, lambda p, n: p.甲),
       "次": ("合成", 0, lambda p, n: present(p)),
       "合": ("合成", 0, lambda p, n: SIG["首"][2](p, n) + present(p)),
       "间": ("合成", 0, lambda p, n: SIG[BASE][2](p, n) + p.乙),
       "局": ("合成", 0, lambda p, n: read({"首": p.乙})),
       "嵌": ("合成", 0, lambda p, n: mixed(p)),
       "推": ("合成", 0, lambda p, n: sum([SIG for SIG in [p.乙]] + [SIG["首"][2](p, k) for k in [n]]))}
""")
    assert [s.letters([name]) & set(s.KEYS) for name in "首次合"] == [{"甲"}, {"乙"}, {"甲", "乙"}]
    import runpy
    for name in "间推":
        spec = (name + "顺", 1, 0, 0, 1, 0, 1)
        s.write(tmp_path, spec)
        made = runpy.run_path(str(tmp_path / (s.name(spec) + ".py")))
        p = s.types.SimpleNamespace(甲=1, 乙=2)
        assert s.SIG[name][2](p, 0) == made["SIG"][name][2](p, 0) == 3
        assert s.letters([name]) & set(s.KEYS) == {"甲", "乙"}
    assert [s.letters([name]) & set(s.KEYS) for name in "局嵌"] == [{"乙"}, {"乙"}]


def test_forward_registry(s, monkeypatch):
    """把全局 SIG 整张交给辅助函数会漏掉间接依赖，接料时就应指出。"""
    from test_screen import STATE
    for key in STATE:
        monkeypatch.setattr(s, key, getattr(s, key))
    with pytest.raises(ValueError, match="SIG"):
        s.wear("合成.py", """字 = "甲乙"
def 取数(*args): pass
def 实盘(*args): pass
def read(SIG, p, n): return SIG["首"][2](p, n)
SIG = {"首": ("合成", 0, lambda p, n: p.甲),
       "转": ("合成", 0, lambda p, n: read(SIG, p, n) + p.乙)}
""")


@pytest.mark.parametrize("future", [False, True])
def test_check_empty_pool(s, monkeypatch, future):
    """两个抽查点都落在全场缺 K 的一小时，退到上一根有名次的再查，仍能识别偷看。"""
    np, hours = s.np, s.HOURS[:240]
    price = np.ones((len(hours), 2))
    price[225:] *= 2
    volume = price.copy()
    volume[224] = np.nan
    rank = s.ranks(s.pd.DataFrame(volume * price, hours, ["A", "B"])).values
    grid = dict(coins=["A", "B"], rank=rank, candle=np.isfinite(volume), v=np.nan_to_num(volume), **dict.fromkeys("ohlcfp", price))
    make = lambda p, n: p.c.shift(-1) if future else p.c
    for k, v in dict(HOURS=hours, SEG=np.array([0]), WARM=192, KEYS="", SIG={"试": ("合成", 0, make)}, panel=lambda _: grid).items():
        monkeypatch.setattr(s, k, v)
    with pytest.raises(SystemExit) as done:
        s.check(None, ["试"])
    assert done.value.code == future
    grid["rank"] = np.full_like(rank, np.nan)
    with pytest.raises(ValueError, match="没有可比"):
        s.check(None, ["试"])

    # 第一段只有行情无信号。第二段的在池币在两个既定抽查点之后才恢复，仍要查它。
    monkeypatch.setattr(s, "HOURS", s.HOURS.append(hours + s.pd.Timedelta("60D")))
    monkeypatch.setattr(s, "SEG", np.array([0, 240]))
    monkeypatch.setattr(s, "WARM", 222)  # 两段都留够幅度归一需要的 168 根有效观测
    monkeypatch.setattr(s, "KEYS", "甲")
    grid.update({k: np.tile(grid[k], (2, 1)) for k in (*s.FEED, "candle")})
    grid["甲"] = np.vstack([np.full_like(price, np.nan), price])
    grid["rank"] = np.tile(rank, (2, 1))
    grid["rank"][240 + 221:240 + 225] = np.nan
    grid["candle"][240 + 221:240 + 225] = False
    s.SIG["试"] = ("合成", 0, lambda p, n: p.甲.shift(-1) if future else p.甲)
    with pytest.raises(SystemExit) as done:
        s.check(None, ["试"])
    assert done.value.code == future


@pytest.mark.parametrize("missing", [False, True])
@pytest.mark.parametrize("cached", [False, True])
def test_hourly_live(s, monkeypatch, tmp_path, missing, cached):
    """零点真零量才算八币齐，08:00 才开；断档后复牌，原生补出的同形零量不算。"""
    from freqtrade.enums import CandleType
    from freqtrade.exchange import Exchange
    from test_screen import STATE, live
    for key in STATE: monkeypatch.setattr(s, key, getattr(s, key))
    s.wear("合成.py", """字 = "甲"
def 取数(*args): pass
def 实盘(*args): pass
SIG = {"滞后": ("合成", 0, lambda p, n: p.甲.where(p.pool).shift(8))}
""")
    class Feed(Exchange):
        def __init__(self):
            self._klines, self._pairs_last_poll_time, self._pairs_last_refresh_time = {}, {}, {}
            self._config, self._startup_candle_count, self._exchange_ws = {"candle_type_def": CandleType.FUTURES}, 0, None
        def ohlcv_candle_limit(self, *_): return 500
    pairs, bars = list("ABCDEFGH"), {}
    bot = live(s, tmp_path, pairs, bars, ("滞后顺", 0, 0, 0, 0, 0, 0))
    ex = bot.dp._exchange = Feed()
    bot.bot_start()
    clock = [int(t.timestamp() * 1000) for t in s.pd.date_range("2020-01-01", periods=250, freq="h", tz="UTC")]
    bot.extra["合成"] = {q: {t: {"甲": 8. - i} for t in clock} for i, q in enumerate(pairs)}
    for q in pairs:
        ticks = [[t, 1., 1., 1., 1., float(q != "H" or i != 240)] for i, t in enumerate(clock) if not (q == "H" and missing and i == 240)]
        for part in ([ticks[:244], ticks[243:]] if cached else [ticks]):
            bars[q] = ex._process_ohlcv_df(q, "1h", CandleType.FUTURES, part, True, True, part[-1][0] + 10000)
    bot.asked = clock[-2]
    bot.bot_loop_start(None)
    frame = bot.board(0)["A"]
    assert frame.date.iat[-1].hour == 8 and bot.populate_entry_trend(frame, {})["enter_long"].iat[-1] == int(not missing)
    # 补回零点，但末根仍是 08:00；同一批再来一次不重算。
    for changed in (missing, False):
        bars["H"] = ex._process_ohlcv_df("H", "1h", CandleType.FUTURES, [[clock[240], 1., 1., 1., 1., 0.], ticks[-1]], True, True, clock[-1] + 10000)
        bot.bot_loop_start(None)
        assert bot.process_only_new_candles != changed and (bot.board(0)["A"] is not frame) == changed
        frame = bot.board(0)["A"]
        assert bot.populate_entry_trend(frame, {})["enter_long"].iat[-1] == 1


def test_outside_pool_not_present(s):
    """第 21 币以后才入池，它独有的报数不能证明今天有料，也不能使次日池内币断报率变高。"""
    rank = s.pd.DataFrame([list(range(1, 22))] * 3, s.pd.date_range("2020-04-01", periods=3))
    raw = rank * s.np.nan
    raw.iloc[[0, 2], 0], raw.iloc[1, -1] = 1., 1.
    gap, present = s.recent_gap(raw.iloc[1:2], rank.iloc[1:2] <= 20, rank.iloc[1:2] > 0, s.WARM)
    assert gap[0] and not present[0]
    assert s.basis(dict(c=rank, v=rank, h=rank, l=rank, 甲=raw), rank).甲.iloc[2, 0] == 1.


@pytest.mark.parametrize("case", ["held", "cold", "tie"])
def test_control_borrow(s, monkeypatch, case):
    """错到第 23、26 格，甲先占乙，乙再借甲。第 27 格乙仍持有借仓。"""
    np = s.np
    price = np.full((3, 60 * s.STEP), 100.)
    price[2 if case == "tie" else 0:, 28 * s.STEP + 1:] = 110
    e = market(s, monkeypatch, price)
    e[0, 0] = e[1, 3] = 1
    rank = s.DATA["rank"]
    rank[:, 3:] = [[2], [1], [3]]
    if case == "held": e[1, 15] = 1
    if case == "cold":
        rank[:, 24:] = [[3], [1], [2]]
        s.DATA["vol"][2, :27] = np.nan
    if case == "tie": rank[:, 3:6] = rank[:, 24:] = [[1.5], [1.5], [3]]
    cover = np.ones(60, bool)
    cover[4:15] = False
    _, stat, _ = s.fight(e, np.where(e, 2., np.nan), [(0, 72)], np.array([0, 14]), cover=cover)
    np.testing.assert_allclose(stat[:, 0, :2], [[e.sum(), 0.], [2, 0. if case == "tie" else .2]])


def test_control_no_room(s, monkeypatch):
    """前五都已持仓，第六币刚入前五，同档无空位只跳过该笔，不叠仓、不跨档，保留两组笔数。"""
    np = s.np
    rank = np.tile(np.arange(1., 7.)[:, None], 36)
    rank[:, 3:] = np.roll(rank[:, 3:], -1, axis=0)
    e = market(s, monkeypatch, np.full((6, 36 * s.STEP), 100.), rank=rank)
    e[:5, 0], e[5, 3] = 1, 1
    s.DATA.update(z=np.broadcast_to(2. * e, (1, 1, 2, *e.shape)), lack=np.zeros((1, 36), bool))
    _, actual, seen = s.play(("动量顺", 1, 0, 0, 2, 1, 1), np.array([0, 12]))
    np.testing.assert_array_equal(actual[:, [0, 3]], [[6, 0], [5, 1]])
    np.testing.assert_array_equal(seen.sum(axis=1), [6, 5])


def test_control_turnover_only(s, monkeypatch):
    """12 币价格全同，轮流做多。只改每日成交额排名，不能让错位对照暴露缩水。"""
    np, n = s.np, len(s.YEAR) * 3
    rng = np.random.default_rng(451)
    price = np.tile(100 * np.exp(rng.normal(.00035, .0006, n * s.STEP).cumsum()), (12, 1))
    rank = np.tile(np.arange(1., 13.)[:, None], n)
    e = market(s, monkeypatch, price, rank=rank)
    e[:] = np.arange(12)[:, None] % 4 == np.arange(n) % 4
    s.DATA["first"][s.SEG // s.STEP] = True
    for start in s.SEG // s.STEP: e[:, start:start + 24] = 0
    spin = np.arange(0, s.K + 1, 10) * n // (s.K + 1)  # 留真题和原序列中每第 10 份对照。
    def go():
        out, stat, _ = s.fight(e, np.where(e, e, np.nan), [(0, 24)], spin)
        return out[:, 0], stat[:, 0, 0]
    original, count = go()
    rank[:] = rng.random((12, n // 3)).argsort(0).repeat(3, axis=1) + 1.
    changed, actual = go()
    np.testing.assert_array_equal(actual, count)
    np.testing.assert_allclose(original, changed)


def test_flat_cost_unchanged(s, monkeypatch):
    """每边成本全一样时，写成一个数和写成 币×格 逐日逐份一样，也和分档以前（0115d15）算的一样。对照撞仓的那几份也比。"""
    np, dice = s.np, s.np.random.default_rng(16)
    price = 100 * np.exp(dice.normal(0, .02, (3, 90 * 24)).cumsum(1))
    e, spin, days = dice.choice([-1, 0, 1], (3, 270), p=[.1, .2, .7]), np.array([0, 50, 131]), len(s.YEAR)
    rank = dice.random((3, 90)).argsort(0).repeat(3, axis=1) + 1.
    def go(cost):
        market(s, monkeypatch, price, price * .97, price * 1.03, price * 1e-5 * (np.arange(price.shape[1]) % 8 == 0), rank)
        s.DATA["cost"], paired = cost, np.empty((3, days))
        out, stat, _ = s.fight(e, e.astype(float), [(0, 72)], spin, paired=paired)
        return out[:, 0], stat[:, 0], paired
    one, table = go(.0016), go(np.full(e.shape, .0016))
    for a, b in zip(one, table): np.testing.assert_array_equal(a, b)
    out, stat, paired = one
    np.testing.assert_allclose(np.c_[out @ np.c_[np.ones(days), np.arange(days)], stat[:, :3], paired.sum(1)], [[-1.54727436313, -25.6079450644, 87, -1.26487942423, -1.54727436313, 0],
            [-0.834647615215, -58.4135497869, 87, -0.554056778735, -0.834647615215, -1.54727436313],
            [-1.58752916925, -118.518604894, 87, -1.3081278677, -1.58752916925, 0]], rtol=1e-9)


def test_cost_follows_signal(s, monkeypatch):
    """进出两边都按信号那个币、信号那一刻的档。拿着的时候换档不算，对照错到别的时刻、别的币也不改，不然便宜的时候信号多就成了本事。"""
    np = s.np
    rank = np.tile([[1.], [2.]], len(s.HOURS) // s.STEP)
    rank[:, 30:] = rank[::-1, 30:]
    e = market(s, monkeypatch, flat(s, 2), rank=rank)
    e[0, 10] = 1
    s.DATA["cost"] = np.full(e.shape, .0016)
    s.DATA["cost"][0, 10] = .0009
    out = s.fight(e, e.astype(float), [(0, 24)], np.array([0, 30]))[0]
    np.testing.assert_allclose(out[:, 0].sum(1), -.0018)


def test_thick_line(s):
    """此前三十个整天日均满 1 亿才算大币。当天的量不算，上市不满三十天按缺的日子算零。"""
    hours = s.pd.date_range("2021-01-01", periods=32 * 24, freq="h")
    turn = s.pd.DataFrame(s.BIG / 24, hours, ["够", "差一点", "新上", "拉过盘"])
    turn.loc[turn.index[:24], "差一点"] *= .999
    turn.loc[turn.index[:24], "新上"] = s.np.nan
    turn.loc[turn.index[30 * 24:31 * 24], "差一点"] *= 9
    turn.loc[turn.index[:3 * 24], "拉过盘"] *= 20
    turn.loc[turn.index[3 * 24:], "拉过盘"] *= .5
    big = s.thick(turn * (1 + 1e-12))
    assert not big.iloc[:30 * 24, :3].any(axis=None) and (big[30 * 24:31 * 24] == [True, False, False, False]).all(axis=None) and (big[31 * 24:] == [True, True, True, False]).all(axis=None)


@pytest.fixture
def questions(s, monkeypatch, tmp_path):
    """只编数据列和打分结果。目录锁、同题识别、功效、结论和两份回执都走正式入口。"""
    import 跑满 as full
    monkeypatch.setattr(full, "__file__", str(tmp_path / "跑满.py"))
    (tmp_path / "登记.json").write_text('{"开发": {}, "独验登记": {}}')
    for key in ("KIND", "OWN", "KEYS", "TEXT", "SIG", "NAMES", "PARTS", "LINES"): monkeypatch.setattr(s, key, getattr(s, key))
    monkeypatch.setattr(s, "load", lambda *_: None)
    picks = tmp_path / "挑.txt"

    def run(kind, plan, *, score=2.5, t=3., span=1187, events=230, root=tmp_path, cost=9, cols=(1, 2), data="甲", formulas=None, stamp=None, sample=None):
        label, reason = plan[kind]
        if formulas:
            signals = ", ".join(f"{name!r}: ('示例', 1, lambda p,n: {expr})" for name, expr in formulas.items())
            s.wear(kind + ".py", f"""字="甲乙"
源="example.test"
理={reason!r}
题={label!r}
同批={plan!r}
def 实盘(*a): pass
def 取数(*a): pass
SIG={{{signals}}}
""")
        else:
            monkeypatch.setattr(s, "letters", lambda _: {data})
            s.OWN = s.types.SimpleNamespace(题=label, 理=reason, 源="example.test", 同批=plan, SIG={label.split("_")[0][:-1]: None})
            s.KIND, s.KEYS = kind, "甲乙"
        vars(s.OWN).update(谁付钱="到期交割方，合同义务", 为何还付="合约每季照样到期", 原始凭据="https://example.test/a", 当时可见="事前公告",
                           独立日数=events, 按量成交="买一可成交2手")
        if sample:
            s.OWN.新市场 = sample
            s.OWN.独立日数 = span
        home = root / kind / f"每边{cost}"
        home.mkdir(parents=True, exist_ok=True)
        (home.parent / "signal.txt").write_text(stamp or kind)
        s.np.savez(home.parent / "料.npz", 甲=[cols[0]], 乙=[cols[1]])
        monkeypatch.setattr(s, "shelter", lambda _: (cost / 10000, home))
        monkeypatch.setattr(s, "span", lambda _: span)
        def mark(_):
            if score is None: pytest.fail("样本不足仍然看了成绩")
            return score, t, s.np.full(20, 100), 40
        monkeypatch.setattr(full, "mark", mark)
        full.exam(root, picks)
        return s.receipt(home / "考过.txt")
    return run


BATCH = {"交付": ("补货顺_1_0_0_1_0_0", "到期交货方缺货"),
         "赎回": ("卖压逆_2_2_0_1_0_2", "赎回方必须卖出")}


def test_whole_batch_before_first_score(questions, tmp_path):
    # 一起登记的两题，第一题也要到 2.6438。先到的对照分数不够，后到的净 t 不够。
    from statistics import NormalDist
    first = questions("交付", BATCH)
    second = questions("赎回", BATCH, score=3., t=2.5, root=tmp_path / "换目录", cost=16)
    for row in (first, second):
        assert row["结论"] == "进池" and row["题数"] == 2
        assert 1 - NormalDist().cdf(row["及格线"]) == pytest.approx((1 - NormalDist().cdf(2.4)) / 2)
    with pytest.raises(SystemExit, match="考过"): questions("交付", BATCH, cost=16)


def test_batch_power_before_marks(questions):
    short = questions("交付", BATCH, span=728, score=None)
    assert short["结论"] == "没看清" and short["再开"] == 729
    assert questions("赎回", BATCH, span=729, score=3.)["结论"] == "能送"


def test_calendar_days_and_event_days_stay_apart(questions):
    # 有数日历天 761、事件日 177。头一题放行。同一份数据的第二题及格线收紧，761 天只认得出两成，不许看成绩。
    first = questions("交付", {"交付": BATCH["交付"]}, span=761, events=177, score=0.)
    assert first["开考"] and first["结论"] == "停" and first["认得出"] == pytest.approx(.4075, abs=1e-4)
    second = questions("赎回", {"赎回": BATCH["赎回"]}, span=761, events=177, score=None)
    assert not second["开考"] and second["题数"] == 2 and second["认得出"] < .3 and second["再开"] == 992
    # 事件日再多，也补不了日历天。
    third = questions("清算", {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}, span=570, events=570, cols=(5, 6), score=None)
    assert not third["开考"] and third["题数"] == 1 and third["再开"] == 571


def test_extra_questions_after_stop(questions, tmp_path):
    import json
    # 原题已停。同一回执在台账、原目录和挑.txt 中只算一次。新题只用上一题的一列。
    before = questions("交付", {"交付": BATCH["交付"]}, score=0.)
    assert before["结论"] == "停"
    book = tmp_path / "登记.json"
    book.write_text(json.dumps({"开发": {"交付": before}, "独验登记": {}}))
    later = questions("赎回", {"赎回": BATCH["赎回"]}, cols=(1, 3), score=3.)
    assert later["题数"] == 2 and later["结论"] == "能送"
    assert later["及格线"] == pytest.approx(2.99632927665)
    last = questions("清算", {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}, span=1162, score=None)
    assert last["题数"] == 3 and last["再开"] == 1163
    assert json.loads(book.read_text())["开发"]["交付"] == before


@pytest.mark.parametrize("change", [
    ("新名顺_1_0_0_1_0_0", "说明另写"), ("新名顺_1_0_2_2_1_0", "只换了回看、持有和币池"),
    ("卖压逆_2_2_0_1_0_2", "到期交货方缺货。"), ("卖压逆_2_2_0_1_0_2", "换掉同批登记")])
def test_batch_cannot_be_rewritten(questions, change):
    questions("交付", BATCH)
    with pytest.raises(SystemExit, match="同料考过了"):
        questions("赎回" if "同批" in change[1] else "改名",
                  {("赎回" if "同批" in change[1] else "改名"): change}, cost=16)


def test_legacy_without_plan(questions, tmp_path):
    # 旧摘要只留在挑.txt，没凭据区分新题。找到旧版台账的题和依据后才可按追加份额考。
    import json, re
    old = questions("交付", {"交付": BATCH["交付"]}, score=0.)
    picks = tmp_path / "挑.txt"
    picks.write_text(re.sub("，登记 .*，规格", "，规格", picks.read_text()))
    def later(): return questions("赎回", {"赎回": BATCH["赎回"]}, root=tmp_path / "新处")
    with pytest.raises(SystemExit, match="同料考过了"): later()
    for key in ("同批", "题数", "及格线", "组合线"): del old[key]
    (tmp_path / "登记.json").write_text(json.dumps({"开发": {"交付": old}, "独验登记": {}}))
    assert later()["题数"] == 2


def test_batch_member_cannot_escape_by_changing_sample(questions):
    questions("交付", BATCH)
    with pytest.raises(SystemExit, match="同料考过了"):
        questions("赎回", {"赎回": BATCH["赎回"]}, cols=(3, 4))


def test_connected_data_carries_whole_count(questions):
    questions("交付", {"交付": BATCH["交付"]})
    questions("赎回", {"赎回": BATCH["赎回"]}, data="乙")
    # 只和第二题同列，前两题共用一份输入。计算功效时三题都要算上。
    third = questions("清算", {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}, cols=(3, 2), data="乙", span=1162, score=None)
    assert third["题数"] == 3 and third["再开"] == 1163


def test_reopen_counts_questions_on_replacement_data(questions):
    # 三份各不相同的短样本，各记一题。补齐后都换到了已考过的长样本。
    plans = [{"交付": BATCH["交付"]}, {"赎回": BATCH["赎回"]}, {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}]
    for i, plan in enumerate(plans):
        assert questions(next(iter(plan)), plan, span=570, score=None, cols=(10+i, 2))["再开"] == 571
    assert questions("移仓", {"移仓": ("交割逆_4_1_0_1_0_0", "合约到期")}, score=0.)["结论"] == "停"
    rows = [questions(next(iter(plan)), plan) for plan in plans]
    assert [r["题数"] for r in rows] == [2, 3, 4]
    assert [r["结论"] for r in rows] == ["停", "停", "没看清"]
    assert rows[0]["及格线"] == pytest.approx(2.99632927665)


def test_reopen_batch_uses_new_shared_count(questions):
    for kind in BATCH: questions(kind, BATCH, span=570, score=None, cols=(10, 2))
    questions("清算", {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}, score=0.)
    first = questions("交付", BATCH)
    # 新批次在本批第二题之前开考，不能回头改第一题已经固定的本批线。
    questions("移仓", {"移仓": ("交割逆_4_1_0_1_0_0", "合约到期")}, score=None)
    last = questions("赎回", BATCH)
    assert first["题数"] == last["题数"] == 3
    assert first["及格线"] == last["及格线"] == pytest.approx(3.0829807691)


def test_reopen_old_ledger_without_digests(questions, tmp_path):
    # 旧 17 行没有数据摘要。4 行有规格串，另外 13 行不能在重开时才换成规格串。
    import json
    labels = [f"原{way}_1_0_0_{i}_0_{side}" for i, (way, side) in enumerate(zip("顺逆顺顺", "1211"))] + ["原题白话"] * 13
    book = {k: dict(题=q, 理="先前登记", 结论="没看清", 再开=571) for k, q in zip("甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午", labels, strict=True)}
    (tmp_path / "登记.json").write_text(json.dumps({"开发": book, "独验登记": {}}))
    for i, (kind, row) in enumerate(book.items()):
        if row["题"] == "原题白话":
            with pytest.raises(SystemExit, match="题不能再改"):
                questions(kind, {kind: ("原顺_1_0_0_0_0_1", row["理"])})
        else:
            # 四组数据各有一道已停的题，各组持有时长不同。其余无摘要的旧行不冒充同一数据上的成绩。
            cols, old = (100+i, 2), "赎回" + kind
            questions(old, {old: (f"卖压逆_2_2_0_{i}_0_2", "赎回方必须卖出")}, cols=cols, score=0.)
            result = questions(kind, {kind: (row["题"], row["理"])}, cols=cols)
            assert result["题数"] == 2 and result["结论"] == "停"


def test_reopen_simultaneous_batch(questions, tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    import 跑满 as full
    for kind in BATCH: questions(kind, BATCH, root=tmp_path / kind, span=570, score=None, cols=(10, 2))
    questions("清算", {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}, score=0.)
    # 两份独立目录同时启动，共用挑.txt。拿到正式锁以后才切换测试共用的 screen 模块。
    exam, gate = full.exam, Barrier(2)
    monkeypatch.setattr(full, "exam", full.grade)
    monkeypatch.setattr(full, "grade", lambda root, _: questions(root.name, BATCH, root=root))
    def launch(kind):
        gate.wait(timeout=10)
        return exam(tmp_path / kind, tmp_path / "挑.txt")
    with ThreadPoolExecutor(2) as pool:
        rows = list(pool.map(launch, BATCH))
    assert [r["题数"] for r in rows] == [3, 3]
    assert [r["及格线"] for r in rows] == pytest.approx([3.0829807691] * 2)


def test_reopen_bridge_to_other_data(questions):
    # 原批两题分别看甲、乙列。补齐乙列碰到原甲列，同时接上了另一道题的完整输入。
    questions("交付", BATCH, cols=(1, 2), data="甲", span=570, score=None)
    questions("赎回", BATCH, cols=(1, 2), data="乙", span=570, score=None)
    questions("清算", {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}, cols=(3, 1), data="甲", score=0.)
    row = questions("赎回", BATCH, cols=(3, 1), data="乙", score=2.9)
    assert row["题数"] == 3 and row["结论"] != "能送"


SIGNALS = {"交付": ("短缺顺_1_0_0_1_0_0", "到期交货方缺货"),
           "赎回": ("卖压顺_1_0_0_1_0_0", "赎回方必须卖出")}
FORMULAS = {"短缺": "p.甲 - p.乙", "卖压": "p.甲 + p.乙"}


@pytest.mark.parametrize("source", ["同批", "原回执", "另目录", "台账"])
def test_same_orders_different_signals(questions, tmp_path, source):
    import json
    first = questions("交付", SIGNALS if source == "同批" else {"交付": SIGNALS["交付"]}, score=0., formulas=FORMULAS)
    if source == "台账":
        (tmp_path / "登记.json").write_text(json.dumps({"开发": {"交付": first}, "独验登记": {}}))
    if source in ("原回执", "台账"): (tmp_path / "挑.txt").write_text("")
    root = tmp_path if source in ("原回执", "同批") else tmp_path / "换目录"
    second = questions("赎回", SIGNALS if source == "同批" else {"赎回": SIGNALS["赎回"]}, root=root,
                       formulas={"卖压": FORMULAS["卖压"]})
    assert second["题数"] == 2
    assert second["及格线"] == pytest.approx(2.643823625 if source == "同批" else 2.996329277)
    assert second["结论"] != "能送"


@pytest.mark.parametrize("formula", ["p.甲 - p.乙", "2*p.甲 - p.乙", "p.甲 - p.乙 + n", "p.甲 + (-p.乙)", "p.甲 - p.乙 + p.甲*0"])
def test_same_signal_new_name_or_parameter(questions, formula):
    questions("交付", {"交付": SIGNALS["交付"]}, formulas=FORMULAS)
    with pytest.raises(SystemExit, match="同料考过了"):
        questions("赎回", {"赎回": SIGNALS["赎回"]}, formulas={"卖压": formula})


def test_registered_formula_cannot_change(questions):
    questions("交付", SIGNALS, formulas=FORMULAS)
    with pytest.raises(SystemExit, match="同料考过了"):
        questions("赎回", SIGNALS, formulas={"卖压": "p.甲 / p.乙"})


@pytest.mark.parametrize("same", [False, True])
def test_legacy_signal_requires_matching_evidence(questions, tmp_path, same):
    import json
    old = questions("交付", {"交付": SIGNALS["交付"]}, formulas=FORMULAS)
    old.pop("信号公式", None)
    # 老回执只存整份信号摘要。只有当前文件确含原来的两式、整份摘要又一致，才能核到旧式。
    old["信号摘要"] = ("a" if same else "b") * 64
    (tmp_path / "登记.json").write_text(json.dumps({"开发": {"交付": old}, "独验登记": {}}))
    (tmp_path / "挑.txt").write_text("")
    def run():
        return questions("赎回", {"赎回": SIGNALS["赎回"]}, formulas=FORMULAS, root=tmp_path / "另处", stamp="a"*64)
    if same:
        assert run()["题数"] == 2
    else:
        with pytest.raises(SystemExit, match="同料考过了"): run()


@pytest.mark.parametrize("old, again", [("-", "/"), ("+", "*")])
def test_rewrite_near_one_is_not_another_signal(questions, s, old, again):
    # 费率加 1。按正式标准化和时序进场算，换运算符后几乎是同一批单。
    np = s.np
    rng = np.random.default_rng(598)
    x, y = (s.pd.DataFrame(1 + rng.normal(0, .0001, (8192, 10))) for _ in range(2))
    def orders(values):
        z, ranks = s.standard(values, 1, x > 0)
        a = z.to_numpy()[::8].T
        return s.signal(1, 1, a, ranks.to_numpy()[::8].T, a, np.ones_like(a), 1, 20, 0)[0]
    a, b = (orders(x-y), orders(x/y)) if old == "-" else (orders(x+y), orders(x*y))
    active = (a != 0) | (b != 0)
    assert active.sum() > 1000 and (a[active] == b[active]).mean() > .99
    first = questions("交付", {"交付": ("短缺顺_1_0_0_4_0_0", "缺货")}, score=.27, formulas={"短缺": f"p.甲 {old} p.乙"})
    assert first["结论"] == "停"
    with pytest.raises(SystemExit, match="同料考过了"):
        questions("赎回", {"赎回": ("卖压顺_1_0_0_0_0_0", "补现")}, score=10.9, t=5.25, formulas={"卖压": f"p.甲 {again} p.乙"})


def test_same_signal_name_in_separate_files(questions):
    plan = SIGNALS | {"赎回": ("短缺逆_2_2_0_1_0_2", "赎回方必须卖出")}
    first = questions("交付", plan, formulas={"短缺": "p.甲 - p.乙"})
    second = questions("赎回", plan, formulas={"短缺": "p.甲 + p.乙"})
    assert first["题数"] == second["题数"] == 2
    assert first["及格线"] == second["及格线"]


@pytest.mark.parametrize("source", ["回执", "挑单", "台账"])
def test_same_schedule_across_sources(questions, tmp_path, source):
    # 信号来自不同交易对，不改变交易的币池和时刻。方向、回看或信号名不同也不能重置题数。
    import json
    old = questions("交付", {"交付": BATCH["交付"]}, score=0.)
    if source == "台账":
        (tmp_path / "登记.json").write_text(json.dumps({"开发": {"交付": old}, "独验登记": {}}))
    if source != "挑单": (tmp_path / "挑.txt").write_text("")
    root = tmp_path if source == "回执" else tmp_path / "换目录"
    new = questions("兑付", {"兑付": ("换汇逆_2_0_2_1_0_1", "交割买币")}, root=root, cols=(3, 4))
    assert new["题数"] == 2 and new["及格线"] == pytest.approx(2.99632927665)
    assert new["结论"] != "能送"


def test_other_schedule_and_unexamined(questions):
    questions("交付", {"交付": BATCH["交付"]}, score=None, span=570)
    for i, (kind, label) in enumerate([("兑付", "换汇逆_1_0_1_1_0_0"), ("清算", "清仓顺_1_0_1_2_0_0"),
                                       ("移仓", "交割逆_1_0_1_1_1_0")]):
        assert questions(kind, {kind: (label, kind)}, cols=(10+i, 20+i))["题数"] == 1


def test_shared_input_after_unexamined_schedule(questions):
    questions("交付", {"交付": BATCH["交付"]}, score=0.)
    second = questions("兑付", {"兑付": ("换汇逆_2_0_2_1_0_1", "交割买币")}, cols=(3, 4), span=570, score=None)
    assert second["题数"] == 2 and second["成绩"] is None
    third = questions("清算", {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}, cols=(3, 4), score=0.)
    assert third["题数"] == 2 and third["及格线"] == pytest.approx(2.99632927665)


def test_reopened_still_short_receipt(questions, tmp_path):
    plan = {"交付": BATCH["交付"]}
    first = questions("交付", plan, span=570, score=None)
    assert first["再开"] == 571
    questions("清算", {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}, cols=(3, 4), score=0.)
    second = questions("交付", plan, cols=(3, 4), span=571, cost=16, score=None)
    assert "再开" not in second and second["成绩"] is None
    (tmp_path / "挑.txt").write_text("")
    last = questions("兑付", {"兑付": ("换汇逆_2_0_2_1_0_1", "交割买币")}, cols=(5, 6))
    assert last["题数"] == 1 and second["开考"] is False

def test_schedule_then_shared_input(questions):
    # 前两题交易时刻相同，第三题沿用第二题数据。两道旧题都要保留，不能因第二题记了题数 2 而拒收。
    questions("交付", {"交付": BATCH["交付"]}, score=0.)
    questions("兑付", {"兑付": ("换汇逆_2_0_2_1_0_1", "交割买币")}, cols=(3, 4), score=0.)
    third = questions("清算", {"清算": ("现金顺_3_0_1_2_0_1", "保证金补缴")}, cols=(3, 4), score=0.)
    assert third["题数"] == 3


@pytest.mark.parametrize("source", ["回执", "挑单"])
def test_changed_sample_is_rejected_before_loading(questions, tmp_path, monkeypatch, s, source):
    old = {"市场": "甲", "开发区间": ["2023-01-01", "2025-01-01"], "检验区间": ["2025-01-01", "2026-12-01"]}
    questions("交付", {"交付": BATCH["交付"]}, sample=old, span=700)
    root = tmp_path / "别处" if source == "挑单" else tmp_path
    if source == "回执":
        (root / "挑.txt").write_text("")
    import 跑满
    s.OWN.新市场 = dict(old, 开发区间=["2023-01-01", "2026-01-01"], 检验区间=["2026-01-01", "2027-01-01"])
    s.KIND = "换名"
    s.OWN.同批 = {s.KIND: BATCH["交付"]}
    monkeypatch.setattr(s, "shelter", lambda *_: pytest.fail("查重前读了新日期的数据"))
    with pytest.raises(ValueError, match="区间"):
        跑满.exam(root, tmp_path / "挑.txt")


def test_reopen_only_into_unreserved_months(questions, tmp_path):
    import json
    old = {"市场": "甲", "开发区间": ["2023-01-01", "2024-01-01"], "检验区间": ["2025-01-01", "2026-12-01"]}
    plan = {"交付": BATCH["交付"]}
    first = questions("交付", plan, sample=old, score=None, span=230)
    assert first["再开"] and first["独立日数"] == 230
    (tmp_path / "登记.json").write_text(json.dumps({"开发": {"交付": first}, "独验登记": {}}))
    changed = dict(old, 开发区间=["2023-01-01", "2025-01-01"])
    with pytest.raises(ValueError, match="区间"):
        questions("交付", plan, sample=dict(changed, 检验区间=["2025-02-01", "2026-12-01"]),
                  span=700, root=tmp_path / "改留出", cols=(3, 4))
    row = questions("交付", plan, sample=changed, span=700, root=tmp_path / "补够", cols=(3, 4))
    assert row["新市场"] == changed and row["独立日数"] == 700 and "再开" not in row


def test_reopen_market_batch_keeps_original_inputs(questions, tmp_path):
    import json
    import 跑满
    old = {"市场": "甲", "开发区间": ["2023-01-01", "2024-01-01"], "检验区间": ["2025-01-01", "2026-12-01"]}
    first = {k: questions(k, BATCH, sample=old, span=300, score=None) for k in BATCH}
    (tmp_path / "登记.json").write_text(json.dumps({"开发": first, "独验登记": {}}))
    new = dict(old, 开发区间=["2023-01-01", "2025-01-01"])
    # 首次回执同时存在三处。每份输入只留一个摘要，每题只算一次。
    after = questions("交付", BATCH, sample=new, span=730, cols=(3, 4))
    assert after["题数"] == 2
    prior = first["交付"]
    assert after["原料摘要"] == sorted({prior["料摘要"], prior["用料摘要"]})
    picks = (tmp_path / "挑.txt").read_text().splitlines()[-1]
    for book, past in [({"交付": after}, ""), ({}, picks)]:
        (_, ids, _), = 跑满.prior_rows(tmp_path / "空", book, past)
        assert ids == {*after["原料摘要"], after["料摘要"], after["用料摘要"]}
    last = questions("赎回", BATCH, sample=new, span=730, cols=(3, 4))
    assert last["题数"] == after["题数"] and last["及格线"] == after["及格线"]
    (tmp_path / "登记.json").write_text(json.dumps({"开发": {"交付": after, "赎回": last}, "独验登记": {}}))
    (tmp_path / "挑.txt").write_text("")
    with pytest.raises(SystemExit, match="不再考"):
        questions("交付", BATCH, sample=new, span=730, root=tmp_path / "三次", cols=(5, 6))
