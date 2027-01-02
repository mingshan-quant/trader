"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。"""
import fcntl, json, os, runpy, subprocess, sys
from pathlib import Path
from types import SimpleNamespace
from datetime import UTC, datetime
from decimal import Decimal
from freqtrade.persistence import Order, Trade, init_db
from unittest.mock import patch
from ccxt.async_support import binance
from freqtrade.enums import RunMode
from freqtrade.main import main
import numpy as np, pandas as pd, pytest
from freqtrade.exchange import amount_to_contract_precision


@pytest.mark.parametrize("distance", [-.006, -.25])
def test_native_candidate_parameters(tmp_path, distance):
    from freqtrade.resolvers import StrategyResolver
    values = json.loads(Path("user_data/config-production.public.json").read_bytes())
    values.pop("stoploss", None)
    (tmp_path / "Candidate.py").write_text(
        "from user_data.strategies.LeadLimit import LeadLimit\n"
        f"class Candidate(LeadLimit):\n    stoploss = {distance}\n")
    config = dict(values, strategy="Candidate", dry_run=True, runmode=RunMode.BACKTEST,
                  strategy_path=str(tmp_path), user_data_dir=tmp_path, candle_type_def="futures")
    if StrategyResolver.load_strategy(config).stoploss != distance:
        pytest.fail("核对未通过", pytrace=False)


def test_native_parameters(tmp_path):
    from freqtrade.resolvers import StrategyResolver
    values = json.loads(Path("user_data/config-production.public.json").read_bytes())
    if values["按标签止损"] != {}:
        pytest.fail("核对未通过", pytrace=False)
    config = dict(values, runmode=RunMode.LIVE, strategy_path="user_data/strategies",
                  user_data_dir=tmp_path, candle_type_def="futures")
    strategy = StrategyResolver.load_strategy(config.copy())
    if not strategy.stoploss == type(strategy).stoploss == values["stoploss"] == -1.:
        pytest.fail("核对未通过", pytrace=False)
    for distance in (-.04, -.06):
        if StrategyResolver.load_strategy(dict(config, stoploss=distance)).stoploss != distance:
            pytest.fail("核对未通过", pytrace=False)


def test_native(tmp_path):
    config = Path("user_data/config-production.public.json")
    production = json.loads(config.read_bytes())
    strategy, pairlists = production["strategy"], production["pairlists"]
    # 只加载登记的静态名单。
    assert [p["method"] for p in pairlists] == ["StaticPairList"]
    assert strategy == "LeadLimit"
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
                assert [part.startup_candle for part in run.partial_varHolder_array] == [4, 24, 96]
                for part in run.partial_varHolder_array:
                    assert full.iloc[-1].equals(part.indicators[pair].iloc[-1])
                early, = run.partial_varHolder_lookahead_array
                row = early.indicators[pair].iloc[-1]
                assert full.loc[full.date == row.date].iloc[-1].equals(row)
                print("recursive-verified 4 24 96")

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
    (YEAR - 1, [(0, None)], [False, False]),  # 同一币有仓，别的标签也不能再开
]
@pytest.mark.parametrize("tags,at,trades,allowed", [
    *((("甲", "乙"), *case) for case in CASES),
    # 同一策略不同信号合着算，满 15 笔、累计到 -2550 一起停，不连累别的标签。
    *((("组合.甲", "组合.乙", "甲"), YEAR - 1, *case) for case in (([(0, None)], [False, False, False]), ([WIN, (1, *WIN[1:])] * 7, [True, True, True]), ([WIN, (1, *WIN[1:])] * 7 + [WIN], [False, False, True]),
                                                                    ([A, B, A], [True, True, True]), ([A, (1, *B[1:]), A, B], [False, False, True]), ([(2, *A[1:]), (2, *B[1:])], [True, True, False]))),
    (("组合.甲", "组合"), YEAR, [], [False, False])])
def test_trial(tmp_path, monkeypatch, tags, at, trades, allowed):
    (root := tmp_path / "risk").mkdir()
    monkeypatch.setattr("time.time", lambda: START + at)
    init_db("sqlite://")
    bot = runpy.run_path("user_data/strategies/LeadLimit.py")["LeadLimit"](
        dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.LIVE, user_data_dir=tmp_path))
    bot.config["撤下"]["组合"] = {"天": 365, "基点": -2550, "笔": 15}
    bot.config["撤下"] |= dict.fromkeys(("甲", "乙"), {"天": 365, "基点": -1530, "笔": 9})  # 只考算法，不绑哪个策略
    for now in (START, START + at):
        bot.bot_loop_start(datetime.fromtimestamp(now, UTC))
    for day, (tag, pnl, *funding) in enumerate(trades):
        coin = ("AAVE", "LINK", "SOL")[day] if trades == MULTI else "AAVE"
        pair, short, opened = coin + "/USDT:USDT", coin == "AAVE", START + 86400 * day + 3600
        out = None if pnl is None else 100 + (-10 if short else 10) * pnl
        trade = Trade(pair=pair, exchange="binance", strategy="LeadLimit", enter_tag=tags[tag], is_short=short, is_open=True,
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
    with (root / ".writer").open("w+b", 0) as owner, (root / "journal.ndjson").open("a+b") as grant:
        fcntl.flock(grant, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owner.write(b"9999999999")
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert [bot._permitted(pair=PAIR, tag=tag) for tag in tags] == allowed


def test_production_entry_closed(tmp_path, monkeypatch, request):
    # 即使守护放行，撤下或移出名单的策略都不能开新仓。
    from freqtrade.resolvers import StrategyResolver
    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    bot = StrategyResolver.load_strategy(dict(config, runmode=RunMode.LIVE, strategy_path="user_data/strategies", user_data_dir=tmp_path, candle_type_def="futures"))
    request.getfixturevalue("guard").until(9999999999)
    bot.config["撤下"]["LeadLimit"]["天"] = 0
    for at in (START, START + 86400):
        monkeypatch.setattr("time.time", lambda: at)
        now = datetime.fromtimestamp(at, UTC)
        bot.bot_loop_start(now)
        for pair in (ETH, BTC):
            for tag, side in (("LeadLimit", "long"), ("LeadLimit", "short"), ("已移除", "long")):
                assert not bot.confirm_trade_entry(pair, side, 1600, .014, "market", now, entry_tag=tag)
    assert bot.position_adjustment_enable is False


@pytest.mark.parametrize("fills,qty,kept,tick,close,want", [
    ([(1565.51, .014)], .014, 1487.88, .001, 1557.12, 1487.88),
    ([(1565.51, .014)], .014, 1487.88, .01, 1800., 1487.88),
    ([(1600, .178), (1700, -.089)], .089, 1603.2, .01, 1800., 1603.2),
    ([(1600, .178), (1700, -.089), (1755, .243)], .089, 1667.25, .001, 1755., 1667.25),
])
def test_production_stop_protection(tmp_path, fills, qty, kept, tick, close, want):
    from freqtrade.resolvers import StrategyResolver
    from test_step import NOW, hold
    init_db("sqlite://")
    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    bot = StrategyResolver.load_strategy(dict(config, runmode=RunMode.LIVE, strategy_path="user_data/strategies", user_data_dir=tmp_path, candle_type_def="futures"))
    # 原有足额止损不因步长变化而撤换。重启后读到的止损不足额时立即退出。
    trade = hold(*fills, tag="合成仓")
    trade.stop_loss = kept
    stop = Order(ft_order_side="stoploss", ft_pair=ETH, ft_is_open=True, ft_amount=qty, ft_price=kept, order_id="protected",
                 status="open", stop_price=kept, amount=qty, remaining=qty)
    trade.orders.append(stop)
    Trade.commit()
    bars = pd.DataFrame([dict(date=NOW - pd.Timedelta(hours=1), close=close, volume=1.)])
    bot.dp = SimpleNamespace(market=lambda _: {"precision": {"amount": tick}}, get_analyzed_dataframe=lambda *_: (bars, None), check_delisting=lambda _: None)
    bot.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: trade.amount)
    bot.bot_loop_start(NOW)
    stop.order_update_date = datetime.now(UTC)
    bot.ft_stoploss_adjust(close, trade, NOW, 0, 0)
    assert trade.stop_loss == pytest.approx(want)
    reason = "uncovered" if qty != trade.amount else None
    assert bot.custom_exit(ETH, trade, NOW, close) == reason
    if qty == trade.amount:
        assert [(o.order_id, o.stop_price, o.safe_remaining) for o in trade.open_sl_orders] == [("protected", kept, qty)]
    else:
        assert bot.order_types["stoploss_on_exchange_interval"] == 0
        # 下一轮仍未补齐，继续要求退出。
        later = NOW + pd.Timedelta(seconds=31)
        bot.bot_loop_start(later)
        stop.order_update_date = datetime.now(UTC)
        assert bot.custom_exit(ETH, trade, later, close) == "uncovered"


def test_trial_start(tmp_path):
    # 防换版把撤下的 365 天和累计盈亏重算。已有的起算时间换版、重启都不动，新标签从头一次运行起算，带策略名的旧键不再认。
    from freqtrade.persistence import KeyValueStore as K
    init_db("sqlite://")
    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    config["撤下"]["新策略"] = config["撤下"]["LeadLimit"].copy()
    old = {tag: START - 86400 * day for day, tag in enumerate(config["撤下"], 1) if tag != "新策略"}
    for tag, start in old.items(): K.store_value("trial." + tag, start)
    for tag in config["撤下"]: K.store_value("LeadLimit.1." + tag, 1)
    make = runpy.run_path("user_data/strategies/LeadLimit.py")["LeadLimit"]
    for now in (START, START + YEAR):
        make(dict(config, runmode=RunMode.LIVE, user_data_dir=tmp_path)).bot_loop_start(datetime.fromtimestamp(now, UTC))
        assert {tag: K.get_int_value("trial." + tag) for tag in config["撤下"]} == old | {"新策略": START}


ETH = "ETH/USDT:USDT"
SPEC = dict(active=True, contractSize=1, precision=dict(amount=0.001), limits=dict(amount=dict(min=0.001), cost=dict(min=20)))


def breaker(**dp):
    return runpy.run_path("user_data/strategies/LeadLimit.py")["LeadLimit"]({"runmode": RunMode.DRY_RUN}), SimpleNamespace(**dp)


def test_mark_feeds():
    bot, bot.dp = breaker(current_whitelist=lambda: [ETH, PAIR])
    assert bot.informative_pairs() == [(p, "1m", "mark") for p in (ETH, PAIR)]


BTC, BNB = "BTC/USDT:USDT", "BNB/USDT:USDT"


def test_size():
    bot, bot.dp = breaker(current_whitelist=lambda: [ETH, PAIR], market=lambda _: SPEC)
    for price in np.arange(1000, 9000, .37):
        floor = max(30., .001 * price) / 10
        stake = bot.custom_stake_amount(ETH, None, price, floor, 1000., 10, "long")
        lot = amount_to_contract_precision(stake / price * 10, .001, 4, 1)
        assert lot * price >= 20 and (lot - .001) * price < floor * 10
    assert not bot.custom_stake_amount(ETH, None, 2211, 3., 2.99, 10, "long")
    assert not bot.custom_stake_amount(BTC, None, 2211, 3., 100., 10, "long")


from test_step import book, guard  # noqa: F401


@pytest.mark.parametrize("ask,amount", [(2211., .013), (1580., .018)])
def test_minimum_after_rounding(ask, amount):
    from freqtrade.exchange.binance import Binance
    from freqtrade.enums import TradingMode
    from ccxt import TICK_SIZE
    bot, bot.dp = breaker(current_whitelist=lambda: [ETH], market=lambda _: SPEC)
    ex = object.__new__(Binance)
    ex._exchange_ws, ex._markets = None, {ETH: SPEC}
    ex._config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    ex.trading_mode, ex.precisionMode = TradingMode.FUTURES, TICK_SIZE
    floor = ex.get_min_pair_stake_amount(ETH, ask, bot.stoploss, 10, for_entry=True)
    stake = bot.custom_stake_amount(ETH, None, ask, floor, 100., 10, "long")
    assert stake == floor and ex.amount_to_contract_precision(ETH, stake / ask * 10) == amount
    assert not bot.custom_stake_amount(ETH, None, ask, floor, floor-.01, 10, "long")


@pytest.mark.parametrize("tag", ["LeadLimit", "旧标签"])
def test_uncovered_before_timeout(tag):
    # 还不到时限且没有止盈信号，止损读不到仍先平掉。
    start = pd.Timestamp("2024-01-26 05:00:07", tz="UTC")
    bot, bot.dp = breaker(get_analyzed_dataframe=lambda *_: (pd.DataFrame(), None))
    trade = SimpleNamespace(enter_tag=tag, open_rate=100, date_entry_fill_utc=start, is_short=False, leverage=1,
                            open_sl_orders=[], exit_side="sell", base_currency="ETH", select_order=lambda *a, **kw: None)
    bot.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: .01)
    assert bot.custom_exit(ETH, trade, start + pd.Timedelta(hours=1)) == "uncovered"


SOL = "SOL/USDT:USDT"


def test_eth_stop_restart():
    # 原生进场时的 5% 止损，重启后不放宽。
    from freqtrade.resolvers import StrategyResolver
    init_db("sqlite://")
    bot = StrategyResolver.load_strategy(dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.DRY_RUN, strategy_path="user_data/strategies", user_data_dir=Path("."), candle_type_def="futures"))
    bot.dp = SimpleNamespace(get_analyzed_dataframe=lambda *_: (pd.DataFrame(dict(date=pd.to_datetime([], utc=True), close=[])), None))
    assert (bot.stoploss, bot.startup_candle_count) == (-1., 1000)
    now = datetime(2024, 1, 26, 1, tzinfo=UTC)
    for tag, short, stop in ("LeadLimit", True, 105), ("LeadLimit", False, 95):
        trade = Trade(pair=SOL, exchange="binance", enter_tag=tag, is_short=short, is_open=True, amount=.1, stake_amount=10, open_rate=100, leverage=10, fee_open=.0005, fee_close=.0005, open_date=now,
                      trading_mode="futures", price_precision=.01, precision_mode=4, precision_mode_price=4)
        trade.orders.append(Order(ft_order_side=trade.entry_side, ft_pair=SOL, ft_is_open=False, ft_amount=.1, ft_price=100, order_id=f"{tag}{short}", status="closed", filled=.1, average=100, cost=10, order_filled_date=now))
        trade.adjust_stop_loss(100, bot.stoploss, initial=True)
        Trade.session.add(trade)
        Trade.commit()
        trade.set_custom_data("sigma", 1./60)
        trade.liquidation_price = 108. if short else 92.
        bot.dp.market = lambda _: SPEC | {"precision": {"price": .01}}
        bot.ft_stoploss_adjust(100.3, trade, now, 0, 0, after_fill=True)
        assert trade.stop_loss == pytest.approx(stop, abs=.011) and trade.initial_stop_loss_pct == -1., tag
        kept = trade.stop_loss
        Trade.stoploss_reinitialization(bot.stoploss)
        for price in 90, 104: bot.ft_stoploss_adjust(price, trade, now, 0, 0)
        assert trade.stop_loss == kept, tag


@pytest.mark.parametrize("tag", ["LeadLimit", "明天才写的标签", None])
@pytest.mark.parametrize("step,least,low,high", [(.01, 5, 20, 400), (.001, 5, 100, 6000), (.1, 5, .5, 80), (1, 5, .001, 9)])
def test_minimum_by_step(step, least, low, high, tag):
    # 名单里每种步长都开得出，而且是够最低名义的最低可发量，不看标签。原来只认写过名字的，新标签截断后不够名义就一直算出 0，不开仓也不报错。
    spec = dict(active=True, contractSize=1, precision=dict(amount=step), limits=dict(amount=dict(min=step), cost=dict(min=least)))
    bot, bot.dp = breaker(current_whitelist=lambda: [SOL], market=lambda _: spec, funding_rate=lambda _: {"markPrice": price})
    for price in np.geomspace(low, high, 4001):
        floor = max(least*1.5, step*price, np.ceil(least/price/step*(1.-1e-9))*step*price*(1.+1e-9)) / 10
        stake = bot.custom_stake_amount(SOL, None, price, floor, 1000, 10, "short", entry_tag=tag)
        lot, native = (amount_to_contract_precision(money / price * 10, step, 4, 1) for money in (stake, floor))
        # 原生截出来的够名义就用它，不够只多一步，再少一步就发不出去。
        assert lot * price >= least and (lot == native), price


def test_live_list():
    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    pairs = config["exchange"]["pair_whitelist"]
    assert {BTC, ETH} <= set(pairs) and len(set(pairs)) == len(pairs) <= 40
    assert set(config["撤下"]) == {"LeadLimit"}
    assert config["逐笔止损"]["LeadLimit"] == {"杠杆": 10, "强平预留": .05}


class Desk:
    """交易库落盘，每次问许可都换新策略实例，模拟重启。"""
    def __init__(self, folder, monkeypatch):
        self.folder, self.root, self.now = folder, folder / "risk", START
        self.root.mkdir()
        monkeypatch.setattr("time.time", lambda: self.now)
        self.config = dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.LIVE, user_data_dir=folder)
        self.config["撤下"]["组合"] = {"天": 365, "基点": -2550, "笔": 20}  # 合成起算期，核累计基点和笔数
        self.config["撤下"]["甲"] = self.config["撤下"]["组合"].copy()
        self.reopen()  # 起算
        self.now += 86400 * 5

    def reopen(self):
        init_db(f"sqlite:///{self.folder}/trades.sqlite")
        bot = runpy.run_path("user_data/strategies/LeadLimit.py")["LeadLimit"](self.config)
        bot.bot_loop_start(datetime.fromtimestamp(self.now, UTC))
        return bot

    def trade(self, tag, native="-0.01", cost=10):
        opened = datetime.fromtimestamp(START + 7200, UTC)
        row = Trade(pair=PAIR, exchange="binance", strategy="LeadLimit", enter_tag=tag, is_short=True, is_open=False, amount=0.1, stake_amount=10,
                    open_rate=100, trading_mode="futures", leverage=1, fee_open=0.0005, fee_close=0.0005, open_date=opened,
                    close_profit_abs=float(native),
                    orders=[Order(ft_order_side="sell", ft_pair=PAIR, ft_is_open=False, ft_amount=0.1, ft_price=100, order_id=str(len(Trade.get_trades([]).all())),
                                  status="closed", filled=0.1, average=100, cost=cost, order_filled_date=opened)])
        Trade.session.add(row)
        Trade.commit()
        return row.id

    def allowed(self):
        bot = self.reopen()
        with (self.root / ".writer").open("w+b", 0) as owner, (self.root / "journal.ndjson").open("a+b") as grant:
            fcntl.flock(grant, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owner.write(b"9999999999")
            fcntl.flock(owner, fcntl.LOCK_EX)
            return [bot._permitted(pair=PAIR, tag=tag) for tag in ("组合", "甲")]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    return Desk(tmp_path, monkeypatch)


def test_native_realized(desk):
    # 按原生账算，不看实付文件。
    desk.trade("组合", "-2.5499", cost=None)
    assert desk.allowed() == [True, True]
    desk.trade("组合", "-0.0001", cost=None)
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
        trade = Trade(pair=pair, exchange="binance", strategy="LeadLimit", enter_tag="组合", is_short=False, is_open=True, amount=amount, stake_amount=amount * price, open_rate=price,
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
        with (desk.root / ".writer").open("w+b", 0) as owner, (desk.root / "journal.ndjson").open("a+b") as grant:
            fcntl.flock(grant, fcntl.LOCK_EX | fcntl.LOCK_NB)
            owner.write(b"9999999999")
            fcntl.flock(owner, fcntl.LOCK_EX)
            return [bot._permitted(pair=BNB, tag=tag) for tag in ("组合", "甲")]
    for k in range(4): leave(enter(ETH, 5 + 49 * k), 10 + 49 * k, -510)
    held = enter(BTC, 205)
    assert allowed() == [True, True]
    leave(enter(BNB, 208), 214, middle)
    assert allowed() == [reached, True]
    bot, trade = desk.reopen(), Trade.get_trades([Trade.id == held]).first()
    assert bot.custom_exit(BTC, trade, begin + pd.Timedelta(hours=206)) == "uncovered"
    leave(held, 253, last)
    assert allowed() == allowed() == [later, True]


@pytest.mark.parametrize("tag", ["A", "未登记"])
@pytest.mark.parametrize("quantity", [.04, 0])
def test_native_handoff(monkeypatch, tag, quantity):
    monkeypatch.setattr(Trade, "adjust_stop_loss", Trade.adjust_stop_loss)
    module = runpy.run_path("user_data/strategies/LeadLimit.py")
    config = dict(json.loads(Path("user_data/config-production.public.json").read_bytes()),
                  runmode=RunMode.LIVE, dry_run=False)
    config["按标签止损"].update(A=-.25)
    strategy = module["LeadLimit"](config)
    start = module["_start"]
    now = datetime(2026, 1, 1, tzinfo=UTC)
    trade = Trade(pair="AAVE/USDT:USDT", exchange="binance", open_rate=100, amount=quantity,
                  open_date=now, enter_tag=tag, is_short=False, leverage=1, stake_amount=4, fee_open=0, fee_close=0,
                  price_precision=.01, precision_mode_price=4)
    if not quantity: trade.orders.append(Order(ft_order_side="buy", ft_is_open=True, order_id="1"))
    trade.adjust_stop_loss(100, -.25)
    seen = []
    def refresh():
        seen.append(trade.stop_loss)
    def native(bot):
        if tag != "A": assert bot.startup_update_open_orders is refresh
        Trade.stoploss_reinitialization(-.05)
        bot.startup_update_open_orders()
    monkeypatch.setattr(start, "native", native)
    bot = SimpleNamespace(config=config, startup_update_open_orders=refresh,
                          _schedule=SimpleNamespace(get_jobs=lambda _: True))
    with patch.object(Trade, "get_open_trades", return_value=[trade]):
        start(bot)
    deep = tag == "A"
    assert seen == [75 if deep else 95] and bot.startup_update_open_orders is refresh
    assert strategy.check_entry_timeout(trade.pair, trade, None, now) is False
    assert not strategy.check_exit_timeout(trade.pair, trade, None, now + pd.Timedelta(minutes=239))
    assert strategy.check_exit_timeout(trade.pair, trade, None, now + pd.Timedelta(hours=4))


def test_native_levels(tmp_path, monkeypatch):
    from freqtrade.resolvers import StrategyResolver
    from freqtrade.enums import TradingMode
    from unittest.mock import MagicMock

    config = json.loads(Path("user_data/config-production.public.json").read_bytes())
    config.update(runmode=RunMode.LIVE, strategy_path="user_data/strategies", user_data_dir=tmp_path,
                  candle_type_def="futures", 守护止损=-.04, stoploss=-.04)
    config["按标签止损"].update(A=-.08, B=-.03, C=-.25)
    bot = MagicMock(config=config, timeframe="1h", trading_mode=TradingMode.FUTURES)
    bot.strategy = StrategyResolver.load_strategy(config)
    bot.startup_update_open_orders = lambda: None
    bot.strategy.confirm_trade_entry = lambda **kw: True
    bot.get_valid_enter_price_and_stake.return_value = (100, 100, 1)
    ex = bot.exchange
    ex.get_fee.return_value = 0
    ex.get_pair_base_currency.return_value = "ETH"
    ex.get_precision_price.return_value = .01
    ex.get_precision_amount.return_value = .01
    ex.get_contract_size.return_value = 1
    ex.precisionMode = 4
    ex.precision_mode_price = 4
    ex.create_order.return_value = dict(id="1", status="closed", average=100, amount=1,
                                        filled=1, remaining=0, price=100, type="limit")
    module = bot.strategy.ft_bot_start.__globals__
    start, enter = module["_start"], module["_enter"]
    trades = []
    def restart(bot):
        Trade.stoploss_reinitialization(bot.strategy.stoploss)
        bot.startup_update_open_orders()
    monkeypatch.setattr(start, "native", restart)
    monkeypatch.setattr(Trade, "adjust_stop_loss", Trade.adjust_stop_loss)
    monkeypatch.setattr(Trade, "get_open_trades", lambda: trades)
    start(bot)
    class Done(Exception): pass
    recalculate = Trade.recalc_trade_from_orders
    def capture(trade):
        recalculate(trade)
        trades.append(trade)
        raise Done
    with patch.object(Trade, "recalc_trade_from_orders", capture):
        for tag, short in [(None, False), ("A", False), ("A", True), ("B", False),
                           ("C", False), (None, True)]:
            with pytest.raises(Done):
                enter(bot, "ETH/USDT:USDT", 100, is_short=short, enter_tag=tag)
    for trade in trades: module["_poll_stop"].native(bot, trade)
    levels = [call.kwargs["stop_price"] for call in bot.create_stoploss_order.call_args_list]
    trades[1].adjust_stop_loss(100, -.02)
    start(bot)
    if levels != [96, 92, 108, 97, 75, 104] or [t.stop_loss for t in trades] != [96, 98, 108, 97, 75, 104]:
        pytest.fail("核对未通过", pytrace=False)
    config["守护止损"] = bot.strategy.stoploss = -.06
    start(bot)
    if [t.stop_loss for t in trades] != [96, 98, 108, 97, 75, 104]:
        pytest.fail("核对未通过", pytrace=False)


def test_native_partial_below_minimum():
    from unittest.mock import Mock
    from freqtrade.freqtradebot import FreqtradeBot

    # 原生可能拒撤不足最低额的部分成交，不能把调用撤单当成已撤。
    trade = SimpleNamespace(pair="AAVE/USDT:USDT", entry_side="buy", exit_side="sell", amount=0, open_rate=100)
    order = SimpleNamespace(ft_order_side="buy", order_id="11", filled=.01, status="open")
    bot = SimpleNamespace(exchange=Mock(), strategy=SimpleNamespace(stoploss=-.25))
    bot.exchange.get_min_pair_stake_amount.return_value = 7
    assert not FreqtradeBot.handle_cancel_enter(bot, trade, {"filled": .01, "status": "open"}, order, "partial")
    bot.exchange.cancel_order_with_result.assert_not_called()


def test_strategy_scan():
    # 部署会带上共用模块，策略解析器不得识别出第二个策略。
    from freqtrade.resolvers import StrategyResolver
    path = Path(__file__).resolve().parents[1]/"user_data/strategies/LeadLimit.py"
    assert [c[0].__name__ for c in StrategyResolver._get_valid_object(path,None,enum_failed=True)] == ["LeadLimit"]


def test_freqai_models_and_client(tmp_path):
    # 普通镜像主程序的版本号正确，模型却不能加载。官方 FreqAI 镜像还可能装着上一版客户端。
    import freqtrade
    import freqtrade_client
    from freqtrade.freqai.prediction_models.LightGBMRegressor import LightGBMRegressor
    from freqtrade.freqai.prediction_models.XGBoostRegressor import XGBoostRegressor

    assert freqtrade.__version__ == freqtrade_client.__version__ == "2026.12"
    features = pd.DataFrame({"a": np.linspace(-2, 2, 160), "b": np.cos(np.arange(160))})
    labels = features.a * 3 + features.b / 10
    for cls in (LightGBMRegressor, XGBoostRegressor):
        model = object.__new__(cls)
        model.dd = SimpleNamespace(model_dictionary={})
        model.freqai_info = {"data_split_parameters": {"test_size": 0}, "activate_tensorboard": False}
        model.model_training_parameters = dict(n_estimators=12, n_jobs=1, verbosity=0, random_state=1)
        data = dict(train_features=features.iloc[:128], train_labels=labels.iloc[:128], train_weights=np.ones(128))
        fitted = model.fit(data, SimpleNamespace(pair="SYNTH/TEST", data_path=tmp_path))
        predicted = fitted.predict(features.iloc[128:])
        assert len(predicted) == 32 and np.isfinite(predicted).all() and predicted.mean() > 0
