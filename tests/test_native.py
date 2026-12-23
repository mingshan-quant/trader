"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。分钟切片仅覆盖两笔原交易各自的 UTC 日，不能用于连续行情研究。"""
import ccxt, csv, fcntl, json, runpy, subprocess, sys
from pathlib import Path
from datetime import UTC, datetime
from freqtrade.persistence import Order, Trade, init_db
from unittest.mock import MagicMock as M, patch
from ccxt.async_support import binance
from freqtrade.data.btanalysis import load_backtest_stats
from freqtrade.enums import MarginMode, RunMode, TradingMode
from freqtrade.main import main
import freqtrade.exchange, freqtrade.freqtradebot, pandas as pd, pytest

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
    subprocess.run([sys.executable, __file__, "backtesting", "--cache", "none", "--export", "trades", *args, first, *detail], check=True)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"][strategy]["trades"]
    assert [(t["is_short"], t["amount"], t["exit_reason"]) for t in trades] == [(True, 0.1, "elapsed")]
    audit = [sys.executable, "user_data/adverse.py", next((tmp_path/"backtest_results").glob("*.zip")), data, strategy, "1200"]
    for tick in ("0.01", '{"AAVE/USDT:USDT":{"2024-04":0.01,"2024-05":0.01,"2024-06":0.01,"2024-07":0.01}}'):
        rows = csv.DictReader(subprocess.check_output([*audit, tick, "5"], text=True).splitlines())
        assert [round(float(t["net"]), 8) for t in rows] == [net]
    table = subprocess.check_output([sys.executable, __file__, "lookahead-analysis", "--minimum-trade-amount", "1", *args, period, *detail], text=True)
    row, = (line for line in table.splitlines() if strategy + ".py │" in line)
    assert [x.strip() for x in row.split("│")[1:-1]] == [strategy + ".py", strategy, "No", "1", "0", "0", ""]

if __name__ == "__main__":
    market = dict(
        id="AAVEUSDT", symbol="AAVE/USDT:USDT", base="AAVE", quote="USDT", settle="USDT",
        type="swap", spot=False, swap=True, contract=True, linear=True, active=True, contractSize=1,
        precision=dict(amount=0.1, price=0.01),
        limits=dict(amount=dict(min=0.1, max=9000), cost=dict(min=5, max=None)))
    with patch.object(binance, "fetch_markets", return_value=[market]):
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


@pytest.fixture
def bot(tmp_path):
    init_db("sqlite://")
    bot = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](
        dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.LIVE, user_data_dir=tmp_path))
    bot.dp = M(**{"current_whitelist.return_value": [PAIR], "funding_rate.return_value": dict(markPrice=100, fundingTimestamp=0),
                  "market.return_value": dict(active=True, contractSize=1, precision=dict(amount=0.1), limits=dict(amount=dict(min=0.1), cost=dict(min=5)))})
    return bot


# 三币同一时间收盘，LINK、SOL 做多；前两仓合计到线，只停自己的标签。
MULTI = (A, B, (1, *WIN[1:]))
# allowed 依次为本标签、另一标签。
@pytest.mark.parametrize("tags", [("FailedBounce", "SP02"), ("SP02", "FailedBounce")])
@pytest.mark.parametrize("at,trades,allowed", [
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
])
def test_trial(bot, tmp_path, monkeypatch, tags, at, trades, allowed):
    (root := tmp_path / "risk").mkdir()
    monkeypatch.setattr("time.time", lambda: START + at)
    for now in (START, START + at):
        bot.bot_loop_start(datetime.fromtimestamp(now, UTC))
    paid = []
    for day, (tag, pnl, *funding) in enumerate(trades):
        coin = ("AAVE", "LINK", "SOL")[day] if trades == MULTI else "AAVE"
        pair, short, opened = coin + "/USDT:USDT", coin == "AAVE", START + 86400 * day + 3600
        paid.append(record(day+1, opened, opened+72000, history(*funding, day=day), pair))
        out = None if pnl is None else 100 + (-10 if short else 10) * pnl
        trade = Trade(pair=pair, exchange="binance", strategy="BouncePair", enter_tag=tags[tag], is_short=short, is_open=True,
                      amount=0.1, stake_amount=10, open_rate=100, trading_mode="futures", leverage=1,
                      fee_open=0.0005, fee_close=0.005 / (out / 10) if out else 0.0005, open_date=datetime.fromtimestamp(opened, UTC),
                      fee_open_currency="USDT", fee_close_currency="USDT",
                      orders=[Order(ft_order_side=side, ft_pair=pair, ft_is_open=False, ft_amount=0.1, ft_price=price,
                                    order_id=f"{day}{side}", status="closed", filled=0.1, average=price,
                                    funding_fee=sum(funding) if price == out else 0,
                                    order_filled_date=datetime.fromtimestamp(ms, UTC))
                              for side, price, ms in (("sell" if short else "buy", 100, opened),
                                                      ("buy" if short else "sell", out, opened + 72000)) if price])
        trade.recalc_open_trade_value()
        if out:
            trade.close(out)
        Trade.session.add(trade)
        Trade.commit()
    (root / "trades.json").write_text(json.dumps(paid))
    with (root / ".writer").open("w+b", 0) as owner:
        owner.write(b"9999999999")
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert [bot.custom_stake_amount(PAIR, datetime.fromtimestamp(START + at, UTC), 100, 10, 10, 1, "short") == 10
                and bot.confirm_trade_entry(PAIR, "short", 100, 0.1, "market", None, entry_tag=tag) for tag in tags] == allowed


def history(*amounts, day=0):
    return dict(return_value=[dict(timestamp=(START + 86400 * day + h * 3600) * 1000, amount=v) for h, v in zip((8, 16), amounts)])


def record(i, opened, closed, reply, pair=PAIR):
    return dict(trade_id=i, pair=pair, open_timestamp=opened*1000, close_timestamp=closed*1000, funding_check=[
        [(opened + h * 3600)*1000 for h in (7, 15) if opened + h * 3600 <= closed],
        [[r["timestamp"],r["amount"]] for r in reply.get("return_value", [])]])


# 平仓、手续费、资金费都走原生自己的代码，只换掉底层接口。一笔亏 1.514，手续费实付 0.01，资金费 -0.006，正好 -1530；资金费当成 0 就只有 -1524。
@pytest.mark.parametrize("way", ["buy", "stoploss"])
@pytest.mark.parametrize("early,entry_fee,reply,allowed", [  # 比第一次结算早几秒平，入场手续费的币种，交易所怎么回，手续费到齐后放不放行
    (-46800, "USDT", history(-0.002, -0.003), True),  # 读到了，-1529
    (-46800, "USDT", history(-0.003, -0.003), False),  # 读到了，-1530
    (-46800, "USDT", history(-0.003), False),  # 两次结算只到了一次
    (-46800, "USDT", dict(return_value=[]), False),  # 过了结算，流水是空的
    (-46800, "USDT", dict(side_effect=ccxt.RequestTimeout), False),  # 一直超时
    (-46800, None, history(-0.002, -0.003), False),  # 入场手续费一直没取到
    (3600, "USDT", dict(return_value=[]), True),  # 还没结算就平了，真的是 0
    (10, "USDT", dict(return_value=[]), False),  # 挨着结算，分不出
])
def test_paid(bot, way, early, entry_fee, reply, allowed):
    venue = type("Venue", (M,), {k: getattr(freqtrade.exchange.Binance, k) for k in dir(freqtrade.exchange.Binance) if "funding_fees" in k})(**{
        "trading_mode": TradingMode.FUTURES, "_config": {"dry_run": False}, "_ft_has": {"funding_history_limit": None},
        "_api.fetch_funding_history": M(**reply),
        "check_order_canceled_empty.return_value": False, "get_trades_for_order.return_value": [], "order_has_fee.return_value": False,
        "extract_cost_curr_rate.return_value": (0.005, "USDT", 0.005 / 11.514),
        **dict.fromkeys(("fetch_stoploss_order.return_value", "fetch_order_or_stoploss_order.return_value"), dict(
            id=way, symbol=PAIR, side="buy", type="market", status="closed", amount=0.1, filled=0.1, remaining=0, price=115.14, average=115.14,
            cost=11.514, fee=dict(cost=0.005, currency="USDT"), lastTradeTimestamp=(START + 28800 - early) * 1000))})
    root = Path(bot.config["user_data_dir"]) / "risk"
    root.mkdir()
    (root / "trades.json").write_text(json.dumps([record(1, START+3600, START+28800-early, reply)]))
    native = type("Native", (freqtrade.freqtradebot.FreqtradeBot,), dict(
        __init__=lambda self: None, __getattr__=lambda self, name: M(), config={"dry_run": False}, exchange=venue, trading_mode=TradingMode.FUTURES,
        margin_mode=MarginMode.ISOLATED, _notify_exit=M(), handle_protections=M(), order_close_notify=M()))()
    trade = Trade(pair=PAIR, exchange="binance", strategy="BouncePair", enter_tag="SP02", is_short=True, is_open=True, amount=0.1, stake_amount=10,
                  open_rate=100, trading_mode="futures", leverage=1, fee_open=0.0005, fee_close=0.0004, fee_open_currency=entry_fee,
                  open_date=(at := datetime.fromtimestamp(START + 3600, UTC)), close_date=datetime.fromtimestamp(START + 28800 - early, UTC), orders=[
                      Order(ft_pair=PAIR, ft_amount=0.1, amount=0.1, order_type="market", order_date=at, **leg) for leg in (
                          dict(order_id="sell", ft_order_side="sell", ft_price=100, average=100, filled=0.1, status="closed", ft_is_open=False, order_filled_date=at),
                          dict(order_id=way, ft_order_side=way, ft_price=115.14, filled=0, status="open", ft_is_open=True))])
    now = lambda: START + 3600 + 86400 * (not trade.is_open)  # 开仓当天的 01:00，平仓后第二天的 01:00，结算都在 08:00
    bot.dp.funding_rate.side_effect = lambda pair: ccxt.binance().parse_funding_rate(dict(markPrice="100", nextFundingTime=(now() + 25200) * 1000))
    # 每走一步问一次还放不放行，另一个标签始终放行。
    assert [(step(), [bot.custom_stake_amount(PAIR, datetime.fromtimestamp(now(), UTC), 100, 10, 10, 1, "short") == 10 and bot._trial(tag)
                      for tag in ("SP02", "FailedBounce")])[1] for step in (
        lambda: bot.bot_loop_start(datetime.now(UTC)),  # 开仓前
        lambda: (trade.recalc_open_trade_value(), Trade.session.add(trade), Trade.commit(), native.update_funding_fees(),
                 native.handle_stoploss_on_exchange(trade) if way == "stoploss" else native.update_trade_state(trade, way)),  # 平了，出场手续费还没到
        lambda: (venue.order_has_fee.configure_mock(return_value=True), native.update_trades_without_assigned_fees()),  # 到了，下一轮由原生补上
        lambda: bot.config["撤下"]["SP02"].update(实付={"1": -1.529}),  # 大将军核过流水，写进配置
    )] == [[ok, True] for ok in (True, False, allowed, True)]
