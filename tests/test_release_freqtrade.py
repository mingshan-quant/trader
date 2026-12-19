"""用真实 Freqtrade ORM 在临时库演练，不初始化交易所和交易进程。"""

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


def make_fixture():
    from freqtrade.enums import TradingMode
    from freqtrade.persistence import Order, Trade, init_db

    path = Path.cwd() / "synthetic.sqlite3"
    if path.exists() or path.is_symlink():
        raise FileExistsError(path)
    init_db("sqlite:///" + str(path))
    pair = "SIM/USDT:USDT"
    trade = Trade(exchange="binance", pair=pair, is_open=True, trading_mode=TradingMode.FUTURES,
                  is_short=False, leverage=1.0, open_rate=10.0, amount=2.0, stake_amount=20.0,
                  fee_open=0.0, fee_close=0.0, stop_loss=9.8)
    trade.orders = [
        Order(ft_order_side="buy", ft_pair=pair, ft_is_open=True, ft_amount=3.0,
              ft_price=10.0, order_id="test-entry", status="open", symbol=pair, order_type="limit",
              side="buy", price=10.0, amount=3.0, filled=2.0, remaining=1.0),
        Order(ft_order_side="stoploss", ft_pair=pair, ft_is_open=True, ft_amount=2.0,
              ft_price=9.8, order_id="test-stop", status="open", symbol=pair, order_type="stop",
              side="sell", price=9.8, amount=2.0, filled=0.0, remaining=2.0, stop_price=9.8),
    ]
    Trade.session.add(trade)
    Trade.commit()


def dry_config():
    return {
        "exchange": {"name": "binance", "pair_whitelist": ["SIM/USDT:USDT"]},
        "trading_mode": "futures", "margin_mode": "isolated", "timeframe": "15m",
        "max_open_trades": 1, "stake_currency": "USDT", "stake_amount": 20,
        "tradable_balance_ratio": 0.9, "last_stake_amount_min_ratio": 0.5,
        "dry_run": True, "dry_run_wallet": 100, "exit_pricing": {"price_side": "other"},
        "entry_pricing": {"price_side": "other"}, "stoploss": -0.02,
        "minimal_roi": {"0": 0.1}, "pairlists": [{"method": "StaticPairList"}],
        "internals": {}, "dataformat_ohlcv": "feather", "dataformat_trades": "feather",
    }


class NativeStorageTests(unittest.TestCase):
    def test_cumulative_forecast_reloaded_by_fresh_process(self):
        from ops.release.history_probe import measure
        first, last = measure(2, (4, 8))["runs"]
        self.assertGreater(last["primary_bytes"], first["primary_bytes"])
        for row in (first, last):
            self.assertEqual(row["primary_bytes"], row["backup_bytes"])
            self.assertGreater(row["read_peak_bytes"], 0)

    def test_production_configuration_rejected_before_opening_database(self):
        from ops.release.orm_probe import probe
        for opts in ({"dry_run": False}, {"margin_mode": "cross"}, {"db_url": "ignored"}):
            with self.assertRaises(ValueError):
                probe("nonexistent", dry_config() | opts, interpreter=sys.executable, timeout=30)

    def test_offline_orm_reads_restored_partial_and_stop_on_independent_copy(self):
        from ops.release.orm_probe import probe
        from ops.release.snapshot import digest, restore, seal, snapshot
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--fixture"],
                           cwd=folder, env={"HOME": folder, "TMPDIR": folder, "PATH": "/usr/bin:/bin"},
                           timeout=90, check=True, capture_output=True)
            source = root / "synthetic.sqlite3"
            before = digest(source)
            first = probe(source, dry_config(), interpreter=sys.executable, timeout=90)
            self.assertEqual(first["open"]["open_trades"], 1)
            self.assertEqual(first["open"]["open_orders"], 2)
            backup = root / "copy"
            restored = root / "restored"
            private = os.urandom(32)
            checksum = snapshot(source, backup)
            seal(backup, root / "archive", key=private, expected=checksum)
            restore(root / "archive", restored, key=private, expected=checksum)
            second = probe(restored, dry_config(), interpreter=sys.executable, timeout=90)
            self.assertEqual(first["open"], second["open"])
            self.assertEqual(first["version"], second["version"])
            self.assertEqual(digest(source), before)
            self.assertEqual(digest(restored), checksum)


if __name__ == "__main__" and sys.argv[1:] == ["--fixture"]:
    make_fixture()
