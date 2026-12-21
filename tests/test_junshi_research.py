"""隔离运行原入口。CLI 认证、模型输出和外部事件全用合成替身。"""

from contextlib import chdir
from dataclasses import asdict
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from ops import host
from ops.dispatch import Dispatcher, Outcome, Round, read_status
from ops.dispatch.junshi import task_key
from ops.dispatch.versions import Proof

def checksum(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class Research(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.state = base / "project", base / "state"
        self.root.mkdir()
        for name in ("Dajiangjun.md", "AGENTS.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / name, self.root / name)
        self.board = self.root / "明山看板.md"
        self.board.write_text("隔离演练")
        self.evidence = self.root / "ops/research/r003/evidence.md"
        self.evidence.parent.mkdir(parents=True)
        self.evidence.write_text("合成实验结果")
        self.queue = Dispatcher(self.state, root=self.root)
        self.enterContext(chdir(self.root))
        self.enterContext(patch("ops.host.collect"))
        self.enterContext(patch("ops.host.ingest", return_value=0))
        self.enterContext(patch("ops.dispatch.local.readback", return_value=({}, {})))
        self.enterContext(patch("ops.dispatch.local.eligible", return_value=1))
        self.enterContext(patch("ops.dispatch.Round.run_ai", autospec=True, side_effect=self.simulate))
        self.enterContext(patch("ops.host.subprocess.run", side_effect=self.login))
        self.authorized = True
        self.method = "claude.ai"
        self.identity = "synthetic"
        self.attempts = []
        self.code = 0
        self.change_after = False
        self.reply = dict(baseline="原假设", hypothesis="独立新假设", refutation="反例",
                          decision="应否继续", sample="新增独立样本")
        self.stream = [
            dict(type="system", subtype="init", cwd=str(self.root), apiKeySource="none",
                 tools=["Read"], mcp_servers=[]),
            dict(type="assistant", message={"content":[dict(type="tool_use", id="r", name="Read",
                                                           input={"file_path":str(self.evidence)})]}),
            dict(type="user", message={"content":[dict(type="tool_result", tool_use_id="r",
                                                      is_error=False, content="不得入库的原文")]}),
            dict(type="result", subtype="success", is_error=False, permission_denials=[],
                 result=json.dumps(self.reply))]
        for name in ("goal.md", "acceptance.md"):
            (self.state / name).write_text("合成材料")
        (self.state / "probe.json").write_text(json.dumps(dict(uid=os.getuid(), code=0, wrote=True)))
        registry = {}
        for role in ("codex", "claude"):
            relative = "tools/1.2.3/" + role
            path = self.state / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"synthetic marker only")
            path.chmod(0o700)
            registry[role] = dict(version="1.2.3", path=relative, sha256=checksum(path))
        (self.state / "cli-versions.json").write_text(json.dumps(registry))
        registered = str(self.evidence.relative_to(self.root))
        self.key = task_key(registered, checksum(self.evidence),
                            checksum(self.root/"Dajiangjun.md"), checksum(self.root/"AGENTS.md"))
        proof = Proof("1.2.3", registry["claude"]["sha256"],
                      hashlib.sha256(self.identity.encode()).hexdigest(), "9"*64,
                      True, True, True, True, True, True, True)
        self.approval = dict(enabled=True, path=registered, key=self.key, proof=asdict(proof),
                             valid_until=4102444800)
        self.cfg = dict(root=str(self.root), user="demo", path="/bin", local_continuation=True,
                        verified_codex=registry["codex"]["sha256"], auto_topup_off=True,
                        observed_round_seconds=4, warn_at=90, recheck=30, junshi_research=self.approval)
        self.assertTrue(self.queue.enqueue("research", self.key))

    def login(self, cmd, **kwargs):
        if Path(cmd[0]).name == "codex":
            return subprocess.CompletedProcess(cmd, 0, "Logged in using ChatGPT", "")
        self.assertEqual(cmd[1:], ["auth", "status", "--json"])
        data = dict(loggedIn=self.authorized, authMethod=self.method,
                    subscriptionType="demo", email=self.identity)
        return subprocess.CompletedProcess(cmd, 0, json.dumps(data), "")

    def simulate(self, ctx, cmd, **opts):
        if Path(cmd[0]).name == "codex":
            Path(cmd[cmd.index("-o")+1]).write_text(json.dumps(
                dict(summary="独立事项已办", topic="none", status="done")))
            return 0
        self.assertEqual(self.queue.tick(), "busy")
        if ctx.events[0].key.startswith("junshi.v2."):
            self.assertFalse(set(cmd) & {"--tools", "--allowedTools", "--restricted", "--permission-mode"})
            schema = json.loads(cmd[cmd.index("--json-schema")+1])
            self.assertEqual(set(schema["required"]), set(self.reply))
            self.assertEqual(set(schema["properties"]), set(self.reply))
            self.assertIn(str(self.registration.parent), cmd)
        else:
            self.assertEqual(cmd[cmd.index("--tools")+1:], ["Read", "--allowedTools",
                                                           "Read(./ops/research/r003/evidence.md)"])
            self.assertEqual(cmd[cmd.index("--effort")+1], "high")
        self.assertEqual(opts["env"], host.env_for(self.state))
        self.assertIn(str(self.evidence), opts["stdin"].read().decode())
        row = self.saved()[-1]
        self.assertEqual(row["round_id"], ctx.round_id)
        self.assertIsNone(row["result"])
        self.attempts.append(ctx.round_id)
        for row in self.stream:
            opts["stdout"].write((json.dumps(row)+"\n").encode())
        if self.change_after:
            self.evidence.write_text("已变化")
        return self.code

    def tick(self):
        (self.state/"host.json").write_text(json.dumps(self.cfg))
        self.assertEqual(host.tick(self.state), 0)
        return json.loads((self.state/"latest.json").read_text())["queue"]

    def saved(self):
        with self.queue._connect() as db:
            return db.execute("SELECT round_id,result FROM junshi_results ORDER BY rowid").fetchall()

    def test_subscription_warning_and_progress_are_not_a_refusal(self):
        self.stream[1]["message"]["content"][0]["input"]["file_path"] = "./" + str(
            self.evidence.relative_to(self.root))
        self.stream[-1:-1] = [
            {"type":"rate_limit_event","rate_limit_info":{"status":"allowed_warning"}},
            {"type":"system","subtype":"thinking_tokens"},
        ]
        self.assertEqual(self.tick(), "done")

    def test_full_read_of_verified_input(self):
        self.stream[1]["message"]["content"][0]["input"]["allow_large"] = True
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.saved()), 1)
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(len(self.attempts), 1)

    def test_unrecognized_read_arguments_fail(self):
        import io
        from ops.dispatch.junshi import _result, ResearchDeferred
        original = self.stream[1]["message"]["content"][0]["input"]
        for changes in ({"allow_large": 1}, {"allow_large": "true"}, {"allow_large": None},
                        {"allow_large": True, "limit": 1}, {"allow_large": True, "file_path": "other"}):
            self.stream[1]["message"]["content"][0]["input"] = {**original, **changes}
            with self.subTest(changes=changes), self.assertRaises(ResearchDeferred):
                buf = io.BytesIO(b"".join((json.dumps(i) + "\n").encode() for i in self.stream))
                _result(buf, self.root, self.evidence)

    def test_rate_denied_is_not_a_successful_result(self):
        self.stream.insert(-1, {"type":"rate_limit_event","rate_limit_info":{"status":"rejected"}})
        self.assertEqual(self.tick(), "blocked")
        self.assertIsNone(self.saved()[-1]["result"])

    def test_original_entry_success_and_no_duplicate(self):
        self.assertFalse(self.queue.enqueue("research", self.key))
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        row, = self.saved()
        self.assertEqual(self.attempts, [row["round_id"]])
        self.assertEqual(json.loads(row["result"])["reply"], self.reply)
        self.assertNotIn("不得入库", row["result"] + self.board.read_text())
        self.assertNotIn("独立新假设", self.board.read_text())
        self.assertFalse(read_status(self.state)["events"])

    def test_subscription_unavailable_does_not_consume_another_event(self):
        self.authorized = False
        self.assertTrue(self.queue.enqueue("nudge", "independent"))
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(self.attempts, [])
        self.assertEqual(read_status(self.state)["events"], 1)
        self.authorized = True
        self.assertEqual(self.tick(), "done")

    def test_registered_input_and_identity_required(self):
        self.cfg.pop("junshi_research")
        self.assertEqual(self.tick(), "blocked")
        self.cfg["junshi_research"] = self.approval
        self.method = "other"
        self.assertEqual(self.tick(), "blocked")
        self.method = "claude.ai"
        self.identity = "changed"
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(self.attempts, [])

    def test_second_subscription_check_timeout_recovers_before_launch(self):
        checks = []
        def transient(cmd, **kwargs):
            if Path(cmd[0]).name == "claude":
                checks.append(True)
                if len(checks) == 2:
                    raise subprocess.TimeoutExpired(cmd, 25)
            return self.login(cmd, **kwargs)

        with patch("ops.host.subprocess.run", side_effect=transient):
            self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(checks), 2)
        self.assertFalse(self.attempts)
        preflight = self.saved()
        self.assertEqual(self.tick(), "done")
        self.assertEqual(preflight, [])
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(len(self.attempts), 1)

    def test_repeated_bad_proof_needs_valid_proof_but_no_invocation_clearance(self):
        self.approval["proof"]["overage_off"] = False
        self.assertEqual(self.tick(), "blocked")
        report = self.board.read_text()
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(self.board.read_text(), report)
        self.assertFalse(self.attempts)
        self.assertEqual(self.saved(), [])
        self.approval["proof"]["overage_off"] = True
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.attempts), 1)

    def test_prior_failure_requires_exact_recovery_before_retry(self):
        self.code = 1
        self.assertEqual(self.tick(), "blocked")
        self.code = 0
        self.approval["confirmed_no_result_for"] = "other"
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(read_status(self.state)["held"], [])
        self.approval["confirmed_no_result_for"] = self.attempts[0]
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(len(self.attempts), 2)

    def test_evidence_changed_before_or_during_request(self):
        self.evidence.write_text("已变化")
        self.assertEqual(self.tick(), "blocked")
        self.assertFalse(self.attempts)
        self.evidence.write_text("合成实验结果")
        self.assertEqual(self.saved(), [])
        self.change_after = True
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 1)
        self.assertIsNone(self.saved()[0]["result"])
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 1)

    def test_receipt_survives_interruption_before_event_completion(self):
        with patch.object(Dispatcher, "_finish", side_effect=RuntimeError("isolated")):
            with self.assertRaises(RuntimeError):
                self.tick()
        self.assertEqual(read_status(self.state)["events"], 1)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(len(self.saved()), 1)

    def test_missing_lock_stops_before_invocation(self):
        from ops.dispatch import junshi
        orig = junshi._writer
        def unlock(ctx, state, event):
            fcntl.flock(ctx.lock_fd, fcntl.LOCK_UN)
            return orig(ctx, state, event)
        with patch.object(junshi, "_writer", side_effect=unlock):
            self.assertEqual(self.tick(), "blocked")
        self.assertEqual(self.attempts, [])

    def test_wrong_source_denials_missing_read_and_bad_shape(self):
        from copy import deepcopy
        baseline = deepcopy(self.stream)
        for index, value in [(0, dict(apiKeySource="other")), (0, dict(mcp_servers=["unexpected"])),
                             (0, dict(tools=["Read","Write"])), (1, dict(message={"content":[]})),
                             (2, dict(message={"content":[]})), (3, dict(permission_denials=["denied"])),
                             (3, dict(is_error=True)), (3, dict(result="{}"))]:
            self.stream = deepcopy(baseline)
            self.stream[index].update(value)
            self.assertEqual(self.tick(), "blocked")
            self.assertIsNone(self.saved()[-1]["result"])
            self.approval["confirmed_no_result_for"] = self.attempts[-1]
        self.assertEqual(len(self.attempts), 8)

    def test_expired_proof_and_pinned_version_change_do_not_invoke(self):
        self.approval["valid_until"] = 1
        self.assertEqual(self.tick(), "blocked")
        self.approval["valid_until"] = 4102444800
        self.assertEqual(self.saved(), [])
        self.approval["proof"]["sha256"] = "f"*64
        self.assertEqual(self.tick(), "blocked")
        self.assertFalse(self.attempts)

    def test_wrong_read_location_and_unchanged_pending_never_settle(self):
        self.stream[1]["message"]["content"][0]["input"]["file_path"] = "not-approved"
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 1)
        self.assertEqual(read_status(self.state)["events"], 1)

    def test_interrupted_child_outcome_unconfirmed_is_not_retried(self):
        with patch.object(Round, "run_ai", side_effect=RuntimeError("isolated")):
            with self.assertRaises(RuntimeError):
                self.tick()
        self.assertIsNone(self.saved()[0]["result"])
        self.assertEqual(self.tick(), "blocked")
        self.assertFalse(self.attempts)
        self.assertEqual(read_status(self.state)["events"], 1)

    def online(self):
        # 先核销旧演练，同一后台再按本机已有登记受理正式研究。
        self.assertEqual(self.tick(), "done")
        self.registration = self.state / "research/r1001a/registration.md"
        self.registration.parent.mkdir(parents=True)
        self.registration.write_text("新题的合成登记")
        self.cfg["junshi_research"] = dict(enabled=True, tasks={}, overage_off=True,
            identity_sha256=self.approval["proof"]["identity_sha256"])
        self.stream[0]["tools"] = ["Read", "Bash", "Grep"]
        for i in ("again", "compute", "report"):
            command = dict(command="printf synthetic") if i == "compute" else dict(
                file_path=str(self.registration if i == "report" else self.evidence), offset=1)
            self.stream[-1:-1] = [
                dict(type="assistant", message={"content":[dict(type="tool_use", id=i,
                     name="Bash" if i == "compute" else "Read", input=command)]}),
                dict(type="user", message={"content":[dict(type="tool_result", tool_use_id=i,
                     is_error=False, content="不入库的中间结果")]})]
        self.assertEqual(self.tick(), "done")  # 登记激活原 Codex，尚无军师事件
        return self.register()

    def register(self):
        from ops.dispatch.junshi import research_key
        files = {str(self.registration.relative_to(self.state)):checksum(self.registration),
                 str(self.evidence.relative_to(self.root)):checksum(self.evidence)}
        key = research_key(files, checksum(self.root/"Dajiangjun.md"), checksum(self.root/"AGENTS.md"))
        self.cfg["junshi_research"]["tasks"][key] = dict(files=files)
        self.assertTrue(self.queue.enqueue("research", key))
        self.assertFalse(self.queue.enqueue("research", key))
        return key

    def progress(self, *, code=False, remote=False):
        """用真实核销事务产生下一轮，只有模型和外部服务用替身。"""
        def advance(ctx, cmd, *args):
            file = self.registration.with_name("notes.md")
            with file.open("a") as out:
                out.write("核对一项")
            if code:
                (self.root/"ops/new.py").write_text("flag = True")
            if remote:
                row = dict(round=ctx.round_id, target="github", action="read")
                with (self.state/"receipts.jsonl").open("a") as stream:
                    print(json.dumps(dict(row, state="intent")), file=stream)
                    print(json.dumps(dict(row, state="verified", proof="a"*64)), file=stream)
            Path(cmd[cmd.index("-o")+1]).write_text(json.dumps(
                dict(summary="本轮核对完成，继续复核", topic="none", status="continue")))
        with patch("ops.dispatch.local.invoke", side_effect=advance):
            self.assertEqual(self.tick(), "done")

    def after_receipt(self, **changes):
        first = self.online()
        self.assertEqual(self.tick(), "done")
        self.evidence.write_text("新增研究材料")
        second = self.register()
        self.assertNotEqual(first, second)
        self.progress(**changes)  # 已保存的回执先由大将军处理
        self.assertEqual(len(self.saved()), 2)
        return second

    def test_codex_quota_preserves_pending_resume_and_formal_research(self):
        from ops.dispatch import Unavailable
        from ops.dispatch.subscription import quota_signal
        self.online()
        self.assertTrue(self.queue.enqueue("resume", "interrupted"))
        with patch("ops.dispatch.local.eligible", side_effect=Unavailable("quota","quota")):
            self.assertEqual(self.tick(), "blocked")
        origin = read_status(self.state)["latest"]
        before = len(self.saved())
        with patch("ops.host.quota_signal", return_value={}), patch(
                "ops.dispatch.local.readback", side_effect=AssertionError("Codex 仍停调")):
            self.authorized = False
            self.assertEqual(self.tick(), "blocked")
            self.assertEqual(len(self.saved()), before)
            self.authorized = True
            self.assertEqual(self.tick(), "done")
            self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.saved()), before + 1)
        state = read_status(self.state)
        self.assertEqual(state["held"], ["quota"])
        self.assertEqual(state["events"], 2)
        run = dict(at=origin["finished"] + self.cfg["recheck"], account={"codex":"subscription"})
        with patch("ops.dispatch.subscription.readback", return_value=({}, {})), patch(
                "ops.dispatch.subscription.eligible", return_value=10):
            restored = quota_signal(self.state, state, self.cfg, {}, run, lambda *_:"tool")
        self.assertEqual(restored, {"quota":["subscription-restored",origin["id"]]})
        with patch("ops.host.quota_signal", return_value=restored):
            self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.saved()), before + 1)
        self.assertEqual(read_status(self.state)["events"], 0)

    def test_quota_does_not_repeat_unconfirmed_research_or_displace_risk(self):
        from ops.dispatch import Unavailable
        self.online()
        self.assertTrue(self.queue.enqueue("resume", "interrupted"))
        with patch("ops.dispatch.local.eligible", side_effect=Unavailable("quota","quota")):
            self.assertEqual(self.tick(), "blocked")
        with patch("ops.host.quota_signal", return_value={}):
            self.code = 1
            before = len(self.saved())
            self.assertEqual(self.tick(), "blocked")
            self.assertEqual(self.tick(), "blocked")
            self.assertEqual(len(self.saved()), before + 1)
            self.assertIsNone(self.saved()[-1]["result"])
            self.registration.write_text("另一新题")
            self.register()
            self.assertTrue(self.queue.enqueue("risk", "urgent"))
            self.assertEqual(self.tick(), "blocked")
            self.assertEqual(len(self.saved()), before + 1)
            self.assertEqual(read_status(self.state)["held"], ["quota"])

    def reject_quota(self, code):
        self.code = code
        self.stream.insert(-1, {"type":"rate_limit_event","rate_limit_info":{"status":"rejected"}})
        try:
            self.assertEqual(self.tick(), "blocked")
        finally:
            self.stream.pop(-2)
            self.code = 0
        row = self.saved()[-1]
        self.assertIsNone(row["result"])
        return row["round_id"]

    def test_quota_is_a_structured_event_even_with_escaped_json(self):
        from io import BytesIO
        from ops.dispatch import Unavailable
        from ops.dispatch.junshi import _check_quota
        event = br'{"type":"rate_lim\u0069t_event","rate_limit_info":{"status":"rejected"}}'
        wrapped = b'{"type":"user","item":' + event + b'}'
        duplicate = event[:-1] + b',"type":"rate_limit_event"}'
        other = b'\n'.join((b'{', wrapped, duplicate, event.replace(b'rejected', b'allowed_warning')))
        _check_quota(BytesIO(other))
        with self.assertRaises(Unavailable) as caught:
            _check_quota(BytesIO(other + b'\n' + event))
        self.assertEqual((caught.exception.reason, caught.exception.signal), ("quota", "claude_quota"))

    def test_new_refusal_cannot_reuse_old_quota_confirmation(self):
        self.online()
        first = self.reject_quota(1)
        self.assertEqual(self.tick(), "done")  # 核查上一题，结果仍未明
        self.evidence.write_text("第二份登记")
        self.register()
        self.cfg["junshi_research"]["confirmed_quota_restored_for"] = first
        second = self.reject_quota(1)
        self.assertNotEqual(first, second)
        self.assertEqual(self.tick(), "done")
        self.evidence.write_text("第三份登记")
        self.register()
        before = len(self.attempts)
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(read_status(self.state)["claude_quota_origin"], second)
        self.assertEqual(len(self.attempts), before)

    def test_new_research_waits_for_matching_quota_restoration_during_codex_hold(self):
        from ops.dispatch import Unavailable
        self.online()
        self.assertTrue(self.queue.enqueue("resume", "interrupted"))
        with patch("ops.dispatch.local.eligible", side_effect=Unavailable("quota","quota")):
            self.assertEqual(self.tick(), "blocked")
        codex = read_status(self.state)["quota_origin"]
        with patch("ops.host.quota_signal", return_value={}):
            failed = self.reject_quota(1)
            self.evidence.write_text("第二份登记")
            second = self.register()
            count = len(self.attempts)
            self.assertEqual(self.tick(), "blocked")
            self.assertEqual(len(self.attempts), count)
            status = read_status(self.state)
            self.assertEqual(status["quota_origin"], codex)
            self.assertEqual(status["claude_quota_origin"], failed)
            self.assertCountEqual(status["held"], ["quota", "claude_quota"])
            self.assertIn("军师额度", self.board.read_text())
            approval = self.cfg["junshi_research"]
            approval["confirmed_quota_restored_for"] = codex["id"]
            self.assertEqual(self.tick(), "blocked")
            approval["confirmed_quota_restored_for"] = failed
            self.identity = "other"
            self.assertEqual(self.tick(), "blocked")
            self.assertEqual(read_status(self.state)["claude_quota_origin"], failed)
            self.identity = "synthetic"
            self.assertEqual(self.tick(), "done")
            self.assertEqual(read_status(self.state)["held"], ["quota"])
            self.assertEqual(read_status(self.state)["quota_origin"], codex)
            self.assertEqual(json.loads(self.saved()[-1]["result"])["key"], second)
            self.assertEqual(self.tick(), "blocked")
            self.assertEqual(len(self.attempts), count + 1)

    def test_codex_continues_without_retrying_rate_rejected_research(self):
        first = self.online()
        failed = self.reject_quota(0)
        before = len(self.attempts)
        self.assertTrue(self.queue.enqueue("risk", "urgent"))
        prompt = []
        def independent(ctx, cmd, text, *args):
            prompt.append(text)
            Path(cmd[cmd.index("-o")+1]).write_text(json.dumps(
                dict(summary="独立事项已办", topic="none", status="done")))
        with patch("ops.dispatch.local.invoke", side_effect=independent):
            self.assertEqual(self.tick(), "done")
        approval = self.cfg["junshi_research"]
        approval["tasks"][first]["confirmed_no_result_for"] = failed
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), before)
        self.assertIn("停止调用军师，不合并", prompt[0])
        self.assertIn(failed, prompt[0])
        self.assertNotIn("调用本机 junshi 独立研究", prompt[0])
        self.assertNotIn("按受审提交及双来源检查合并", prompt[0])
        approval["confirmed_quota_restored_for"] = failed
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.attempts), before + 1)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")

    def test_codex_quota_recovery_does_not_restore_claude_or_replay_unclear_task(self):
        from ops.dispatch import Unavailable
        self.online()
        self.assertTrue(self.queue.enqueue("resume", "interrupted"))
        with patch("ops.dispatch.local.eligible", side_effect=Unavailable("quota","quota")):
            self.assertEqual(self.tick(), "blocked")
        codex = read_status(self.state)["quota_origin"]["id"]
        with patch("ops.host.quota_signal", return_value={}):
            failed = self.reject_quota(1)
        self.evidence.write_text("第二份登记")
        second = self.register()
        count = len(self.attempts)
        with patch("ops.host.quota_signal", return_value={"quota":["subscription-restored",codex]}):
            self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(read_status(self.state)["held"], ["claude_quota"])
        self.cfg["junshi_research"]["confirmed_quota_restored_for"] = failed
        self.assertEqual(self.tick(), "done")
        self.assertEqual(json.loads(self.saved()[-1]["result"])["key"], second)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), count + 1)
        self.assertIsNone(self.saved()[-2]["result"])

    def test_quota_hold_preserves_reuse_and_ignores_quoted_rejections(self):
        first = self.online()
        self.stream[2]["message"]["content"][0]["content"] = json.dumps(
            dict(type="rate_limit_event", rate_limit_info=dict(status="rejected")))
        with patch.object(Dispatcher, "_finish", side_effect=RuntimeError("isolated")):
            with self.assertRaises(RuntimeError):
                self.tick()
        self.assertEqual(read_status(self.state)["held"], [])
        self.evidence.write_text("第二份登记")
        self.register()
        failed = self.reject_quota(1)
        before = len(self.attempts)
        self.assertEqual(self.tick(), "done")  # 大将军核对未明调用
        self.assertEqual(self.tick(), "done")  # 已保存答复沿原事件核销
        self.assertEqual(len(self.attempts), before)
        self.assertEqual(json.loads(self.saved()[-2]["result"])["key"], first)
        self.assertEqual(self.tick(), "done")  # 大将军核对已存回执
        self.evidence.write_text("第三份登记")
        self.register()
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), before)
        self.assertEqual(read_status(self.state)["claude_quota_origin"], failed)

    def test_research_uses_original_progress_key(self):
        from ops.dispatch.local import change_id
        self.after_receipt()
        key = "checkpoint-" + change_id(self.root, state=self.state)
        self.assertFalse(self.queue.enqueue("resume", key))
        self.assertEqual(read_status(self.state)["events"], 2)

    def test_absent_stays_visible_alongside_research_continuation(self):
        from ops.dispatch import Receipt
        self.after_receipt()
        with self.queue._connect() as db, db:
            db.execute("INSERT INTO actions(origin,target,key,created,updated) "
                       "SELECT id,'github','example',0,0 FROM rounds WHERE state='done' "
                       "ORDER BY started LIMIT 1")
        with patch("ops.host.reconcile", return_value=Receipt("absent", "verified")) as check:
            self.progress()
        check.assert_called_once()
        with self.queue._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM events "
                                        "WHERE key GLOB 'absent-*' AND done_by IS NOT NULL").fetchone()[0], 1)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.saved()), 2)

    def test_project_progress_does_not_yield(self):
        second = self.after_receipt(code=True)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.saved()), 2)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(json.loads(self.saved()[-1]["result"])["key"], second)

    def test_remote_progress_does_not_yield(self):
        self.after_receipt(remote=True)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.saved()), 2)

    def test_urgent_continuations_keep_priority(self):
        self.online()
        for kind in ("risk", "commit", "review", "interrupt", "due", "nudge"):
            with self.subTest(kind=kind):
                if kind == "due":
                    with self.queue._connect() as db, db:
                        db.execute("INSERT INTO waits VALUES('r1001a',0,30,1,'',NULL)")
                elif kind == "commit":
                    self.assertTrue(Dispatcher(self.state, root=self.root, trusted_ids=[1]).commit(1, "a"*40))
                else:
                    self.assertTrue(self.queue.enqueue(kind, "urgent"))
                self.progress()
                self.assertEqual(len(self.saved()), 1)
                self.progress()
                self.assertEqual(self.tick(), "done")
                self.assertEqual(len(self.saved()), 1)

    def test_research_wake_can_pass_priority_through_two_continuations(self):
        self.online()
        new = self.registration.parent.with_name("r1002")
        new.mkdir()
        (new/"registration.md").write_text("另一题")
        self.authorized = False
        self.progress()
        self.progress()
        self.authorized = True
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.saved()), 2)

    def test_mixed_research_progress_does_not_yield(self):
        self.online()
        new = self.registration.parent.with_name("r1002")
        new.mkdir()
        (new/"registration.md").write_text("另一题")
        self.queue.enqueue("risk", "urgent")
        self.progress()
        self.progress()
        self.assertEqual(len(self.saved()), 1)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.saved()), 1)

    def test_interrupted_research_checkpoint_goes_first(self):
        self.after_receipt()
        self.authorized = False
        with patch("ops.dispatch.local.invoke", side_effect=RuntimeError("isolated")):
            with self.assertRaises(RuntimeError):
                self.tick()
        self.authorized = True
        self.progress()
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.saved()), 2)

    def test_legacy_or_unproven_checkpoint_has_priority(self):
        self.online()
        for key in ("checkpoint-old", "research-checkpoint-new", "junshi.v2.unknown"):
            with self.subTest(key=key):
                self.queue.enqueue("resume", key)
                self.progress()
                self.assertEqual(self.tick(), "done")
                self.assertEqual(len(self.saved()), 1)

    def test_older_research_gets_one_turn_before_routine_continuation(self):
        key = self.after_receipt()
        self.assertEqual(self.tick(), "done")
        self.assertEqual(json.loads(self.saved()[-1]["result"])["key"], key)
        self.assertEqual(read_status(self.state)["events"], 2)  # 原续做和新研究回执
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(len(self.attempts), 3)  # 旧演练和两份不同登记各一次

    def test_pending_review_still_precedes_older_research(self):
        key = self.online()
        self.assertTrue(self.queue.enqueue("resume", "checkpoint-next"))
        self.assertTrue(self.queue.enqueue("review", "pending"))
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.saved()), 1)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(json.loads(self.saved()[-1]["result"])["key"], key)

    def test_research_before_new_registration_and_later_checkpoint(self):
        key = self.after_receipt()
        new = self.registration.parent.with_name("r1002")
        new.mkdir()
        (new / "registration.md").write_text("另一题")
        self.assertEqual(self.tick(), "done")
        self.assertEqual(json.loads(self.saved()[-1]["result"])["key"], key)
        self.assertEqual(read_status(self.state)["events"], 3)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(len(self.attempts), 3)

    def test_research_preflight_does_not_block_continuation_twice(self):
        key = self.after_receipt()
        self.identity = "changed"
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.saved()), 2)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(read_status(self.state)["events"], 1)
        self.identity = "synthetic"
        self.assertEqual(self.tick(), "done")
        self.assertEqual(json.loads(self.saved()[-1]["result"])["key"], key)
        self.assertEqual(len(self.attempts), 3)

    def test_legacy_rehearsal_does_not_precede_checkpoint(self):
        self.queue.enqueue("resume", "checkpoint-next")
        self.assertEqual(self.tick(), "done")
        self.assertFalse(self.attempts)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(len(self.attempts), 1)

    def test_priority_respects_earlier_and_nonroutine_work(self):
        from ops.dispatch import Event
        research = Event(20, "research", self.online())
        q = host._HostDispatcher(self.state, root=self.root)
        q.research = self.cfg["junshi_research"]
        signals = dict(codex="subscription", claude="subscription", r1001a={})
        later = Event(30, "wake", "r1001a.later")
        with q._connect() as db:
            for kind, key in (("risk", "notice"), ("commit", "review"), ("nudge", "manual"),
                              ("interrupt", "previous"), ("due", "r1001a.due"),
                              ("wake", "r002.old"), ("resume", "verify-junshi-old"),
                              ("resume", research.key)):
                with self.subTest(kind=kind, key=key):
                    urgent = Event(40, kind, key)
                    self.assertEqual(q._batch(db, (research, later, urgent), signals), (later, urgent))
            earlier = Event(10, "wake", "r1001a.earlier")
            self.assertEqual(q._batch(db, (earlier, research, later), signals), (earlier, later))
            unavailable = dict(signals, claude="signed-out")
            self.assertEqual(q._batch(db, (research, later), unavailable), (later,))

    def test_native_research_answer(self):
        self.online()
        self.stream[-1].update(result="研究答复已结构化", structured_output=self.reply)
        self.assertEqual(self.tick(), "done")
        value = json.loads(self.saved()[-1]["result"])
        self.assertEqual(value["reply"], self.reply)
        self.assertEqual(len(value["reads"]), 3)
        self.assertEqual(len(self.attempts), 2)

    def test_incomplete_native_answer_cannot_use_text_fallback(self):
        self.online()
        self.stream[-1].update(structured_output={"baseline": "只有基线"})
        self.assertEqual(self.tick(), "blocked")
        self.assertIsNone(self.saved()[-1]["result"])

    def test_online_revision_and_receipt_resume(self):
        first = self.online()
        self.assertEqual(self.tick(), "done")
        result = json.loads(self.saved()[-1]["result"])
        self.assertEqual(result["key"], first)
        self.assertEqual(result["tools"], ["Read","Read","Bash","Read"])
        self.assertEqual(len(result["reads"]), 3)
        self.assertNotIn("不入库的中间结果", str(result))
        self.assertEqual(self.tick(), "done")  # 既有 resume 接续
        self.assertEqual(self.tick(), "idle")
        self.evidence.write_text("修订材料")
        second = self.register()
        self.assertNotEqual(first, second)
        with patch.object(Dispatcher, "_finish", side_effect=RuntimeError("isolated")):
            with self.assertRaises(RuntimeError):
                self.tick()
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(len(self.attempts), 3)

    def test_online_valid_answer_after_intermediate_failure(self):
        self.online()
        self.stream[4]["message"]["content"][0]["is_error"] = True
        self.stream[2:2] = [
            dict(type="system", subtype="compact_boundary"),
            dict(type="user", message={"content":[dict(type="text", text="继续")]}),
        ]
        self.stream[-1]["result"] = json.dumps(dict(self.reply,
            baseline="见 research/r1001a/registration.md", refutation="扣费净收益<0 或回撤>基线"))
        self.assertEqual(self.tick(), "done")
        result = json.loads(self.saved()[-1]["result"])
        self.assertIn("<0", result["reply"]["refutation"])
        self.assertEqual(result["failed_tools"], ["Read"])
        self.assertEqual(len(result["reads"]), 2)
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")

    def test_online_related_read_is_not_registered_evidence(self):
        self.online()
        self.stream[1]["message"]["content"][0]["input"]["file_path"] = str(self.registration.with_name("calc.py"))
        self.assertEqual(self.tick(), "done")
        result = json.loads(self.saved()[-1]["result"])
        self.assertEqual(result["other_reads"], 1)
        self.assertEqual(len(result["reads"]), 2)
        self.assertNotIn("calc.py", str(result))

    def test_online_preflight_unconfirmed_and_independent_progress(self):
        old = self.online()
        self.identity = "changed"
        self.assertEqual(self.tick(), "blocked")
        self.identity = "synthetic"
        self.code = 1
        self.assertEqual(self.tick(), "blocked")
        self.code = 0
        self.assertEqual(self.tick(), "done")  # 仅大将军核对本轮未决调用
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 2)
        self.evidence.write_text("新证据")
        self.code = 0
        key = self.register()
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 3)
        self.assertIsNone(self.saved()[1]["result"])
        self.assertEqual(json.loads(self.saved()[-1]["result"])["key"], key)
        self.assertFalse(self.queue.enqueue("research", old))

    def test_online_changed_material_is_not_sent_or_replayed(self):
        self.online()
        self.evidence.write_text("被改动")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 1)
        self.register()
        self.change_after = True
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 2)
        self.assertIsNone(self.saved()[-1]["result"])
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 2)

    def test_online_public_source_and_resumed_stream(self):
        self.online()
        cfg = self.cfg["junshi_research"]
        cfg["proof"] = dict(overage_off=False)
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 1)
        cfg["proof"]["overage_off"] = True
        self.stream += [self.stream[0], dict(self.stream[-1], result=json.dumps(dict(self.reply,
            baseline="公开说明 https://www.binance.com/", sample="token: TONUSDT 之外的新合约")))]
        self.assertEqual(self.tick(), "done")
        result = json.loads(self.saved()[-1]["result"])
        self.assertIn("https://", result["reply"]["baseline"])
        self.assertNotIn("https://", self.board.read_text())

    def test_online_untrusted_or_undeclared_input_and_denial(self):
        self.online()
        target = self.evidence.with_name("alias.md")
        self.evidence.rename(target)
        self.evidence.symlink_to(target)
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.attempts), 1)
        self.evidence.unlink()
        target.rename(self.evidence)
        self.stream[-1]["permission_denials"] = [{"tool_name":"Bash"}]
        self.assertEqual(self.tick(), "done")
        self.assertTrue(json.loads(self.saved()[-1]["result"])["restricted"])
        self.assertEqual(self.tick(), "done")
        self.assertEqual(self.tick(), "idle")
        self.assertEqual(len(self.attempts), 2)
