"""按项目锁定的 FT 和 CCXT 运行隔离交易进程演练。"""
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest


class ProductionTests(unittest.TestCase):
    def _probe(self, name):
        path = Path(__file__).resolve().parent / "native" / name
        with TemporaryDirectory() as temp:
            result = subprocess.run([sys.executable, "-I", "-B", str(path)], cwd=temp, timeout=160,
                                    env={"HOME": temp, "TMPDIR": temp, "PATH": "/usr/bin:/bin"},
                                    capture_output=True, check=True)
        return result

    def test_original_order_and_stop(self):
        self.assertEqual(self._probe("ft_probe.py").stdout.strip(), b"all native order scenarios passed")

    def test_partial_and_unknown_exit(self):
        self.assertEqual(self._probe("ft_terminal_exit.py").stdout.decode().strip(), "原生只减残仓，旧单保留待核")

    def test_guarded_worker_with_restart(self):
        self.assertEqual(len(self._probe("ft_worker_probe.py").stdout.splitlines()), 4)
