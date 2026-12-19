"""用临时派工目录和假 CLI 回执实测登记、重读、证据漂移与去重。"""
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import shutil
import tempfile
import time
import unittest
from unittest.mock import patch

from ops.dispatch import Dispatcher, Outcome, Wait, read_status
from ops.dispatch.local import local_worker
from ops.handoff import read_handoff, register


class Transfer(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = directory/"工程"
        self.root.mkdir()
        (self.root/"user_data").mkdir()
        self.access = True
        self.edit = False
        for name in ("AGENTS.md", "Dajiangjun.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1]/name, self.root/name)
        (self.root/"明山看板.md").write_text("等待外部证据\n")
        self.state = directory/"本机"
        self.dispatcher = Dispatcher(self.state, root=self.root)
        for name in ("goal.md","acceptance.md","阶段验收.md"):
            (self.state/name).write_text("隔离环境待办")
        (self.state/"probe.json").write_text(json.dumps(dict(uid=os.getuid(),code=0,wrote=True)))
        self.lock = self.enterContext((self.state/"writer.lock").open("ab"))
        self.log = self.state/"rounds.log"
        self.calls = []
        module = "ops.dispatch.local."
        registry = self.enterContext(patch(module+"Registry")).return_value
        registry.current.return_value.sha256 = "fake"
        registry.resolve.return_value = "/no-real-cli"
        self.enterContext(patch(module+"eligible",return_value=1))
        self.enterContext(patch(module+"readback",return_value=({},{})))
        self.enterContext(patch("ops.dispatch.Round.run_ai",side_effect=self.invoke))
        self.result = dict(status="wait",topic="claude",summary="已核对待办，等平台验证。")
        self.cfg = dict(auto_topup_off=True,verified_codex="fake",warn_at=90,recheck=60,
                        observed_round_seconds=1)
        self.run = dict(uid=os.getuid(),account=dict(codex="subscription",claude="signed-out"))
        self.signals = dict(verification=1,claude="signed-out")

    def invoke(self, argv, **kwargs):
        self.calls.append(kwargs["stdin"].read().decode())
        self.assertEqual(argv[0],"/no-real-cli")
        if read_handoff(self.state)["taken"]:
            self.assertIn("事件类型 resume", self.calls[-1])
            self.assertNotIn("首次接手还须", self.calls[-1])
        else:
            self.assertIn("请核对接手的未完事项", self.calls[-1])
            if self.access:
                source, = (self.root/"user_data").glob(".handoff-*/input")
                shutil.copyfile(source,source.with_name("output"))
        if self.edit:
            (self.root/"user_data"/"example.py").write_text("x = 1\n")
        Path(argv[argv.index("-o")+1]).write_text(json.dumps(self.result))
        return 0

    def start(self):
        fcntl.flock(self.lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        self.log.write_text(f"{datetime.now(timezone.utc).isoformat()} local-01 started {os.getpid()}\n")

    def end(self):
        with self.log.open("a") as log:
            print(datetime.now(timezone.utc).isoformat(),"local-01 handoff-registered",file=log)
        fcntl.flock(self.lock,fcntl.LOCK_UN)

    def tick(self):
        worker = local_worker(self.state,self.root,{},self.cfg,self.run)
        return Dispatcher(self.state,root=self.root).tick(worker,signals=self.signals)

    def test_first_verified_result_only_after_unlock_once(self):
        self.assertFalse(read_handoff(self.state)["registered"])
        self.start()
        event = register(self.dispatcher,"local-01",self.lock.fileno())
        self.assertEqual(event,register(self.dispatcher,"local-01",self.lock.fileno()))
        self.assertTrue(read_handoff(self.state)["registered"])
        self.assertFalse(read_handoff(self.state)["taken"])
        self.assertEqual(self.tick(),"busy")
        self.end()
        self.assertEqual(self.tick(),"done")
        self.assertEqual(self.tick(),"idle")
        record = read_handoff(self.state)
        self.assertTrue(record["taken"] and record["reported"])
        self.assertEqual(record["round"],read_status(self.state)["latest"]["id"])
        self.assertEqual(len(self.calls),1)
        self.assertEqual((self.root/"明山看板.md").read_text().count("后台首次接管"),1)

    def test_event_without_record_cannot_transfer(self):
        self.dispatcher.enqueue("handoff","not-registered")
        self.assertEqual(self.tick(),"blocked")
        self.assertFalse(self.calls)
        self.assertFalse(read_handoff(self.state)["registered"])
        self.assertEqual(read_status(self.state)["events"],1)

    def test_verified_handoff_resumes_once_without_source_change(self):
        due = time.time() + 3600
        self.dispatcher.enqueue("nudge","setup")
        self.assertEqual(self.dispatcher.tick(lambda ctx: Outcome("等待研究窗口",
                         waits=(Wait("r002",due,3600,False),))),"done")
        self.start()
        event = register(self.dispatcher,"local-01",self.lock.fileno())
        self.end()
        self.result = dict(status="continue",topic="none",summary="已核对交接，下一轮复核研究记录。")
        self.assertEqual(self.tick(),"done")
        self.assertIn("一次续做",self.calls[0])
        self.assertNotIn("源码、配置或远端回执有进展",self.calls[0])
        first = read_handoff(self.state)
        self.assertTrue(first["taken"] and first["reported"])
        self.assertEqual(first["topics"],["r002"])
        with self.dispatcher._connect() as db:
            self.assertEqual([tuple(r) for r in db.execute(
                "SELECT kind,key FROM events WHERE done_by IS NULL")],[("resume",f"handoff-{event}")])
        self.assertFalse(list((self.root/"user_data").iterdir()))
        self.result = dict(status="done",topic="none",summary="已复核研究记录。")
        self.assertEqual(self.tick(),"done")
        self.assertIn("源码、配置或远端回执有进展",self.calls[1])
        self.assertEqual(self.tick(),"idle")
        self.assertEqual(read_status(self.state)["next_due"],due)
        self.assertEqual(read_status(self.state)["events"],0)
        self.assertEqual(read_handoff(self.state),first)
        self.assertEqual(len(self.calls),2)
        self.assertEqual((self.root/"明山看板.md").read_text().count("后台首次接管"),1)

    def test_resume_cannot_extend_handoff_exception(self):
        self.start()
        register(self.dispatcher,"local-01",self.lock.fileno())
        self.end()
        self.result = dict(status="continue",topic="none",summary="已核对交接，下一轮复核研究记录。")
        self.assertEqual(self.tick(),"done")
        self.assertEqual(self.tick(),"blocked")
        self.assertEqual(self.tick(),"blocked")
        self.assertEqual(len(self.calls),2)
        self.assertEqual(read_status(self.state)["events"],1)
        self.assertEqual((self.root/"明山看板.md").read_text().count("后台首次接管"),1)

    def test_continue_cannot_replace_file_proof_or_permit_source_edits(self):
        self.start()
        register(self.dispatcher,"local-01",self.lock.fileno())
        self.end()
        self.result = dict(status="continue",topic="none",summary="已核对交接，下一轮复核研究记录。")
        for attempt, (self.access,self.edit) in enumerate(((False,False),(True,True)),1):
            self.signals["verification"] = attempt
            self.assertEqual(self.tick(),"blocked")
            self.assertFalse(read_handoff(self.state)["taken"])
            self.assertEqual(read_status(self.state)["events"],1)
            with self.dispatcher._connect() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM events WHERE kind='resume'").fetchone())
        self.assertEqual(len(self.calls),2)
        self.assertNotIn("后台首次接管",(self.root/"明山看板.md").read_text())

    def test_snapshot_change_preserves_event(self):
        self.start()
        register(self.dispatcher,"local-01",self.lock.fileno())
        self.end()
        (self.state/"acceptance.md").write_text("已被替换")
        self.assertEqual(self.tick(),"blocked")
        self.assertFalse(self.calls)
        self.assertFalse(read_handoff(self.state)["taken"])

    def test_incomplete_cli_response_remains_pending(self):
        self.start()
        register(self.dispatcher,"local-01",self.lock.fileno())
        self.end()
        self.result = {}
        self.assertEqual(self.tick(),"blocked")
        self.assertEqual(self.tick(),"blocked")
        self.assertEqual(len(self.calls),1)
        self.assertFalse(read_handoff(self.state)["taken"])
        self.assertEqual(read_status(self.state)["events"],1)
        self.signals["verification"] = 2
        self.result = dict(status="done",topic="none",summary="已完成接手核对")
        self.assertEqual(self.tick(),"done")
        self.assertTrue(read_handoff(self.state)["taken"])

    def test_report_cannot_replace_actual_file_access(self):
        self.start()
        register(self.dispatcher,"local-01",self.lock.fileno())
        self.end()
        self.access = False
        self.assertEqual(self.tick(),"blocked")
        self.assertFalse(read_handoff(self.state)["taken"])
        self.assertEqual(read_status(self.state)["events"],1)
        self.assertFalse(list((self.root/"user_data").iterdir()))

    def test_measured_interval_required(self):
        self.start()
        register(self.dispatcher,"local-01",self.lock.fileno())
        self.end()
        del self.cfg["observed_round_seconds"]
        self.assertEqual(self.tick(),"blocked")
        self.assertFalse(self.calls)
        self.assertFalse(read_handoff(self.state)["taken"])

    def test_research_wait_tracks_inputs_without_opening_window(self):
        from ops.host import evidence_signal
        base=self.state/"research"/"r002"
        base.mkdir(parents=True)
        evidence=base/"registration.md"
        evidence.write_text("程序登记")
        before=evidence_signal(base)
        evidence.touch()
        (base/"prices").write_text("忽略行情")
        self.assertEqual(before,evidence_signal(base))
        (base/"review.json").write_text("仅内容变更")
        self.assertNotEqual(before,evidence_signal(base))
        evidence.unlink()
        evidence.symlink_to(base/"prices")
        with self.assertRaises(ValueError):
            evidence_signal(base)

    def test_busy_and_wrong_writer_cannot_register(self):
        self.start()
        with self.assertRaises(PermissionError):
            register(self.dispatcher,"wrong",self.lock.fileno())
        self.dispatcher.enqueue("nudge","unhandled")
        with self.assertRaises(ValueError):
            register(self.dispatcher,"local-01",self.lock.fileno())
        self.assertFalse(read_handoff(self.state)["registered"])
