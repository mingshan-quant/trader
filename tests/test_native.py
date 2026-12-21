"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。"""
import csv
import hashlib
from pathlib import Path
import pytest
import subprocess
import sys
from unittest.mock import patch

from ccxt.async_support import binance
from freqtrade.data.btanalysis import load_backtest_stats
from freqtrade.main import main


def test_sp02_freeze():
    root = Path("ops/research/SP02")
    paths = [root / "登记.md", Path("user_data/strategies/SP02.py"),
             root.parent / "R-FB01/research.json", root / "config-production.public.json"]
    assert (root / "freeze.txt").read_text().splitlines() == [
        f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.name}" for p in paths]


@pytest.mark.parametrize("strategy,config,data,period,expected", [
    ("SV34", "ops/research/SP02/config-production.public.json", "tests/aave", "20240411-20240417",
     [(False, 0.1, "stop_loss"), (True, 0.1, "elapsed")]),
    ("FailedBounce", "user_data/config-production.public.json", "tests/fb", "20240401-20240801",
     [(True, 0.1, "elapsed")] * 2),
])
def test_native(tmp_path, strategy, config, data, period, expected):
    args = ["-c", config, "--userdir", str(tmp_path)]
    subprocess.run([sys.executable, "-m", "freqtrade", "show-config", *args], check=True)
    args += ["--strategy-path", "user_data/strategies"]
    names = subprocess.check_output([sys.executable, "-m", "freqtrade", "list-strategies", "-1", *args], text=True)
    assert names.splitlines().count(strategy) == 1
    args += ["--datadir", data, "--timerange", period, "--timeframe-detail", "1m", "--fee", "0.0005"]
    subprocess.run([sys.executable, __file__, "backtesting", "--cache", "none", "--export", "trades", *args], check=True)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"][strategy]["trades"]
    assert [(t["is_short"], t["amount"], t["exit_reason"]) for t in trades] == expected
    output = tmp_path / "bias.csv"
    subprocess.run([sys.executable, __file__, "lookahead-analysis", "--minimum-trade-amount", "1",
                    "--lookahead-analysis-exportfilename", output, *args], check=True)
    with output.open(newline="") as f:
        _, row = csv.reader(f)
    assert row == [strategy + ".py", strategy, "False", str(len(expected)), "0", "0", ""]


if __name__ == "__main__":
    market = dict(
        id="AAVEUSDT", symbol="AAVE/USDT:USDT", base="AAVE", quote="USDT", settle="USDT",
        type="swap", spot=False, swap=True, contract=True, linear=True, active=True, contractSize=1,
        precision=dict(amount=0.1, price=0.01),
        limits=dict(amount=dict(min=0.1, max=9000), cost=dict(min=5, max=None)),
    )
    with patch.object(binance, "fetch_markets", return_value=[market]):
        main()
