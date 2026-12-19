"""每次查询都启动独立解释器。只向本用例建立的临时子进程发送 SIGKILL。"""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
import fcntl
import os
from pathlib import Path
import selectors
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]


def run_case(folder, case, now):
    # 独立进程只读项目指令的测试副本，通过回调记录本地脱敏通知。
    sys.path.insert(0, str(ROOT))
    from ops.dispatch import Dispatcher, Outcome, Receipt, Wait

    state, root = folder / "state", folder / "project"
    old_read = Path.read_bytes

    def read(path):
        if path == root / "明山看板.md":
            return b"offline-fixture"
        return old_read(path)

    def pause():
        print("barrier", flush=True)
        time.sleep(30)
        raise RuntimeError("未收到测试中断")

    def publish(category, text, event_id, *, root):
        file = folder / event_id
        if not file.exists():
            file.write_text(text)
        if case == "after-commit" and category == "进度":
            pause()

    current = [now]
    d = Dispatcher(state, root=root, clock=lambda: current[0], publish=publish)
    if case.startswith("owner-"):
        with (state / "writer.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            timestamp = datetime.now(timezone.utc).isoformat()
            with (state / "rounds.log").open("a") as log:
                print(timestamp, "seed", "started", os.getpid(), file=log)
                if case == "owner-wait":
                    print(timestamp, "seed", "waiting-platform-verification-registered", file=log)
                if case == "owner-torn":
                    log.write("\n" + timestamp + " se")
                if case == "owner-blank":
                    log.write("\n")
                log.flush()
                os.fsync(log.fileno())
            pause()

    def send(round_id, key):
        # 模拟远端独立持久落地，传输方未收到结果。
        with (folder / "delivery").open("a") as log:
            print(round_id, key, file=log)
            log.flush()
            os.fsync(log.fileno())
        if case == "in-flight":
            pause()
        return Receipt("pending", "accepted")

    def readback(action):
        delivery = (folder / "delivery").read_text().splitlines()
        if delivery != [f"{action.round_id} {action.key}"]:
            raise AssertionError("发送重复或未关联原轮次")
        if case == "after-commit":
            return Receipt("applied", "verified")
        return Receipt("pending", "unconfirmed")

    def worker(ctx):
        if case == "register":
            return Outcome("已登记", waits=(Wait("market", 110, 10, False),))
        if case == "mid-round":
            if ctx.new_work():
                raise AssertionError("复查提前触发")
            current[0] = 120
            if not ctx.new_work():
                raise AssertionError("未发现轮次内新到期事项")
            return Outcome("只处理了催办", waits=(Wait("market", 300, 10, False),))
        if case == "consume":
            if [e.kind for e in ctx.events] != ["interrupt"]:
                raise AssertionError("施工中断未合并")
            return Outcome("已续做")
        if case == "normal":
            ctx.remote("github", "request-a", send)
            return Outcome("远端执行中", resume="pending-a")
        if case == "in-flight":
            if [e.kind for e in ctx.events] != ["due"]:
                raise AssertionError("到期未正确触发")
            ctx.checkpoint("远端已登记")
            ctx.remote("github", "request-a", send)
        if case == "after-commit":
            if ctx.previous["state"] == "interrupted" and ctx.previous["checkpoint"] != "远端已登记":
                raise AssertionError("中断检查点丢失")
            if ctx.remote("github", "request-a", send) != Receipt("applied", "verified"):
                raise AssertionError("未复用读回凭据")
            return Outcome("独立核对完成", waits=(Wait("market", now + 10, 10),))
        raise AssertionError("重复执行")

    if case in {"normal", "register"}:
        d.enqueue("nudge", "test-start")
    if case == "mid-round":
        d.enqueue("nudge", "unrelated")
    with patch.object(Path, "read_bytes", read):
        return d.tick(None if case == "peek" else worker,
                      signals={"market": "initial" if now == 100 else "new"},
                      reconcile=readback)


class RestartTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.state = self.folder / "state"
        self.state.mkdir(mode=0o700)
        project = self.folder / "project"
        project.mkdir()
        for name in ("AGENTS.md", "Dajiangjun.md"):
            shutil.copyfile(ROOT / name, project / name)

    def command(self, name, now):
        return dict(args=[sys.executable, "-I", "-B", str(Path(__file__).resolve()),
                          str(self.folder), name, str(now)], cwd=self.folder, text=True,
                    env={"PATH": "/usr/bin:/bin", "HOME": str(self.folder), "TMPDIR": str(self.folder)},
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def call(self, name, now=100):
        result = subprocess.run(**self.command(name, now), timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    @contextmanager
    def paused(self, name, now=100):
        with subprocess.Popen(**self.command(name, now)) as child:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(child.stdout, selectors.EVENT_READ)
                    self.assertTrue(selector.select(timeout=15), "测试子进程未到达检查点")
                    self.assertEqual(child.stdout.readline().strip(), "barrier")
                yield child
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=5)
                self.assertEqual(child.returncode, -signal.SIGKILL)

    def rows(self, query):
        path = (self.state / "dispatch.sqlite3").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(path, uri=True)) as db:
            return db.execute(query).fetchall()

    def test_force_kill_after_due_and_again_after_commit(self):
        self.assertEqual(self.call("register"), "done")
        with self.paused("in-flight", 110):
            self.assertEqual(self.call("peek", 120), "busy")
        self.assertEqual(self.call("unconfirmed", 130), "blocked")
        self.assertEqual(self.call("unconfirmed", 140), "blocked")
        self.assertEqual(self.rows("SELECT state FROM actions"), [("pending",)])
        with self.paused("after-commit", 150):
            self.assertEqual(self.call("peek", 151), "busy")
        self.assertEqual(self.call("unchanged", 200), "idle")
        self.assertEqual(self.call("unchanged", 201), "idle")
        self.assertEqual(len((self.folder / "delivery").read_text().splitlines()), 1)
        self.assertEqual(self.rows("SELECT state FROM actions"), [("applied",)])
        self.assertEqual(self.rows("SELECT kind,done_by IS NOT NULL FROM events ORDER BY id"),
                         [("nudge", 1), ("due", 1)])
        self.assertEqual(self.rows("SELECT state FROM rounds ORDER BY rowid"),
                         [("done",), ("interrupted",), ("done",)])
        self.assertEqual(self.rows("SELECT count(*) FROM reports WHERE sent=1"), [(3,)])
        self.assertEqual(len(list(self.folder.glob("round-*"))), 3)
        self.assertEqual(self.rows("SELECT deadline FROM waits"), [(210,)])

    def test_terminal_worker_with_remote_action_pending(self):
        self.assertEqual(self.call("normal"), "done")
        self.assertEqual(self.call("unconfirmed", 120), "blocked")
        with self.paused("after-commit", 130):
            pass
        self.assertEqual(self.call("unchanged", 131), "idle")
        self.assertEqual(len((self.folder / "delivery").read_text().splitlines()), 1)
        self.assertEqual(self.rows("SELECT count(*) FROM events WHERE done_by IS NULL"), [(0,)])

    def test_expired_during_another_round_is_not_overwritten(self):
        self.assertEqual(self.call("register"), "done")
        self.assertEqual(self.call("mid-round", 105), "done")
        self.assertEqual(self.call("peek", 120), "ready")
        self.assertEqual(self.rows("SELECT kind FROM events WHERE done_by IS NULL"), [("due",)])

    def test_started_owner_wait_and_interrupted_owner_distinguished(self):
        with self.paused("owner-wait"):
            self.assertEqual(self.call("peek"), "busy")
        self.assertEqual(self.call("peek"), "idle")
        for status in ("waiting-registered-rehearsal", "done", "handoff-registered"):
            with (self.state / "rounds.log").open("a") as log:
                print(datetime.now(timezone.utc).isoformat(), "seed", status, file=log)
            self.assertEqual(self.call("peek"), "idle")
        with self.paused("owner-live"):
            self.assertEqual(self.call("peek"), "busy")
        self.assertEqual(self.call("peek"), "ready")
        self.assertEqual(self.call("consume"), "done")
        self.assertEqual(self.call("peek"), "idle")

    def test_started_owner_after_torn_log_tail(self):
        with self.paused("owner-torn"):
            pass
        self.assertEqual(self.call("peek"), "ready")
        self.assertEqual(self.call("consume"), "done")

    def test_started_owner_after_blank_log_tail(self):
        with self.paused("owner-blank"):
            pass
        self.assertEqual(self.call("peek"), "ready")

    def test_reused_pid_does_not_block_restart(self):
        # 测试父进程仍在，但启动时间不属于旧登记，模拟系统重启后 PID 被重用。
        (self.state / "rounds.log").write_text(
            f"2001-01-01T00:00:00+00:00 old-round started {os.getpid()}\n")
        self.assertEqual(self.call("peek"), "ready")
        self.assertEqual(self.call("consume"), "done")
        self.assertEqual(self.call("peek"), "idle")

    def test_matching_owner_and_explicit_birth_time(self):
        pid = os.getpid()
        raw = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="], text=True,
            env={"LC_ALL": "C", "TZ": "UTC"},
        )
        born = datetime.strptime(raw.strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        stamp = datetime.now(timezone.utc).isoformat()
        log = self.state / "rounds.log"
        log.write_text(f"{stamp} test-owner started {pid} {int(born.timestamp())}\n")
        self.assertEqual(self.call("peek"), "busy")
        log.write_text(f"{stamp} test-owner started {pid} {int(born.timestamp()) - 10}\n")
        self.assertEqual(self.call("peek"), "ready")


if __name__ == "__main__":
    print(run_case(Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])))
