"""临时施工进程异常退出，检测、补写和续做全程只用临时项目。"""
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

from ops import board
from ops.dispatch import Dispatcher, Outcome, read_status
from ops.handoff import read_handoff


OWNER = """
from datetime import datetime, timezone
import fcntl, os, sys
with open('writer.lock', 'a+b') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    with open('rounds.log', 'a') as log:
        print(datetime.now(timezone.utc).isoformat(), 'bootstrap-test', 'started', os.getpid(), file=log)
        log.flush()
        os.fsync(log.fileno())
    print('locked', flush=True)
    sys.stdin.readline()
    os._exit(17)
"""


class BootstrapInterruption(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = folder / "state"
        self.root = folder / "project"
        self.root.mkdir()
        for name in ("Dajiangjun.md", "AGENTS.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / name, self.root / name)
        self.board = self.root / "明山看板.md"
        self.board.write_text("隔离施工")
        dispatcher = self.restart()
        with subprocess.Popen([sys.executable, "-I", "-B", "-c", OWNER], cwd=self.state,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as owner:
            try:
                self.assertEqual(owner.stdout.readline().strip(), "locked")
                self.assertEqual(dispatcher.tick(), "busy")
                self.assertEqual(self.board.read_text(), "隔离施工")
            finally:
                owner.communicate("\n", timeout=10)
            self.assertEqual(owner.returncode, 17)

    def restart(self, publish=None):
        return Dispatcher(self.state, root=self.root, publish=publish)

    def test_interruption_is_reported_once_before_resume_without_handoff(self):
        for _ in range(2):
            self.assertEqual(self.restart().tick(), "ready")
            self.assertEqual(read_status(self.state)["events"], 1)
            self.assertIsNone(read_status(self.state)["latest"])
            self.assertEqual(self.board.read_text().count("**异常**"), 1)
            self.assertIn("施工轮次已中断", self.board.read_text())
            self.assertFalse(read_handoff(self.state)["registered"])

        handled = []

        def resume(ctx):
            handled.extend((event.kind, event.key) for event in ctx.events)
            return Outcome("已从隔离施工断点续做")

        self.assertEqual(self.restart().tick(resume), "done")
        self.assertEqual(self.restart().tick(resume), "idle")
        self.assertEqual(handled, [("interrupt", "bootstrap-test")])
        self.assertEqual(read_status(self.state)["events"], 0)
        self.assertEqual(self.board.read_text().count("**异常**"), 1)
        self.assertEqual(self.board.read_text().count("**进度**"), 1)
        self.assertNotIn("后台首次接管", self.board.read_text())
        self.assertEqual(read_handoff(self.state), {"registered":False, "taken":False})

    def test_lost_board_acknowledgement_keeps_one_entry(self):
        def lost_ack(*args, **kwargs):
            board.add(*args, **kwargs)
            raise OSError("临时看板已落盘，未收到回执")

        with self.assertRaises(OSError):
            self.restart(lost_ack).tick()
        self.assertEqual(read_status(self.state)["events"], 1)
        self.assertEqual(self.restart().tick(), "ready")
        self.assertEqual(self.board.read_text().count("**异常**"), 1)
        with self.restart()._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM reports WHERE sent=1").fetchone()[0], 1)
