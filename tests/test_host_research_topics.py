"""隔离临时目录与回执替身。只运行本地派工逻辑。"""
from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from ops import host
from ops.dispatch import Outcome, Wait, read_status
from ops.dispatch.local import complete, local_worker, response_schema


class RegisteredTopics(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "project"
        self.root.mkdir()
        for name in ("AGENTS.md", "Dajiangjun.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1]/name, self.root/name)
        (self.root/"明山看板.md").write_text("隔离项目")
        self.state = base / "state"
        self.now = 100
        self.restart()
        for name in ("goal.md", "acceptance.md"):
            (self.state/name).write_text("隔离验收")
        (self.state/"probe.json").write_text(json.dumps(dict(uid=os.getuid(),code=0,wrote=True)))
        self.cfg = dict(verified_codex="sample",auto_topup_off=True,warn_at=90,recheck=30)
        self.run = dict(uid=os.getuid(),account=dict(codex="subscription",claude="signed-out"))
        self.messages = []
        reg = self.enterContext(patch("ops.dispatch.local.Registry")).return_value
        reg.current.return_value.sha256 = "sample"
        reg.resolve.return_value = "/no-real-cli"
        self.enterContext(patch("ops.dispatch.local.readback",return_value=({},{})))
        self.enterContext(patch("ops.dispatch.local.eligible",return_value=1))
        self.enterContext(patch("ops.dispatch.local.invoke",side_effect=self.fake))
        self.reply = dict(status="done", topic="none",summary="隔离复核完成")

    def restart(self):
        q = host._HostDispatcher(self.state, root=self.root, clock=lambda: self.now,
                                 publish=lambda *a, **k: None)
        q.recheck = 30
        return q

    def add(self, name, content="独立问题内容"):
        folder = self.state/"research"/name
        folder.mkdir(parents=True,exist_ok=True)
        reg = folder/"registration.md"
        reg.write_text(content)
        return reg

    def fake(self,ctx,cmd,prompt,*args):
        schema = json.loads(Path(cmd[cmd.index("--output-schema")+1]).read_text())
        self.messages.append((prompt,schema))
        if self.reply["status"]=="continue":
            (self.root/"ops").mkdir()
            (self.root/"ops"/"change.py").write_text("x=1")
        Path(cmd[cmd.index("-o")+1]).write_text(json.dumps(self.reply))

    def tick(self, *, enabled=True, observed=True, **reply):
        self.reply = dict(status="done",topic="none",summary="隔离复核完成") | reply
        worker = local_worker(self.state,self.root,{},self.cfg,self.run) if enabled else None
        signals = dict(self.run["account"],**host.research_signals(self.state)) if observed else {}
        return self.restart().tick(worker,signals=signals)


    def test_private_research_only_resumes_once_after_restart(self):
        def reply(ctx, cmd, prompt, *args):
            r = self.state / "research/r006"
            r.mkdir(parents=True, exist_ok=True)
            (r / "研究结论.md").write_text("本题未达到费用后的预登记条件。")
            Path(cmd[cmd.index("-o")+1]).write_text(json.dumps(
                dict(status="continue", topic="none", summary="已核准研究差异，继续核实成交时点。")))
        self.restart().enqueue("review", "research-only")
        with patch("ops.dispatch.local.invoke", side_effect=reply):
            self.assertEqual(self.tick(), "done")
        self.assertEqual(read_status(self.state)["events"], 1)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertFalse((self.state / "receipts.jsonl").exists())

    def test_online_receipt_continues_without_source_change(self):
        def reply(ctx, cmd, prompt, *args):
            self.assertIn("sandbox_workspace_write.network_access=true", cmd)
            self.assertEqual(cmd[cmd.index("--add-dir")+1], str(self.state))
            self.assertIn(str(ctx.events[0].id), prompt)
            self.assertIn("junshi", prompt)
            file = self.state/"receipts.jsonl"
            row = dict(round=ctx.round_id, target="github", action="change")
            with file.open("x") as stream:
                os.chmod(file, 0o600)
                for value in [dict(row, state="intent"), dict(row, state="verified", proof="a"*64)]:
                    print(json.dumps(value), file=stream)
            Path(cmd[cmd.index("-o")+1]).write_text(json.dumps(
                dict(status="continue", topic="none", summary="已核对本轮远端提交，继续处理审查。")))
        self.restart().enqueue("review", "one")
        with patch("ops.dispatch.local.invoke", side_effect=reply):
            self.assertEqual(self.tick(), "done")
        self.assertEqual(read_status(self.state)["events"], 1)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")

    def test_missing_remote_outcome_keeps_original_event(self):
        def reply(ctx, cmd, prompt, *args):
            file = self.state/"receipts.jsonl"
            row = dict(round=ctx.round_id, target="chengxiang", action="watch", state="intent")
            with file.open("x") as stream:
                os.chmod(file, 0o600)
                print(json.dumps(row), file=stream)
            Path(cmd[cmd.index("-o")+1]).write_text(json.dumps(self.reply))
        self.restart().enqueue("risk", "one")
        with patch("ops.dispatch.local.invoke", side_effect=reply):
            with self.assertRaisesRegex(RuntimeError, "远端动作仍待核对"):
                self.tick()
        self.assertEqual(read_status(self.state)["events"], 1)
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.assertEqual(self.tick(), "blocked")
        self.assertFalse(self.messages)

    def test_plain_receipt_does_not_prove_progress(self):
        from ops.dispatch.local import receipt_progress, args
        self.assertNotIn("--add-dir", args("codex", self.root))
        journal = self.state/"receipts.jsonl"
        journal.write_text(json.dumps(dict(round="other", action="resume", target="github",
                                          state="intent")) + "\n")
        offset = journal.stat().st_size
        with journal.open("a") as stream:
            for name in ("other", "now"):
                print(json.dumps(dict(round=name, action="resume", target="github",
                                      state="verified", proof="b"*64)), file=stream)
        self.assertEqual(receipt_progress(self.state, offset, "now"), {})

    def test_new_record_first_wake_persists_and_content_changes_only(self):
        self.assertEqual(self.tick(),"idle")
        reg = self.add("r015")
        self.assertEqual(self.tick(observed=False,enabled=False),"idle")
        self.assertEqual(self.tick(enabled=False),"ready")
        self.assertEqual(self.tick(enabled=False),"ready")
        self.assertEqual(read_status(self.state)["events"],1)
        self.assertEqual(self.tick(resolutions={"r015":"done"}),"done")
        prompt,schema = self.messages[-1]
        self.assertIn("wake:r015",prompt)
        self.assertNotIn(reg.read_text(),prompt)
        self.assertIn("r015",schema["properties"]["topic"]["enum"])
        self.assertNotIn("r015",response_schema([])["properties"]["topic"]["enum"])
        reg.touch()
        (reg.parent/"prices.csv").write_text("不采样")
        self.now += 86400
        self.assertEqual(self.tick(),"idle")
        reg.write_text("新登记")
        self.assertEqual(self.tick(resolutions={"r015":"done"}),"done")
        self.assertEqual(self.tick(),"idle")
        self.assertEqual(len(self.messages),2)

    def test_multiple_topics_wait_continue_evidence_and_no_repeat(self):
        reg=self.add("r002b")
        self.add("r1001")
        self.assertEqual(self.tick(status="continue",
            resolutions={"r002b":"wait","r1001":"done"}),"done")
        self.assertIn("wake:r002b",self.messages[-1][0])
        self.assertIn("wake:r1001",self.messages[-1][0])
        self.assertEqual(self.tick(),"done")
        self.assertIn("事件类型 resume",self.messages[-1][0])
        self.assertEqual(self.tick(),"idle")
        self.now=130
        self.assertEqual(self.tick(),"idle")
        self.assertEqual(read_status(self.state)["next_due"],160)
        (reg.parent/"review.json").write_text("有新核验记录")
        self.assertEqual(self.tick(status="wait",resolutions={"r002b":"wait"}),"done")
        self.assertEqual(self.tick(),"idle")
        (reg.parent/"archive-index.json").write_text("摘要")
        self.now=170
        self.assertEqual(self.tick(resolutions={"r002b":"done"}),"done")
        self.assertIn("due:r002b",self.messages[-1][0])
        self.assertEqual(self.tick(),"idle")
        self.assertIsNone(read_status(self.state)["next_due"])

    def test_old_recorded_due_is_not_overridden(self):
        q=self.restart()
        r=self.add("r017")
        q.enqueue("nudge","manual")
        q.recheck=None
        q.tick(lambda c:Outcome("登记复查",waits=(Wait("r017",200,100,False),)),
               signals=dict(codex="subscription",**host.research_signals(self.state)))
        r.write_text("新版本")
        self.assertEqual(self.tick(),"idle")
        self.assertEqual(read_status(self.state)["next_due"],200)
        self.now=201
        self.assertEqual(self.tick(resolutions={"r017":"done"}),"done")
        self.assertIn("due:r017",self.messages[-1][0])
        self.assertEqual(self.tick(),"idle")

    def test_unregistered_or_untrusted_sources_never_open_a_topic(self):
        for name in ("r000","r001","rx1","r007.other","r008-test","r０１７","r002bb","R020","research"):
            self.add(name)
        self.add("r077","")
        (self.add("r078")).chmod(0o666)
        self.add("r079").parent.chmod(0o777)
        base=self.state/"research"
        (base/"r080").symlink_to(base/"r001",target_is_directory=True)
        (base/"r081").mkdir()
        (base/"r081"/"registration.md").symlink_to(base/"r001"/"registration.md")
        (base/"r082").mkdir()
        os.link(base/"r001"/"registration.md",base/"r082"/"registration.md")
        (base/"r083").mkdir()
        (base/"r083"/"review.json").write_text("未登记")
        self.assertEqual(self.tick(),"idle")
        self.assertFalse(self.messages)
        with self.assertRaises(ValueError):
            complete(dict(status="wait",topic="r083",summary="未核准"),"a","b",30)
        self.restart().enqueue("nudge","only-approved")
        self.assertEqual(self.tick(status="wait",topic="r083"),"blocked")
        self.assertEqual(read_status(self.state)["events"],1)

    def test_host_entry_accepts_registration_once(self):
        self.enterContext(chdir(self.root))
        self.addCleanup(os.umask,os.umask(0o077))
        cfg=dict(self.cfg,root=str(self.root),user="test",path="/bin",local_continuation=True)
        (self.state/"host.json").write_text(json.dumps(cfg))
        self.enterContext(patch("ops.host.login",side_effect=lambda s,r,e:self.run["account"][r]))
        self.enterContext(patch("ops.host.quota_signal",return_value={}))
        self.enterContext(patch("ops.host.ingest",return_value=0))
        self.enterContext(patch("ops.host.collect"))
        self.add("r007")
        self.reply["resolutions"]={"r007":"done"}
        for wanted in ("done","idle","idle"):
            self.assertEqual(host.tick(self.state),0)
            self.assertEqual(json.loads((self.state/"latest.json").read_bytes())["queue"],wanted)
        self.assertEqual(len(self.messages),1)

    def test_missing_registration_does_not_block_other_due_wait(self):
        old = self.add("r021")
        self.assertEqual(self.tick(status="wait",resolutions={"r021":"wait"}),"done")
        old.unlink()
        self.now += 31
        self.add("r022")
        self.assertEqual(self.tick(resolutions={"r022":"done"}),"done")
        self.assertNotIn("r021",self.messages[-1][0])
        self.assertEqual(self.tick(),"idle")
        self.assertEqual(read_status(self.state)["next_due"],130)
        old.write_text("确认恢复后核对")
        self.assertEqual(self.tick(resolutions={"r021":"done"}),"done")
        self.assertIn("due:r021",self.messages[-1][0])
        self.assertEqual(self.tick(),"idle")

    def test_invalid_pending_registration_keeps_event_and_other_topics_progress(self):
        reg = self.add("r023")
        self.assertEqual(self.tick(enabled=False),"ready")
        with self.restart()._connect() as db:
            event = db.execute("SELECT pending FROM waits WHERE topic='r023'").fetchone()[0]
        reg.chmod(0o666)
        self.add("r024")
        self.assertEqual(self.tick(resolutions={"r024":"done"}),"done")
        self.assertNotIn("r023",self.messages[-1][0])
        self.assertEqual(self.tick(),"blocked")
        self.assertEqual(read_status(self.state)["held"],[])
        with self.restart()._connect() as db:
            self.assertEqual(db.execute("SELECT pending FROM waits WHERE topic='r023'").fetchone()[0],event)
        reg.chmod(0o600)
        self.assertEqual(self.tick(resolutions={"r023":"done"}),"done")
        self.assertEqual(self.tick(),"idle")

    def test_bad_sibling_or_transient_read_error_only_defers_that_registration(self):
        a=self.add("r025")
        (a.parent/"review.json").symlink_to(a)
        self.add("r026","   \n")
        self.add("r027")
        self.add("r028")
        sample=host.evidence_signal
        def changed(path):
            if path.name=="r027":
                raise PermissionError("临时不可读")
            return sample(path)
        with patch("ops.host.evidence_signal",side_effect=changed):
            self.assertEqual(self.tick(resolutions={"r028":"done"}),"done")
            self.assertNotIn("r027",self.messages[-1][0])
        (a.parent/"review.json").unlink()
        self.assertEqual(self.tick(resolutions={"r025":"done","r027":"done"}),"done")
        self.assertEqual(self.tick(),"idle")
