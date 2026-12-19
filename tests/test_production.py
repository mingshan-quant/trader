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
        self.assertCountEqual(self._probe("ft_worker_probe.py").stdout.decode().splitlines(), [
            "双路独立采样、平台受限、无整户凭据只减及拒绝留待办通过",
            "停止态及同一实例核验通过",
            "原生重载、四个回调及采样或留存失联拒绝核验通过",
            "全停触发及拒绝后保留待办通过",
            "独立进程保锁恢复、停止后受控只减重试、归零不解锁通过",
        ])
