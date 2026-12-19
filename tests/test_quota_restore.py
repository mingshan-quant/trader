"""临时派工入口上的恢复演练。没有账户请求、模型或变更系统定时器。"""
from contextlib import chdir
import hashlib
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch

from ops import host
from ops.dispatch import Dispatcher, Outcome, Unavailable, read_status
from ops.dispatch.subscription import quota_signal, eligible


class Resume(unittest.TestCase):
    def setUp(self):
        root=Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.repo=root/"repo"
        self.repo.mkdir()
        for name in ("AGENTS.md","Dajiangjun.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1]/name,self.repo/name)
        (self.repo/"明山看板.md").write_text("临时用例")
        self.state=root/"state"
        self.now=100
        self.d=Dispatcher(self.state,root=self.repo,clock=lambda:self.now)
        self.cfg=dict(plan="demo",identity=hashlib.sha256(b"demo").hexdigest(),
                      auto_topup_off=True,recheck=20,user="test",path="/bin",root=str(self.repo),
                      local_continuation=True,quota=123)
        (self.state/"host.json").write_text(json.dumps(self.cfg))
        self.account=dict(type="chatgpt",email="demo",planType="demo")
        self.limits=dict(credits=dict(hasCredits=False,unlimited=False,balance="0"),
                         primary=dict(usedPercent=100,resetsAt=138))
        self.probe=self.enterContext(patch("ops.dispatch.subscription.readback"))
        self.probe.return_value=(self.account,self.limits)

    def block(self):
        self.d.enqueue("nudge","once")
        def initial(ctx):
            raise Unavailable("quota","quota")
        self.assertEqual(self.d.tick(initial),"blocked")
        self.assertEqual(read_status(self.state)["held"],["quota"])

    def observe(self,login="subscription"):
        run=dict(at=self.now,account=dict(codex=login))
        return quota_signal(self.state,read_status(self.state),self.cfg,{},run,
                            lambda *_:"/no-real-command")

    def test_no_request_on_idle_wrong_login_or_during_cooldown(self):
        self.assertEqual(self.observe(),{})
        self.block()
        self.assertEqual(self.observe("unavailable"),{})
        self.probe.assert_not_called()
        self.assertEqual(self.observe(),{})
        self.now=137
        self.assertEqual(self.observe(),{})
        self.probe.assert_called_once()
        self.assertEqual(read_status(self.state)["events"],1)

    def test_fresh_read_after_latest_reset_and_reboot(self):
        self.block()
        self.limits["secondary"]=dict(usedPercent=100,resetsAt=170)
        self.assertEqual(self.observe(),{})
        self.now=169
        self.assertEqual(self.observe(),{})
        self.probe.assert_called_once()
        self.now=170
        self.limits["primary"]["usedPercent"]=self.limits["secondary"]["usedPercent"]=1
        dispatcher=Dispatcher(self.state,root=self.repo,clock=lambda:self.now)
        worker=Mock(return_value=Outcome("已核准并续做"))
        self.assertEqual(dispatcher.tick(worker,signals=self.observe()),"done")
        self.assertEqual(dispatcher.tick(worker,signals=self.observe()),"idle")
        worker.assert_called_once()
        self.assertEqual(self.probe.call_count,2)
        self.assertFalse(read_status(self.state)["held"])
        self.assertNotIn("demo",(self.state/"quota-review.json").read_text())

    def test_same_minute_stale_success_and_wrong_identity_never_resume(self):
        self.block()
        self.limits["primary"]["usedPercent"]=39
        self.assertEqual(self.observe(),{})
        self.now=121
        self.probe.return_value=({**self.account,"email":"other"},self.limits)
        self.assertEqual(self.observe(),{})
        self.now=142
        self.probe.side_effect=OSError()
        self.assertEqual(self.observe(),{})
        self.assertEqual(read_status(self.state)["events"],1)
        self.assertFalse((self.state/"quota-review.json").is_symlink())

    def test_host_ignores_static_quota_toggle_and_recovers_verified_event(self):
        self.block()
        worker=Mock(return_value=Outcome("已复核并执行"))
        with chdir(self.repo), patch("ops.host.login",return_value="subscription"), \
                patch("ops.host.checked_path",return_value="/no-real-command"), \
                patch("ops.host.local_worker",return_value=worker), \
                patch("ops.host.time.time",side_effect=lambda:self.now):
            self.assertEqual(host.tick(self.state),0)
            worker.assert_not_called()
            self.now=115
            self.cfg["quota"]+=1
            (self.state/"host.json").write_text(json.dumps(self.cfg))
            self.assertEqual(host.tick(self.state),0)
            worker.assert_not_called()
            self.now=138
            self.limits["primary"]["usedPercent"]=1
            self.assertEqual(host.tick(self.state),0)
            self.assertEqual(host.tick(self.state),0)
            worker.assert_called_once()
            self.assertEqual(json.loads((self.state/"latest.json").read_text())["queue"],"idle")

    def test_invalid_or_paid_response_never_authorizes(self):
        for limits in [None,[],dict(self.limits,primary=None),dict(self.limits,credits="0"),
                       dict(self.limits,primary={"usedPercent":2},secondary=False),
                       dict(self.limits,primary={"usedPercent":2},credits=dict(
                           hasCredits=True,unlimited=False,balance="1"))]:
            with self.assertRaises(Unavailable):
                eligible(self.account,limits,self.cfg)
