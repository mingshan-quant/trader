"""隔离的本机续做。只使用临时项目、数据库和脱敏回执，不启动 CLI。"""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from ops.dispatch import Dispatcher, Outcome, Wait, read_status
from ops.dispatch.local import local_worker


class MultiTopic(unittest.TestCase):
    def setUp(self):
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = base / "project"
        self.root.mkdir()
        for name in ("Dajiangjun.md", "AGENTS.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / name, self.root / name)
        (self.root / "明山看板.md").write_text("仅临时项目")
        self.state = base / "state"
        self.now = 100
        self.signals = dict(claude=0,app_files=0,r002=0,verification=0)
        d = self.restart()
        for name in ("goal.md", "acceptance.md"):
            (self.state / name).write_text("隔离验收")
        (self.state / "probe.json").write_text(json.dumps(dict(uid=os.getuid(), code=0,wrote=True)))
        d.enqueue("nudge", "register")
        d.tick(lambda ctx: Outcome("观察", waits=(
            Wait("claude",110,10), Wait("app_files",125,25), Wait("r002",170,70,False),
        )),signals=self.signals)
        self.cfg = dict(verified_codex="fake",auto_topup_off=True,warn_at=90,recheck=30)
        self.run = dict(uid=os.getuid(),account={"codex":"subscription","claude":"signed-out"})
        self.prompts = []
        self.schemas = []
        module = "ops.dispatch.local."
        registry = self.enterContext(patch(module + "Registry")).return_value
        registry.current.return_value.sha256 = "fake"
        registry.resolve.return_value = "/fake"
        self.enterContext(patch(module + "readback",return_value=({},{})))
        self.enterContext(patch(module + "eligible",return_value=1))
        self.enterContext(patch(module + "invoke",side_effect=self.fake))

    def restart(self):
        return Dispatcher(self.state,root=self.root,clock=lambda: self.now,publish=lambda *a,**k: None)

    def fake(self, ctx, cmd, prompt, env, root, state, cfg):
        self.prompts.append(prompt)
        self.schemas.append(json.loads(Path(cmd[cmd.index("--output-schema")+1]).read_text()))
        if self.reply["status"] == "continue":
            (root/"ops").mkdir()
            (root/"ops"/"test.py").write_text("x=1")
        Path(cmd[cmd.index("-o")+1]).write_text(json.dumps(self.reply))

    def tick(self, status="done", topic="none", **extra):
        self.reply = dict(status=status,topic=topic,summary="完成隔离核对",**extra)
        return self.restart().tick(local_worker(self.state,self.root,{},self.cfg,self.run),
                                   signals=self.signals)

    def waits(self):
        with self.restart()._connect() as db:
            return {r["topic"]:(r["deadline"],r["period"],r["watch"]) for r in db.execute(
                "SELECT * FROM waits WHERE pending IS NULL")}

    def test_old_wait_rearms_other_subject_on_restart(self):
        self.now = 101
        self.signals.update(claude=1, app_files=1)
        self.assertEqual(self.tick("wait","claude"),"done")
        self.assertEqual(set(self.waits()),{"app_files","claude","r002"})
        self.assertEqual(self.waits()["app_files"][1:],(25,1))
        self.now = 180
        self.assertEqual(self.tick(),"idle")
        self.assertEqual(len(self.prompts),1)
        self.signals["app_files"] = 2
        self.assertEqual(self.tick(),"done")
        self.assertEqual(set(self.waits()),{"claude","r002"})
        self.assertEqual(self.tick(),"idle")

    def test_wake_due_and_resume_each_get_a_result(self):
        self.now = 115
        self.signals.update(claude=1,app_files=1)
        self.restart().enqueue("resume","step-1")
        self.assertEqual(self.tick("wait", resolutions={"claude":"done","app_files":"wait"}),"done")
        self.assertIn("due:claude",self.prompts[-1])
        self.assertIn("wake:app_files",self.prompts[-1])
        self.assertIn("resume",self.prompts[-1])
        self.assertEqual(set(self.schemas[-1]["properties"]["resolutions"]["required"]),
                         {"claude","app_files"})
        self.assertEqual(self.waits()["r002"],(170,70,0))
        self.assertNotIn("claude", self.waits())
        self.signals["claude"] = 2
        self.now = 160
        self.assertEqual(self.tick(),"idle")
        self.signals["app_files"] = 2
        self.assertEqual(self.tick(resolutions={"app_files":"done"}),"done")
        self.assertEqual(set(self.waits()),{"r002"})
        self.assertEqual(read_status(self.state)["events"],0)

    def test_continue_and_wait_together(self):
        self.now = 170
        self.signals.update(claude=1,r002=1)
        self.assertEqual(self.tick("continue", resolutions={"claude":"done","r002":"wait"}),"done")
        self.assertEqual(self.waits()["r002"],(240,70,0))
        self.assertEqual(read_status(self.state)["events"],1)
        self.signals["r002"] = 2
        self.assertEqual(self.tick(),"done")
        self.assertIn("resume",self.prompts[-1])
        self.assertNotIn("resolutions",self.schemas[-1]["properties"])
        self.assertEqual(self.tick(),"idle")
        self.now = 240
        self.assertEqual(self.tick(resolutions={"r002":"done"}),"done")
        self.assertEqual(self.tick(),"idle")

    def test_untriggered_wait_keeps_deadline_and_watch(self):
        self.now = 101
        self.signals["claude"] = 1
        self.assertEqual(self.tick("wait","r002",resolutions={"claude":"done"}),"done")
        self.assertEqual(self.waits()["r002"],(170,70,0))
        self.signals["r002"] = 1
        self.assertEqual(self.tick(),"idle")
        self.now = 170
        self.assertEqual(self.tick(resolutions={"r002":"done"}),"done")

    def test_partial_results_do_not_consume_any_trigger(self):
        self.signals.update(claude=1,app_files=1)
        self.assertEqual(self.tick("wait",resolutions={"claude":"wait"}),"blocked")
        self.assertEqual(read_status(self.state)["events"],2)
        self.signals["verification"] = 1
        self.assertEqual(self.tick("wait",resolutions={"claude":"wait","app_files":"wait"}),"done")
        self.assertEqual(set(self.waits()),{"claude","app_files","r002"})
        self.assertEqual(self.tick(),"idle")

    def test_extra_instructions_before_or_during_session_never_acknowledge(self):
        self.signals["claude"] = 1
        override = self.root / "CLAUDE.local.md"
        override.write_text("隔离覆盖源")
        self.assertEqual(self.tick(), "blocked")
        self.assertFalse(self.prompts)
        self.assertEqual(read_status(self.state)["events"], 1)
        override.unlink()
        self.signals["verification"] = 1
        original = self.fake
        def changed(*args):
            original(*args)
            (self.root / "AGENTS.md").write_text((self.root / "AGENTS.md").read_text() + "改动")
        with patch("ops.dispatch.local.invoke", side_effect=changed):
            self.assertEqual(self.tick(), "blocked")
        self.assertEqual(read_status(self.state)["events"], 1)

    def test_research_topics_due_together_have_independent_outcomes(self):
        self.signals.update(r003=0, r004=0)
        self.restart().enqueue("nudge", "registered-research")
        self.assertEqual(self.restart().tick(
            lambda ctx: Outcome("登记第三、四题", waits=(
                Wait("r003", 170, 90, False), Wait("r004", 170, 80, False))),
            signals=self.signals), "done")
        self.signals.update(r002=1, r003=1, r004=1)
        self.now = 169
        self.assertEqual(self.tick(), "idle")
        self.now = 170
        self.assertEqual(self.tick("wait", resolutions={
            "r002":"done", "r003":"wait", "r004":"wait"}), "done")
        self.assertIn("r004", self.schemas[-1]["properties"]["topic"]["enum"])
        self.assertEqual(self.waits()["r003"], (260,90,0))
        self.assertEqual(self.waits()["r004"], (250,80,0))
        self.assertNotIn("r002",self.waits())
        self.now = 250
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(self.waits()["r004"], (330,80,0))
        self.assertEqual(len(self.prompts), 1)
