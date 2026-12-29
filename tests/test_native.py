"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。"""
import fcntl, json, os, runpy, subprocess, sys
from pathlib import Path
from types import SimpleNamespace
from datetime import UTC, datetime
from decimal import Decimal
from freqtrade.persistence import Order, Trade, init_db
from unittest.mock import patch
from ccxt.async_support import binance
from freqtrade.data.btanalysis import load_backtest_stats
from freqtrade.data.converter import ohlcv_fill_up_missing_data
from freqtrade.enums import RunMode
from freqtrade.main import main
import numpy as np, pandas as pd, pytest
from freqtrade.exchange import amount_to_contract_precision


def test_native(tmp_path):
    config = Path("user_data/config-production.public.json")
    production = json.loads(config.read_bytes())
    strategy, pairlists = production["strategy"], production["pairlists"]
    # 防合约临近下架还开新仓。过滤必须在，且排在静态清单之后。
    assert [p["method"] for p in pairlists] == ["StaticPairList", "DelistFilter"]
    assert strategy == "BouncePair"
    args = ["-c", config, "--userdir", str(tmp_path)]
    subprocess.run([sys.executable, "-m", "freqtrade", "show-config", *args], check=True)
    args += ["--strategy-path", "user_data/strategies"]
    names = subprocess.check_output([sys.executable, "-m", "freqtrade", "list-strategies", "-1", *args], text=True)
    assert names.splitlines().count(strategy) == 1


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
    # test_eth_native、test_btc_native 明说要哪个才换，别的（test_adverse 也借这里）都是 AAVE。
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
@pytest.mark.parametrize("tags,at,trades,allowed", [
    *((("甲", "乙"), *case) for case in CASES),
    # 同一策略不同步合着算，满 15 笔、累计到 -2550 一起停，不连累别的标签。
    *((("ETHBreak.追", "ETHBreak.满", "甲"), YEAR - 1, *case) for case in (([(0, None)], [True, True, True]), ([WIN, (1, *WIN[1:])] * 7, [True, True, True]), ([WIN, (1, *WIN[1:])] * 7 + [WIN], [False, False, True]),
                                                                    ([A, B, A], [True, True, True]), ([A, (1, *B[1:]), A, B], [False, False, True]), ([(2, *A[1:]), (2, *B[1:])], [True, True, False]))),
    (("ETHBreak.追", "ETHBreak"), YEAR, [], [False, False])])
def test_trial(tmp_path, monkeypatch, tags, at, trades, allowed):
    (root := tmp_path / "risk").mkdir()
    monkeypatch.setattr("time.time", lambda: START + at)
    init_db("sqlite://")
    bot = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](
        dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.LIVE, user_data_dir=tmp_path))
    bot.config["撤下"]["ETHBreak"].update(天=365, 笔=15)
    bot.config["撤下"] |= dict.fromkeys(("甲", "乙"), {"天": 365, "基点": -1530, "笔": 9})  # 只考算法，不绑哪个策略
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
    with (root / ".writer").open("w+b", 0) as owner:
        owner.write(b"9999999999")
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert [bot.confirm_trade_entry(PAIR, "short", 100, 0.1, "market", None, entry_tag=tag) for tag in tags] == allowed


def test_production_eth_closed(tmp_path, monkeypatch, request):
    # 平仓后即使守护放行、突破信号又出现，低于 1650 也不再开。
    from freqtrade.resolvers import StrategyResolver
    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    bot = StrategyResolver.load_strategy(dict(config, runmode=RunMode.LIVE, strategy_path="user_data/strategies", user_data_dir=tmp_path, candle_type_def="futures"))
    request.getfixturevalue("guard").until(9999999999)
    for at in (START, START + 86400):
        monkeypatch.setattr("time.time", lambda: at)
        now = datetime.fromtimestamp(at, UTC)
        bot.bot_loop_start(now)
        assert not bot._trial("ETHBreak")
        for price in (1588, 1600, 1649.99, 1650):
            assert not bot.confirm_trade_entry(ETH, "long", price, .014, "market", now, entry_tag="ETHBreak")
    assert bot.position_adjustment_enable is False and "分步" not in config
    assert config["撤下"]["ETHBreak"]["天"] == 0


@pytest.mark.parametrize("fills,qty,kept,tick,close,want", [
    ([(1565.51, .014)], .014, 1487.88, .001, 1557.12, 1487.88),
    ([(1565.51, .014)], .014, 1487.88, .01, 1800., 1487.88),
    ([(1600, .178), (1700, -.089)], .089, 1603.2, .01, 1800., 1603.2),
    ([(1600, .178), (1700, -.089), (1755, .243)], .089, 1667.25, .001, 1755., 1667.26),
])
def test_production_eth_protection(tmp_path, fills, qty, kept, tick, close, want):
    from freqtrade.resolvers import StrategyResolver
    from test_step import NOW, hold
    init_db("sqlite://")
    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    bot = StrategyResolver.load_strategy(dict(config, runmode=RunMode.LIVE, strategy_path="user_data/strategies", user_data_dir=tmp_path, candle_type_def="futures"))
    trade = hold(*fills)
    trade.stop_loss = kept
    stop = Order(ft_order_side="stoploss", ft_pair=ETH, ft_is_open=True, ft_amount=qty, ft_price=kept, order_id="protected",
                 status="open", stop_price=kept, amount=qty, remaining=qty)
    trade.orders.append(stop)
    Trade.commit()
    bars = pd.DataFrame([dict(date=NOW - pd.Timedelta(hours=1), close=close)])
    bot.dp = SimpleNamespace(market=lambda _: {"precision": {"amount": tick}}, get_analyzed_dataframe=lambda *_: (bars, None), check_delisting=lambda _: None)
    bot.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: trade.amount)
    bot.bot_loop_start(NOW)
    stop.order_update_date = datetime.now(UTC)
    bot.ft_stoploss_adjust(close, trade, NOW, 0, 0)
    assert trade.stop_loss == pytest.approx(want)
    assert bot.custom_exit(ETH, trade, NOW, close) is None
    if qty == trade.amount:
        assert [(o.order_id, o.stop_price, o.safe_remaining) for o in trade.open_sl_orders] == [("protected", kept, qty)]
        if tick == .01:
            assert bot.custom_exit(ETH, trade, NOW, 1710.) == "uncovered"
    else:
        assert bot.order_types["stoploss_on_exchange_interval"] == 0
        # 下一轮仍只读回旧单，未能证实补齐，不得继续持有。
        later = NOW + pd.Timedelta(seconds=31)
        bot.bot_loop_start(later)
        stop.order_update_date = datetime.now(UTC)
        assert bot.custom_exit(ETH, trade, later, close) == "uncovered"


def test_trial_start(tmp_path):
    # 防换版把撤下的 365 天和累计盈亏重算。已有的起算时间换版、重启都不动，新标签从头一次运行起算，带策略名的旧键不再认。
    from freqtrade.persistence import KeyValueStore as K
    init_db("sqlite://")
    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    config["撤下"]["新策略"] = config["撤下"]["ETHBreak"].copy()
    old = {tag: START - 86400 * day for day, tag in enumerate(config["撤下"], 1) if tag != "新策略"}
    for tag, start in old.items(): K.store_value("trial." + tag, start)
    for tag in config["撤下"]: K.store_value("BouncePair.1." + tag, 1)
    make = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"]
    for now in (START, START + YEAR):
        make(dict(config, runmode=RunMode.LIVE, user_data_dir=tmp_path)).bot_loop_start(datetime.fromtimestamp(now, UTC))
        assert {tag: K.get_int_value("trial." + tag) for tag in config["撤下"]} == old | {"新策略": START}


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


def test_one_coin():
    # 突破只做 ETH，别的币和没给币名都不开。日线只在名单里有 ETH 时才拉。
    bot, bot.dp = breaker(get_pair_dataframe=lambda *_: daily(), current_whitelist=lambda: names)
    bars = pd.DataFrame(dict(date=pd.date_range("2024-01-25", periods=24, freq="h", tz="UTC"), volume=1, open=100., high=102., low=95., close=[100.]*23+[101.]))
    tags = [bot.populate_entry_trend(bot.populate_indicators(bars.copy(), meta), meta).iloc[-1][["enter_long", "enter_short"]].tolist()
            for meta in ({}, {"pair": PAIR}, {"pair": ETH}, {"pair": "SOL/USDT:USDT"})]
    assert tags == [[0, 0], [0, 0], [1, 0], [0, 0]]
    for mode, marks in (RunMode.LIVE, False), (RunMode.BACKTEST, True):
        bot.config["runmode"] = mode
        for names in [ETH, PAIR], [PAIR]:
            assert bot.informative_pairs() == [(ETH, "1d")] * (ETH in names) + [(p, "1m", "mark") for p in names] * marks


BTC, BNB = "BTC/USDT:USDT", "BNB/USDT:USDT"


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


@pytest.mark.parametrize("tag,closes,price,stop", [
    ("ETHBreak", [104.99, 104], 104, None), ("ETHBreak", [105], 104, 100.2), ("ETHBreak", [105, 110, 107], 107, 104.5), ("ETHBreak", [], 120, None),
    ("ETHBreak", [110], 103, 103), ("删掉的旧标签", [130], 130, None)])
def test_stop(tag, closes, price, stop):
    # 开在 100。信号那根和还没收的那根都不算，价格冲高没收住也不算。跌穿新止损的，挂在现价上。
    start = pd.Timestamp("2024-01-26 05:00:07", tz="UTC")
    bars = pd.DataFrame(dict(date=pd.date_range("2024-01-26 04:00", periods=len(closes) + 2, freq="h", tz="UTC"), high=999., close=[200., *closes, 300.]))
    bot, bot.dp = breaker(get_analyzed_dataframe=lambda *_: (bars, None))
    trade = SimpleNamespace(enter_tag=tag, open_rate=100, date_entry_fill_utc=start, is_short=False, leverage=1,
                            amount=.1, amount_precision=.001, open_sl_orders=[SimpleNamespace(order_update_date=datetime.now(UTC), safe_remaining=.1)])
    now = pd.Timestamp("2024-01-26 05:30", tz="UTC") + pd.Timedelta(hours=len(closes))
    got = bot.custom_stoploss(ETH, trade, now, price, price / 100 - 1)
    assert got is None if stop is None else price * (1 - got) == pytest.approx(stop, abs=.001) and got > 0
    # 满 20 小时只平旧标签。止损单没了，谁都平。
    assert [bot.custom_exit(ETH, trade, start + pd.Timedelta(hours=h)) for h in (19, 21, 999)] == ([None] * 3 if tag == "ETHBreak" else [None, "elapsed", "elapsed"])
    trade.open_sl_orders, trade.exit_side, trade.base_currency = [], "sell", "ETH"
    trade.select_order, bot.wallets = lambda *_, **__: None, SimpleNamespace(update=lambda: None, get_owned=lambda *_: 0.01)
    assert bot.custom_exit(ETH, trade, start + pd.Timedelta(hours=1)) == "uncovered"


def course(tmp_path, coin, path):
    # 按这条小时收盘价造一整套行情，返回跑原生命令的函数。关掉分步。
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
    production["position_adjustment_enable"] = False
    (config := tmp_path / "config.json").write_text(json.dumps(production))
    def native(command, *more):
        return subprocess.check_output([sys.executable, __file__, command, "-c", config, "-c", static, "--userdir", str(tmp_path),
                                        "--strategy-path", "user_data/strategies", "--datadir", str(tmp_path / "data"), *more], env=dict(os.environ, COIN=coin), stderr=subprocess.STDOUT, text=True)
    return native, hours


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


SOL = "SOL/USDT:USDT"


def test_eth_stop_restart():
    # 原生进场时的 5% 止损，重启后不放宽。
    from freqtrade.resolvers import StrategyResolver
    init_db("sqlite://")
    bot = StrategyResolver.load_strategy(dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.DRY_RUN, strategy_path="user_data/strategies", user_data_dir=Path("."), candle_type_def="futures"))
    bot.dp = SimpleNamespace(get_analyzed_dataframe=lambda *_: (pd.DataFrame(dict(date=pd.to_datetime([], utc=True), close=[])), None))
    assert (bot.stoploss, bot.startup_candle_count) == (-.05, 102)
    now = datetime(2024, 1, 26, 1, tzinfo=UTC)
    for tag, short, stop in ("旧空", True, 105), ("ETHBreak", False, 95):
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


@pytest.mark.parametrize("tag", ["ETHBreak", "明天才写的标签", None])
@pytest.mark.parametrize("step,least,low,high", [(.01, 5, 20, 400), (.001, 5, 100, 6000), (.1, 5, .5, 80), (1, 5, .001, 9)])
def test_minimum_by_step(step, least, low, high, tag):
    # 名单里每种步长都开得出，而且是够最低名义的最小数量，不看标签。原来只认写过名字的，新标签截断后不够名义就一直算出 0，不开仓也不报错。
    spec = dict(active=True, contractSize=1, precision=dict(amount=step), limits=dict(amount=dict(min=step), cost=dict(min=least)))
    bot, bot.dp = breaker(current_whitelist=lambda: [SOL], market=lambda _: spec, funding_rate=lambda _: {"markPrice": price})
    for price in np.geomspace(low, high, 4001):
        floor = max(least, step * price) * 1.05 / 0.95
        stake = bot.custom_stake_amount(SOL, None, price, floor, 1000, 1, "short", entry_tag=tag)
        lot, native = (amount_to_contract_precision(money / price, step, 4, 1) for money in (stake, floor))
        # 原生截出来的够名义就用它，不够只多一步，再少一步就发不出去。
        assert lot * price >= least and (lot == native or lot == pytest.approx(native + step) and native * price < least), price


# 交易库落在盘上，每问一次都换一个新的策略实例，等于每次都重启过。
def test_live_eth_list():
    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    assert config["exchange"]["pair_whitelist"] == [ETH]
    assert set(config["撤下"]) == {"ETHBreak"}


class Desk:
    def __init__(self, folder, monkeypatch):
        self.folder, self.root, self.now = folder, folder / "risk", START
        self.root.mkdir()
        monkeypatch.setattr("time.time", lambda: self.now)
        self.config = dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.LIVE, user_data_dir=folder)
        self.config["撤下"]["ETHBreak"]["天"] = 365  # 合成起算期，核累计基点和笔数
        self.config["撤下"]["甲"] = self.config["撤下"]["ETHBreak"].copy()
        self.reopen()  # 起算
        self.now += 86400 * 5

    def reopen(self):
        init_db(f"sqlite:///{self.folder}/trades.sqlite")
        bot = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](self.config)
        bot.bot_loop_start(datetime.fromtimestamp(self.now, UTC))
        return bot

    def trade(self, tag, native="-0.01", cost=10):
        opened = datetime.fromtimestamp(START + 7200, UTC)
        row = Trade(pair=PAIR, exchange="binance", strategy="BouncePair", enter_tag=tag, is_short=True, is_open=False, amount=0.1, stake_amount=10,
                    open_rate=100, trading_mode="futures", leverage=1, fee_open=0.0005, fee_close=0.0005, open_date=opened,
                    close_profit_abs=float(native),
                    orders=[Order(ft_order_side="sell", ft_pair=PAIR, ft_is_open=False, ft_amount=0.1, ft_price=100, order_id=str(len(Trade.get_trades([]).all())),
                                  status="closed", filled=0.1, average=100, cost=cost, order_filled_date=opened)])
        Trade.session.add(row)
        Trade.commit()
        return row.id

    def allowed(self):
        bot = self.reopen()
        with (self.root / ".writer").open("w+b", 0) as owner:
            owner.write(b"9999999999")
            fcntl.flock(owner, fcntl.LOCK_EX)
            return [bot.confirm_trade_entry(PAIR, "short", 100, 0.1, "market", None, entry_tag=tag) for tag in ("ETHBreak", "甲")]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    return Desk(tmp_path, monkeypatch)


def test_native_realized(desk):
    # 按原生账算，不看实付文件。
    desk.trade("ETHBreak", "-2.5499", cost=None)
    assert desk.allowed() == [True, True]
    desk.trade("ETHBreak", "-0.0001", cost=None)
    assert desk.allowed() == [False, True]


@pytest.mark.parametrize("exact,middle,last,reached,later", [
    (True, -510, 120, False, False),  # 恰到 -2550，后平的赚回到 -2430
    (False, -510, 120, False, False),  # 盈亏由原生按成交价和手续费算，越过线再赚回来
    (True, -509, 120, True, True),  # 差 1 基点没到线，照开
    (True, 600, -510, True, True)])  # 先平的赚了，累计从没到线，照开。照开仓先后加会误停
def test_stop_in_close_order(desk, exact, middle, last, reached, later):
    # ETH 先亏四笔。BTC 先开、最后平，BNB 后开、先平。按平仓先后累加，第一次到线就停，赚回来、重启都不再开，手里的仓照常走。
    desk.now, begin = START + 86400 * 14, datetime.fromtimestamp(START, UTC)
    def fill(trade, side, hour, price):
        trade.orders.append(Order(ft_order_side=side, ft_pair=trade.pair, ft_is_open=False, ft_amount=trade.amount, ft_price=price, order_id=f"{side}{hour}", status="closed",
                                  filled=trade.amount, average=price, cost=trade.amount * price, order_filled_date=begin + pd.Timedelta(hours=hour)))
    def enter(pair, hour):
        amount, price = {ETH: (.014, 1600), BTC: (.002, 48000), BNB: (.02, 450)}[pair]
        trade = Trade(pair=pair, exchange="binance", strategy="BouncePair", enter_tag="ETHBreak", is_short=False, is_open=True, amount=amount, stake_amount=amount * price, open_rate=price,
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
            return [bot.confirm_trade_entry(BNB, "long", 450, .02, "market", None, entry_tag=tag) for tag in ("ETHBreak.追", "甲")]
    for k in range(4): leave(enter(ETH, 5 + 49 * k), 10 + 49 * k, -510)
    held = enter(BTC, 205)
    assert allowed() == [True, True]
    leave(enter(BNB, 208), 214, middle)
    assert allowed() == [reached, True]
    bot, trade = desk.reopen(), Trade.get_trades([Trade.id == held]).first()
    assert bot.custom_exit(BTC, trade, begin + pd.Timedelta(hours=206)) == "uncovered"
    leave(held, 253, last)
    assert allowed() == allowed() == [later, True]
