"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。分钟切片仅覆盖两笔原交易各自的 UTC 日，不能用于连续行情研究。"""
import csv, json
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from ccxt.async_support import binance
from freqtrade.data.btanalysis import load_backtest_stats
from freqtrade.main import main

import pytest
@pytest.mark.parametrize("period,first,net", [
    ("20240426-20240427", "1714089600-1714165200", -0.10375918),
    ("20240722-20240723", "1721606400-1721682000", 0.30559903),
])
def test_native(tmp_path, period, first, net):
    config = "user_data/config-production.public.json"
    strategy = json.loads(Path(config).read_bytes())["strategy"]
    data = "tests/fb"
    expected = [(True, 0.1, "elapsed")]
    args = ["-c", config, "--userdir", str(tmp_path)]
    subprocess.run([sys.executable, "-m", "freqtrade", "show-config", *args], check=True)
    args += ["--strategy-path", "user_data/strategies"]
    names = subprocess.check_output([sys.executable, "-m", "freqtrade", "list-strategies", "-1", *args], text=True)
    assert names.splitlines().count(strategy) == 1
    args += ["--datadir", data, "--timerange", period]
    log = subprocess.check_output([sys.executable, __file__, "recursive-analysis", *args,
                                   "--startup-candle", "102", "110", "130"], stderr=subprocess.STDOUT, text=True)
    assert "recursive-verified 102 110 130" in log, log
    args += ["--timeframe-detail", "1m", "--fee", "0.0005"]
    # 逐笔核到首仓 21:00 UTC 自然到期，避免截入第二仓。前视和递归仍检查全天。
    audit_args = [first if x == period else x for x in args]
    subprocess.run([sys.executable, __file__, "backtesting", "--cache", "none", "--export", "trades", *audit_args], check=True)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"][strategy]["trades"]
    assert [(t["is_short"], t["amount"], t["exit_reason"]) for t in trades] == expected
    audit = [sys.executable, "user_data/adverse.py", next((tmp_path/"backtest_results").glob("*.zip")), data, strategy, "1200"]
    for tick in ("0.01", '{"AAVE/USDT:USDT":{"2024-04":0.01,"2024-05":0.01,"2024-06":0.01,"2024-07":0.01}}'):
        rows = csv.DictReader(subprocess.check_output([*audit, tick, "5"], text=True).splitlines())
        assert [round(float(t["net"]), 8) for t in rows] == [net]
    table = subprocess.check_output([sys.executable, __file__, "lookahead-analysis", "--minimum-trade-amount", "1", *args], text=True)
    row, = (line for line in table.splitlines() if strategy + ".py │" in line)
    assert [x.strip() for x in row.split("│")[1:-1]] == [strategy + ".py", strategy, "No", "1", "0", "0", ""]

if __name__ == "__main__":
    market = dict(
        id="AAVEUSDT", symbol="AAVE/USDT:USDT", base="AAVE", quote="USDT", settle="USDT",
        type="swap", spot=False, swap=True, contract=True, linear=True, active=True, contractSize=1,
        precision=dict(amount=0.1, price=0.01),
        limits=dict(amount=dict(min=0.1, max=9000), cost=dict(min=5, max=None)),
    )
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
