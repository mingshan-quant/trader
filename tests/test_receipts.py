"""用临时派工库、临时看板和独立读回替身验证未决动作不重复。"""

from dataclasses import asdict, replace
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from ops.dispatch import Action, Dispatcher, Outcome, Receipt, read_status
from ops.dispatch.receipts import Readback, _index, reconcile


class PendingReadback(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = work / "项目"
        self.root.mkdir()
        self.folder = work / "本机回执"
        self.folder.mkdir(mode=0o700)
        self.state = work / "派工库"
        self.board = self.root / "明山看板.md"
        self.board.write_text("隔离待验\n")
        self.action = Action(7, "origin", "github", "demo-release", "queued")
        self.record = Readback(7, "origin", "github", "demo-release", "applied", "demo-1", True)
        self.source = Mock(return_value=self.record)
        self.readers = self.enterContext(patch.dict(
            "ops.dispatch.receipts._READERS", {"github":self.source}, clear=True))

    def save(self, record=None):
        target = self.folder / (_index(self.action) + ".json")
        target.write_text(json.dumps(asdict(record or self.record)))
        target.chmod(0o600)
        return target

    def check(self, action=None):
        return reconcile(action or self.action, directory=self.folder, root=self.root)

    def pending(self):
        self.assertEqual(self.check(), Receipt("pending","queued"))

    def test_missing_then_malformed_warn_once_without_disclosure(self):
        self.pending()
        target = self.save()
        raw = target.read_text()
        for bad in (raw[:-1],raw[:-1]+',"terminal":true}',raw[:-1]+',"extra":"extraneous"}',
                    "x"*4100,"[]"):
            target.write_text(bad)
            self.pending()
        self.source.assert_not_called()
        text = self.board.read_text()
        self.assertEqual(text.count("不重发"),1)
        self.assertIn("隔离待验",text)
        for value in ("demo-release","queued","extraneous","origin"):
            self.assertNotIn(value,text)

    def test_other_round_key_source_or_nonterminal_never_reaches_reader(self):
        for bad in (dict(action_id=True),dict(action_id=8),dict(round_id="other"),
                    dict(target="chengxiang"),dict(key="changed"),dict(terminal=1),
                    dict(terminal=False),dict(state="pending"),dict(proof="")):
            self.save(replace(self.record, **bad))
            self.pending()
        self.source.assert_not_called()
        self.assertEqual(self.check(replace(self.action, target="chengxiang", proof="")),
                         Receipt("pending","unconfirmed"))
        self.assertEqual(self.board.read_text().count("不重发"),2)

    def test_files_cannot_authorize_any_outcome(self):
        self.readers.clear()
        for state in ("applied", "absent"):
            self.save(replace(self.record, state=state))
            self.pending()
        self.assertEqual(self.board.read_text().count("不重发"),1)

    def test_source_missing_incomplete_or_disagrees(self):
        self.save()
        for remote in (None, asdict(self.record), replace(self.record, proof="else"),
                       replace(self.record, state="absent"), replace(self.record, terminal=1)):
            self.source.return_value = remote
            self.pending()
        self.source.side_effect = TimeoutError("不应写入")
        self.pending()
        self.assertNotIn("不应写入",self.board.read_text())

    def test_private_regular_files_only(self):
        target = self.save()
        target.chmod(0o644)
        self.pending()
        target.chmod(0o600)
        self.folder.chmod(0o755)
        self.pending()
        self.folder.chmod(0o700)
        other = self.folder / "other"
        target.rename(other)
        target.symlink_to(other)
        self.pending()
        target.unlink()
        target.hardlink_to(other)
        self.pending()
        other.unlink()
        link = self.folder.parent / "link"
        link.symlink_to(self.folder, target_is_directory=True)
        self.assertEqual(reconcile(self.action,directory=link,root=self.root).state,"pending")
        self.assertEqual(reconcile(self.action,directory=self.folder/"missing",root=self.root).state,
                         "pending")
        target.unlink()
        target.mkdir(mode=0o700)
        self.pending()
        self.source.assert_not_called()

    def test_absent_requires_independent_finality(self):
        receipt = replace(self.record, state="absent")
        self.save(receipt)
        self.source.return_value = replace(receipt, terminal=False)
        self.pending()
        self.source.return_value = receipt
        self.assertEqual(self.check(),Receipt("absent","demo-1"))

    def test_restarted_dispatch_does_not_resend(self):
        for file in ("Dajiangjun.md","AGENTS.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1]/file,self.root/file)
        def restart():
            return Dispatcher(self.state,root=self.root)
        sent = Mock(return_value=Receipt("pending","queued"))
        def submit(ctx):
            ctx.remote("github",self.action.key,sent)
            return Outcome("待核验",resume="verify")
        d = restart()
        d.enqueue("nudge","start")
        self.assertEqual(d.tick(submit),"done")
        origin = sent.call_args.args[0]
        self.action = replace(self.action,id=1,round_id=origin)
        self.record = replace(self.record,action_id=1,round_id=origin)
        self.save()
        def resume(ctx):
            self.assertEqual(ctx.remote("github",self.action.key,sent),Receipt("applied","demo-1"))
            return Outcome("核准后续办")
        self.source.return_value = None
        for _ in range(2):
            self.assertEqual(restart().tick(resume,reconcile=self.check),"blocked")
        self.assertEqual(read_status(self.state)["outstanding"],1)
        self.assertEqual(self.board.read_text().count("不重发"),1)
        self.source.return_value = self.record
        self.assertEqual(restart().tick(resume,reconcile=self.check),"done")
        self.assertEqual(restart().tick(resume,reconcile=self.check),"idle")
        self.assertEqual(read_status(self.state)["outstanding"],0)
        sent.assert_called_once()


class DesktopActions(unittest.TestCase):
    """施工对话与后台轮次各有自己的在途动作，不能互相覆盖。"""

    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.state = home/"project", home/"state"
        self.root.mkdir()
        for name in ("AGENTS.md", "Dajiangjun.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1]/name, self.root/name)
        (self.root/"明山看板.md").write_text("演练")
        self.dispatcher = Dispatcher(self.state, root=self.root)
        self.file = self.state/"receipts.jsonl"
        self.worker = Mock(return_value=Outcome("处理一次"))
        self.dispatcher.enqueue("nudge", "registered")
        self.add("intent")

    def add(self, state, origin="local-a", target="github"):
        with self.file.open("a") as f:
            print(json.dumps(dict(round=origin, action="example", target=target, state=state)), file=f)
        self.file.chmod(0o600)

    def test_wait_for_original_action_even_after_normal_end(self):
        (self.state/"rounds.log").write_text("2026-01-01T00:00:00Z local-a done\n")
        for state in ("pending", "transport-complete", "unrecognized"):
            self.add(state)
            self.add("verified", origin="local-b")
            self.add("verified", target="chengxiang")
            self.assertEqual(self.dispatcher.tick(self.worker), "blocked")
            self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.worker.assert_not_called()
        self.add("verified-by-readback")
        self.assertEqual(self.dispatcher.tick(self.worker), "done")
        self.assertEqual(self.dispatcher.tick(self.worker), "idle")
        self.worker.assert_called_once()
        self.assertEqual(self.worker.call_args.args[0].snapshot["desktop"], "已结束")
        self.assertEqual(read_status(self.state)["outstanding"], 0)

    def test_missing_or_truncated_log_cannot_clear_pending(self):
        self.assertEqual(self.dispatcher.tick(self.worker), "blocked")
        raw = self.file.read_bytes()
        self.file.unlink()
        self.assertEqual(self.dispatcher.tick(self.worker), "blocked")
        self.file.write_bytes(raw[:-1])
        self.file.chmod(0o600)
        self.assertEqual(self.dispatcher.tick(self.worker), "blocked")
        self.file.write_bytes(raw + b'{"state":')
        self.assertEqual(self.dispatcher.tick(self.worker), "blocked")
        self.worker.assert_not_called()
        self.file.write_bytes(raw)
        self.add("failed-verified")
        self.assertEqual(self.dispatcher.tick(self.worker), "done")
