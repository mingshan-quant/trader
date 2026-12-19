"""私有目录模拟登记与写锁交错，只运行本地入口、派工库和回执替身。"""
from contextlib import chdir
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from ops import host
from ops.dispatch import Outcome, Wait, read_status
from ops.handoff import read_handoff, register


class LockedTopics(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.state = home / "project", home / "state"
        self.root.mkdir()
        for name in ("AGENTS.md", "Dajiangjun.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / name, self.root / name)
        (self.root / "明山看板.md").write_text("隔离轮次")
        self.q = host._HostDispatcher(self.state, root=self.root, publish=lambda *a, **kw: None)
        self.q.recheck = 60
        self.batches = []
        self.lock = self.enterContext((self.state / "writer.lock").open("ab"))

    def write(self, name, value):
        folder = self.state / "research" / name
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "registration.md"
        path.write_text(value)
        return path

    def sample(self):
        return dict(codex="subscription", **host.research_signals(self.state))

    def receive(self, ctx):
        self.batches.append(tuple(e.kind for e in ctx.events))
        return Outcome("已保存隔离回执")

    def test_handoff_does_not_consume_other_work(self):
        old = self.write("r002", "第一次")
        self.q.enqueue("nudge", "set-wait")
        due = time.time() + 3600
        self.q.tick(lambda _: Outcome("登记", waits=(Wait("r002", due, 60),)), signals=self.sample())
        for name in ("goal.md", "acceptance.md", "阶段验收.md"):
            (self.state / name).write_text("临时验收材料")
        fcntl.flock(self.lock, fcntl.LOCK_EX)
        stamp = datetime.now(timezone.utc).isoformat()
        log = self.state / "rounds.log"
        log.write_text(f"{stamp} t01 started {os.getpid()}\n")
        register(self.q, "t01", self.lock.fileno())
        old.write_text("新证据")
        self.q.enqueue("nudge", "new-task")
        self.assertEqual(self.q.tick(self.receive, signals=self.sample()), "busy")
        self.assertFalse(read_handoff(self.state)["taken"])
        with log.open("a") as f:
            f.write(f"{stamp} t01 handoff-registered\n")
        fcntl.flock(self.lock, fcntl.LOCK_UN)
        self.assertEqual(self.q.tick(self.receive, signals=self.sample()), "done")
        self.assertEqual(self.batches, [("handoff",)])
        self.assertTrue(read_handoff(self.state)["taken"])
        self.assertEqual(read_status(self.state)["events"], 2)
        self.assertEqual(self.q.tick(self.receive, signals=self.sample()), "done")
        self.assertCountEqual(self.batches[1], ("nudge", "wake"))
        self.assertEqual(self.q.tick(self.receive, signals=self.sample()), "idle")

    def test_handover_between_host_entry_and_lock_samples_latest_once(self):
        reg = self.write("r015", "先前登记")
        self.enterContext(chdir(self.root))
        self.addCleanup(os.umask, os.umask(0o077))
        cfg = dict(root=str(self.root), user="test", path="/bin", recheck=60, local_continuation=True)
        (self.state / "host.json").write_text(json.dumps(cfg))
        self.enterContext(patch("ops.host.login", return_value="subscription"))
        self.enterContext(patch("ops.host.quota_signal", return_value={}))
        self.enterContext(patch("ops.host.ingest", return_value=0))
        self.enterContext(patch("ops.host.collect"))
        self.enterContext(patch("ops.host.local_worker", return_value=self.receive))
        tick = host._HostDispatcher.tick
        fcntl.flock(self.lock, fcntl.LOCK_EX)

        def finish_writer(q, *args, **kwargs):
            reg.write_text("最新登记")
            fcntl.flock(self.lock, fcntl.LOCK_UN)
            return tick(q, *args, **kwargs)

        with patch.object(host._HostDispatcher, "tick", finish_writer):
            self.assertEqual(host.tick(self.state), 0)
        self.assertEqual(host.tick(self.state), 0)
        self.assertEqual(self.batches, [("wake",)])
        with self.q._connect() as db:
            stored, = db.execute("SELECT digest FROM research_registrations WHERE topic='r015'").fetchone()
        self.assertEqual(stored, hashlib.sha256(reg.read_bytes()).hexdigest())

    def test_missing_after_sampling_keeps_original_pending_event(self):
        reg = self.write("r018", "已登记")
        stale = self.sample()
        self.assertEqual(self.q.tick(signals=stale), "ready")
        with self.q._connect() as db:
            original, = db.execute("SELECT pending FROM waits WHERE topic='r018'").fetchone()
        reg.unlink()
        self.assertEqual(self.q.tick(self.receive, signals=stale), "blocked")
        self.assertEqual(self.batches, [])
        self.assertEqual(read_status(self.state)["held"], [])
        reg.write_text("已登记")
        self.assertEqual(self.q.tick(self.receive, signals={"codex": "subscription"}), "done")
        with self.q._connect() as db:
            self.assertEqual(db.execute("SELECT event_id FROM attempts").fetchall()[0][0], original)
        self.assertEqual(self.q.tick(self.receive, signals=self.sample()), "idle")
