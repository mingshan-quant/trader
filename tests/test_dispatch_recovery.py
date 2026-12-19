"""只在临时库核对正常收尾后才到达的远端终态。不接触外部服务。"""

from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock

from ops.dispatch import Dispatcher, Outcome, Receipt, read_status


class LateReceipt(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.state = base / "project", base / "state"
        self.root.mkdir()
        for name in ("Dajiangjun.md", "AGENTS.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / name, self.root / name)
        self.board = self.root / "明山看板.md"
        self.board.write_text("隔离演练")
        self.send = Mock(return_value=Receipt("pending", "accepted"))
        self.absent = Mock(return_value=Receipt("absent", "verified-final"))
        self.queue().enqueue("nudge", "sample")

    def queue(self):
        return Dispatcher(self.state, root=self.root)

    def submit(self, resume=None):
        def work(ctx):
            ctx.remote("github", "example", self.send)
            return Outcome("等待远端终态", resume=resume)
        self.assertEqual(self.queue().tick(work), "done")

    def test_no_explicit_resume_late_failure_survives_restart_and_runs_once(self):
        self.submit()
        work = Mock(return_value=Outcome("已接手原事项，未重发"))
        self.assertEqual(self.queue().tick(work, reconcile=lambda a: Receipt("pending", a.proof)),
                         "blocked")
        self.assertEqual(read_status(self.state)["events"], 0)
        self.assertEqual(self.queue().tick(reconcile=self.absent), "ready")
        self.assertEqual(read_status(self.state)["outstanding"], 0)
        self.assertEqual(read_status(self.state)["events"], 1)
        self.assertIn("未生效", self.board.read_text())
        self.assertEqual(self.queue().tick(work, reconcile=self.absent), "done")
        self.assertEqual([e.kind for e in work.call_args.args[0].events], ["resume"])
        self.assertEqual(self.queue().tick(work, reconcile=self.absent), "idle")
        self.assertEqual(self.board.read_text().count("未生效"), 1)
        self.send.assert_called_once()
        self.absent.assert_called_once()
        work.assert_called_once()

    def test_failed_resume_insert_rolls_back_terminal_receipt(self):
        self.submit()
        with self.queue()._connect() as db:
            db.execute("CREATE TRIGGER stop_resume BEFORE INSERT ON events WHEN NEW.kind='resume' "
                       "BEGIN SELECT RAISE(ABORT,'simulated interruption'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.queue().tick(reconcile=self.absent)
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.assertEqual(read_status(self.state)["events"], 0)
        with self.queue()._connect() as db:
            db.execute("DROP TRIGGER stop_resume")
        self.assertEqual(self.queue().tick(reconcile=self.absent), "ready")
        self.assertEqual(read_status(self.state)["events"], 1)
        self.send.assert_called_once()

    def test_existing_resume_is_reused(self):
        self.submit(resume="explicit")
        work = Mock(return_value=Outcome("已复核"))
        self.assertEqual(self.queue().tick(work, reconcile=self.absent), "done")
        self.assertEqual([e.key for e in work.call_args.args[0].events], ["explicit"])
        self.assertEqual(self.queue().tick(work, reconcile=self.absent), "idle")
        self.send.assert_called_once()
        work.assert_called_once()

    def test_applied_without_followup_stays_idle(self):
        self.submit()
        work = Mock()
        self.assertEqual(self.queue().tick(work, reconcile=lambda a: Receipt("applied", "ok")), "idle")
        self.assertEqual(read_status(self.state)["outstanding"], 0)
        self.send.assert_called_once()
        work.assert_not_called()
