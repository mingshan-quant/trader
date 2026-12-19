"""只检验本机合成输入。任何结果都不能代替远端检查、独立审查和规则集验收。"""
from copy import deepcopy
from contextlib import nullcontext
from dataclasses import replace
import hashlib
import json
import sqlite3
from types import SimpleNamespace
import unittest

from ops.dispatch import Dispatcher
from ops.review.gate import (
    ACTIONS, CHECKOUT_STEP, CI, REVIEW, REPO, REPO_ID, TEST_STEP, WORKFLOW,
    App, Basis, Readback, Registry, Review, ci_receipt, evaluate, prepare, review_state,
)


HEAD, MAIN, OTHER = "a" * 40, "b" * 40, "c" * 40
WRITER = App(21, 22, 23)
REVIEWER = App(31, 32, 33)
REG = Registry(11, WRITER, REVIEWER)
GOOD = {"status": "completed", "conclusion": "success"}
SUMMARY = dict(sha=HEAD, tests=4, failures=0, errors=0, skipped=0)
JOB = dict(run_id=51, run_attempt=1, check_run_id=41)


def capture(start=10):
    return Readback(start, start+5, tuple((name, f"{name}-{start}") for name in (
        "pr", "main", "rules", "comparison", "checks", "run", "job", "result")))


def reread(data):
    return dict(deepcopy(data), readback=capture(20))


def evidence(head=HEAD, main=MAIN, attempt=1, revision=1):
    basis = Basis.digest(head, b"evidence", b"standard", revision=revision)
    return dict(
        readback=capture(),
        repository=REPO, repository_id=REPO_ID, writer=WRITER, main=main,
        pr=dict(number=2, state="open", base="main", head=head, mergeable=True,
                base_repository_id=REPO_ID, head_repository_id=REPO_ID,
                draft=False, author_id=WRITER.bot_id),
        comparison=dict(base=main, head=head, merge_base=main),
        rules=dict(branch="main", active=True, pull_request=True, strict=True,
                   deny_force_push=True, deny_delete=True, bypass_actors=[],
                   sources={CI: ACTIONS, REVIEW: REVIEWER.app_id}),
        basis=basis,
        review=Review(REVIEWER, basis, head, 42, True, json.dumps(dict(commit=head, passed=True))),
        checks_complete=True,
        checks=[
            dict(id=41, name=CI, head_sha=head, app=dict(id=ACTIONS),
                 check_suite=dict(id=61), **GOOD),
            dict(id=42, name=REVIEW, head_sha=head, app=dict(id=REVIEWER.app_id), **GOOD),
        ],
        run=dict(id=51, run_attempt=attempt, event="pull_request", path=WORKFLOW,
                 actor_id=WRITER.bot_id, triggering_actor_id=WRITER.bot_id,
                 repository_id=REPO_ID, pr_number=2, head_sha=head, check_suite_id=61, **GOOD),
        job=dict(name=CI, head_sha=head, run_id=51, run_attempt=attempt, check_run_id=41,
                 steps=[dict(name=CHECKOUT_STEP, **GOOD), dict(name=TEST_STEP, **GOOD)], **GOOD),
        result=ci_receipt(json.dumps(dict(SUMMARY, sha=head)), run_id=51,
                          run_attempt=attempt, check_run_id=41))


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE review_inputs(sha TEXT PRIMARY KEY,inputs TEXT,revision INTEGER)")
        self.register(evidence()["basis"])

    def register(self, basis):
        inputs = hashlib.sha256((basis.evidence + basis.standard).encode()).hexdigest()
        self.db.execute("INSERT OR REPLACE INTO review_inputs VALUES(?,?,?)",
                        (basis.commit, inputs, basis.revision))

    def draft(self, data, read_again):
        return prepare(REG, data, read_again, registrations=self.db)

    def denied(self, data):
        self.assertFalse(evaluate(REG, data).eligible)
        self.assertIsNone(self.draft(data, lambda: self.fail("拒绝后不应调用读回")))

    def test_success_and_document_only_still_require_tests(self):
        for docs_only in (False, True):
            data = evidence()
            data["docs_only"] = docs_only
            draft = self.draft(data, lambda: reread(data))
            self.assertEqual(draft.number, 2)
            self.assertEqual(draft.body, {"sha": HEAD})
            self.assertEqual(draft.review_event, data["basis"].event_key)
            self.assertEqual(draft.reads, (capture(), capture(20)))
            self.assertFalse(draft.writer_rerun)
            del data["job"]["steps"][-1]
            self.denied(data)

    def test_every_unfinished_or_non_success_result_is_rejected(self):
        for conclusion in ("failure", "skipped", "neutral", "cancelled", "timed_out",
                           "stale", "action_required", "startup_failure", None, ""):
            for target in ("ci", "review", "run", "job", "step"):
                with self.subTest(target=target, conclusion=conclusion):
                    data = evidence()
                    item = {"ci": data["checks"][0], "review": data["checks"][1],
                            "run": data["run"], "job": data["job"],
                            "step": data["job"]["steps"][-1]}[target]
                    item["conclusion"] = conclusion
                    self.denied(data)
        for status in ("queued", "waiting", "in_progress", "requested", "pending", None):
            data = evidence()
            data["checks"][0]["status"] = status
            self.denied(data)

    def test_conditional_skip_upstream_failure_or_test_step_renamed(self):
        for update in (dict(conclusion="skipped"), dict(status="in_progress"), dict(name="other")):
            data = evidence()
            data["job"]["steps"][-1].update(update)
            self.denied(data)
        data = evidence()
        data["job"]["steps"][0]["conclusion"] = "failure"
        data["job"]["steps"][1]["conclusion"] = "skipped"
        self.denied(data)
        data = evidence()
        data["job"]["steps"].append(dict(name=TEST_STEP, **GOOD))
        self.denied(data)
        data = evidence()
        data["job"]["steps"].reverse()
        self.denied(data)
        data = evidence()
        del data["job"]["steps"][0]
        self.denied(data)

    def test_wrong_source_missing_or_ambiguous_check(self):
        for index in (0, 1):
            for update in (dict(app=dict(id=999)), dict(head_sha=OTHER), dict(name="renamed"),
                           dict(id=99), dict(app=dict(id=True))):
                data = evidence()
                data["checks"][index].update(update)
                self.denied(data)
            data = evidence()
            del data["checks"][index]
            self.denied(data)
            data = evidence()
            data["checks"].append(dict(data["checks"][index], id=99))
            self.denied(data)
        self.denied(dict(evidence(), checks_complete=False))

    def test_workflow_job_and_check_must_belong_to_same_run(self):
        for key, changes in (
                ("run", dict(event="push", head_sha=OTHER, check_suite_id=62, repository_id=1,
                             path=".github/workflows/other.yml", pr_number=3, actor_id=999)),
                ("job", dict(head_sha=OTHER, name="other", check_run_id=42,
                             run_id=52, run_attempt=2)),
                ("result", dict(sha=OTHER, run_id=52, run_attempt=2, check_run_id=42,
                                tests=0, skipped=1, errors=1, failures=1))):
            for field, value in changes.items():
                with self.subTest(key=key, field=field):
                    data = evidence()
                    data[key][field] = value
                    self.denied(data)

    def test_rerun_requires_matching_attempt_and_registered_actor(self):
        data = evidence(attempt=2)
        self.assertTrue(evaluate(REG, data).eligible)
        data["result"]["run_attempt"] = 1
        self.denied(data)
        data = evidence(attempt=2)
        data["run"]["triggering_actor_id"] = 999
        self.denied(data)

    def test_only_writer_bot_rerun_counts_for_acceptance(self):
        data = evidence(attempt=2)
        for actor in (WRITER.bot_id, REVIEWER.bot_id, REG.owner_id):
            data["run"]["triggering_actor_id"] = actor
            draft = self.draft(data, lambda: reread(data))
            self.assertEqual(draft.writer_rerun, actor == WRITER.bot_id)
        changed = reread(data)
        changed["run"]["triggering_actor_id"] = WRITER.bot_id
        self.assertIsNone(self.draft(data, lambda: changed))

    def test_review_failure_differs_from_no_verdict(self):
        data = evidence()
        old = data["review"]
        rejected = replace(old, report=json.dumps({"commit": HEAD, "passed": False}))
        self.assertEqual(review_state(REG, data["basis"], rejected), "failure")
        self.denied(dict(data, review=rejected))
        invalid = [None, replace(old, invocation_ok=False), replace(old, checkout=OTHER),
                   replace(old, app=WRITER), replace(old, check_id=None)]
        invalid += [replace(old, report=report) for report in (
            "", None, "not json", "[]", "true", '{"passed":true}',
            json.dumps({"commit": HEAD, "passed": 1}),
            json.dumps({"commit": OTHER, "passed": True}),
            '{"commit":"' + HEAD + '","passed":false,"passed":true}')]
        for review in invalid:
            self.assertEqual(review_state(REG, data["basis"], review), "pending")
            self.denied(dict(data, review=review))

    def test_unchanged_head_is_insufficient_if_evidence_or_standard_changed(self):
        data = evidence()
        for basis in (Basis.digest(HEAD, b"changed", b"standard", revision=2),
                      Basis.digest(HEAD, b"evidence", b"changed", revision=2),
                      Basis.digest(OTHER, b"evidence", b"standard", revision=1)):
            self.assertEqual(review_state(REG, basis, data["review"]), "stale")
            self.denied(dict(data, basis=basis))
        moved = evidence(head=OTHER)
        moved["review"] = data["review"]
        self.assertEqual(evaluate(REG, moved).review, "stale")
        self.denied(moved)

    def test_restored_inputs_do_not_restore_discarded_review(self):
        original = evidence()
        changed = Basis.digest(HEAD, b"revised", b"standard", revision=2)
        restored = evidence(revision=3)
        recorded = []
        # 仅复用登记函数。内存库以外没有轮次、工作进程或真实派工。
        sink = SimpleNamespace(
            trusted_ids={WRITER.bot_id}, _connect=lambda: nullcontext(self.db),
            _put=lambda db, kind, key: recorded.append((kind, key)) or True,
        )
        def update(current):
            return Dispatcher.commit(sink, WRITER.bot_id, HEAD, evidence=current.evidence,
                                     criteria=current.standard)

        def altered_then_restored():
            update(changed)
            update(restored["basis"])
            return reread(original)
        self.assertFalse(update(original["basis"]))
        self.assertIsNone(self.draft(original, altered_then_restored))
        self.assertEqual(recorded, [("commit",changed.event_key), ("commit",restored["basis"].event_key)])
        self.assertIsNone(self.draft(original, lambda: reread(original)))
        self.assertEqual(review_state(REG, restored["basis"], original["review"]), "stale")
        self.denied(dict(restored, review=original["review"]))
        self.assertIsNotNone(self.draft(restored, lambda: reread(restored)))

    def test_unknown_or_stale_registration_denies_draft(self):
        data = evidence()
        self.assertIsNone(prepare(REG, data, lambda: reread(data)))
        self.db.execute("BEGIN")
        self.assertIsNone(self.draft(data, lambda: reread(data)))
        self.db.rollback()
        self.db.execute("UPDATE review_inputs SET inputs='changed'")
        self.assertIsNone(self.draft(data, lambda: reread(data)))
        self.db.execute("DELETE FROM review_inputs")
        self.assertIsNone(self.draft(data, lambda: reread(data)))
        for value in (True, 0, -1, "1", 1.2):
            with self.assertRaises(ValueError):
                Basis.digest(HEAD, b"evidence", b"standard", revision=value)

    def test_no_direct_push_or_outdated_base_or_weakened_rules(self):
        data = evidence()
        del data["pr"]
        self.denied(data)
        for key, changes in (
                ("pr", dict(base="other", draft=True, mergeable=None, state="closed",
                            base_repository_id=1, head_repository_id=2, author_id=999)),
                ("rules", dict(branch="other", active=False, strict=False, pull_request=False,
                               deny_force_push=False, deny_delete=False, bypass_actors=[1],
                               sources={CI: 44, REVIEW: REVIEWER.app_id})),
                ("comparison", dict(base=OTHER, merge_base=OTHER, head=OTHER))):
            for field, value in changes.items():
                data = evidence()
                data[key][field] = value
                self.denied(data)
        self.denied(dict(evidence(), main=OTHER))
        self.denied(dict(evidence(), repository_id=1))
        self.denied(dict(evidence(), repository="other/trader"))

    def test_identity_uses_app_installation_and_bot_ids(self):
        for field in ("app_id", "installation_id", "bot_id"):
            data = evidence()
            self.denied(dict(data, writer=replace(WRITER, **{field: 991})))
            changed = replace(REVIEWER, **{field: 991})
            self.denied(dict(data, review=replace(data["review"], app=changed)))
        with self.assertRaises(ValueError):
            Registry(11, WRITER, WRITER)
        self.assertTrue(REG.accepts(REG.owner_id))
        self.assertTrue(REG.accepts(REVIEWER.bot_id))
        self.assertFalse(REG.accepts("junshi"))
        self.assertFalse(REG.accepts(True))

    def test_reread_catches_changed_head_main_or_run_even_if_both_individually_eligible(self):
        initial = evidence()
        for changed in (evidence(head=OTHER), evidence(main=OTHER), evidence(attempt=2)):
            self.assertTrue(evaluate(REG, changed).eligible)
            self.assertIsNone(self.draft(initial, lambda: reread(changed)))

        def failed_readback():
            raise TimeoutError

        self.assertIsNone(self.draft(initial, failed_readback))
        self.assertIsNone(self.draft(initial, lambda: {}))

    def test_reread_requires_distinct_complete_response_ids_after_first(self):
        data = evidence()
        self.assertIsNone(self.draft(data, lambda: data))
        self.assertIsNone(self.draft(data, lambda: deepcopy(data)))
        later = capture(20)
        for bad in (None, capture(13), replace(later, finished_ns=19),
                    replace(later, requests=later.requests[:-1]),
                    replace(later, requests=later.requests+(("checks","checks-10"),)),
                    replace(later, requests=later.requests+(("checks",""),))):
            self.assertIsNone(self.draft(data, lambda: dict(deepcopy(data),readback=bad)))
        def mutate():
            data["readback"] = later
            return data
        self.assertIsNone(self.draft(data,mutate))

    def test_result_parser_rejects_extra_fields_text_and_ambiguous_values(self):
        good = json.dumps(SUMMARY)
        self.assertEqual(ci_receipt(good + "\n", **JOB)["tests"], 4)
        for line in (good + "\n" + good, "text " + good, json.dumps(dict(SUMMARY, more=1)),
                     good[:-1] + ',"skipped":0}', json.dumps(dict(SUMMARY, tests=True)),
                     json.dumps(dict(SUMMARY, failures=False)), json.dumps(dict(SUMMARY, tests=0))):
            with self.assertRaises(ValueError):
                ci_receipt(line, **JOB)
