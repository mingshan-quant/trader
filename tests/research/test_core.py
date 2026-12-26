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


def flat(s, coins=1):
    return s.np.full((coins, len(s.HOURS)), 100.)


@pytest.mark.parametrize("way", [1, -1])
def test_one_trade_by_hand(s, monkeypatch, way):
    # 第 10 格判单，第 81 小时开盘 100 进，拿 24 小时，第 105 小时开盘 110 出。中间第 88 小时交收一次：费率 0.1%，标记价 104。
    price, paid = flat(s), s.np.zeros((1, len(s.HOURS)))
    price[:, 105:], paid[0, 88] = 110, .001 * 104
    e = market(s, monkeypatch, price, paid=paid)
    e[0, 10] = way
    out, stat, seen = (x[0, 0, 0] for x in s.fight(e, e.astype(float), [(0, 24)], s.np.zeros(1, int)))
    net = way * .1 - way * .00104 - .001 - .0011  # 毛利，资金费（做多付、做空收），进场一边，出场一边按出场价算
    assert out.sum() == pytest.approx(net, abs=1e-12) and stat.tolist() == pytest.approx([1, way * .1, net], abs=1e-12)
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
    out, stat, _ = (x[0, 0, 0] for x in s.fight(e, e.astype(float), [(0, 24)], s.np.zeros(1, int), log=log))
    end = 100 if fill is None else fill
    assert log[0, 3:5].tolist() == [105 if fill is None else 90, end]
    assert out.sum() == pytest.approx(way * (end / 100 - 1) - COST * (1 + end / 100), abs=1e-12) == stat[2]


def test_control_is_shifted(s, monkeypatch):
    # 对照错开 30 格：同一个信号、同一个名次，换成第 40 格那时排第一的币，账还记在信号那天。
    price, rank = flat(s, 2), s.np.tile([[1.], [2.]], len(s.HOURS) // s.STEP)
    rank[:, 30:] = [[2.], [1.]]  # 第 30 格起两个币换了名次
    price[0, 105:200], price[1, 345:] = 110, 90  # 甲在真题那段涨一成，乙在错开那段跌一成
    e = market(s, monkeypatch, price, rank=rank)
    e[0, 10] = 1
    out, stat, seen = (x[:, 0, 0] for x in s.fight(e, e.astype(float), [(0, 24)], s.np.array([0, 30])))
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


def test_past_needs_trades_and_days(s):
    # 门槛和 grade 一样：那天以前满 100 笔，且进场满 40 天。拿着仓有盈亏的日子不算。
    net = s.np.random.default_rng(1).normal(.001, .01, (4, len(s.YEAR)))
    count = s.np.zeros(net.shape, int)
    count[0, :5], count[1, :39], count[2, :50], count[3, :50] = 1, 3, 1, 2  # 5 笔；117 笔 39 天；50 笔；100 笔 50 天
    assert (s.past(net, count) > -99).tolist() == [[False, False, False, True]] * len(s.CUTS)


def test_past_ignores_later_data(s, monkeypatch):
    # 换掉某天以后的全部行情和信号，站在那天和更早的成绩一个数不变；晚一点的要变，不然等于没查。
    np, dice, day = s.np, s.np.random.default_rng(2), s.CUTS[10]
    price = 100 * np.exp(dice.normal(0, .004, (3, len(s.HOURS))).cumsum(1) * .3)
    e = dice.integers(-1, 2, (3, price.shape[1] // s.STEP))
    def score(price, e):
        market(s, monkeypatch, price, price * .995, price * 1.005, price * 1e-5 * (np.arange(price.shape[1]) % 8 == 0))
        net, _, seen = (x[0, :, 0] for x in s.fight(e, e.astype(float), [(0, 24), (4, 72)], np.zeros(1, int)))
        return s.past(net, seen)
    old, cut = score(price, e), day * 24 + 2  # 那天 1 点开盘是最后一个用得到的价：前一天的仓在这一刻结算，新的一段从这一刻进场
    late, turn = price.copy(), e.copy()
    late[:, cut:] *= np.exp(dice.normal(0, .05, late[:, cut:].shape))
    turn[:, day * 3:] = dice.integers(-1, 2, turn[:, day * 3:].shape)
    new = score(late, turn)
    assert (old[:11] > -99).all() and np.array_equal(new[:11], old[:11]) and (new[11:] != old[11:]).all()


def test_late_half_takes_the_next_fortnight(s, monkeypatch):
    # 每个挑选日的那一条，只取当天起 14 天；别的日子都放大数，取错一天就对不上。
    import 跑满 as full
    np = s.np
    right = np.random.default_rng(3).normal(.1, 1, len(s.YEAR))
    path = np.full((len(s.CUTS), 1, len(s.YEAR)), 1e6)
    for c, day in enumerate(s.CUTS[:-1]):
        path[c, 0, day:day + 14] = right[day:day + 14]
    score = np.zeros((len(s.CUTS), 1))
    assert full.late_half(score, path)[0] == pytest.approx(s.tval(right[-489:]))
    score[-5] = -99  # 那天一个可挑的都没有，那 14 天空着
    right[s.CUTS[-5]:s.CUTS[-5] + 14] = 0
    assert full.late_half(score, path)[0] == pytest.approx(s.tval(right[-489:]))


def test_today_turnover_waits_for_tomorrow(s):
    turn = s.pd.DataFrame({"AUSDT": 5., "BUSDT": 3.}, s.pd.date_range("2024-04-01", periods=24 * 5, freq="h"))
    turn.loc["2024-04-03", "BUSDT"] = 1000.
    rank = s.ranks(turn)["BUSDT"]
    assert (rank["2024-04-02":"2024-04-03"] == 2).all() and (rank["2024-04-04":] == 1).all() and rank[:"2024-04-01"].isna().all()


def test_controls_only_for_the_picked(s, tmp_path, monkeypatch):
    # 能送的规格才补，规格里写的是信号名：真题和单独跑的一样，19 份对照都算了，八格的笔数加起来等于总数；重跑不重复加行。
    import 跑满 as full
    np, pd, dice = s.np, s.pd, s.np.random.default_rng(5)
    price = 100 * np.exp(dice.normal(0, .004, (4, len(s.HOURS))).cumsum(1) * .3)
    market(s, monkeypatch, price)
    n = price.shape[1] // s.STEP
    s.DATA.update(z=np.broadcast_to(dice.normal(0, 1, (1, 1, 2, 4, n)), (len(s.NAMES), 5, 2, 4, n)), lack=np.zeros((len(s.NAMES), n), bool), cell=dice.integers(0, 8, (4, n)), maker=-1.)
    monkeypatch.setattr(s, "load", lambda *_: None)
    pd.DataFrame({"信号": ["旧"], "判": ["考过"]}).to_csv(tmp_path / "成绩表.csv", index=False)
    spec = (s.NAMES[0] + "顺", 1, 0, 1, 2, 0, 0)
    for _ in range(2):
        full.prove(tmp_path, tmp_path, COST, "吃单", [spec])
    table = pd.read_csv(tmp_path / "成绩表.csv")
    assert table["判"].tolist() == ["考过", "能送"] and table["信号"].tolist() == ["旧", s.NAMES[0]]
    row, alone = table.iloc[1], full.grade(*(x[0, 0] for x in s.play(spec, np.zeros(1, int))))
    assert row["吃单规格"] == s.label(spec) == "动量顺_1_0_1_2_0_0" and row["吃单成绩"] == pytest.approx(alone[0], abs=.006) and row["吃单笔数"] == alone[1] > 100
    assert sum(row[f"{x}笔数"] for x in full.CELLS) == alone[1] and np.isfinite(row["对照最好"]) and 0 <= row["胜过几份对照"] <= s.K
