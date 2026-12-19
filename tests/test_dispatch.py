"""全部使用临时目录和本地假进程，无真实账户、模型、外部写入或系统定时器。"""

import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock

from ops import board
from ops.dispatch import Dispatcher, Outcome, Receipt, Stalled, Unavailable, Wait, read_status


ROOT = Path(__file__).resolve().parents[1]


class DispatchTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.repo = Path(work.name).resolve() / "项目"
        self.repo.mkdir()
        self.state = Path(work.name) / "状态"
        for name in ("AGENTS.md", "Dajiangjun.md"):
            shutil.copyfile(ROOT / name, self.repo / name)
        (self.repo / "明山看板.md").write_text("隔离待办")
        self.now = 100
        self.board = {}
        self.dispatch = self.restart()

    def restart(self):
        def publish(category, body, event_id, *, root):
            self.assertEqual(root, self.repo)
            self.board.setdefault(event_id, (category, body))
        return Dispatcher(self.state, root=self.repo, clock=lambda: self.now,
                          publish=publish, trusted_ids=(111, 222, 333))

    def rows(self, sql):
        db = sqlite3.connect(self.state / "dispatch.sqlite3")
        self.addCleanup(db.close)
        return db.execute(sql).fetchall()

    def subprocess(self, body):
        prefix = """
from pathlib import Path
from ops.dispatch import Dispatcher, Outcome
import os, sys
d = Dispatcher(Path(sys.argv[1]), root=Path(sys.argv[2]), clock=lambda: int(sys.argv[3]))
"""
        return subprocess.run([sys.executable, "-B", "-c", prefix + body,
                               self.state, self.repo, str(self.now)], cwd=ROOT,
                              timeout=10, capture_output=True, text=True, check=False)

    def test_idle_identity_duplicates_and_no_report_loops(self):
        worker = Mock(return_value=Outcome("已复核"))
        self.assertEqual(self.dispatch.tick(worker), "idle")
        self.assertFalse(self.dispatch.commit(999, "f" * 40))
        self.assertTrue(self.dispatch.commit(222, "f" * 40))
        self.assertFalse(self.dispatch.commit(111, "f" * 40))
        self.assertTrue(self.dispatch.enqueue("nudge", "ask-01"))
        self.assertFalse(self.dispatch.enqueue("nudge", "ask-01"))
        with self.assertRaises(ValueError):
            self.dispatch.enqueue("report", "own")
        with self.assertRaises(ValueError):
            self.dispatch.enqueue("review", "自由文字")
        self.assertEqual(self.dispatch.tick(), "ready")
        worker.assert_not_called()
        self.assertEqual(self.dispatch.tick(worker), "done")
        self.assertFalse(self.restart().commit(333, "f" * 40))
        self.assertEqual(self.dispatch.tick(worker), "idle")
        worker.assert_called_once()
        self.assertEqual(len(self.board), 1)
        with self.assertRaises(RuntimeError):
            worker.call_args.args[0].checkpoint("已无写入权")

    def test_single_writer_and_concurrent_intake(self):
        self.dispatch.enqueue("research", "low")
        self.dispatch.enqueue("risk", "high")

        def worker(ctx):
            self.assertEqual([e.key for e in ctx.events], ["high", "low"])
            self.assertFalse(ctx.new_work())
            contender = self.subprocess("""
assert d.tick(lambda c: Outcome("不可执行")) == "busy"
assert d.enqueue("nudge", "later")
assert not d.enqueue("nudge", "later")
""")
            self.assertEqual(contender.returncode, 0, contender.stderr)
            self.assertEqual(self.restart().tick(), "busy")
            self.assertTrue(ctx.new_work())
            self.assertEqual(read_status(self.state)["latest"]["state"], "running")
            return Outcome("本轮已处理", resume="step2")
        self.assertEqual(self.dispatch.tick(worker), "done")
        followup = Mock(return_value=Outcome("续办完成"))
        self.assertEqual(self.restart().tick(followup), "done")
        self.assertEqual([e.key for e in followup.call_args.args[0].events], ["later", "step2"])
        self.assertEqual(self.dispatch.tick(followup), "idle")

    def test_due_unchanged_requeued_without_worker_then_status_changes(self):
        self.dispatch.enqueue("nudge", "start")
        self.dispatch.tick(lambda c: Outcome("待复查", waits=(Wait("data", 110, 10),)),
                           signals={"data": "baseline"})
        self.now = 144
        worker = Mock(return_value=Outcome("已处理"))
        self.assertEqual(self.restart().tick(worker, signals={"data": "baseline"}), "idle")
        worker.assert_not_called()
        self.assertEqual(self.rows("SELECT deadline FROM waits"), [(150,)])
        self.assertEqual(self.rows("SELECT outcome FROM reviews"), [("unchanged",)])
        self.assertEqual(self.dispatch.tick(worker, signals={"data": "v2"}), "done")
        self.assertEqual(worker.call_args.args[0].events[0].kind, "wake")
        self.assertEqual(self.dispatch.tick(worker, signals={"data": "v2"}), "idle")
        worker.assert_called_once()

    def test_due_crash_after_claim_exactly_one_completion(self):
        self.dispatch.enqueue("nudge", "start")
        self.dispatch.tick(lambda c: Outcome("待复查", waits=(Wait("data", 110, 5, False),)),
                           signals={"data": "before"})
        self.assertEqual(self.dispatch.tick(signals={"data": "after"}), "idle")
        self.now = 110
        crashed = self.subprocess("""
def run(ctx):
    assert ctx.events[0].kind == 'due'
    ctx.checkpoint("登记检查点")
    os._exit(17)
d.tick(run, signals={"data": "after"})
""")
        self.assertEqual(crashed.returncode, 17, crashed.stderr)
        self.now = 160
        worker = Mock(return_value=Outcome("续办成功"))
        self.assertEqual(self.restart().tick(worker, signals={"data": "after"}), "done")
        ctx = worker.call_args.args[0]
        self.assertEqual(ctx.previous["state"], "interrupted")
        self.assertEqual(ctx.previous["checkpoint"], "登记检查点")
        self.assertEqual(len(ctx.events), 1)
        self.assertEqual(self.restart().tick(worker, signals={"data": "after"}), "idle")
        self.assertEqual(self.rows("SELECT count(*) FROM events WHERE kind='due' AND done_by IS NOT NULL"),
                         [(1,)])
        worker.assert_called_once()

    def test_unconfirmed_after_normal_exit_or_crash_cannot_be_sent_twice(self):
        sent = Mock(return_value=Receipt("pending", "queued"))
        self.dispatch.enqueue("review", "queued")
        def submit(ctx):
            ctx.remote("github", "same-release", sent)
            return Outcome("已提交，待远端读回", resume="readback")
        self.dispatch.tick(submit)
        self.assertEqual(self.restart().tick(submit), "blocked")
        self.assertEqual(self.restart().tick(submit, reconcile=lambda a: Receipt("pending", "working")),
                         "blocked")
        def resume(ctx):
            self.assertEqual(ctx.remote("github", "same-release", sent), Receipt("applied", "ok"))
            def interrupted(rid, key):
                raise ConnectionError
            ctx.remote("chengxiang", "upgrade", interrupted)
        with self.assertRaises(ConnectionError):
            self.restart().tick(resume, reconcile=lambda a: Receipt("applied", "ok"))
        self.assertEqual(self.restart().tick(resume), "blocked")
        def resume_again(ctx):
            self.assertFalse(ctx.pending)
            self.assertEqual(ctx.remote("chengxiang", "upgrade", sent), Receipt("applied", "accepted"))
            return Outcome("已确认")
        self.assertEqual(self.restart().tick(resume_again,
                         reconcile=lambda a: Receipt("applied", "accepted")), "done")
        sent.assert_called_once()
        self.assertEqual(self.rows("SELECT state FROM actions ORDER BY id"), [("applied",), ("applied",)])

    def test_retry_only_with_verified_absence(self):
        self.dispatch.enqueue("nudge", "first")
        def send(ctx):
            ctx.remote("github", "deploy", lambda *a: Receipt("absent", "not-proven"))
        with self.assertRaises(ValueError):
            self.dispatch.tick(send)
        sent = Mock(return_value=Receipt("applied", "ok"))
        def retry(ctx):
            ctx.remote("github", "deploy", sent)
            return Outcome("已核实")
        self.assertEqual(self.dispatch.tick(retry), "blocked")
        self.assertEqual(self.dispatch.tick(retry, reconcile=lambda a: Receipt("absent", "terminal")),
                         "done")
        sent.assert_called_once()
        self.assertEqual(self.rows("SELECT state FROM actions ORDER BY id"), [("absent",), ("applied",)])

    def test_no_false_handoff_after_failed_commit(self):
        self.dispatch.enqueue("handoff", "final")
        with self.assertRaises(ValueError):
            self.dispatch.tick(lambda c: Outcome("未提交", resume="bad", waits=(Wait("bad", 90, 5),)))
        self.assertEqual(next(iter(self.board.values()))[0], "异常")
        self.assertEqual(self.rows("SELECT kind,done_by FROM events"), [("handoff", None)])
        self.assertEqual(self.restart().tick(lambda c: Outcome("接手未验项目并登记", resume="next")), "done")
        self.assertIn("首次接管", list(self.board.values())[-1][1])
        self.assertEqual(self.restart().tick(lambda c: Outcome("续做完成")), "done")
        self.assertEqual(self.dispatch.tick(), "idle")

    def test_report_outbox_survives_interruption(self):
        self.dispatch.enqueue("nudge", "step")
        self.dispatch.publish = Mock(side_effect=OSError("看板暂不可写"))
        worker = Mock(return_value=Outcome("已处理"))
        with self.assertRaises(OSError):
            self.dispatch.tick(worker)
        self.assertEqual(self.restart().tick(worker), "idle")
        self.assertEqual(len(self.board), 1)
        self.assertEqual(self.restart().tick(worker), "idle")
        worker.assert_called_once()

    def test_expired_or_quota_exhaustion_not_retried(self):
        for reason in ("auth", "quota", "version", "permission"):
            worker = Mock(side_effect=Unavailable(reason, "agent"))
            self.dispatch.enqueue("nudge", reason)
            self.assertEqual(self.dispatch.tick(worker, signals={"agent": "down"}), "blocked")
            self.assertEqual(self.restart().tick(worker, signals={"agent": "down"}), "blocked")
            self.assertEqual(self.restart().tick(worker), "blocked")
            self.assertEqual(self.restart().tick(lambda c: Outcome("已恢复"), signals={"agent": "ok"}), "done")
            worker.assert_called_once()
        self.assertEqual(len(self.board), 8)

    def test_bootstrap_process_still_alive_and_dead(self):
        log = self.state / "rounds.log"
        log.write_text(f"2026-12-19 bootstrap-01 started {os.getpid()}\n")
        self.assertEqual(self.dispatch.tick(), "busy")
        exited = subprocess.check_output([sys.executable, "-B", "-c", "import os;print(os.getpid())"],
                                         text=True).strip()
        log.write_text(f"2026-12-19 bootstrap-01 started {exited}\n")
        self.assertEqual(self.dispatch.tick(), "ready")
        self.assertEqual(self.restart().tick(lambda c: Outcome("施工续做")), "done")
        self.assertEqual(self.restart().tick(), "idle")

    def test_waiting_and_silence_are_not_stalls(self):
        # 绝对路径指向临时目录中的睡眠桩，不运行实际 CLI。
        child = self.state / "codex"
        child.write_text("#!/bin/sh\nexec /bin/sleep 0.08\n")
        child.chmod(0o700)
        self.dispatch.enqueue("nudge", "step")
        def wait(ctx):
            for signal in ("waiting", "unknown", "progress"):
                self.assertEqual(ctx.run_ai([child], observe=lambda p: signal,
                                            measured_gap=0.015, poll=0.005), 0)
            return Outcome("正常等待后已办")
        self.assertEqual(self.dispatch.tick(wait), "done")

    def test_stalled_child_dead_before_takeover_and_no_replay(self):
        child = self.state / "codex"
        child.write_text("#!/bin/sh\nexec /bin/sleep 3\n")
        child.chmod(0o700)
        self.dispatch.enqueue("nudge", "stuck")
        sent = Mock(return_value=Receipt("pending", "queued"))
        observed = []
        def first(ctx):
            ctx.remote("github", "a", sent)
            ctx.run_ai([child], observe=lambda p: observed.append(p) or "stalled",
                       measured_gap=0.02, poll=0.005)
        with self.assertRaises(Stalled):
            self.dispatch.tick(first)
        self.assertIsNotNone(observed[-1].returncode)
        self.assertEqual(self.restart().tick(first), "blocked")
        def next_round(ctx):
            self.assertEqual(ctx.previous["state"], "stalled")
            self.assertEqual(ctx.remote("github", "a", sent), Receipt("applied", "remote-ok"))
            return Outcome("接管完成")
        self.assertEqual(self.restart().tick(next_round, reconcile=lambda a: Receipt("applied", "remote-ok")),
                         "done")
        sent.assert_called_once()

    def test_preflight_rejects_changed_mandate(self):
        self.dispatch.enqueue("nudge", "step")
        (self.repo / "Dajiangjun.md").write_text("改动")
        worker = Mock()
        with self.assertRaises(ValueError):
            self.dispatch.tick(worker)
        worker.assert_not_called()
        self.assertEqual(self.dispatch.tick(), "ready")

    def test_review_changes_require_fresh_evidence_and_criteria(self):
        def submit(evidence, criteria):
            return self.dispatch.commit(111, "a" * 40, evidence=evidence * 64, criteria=criteria * 64)
        self.assertTrue(submit("b", "c"))
        self.dispatch.tick(lambda c: Outcome("复核完成"))
        self.assertFalse(submit("b", "c"))
        self.assertTrue(submit("d", "c"))
        self.assertTrue(submit("d", "e"))
        self.assertFalse(submit("d", "e"))
        self.assertTrue(submit("b", "c"))
        self.assertEqual(read_status(self.state)["events"], 3)

    def test_real_local_board_and_offline_replay(self):
        d = Dispatcher(self.state, root=self.repo)
        d.enqueue("nudge", "first")
        d.tick(lambda c: Outcome("隔离演练已完成"))
        d.enqueue("nudge", "second")
        d.tick(Mock(side_effect=Unavailable("auth", "login")), signals={"login": False})
        file = self.repo / "明山看板.md"
        self.assertIn("后台轮次结束", file.read_text())
        self.assertIn("登录失效", file.read_text())
        replay = self.state / "offline-events"
        replay.mkdir()
        event = {"id": "f"*32, "kind": "halt", "ts": 1000, "symbol": "", "side": "",
                 "quantity": "", "reason": "演练注入"}
        (replay / (event["id"] + ".json")).write_text(json.dumps(event))
        self.assertNotIn("账户全停", file.read_text())
        self.assertEqual(board.ingest(replay, root=self.repo), 1)
        self.assertEqual(board.ingest(replay, root=self.repo), 0)
        self.assertEqual(file.read_text().count("账户全停"), 1)
        self.assertIn("隔离待办", file.read_text())
        self.assertEqual(read_status(self.state)["held"], ["login"])

    def test_parent_crash_does_not_release_inherited_child_lock(self):
        child = self.state / "local-test.py"
        child.write_text("""
from pathlib import Path
import time
stop = Path(__file__).with_name('stop')
end = time.monotonic() + 5
while not stop.exists() and time.monotonic() < end:
    time.sleep(0.01)
""")
        self.dispatch.enqueue("nudge", "step")
        parent = self.subprocess("""
import subprocess
def run(ctx):
    subprocess.Popen([sys.executable,'-B',d.state/'local-test.py'], pass_fds=(ctx.lock_fd,),
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os._exit(18)
d.tick(run)
""")
        try:
            self.assertEqual(parent.returncode, 18, parent.stderr)
            self.assertEqual(self.restart().tick(), "busy")
        finally:
            (self.state / "stop").touch()
        end = time.monotonic() + 5
        while self.dispatch.tick() == "busy" and time.monotonic() < end:
            time.sleep(0.01)
        self.assertEqual(self.restart().tick(lambda c: Outcome("原子进程已退出")), "done")
        self.assertEqual(read_status(self.state)["events"], 0)

    def test_bad_summary_not_committed_or_written_to_outbox(self):
        d = Dispatcher(self.state, root=self.repo)
        self.assertIsNone(read_status(self.state))
        d.enqueue("nudge", "step")
        with self.assertRaises(ValueError):
            d.tick(lambda c: Outcome("多行\n摘要"))
        self.assertEqual(read_status(self.state)["events"], 1)
        self.assertEqual(d.tick(lambda c: Outcome("安全摘要")), "done")
        self.assertNotIn("多行", (self.repo / "明山看板.md").read_text())
