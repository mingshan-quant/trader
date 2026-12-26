"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。分钟切片仅覆盖两笔原交易各自的 UTC 日，不能用于连续行情研究。"""
import csv, fcntl, hashlib, json, os, runpy, subprocess, sys
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from datetime import UTC, datetime
from decimal import Decimal
from freqtrade.persistence import Order, PairLocks, Trade, init_db
from unittest.mock import patch
from ccxt.async_support import binance
from freqtrade.data.btanalysis import load_backtest_stats
from freqtrade.data.converter import ohlcv_fill_up_missing_data
from freqtrade.enums import RunMode
from freqtrade.main import main
import numpy as np, pandas as pd, pytest
from freqtrade.exchange import amount_to_contract_precision

COST_RULE = {"天": 14, "基点": -1530, "笔": 18}


@pytest.mark.parametrize("period,first,net", [
    ("20240426-20240427", "1714089600-1714165200", -0.10375918),
    ("20240722-20240723", "1721606400-1721682000", 0.30559903),
])
def test_native(tmp_path, period, first, net):
    config, data = Path("user_data/config-production.public.json"), "tests/fb"
    production = json.loads(config.read_bytes())
    strategy, pairlists = production["strategy"], production["pairlists"]
    # 防合约临近下架还开新仓。过滤必须在，且排在静态清单之后。
    assert [p["method"] for p in pairlists] == ["StaticPairList", "DelistFilter"]
    assert strategy == "BouncePair"
    bot = runpy.run_path(f"user_data/strategies/{strategy}.py")[strategy]({"runmode": RunMode.DRY_RUN})
    def signal(drop=False, spike=False, hours=0, volume=1, end=99.5):
        bars = pd.DataFrame(dict(date=pd.date_range("2024-01-01", periods=25, freq="h", tz="UTC") + pd.Timedelta(hours=hours),
                                 volume=[1]*24+[volume], open=[100]*25, high=[101]*24+[101+int(spike)], low=[95]*25,
                                 close=[100]*12+[96 if drop else 100]*12+[end]))
        row = bot.populate_entry_trend(bot.populate_indicators(bars, {}), {}).iloc[-1]
        assert row.enter_long == 0
        return row.enter_tag if row.enter_short else None
    assert signal(spike=True) == "FailedBounce"
    assert signal(drop=True,end=96) == "SP02"
    assert signal(drop=True,spike=True,end=96) == "FailedBounce"
    assert not any([signal(), signal(spike=True, hours=1), signal(spike=True, volume=0),
                    signal(spike=True, end=100), signal(spike=True, end=101), signal(drop=True, end=98)])
    args = ["-c", config, "--userdir", str(tmp_path)]
    subprocess.run([sys.executable, "-m", "freqtrade", "show-config", *args], check=True)
    args += ["--strategy-path", "user_data/strategies"]
    names = subprocess.check_output([sys.executable, "-m", "freqtrade", "list-strategies", "-1", *args], text=True)
    assert names.splitlines().count(strategy) == 1
    # 原生 DelistFilter 不支持回测。以下递归、回测和前视临时只留静态清单，上面两条命令仍用生产配置。
    static = tmp_path / "static.json"
    static.write_text(json.dumps({"pairlists": pairlists[:1]}))
    args += ["-c", static, "--datadir", data, "--timerange"]
    log = subprocess.check_output([sys.executable, __file__, "recursive-analysis", *args, period,
                                   "--startup-candle", "102", "110", "130"], stderr=subprocess.STDOUT, text=True)
    assert "recursive-verified 102 110 130" in log, log
    detail = ["--timeframe-detail", "1m", "--fee", "0.0005"]
    # 逐笔核到首仓 21:00 UTC 自然到期，避免截入第二仓。前视和递归仍检查全天。
    # 生产已停「量成本」，旧标签的逐笔结果不变。
    subprocess.run([sys.executable, __file__, "backtesting", "--cache", "none", "--export", "trades", *args, first, *detail], check=True)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"][strategy]["trades"]
    assert [(t["enter_tag"], t["is_short"], t["amount"], t["exit_reason"]) for t in trades] == [("FailedBounce", True, 0.1, "elapsed")]
    audit = [sys.executable, "user_data/adverse.py", next((tmp_path/"backtest_results").glob("*.zip")), data, strategy, "1200"]
    for tick in ("0.01", '{"AAVE/USDT:USDT":{"2024-04":0.01,"2024-05":0.01,"2024-06":0.01,"2024-07":0.01}}'):
        rows = csv.DictReader(subprocess.check_output([*audit, tick, "5"], text=True).splitlines())
        assert [round(float(t["net"]), 8) for t in rows] == [net]
    table = subprocess.check_output([sys.executable, __file__, "lookahead-analysis", "--minimum-trade-amount", "1", *args, period, *detail], text=True)
    row, = (line for line in table.splitlines() if strategy + ".py │" in line)
    assert [x.strip() for x in row.split("│")[1:-1]] == [strategy + ".py", strategy, "No", "1", "0", "0", ""]


@pytest.mark.parametrize("start,end", [("1714093200", "1714176000"), ("1721610000", "1721692800")])
def test_cost_native(tmp_path, start, end):
    # 从 01:00 起跑，避开老标签那一仓，剩下的全是「量成本」：最小仓空单，五个钟点各一笔，持 1 小时。
    static = tmp_path / "static.json"
    static.write_text(json.dumps({"pairlists": [{"method": "StaticPairList"}], "撤下": {"量成本": COST_RULE}}))
    args = ["-c", "user_data/config-production.public.json", "-c", static, "--userdir", tmp_path, "--strategy-path", "user_data/strategies",
            "--datadir", "tests/fb", "--timerange", f"{start}-{end}", "--timeframe-detail", "1m", "--fee", "0.0005"]
    subprocess.run([sys.executable, __file__, "backtesting", "--cache", "none", "--export", "trades", *args], check=True)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"]["BouncePair"]["trades"]
    assert [(t["enter_tag"], t["is_short"], t["amount"], t["exit_reason"], t["open_date"][11:16], t["close_date"][11:16]) for t in trades] == [
        ("量成本", True, 0.1, "elapsed", f"{hour:02}:00", f"{hour + 1:02}:00") for hour in (2, 6, 10, 14, 18)]
    table = subprocess.check_output([sys.executable, __file__, "lookahead-analysis", "--minimum-trade-amount", "1", *args], text=True)
    row, = (line for line in table.splitlines() if "BouncePair.py │" in line)
    assert [x.strip() for x in row.split("│")[3:-1]] == ["No", "5", "0", "0", ""]


def test_cost():
    # 「撤下」里有「量成本」才开，收线后正好是 2、6、10、14、18 点；没有就一单不开。老标签的信号两种都一样，还是持 20 小时。
    production = json.loads(Path("user_data/config-production.public.json").read_bytes())
    assert "量成本" not in production["撤下"] and "核清" not in production
    make = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"]
    bars = pd.DataFrame(dict(date=pd.date_range("2024-01-01", periods=48, freq="h", tz="UTC"), volume=1, entry=False, fb=False))
    bars.loc[[0, 24], "entry"], bars.loc[0, "fb"], bars.loc[29, "volume"] = True, True, 0  # 第二天 6 点那根没有成交，不开
    old, cost = [(1, "FailedBounce"), (25, "SP02")], [(hour, "量成本") for hour in (2, 6, 10, 14, 18, 26, 34, 38, 42)]
    for rules, want in ({"FailedBounce": {}, "SP02": {}, "量成本": {}}, sorted(old + cost)), ({"FailedBounce": {}, "SP02": {}}, old):
        bot = make({"runmode": RunMode.BACKTEST, "撤下": rules})
        rows = bot.populate_entry_trend(bars.copy(), {})
        assert not rows.enter_long.any()
        assert [(i + 1, tag) for i, tag in rows.enter_tag[rows.enter_short == 1].items()] == want
    start = datetime(2024, 1, 1, tzinfo=UTC)
    for tag, hours in ("量成本", 1), ("FailedBounce", 20), ("SP02", 20):
        trade = SimpleNamespace(enter_tag=tag, date_entry_fill_utc=start)
        assert [bot.custom_exit(PAIR, trade, start + pd.Timedelta(hours=hours, minutes=m)) for m in (-1, 0)] == [None, "elapsed"]


if __name__ == "__main__":
    market = dict(
        id="AAVEUSDT", symbol="AAVE/USDT:USDT", base="AAVE", quote="USDT", settle="USDT",
        type="swap", spot=False, swap=True, contract=True, linear=True, active=True, contractSize=1,
        precision=dict(amount=0.1, price=0.01),
        limits=dict(amount=dict(min=0.1, max=9000), cost=dict(min=5, max=None)))
    eth = market | dict(id="ETHUSDT", symbol="ETH/USDT:USDT", base="ETH", precision=dict(amount=0.001, price=0.01),
                        limits=dict(amount=dict(min=0.001, max=9000), cost=dict(min=20, max=None)))
    btc = eth | dict(id="BTCUSDT", symbol="BTC/USDT:USDT", base="BTC", limits=dict(amount=dict(min=0.001, max=9000), cost=dict(min=100, max=None)))
    sol = market | dict(id="SOLUSDT", symbol="SOL/USDT:USDT", base="SOL", precision=dict(amount=0.01, price=0.01), limits=dict(amount=dict(min=0.01, max=9000), cost=dict(min=5, max=None)))
    # test_eth_native、test_btc_native、test_deep_native 明说要哪个才换，别的（test_adverse 也借这里）都是 AAVE。
    with patch.object(binance, "fetch_markets", return_value=[dict(ETH=eth, BTC=btc, SOL=sol).get(os.environ.get("COIN"), market)]):
        if sys.argv[1] == "recursive-analysis":
            from freqtrade.optimize.analysis.recursive import RecursiveAnalysis
            original = RecursiveAnalysis.start

            def verify(run, *args, **kwargs):
                original(run, *args, **kwargs)
                # 原生在第一个相同窗口就结束比较，逐窗复核同一批原生结果。
                pair = run.pair_to_used
                full = run.full_varHolder.indicators[pair]
                assert not run.dict_recursive
                assert [part.startup_candle for part in run.partial_varHolder_array] == [102, 110, 130]
                for part in run.partial_varHolder_array:
                    assert full.iloc[-1].equals(part.indicators[pair].iloc[-1])
                early, = run.partial_varHolder_lookahead_array
                row = early.indicators[pair].iloc[-1]
                assert full.loc[full.date == row.date].iloc[-1].equals(row)
                print("recursive-verified 102 110 130")

            with patch.object(RecursiveAnalysis, "start", verify):
                main()
        else:
            main()


# 原生不按标签核对实付停开，仅用内存交易库与模拟只读接口。
PAIR, START, YEAR = "AAVE/USDT:USDT", 1788220800, 365 * 86400
# 标签序号、平仓盈亏、两次资金费。入场名义 10 USDT，双边手续费共 0.01，实付净额依次 -764、-766、+5190 bp。
A, B, WIN = (0, -0.75, -0.002, -0.002), (0, -0.75, -0.003, -0.003), (0, 5, 0.1, 0.1)


# 三币同一时间收盘，LINK、SOL 做多；前两仓合计到线，只停自己的标签。
MULTI = (A, B, (1, *WIN[1:]))
# allowed 依次为本标签、另一标签。
CASES = [
    (0, [], [True, True]),
    (YEAR - 1, MULTI, [False, True]),
    (YEAR, [], [False, False]),  # 到期都停，重启不续期
    (YEAR - 1, [A, A], [True, True]),  # 累计 -1528，未到线
    (YEAR - 1, [A, B], [False, True]),  # 恰到 -1530，漏计手续费或资金费就到不了
    (YEAR - 1, [A, (1, *B[1:])], [True, True]),  # 两标签合计到线，各自未到
    (YEAR - 1, [A, B, WIN], [False, True]),  # 盈利和资金费补回后不重开
    (YEAR - 1, [WIN] * 8, [True, True]),
    (YEAR - 1, [WIN] * 9, [False, True]),  # 满九笔
    (YEAR - 1, [(0, None)], [False, True]),  # 未平仓
]
# 「量成本」满 14 天、18 笔、累计 -1530，任一先到只停它自己。老标签触线也不连累它。
WEEKS = 14 * 86400
COST = [
    (WEEKS - 1, [], [True, True]),
    (WEEKS, [], [False, True]),
    (WEEKS - 1, [WIN] * 17, [True, True]),
    (WEEKS - 1, [WIN] * 18, [False, True]),
    (WEEKS - 1, [A, A], [True, True]),
    (WEEKS - 1, [A, B, WIN], [False, True]),
    (WEEKS - 1, [(0, None)], [False, True]),
    (WEEKS - 1, [(1, *A[1:]), (1, *B[1:])], [True, False]),
]
@pytest.mark.parametrize("tags,at,trades,allowed", [
    *((tags, *case) for tags in (("FailedBounce", "SP02"), ("SP02", "FailedBounce")) for case in CASES),
    *((("量成本", "SP02"), *case) for case in COST),
    # 点燃手里有仓，别的币照样能开，满 40 笔停。ETHBreak 还是一仓平了才开下一仓。
    *((("点燃", "ETHBreak"), YEAR - 1, *case) for case in (([(0, None)], [True, True]), ([(1, None)], [True, False]), ([WIN] * 39, [True, True]), ([WIN] * 40, [False, True]))),
    # D-01 三条信号合着算，手里有仓别的币照样能开，满 40 笔、累计到 -2550 一起停，不连累别的标签。
    *((("D-01.474", "D-01.398", "SP02"), YEAR - 1, *case) for case in (([(0, None)], [True, True, True]), ([WIN, (1, *WIN[1:])] * 19 + [WIN], [True, True, True]), ([WIN, (1, *WIN[1:])] * 20, [False, False, True]),
                                                                    ([A, B, A], [True, True, True]), ([A, (1, *B[1:]), A, B], [False, False, True]), ([(2, *A[1:]), (2, *B[1:])], [True, True, False]))),
    (("D-01.490", "ETHBreak"), YEAR, [], [False, False])])
def test_trial(tmp_path, monkeypatch, tags, at, trades, allowed):
    (root := tmp_path / "risk").mkdir()
    (root / "events").mkdir()
    monkeypatch.setattr("time.time", lambda: START + at)
    init_db("sqlite://")
    bot = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](
        dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.LIVE, user_data_dir=tmp_path))
    if "量成本" in tags: bot.config["撤下"]["量成本"] = COST_RULE
    for now in (START, START + at):
        bot.bot_loop_start(datetime.fromtimestamp(now, UTC))
    for day, (tag, pnl, *funding) in enumerate(trades):
        coin = ("AAVE", "LINK", "SOL")[day] if trades == MULTI else "AAVE"
        pair, short, opened = coin + "/USDT:USDT", coin == "AAVE", START + 86400 * day + 3600
        out = None if pnl is None else 100 + (-10 if short else 10) * pnl
        trade = Trade(pair=pair, exchange="binance", strategy="BouncePair", enter_tag=tags[tag], is_short=short, is_open=True,
                      amount=0.1, stake_amount=10, open_rate=100, trading_mode="futures", leverage=1,
                      fee_open=0.0005, fee_close=0.005 / (out / 10) if out else 0.0005, open_date=datetime.fromtimestamp(opened, UTC),
                      orders=[Order(ft_order_side=side, ft_pair=pair, ft_is_open=False, ft_amount=0.1, ft_price=price,
                                    order_id=f"{day}{side}", status="closed", filled=0.1, average=price, cost=price / 10,
                                    funding_fee=sum(funding) if price == out else 0,
                                    order_filled_date=datetime.fromtimestamp(ms, UTC))
                              for side, price, ms in (("sell" if short else "buy", 100, opened),
                                                      ("buy" if short else "sell", out, opened + 72000)) if price])
        trade.recalc_open_trade_value()
        if out:
            trade.close(out)
        Trade.session.add(trade)
        Trade.commit()
        if out and tags[tag] == "量成本":  # 逐笔核过、和实付相符，才轮到三条撤下线说话
            native = str(trade.close_profit_abs)
            (root / f"cost-{trade.id}.json").write_text(json.dumps({"净额": native, "原生": native}))
    with (root / ".writer").open("w+b", 0) as owner:
        owner.write(b"9999999999")
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert [bot.confirm_trade_entry(PAIR, "short", 100, 0.1, "market", None, entry_tag=tag) for tag in tags] == allowed


def test_trial_start(tmp_path):
    # 防换版把撤下的 365 天和累计盈亏重算。已有的起算时间换版、重启都不动，新标签从头一次运行起算，带策略名的旧键不再认。
    from freqtrade.persistence import KeyValueStore as K
    init_db("sqlite://")
    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    old = {tag: START - 86400 * day for day, tag in enumerate(config["撤下"], 1) if tag != "D-01"}
    for tag, start in old.items(): K.store_value("trial." + tag, start)
    for tag in config["撤下"]: K.store_value("BouncePair.1." + tag, 1)
    make = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"]
    for now in (START, START + YEAR):
        make(dict(config, runmode=RunMode.LIVE, user_data_dir=tmp_path)).bot_loop_start(datetime.fromtimestamp(now, UTC))
        assert {tag: K.get_int_value("trial." + tag) for tag in config["撤下"]} == old | {"D-01": START}


# ETHBreak，登记见 #294。行情全是现造的。
ETH, DAY = "ETH/USDT:USDT", pd.Timedelta("1D")
SPEC = dict(active=True, contractSize=1, precision=dict(amount=0.001), limits=dict(amount=dict(min=0.001), cost=dict(min=20)))


def breaker(**dp):
    return runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"]({"runmode": RunMode.DRY_RUN}), SimpleNamespace(**dp)


def daily(n=25, close=100., end="2024-01-26"):
    # 到 end 前一天为止的 n 根已收日线。
    return pd.DataFrame(dict(date=pd.date_range(end=pd.Timestamp(end, tz="UTC") - DAY, periods=n, freq="D"), open=close, high=close, low=close, close=close, volume=1.))


@pytest.mark.parametrize("close,volume,day,opened", [
    (100.01, 1, daily(), True), (100, 1, daily(), False), (99, 1, daily(), False),  # 创新高才开，持平和没创都不开
    (100.01, 0, daily(), False),
    (100.01, 1, daily(20), True), (100.01, 1, daily(19), False), (100.01, 1, daily(0), False),  # 不足 20 根不开
    (150, 1, daily(end="2024-01-25"), False),  # 最近一根还没取到
    (150, 1, daily().drop(index=12), False), (150, 1, daily().drop(index=2), True),  # 20 根里缺一天不开，再早的不管
    # 原生读行情时会把缺的那天补成一根零成交的，日期看着是连的，照样算缺。
    *((150, 1, ohlcv_fill_up_missing_data(daily().drop(index=gone), "1d", ETH), gone < 5) for gone in (2, 4, 5, 12, 23)),
    (101, 1, daily(close=[102.] * 5 + [100.] * 20), True), (101, 1, daily(close=[102.] * 6 + [100.] * 19), False),  # 正好看 20 根
    (150, 1, None, False),  # 读不到，不开，也不抛错
])
def test_breakout(close, volume, day, opened):
    def fetch(pair, frame):
        assert (pair, frame) == (ETH, "1d")
        if day is None: raise KeyError(pair)
        return day
    bot, bot.dp = breaker(get_pair_dataframe=fetch)
    hours = pd.date_range("2024-01-24", periods=58, freq="h", tz="UTC")
    bars = pd.DataFrame(dict(date=hours, open=99., high=close, low=90., close=[99.] * 57 + [close], volume=volume))
    rows = bot.populate_entry_trend(bot.populate_indicators(bars, {"pair": ETH}), {"pair": ETH})
    assert len(rows) == 58 and not rows.enter_short.any() and list(np.flatnonzero(rows.enter_long)) == [57] * opened
    assert rows.enter_tag.iloc[-1] == "ETHBreak" if opened else not (rows.get("enter_tag") == "ETHBreak").any()


def test_midnight():
    # 零点收的那根小时线，要等刚收的日线也到了才判。到了，日线收盘就是它自己，不算新高；没到，不拿旧的 20 根顶。
    hours = pd.date_range("2024-01-24", periods=48, freq="h", tz="UTC")
    for day in daily(close=[100.] * 24 + [120.]), daily(end="2024-01-25"):
        bot, bot.dp = breaker(get_pair_dataframe=lambda *_: day)
        bars = pd.DataFrame(dict(date=hours, open=99., high=120., low=90., close=[99.] * 47 + [120.], volume=1))
        assert not bot.populate_entry_trend(bot.populate_indicators(bars, {"pair": ETH}), {"pair": ETH}).enter_long.any()


def test_two_coins():
    # 旧信号只做 AAVE，新信号只做 ETH。日线只在名单里有 ETH 时才拉。
    bot, bot.dp = breaker(get_pair_dataframe=lambda *_: daily(), current_whitelist=lambda: names)
    bars = pd.DataFrame(dict(date=pd.date_range("2024-01-25", periods=25, freq="h", tz="UTC"), volume=1, open=100., high=[101.]*24+[102.], low=95., close=[100.]*24+[99.5]))
    tags = [bot.populate_entry_trend(bot.populate_indicators(bars.copy(), meta), meta).iloc[-1][["enter_long", "enter_short"]].tolist()
            for meta in ({}, {"pair": PAIR}, {"pair": ETH}, {"pair": "SOL/USDT:USDT"})]
    assert tags == [[0, 1], [0, 1], [0, 0], [0, 0]]
    # 量成本也只在 AAVE 上开。名单加了 ETH，它不能跟着在 ETH 上开空。
    bot.config["撤下"] = {"量成本": {}}
    for meta, count in ({"pair": PAIR}, 5), ({"pair": ETH}, 0), ({"pair": "SOL/USDT:USDT"}, 0):
        rows = bot.populate_entry_trend(bot.populate_indicators(bars.copy(), meta), meta)
        assert (rows.get("enter_tag") == "量成本").sum() == count and rows.enter_short.sum() == count + (meta["pair"] == PAIR)
    for mode, marks in (RunMode.LIVE, False), (RunMode.BACKTEST, True):
        bot.config["runmode"] = mode
        for names in [ETH, PAIR], [PAIR]:
            assert bot.informative_pairs() == [(ETH, "1d")] * (ETH in names) + [(p, "1m", "mark") for p in names] * marks


BTC, BNB = "BTC/USDT:USDT", "BNB/USDT:USDT"


def spark(lit=(BTC, ETH), low=False, short=(), gone=(), end="2024-02-10"):
    # 800 根小时线，平时成交额 100、主动买占一半。最后一根给 lit 里的币放量到 200、主动买占九成，收盘站上均价；low 是站不上。
    # short 里的币缺最后一根，gone 里的缺中间一根。返回公开小时线的十二格写法，后面多跟一根没收完的。
    out, stamps = {}, pd.date_range(end=pd.Timestamp(end, tz="UTC"), periods=801, freq="h")
    for pair in ETH, BTC, BNB:
        quote, share, close = np.full(801, 100.), np.full(801, .5), np.full(801, 100.)
        close[799] = 99 if low else 101
        if pair in lit: quote[799], share[799] = 200, .9
        rows = [[int(at.timestamp() * 1000), "0", "0", "0", str(c), "0", 0, str(q), 0, "0", str(q * s), "0"] for at, q, s, c in zip(stamps, quote, share, close)]
        out[pair[:3] + "USDT"] = [r for i, r in enumerate(rows) if not (pair in short and i == 799 or pair in gone and i == 795)]
    return out


def ignite(rows, live=True, folder=None, names=(ETH, PAIR, BTC, BNB), rules=("点燃",)):
    """用这份公开小时线，名单里的币各走一遍进场，返回开多且标点燃的币。rows 是 None 就当接口断了，rules 是「撤下」里有的标签。"""
    bot, bot.dp = breaker(get_pair_dataframe=lambda *_: daily(0), current_whitelist=lambda: list(names))
    bot.config["撤下"] = dict.fromkeys(rules, {})
    asked = []
    def urlopen(url, timeout):
        asked.append(url)
        if rows is None: raise OSError("断了")
        return nullcontext(BytesIO(json.dumps(rows[url.split("symbol=")[1].split("&")[0]]).encode()))
    if not live:
        (folder / "taker").mkdir()
        for symbol, lines in rows.items():
            pd.DataFrame([(pd.Timestamp(r[0], unit="ms", tz="UTC"), float(r[4]), float(r[7]), float(r[10])) for r in lines[:-1]], columns=["date", "close", "quote", "buy"]).to_feather(folder / f"taker/{symbol}-1h.feather")
        bot.config.update(runmode=RunMode.BACKTEST, datadir=folder)
        bot.dp.get_pair_dataframe = lambda pair, frame, *_: daily(0) if frame == "1d" else pd.DataFrame(dict(date=[], open=[]))
    opened = []
    with patch.dict(type(bot)._taker.__globals__, urlopen=urlopen):
        for pair in names:
            bars = pd.DataFrame(dict(date=pd.date_range(end="2024-02-09 23:00", periods=110, freq="h", tz="UTC"), open=100., high=101., low=99., close=100., volume=1.))
            rows_in = bot.populate_entry_trend(bot.populate_indicators(bars, {"pair": pair}), {"pair": pair})
            assert not rows_in.enter_long.iloc[:-1].any()
            if rows_in.enter_long.iloc[-1]:
                assert rows_in.enter_tag.iloc[-1] == "点燃"
                opened.append(pair)
    assert len(asked) == len(set(asked)) <= (3 if live and "点燃" in rules else 0)  # 三个币并行取，每币每小时最多一次
    return opened


@pytest.mark.parametrize("rows,want", [
    (spark(), [ETH, BTC]), (spark([ETH, BTC, BNB]), [ETH, BTC, BNB]), (spark([BNB, BTC]), [BTC, BNB]),  # 两个币同时点燃才开，没点燃的不跟
    (spark([BTC]), []), (spark([]), []), (spark(low=True), []),  # 只有一个，或在均价下方，不开
    (spark(short=[BTC]), []), (spark(short=[BNB]), []), (spark(gone=[ETH]), []),  # 缺最后一根都不开，中间缺一根那个币算不出，剩一个也不开
    (None, []),  # 接口断了，不开也不抛错
])
def test_ignite(tmp_path, rows, want):
    assert ignite(rows) == want
    if rows: assert ignite(rows, False, tmp_path) == want  # 回测读文件，和实盘读接口同一个结果


@pytest.mark.parametrize("names", [[ETH], [BTC], [ETH, PAIR], [ETH, BTC], [ETH, BNB], [ETH, PAIR, BTC, BNB]])
@pytest.mark.parametrize("rules", [("点燃", "ETHBreak"), ("ETHBreak",), ()])
def test_ignite_list(tmp_path, names, rules):
    # 三个币的数据都齐，ETH 和 BTC 也都点燃了。开不开只看「撤下」里有没有「点燃」，和名单里还有谁无关，不然原生前视检查把名单砍成单币就误报。实盘和回测一样。
    want = [pair for pair in names if pair in (ETH, BTC) and "点燃" in rules]
    assert ignite(spark(), names=names, rules=rules) == ignite(spark(), False, tmp_path, names, rules) == want


def test_ignite_yields_to_breakout():
    # 同一根也创了 20 日新高的 ETH，归 ETHBreak，按它的办法出场。
    bot, bot.dp = breaker(current_whitelist=lambda: [ETH, PAIR, BTC, BNB], get_pair_dataframe=lambda *_: daily(close=90., end="2024-02-10"))
    bot.config["撤下"] = {"点燃": {}}
    with patch.dict(type(bot)._taker.__globals__, urlopen=lambda url, timeout: nullcontext(BytesIO(json.dumps(spark()[url.split("symbol=")[1].split("&")[0]]).encode()))):
        bars = pd.DataFrame(dict(date=pd.date_range(end="2024-02-09 23:00", periods=110, freq="h", tz="UTC"), open=89., high=101., low=88., close=[89.] * 109 + [101.], volume=1.))
        rows = bot.populate_entry_trend(bot.populate_indicators(bars, {"pair": ETH}), {"pair": ETH})
    assert rows.lit.iloc[-1] and rows.iloc[-1][["enter_long", "enter_tag"]].tolist() == [1, "ETHBreak"]


def test_ignite_exit():
    # 拿满 48 小时才平，止损不上移。
    start = pd.Timestamp("2024-01-26 05:00:07", tz="UTC")
    bot, _ = breaker()
    trade = SimpleNamespace(enter_tag="点燃", open_rate=100, date_entry_fill_utc=start, is_short=False, leverage=1, has_open_sl_orders=True)
    assert [bot.custom_exit(BTC, trade, start + pd.Timedelta(hours=h)) for h in (20, 47, 48)] == [None, None, "elapsed"]
    assert bot.custom_stoploss(BTC, trade, start, 130, .3) is None and bot.stoploss == -.05


def test_size():
    # 发得出去的最小数量：够最低名义，少一个步长就不够原生的下限。原生拿金额除以价格再截断，照样截到这个数。
    bot, bot.dp = breaker(current_whitelist=lambda: [ETH, PAIR], market=lambda pair: SPEC, funding_rate=lambda pair: {"markPrice": price})
    def lots(pair):
        floor = max(20, 0.001 * price) * 1.05 / 0.95  # 原生的下限，留了 5% 余量和 5% 止损
        stake = bot.custom_stake_amount(pair, None, price, floor, wallet, 1, "long")
        return amount_to_contract_precision(stake / price, 0.001, 4, 1), floor
    wallet = 1000
    assert [(price := p) and lots(ETH)[0] for p in (2211, 2200, 5000)] == [0.01, 0.01, 0.004]
    for price in np.arange(1000, 9000, 0.37):
        lot, floor = lots(ETH)
        assert lot * price >= 20 and (lot - 0.001) * price < floor, price
    # 原生下限够，截到 .009 却不到 20 U，补到 .010 要 22.21 U，超过可用上限。
    price, wallet = 2221, 22.2
    lot, floor = lots(ETH)
    assert floor <= wallet and amount_to_contract_precision(wallet / price, .001, 4, 1) * price < 20
    assert lot == 0
    price, wallet = 2211, 1000
    assert lots(PAIR)[0] == 0  # AAVE 的算法没动，不够名义照旧不开


# 复用合成盘口和它依赖的夹具，改名避开本文件的 desk。
from test_step import book, guard, desk as step_desk  # noqa: F401


@pytest.mark.parametrize("ask,mark,minimum,stake,amount", [(2211, 2211, .010, 23.2155, .010), (1580, 1538, .014, 284, .179)])
def test_eth_head_after_rounding(request, ask, mark, minimum, stake, amount):
    # 原生下限截断后按标记价不到 20 U。补一步后，高价就用这个最小数量，低价仍开两份。
    with patch("freqtrade.exchange.Exchange.check_time_offset"):
        market = request.getfixturevalue("step_desk")
    bot, market.price["now"] = market.bot, ask

    def size(tag="ETHBreak"):
        rate, money, leverage = bot.get_valid_enter_price_and_stake(ETH, None, bot.config["stake_amount"], "long", tag, None, "initial", None)
        assert (rate, leverage) == (ask, 1)
        return money, bot.exchange.amount_to_contract_precision(ETH, money / rate)

    with patch.object(bot.exchange, "fetch_funding_rate", return_value={"markPrice": mark}):
        assert size("点燃")[1] == minimum
        with patch.object(bot.strategy, "position_adjustment_enable", False):
            assert size()[1] == minimum
        assert size() == (stake, amount)
        with patch.object(bot.wallets, "get_available_stake_amount", return_value=22.2) as available:
            assert size() == (0, 0)  # 补一步再留半步的钱不够
            available.return_value = 100
            with patch.object(bot.wallets, "validate_stake_amount", wraps=bot.wallets.validate_stake_amount) as check:
                assert size()[0] == check.call_args.kwargs["stake_amount"] == min(stake, 100)
    with patch.object(bot.exchange, "fetch_funding_rate", return_value={"markPrice": 1400}):
        assert size() == (0, 0)  # 补一步还不够最低名义


@pytest.mark.parametrize("pair,step,least,low,high", [(ETH, .001, 20, 1000, 9000), (BTC, .001, 100, 20000, 200000), (BTC, .001, 50, 20000, 200000), (BNB, .01, 5, 200, 2000)])
def test_size_three(pair, step, least, low, high):
    # 三个币都开得出，而且是够最低名义的最小数量。
    spec = dict(active=True, contractSize=1, precision=dict(amount=step), limits=dict(amount=dict(min=step), cost=dict(min=least)))
    bot, bot.dp = breaker(current_whitelist=lambda: [pair], market=lambda _: spec, funding_rate=lambda _: {"markPrice": price})
    for price in np.linspace(low, high, 9973):
        floor = max(least, step * price) * 1.05 / 0.95
        lot = amount_to_contract_precision(bot.custom_stake_amount(pair, None, price, floor, 1000, 1, "long") / price, step, 4, 1)
        assert lot * price >= least and (lot - step) * price < floor, price


@pytest.mark.parametrize("tag,closes,price,stop", [
    ("ETHBreak", [104.99, 104], 104, None), ("ETHBreak", [105], 104, 100.2), ("ETHBreak", [105, 110, 107], 107, 104.5), ("ETHBreak", [], 120, None),
    ("ETHBreak", [110], 103, 103), ("FailedBounce", [130], 130, None), ("SP02", [130], 130, None)])
def test_stop(tag, closes, price, stop):
    # 开在 100。信号那根和还没收的那根都不算，价格冲高没收住也不算。跌穿新止损的，挂在现价上。
    start = pd.Timestamp("2024-01-26 05:00:07", tz="UTC")
    bars = pd.DataFrame(dict(date=pd.date_range("2024-01-26 04:00", periods=len(closes) + 2, freq="h", tz="UTC"), high=999., close=[200., *closes, 300.]))
    bot, bot.dp = breaker(get_analyzed_dataframe=lambda *_: (bars, None))
    trade = SimpleNamespace(enter_tag=tag, open_rate=100, date_entry_fill_utc=start, is_short=False, leverage=1, has_open_sl_orders=True)
    now = pd.Timestamp("2024-01-26 05:30", tz="UTC") + pd.Timedelta(hours=len(closes))
    got = bot.custom_stoploss(ETH, trade, now, price, price / 100 - 1)
    assert got is None if stop is None else price * (1 - got) == pytest.approx(stop, abs=.001) and got > 0
    # 满 20 小时只平旧标签。止损单没了，谁都平。
    assert [bot.custom_exit(ETH, trade, start + pd.Timedelta(hours=h)) for h in (19, 21, 999)] == ([None] * 3 if tag == "ETHBreak" else [None, "elapsed", "elapsed"])
    trade.has_open_sl_orders, trade.exit_side, trade.base_currency = False, "sell", "ETH"
    trade.select_order, bot.wallets = lambda *_, **__: None, SimpleNamespace(update=lambda: None, get_owned=lambda *_: 0.01)
    assert bot.custom_exit(ETH, trade, start + pd.Timedelta(hours=1)) == "uncovered"


def course(tmp_path, coin, path, drop=(), steps=False):
    # 按这条小时收盘价造一整套行情，返回跑原生命令的函数。默认关闭分步，「撤下」里去掉 drop 这几个标签。
    pair = coin + "/USDT:USDT"
    hours = pd.DataFrame(dict(date=pd.date_range("2024-01-01", periods=len(path), freq="h", tz="UTC"), close=path))
    hours["open"] = hours.close.shift(fill_value=100.)
    hours["high"], hours["low"], hours["volume"] = hours[["open", "close"]].max(axis=1), hours[["open", "close"]].min(axis=1), 1.
    # 一小时里从开盘直着走到收盘。
    part = np.arange(60) / 60
    line = np.concatenate([o + (c - o) * np.append(part, 1.) for o, c in zip(hours.open, hours.close)]).reshape(-1, 61)
    minutes = pd.DataFrame(dict(date=pd.date_range("2024-01-01", periods=60 * len(path), freq="min", tz="UTC"), open=line[:, :-1].ravel(), close=line[:, 1:].ravel(), volume=1.))
    minutes["high"], minutes["low"] = minutes[["open", "close"]].max(axis=1), minutes[["open", "close"]].min(axis=1)
    past = pd.DataFrame(dict(date=pd.date_range("2023-09-01", "2023-12-31", freq="D", tz="UTC"), open=100., high=100., low=100., close=100., volume=1.))
    days = pd.concat([past, hours.set_index("date").resample("D").agg(dict(open="first", high="max", low="min", close="last", volume="sum")).reset_index()], ignore_index=True)
    folder = tmp_path / "data/futures"
    folder.mkdir(parents=True)
    fee = pd.DataFrame(dict(date=pd.date_range("2024-01-01", periods=len(path) // 8 + 1, freq="8h", tz="UTC"), open=0., high=0., low=0., close=0., volume=0.))
    for name, frame in {"1h-futures": hours, "1h-mark": hours, "1m-futures": minutes, "1m-mark": minutes, "1d-futures": days, "1h-funding_rate": fee}.items():
        frame[["date", "open", "high", "low", "close", "volume"]].to_feather(folder / f"{coin}_USDT_USDT-{name}.feather")
    (static := tmp_path / "static.json").write_text(json.dumps({"pairlists": [{"method": "StaticPairList"}], "exchange": {"pair_whitelist": [pair]}}))
    production = json.loads(Path("user_data/config-production.public.json").read_bytes())
    production["position_adjustment_enable"] = steps
    for tag in drop: del production["撤下"][tag]
    (config := tmp_path / "config.json").write_text(json.dumps(production))
    def native(command, *more):
        return subprocess.check_output([sys.executable, __file__, command, "-c", config, "-c", static, "--userdir", str(tmp_path),
                                        "--strategy-path", "user_data/strategies", "--datadir", str(tmp_path / "data"), *more], env=dict(os.environ, COIN=coin), stderr=subprocess.STDOUT, text=True)
    return native, hours


def kindle(tmp_path, hours, fires):
    # 三个币的主动买数据都齐，fires 这几根上 ETH 和 BTC 一起点燃。
    (tmp_path / "data/taker").mkdir()
    lit = hours.index.isin(fires)
    for coin in "ETH", "BTC", "BNB":
        quote = np.where(lit & (coin != "BNB"), 200., 100.)
        hours[["date", "close"]].assign(quote=quote, buy=quote * np.where(lit, .9, .5)).to_feather(tmp_path / f"data/taker/{coin}USDT-1h.feather")


def clean(native, detail, some=()):
    """原生递归和前视都没有偏差。some 限定只查几笔。"""
    assert "recursive-verified 102 110 130" in native("recursive-analysis", "--timerange", "20240120-20240204", "--startup-candle", "102", "110", "130")
    table = native("lookahead-analysis", "--minimum-trade-amount", "1", *some, *detail)
    row, = (line for line in table.splitlines() if "BouncePair.py │" in line)
    assert [x.strip() for x in row.split("│")[3:7]][0] == "No" and [x.strip() for x in row.split("│")[5:7]] == ["0", "0"]


def test_eth_native(tmp_path):
    # 横盘 30 天，第 31 天突破，拿过 20 小时，涨到 120 后回落，止损跟到 114 走。随后突破到 125 再开仓，跌 5% 止损。
    path = [100.] * 24 * 30 + [100 + i for i in range(1, 21)] + [120.] * 30 + [116, 115, 113, 112, 125] + [118.] * 40
    native, _ = course(tmp_path, "ETH", path)
    detail = ["--timerange", "20240110-20240204", "--timeframe-detail", "1m", "--fee", "0.0005"]
    native("backtesting", "--cache", "none", "--export", "trades", *detail)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"]["BouncePair"]["trades"]
    assert len(trades) == 2
    assert {(t["pair"], t["is_short"], t["enter_tag"], t["leverage"]) for t in trades} == {(ETH, False, "ETHBreak", 1.0)}
    first = trades[0]
    assert (first["open_date"][:19], first["open_rate"], first["exit_reason"]) == ("2024-01-31 01:00:00", 101, "trailing_stop_loss")
    assert first["close_rate"] == pytest.approx(114, abs=.02) and first["trade_duration"] > 20 * 60
    second = trades[1]
    assert (second["open_date"][:19], second["open_rate"]) == ("2024-02-02 07:00:00", 125)
    assert (second["close_date"][:19], second["close_rate"], second["exit_reason"]) == ("2024-02-02 07:53:00", 118.75, "stop_loss")
    assert all(t["amount"] * t["open_rate"] >= 20 > (t["amount"] - 0.001) * t["open_rate"] * .9 for t in trades)
    clean(native, detail)


@pytest.mark.parametrize("steps", [False, True])
def test_eth_alone_native(tmp_path, steps):
    # 先点燃，两小时后才突破。关分步比较有无数据，开分步时两次都有数据，比较「撤下」里有无点燃。
    path = [100.] * 24 * 20 + [98.] * 24 * 11 + [99.5] * 2 + [101.] * 60
    runs = []
    for i in (0, 1):
        folder = tmp_path / str(i)
        native, hours = course(folder, "ETH", path, [] if steps and i else ["点燃"], steps)
        if steps or i: kindle(folder, hours, [24 * 31])
        native("backtesting", "--cache", "none", "--export", "trades", "--timerange", "20240110-20240203", "--timeframe-detail", "1m", "--fee", "0.0005")
        runs.append(load_backtest_stats(folder / "backtest_results")["strategy"]["BouncePair"]["trades"])
    assert runs[0] == runs[1] and [t["enter_tag"] for t in runs[0]] == ["ETHBreak"]


def test_btc_native(tmp_path):
    # 整条走原生：横盘 32 天后点燃一次，拿满 48 小时平，拿着的时候又点燃一次不再开，平了以后再点燃才开第二笔。
    fires = [24 * 32, 24 * 32 + 30, 24 * 32 + 60]
    path = [100.] * fires[0] + [101.] * 120
    native, hours = course(tmp_path, "BTC", path)
    kindle(tmp_path, hours, fires)
    detail = ["--timerange", "20240110-20240207", "--timeframe-detail", "1m", "--fee", "0.0005"]
    native("backtesting", "--cache", "none", "--export", "trades", *detail)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"]["BouncePair"]["trades"]
    begin = pd.Timestamp("2024-01-01", tz="UTC")
    assert [(t["enter_tag"], t["is_short"], pd.Timestamp(t["open_date"]), t["trade_duration"], t["exit_reason"]) for t in trades[:2]] == [
        ("点燃", False, begin + pd.Timedelta(hours=fires[0] + 1), 48 * 60, "elapsed"), ("点燃", False, begin + pd.Timedelta(hours=fires[2] + 1), 48 * 60, "elapsed")] and len(trades) == 2
    assert all(t["amount"] * t["open_rate"] >= 100 > (t["amount"] - 0.001) * t["open_rate"] * .9 for t in trades)
    clean(native, detail)


# D-01，登记见 #306。行情和盘口全是现造的。
SOL, HOUR = "SOL/USDT:USDT", 3600000
CROWD = ["SOLUSDT", "BTCUSDT", "ETHUSDT", *(f"C{i}USDT" for i in range(6))]


def crowd(n=3000, seed=7):
    """九个合约 n 根小时线的五张表：收盘、量、主动买入量、买卖两边挂单金额。"""
    rng, hours = np.random.default_rng(seed), pd.date_range("2024-01-01", periods=n, freq="h", tz="UTC", name="date")
    made = lambda x: pd.DataFrame(x, hours, CROWD)
    def slow(size):  # 会回头的随机走，挂单时厚时薄
        x = rng.normal(0, size, (n, 9))
        for i in range(1, n): x[i] += .97 * x[i - 1]
        return x
    v = made(np.exp(rng.normal(0, .5, (n, 9))) * np.linspace(3000, 1000, 9))
    return dict(c=made(100 * np.exp(rng.normal(0, .008, (n, 9)).cumsum(0))).round(2), v=v, b=v * rng.uniform(.3, .7, (n, 9)), d=made(1e6 * np.exp(slow(.1))), a=made(1e6 * np.exp(slow(.1))))


@pytest.fixture(scope="module")
def deep():
    return crowd()


def judged(tables):
    ways, _ = runpy.run_path("user_data/strategies/BouncePair.py")["deep_signals"](**tables)
    return ways


class Venue:
    """假的公开接口：全市场清单、日线、小时线和盘口日包，都从那五张表来。now 是现在开着的那根小时线。"""
    def __init__(self, tables):
        self.t, self.now, self.gone, self.asked, self.status = tables, 0, set(), [], 200
        self.ms = [int(x.timestamp() * 1000) for x in tables["c"].index]

    def get(self, url, params, timeout):
        self.asked.append((url, params))
        body, code = self.answer(url, params) if self.status == 200 else (b"", self.status)
        def raise_for_status():
            if code >= 400: raise OSError(code)
        return SimpleNamespace(status_code=code, headers={}, content=body, json=lambda: json.loads(body), raise_for_status=raise_for_status)

    def answer(self, url, q):
        if url.endswith("exchangeInfo"):
            return json.dumps(dict(symbols=[dict(symbol=s, status="TRADING", quoteAsset="USDT", contractType="TRADIFI_PERPETUAL" if s == "C5USDT" else "PERPETUAL") for s in CROWD])).encode(), 200
        if url.endswith("klines"):
            s, day = q["symbol"], q["interval"] == "1d"
            if (s, q["interval"]) in self.gone: return b"[]", 200
            lo, hi = max(0, (q.get("startTime", 0) - self.ms[0]) // HOUR), (min(self.now, q.get("endTime", self.now)) - self.ms[0]) // HOUR + 1
            if not day: hi = min(hi, lo + q["limit"])
            rows = list(zip(self.ms[lo:hi], *(self.t[k][s].values[lo:hi].tolist() for k in "cvb")))
            if day:
                sums = {}
                for t, c, v, _ in rows: sums[t // 86400000 * 86400000] = sums.get(t // 86400000 * 86400000, 0) + c * v
                rows = [(t, 0, 0, 0, x) for t, x in sums.items()][-q["limit"]:]
            return json.dumps([[r[0], "0", "0", "0", repr(r[1]), repr(r[2]), 0, repr(r[4] if day else 0), 0, repr(r[3]), "0", "0"] for r in rows]).encode(), 200
        symbol, date = url.split("/")[-1][:-4].split("-bookDepth-")
        at = int(pd.Timestamp(date, tz="UTC").timestamp() * 1000)
        assert at + 2 * 86400000 <= self.now, "日包次日才出，不许问还没出的"
        if (symbol, date) in self.gone or at + 71 * HOUR + 72 * HOUR < self.ms[0]: return b"", 404
        lines = ["timestamp,percentage,depth,notional"]
        for h in range(24):
            # 表里是推迟 72 小时以后的。每小时两张快照，均值正好是表里的数；两档以外的不许混进来。
            i = (at - self.ms[0]) // HOUR + h + 72
            for side, k in ((-1, "d"), (1, "a")):
                if 0 <= i < len(self.ms): lines += [f"{date} {h:02}:{m}:00,{pct},1,{x!r}" for m, scale in ((10, .5), (40, 1.5)) for pct, x in ((f"{side}.00", float(self.t[k][symbol].iloc[i]) * scale), (f"{side * 5}.00", 1.0))]
        import io, zipfile
        with zipfile.ZipFile(box := io.BytesIO(), "w") as pack: pack.writestr("x.csv", "\n".join(lines))
        return box.getvalue(), 200


def diver(tmp_path, venue, monkeypatch, stocked=0):
    """接着假接口的实盘读法，返回策略和「到第 i 根收完时，这个币进不进场」。stocked 根以前的盘口当作上次运行已存在本机。"""
    if stocked:
        lines = []
        for day in range(3, stocked // 24):
            for s in CROWD: lines.append(json.dumps([s, venue.ms[0] + (day - 3) * 24 * HOUR, np.c_[venue.t["d"][s].values[day * 24:day * 24 + 24], venue.t["a"][s].values[day * 24:day * 24 + 24]].tolist()]))
        (tmp_path / "盘口.jsonl").write_text("\n".join([*lines, '["SOLUSDT", 17']) + "\n")  # 末行是写到一半断掉的
    monkeypatch.setattr("time.sleep", lambda _: None)
    bot, bot.dp = breaker(current_whitelist=lambda: [SOL, BTC, ETH, PAIR])
    bot.config.update(user_data_dir=tmp_path)
    bot._web = venue
    def enter(i, pair=SOL, gather=True):
        venue.now = venue.ms[i] + HOUR
        if gather: bot.bot_loop_start(datetime.fromtimestamp(venue.now / 1000 + 2, UTC))
        if gather == "等": bot._job.join()  # 头一回补历史不止三秒
        bars = venue.t["c"].iloc[max(0, i - 499):i + 1]
        frame = pd.DataFrame(dict(date=bars.index.as_unit("ms"), open=100., high=100., low=100., close=bars[CROWD[0]].values, volume=1.))
        row = bot.populate_entry_trend(bot.populate_indicators(frame, {"pair": pair}), {"pair": pair}).iloc[-1]
        return row.enter_tag if row.get("enter_long") or row.enter_short else None
    return bot, enter


def test_deep_same_cells(tmp_path, monkeypatch, deep):
    # 实盘从接口和日包读，回测从文件读，逐格相同；重启以后盘口从本机接着用，不重下。一样是截到那一刻算的，也就没有偷看。
    ways, venue = judged(deep), Venue(deep)
    hits = [next(i for i, t in enumerate(deep["c"].index) if i > 2600 and t.hour % 8 == 0 and ways[key].loc[t].any()) for key in ("474", "490", "398")]
    bot, enter = diver(tmp_path, venue, monkeypatch, 2400)
    made = type(bot)._deep.__globals__["deep_signals"]
    for i in sorted({*hits, 2600, 2992}):
        at = deep["c"].index[i]
        got = enter(i, gather="等")
        live, vol = made(**bot._frames)
        whole, wide = made(**{k: x.iloc[:i + 1] for k, x in deep.items()})
        assert vol.index[-1] == at and vol.iloc[-1].reindex(CROWD).values == pytest.approx(wide.loc[at].values, rel=1e-9)
        assert all(live[k].iloc[-1].reindex(CROWD).tolist() == whole[k].loc[at].tolist() == ways[k].loc[at].tolist() for k in ways)
        for k in "cvbda": assert np.allclose(bot._frames[k][CROWD].iloc[-2000:], deep[k].iloc[i - 1999:i + 1], rtol=1e-12, atol=0)
        assert got == next((f"D-01.{k}" for k in ("474", "490", "398") if ways[k].loc[at, "SOLUSDT"]), None)
        assert enter(i, BTC, False) is None and enter(i, ETH, False) is None and enter(i, PAIR, False) is None  # 让给旧标签的四个币，有信号也不开
    asked = len([1 for url, _ in venue.asked if "bookDepth" in url])
    again, enter = diver(tmp_path, venue, monkeypatch)
    enter(2992, gather="等")
    assert again._ready == venue.ms[2992] and len([1 for url, _ in venue.asked if "bookDepth" in url]) - asked <= 9 * 6  # 只重问归档里没有的那几天
    for k in "da": assert pd.read_feather(tmp_path / "D-01" / f"{k}.feather").set_index("date")[CROWD].iloc[-1].tolist() == pytest.approx(deep[k].iloc[2992].tolist())


@pytest.mark.parametrize("hour,fault", [(17, ""), (21, ""), (23, ""), (17, "断了"), (17, "没存下")])
def test_deep_first_books(tmp_path, monkeypatch, deep, hour, fault):
    # 不在判单点启动，或判单点那次没成，头一回取齐就把盘口两张表存下，当天的回放能用；平时不重写、不多问，到判单点照旧更新。
    ways, venue, replay = judged(deep), Venue(deep), answers.replay
    day = next(i for i in range(2616, 2900, 24) if any(ways[k].iloc[i // 8:i // 8 + 3].any(axis=None) for k in ways))  # 这天有信号，比得出对错
    i, folder, (bot, enter) = day + hour, tmp_path / "D-01", diver(tmp_path, venue, monkeypatch, day)
    read = lambda k: pd.read_feather(folder / f"{k}.feather").set_index("date")
    if fault:  # 16:00 那个判单点没成，下一个小时补上
        if fault == "断了": venue.status = 500
        else: folder.write_text("")  # 目录建不出来
        enter(i - 1, gather="等")
        assert bot._ready == (None if fault == "断了" else venue.ms[i - 1]) and not folder.is_dir()  # 存不下不挡这一刻开仓
        if fault == "没存下": folder.unlink()
        venue.status, bot._pause = 200, 0
    enter(i, gather="等")
    assert bot._ready == venue.ms[i] and bot._pause == 0
    for k in "da":
        saved = read(k)
        assert saved.index[-1] == deep["c"].index[i] and len(saved) == 2494 and np.allclose(saved[CROWD].iloc[-2000:], deep[k].iloc[i - 1999:i + 1], rtol=1e-12, atol=0)

    def fetch(url, timeout):
        path, _, query = url.partition("?")
        return nullcontext(BytesIO(venue.get(path, {k: int(v) if v.isdigit() else v for k, v in (pair.split("=") for pair in query.split("&"))}, timeout).content))
    monkeypatch.setattr(replay, "urlopen", fetch)
    (home := tmp_path / "home").mkdir()
    assert replay.books(home, folder, deep["c"].index[day + 24])  # 次日 00:20 跑，比到零点为止
    again = judged({k: pd.read_feather(home / "D-01" / f"{k}.feather").set_index("date") for k in "cvbda"})
    for k in ways: assert again[k][CROWD].iloc[-3:].equals(ways[k].iloc[day // 8:day // 8 + 3])

    for j in range(i + 1, day + 25):  # 到下一个判单点为止
        before, asked = [(folder / f"{k}.feather").stat().st_mtime_ns for k in "da"], len(venue.asked)
        enter(j, gather="等")
        assert bot._ready == venue.ms[j]
        if j < day + 24:  # 一个合约一根小时线；跨日那次还要问一遍清单和日线，再预取九个日包
            assert len(venue.asked) - asked == (28 if j == day + 23 else 9) and [(folder / f"{k}.feather").stat().st_mtime_ns for k in "da"] == before
    for k in "da": assert read(k).index[-1] == deep["c"].index[day + 24] and read(k)[CROWD].iloc[-1].tolist() == pytest.approx(deep[k].iloc[day + 24].tolist())


@pytest.mark.parametrize("fault", ["", "没预取成", "日包没有"])
def test_deep_window(tmp_path, monkeypatch, deep, fault):
    # 01:00 UTC 判单要用新一天的盘口日包，主线程只等三秒，这里一个包要下五秒。提前一小时下好就赶得上；没下好、归档里没有，都不开。
    ways, venue, get = judged(deep), Venue(deep), Venue.get
    i, coin = next((i, s) for i, t in enumerate(deep["c"].index) if i > 2600 and t.hour == 0 for s in CROWD if s not in ("BTCUSDT", "ETHUSDT") and any(ways[k].loc[t, s] for k in ways))
    pair, day, at = coin[:-4] + "/USDT:USDT", venue.ms[i] - 72 * HOUR, deep["c"].index[i]
    bot, enter = diver(tmp_path, venue, monkeypatch, i - 48)
    held = lambda: {s for s, t in bot._book if t == day}
    enter(i - 2, pair, "等")
    assert bot._ready == venue.ms[i - 2] and not held()  # 只提前一小时
    if fault == "日包没有": venue.gone.add(("C2USDT", f"{pd.Timestamp(day, unit='ms'):%Y-%m-%d}"))
    if fault == "没预取成": venue.status = 500
    bot._saved = 0  # 逼它在包已到手、还没到用的时候做一次表
    assert enter(i - 1, pair, "等") is None
    early, frames, ready = held(), bot._frames, bot._ready
    venue.status, bot._pause = 200, 0

    def slow(url, params, timeout):
        if "bookDepth" in url: Event().wait(5)
        return get(venue, url, params, timeout)
    monkeypatch.setattr(venue, "get", slow)
    want = next(f"D-01.{k}" for k in ("474", "490", "398") if ways[k].loc[at, coin])
    assert enter(i, pair) == (None if fault else want)
    assert (bot._ready == venue.ms[i]) == (fault != "没预取成")
    bot._job.join()
    assert bot._ready == venue.ms[i] and enter(i, pair, False) == (None if fault else want)  # 过了三秒才到齐，这一刻也不补开
    if fault != "没预取成":
        assert early == {*CROWD} and ready == venue.ms[i - 1] and max(t for _, t in bot._book) == day
        for k in "da":  # 包到手了也不提前用：表只到前一根，值是 72 小时前的
            assert frames[k].index[-1] == deep["c"].index[i - 1] and np.allclose(frames[k][CROWD].iloc[-2000:], deep[k].iloc[i - 2000:i], rtol=1e-12, atol=0)


@pytest.mark.parametrize("fault", ["缺最后一根", "限流", "断了", "日包没有", "没有名单外的币"])
def test_deep_lack(tmp_path, monkeypatch, deep, fault):
    # 料没取到的那一刻不开仓，不抛错，最多等三秒；手里的仓照常到时平。
    ways, venue = judged(deep), Venue(deep)
    i = next(i for i, t in enumerate(deep["c"].index) if i > 2600 and t.hour % 8 == 0 and any(ways[k].loc[t, "SOLUSDT"] for k in ways))
    bot, enter = diver(tmp_path, venue, monkeypatch, i - 48)
    if fault == "日包没有": venue.gone.add(("C1USDT", f"{deep['c'].index[i] - pd.Timedelta(hours=72):%Y-%m-%d}"))
    if fault != "没有名单外的币": assert enter(i - 1, gather="等") is None and bot._ready == venue.ms[i - 1]
    if fault == "缺最后一根": venue.gone.add(("C1USDT", "1h"))
    if fault == "限流": venue.status = 429
    if fault == "断了": venue.status = 500
    if fault == "没有名单外的币":
        bot.dp.current_whitelist = lambda: [ETH, PAIR, BTC, BNB]
    begin = datetime.now()
    assert enter(i) is None and (datetime.now() - begin).total_seconds() < 20
    if fault == "没有名单外的币": assert not venue.asked and bot._job is None  # 名单里没有 D-01 的币，一次都不问
    if fault == "限流":
        bot._job.join()
        count = len(venue.asked)
        enter(i)
        assert len(venue.asked) == count and bot._pause > datetime.now().timestamp() + 3000  # 没说停多久，停一小时
    trade = SimpleNamespace(enter_tag="D-01.474", open_rate=100, date_entry_fill_utc=pd.Timestamp("2024-01-26 01:00:07", tz="UTC"), is_short=True, has_open_sl_orders=True)
    bot.dp.get_analyzed_dataframe = lambda *_: (pd.DataFrame(dict(date=[], close=[])), None)
    assert [bot.custom_exit(SOL, trade, trade.date_entry_fill_utc + pd.Timedelta(hours=h), current_rate=100) for h in (24, 25)] == [None, "追踪回撤"]


@pytest.mark.parametrize("key,short,path,want", [
    # 每 8 小时判一次，path 是各判单点的价，宽度 vol 1%：474 是 2.83%，另两条 4.9%。want 是第几个点、为什么平。
    ("474", True, [97, 98, 99.9], (3, "追踪回撤")), ("474", True, [97, 96, 96], (3, "追踪回撤")), ("474", True, [97, 99.9], (2, "追踪回撤")), ("474", True, [102.8, 97], (None, None)), ("474", True, [102.9], (1, "追踪回撤")),
    ("398", True, [100] * 8, (None, None)), ("398", True, [100] * 9, (9, "追踪回撤")), ("398", True, [96, 100.8], (None, None)), ("398", True, [96, 101], (2, "追踪回撤")),
    ("490", False, [107.3], (None, None)), ("490", False, [107.4], (1, "止盈止损")), ("490", False, [96.4], (None, None)), ("490", False, [96.3], (1, "止盈止损")), ("490", False, [100] * 5, (None, None)), ("490", False, [100] * 6, (6, "止盈止损"))])
def test_deep_exit(key, short, path, want):
    start, notes = pd.Timestamp("2024-01-26 01:00:07", tz="UTC"), {}
    bars = pd.DataFrame(dict(date=pd.date_range(end="2024-01-26 00:00", periods=400, freq="h", tz="UTC"), close=100., vol=.01))
    bot, bot.dp = breaker(get_analyzed_dataframe=lambda *_: (bars, None))
    trade = SimpleNamespace(enter_tag="D-01." + key, open_rate=100, date_entry_fill_utc=start, is_short=short, entry_side="sell" if short else "buy", has_open_sl_orders=True,
                            get_custom_data=lambda k, default=None: notes.get(k, default), set_custom_data=notes.__setitem__)
    bot.order_filled(SOL, trade, SimpleNamespace(ft_order_side=trade.entry_side), start)
    assert notes == dict(wide=pytest.approx(.01 * {"474": 8, "490": 24, "398": 24}[key] ** .5))
    ask = lambda hours, price: (bars.__setitem__("date", bars.date + (start.floor("h") + pd.Timedelta(hours=hours - 1) - bars.date.iloc[-1])), bot.custom_exit(SOL, trade, start + pd.Timedelta(hours=hours), current_rate=price))[1]
    assert ask(0, 100) is None and ask(1, 200) is None  # 不在判单点，价再离谱也不判，那是止损单的事
    for n, price in enumerate(path, 1):
        go = ask(8 * n, price)
        assert go == ask(8 * n, 100)  # 同一点只判一次，要平就一直报
        if go: break
    assert (n, go) == want if go else want == (None, None)


def test_deep_stop():
    # 25% 只给 D-01，由原生在进场成交那一次放宽；重启不改回去，价格再走也不动。别的标签还是 5%。
    from freqtrade.resolvers import StrategyResolver
    init_db("sqlite://")
    bot = StrategyResolver.load_strategy(dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.DRY_RUN, strategy_path="user_data/strategies", user_data_dir=Path("."), candle_type_def="futures"))
    bot.dp = SimpleNamespace(get_analyzed_dataframe=lambda *_: (pd.DataFrame(dict(date=pd.to_datetime([], utc=True), close=[])), None))
    assert (bot.stoploss, bot.startup_candle_count) == (-.05, 102)
    now = datetime(2024, 1, 26, 1, tzinfo=UTC)
    for tag, short, stop in ("D-01.474", True, 125), ("D-01.490", False, 75), ("D-01.398", True, 125), ("点燃", False, 95), ("SP02", True, 105), ("ETHBreak", False, 95):
        trade = Trade(pair=SOL, exchange="binance", enter_tag=tag, is_short=short, is_open=True, amount=.1, stake_amount=10, open_rate=100, leverage=1, fee_open=.0005, fee_close=.0005, open_date=now,
                      trading_mode="futures", price_precision=.01, precision_mode=4, precision_mode_price=4)
        trade.orders.append(Order(ft_order_side=trade.entry_side, ft_pair=SOL, ft_is_open=False, ft_amount=.1, ft_price=100, order_id=tag, status="closed", filled=.1, average=100, cost=10, order_filled_date=now))
        trade.adjust_stop_loss(100, bot.stoploss, initial=True)
        Trade.session.add(trade)
        Trade.commit()
        bot.ft_stoploss_adjust(100.3, trade, now, 0, 0, after_fill=True)
        assert trade.stop_loss == pytest.approx(stop, abs=.011) and trade.initial_stop_loss_pct == -.05, tag
        kept = trade.stop_loss
        Trade.stoploss_reinitialization(bot.stoploss)
        for price in 90, 104: bot.ft_stoploss_adjust(price, trade, now, 0, 0)
        assert trade.stop_loss == kept, tag


@pytest.mark.parametrize("step,least,low,high", [(.01, 5, 20, 400), (.001, 5, 100, 6000), (.1, 5, .5, 80), (1, 5, .001, 9)])
def test_deep_size(step, least, low, high):
    # 名单里每种步长都开得出，而且是够最低名义的最小数量。旧标签在同一个币上的算法没动。
    spec = dict(active=True, contractSize=1, precision=dict(amount=step), limits=dict(amount=dict(min=step), cost=dict(min=least)))
    bot, bot.dp = breaker(current_whitelist=lambda: [SOL], market=lambda _: spec, funding_rate=lambda _: {"markPrice": price})
    for price in np.geomspace(low, high, 4001):
        floor = max(least, step * price) * 1.05 / 0.95
        stake = bot.custom_stake_amount(SOL, None, price, floor, 1000, 1, "short", entry_tag="D-01.474")
        lot = amount_to_contract_precision(stake / price, step, 4, 1)
        assert lot * price >= least and (lot - step) * price < floor, price


def test_deep_list():
    # 名单里 D-01 的币和旧标签的四个不重；同一刻撞上，次序照登记。
    names = json.loads(Path("user_data/config-production.public.json").read_bytes())["exchange"]["pair_whitelist"]
    assert names[:4] == [ETH, PAIR, BTC, BNB] and len({*names}) == len(names) == 19
    bot, _ = breaker()
    on = pd.DataFrame({"date": pd.date_range("2024-01-01", periods=4, freq="h", tz="UTC"), "entry": False, "fb": False, "lit": False, "volume": 1, "474": [True, False, False, False], "490": [True, True, False, False], "398": [True, True, True, False]})
    rows = bot.populate_entry_trend(on, {"pair": SOL})
    assert rows[["enter_long", "enter_short"]].values.tolist() == [[0, 1], [1, 0], [0, 1], [0, 0]] and rows.enter_tag.tolist()[:3] == ["D-01.474", "D-01.490", "D-01.398"]


def test_deep_native(tmp_path):
    # 整条走原生：开仓的钟点、方向、标签和算出来的信号一致，最小仓，止损 25%，递归和前视没有偏差。
    tables = crowd(2100)
    native, hours = course(tmp_path, "SOL", tables["c"].SOLUSDT.tolist())
    (tmp_path / "data/D-01").mkdir()
    for k, x in tables.items(): x.reset_index().to_feather(tmp_path / f"data/D-01/{k}.feather")
    detail = ["--timerange", "20240110-20240327", "--timeframe-detail", "1m", "--fee", "0.0005"]
    native("backtesting", "--cache", "none", "--export", "trades", *detail)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"]["BouncePair"]["trades"]
    ways, busy, want = judged(tables), pd.Timestamp(0, tz="UTC"), []
    done = {pd.Timestamp(t["open_date"]): pd.Timestamp(t["close_date"]) for t in trades}
    for at in ways["474"].index:
        key = next((k for k in ("474", "490", "398") if ways[k].loc[at, "SOLUSDT"]), None)
        if key and at + pd.Timedelta("1h") >= busy and at + pd.Timedelta("1h") in done:
            want.append((at + pd.Timedelta("1h"), "D-01." + key, key != "490"))
            busy = done[at + pd.Timedelta("1h")]
        else:
            assert not key or at + pd.Timedelta("1h") <= busy or at >= ways["474"].index[-2], at  # 该开的都开了
    assert [(pd.Timestamp(t["open_date"]), t["enter_tag"], t["is_short"]) for t in trades] == want and len(want) >= 5
    assert all(t["amount"] * t["open_rate"] >= 5 > (t["amount"] - .01) * t["open_rate"] * .9 and t["exit_reason"] in ("追踪回撤", "止盈止损", "force_exit") for t in trades)
    assert all(t["stop_loss_ratio"] < -.2 for t in trades)
    clean(native, detail, ["--targeted-trade-amount", "4"])


# #284 的中止条件。交易库落在盘上，每问一次都换一个新的策略实例，等于每次都重启过。
class Desk:
    def __init__(self, folder, monkeypatch):
        self.folder, self.root, self.now = folder, folder / "risk", START
        (self.root / "events").mkdir(parents=True)
        monkeypatch.setattr("time.time", lambda: self.now)
        self.config = dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.LIVE, user_data_dir=folder)
        self.config["撤下"]["量成本"] = COST_RULE
        self.reopen()  # 起算
        self.now += 86400 * 5

    def reopen(self):
        init_db(f"sqlite:///{self.folder}/trades.sqlite")
        bot = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](self.config)
        bot.bot_loop_start(datetime.fromtimestamp(self.now, UTC))
        return bot

    def trade(self, native="-0.01", gap=None, tag="量成本", is_open=False, cost=10):
        opened = datetime.fromtimestamp(START + 7200, UTC)
        row = Trade(pair=PAIR, exchange="binance", strategy="BouncePair", enter_tag=tag, is_short=True, is_open=is_open, amount=0.1, stake_amount=10,
                    open_rate=100, trading_mode="futures", leverage=1, fee_open=0.0005, fee_close=0.0005, open_date=opened,
                    close_profit_abs=None if is_open else float(native),
                    orders=[Order(ft_order_side="sell", ft_pair=PAIR, ft_is_open=False, ft_amount=0.1, ft_price=100, order_id=str(len(Trade.get_trades([]).all())),
                                  status="closed", filled=0.1, average=100, cost=cost, order_filled_date=opened)])
        Trade.session.add(row)
        Trade.commit()
        if gap is not None:
            net = str(Decimal(native) - Decimal(gap))
            (self.root / f"cost-{row.id}.json").write_text(json.dumps({"净额": net, "原生": native}))
        return row.id

    def replay(self, day, wrong=1, late=0, diff="该开没开", where="两份"):
        name = f"replay-{day}"
        if where != "提醒":
            (self.root / f"{name}.json").write_text(json.dumps([dict(tag="量成本", diff=diff)]))
        if where != "报告":
            (self.root / "events" / f"{name}.json").write_text(json.dumps(dict(id=name, kind="replay", reason=f"不符 {wrong} 笔，收线后超过 30 秒才发单 {late} 笔")))
        return name

    def clear(self, name, *folders):
        self.config.setdefault("核清", {})[name] = hashlib.sha256(b"".join((f / f"{name}.json").read_bytes() for f in folders or [self.root])).hexdigest()

    def allowed(self):
        # 依次为「量成本」、另两个老标签。
        bot = self.reopen()
        with (self.root / ".writer").open("w+b", 0) as owner:
            owner.write(b"9999999999")
            fcntl.flock(owner, fcntl.LOCK_EX)
            return [bot.confirm_trade_entry(PAIR, "short", 100, 0.1, "market", None, entry_tag=tag) for tag in ("量成本", "SP02", "FailedBounce")]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    return Desk(tmp_path, monkeypatch)


GO, STOP = [True, True, True], [False, True, True]


@pytest.mark.parametrize("gap,want", [
    ("0", GO), ("0.0001", GO), ("-0.0001", GO), ("0.00010001", STOP), ("-0.00010001", STOP), ("0.0002", STOP), ("-0.0002", STOP), ("NaN", STOP), (None, STOP)])
def test_cost_gap(desk, gap, want):
    # 恰好 0.0001 不停，正负超出都停，还没核账也不开下一笔。老标签照开。
    desk.trade(gap="0")
    desk.trade(gap=gap)
    assert desk.allowed() == want
    if gap is None:  # 核账补上，自己就续
        (desk.root / "cost-2.json").write_text(json.dumps({"净额": "-0.01", "原生": "-0.01"}))
        assert desk.allowed() == GO


# 每笔依次是原生盈亏、核差、入场成交额，实付净额是原生减核差。前六行是大将军的边界反例。
@pytest.mark.parametrize("trades,want", [
    ([("-0.51", "0", 10)] * 3, STOP),  # 恰到 -1530
    ([("-0.50999999", "0", 10)] * 3, GO),  # 差一点没到
    ([("-0.50999999", "0.00000001", 10)] * 3, STOP),  # 原生没到，实付恰到
    ([("-0.50999999", "0.00000002", 10)] * 3, STOP),  # 原生没到，实付越线
    ([("-0.50999999", "0.00010001", 10)] * 3, STOP),  # 核差超出，没核清
    ([("-0.51", "-0.00000001", 10)] * 3, GO),  # 原生到了，实付没到
    ([("-1.5299", "0.0001", 10)], STOP),  # 核差恰好用满容差，照样算到线
    ([("-1.53", "-0.0001", 10)], GO),
    ([("-1.5299", "0.0001", 10), ("5", "0", 10)], STOP),  # 越线后赚回来也不再开
    ([("5", "0", 10), ("-1.5299", "0.0001", 10)], GO),  # 先赚后亏，累计从没到线
    ([("-1.53", "0", 10.0004)], GO),  # 原生入场价按价格精度取整，成交额照交易所的
    ([("-1.53", "0", 9.9996)], STOP),
    ([("0.0438", "0", 8.52), ("-0.1036", "0", 8.52), ("-1.24376", "0", 8.52)], STOP),  # 单笔除不尽，合计恰到，Decimal 会差一丝放行
    ([("-0.01", "0", None)], STOP), ([("-0.01", "0", 0)], STOP)])  # 没有成交额，不明就不开
def test_cost_realized(desk, trades, want):
    for native, gap, cost in trades:
        desk.trade(native, gap, cost=cost)
    assert desk.allowed() == desk.allowed() == want  # 每问一次都重启过


def test_cost_realized_cleared(desk):
    # 核清只认下那一笔的差，不重置累计。没到线的续上，按实付到了线的，核清、补录、赚回来都不续。
    desk.trade("-1", "0.02")  # 实付 -1020
    assert desk.allowed() == STOP
    desk.clear("cost-1")
    assert desk.allowed() == GO
    desk.trade("-0.49", "0.02")  # 实付再 -510，恰到线。原生合计只有 -1490
    assert desk.allowed() == STOP
    desk.clear("cost-2")
    assert desk.allowed() == desk.allowed() == STOP
    for number, net in (1, "-1.02"), (2, "-0.51"):  # 原生修成和实付一样，也还是到线
        Trade.get_trades([Trade.id == number]).first().close_profit_abs = float(net)
        Trade.commit()
        (desk.root / f"cost-{number}.json").write_text(json.dumps({"净额": net, "原生": net}))
    assert desk.allowed() == STOP
    desk.trade("5", "0")
    assert desk.allowed() == STOP


def test_cost_realized_other_tags(desk):
    # 老标签照旧按原生账算，不看实付文件，也不和「量成本」合着算。
    desk.trade("-1.5299", "0.0001", tag="SP02", cost=None)
    assert desk.allowed() == GO
    desk.trade("-0.0001", tag="SP02", cost=None)
    desk.trade("-1.5299", "0.0001")
    assert desk.allowed() == [False, False, True]


def test_cost_gap_other_tag(desk):
    # 老标签没有实付文件，也照旧开，不多一道门槛。
    desk.trade(tag="SP02")
    desk.trade(tag="FailedBounce")
    assert desk.allowed() == GO


def test_cost_gap_cleared(desk):
    # 停了以后重启、原生改了旧账都不自己续。核清才续，已用的笔数和起算时间不动。
    desk.trade(gap="0.0002")
    assert desk.allowed() == desk.allowed() == STOP
    trade = Trade.get_trades([Trade.id == 1]).first()
    trade.close_profit_abs = -0.0102
    Trade.commit()
    assert desk.allowed() == STOP
    desk.config["核清"] = {"cost-1": "0" * 64}
    assert desk.allowed() == STOP
    desk.clear("cost-1")
    assert desk.allowed() == GO
    Trade.get_trades([Trade.id == 1]).first().close_profit_abs = -0.5  # 核清的是那一次的差，后来又变了不算
    Trade.commit()
    assert desk.allowed() == STOP
    Trade.get_trades([Trade.id == 1]).first().close_profit_abs = -0.01
    Trade.commit()
    (desk.root / "halt").touch()
    assert desk.allowed() == [False] * 3
    (desk.root / "halt").unlink()
    for _ in range(16):
        desk.trade(gap="0")
    assert desk.allowed() == GO  # 用了 17 笔，还剩 1 笔
    now, desk.now = desk.now, START + WEEKS
    assert desk.allowed() == STOP  # 14 天从头算，停的日子也算在内
    desk.now = now
    desk.trade(gap="0")
    assert desk.allowed() == STOP


@pytest.mark.parametrize("day,change,want", [
    ("2026-09-02", {}, STOP), ("2026-09-02", dict(where="报告"), STOP), ("2026-09-02", dict(where="提醒"), STOP),
    ("2026-09-02", dict(diff="", wrong=0, late=1), GO),  # 只是发单慢
    *(("2026-09-02", dict(diff=diff, where="报告"), GO) for diff in ("", "denied", "缺钱", "仓满", "未知：没有这一刻的实盘日志")),
    ("2026-09-02", dict(diff="未知：没有这一刻的实盘日志"), STOP),  # 重跑成了未知，先前报过的不符还在
    ("2026-08-31", {}, GO), ("2026-09-01", {}, STOP)])  # 9 月 1 日零点起算，之前的不管
def test_cost_replay(desk, day, change, want):
    name = desk.replay(day, **change)
    assert desk.allowed() == desk.allowed() == want
    if want == STOP and change == {}:
        desk.clear(name, desk.root, desk.root / "events")
        assert desk.allowed() == GO
        other = desk.replay("2026-09-03")  # 核清一天不放过另一天
        assert desk.allowed() == STOP
        desk.clear(other, desk.root, desk.root / "events")
        assert desk.allowed() == GO
        desk.replay(day, wrong=2)  # 证据变了要重新核
        assert desk.allowed() == STOP


# 回放测试里每种不符、报不报提醒，各取头一例，新加的种类自己进来。
import test_replay as answers  # 放在这里：本文件当脚本跑时到上面就退出了，那时找不到 ops
KINDS = {}
for case in answers.test_replay.pytestmark[0].args[1]:
    case = getattr(case, "values", case)
    for row in case[1] or []:
        KINDS.setdefault((row[0], case[2]), case)


@pytest.mark.parametrize("live,rows,event,env", KINDS.values(), ids=[f"{kind}-{event}" for kind, event in KINDS])
def test_cost_replay_same_words(tmp_path, live, rows, event, env):
    wrong = sum(r[0] not in ("", "denied", "缺钱", "仓满") and not r[0].startswith("未知") for r in rows)
    if event and not wrong:  # 只有迟到提醒时，用原回放核实没有误报不符。
        answers.test_replay(tmp_path, live, rows, event, env)
    else:
        risk, name = tmp_path / "risk", "replay-2026-04-26.json"
        (risk / "events").mkdir(parents=True)
        (risk / name).write_text(json.dumps([dict(diff=r[0]) for r in rows]))
        if event: (risk / "events" / name).write_text(json.dumps(dict(reason=f"不符 {wrong} 笔")))
    bot = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](dict(user_data_dir=tmp_path, runmode=None))
    assert bot._replayed(0) == (not wrong)


@pytest.mark.parametrize("folder", ["", "events"])
def test_cost_replay_unreadable(desk, folder):
    (desk.root / folder / "replay-2026-09-02.json").write_text("[{")
    assert desk.allowed() == STOP


def test_cost_exit_when_stopped(desk):
    # 停开以后，手里的仓照常到时平，止损没了照常立即平。
    desk.trade("-1.5299", "0.0001")  # 实付到线
    assert desk.allowed() == STOP
    desk.trade(gap="0.0002")
    desk.replay("2026-09-02")
    number = desk.trade(is_open=True)
    assert desk.allowed()[0] is False
    bot, trade = desk.reopen(), Trade.get_trades([Trade.id == number]).first()
    opened = datetime.fromtimestamp(START + 7200, UTC)
    with patch.object(Trade, "has_open_sl_orders", True):
        assert [bot.custom_exit(PAIR, trade, opened + pd.Timedelta(minutes=m)) for m in (59, 60)] == [None, "elapsed"]
    assert bot.custom_exit(PAIR, trade, opened) == "uncovered"


@pytest.mark.parametrize("exact,middle,last,reached,later", [
    (True, -510, 120, False, False),  # 恰到 -2550，后平的赚回到 -2430
    (False, -510, 120, False, False),  # 盈亏由原生按成交价和手续费算，越过线再赚回来
    (True, -509, 120, True, True),  # 差 1 基点没到线，照开
    (True, 600, -510, True, True)])  # 先平的赚了，累计从没到线，照开。照开仓先后加会误停
def test_ignite_stop(desk, exact, middle, last, reached, later):
    # ETH 先亏四笔。BTC 先开、最后平，BNB 后开、先平。按平仓先后累加，第一次到线就停，赚回来、重启都不再开，手里的仓照常走。
    desk.now, begin = START + 86400 * 14, datetime.fromtimestamp(START, UTC)
    def fill(trade, side, hour, price):
        trade.orders.append(Order(ft_order_side=side, ft_pair=trade.pair, ft_is_open=False, ft_amount=trade.amount, ft_price=price, order_id=f"{side}{hour}", status="closed",
                                  filled=trade.amount, average=price, cost=trade.amount * price, order_filled_date=begin + pd.Timedelta(hours=hour)))
    def enter(pair, hour):
        amount, price = {ETH: (.014, 1600), BTC: (.002, 48000), BNB: (.02, 450)}[pair]
        trade = Trade(pair=pair, exchange="binance", strategy="BouncePair", enter_tag="点燃", is_short=False, is_open=True, amount=amount, stake_amount=amount * price, open_rate=price,
                      trading_mode="futures", leverage=1, fee_open=.0005, fee_close=.0005, open_date=begin + pd.Timedelta(hours=hour))
        fill(trade, "buy", hour, price)
        Trade.session.add(trade)
        Trade.commit()
        return trade.id
    def leave(number, hour, bp):
        trade = Trade.get_trades([Trade.id == number]).first()
        price = round(trade.open_rate * (1 + bp / 10000), 2)
        fill(trade, "sell", hour, price)
        trade.close(price, show_msg=False)
        if exact: trade.close_profit_abs = float(Decimal(str(trade.amount)) * Decimal(str(trade.open_rate)) * bp / 10000)
        Trade.commit()
    def allowed():
        bot = desk.reopen()
        with (desk.root / ".writer").open("w+b", 0) as owner:
            owner.write(b"9999999999")
            fcntl.flock(owner, fcntl.LOCK_EX)
            return [bot.confirm_trade_entry(BNB, "long", 450, .02, "market", None, entry_tag=tag) for tag in ("点燃", "ETHBreak")]
    for k in range(4): leave(enter(ETH, 5 + 49 * k), 10 + 49 * k, -510)
    held = enter(BTC, 205)
    assert allowed() == [True, True]
    leave(enter(BNB, 208), 214, middle)
    assert allowed() == [reached, True]
    bot, trade = desk.reopen(), Trade.get_trades([Trade.id == held]).first()
    with patch.object(Trade, "has_open_sl_orders", True):
        assert [bot.custom_exit(BTC, trade, begin + pd.Timedelta(hours=205 + h)) for h in (47, 48)] == [None, "elapsed"]
    assert bot.custom_exit(BTC, trade, begin + pd.Timedelta(hours=206)) == "uncovered"
    leave(held, 253, last)
    assert allowed() == allowed() == [later, True]


def test_cost_recheck_before_send(desk, monkeypatch):
    # 确认以后、发单之前才查出不符，临发的那次复核也要拦住。
    monkeypatch.setattr(PairLocks, "timeframe", "1h")
    desk.trade(gap="0")
    bot, entry = desk.reopen(), (PAIR, "short", datetime.fromtimestamp(desk.now, UTC), "量成本")
    with (desk.root / ".writer").open("w+b", 0) as owner:
        owner.write(b"9999999999")
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert bot._permitted(entry)
        desk.replay("2026-09-02")
        assert not bot._permitted(entry)
