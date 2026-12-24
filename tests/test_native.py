"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。分钟切片仅覆盖两笔原交易各自的 UTC 日，不能用于连续行情研究。"""
import csv, fcntl, json, runpy, subprocess, sys
from pathlib import Path
from types import SimpleNamespace
from datetime import UTC, datetime
from freqtrade.persistence import Order, Trade, init_db
from unittest.mock import patch
from ccxt.async_support import binance
from freqtrade.data.btanalysis import load_backtest_stats
from freqtrade.enums import RunMode
from freqtrade.main import main
import pandas as pd, pytest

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
    # 用的是带「量成本」的生产配置：老标签拿着仓的 2、6、10、14、18 点都不再开，逐笔结果不变。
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
    static.write_text(json.dumps({"pairlists": [{"method": "StaticPairList"}]}))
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
    *((("量成本", "SP02"), *case) for case in COST)])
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
