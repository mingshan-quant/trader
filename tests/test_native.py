"""仅在这个离线测试进程里固定 CCXT 市场规格。回测、撮合、交收及前视检查全部走原生。"""
import csv, hashlib
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch
from ccxt.async_support import binance
from freqtrade.data.btanalysis import load_backtest_stats
from freqtrade.main import main


def test_sp02_freeze():
    root = Path("ops/research/SP02")
    for idx, path in ((0, root / "登记.md"), (2, root.parent / "R-FB01/research.json")):
        assert (root / "freeze.txt").read_text().splitlines()[idx] == f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}"


def test_native(tmp_path):
    strategy, config = "FailedBounce", "user_data/config-production.public.json"
    data, period = "tests/fb", "20240401-20240801"
    expected = [(True, 0.1, "elapsed")] * 2
    args = ["-c", config, "--userdir", str(tmp_path)]
    subprocess.run([sys.executable, "-m", "freqtrade", "show-config", *args], check=True)
    args += ["--strategy-path", "user_data/strategies"]
    names = subprocess.check_output([sys.executable, "-m", "freqtrade", "list-strategies", "-1", *args], text=True)
    assert all(names.splitlines().count(n) == 1 for n in (strategy, "SP02"))
    args += ["--datadir", data, "--timerange", period, "--timeframe-detail", "1m", "--fee", "0.0005"]
    subprocess.run([sys.executable, __file__, "backtesting", "--cache", "none", "--export", "trades", *args], check=True)
    trades = load_backtest_stats(tmp_path / "backtest_results")["strategy"][strategy]["trades"]
    assert [(t["is_short"], t["amount"], t["exit_reason"]) for t in trades] == expected
    audit = [sys.executable, "user_data/adverse.py", next((tmp_path/"backtest_results").glob("*.zip")), data, strategy, "1200"]
    for tick in ("0.01", '{"AAVE/USDT:USDT":{"2024-04":0.01,"2024-05":0.01,"2024-06":0.01,"2024-07":0.01}}'):
        rows = csv.DictReader(subprocess.check_output([*audit, tick, "5"], text=True).splitlines())
        assert [round(float(t["net"]), 8) for t in rows] == [-0.10375918, 0.30559903]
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
