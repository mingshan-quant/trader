"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。分钟切片仅覆盖两笔原交易各自的 UTC 日，不能用于连续行情研究。"""
import csv, fcntl, json, os, runpy, subprocess, sys
from pathlib import Path
from datetime import UTC, datetime
from freqtrade.persistence import Order, Trade, init_db
from unittest.mock import patch
from ccxt.async_support import binance
from freqtrade.data.btanalysis import load_backtest_stats
from freqtrade.enums import RunMode
from freqtrade.main import main
import numpy as np, pandas as pd, pytest
from types import SimpleNamespace
from freqtrade.exchange import amount_to_contract_precision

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
    eth = market | dict(id="ETHUSDT", symbol="ETH/USDT:USDT", base="ETH", precision=dict(amount=0.001, price=0.01),
                        limits=dict(amount=dict(min=0.001, max=9000), cost=dict(min=20, max=None)))
    # test_eth_native 明说要 ETH 才换，别的（test_adverse 也借这里）都是 AAVE。
    with patch.object(binance, "fetch_markets", return_value=[eth] if os.environ.get("COIN") == "ETH" else [market]):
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
def test_trial(tmp_path, monkeypatch, tags, at, trades, allowed):
    (root := tmp_path / "risk").mkdir()
    monkeypatch.setattr("time.time", lambda: START + at)
    init_db("sqlite://")
    bot = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](
        dict(json.loads(Path("user_data/config-production.public.json").read_bytes()), runmode=RunMode.LIVE, user_data_dir=tmp_path))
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
    with (root / ".writer").open("w+b", 0) as owner:
        owner.write(b"9999999999")
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert [bot.confirm_trade_entry(PAIR, "short", 100, 0.1, "market", None, entry_tag=tag) for tag in tags] == allowed


# ETHBreak，登记见 #294。行情全是现造的。
ETH, DAY = "ETH/USDT:USDT", pd.Timedelta("1D")
SPEC = dict(active=True, contractSize=1, precision=dict(amount=0.001), limits=dict(amount=dict(min=0.001), cost=dict(min=20)))


def breaker(**dp):
    return runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"]({"runmode": RunMode.DRY_RUN}), SimpleNamespace(**dp)


def daily(n=25, close=100., end="2024-01-26"):
    # 到 end 前一天为止的 n 根已收日线。
    return pd.DataFrame(dict(date=pd.date_range(end=pd.Timestamp(end, tz="UTC") - DAY, periods=n, freq="D"), close=close))


@pytest.mark.parametrize("close,volume,day,opened", [
    (100.01, 1, daily(), True), (100, 1, daily(), False), (99, 1, daily(), False),  # 创新高才开，持平和没创都不开
    (100.01, 0, daily(), False),
    (100.01, 1, daily(20), True), (100.01, 1, daily(19), False), (100.01, 1, daily(0), False),  # 不足 20 根不开
    (150, 1, daily(end="2024-01-25"), False),  # 最近一根还没取到
    (150, 1, daily().drop(index=12), False), (150, 1, daily().drop(index=2), True),  # 20 根里缺一天不开，再早的不管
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
    for mode, marks in (RunMode.LIVE, False), (RunMode.BACKTEST, True):
        bot.config["runmode"] = mode
        for names in [ETH, PAIR], [PAIR]:
            assert bot.informative_pairs() == [(ETH, "1d")] * (ETH in names) + [(p, "1m", "mark") for p in names] * marks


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
    price, wallet = 2211, 22.2
    assert lots(ETH)[0] == 0  # 钱不够就不开，不发不够名义的单
    wallet = 1000
    assert lots(PAIR)[0] == 0  # AAVE 的算法没动，不够名义照旧不开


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


def test_eth_native(tmp_path):
    # 整条走原生：30 天横盘，第 31 天突破，拿过 20 小时，涨到 120 后回落，止损跟到 114 走。随后还在新高上，再进一次，跌 5% 止损。
    path = [100.] * 24 * 30 + [100 + i for i in range(1, 21)] + [120.] * 30 + [116, 115, 113, 112, 125] + [118.] * 40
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
        frame[["date", "open", "high", "low", "close", "volume"]].to_feather(folder / f"ETH_USDT_USDT-{name}.feather")
    (static := tmp_path / "static.json").write_text(json.dumps({"pairlists": [{"method": "StaticPairList"}], "exchange": {"pair_whitelist": [ETH]}}))
    def native(command, *more):
        return subprocess.check_output([sys.executable, __file__, command, "-c", "user_data/config-production.public.json", "-c", static, "--userdir", str(tmp_path),
                                        "--strategy-path", "user_data/strategies", "--datadir", str(tmp_path / "data"), *more], env=dict(os.environ, COIN="ETH"), stderr=subprocess.STDOUT, text=True)
    detail = ["--timerange", "20240110-20240204", "--timeframe-detail", "1m", "--fee", "0.0005"]
    native("backtesting", "--cache", "none", "--export", "trades", *detail)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"]["BouncePair"]["trades"]
    assert {(t["pair"], t["is_short"], t["enter_tag"], t["leverage"]) for t in trades} == {(ETH, False, "ETHBreak", 1.0)}
    first = trades[0]
    assert (first["open_date"][:19], first["open_rate"], first["exit_reason"]) == ("2024-01-31 01:00:00", 101, "trailing_stop_loss")
    assert first["close_rate"] == pytest.approx(114, abs=.02) and first["trade_duration"] > 20 * 60
    assert all(t["amount"] * t["open_rate"] >= 20 > (t["amount"] - 0.001) * t["open_rate"] * .9 for t in trades)
    assert "recursive-verified 102 110 130" in native("recursive-analysis", "--timerange", "20240120-20240204", "--startup-candle", "102", "110", "130")
    table = native("lookahead-analysis", "--minimum-trade-amount", "1", *detail)
    row, = (line for line in table.splitlines() if "BouncePair.py │" in line)
    assert [x.strip() for x in row.split("│")[3:7]][0] == "No" and [x.strip() for x in row.split("│")[5:7]] == ["0", "0"]
