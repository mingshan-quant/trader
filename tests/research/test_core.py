"""只用合成行情复核已登记策略的信号、缺报与前视。"""
import pytest


@pytest.fixture
def s(monkeypatch):
    monkeypatch.syspath_prepend("ops/research")
    import screen
    return screen


def test_today_turnover_waits_for_tomorrow(s):
    turn = s.pd.DataFrame({"AUSDT": 5., "BUSDT": 3.}, s.pd.date_range("2024-04-01", periods=24 * 5, freq="h"))
    turn.loc["2024-04-03", "BUSDT"] = 1000.
    rank = s.ranks(turn)["BUSDT"]
    assert (rank["2024-04-02":"2024-04-03"] == 2).all() and (rank["2024-04-04":] == 1).all() and rank[:"2024-04-01"].isna().all()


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
