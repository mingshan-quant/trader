"""只监护测试自己创建的本地进程。用临时脚本或 sleep 代替任何真实 CLI。"""

from contextlib import contextmanager
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from ops.dispatch.child import Stalled, observe_state, supervise


class ChildWatch(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.lock = self.enterContext((folder / "isolated.lock").open("a+b"))
        self.stub = folder / "codex"
        self.stub.write_text("#!/bin/sh\nexec /bin/sleep 0.35\n")
        self.stub.chmod(0o700)

    def supervise(self, observe):
        return supervise(self.lock.fileno(), [self.stub], observe=observe,
                         measured_gap=0.05, poll=0.01)

    @contextmanager
    def stopped(self):
        with subprocess.Popen(["/bin/sleep", "5"]) as child:
            try:
                self.assertEqual(observe_state(child), "unknown")
                child.send_signal(signal.SIGSTOP)
                end = time.monotonic() + 1
                while observe_state(child) != "stalled" and time.monotonic() < end:
                    time.sleep(0.005)
                self.assertEqual(observe_state(child), "stalled")
                yield child
            finally:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=2)

    def test_only_os_stopped_owned_unregistered_child(self):
        with self.stopped() as child:
            self.assertEqual(observe_state(child.pid), "unknown")
            child.dispatch_waiting = True
            self.assertEqual(observe_state(child), "unknown")
            child.dispatch_waiting = False
            with patch("ops.dispatch.child.subprocess.check_output", return_value="0 T"):
                self.assertEqual(observe_state(child), "unknown")
            with patch("ops.dispatch.child.subprocess.check_output",
                       return_value=f"{os.getpid()} Timeout"):
                self.assertEqual(observe_state(child), "unknown")
            with patch("ops.dispatch.child.subprocess.check_output", side_effect=OSError):
                self.assertEqual(observe_state(child), "unknown")
            self.assertEqual(observe_state(child), "stalled")
            child.send_signal(signal.SIGCONT)
            self.assertEqual(observe_state(child), "unknown")
        self.assertEqual(observe_state(child), "unknown")

    def test_silent_ordinary_sleep_is_not_a_stall(self):
        self.assertEqual(self.supervise(observe_state), 0)

    def test_registered_wait_does_not_count_toward_stall(self):
        started = None
        resumed = False

        def observe(child):
            nonlocal started, resumed
            if started is None:
                child.dispatch_waiting = True
                child.send_signal(signal.SIGSTOP)
                started = time.monotonic()
            elif not resumed and time.monotonic() - started > 0.13:
                child.send_signal(signal.SIGCONT)
                child.dispatch_waiting = False
                resumed = True
            return observe_state(child)

        self.assertEqual(self.supervise(observe), 0)
        self.assertTrue(resumed)

    def test_gap_in_sampling_restarts_confirmation(self):
        samples = []

        def observe(child):
            if not samples:
                child.send_signal(signal.SIGSTOP)
            elif len(samples) == 1:
                time.sleep(0.12)
            elif len(samples) == 2:
                child.send_signal(signal.SIGCONT)
            samples.append(observe_state(child))
            return samples[-1]

        self.assertEqual(self.supervise(observe), 0)
        self.assertEqual(samples[:2], ["stalled", "stalled"])

    def supervise_stopped_stub(self, seen):
        deadline = None

        def observe(child):
            nonlocal deadline
            try:
                if deadline is None:
                    child.send_signal(signal.SIGSTOP)
                    deadline = time.monotonic() + 1
                seen.append(child)
                state = observe_state(child)
                if state != "stalled" and time.monotonic() >= deadline:
                    self.fail("未能确认测试替身停止")
                return state
            except BaseException:
                # 暂停的 sleep 无法自行到期。退出 Popen 上下文前先回收本测试的替身。
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=2)
                raise

        return self.supervise(observe)

    def test_unobservable_stop_fails_and_reaps_stub(self):
        seen = []
        with patch("ops.dispatch.child.subprocess.check_output", side_effect=PermissionError):
            with self.assertRaisesRegex(AssertionError, "未能确认测试替身停止"):
                self.supervise_stopped_stub(seen)
        self.assertEqual(seen[-1].returncode, -signal.SIGKILL)
        with self.assertRaises(ChildProcessError):
            os.waitpid(seen[-1].pid, os.WNOHANG)

    def test_repeated_os_stop_is_reaped_before_return(self):
        seen = []
        with self.assertRaises(Stalled):
            self.supervise_stopped_stub(seen)
        self.assertGreater(len(seen), 1)
        self.assertIn(seen[-1].returncode, (-signal.SIGTERM, -signal.SIGKILL))
        with self.assertRaises(ChildProcessError):
            os.waitpid(seen[-1].pid, os.WNOHANG)
