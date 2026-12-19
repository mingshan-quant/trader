"""本机定时入口隔离验证。使用临时状态和替身，禁止调用 CLI、模型与远端。"""

from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

from ops import host
from ops.dispatch import Dispatcher, Outcome, Receipt, Unavailable, Wait, read_status


class LoginSignals(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo = directory / "project"
        self.repo.mkdir()
        for name in ("AGENTS.md", "Dajiangjun.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / name, self.repo / name)
        (self.repo / "明山看板.md").write_text("隔离演练")
        self.state = directory / "private"
        self.queue = Dispatcher(self.state, root=self.repo, clock=lambda: 100)
        cfg = dict(root=str(self.repo), user="temporary", path="/bin", local_continuation=True,
                   verification="new")
        (self.state / "host.json").write_text(json.dumps(cfg))
        self.account = {"claude": "signed-out", "codex": "subscription"}
        self.enterContext(chdir(self.repo))
        self.addCleanup(os.umask, os.umask(0o077))
        self.enterContext(patch("ops.host.login", side_effect=lambda s, role, env: self.account[role]))
        self.enterContext(patch("ops.host.checked_path", side_effect=AssertionError("禁止真实 CLI")))
        self.quota = self.enterContext(patch("ops.host.quota_signal", return_value={}))
        self.ingest = self.enterContext(patch("ops.host.ingest", return_value=0))
        self.calls = []
        self.triggered = []

        def factory(state, root, env, cfg, run):
            def work(ctx):
                run["model"] = True
                self.calls.append([e.kind for e in ctx.events])
                self.triggered.append(sorted(ctx.triggered_waits()))
                if ctx.already_waiting("claude"):
                    return Outcome("处理独立事项")
                return Outcome("处理临时事件", waits=(Wait("claude", time.time() + 300, 300),))
            return work
        self.factory = self.enterContext(patch("ops.host.local_worker", side_effect=factory))

    def register(self, deadline):
        self.queue.enqueue("nudge", "seed")
        self.assertEqual(self.queue.tick(
            lambda c: Outcome("登记隔离等待", waits=(Wait("claude", deadline, 300),)),
            signals=self.account), "done")

    def tick(self, **changes):
        self.account.update(changes)
        self.assertEqual(host.tick(self.state), 0)
        result = json.loads((self.state / "latest.json").read_text())
        self.assertEqual(result["account"], self.account)
        if self.account["codex"] == "unknown":
            self.assertFalse(result["model"])
        return result["queue"]

    def test_transient_failure_and_same_state_never_wake(self):
        self.register(time.time() + 300)
        self.assertEqual(self.tick(claude="unknown"), "idle")
        self.quota.assert_called_once()
        self.assertFalse(self.calls)
        self.assertEqual(self.tick(claude="signed-out"), "idle")
        self.assertEqual(self.tick(), "idle")
        self.assertFalse(self.calls)
        self.assertEqual(read_status(self.state)["events"], 0)

    def test_due_during_failure_waits_for_fresh_sample(self):
        self.register(110)
        self.assertEqual(self.tick(claude="unknown"), "idle")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(read_status(self.state)["next_due"], 110)
        self.assertEqual(self.tick(claude="signed-out"), "idle")
        self.assertGreater(read_status(self.state)["next_due"], time.time())
        self.assertEqual(self.calls, [])

    def test_verified_sign_out_and_recovery_each_wake_once(self):
        self.account["claude"] = "subscription"
        self.register(110)
        self.tick(claude="unknown")
        self.assertEqual(self.tick(claude="signed-out"), "done")
        self.assertEqual(self.tick(), "idle")
        self.tick(claude="unknown")
        self.assertEqual(self.tick(claude="subscription"), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(self.calls, [["due"], ["wake"]])

    def test_unknown_must_not_release_authorization_hold_or_lose_pending(self):
        self.queue.enqueue("nudge", "queued")
        def unavailable(ctx):
            raise Unavailable("auth", "codex")
        self.assertEqual(self.queue.tick(unavailable, signals={"codex": "unavailable"}), "blocked")
        self.assertEqual(self.tick(codex="unknown"), "blocked")
        self.factory.assert_not_called()
        self.assertEqual(read_status(self.state)["held"], ["codex"])
        self.assertEqual(self.tick(codex="subscription"), "done")
        self.assertEqual(self.calls, [["nudge"]])

    def test_interrupt_and_receipts_still_observed_on_failed_sample(self):
        self.queue.enqueue("nudge", "send")
        def uncertain(ctx):
            ctx.remote("github", "sample", lambda *a: Receipt("pending", "accepted"))
            return Outcome("等待核验")
        self.queue.tick(uncertain)
        (self.state / "rounds.log").write_text("2026-12-19T00:00:00+00:00 test started 1234\n")
        with patch("ops.dispatch._same_owner", return_value=False), \
                patch("ops.host.reconcile", return_value=Receipt("pending", "accepted")) as check:
            self.assertEqual(self.tick(codex="unknown"), "blocked")
            check.assert_called_once()
        self.ingest.assert_called_once()
        self.factory.assert_not_called()
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.assertEqual(read_status(self.state)["events"], 1)

    def test_existing_work_waits_for_codex_probe(self):
        self.queue.enqueue("nudge", "held")
        self.assertEqual(self.tick(codex="unknown"), "ready")
        self.assertEqual(self.tick(codex="unknown", claude="subscription"), "ready")
        self.factory.assert_not_called()
        self.assertEqual(self.tick(codex="subscription"), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(self.calls, [["nudge"]])

    def test_claude_failure_does_not_defer_another_due_topic(self):
        self.queue.enqueue("nudge", "seed")
        waits = (Wait("verification", 110, 300), Wait("claude", 110, 300))
        self.assertEqual(self.queue.tick(lambda ctx: Outcome("登记两项", waits=waits),
                                        signals=dict(self.account, verification="old")), "done")
        self.assertEqual(self.tick(claude="unknown"), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(read_status(self.state)["next_due"], 110)
        self.assertEqual(self.tick(claude="signed-out"), "idle")
        self.assertEqual(self.calls, [["due"]])
        self.assertEqual(self.triggered, [["verification"]])

    def test_claude_failure_does_not_block_verified_codex_quota_restore(self):
        self.register(110)
        self.queue.enqueue("nudge", "independent")
        def out_of_quota(ctx):
            raise Unavailable("quota", "quota")
        self.assertEqual(self.queue.tick(out_of_quota, signals=self.account), "blocked")
        self.assertEqual(self.tick(claude="unknown"), "blocked")
        self.quota.assert_called_once()
        self.quota.return_value = {"quota": ["subscription-restored", "sample"]}
        self.assertEqual(self.tick(), "done")
        self.assertEqual(read_status(self.state)["held"], [])
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(read_status(self.state)["next_due"], 110)
        self.assertEqual(self.tick(claude="subscription"), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(self.calls, [["nudge"], ["due"]])
        self.assertEqual(self.triggered, [[], ["claude"]])


class LoginReadback(unittest.TestCase):
    def test_missing_or_invalid_fields_are_not_confirmed_logout(self):
        with patch("ops.host.checked_path", return_value="/no-real-command"):
            for data in ("{}", "[]", '{"loggedIn":"false"}', "null"):
                with self.subTest(data=data), patch("ops.host.subprocess.run",
                        return_value=subprocess.CompletedProcess([], 0, data, "")):
                    self.assertEqual(host.login(None, "claude", {}), "unknown")
            with patch("ops.host.subprocess.run", side_effect=subprocess.TimeoutExpired("mock", 1)):
                self.assertEqual(host.login(None, "claude", {}), "unknown")
                self.assertEqual(host.login(None, "codex", {}), "unknown")
