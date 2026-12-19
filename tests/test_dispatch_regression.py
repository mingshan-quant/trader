"""在临时项目中核对脱敏进度、结构化回执与持久派工。"""
import json
import os
from pathlib import Path
import signal
import shutil
import tempfile
import unittest
from unittest.mock import patch

from ops.board import add
from ops.dispatch import Dispatcher, read_status
from ops.dispatch.local import complete, local_worker


class ProgressReceipt(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.state = base / "project", base / "state"
        self.root.mkdir()
        for name in ("AGENTS.md", "Dajiangjun.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / name, self.root / name)
        self.board = self.root / "明山看板.md"
        self.board.write_text("隔离进度")
        Dispatcher(self.state, root=self.root).enqueue("nudge", "first")
        for name in ("goal.md", "acceptance.md"):
            (self.state / name).write_text("核对临时样本")
        (self.state / "probe.json").write_text(json.dumps(dict(uid=os.getuid(), code=0, wrote=True)))
        self.path = "tests/test_sample_progress_checkpoint.py"
        (self.root / "tests").mkdir()
        (self.root / self.path).write_text("# isolated")
        self.cfg = dict(verified_codex="sample", auto_topup_off=True, warn_at=90,
                        observed_round_seconds=1, recheck=30)
        self.run = dict(uid=os.getuid(), account={"codex":"subscription"})
        reg = self.enterContext(patch("ops.dispatch.local.Registry")).return_value
        reg.current.return_value.sha256 = "sample"
        reg.resolve.return_value = "/no-executable"
        self.enterContext(patch("ops.dispatch.local.readback", return_value=({}, {})))
        self.enterContext(patch("ops.dispatch.local.eligible", return_value=0))
        self.prompts = []
        self.ai = self.enterContext(patch("ops.dispatch.Round.run_ai", side_effect=self.respond))

    def respond(self, argv, **opts):
        self.assertEqual(argv[0], "/no-executable")
        self.prompts.append(opts["stdin"].read().decode())
        Path(argv[argv.index("-o")+1]).write_text(json.dumps(self.reply))
        return 0

    def tick(self, summary, **changes):
        self.reply = dict(status="done", topic="none", summary=summary) | changes
        worker = local_worker(self.state, self.root, {}, self.cfg, self.run)
        return Dispatcher(self.state, root=self.root).tick(worker, signals={"verification": 1})

    def test_interrupted_local_edit_rechecks_existing_work_once(self):
        def first(argv, **opts):
            self.prompts.append(opts["stdin"].read().decode())
            (self.root / self.path).write_text("# before interrupt")
            return -signal.SIGTERM

        self.ai.side_effect = first
        self.assertEqual(self.tick("不应核销"), "blocked")
        status = read_status(self.state)
        self.assertEqual((status["events"], status["held"]), (1, []))
        self.assertEqual(status["latest"]["state"], "interrupted")
        self.ai.side_effect = self.respond
        self.assertEqual(self.tick("已复核原有变更和测试结果"), "done")
        self.assertIn("先复核同一事项", self.prompts[1])
        self.assertEqual((self.root / self.path).read_text(), "# before interrupt")
        self.assertEqual(self.tick("不重复"), "idle")
        self.assertEqual(len(self.prompts), 2)
        self.assertTrue(Dispatcher(self.state, root=self.root).enqueue("nudge", "independent"))
        self.assertEqual(self.tick("独立任务已核对"), "done")
        self.assertNotIn("先复核同一事项", self.prompts[-1])

    def test_second_interruption_stops_until_new_verification(self):
        self.ai.side_effect = lambda *args, **kwargs: -signal.SIGKILL
        for _ in range(3):
            self.assertEqual(self.tick("不能当作完成"), "blocked")
        self.assertEqual(self.ai.call_count, 2)
        state = read_status(self.state)
        self.assertEqual((state["events"], state["held"]), (1, ["verification"]))

    def test_interruption_never_overrides_platform_or_ambiguous_evidence(self):
        def denied(argv, **opts):
            opts["stderr"].write(b"Forbidden")
            return -signal.SIGTERM

        self.ai.side_effect = denied
        self.assertEqual(self.tick("不重试"), "blocked")
        self.assertEqual(self.tick("不重试"), "blocked")
        self.assertEqual(self.ai.call_count, 1)
        self.assertEqual(read_status(self.state)["held"], ["verification"])

    def test_existing_output_on_interruption_requires_review(self):
        def uncertain(argv, **opts):
            self.respond(argv, **opts)
            return -signal.SIGKILL

        self.ai.side_effect = uncertain
        self.assertEqual(self.tick("不核销"), "blocked")
        self.assertEqual(self.tick("不重试"), "blocked")
        self.assertEqual(self.ai.call_count, 1)
        self.assertEqual(read_status(self.state)["held"], ["verification"])

    def test_project_evidence_saved_without_raw_identifiers(self):
        commit, checksum = "ab"*20, "cd"*32
        text = f"已复测 {self.path}，共 12 项通过。提交 {commit}，校验和 {checksum}。"
        self.assertEqual(self.tick(text), "done")
        result = read_status(self.state)
        self.assertEqual((result["events"], result["held"]), (0, []))
        for persisted in (result["latest"]["summary"], self.board.read_text()):
            self.assertIn("12 项通过", persisted)
            for raw in (self.path, commit, checksum):
                self.assertNotIn(raw, persisted)
        self.assertEqual(self.tick("不应重复"), "idle")
        self.assertEqual(len(self.prompts), 1)
        self.assertIn("文件路径", self.prompts[0])

    def test_long_test_name(self):
        name = "test_recovery_resumes_when_start_was_not_applied"
        self.assertEqual(self.tick(f"已复测 {name} 通过"), "done")
        result = read_status(self.state)
        self.assertEqual((result["events"], result["held"]), (0, []))
        self.assertEqual(result["latest"]["summary"], "已复测 〔测试项〕 通过")
        self.assertNotIn(name, self.board.read_text())
        self.assertIn("长标识符", self.prompts[0])
        self.assertEqual(self.tick("不应重复"), "idle")

    def test_qualified_test_name(self):
        for name in ("ReleaseTests.test_recovery_resumes_when_start_was_not_applied",
                     "tests.test_release.ReleaseTests.test_stop"):
            outcome = complete(dict(status="done", topic="none", summary=f"已复测 {name} 通过"),
                               "same", "same", 60)
            self.assertEqual(outcome.summary, "已复测 〔测试项〕 通过")
        with self.assertRaises(ValueError):
            complete(dict(status="done", topic="none", summary="token: ReleaseTests.test_secret"),
                     "same", "same", 60)

    def test_absolute_project_file_and_recheck_still_work(self):
        self.assertEqual(self.tick(f"已核对 {self.root/self.path} ，待复查。",
                                   status="wait", topic="r006"), "done")
        self.assertNotIn(str(self.root), self.board.read_text())
        self.assertIsNotNone(read_status(self.state)["next_due"])
        self.assertEqual(self.tick("不应重复"), "idle")

    def test_unsafe_combination_keeps_event_and_never_persists_original(self):
        self.assertEqual(self.tick(f"已复测 {self.path}，token: example"), "blocked")
        self.assertEqual(self.tick("不应重复"), "blocked")
        self.assertEqual(len(self.prompts), 1)
        result = read_status(self.state)
        self.assertEqual((result["events"], result["held"]), (1, ["verification"]))
        self.assertNotIn("example", self.board.read_text())
        self.assertNotIn(self.path, result["latest"]["summary"])

    def test_structure_and_direct_board_writes_remain_strict(self):
        record = dict(status="done", topic="none", summary=f"已复测 {self.path}")
        for change in (dict(extra=True), dict(status="continue"), dict(status="wait"),
                       dict(summary="校验和 " + "ac"*32 + "\n第二行"),
                       dict(summary="复测" + "甲"*260 + self.path),
                       dict(summary="https://example.org/" + self.path),
                       dict(summary="token: " + "ac"*32), dict(summary="x"*40),
                       dict(summary="samplecommit" + "ac"*20),
                       dict(summary="校验和 " + "ac"*32 + "x"),
                       dict(summary="已复测 " + self.path + " 192.0.2.1")):
            with self.subTest(case=tuple(change)), self.assertRaises(ValueError):
                complete(record | change, "same", "same", 30)
        with self.assertRaises(ValueError):
            add("进度", "已复测 " + self.path, "case", root=self.root)
