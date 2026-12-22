"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。分钟切片仅覆盖两笔原交易各自的 UTC 日，不能用于连续行情研究。"""
import csv, fcntl, json, runpy, subprocess, sys
from pathlib import Path
from datetime import UTC, datetime
from types import SimpleNamespace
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


# 三币同一时间收盘，同号委托，LINK、SOL 做多；前两仓合计到线，只停自己的标签。
MULTI = tuple((*row, *((0.001, -0.001) * 10)) for row in (A, B, (1, *WIN[1:])))
# allowed 依次为本标签、另一标签。
@pytest.mark.parametrize("tags", [("FailedBounce", "SP02"), ("SP02", "FailedBounce")])
@pytest.mark.parametrize("at,trades,forged,allowed", [
    (0, [], {}, [True, True]),
    (YEAR - 1, MULTI, {}, [False, True]),
    (YEAR, [], {}, [False, False]),  # 到期都停，重启不续期
    (YEAR - 1, [A, A], {}, [True, True]),  # 累计 -1528，未到线
    (YEAR - 1, [A, B], {}, [False, True]),  # 恰到 -1530，漏计手续费或资金费就到不了
    (YEAR - 1, [A, (1, *B[1:])], {}, [True, True]),  # 两标签合计到线，各自未到
    (YEAR - 1, [A, B, WIN], {}, [False, True]),  # 盈利和资金费补回后不重开
    (YEAR - 1, [WIN] * 8, {}, [True, True]),
    (YEAR - 1, [WIN] * 9, {}, [False, True]),  # 满九笔
    (YEAR - 1, [(0, None)], {}, [False, True]),  # 未平仓
    (YEAR - 1, [WIN[:3]], {}, [False, True]),  # 资金费流水缺一笔，不写结算
    *((YEAR - 1, [WIN], {key: 0}, [False, True]) for key in ("tag", "pair", "opened", "closed")),  # 归属不符
])
def test_trial(tmp_path, monkeypatch, tags, at, trades, forged, allowed):
    from ops.risk.settle import collect
    (root := tmp_path / "risk").mkdir()
    monkeypatch.setattr("time.time", lambda: START + at)
    init_db("sqlite://")
    bot = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](
        dict(runmode=RunMode.LIVE, user_data_dir=tmp_path))
    for now in (START, START + at):
        bot.bot_loop_start(datetime.fromtimestamp(now, UTC))
    duration = (176 if trades == MULTI else 20) * 3600000
    book = {((START + 86400 * (0 if trades == MULTI else day) + 3600) * 1000,
             ("AAVE", "LINK", "SOL")[day] if trades == MULTI else "AAVE"): trade for day, trade in enumerate(trades)}
    for (opened, coin), (tag, pnl, *_) in book.items():
        pair, short = coin + "/USDT:USDT", coin == "AAVE"
        closed = None if pnl is None else opened + duration
        Trade.session.add(Trade(
            pair=pair, exchange="binance", strategy="BouncePair", enter_tag=tags[tag], is_short=short, is_open=not closed,
            amount=0.1, stake_amount=10, open_rate=100, fee_open=0, open_date=datetime.fromtimestamp(opened / 1000, UTC),
            close_date=closed and datetime.fromtimestamp(closed / 1000, UTC),
            orders=[Order(ft_order_side=side, ft_pair=pair, ft_is_open=False, ft_amount=0.1, ft_price=100,
                          order_id=str(ms), status="closed", filled=0.1)
                    for side, ms in (("sell" if short else "buy", opened), ("buy" if short else "sell", closed)) if ms]))
        Trade.commit()
    def fills(q):
        assert q["endTime"] - q["startTime"] <= 7 * 86400000
        opened = (START + 3600) * 1000 if trades == MULTI else q["startTime"] + 60000
        coin, direction = q["symbol"][:-4], -1 if q["symbol"] == "AAVEUSDT" else 1
        return [
            dict(id=ms, orderId=ms, time=ms, symbol=q["symbol"], side=side, qty="0.1", quoteQty=str(quote),
                 price=str(quote * 10), commission="0.005", commissionAsset="USDT", realizedPnl=str(direction * (quote - 10)))
            for side, ms, quote in (("SELL" if direction < 0 else "BUY", opened, 10),
                                    ("BUY" if direction < 0 else "SELL", opened + duration,
                                     10 + direction * book[opened, coin][1]))
            if q["startTime"] <= ms <= q["endTime"]]
    venue = SimpleNamespace(
        fapiPrivateGetUserTrades=fills,
        fapiPublicGetKlines=lambda q: [[q["startTime"], "100", "999", "1", "100", "1", q["startTime"] + 59999]],
        fapiPublicGetFundingRate=lambda q: [
            dict(symbol=q["symbol"], fundingTime=q["startTime"] + hour * 3600000) for hour in range(7, 215, 8)],
        fapiPrivateGetIncome=lambda q: [
            dict(symbol=q["symbol"], asset="USDT", incomeType="FUNDING_FEE", tranId=hour, income=str(fee),
                 time=q["startTime"] + 60000 + hour * 3600000)
            for hour, fee in zip(range(7, 176, 8), book[q["startTime"] + 60000, q["symbol"][:-4]][2:])])
    collect(root, SimpleNamespace(trades=lambda **_: {
        "trades": [t.to_json() for t in Trade.get_trades(Trade.is_open.is_(False))]}), venue)
    if trades == MULTI:
        assert {json.loads(p.read_bytes())["pair"] for p in root.glob("closed-*.json")} == {c+"/USDT:USDT" for _, c in book}
    for path in root.glob("closed-*.json"):
        path.write_text(json.dumps(dict(json.loads(path.read_bytes()), **forged)))
    # 占住守护写锁并给足有效期，只留停开判定起作用。
    with (root / ".writer").open("w+b", 0) as owner:
        owner.write(b"9999999999")
        fcntl.flock(owner, fcntl.LOCK_EX)
        assert [bot.confirm_trade_entry(PAIR, "short", 100, 0.1, "market", None, entry_tag=tag) for tag in tags] == allowed
