"""隔离观测。远端传输、身份和普通 worker 均为替身，只读临时合成进程样本。"""

from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ops import host
from ops.dispatch import Dispatcher, Outcome, read_status
from ops.dispatch import runtime_check as check
from ops.risk_feed import _request


def registration():
    return dict(id="a"*32, enabled=True, host_verified=True, valid_until=4102444800,
                revision=1, python="/synthetic/ft/bin/python",
                versions=dict(python="3.12.0", freqtrade="2025.1", ccxt="4.1.0", lightgbm="4.0.0"))


class Runtime(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        location = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.state = location / "project", location / "private"
        self.root.mkdir()
        for name in ("AGENTS.md", "Dajiangjun.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / name, self.root / name)
        self.board = self.root / "明山看板.md"
        self.board.write_text("隔离观测")
        self.queue = Dispatcher(self.state, root=self.root)
        self.plan = registration()
        self.key = check.key_for(self.plan)
        self.enterContext(chdir(self.root))
        self.enterContext(patch("ops.host.login", return_value="subscription"))
        self.enterContext(patch("ops.host.ingest", return_value=0))
        self.enterContext(patch("ops.host.collect"))
        self.worker = self.enterContext(patch("ops.host.local_worker")).return_value
        self.worker.return_value = Outcome("其他任务完成")
        self.enterContext(patch("ops.risk_feed.subprocess.run", side_effect=AssertionError("禁止外部请求")))
        self.transport = self.enterContext(patch.object(check, "_request", side_effect=self.respond))
        self.calls = []
        self.failures = []
        self.changes = {}
        self.assertTrue(self.queue.enqueue("nudge", self.key))

    def respond(self, state, source, origin, request):
        self.assertEqual(state, self.state)
        self.assertEqual(source, "runtime-check")
        plan, key, nonce = request
        self.assertEqual((plan, key), (self.plan, self.key))
        self.assertEqual(self.queue.tick(), "busy")
        self.assertEqual(read_status(self.state)["outstanding"], 0)
        self.calls.append((origin, nonce))
        if self.failures:
            raise self.failures.pop(0)
        return dict(origin=origin, key=key, nonce=nonce, count="none", matches=True) | self.changes

    def tick(self):
        cfg = dict(root=str(self.root), user="test", path="/bin", local_continuation=True,
                   runtime_check=self.plan)
        (self.state/"host.json").write_text(json.dumps(cfg))
        self.assertEqual(host.tick(self.state), 0)
        result = json.loads((self.state/"latest.json").read_text())
        self.assertFalse(result["model"])
        return result["queue"]

    def observation(self):
        with self.queue._connect() as db:
            row = db.execute("SELECT key,origin,state,proof,finished_by FROM runtime_observations "
                             "WHERE key=?", (self.key,)).fetchone()
            self.assertEqual(db.execute("SELECT count(*) FROM actions").fetchone()[0], 0)
            return dict(row)

    def test_authorized_once_and_no_model(self):
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        record = self.observation()
        self.assertEqual((record["key"], record["state"]), (self.key, "observed"))
        self.assertEqual(record["origin"], self.calls[0][0])
        self.assertIn("runtime.none.match.", record["proof"])
        self.assertNotIn(self.plan["python"], self.board.read_text() + json.dumps(record))
        self.assertFalse(self.queue.enqueue("nudge", self.key))
        self.assertEqual(len(self.calls), 1)
        self.worker.assert_not_called()

    def test_unrelated_unapproved_key_cannot_cancel_authorized_observation(self):
        self.assertTrue(self.queue.enqueue("nudge", "runtime.v1." + "1" * 64))
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.observation()["state"], "observed")
        self.assertEqual(len(self.calls), 1)
        self.worker.assert_not_called()

    def test_disabled_expired_or_unpinned_never_connects(self):
        self.plan["host_verified"] = False
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.observation()["proof"], "not-authorized")
        self.transport.assert_not_called()
        for field, value in (("enabled", False), ("valid_until", 1), ("revision", True),
                             ("python", "/demo/../other/bin/python"), ("python", "/demo/bin/sh"),
                             ("id", "not-a-request"), ("versions", {"python":"other"})):
            with self.subTest(field=field), self.assertRaises(ValueError):
                check.key_for(registration() | {field:value})
        self.worker.assert_not_called()

    def interrupt(self):
        self.failures = [RuntimeError("模拟中断")]
        with self.assertRaises(RuntimeError):
            self.tick()
        self.assertEqual(self.observation()["state"], "reading")
        self.assertEqual(read_status(self.state)["events"], 1)
        self.assertEqual(read_status(self.state)["outstanding"], 0)

    def test_interrupt_rechecks_only_with_current_authority(self):
        self.interrupt()
        self.changes = {"count":"one"}
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        record = self.observation()
        self.assertEqual(record["state"], "observed")
        self.assertNotEqual(record["origin"], record["finished_by"])
        self.assertEqual(record["finished_by"], self.calls[1][0])
        self.assertNotEqual(self.calls[0][1], self.calls[1][1])
        self.assertIn("runtime.one.match.", record["proof"])
        self.worker.assert_not_called()

    def test_interrupted_then_authority_expired_does_not_block_mixed_work(self):
        self.interrupt()
        self.plan["valid_until"] = 1
        self.queue.enqueue("nudge", "independent")
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.observation()["state"], "unavailable")
        self.assertEqual(len(self.calls), 1)
        self.assertIn("状态未知", self.board.read_text())
        self.worker.assert_called_once()

    def test_after_durable_observation_never_reissues(self):
        with patch.object(Dispatcher, "_finish", side_effect=RuntimeError("模拟断电")):
            with self.assertRaises(RuntimeError):
                self.tick()
        saved = self.observation()
        self.assertEqual(saved["state"], "observed")
        self.plan["enabled"] = False
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.observation(), saved)
        self.assertEqual(len(self.calls), 1)

    def test_network_failure_never_blocks_other_work(self):
        self.failures = [subprocess.TimeoutExpired("合成", 1)]
        self.assertEqual(self.tick(), "done")
        self.queue.enqueue("nudge", "unrelated")
        self.assertEqual(self.tick(), "done")
        self.worker.assert_called_once()
        self.assertEqual(read_status(self.state)["outstanding"], 0)
        self.assertEqual(read_status(self.state)["events"], 0)
        self.assertEqual(self.observation()["state"], "unavailable")
        self.assertNotIn("登记版本相符", self.board.read_text())
        self.assertEqual(len(self.calls), 1)

    def test_ssh_nonzero_does_not_identify_a_permission_denial(self):
        self.failures = [subprocess.CalledProcessError(255, "合成")]
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(self.observation()["state"], "unavailable")
        self.assertEqual(self.observation()["proof"], "unconfirmed")
        self.assertIn("未获有效结果", self.board.read_text())
        self.assertNotIn("访问或执行未获核准", self.board.read_text())
        self.assertEqual(len(self.calls), 1)

    def test_invalid_observation_is_final_even_on_interrupted_acknowledgement(self):
        self.failures = [subprocess.CalledProcessError(1, "合成")]
        with patch.object(Dispatcher, "_finish", side_effect=RuntimeError("模拟断电")):
            with self.assertRaises(RuntimeError):
                self.tick()
        saved = self.observation()
        self.assertEqual(saved["state"], "unavailable")
        self.assertEqual(saved["proof"], "unconfirmed")
        self.plan["revision"] = 2
        self.queue.enqueue("nudge", "unrelated")
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(self.observation(), saved)
        self.assertEqual(len(self.calls), 1)
        self.worker.assert_called_once()

    def test_invalid_replayed_response_is_terminal_unknown(self):
        self.interrupt()
        self.changes = {"nonce":self.calls[0][1]}
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.observation()["state"], "unavailable")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(len(self.calls), 2)
        self.assertNotIn("登记版本相符", self.board.read_text())

    def test_unknown_payload_never_stored(self):
        self.changes = {"extra":"不得转述"}
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.observation()["state"], "unavailable")
        self.assertNotIn("不得转述", self.board.read_text() + json.dumps(
            self.observation(), ensure_ascii=False))
        self.worker.assert_not_called()

    def test_real_side_effect_outstanding_still_blocks_even_with_identical_key(self):
        from ops.dispatch import Receipt
        def pending(ctx):
            ctx.remote("chengxiang", self.key, lambda *_: Receipt("pending", "awaiting"))
            return Outcome("外部动作尚未确认")
        self.assertEqual(self.queue.tick(pending), "done")
        self.queue.enqueue("nudge", "unrelated")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.assertEqual(read_status(self.state)["events"], 1)
        self.transport.assert_not_called()
        self.worker.assert_not_called()

    def test_mismatch_is_a_warning_not_authorization(self):
        self.changes = {"count":"many", "matches":False}
        self.assertEqual(self.tick(), "done")
        self.assertIn("多个", self.board.read_text())
        self.assertIn("版本不符", self.board.read_text())
        self.assertIn("many.drift", self.observation()["proof"])


class Probe(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.proc = self.base / "proc"
        self.proc.mkdir()
        self.python = self.base / "fixture/bin/python"
        self.python.parent.mkdir(parents=True)
        (self.python.parent.parent/"pyvenv.cfg").write_text("fixture")
        self.plan = registration()
        self.request = self.plan, check.key_for(self.plan), "b"*32
        self.program = check.program("c"*32, self.request)
        compile(self.program, "<probe>", "exec")
        self.defs = {}
        exec(self.program.split("\ncount, matches = ")[0], self.defs)
        self.fake = self.enterContext(patch("ops.risk_feed.subprocess.run", side_effect=self.versions))

    def versions(self, cmd, **opts):
        self.assertEqual(cmd, [str(self.python), "-I", "-B", "-S", "-"])
        self.assertIs(opts["stderr"], subprocess.DEVNULL)
        return subprocess.CompletedProcess([], 0, json.dumps(self.plan["versions"]).encode())

    def process(self, pid, name, *args):
        p = self.proc / str(pid)
        p.mkdir()
        (p/"comm").write_text(name)
        (p/"cmdline").write_bytes(b"\0".join(a.encode() for a in args)+b"\0")
        (p/"stat").write_text(str(pid)+" (demo) "+"1 "*20)

    def observe(self):
        return self.defs["_observe"](self.proc, str(self.python), self.plan["versions"], "fixture")

    def test_visible_command_forms_and_no_arguments_returned(self):
        self.process(1, "python", "python", "-m", "freqtrade", "backtesting")
        self.process(2, "python", "python", "helper.py", "freqtrade", "trade")
        self.assertEqual(self.observe(), ("none", True))
        self.process(3, "python3.12", "python3.12", "-m", "freqtrade", "trade", "private")
        self.assertEqual(self.observe(), ("one", True))
        self.process(4, "freqtrade", "python", "bin/freqtrade", "trade", "private")
        self.assertEqual(self.observe(), ("many", True))

    def test_changed_process_or_version(self):
        def changed(cmd, **opts):
            self.process(7, "freqtrade", "freqtrade", "trade")
            return self.versions(cmd, **opts)
        self.fake.side_effect = changed
        with self.assertRaises(ValueError):
            self.observe()
        self.fake.side_effect = None
        self.fake.return_value = subprocess.CompletedProcess([], 0, b"{}")
        self.assertEqual(self.observe(), ("one", False))

    def test_fixed_transport_does_not_accept_shell_or_extra_fields(self):
        self.fake.side_effect = None
        self.fake.return_value = subprocess.CompletedProcess([], 0, b'{"count":1,"count":2}')
        with self.assertRaises(ValueError):
            _request(self.base, "runtime-check", "c"*32, self.request)
        args, opts = self.fake.call_args
        self.assertNotIn(self.plan["python"], args[0])
        self.assertNotIn("shell", opts)
        self.assertEqual(opts["input"].decode(), self.program)
        self.assertTrue(opts["check"])
        self.assertIn("-oStrictHostKeyChecking=yes", args[0])
        self.assertIn("-oForwardAgent=no", args[0])

    def test_only_literal_metadata_for_the_four_registered_versions(self):
        import sys
        major, minor, patchlevel = sys.version_info[:3]
        lib = self.python.parent.parent / "lib" / f"python{major}.{minor}" / "site-packages"
        expected = self.plan["versions"] | {"python": f"{major}.{minor}.{patchlevel}"}
        for name, version in (expected | {"other": "5.0"}).items():
            if name == "python":
                continue
            folder = lib / (name + ".dist-info")
            folder.mkdir(parents=True)
            (folder / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n")
        with patch.object(sys, "executable", str(self.python)):
            self.assertEqual(check._versions(), expected)
