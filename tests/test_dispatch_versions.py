"""版本入口使用未执行的临时文件和验证回调替身。"""

from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from ops.board import replace_file
from ops.dispatch import Dispatcher
from ops.dispatch.versions import Candidate, Proof, Registry


class ClockLoss(BaseException):
    pass


class Versions(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.registry = Registry(self.root)
        self.base = self.make("codex", "1.0.0")
        self.next = self.make("codex", "1.1.0")
        self.other = self.make("claude", "2.0.0")
        self.assertEqual(self.registry.change("codex", self.base, self.good), "updated")

    def make(self, role, version):
        name = f"tools/{version}/{role}"
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = (role + version).encode()
        path.write_bytes(data)
        path.chmod(0o700)
        return Candidate(version, name, sha256(data).hexdigest())

    def good(self, role, path, candidate, fd):
        self.assertEqual(path, self.root / candidate.path)
        self.assertEqual(path.name, role)
        self.assertTrue(os.fstat(fd))
        return Proof(candidate.version, candidate.sha256, "a"*64, "b"*64,
                     True, True, True, True, True, True, True)

    def test_failed_validation_preserves_old_version_and_both_files(self):
        for name in ("subscription", "no_api_key", "overage_off", "auto_update_off",
                     "unattended", "access_checked", "instructions_checked"):
            def fail(*args):
                return replace(self.good(*args), **{name: False})
            self.assertEqual(self.registry.change("codex", self.next, fail), "rolled-back")
            self.assertEqual(self.registry.current("codex"), self.base)
        self.assertTrue((self.root / self.next.path).exists())
        self.assertEqual(self.registry.change("claude", self.other, Mock(side_effect=OSError)), "blocked")
        self.assertNotIn("claude", json.loads(self.registry.path.read_text()))

    def test_switch_holds_dispatch_lock_and_changes_one_entry(self):
        def verify(*args):
            self.assertEqual(Dispatcher(self.root).tick(), "busy")
            self.assertEqual(self.registry.change("codex", self.next, self.good), "busy")
            self.assertEqual(self.registry.current("codex"), self.base)
            return self.good(*args)
        self.assertEqual(self.registry.change("claude", self.other, verify), "updated")
        self.assertEqual(self.registry.resolve("claude"), self.root / self.other.path)
        self.assertEqual(self.registry.change("codex", self.next, self.good), "updated")
        self.assertEqual(self.registry.current("claude"), self.other)
        verify_again = Mock()
        self.assertEqual(self.registry.change("codex", self.next, verify_again), "unchanged")
        verify_again.assert_not_called()

    def test_interrupted_before_approval_keeps_old(self):
        with self.assertRaises(ClockLoss):
            self.registry.change("codex", self.next, Mock(side_effect=ClockLoss))
        callback = Mock()
        self.assertEqual(Registry(self.root).change("codex", self.next, callback), "rolled-back")
        callback.assert_not_called()
        self.assertEqual(self.registry.current("codex"), self.base)

    def test_interrupted_after_atomic_selection_is_read_back_without_rerun(self):
        def crash_after_manifest(path, text):
            replace_file(path, text)
            if path == self.registry.path:
                raise ClockLoss
        with patch("ops.dispatch.versions.replace_file", crash_after_manifest):
            with self.assertRaises(ClockLoss):
                self.registry.change("codex", self.next, self.good)
        callback = Mock()
        self.assertEqual(Registry(self.root).change("codex", self.next, callback), "updated")
        callback.assert_not_called()
        self.assertEqual(self.registry.current("codex"), self.next)

    def test_executable_drift_and_wrong_role_rejected(self):
        with self.assertRaises(ValueError):
            self.registry.change("claude", self.next, self.good)
        def altered(*args):
            (self.root / self.next.path).write_bytes(b"changed during verification")
            return self.good(*args)
        self.assertEqual(self.registry.change("codex", self.next, altered), "rolled-back")
        (self.root / self.base.path).write_bytes(b"automatic update")
        with self.assertRaises(ValueError):
            self.registry.resolve("codex")
