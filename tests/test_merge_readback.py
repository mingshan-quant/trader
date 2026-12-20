"""只使用合成 HTTP 响应。原 reconcile、回执目录和看板均在临时环境中演练。"""

from contextlib import chdir, closing
from copy import deepcopy
from dataclasses import asdict, replace
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from ops import host
from ops.dispatch import Action, Dispatcher, Receipt, Round, _pending, _receipt, read_status
from ops.dispatch.github_merge import merge_key
from ops.dispatch.receipts import Readback, _index, reconcile

BASE, HEAD, LANDED, NEXT = (c * 40 for c in "abcd")
PATH = "/repos/mingshan-quant/trader"
REPO = {"id": 1500510868, "full_name": "mingshan-quant/trader"}


def commit(sha, *parents):
    return {"sha": sha, "parents": [{"sha": p} for p in parents]}


def opened():
    return {"user": {"id": 371044700, "type": "Bot"}, "number": 17, "state": "open", "merged": False, "merged_at": None,
            "merged_by": None, "head": {"repo": REPO.copy(), "sha": HEAD},
            "base": {"repo": REPO.copy(), "sha": BASE, "ref": "main"}}


class MergeReadback(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root, self.directory = work / "project", work / "state" / "readbacks"
        self.root.mkdir()
        self.directory.parent.mkdir(mode=0o700)
        key = merge_key(opened(), number=17, base=BASE, head=HEAD)
        self.action = Action(9, "origin", "github", key, "")
        self.file = self.directory / (_index(self.action) + ".json")
        self.pr = dict(opened(), state="closed", merged=True, merged_at="2026-01-01T00:00:00Z",
                       merged_by={"id": 371044700, "type": "Bot"}, merge_commit_sha=LANDED,
                       body="外来正文不得进入看板")
        self.ref = {"ref": "refs/heads/main", "object": {"type": "commit", "sha": LANDED}}
        self.snapshot = [self.pr, commit(LANDED, BASE, HEAD), self.ref]
        self.calls = []
        self.responses = []
        self.headers = {"X-RateLimit-Remaining": "45", "X-RateLimit-Reset": "50000"}
        self.status = 200
        self.clock = self.enterContext(patch("ops.dispatch.github_merge.time.time", return_value=10000))
        self.enterContext(patch("ops.dispatch.github_merge.HTTPSConnection", self.connect))

    def connect(self, host, timeout):
        self.assertEqual(host, "api.github.com")
        self.assertGreater(timeout, 0)
        return self

    def request(self, method, path, headers):
        self.assertEqual(method, "GET")
        self.assertEqual(set(headers), {"Accept", "User-Agent", "Cache-Control"})
        self.calls.append(path)

    def getresponse(self):
        return self

    def getheader(self, key, default=None):
        fallback = "request-" + str(len(self.calls)) if key == "X-GitHub-Request-Id" else default
        return self.headers.get(key, fallback)

    def read(self, size):
        self.assertLessEqual(size, 524289)
        payload = self.responses.pop(0)
        if isinstance(payload, Exception):
            raise payload
        if isinstance(payload, bytes):
            return payload
        return json.dumps(payload).encode()

    def close(self):
        pass

    def check(self, action=None):
        return reconcile(action or self.action, directory=self.directory, root=self.root)

    def project(self, **changes):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        record = Readback(9, "origin", "github", self.action.key, "applied", LANDED, True)
        self.file.write_text(json.dumps(asdict(replace(record, **changes))))
        self.file.chmod(0o600)


    def online_stop(self):
        import shutil
        import signal
        from ops.dispatch.local import local_worker
        self.addCleanup(os.umask, os.umask(0o077))
        self.state = self.directory.parent
        self.journal = self.state / "receipts.jsonl"
        for name in ("Dajiangjun.md", "AGENTS.md"):
            shutil.copyfile(Path(__file__).resolve().parents[1] / name, self.root / name)
        (self.root / "明山看板.md").write_text("临时进度")
        for name in ("goal.md", "acceptance.md"):
            (self.state / name).write_text("临时目标")
        (self.state / "probe.json").write_text(json.dumps(dict(uid=os.getuid(), code=0, wrote=True)))
        reg = self.enterContext(patch("ops.dispatch.local.Registry")).return_value
        reg.current.return_value.sha256 = "sample"
        reg.resolve.return_value = "/no-executable"
        self.enterContext(patch("ops.dispatch.local.readback", return_value=({}, {})))
        self.enterContext(patch("ops.dispatch.local.eligible", return_value=0))
        cfg = dict(verified_codex="sample", auto_topup_off=True, warn_at=90,
                   recheck=30, observed_round_seconds=1)
        run = dict(uid=os.getuid(), account={"codex":"subscription"})
        self.q = Dispatcher(self.state, root=self.root, clock=lambda: 10000)
        self.q.enqueue("review", "process")
        self.sends = []

        def stop(argv, **opts):
            self.prompt = opts["stdin"].read().decode()
            rid = read_status(self.state)["latest"]["id"]
            key = self.action.key
            data = dict(round=rid, action=key, key=key, at=10000, observed=opened(),
                        review=HEAD+"."+"e"*64+".1")
            raw = json.dumps(data).encode()
            digest = hashlib.sha256(raw).hexdigest()
            self.pre = self.state / "online" / rid / digest / "pre-merge.json"
            self.pre.parent.mkdir(parents=True)
            self.pre.write_bytes(raw)
            self.entry = dict(round=rid, action=key, at=10000, target="github",
                              state="intent", pre_sha256=digest)
            self.journal.write_text(json.dumps(self.entry) + "\n")
            self.sends.append(key)
            return -signal.SIGTERM

        with patch("ops.dispatch.Round.run_ai", side_effect=stop):
            self.assertEqual(self.q.tick(local_worker(self.state, self.root, {}, cfg, run)), "blocked")
        status = read_status(self.state)
        self.assertEqual((status["events"], status["outstanding"], status["held"]), (1, 1, []))

    def test_online_resume_after_merge(self):
        from ops.dispatch import Outcome
        self.online_stop()
        self.responses = self.snapshot * 2
        self.assertEqual(self.q.tick(), "ready")
        self.assertEqual(len(self.calls), 6)
        self.assertIn("pre_sha256", self.prompt)
        self.assertEqual(read_status(self.state)["outstanding"], 0)
        last = json.loads(self.journal.read_text().splitlines()[-1])
        self.assertEqual((last["state"], last["landed"]), ("verified-by-readback", LANDED))

        def resume(ctx):
            result = ctx.remote("github", self.action.key, lambda *args: self.fail("不能重发"))
            self.assertEqual(result, Receipt("applied", LANDED))
            return Outcome("复用原动作并保存后续结果")

        self.assertEqual(self.q.tick(resume), "done")
        self.assertEqual(self.q.tick(resume), "idle")
        self.assertEqual((len(self.sends), len(self.calls)), (1, 6))

    def test_online_unconfirmed_preserves_original(self):
        self.online_stop()
        original = self.pre.read_bytes()
        self.pre.write_bytes(original+b" ")
        self.assertEqual(self.q.tick(), "blocked")
        self.assertFalse(self.calls)
        self.pre.write_bytes(original)
        self.responses = [opened()]
        self.assertEqual(self.q.tick(), "blocked")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.responses = self.snapshot * 2
        self.assertEqual(self.q.tick(), "ready")
        self.assertEqual((len(self.sends), len(self.calls)), (1, 7))

    def test_online_missing_proof_is_not_an_ack(self):
        self.online_stop()
        with self.journal.open("a") as stream:
            print(json.dumps(dict(self.entry, state="verified")), file=stream)
        self.responses = [opened()]
        self.assertEqual(self.q.tick(), "blocked")
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.responses = self.snapshot * 2
        self.assertEqual(self.q.tick(), "ready")
        self.assertEqual(len(self.sends), 1)

    def test_online_append_interrupted(self):
        self.online_stop()
        self.responses = self.snapshot * 4
        write = os.write
        def fail_ack(fd, data):
            if b"verified-by-readback" in data:
                raise OSError("模拟写中断")
            return write(fd, data)
        with patch("ops.dispatch.receipts.os.write", side_effect=fail_ack):
            self.assertEqual(self.q.tick(), "blocked")
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.assertEqual(self.q.tick(), "ready")
        self.assertEqual(len(self.journal.read_text().splitlines()), 2)
        with self.q._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM actions WHERE state='applied'").fetchone()[0], 1)
        self.assertEqual(len(self.sends), 1)

    def test_online_pending_does_not_replace_original_intent(self):
        self.online_stop()
        with self.journal.open("a") as stream:
            for outcome in ("pending", "verified-by-readback"):
                print(json.dumps(dict(self.entry, state=outcome)), file=stream)
        self.responses = [opened()]
        self.assertEqual(self.q.tick(), "blocked")
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.responses = self.snapshot * 2
        self.assertEqual(self.q.tick(), "ready")
        self.assertEqual((len(self.sends), len(self.calls)), (1, 7))

    def desktop(self):
        self.addCleanup(os.umask, os.umask(0o077))
        self.state = self.directory.parent
        self.journal = self.state / "receipts.jsonl"
        self.pre = self.state / "proof" / "pre-merge.json"
        self.pre.parent.mkdir(mode=0o700)
        self.entry = dict(round="original", target="github", action="merge-example", at=1, state="intent")
        self.journal.write_text(json.dumps(self.entry) + "\n")
        self.seed = dict(round=self.entry["round"], action=self.entry["action"], at=2,
                         key=self.action.key, observed=opened(), review=HEAD+"."+"e"*64+".1")
        self.register()
        (self.root / "AGENTS.md").write_text("隔离演练")
        (self.root / "明山看板.md").write_text("隔离演练")
        self.enterContext(chdir(self.root))
        self.enterContext(patch("ops.host.collect"))
        self.enterContext(patch("ops.host.ingest", return_value=0))
        self.enterContext(patch("ops.host.login", return_value="unknown"))
        self.enterContext(patch("ops.host.local_worker", side_effect=AssertionError("禁止模型")))
        self.queue = Dispatcher(self.state, root=self.root)
        self.queue.enqueue("nudge", "continue")

    def register(self):
        self.pre.write_text(json.dumps(self.seed))
        plan = dict(path="proof/pre-merge.json", sha256=hashlib.sha256(self.pre.read_bytes()).hexdigest(),
                    intent_sha256=hashlib.sha256(self.journal.read_bytes().splitlines()[0]).hexdigest())
        (self.state / "host.json").write_text(json.dumps(dict(root=str(self.root), user="demo",
                                                               path="/bin", desktop_merge=plan)))

    def tick(self):
        self.assertEqual(host.tick(self.state), 0)
        return json.loads((self.state / "latest.json").read_text())["queue"]

    def test_desktop_intent_can_settle_without_a_backend_send(self):
        self.desktop()
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.assertFalse(self.calls)
        self.responses = self.snapshot * 2
        self.assertEqual(self.tick(), "ready")
        first, last = map(json.loads, self.journal.read_text().splitlines())
        self.assertEqual(first, self.entry)
        for field in ("round", "target", "action"):
            self.assertEqual(last[field], first[field])
        self.assertEqual(last["intent_at"], first["at"])
        self.assertEqual(last["state"], "verified-by-readback")
        self.assertEqual(last["landed"], LANDED)
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(read_status(self.state)["outstanding"], 0)
        with self.queue._connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM actions").fetchone()[0], 0)

    def test_desktop_absent_ambiguous_or_modified_must_not_settle(self):
        self.desktop()
        self.responses = [opened()]
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.calls), 1)
        self.responses = self.snapshot + [dict(self.pr, merged_by={"id": 1, "type": "Bot"})]
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.calls), 5)
        self.assertEqual(self.journal.read_text().splitlines(), [json.dumps(self.entry)])
        self.journal.write_text(json.dumps(dict(self.entry, at=0)) + "\n")
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.calls), 5)

    def test_desktop_closes_only_the_registered_intent(self):
        self.desktop()
        with self.journal.open("a") as out:
            print(json.dumps(dict(self.entry, action="other")), file=out)
        self.responses = self.snapshot * 2
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(read_status(self.state)["outstanding"], 1)
        self.assertEqual(self.tick(), "blocked")
        self.assertEqual(len(self.calls), 6)

    def test_desktop_interruption_after_durable_append_does_not_read_again(self):
        self.desktop()
        self.responses = self.snapshot * 2
        sync = os.fsync

        def interrupted(fd):
            sync(fd)
            if os.path.samestat(os.fstat(fd), self.journal.stat()):
                raise RuntimeError("隔离断电")

        with patch("os.fsync", side_effect=interrupted), self.assertRaises(RuntimeError):
            self.tick()
        self.assertEqual(self.tick(), "ready")
        self.assertEqual(len(self.calls), 6)
        self.assertEqual(len(self.journal.read_text().splitlines()), 2)

    def test_desktop_journal_change_during_get_does_not_append(self):
        self.desktop()
        self.responses = self.snapshot * 2
        read = self.read

        def changed(size):
            data = read(size)
            if not self.responses:
                with self.journal.open("a") as out:
                    print(json.dumps(dict(self.entry, action="other")), file=out)
            return data

        with patch.object(self, "read", side_effect=changed):
            self.assertEqual(self.tick(), "blocked")
        self.assertEqual(read_status(self.state)["outstanding"], 2)
        self.assertEqual(len(self.journal.read_text().splitlines()), 2)

    def test_desktop_wrong_snapshot_or_stale_registration_no_http(self):
        self.desktop()
        base = self.seed
        for change in (dict(round="different"), dict(action="other"), dict(at=0),
                       dict(key=self.action.key.replace(HEAD, NEXT)), dict(review="wrong"),
                       dict(observed=dict(opened(), merged=True))):
            self.seed = dict(base, **change)
            self.register()
            self.assertEqual(self.tick(), "blocked")
        self.seed = base
        self.register()
        self.pre.write_bytes(self.pre.read_bytes() + b" ")
        self.assertEqual(self.tick(), "blocked")
        self.register()
        with self.journal.open("ab") as stream:
            stream.write(b"{")
        self.assertEqual(self.tick(), "blocked")
        self.assertFalse(self.calls)

    def test_only_observed_open_same_repo_base_and_head_can_form_key(self):
        for field, value in (("state", "closed"), ("number", 18), ("merged", 0),
                             ("merged_at", "time"), ("merged_by", {}),
                             ("base", dict(opened()["base"], sha=NEXT)),
                             ("head", dict(opened()["head"], repo=dict(REPO, id=1)))):
            with self.subTest(field=field), self.assertRaises(ValueError):
                merge_key(dict(opened(), **{field: value}), number=17, base=BASE, head=HEAD)
        self.assertEqual(self.calls, [])

    def test_landed_squash_requires_same_tree_and_base_on_both_reads(self):
        landed = dict(commit(LANDED, BASE), tree=dict(sha=NEXT))
        reviewed = dict(commit(HEAD, BASE), tree=dict(sha=NEXT))
        snapshot = [self.pr, landed, reviewed, self.ref]
        self.responses = snapshot * 2
        self.assertEqual(self.check(), Receipt("applied", LANDED))
        self.assertEqual(self.calls.count(PATH + "/git/commits/" + HEAD), 2)

    def test_squash_different_tree_is_not_an_ack(self):
        self.responses = [self.pr, dict(commit(LANDED, BASE), tree=dict(sha=NEXT)),
                          dict(commit(HEAD, BASE), tree=dict(sha="e"*40))]
        self.assertEqual(self.check().state, "pending")

    def test_missing_projection_requires_two_complete_reads(self):
        self.responses = self.snapshot * 2
        self.assertEqual(self.check(), Receipt("applied", LANDED))
        self.assertEqual(self.calls, [PATH + "/pulls/17", PATH + "/git/commits/" + LANDED,
                                      PATH + "/git/ref/heads/main"] * 2)

    def test_projected_and_read_back_after_another_merge(self):
        self.project()
        self.ref["object"]["sha"] = NEXT
        self.responses = self.snapshot + [[commit(NEXT, LANDED, "e" * 40)]]
        self.assertEqual(self.check(replace(self.action, proof=LANDED)), Receipt("applied", LANDED))
        self.assertEqual(self.calls[3], PATH + "/commits?sha=" + NEXT + "&per_page=20")

    def test_unknown_format_or_unrelated_identity_never_touches_transport(self):
        for invalid in [dict(id=True), dict(round_id=""), dict(target="chengxiang"),
                        dict(key="legacy"), dict(key=self.action.key + "/other"),
                        dict(key=self.action.key.replace(BASE, HEAD)), dict(proof="queued")]:
            self.assertEqual(self.check(replace(self.action, **invalid)).state, "pending")
        self.assertEqual(self.calls, [])
        self.assertFalse(self.directory.exists())

    def test_projection_mismatch_malformed_or_redirected_is_not_missing(self):
        self.project(round_id="different")
        self.assertEqual(self.check().state, "pending")
        self.file.write_text("{")
        self.assertEqual(self.check().state, "pending")
        self.file.unlink()
        self.file.symlink_to(self.directory / "missing")
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(self.calls, [])

    def test_remote_disagreement_cannot_be_overridden(self):
        self.project(proof=NEXT)
        self.responses = self.snapshot
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 3)

    def test_same_key_but_different_result_stays_pending(self):
        self.responses = self.snapshot
        self.assertEqual(self.check(replace(self.action, proof=NEXT)), Receipt("pending", NEXT))

    def test_mismatched_entities_and_ancestry_do_not_clear(self):
        for path, value in [
                ((0, "merged_by", "id"), 42), ((0, "merged_by", "type"), "User"),
                ((0, "base", "repo", "id"), 42), ((0, "head", "repo", "full_name"), "other/repo"),
                ((0, "number"), 18), ((0, "head", "sha"), NEXT), ((0, "base", "ref"), "other"),
                ((0, "merged"), False), ((0, "merged_at"), None), ((0, "state"), "open"),
                ((0, "merge_commit_sha"), NEXT), ((1,), commit(LANDED, HEAD, BASE)),
                ((1,), commit(LANDED, BASE)), ((1,), commit(LANDED, BASE, HEAD, NEXT)),
                ((2, "ref"), "refs/heads/other"), ((2, "object", "type"), "tag"),
                ((2, "object", "sha"), NEXT)]:
            with self.subTest(path=path):
                self.clock.return_value += 1000
                self.responses = deepcopy(self.snapshot) + [[commit(NEXT, BASE, LANDED)]]
                dest = self.responses
                for part in path[:-1]:
                    dest = dest[part]
                dest[path[-1]] = value
                self.assertEqual(self.check().state, "pending")
        self.assertNotIn("外来正文", (self.root / "明山看板.md").read_text())

    def test_second_read_disagrees_or_request_id_repeats(self):
        self.responses = self.snapshot + [dict(self.pr, merge_commit_sha=NEXT),
                                           commit(NEXT, BASE, HEAD),
                                           dict(self.ref, object={"type": "commit", "sha": NEXT})]
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 6)
        self.clock.return_value += 1000
        self.headers["X-GitHub-Request-Id"] = "same"
        self.responses = self.snapshot * 2
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 8)

    def test_incomplete_or_unavailable_is_never_absent(self):
        for raw in [TimeoutError("不得转述"), b'{"number":17,"number":17}',
                    b"{", b"x" * 524289, b"[]", b"null", {}]:
            self.clock.return_value += 1000
            self.responses = [raw]
            self.assertEqual(self.check(), Receipt("pending", "unconfirmed"))
        for self.status in (301, 404, 500):
            self.clock.return_value += 1000
            self.assertEqual(self.check(), Receipt("pending", "unconfirmed"))
        self.assertNotIn("不得转述", (self.root / "明山看板.md").read_text())

    def test_throttle_survives_restart_and_later_allows_verification(self):
        self.status = 429
        self.headers["Retry-After"] = "3600"
        self.assertEqual(self.check().state, "pending")
        self.status = 200
        self.headers.pop("Retry-After")
        self.clock.return_value += 3500
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 1)
        self.clock.return_value += 101
        self.responses = self.snapshot * 2
        self.assertEqual(self.check(replace(self.action, proof="unconfirmed")).state, "applied")

    def test_invalid_private_timer_disallows_attempt(self):
        self.directory.mkdir(mode=0o700)
        path = self.directory / ".github-merge-next"
        path.symlink_to(self.directory / "missing")
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(self.calls, [])

    def test_real_sqlite_intent_outlives_interrupted_sender(self):
        folder = self.directory.parent
        store = folder / "actions.sqlite"
        schema = Path(__file__).resolve().parents[1] / "ops/dispatch/state.sql"
        attempts = []
        with closing(sqlite3.connect(store)) as db, tempfile.TemporaryFile() as lock:
            db.executescript(schema.read_text())

            def interrupt(origin, key):
                attempts.append((origin, key))
                raise TimeoutError

            ctx = Round(db, lock.fileno(), lambda: 1, "origin", (), None, {})
            with self.assertRaises(TimeoutError):
                ctx.remote("github", self.action.key, interrupt)
        with closing(sqlite3.connect(store)) as db, tempfile.TemporaryFile() as lock:
            (intent,) = _pending(db)
            self.assertEqual(intent, replace(self.action, id=1))
            self.responses = self.snapshot * 2
            _receipt(db, intent.id, self.check(intent), 2, readback=True)
            self.assertFalse(_pending(db))
            ctx = Round(db, lock.fileno(), lambda: 3, "next", (), None, {})
            self.assertEqual(ctx.remote("github", intent.key, self.fail), Receipt("applied", LANDED))
            self.assertEqual(attempts, [("origin", intent.key)])

    def test_next_independent_action_starts_immediately(self):
        self.responses = self.snapshot * 2
        self.assertEqual(self.check().state, "applied")
        request = opened()
        request.update(number=18, base=dict(request["base"], sha=LANDED),
                       head=dict(request["head"], sha="e" * 40))
        key = merge_key(request, number=18, base=LANDED, head="e" * 40)
        other = replace(self.action, id=10, key=key, round_id="subsequent")
        merged = dict(self.pr, number=18, base=request["base"], head=request["head"],
                      merge_commit_sha=NEXT)
        tip = dict(self.ref, object={"type": "commit", "sha": NEXT})
        self.responses = [merged, commit(NEXT, LANDED, "e" * 40), tip] * 2
        self.assertEqual(self.check(other), Receipt("applied", NEXT))
        self.assertEqual(len(self.calls), 12)

    def test_multiple_first_parents_can_be_interleaved_and_out_of_order(self):
        self.ref["object"]["sha"] = NEXT
        mid, prior, side = [str(i) * 40 for i in (1, 2, 3)]
        page = [commit(NEXT, mid, side), commit(side, HEAD), commit(prior, LANDED),
                commit(mid, prior, "e" * 40)]
        self.responses = self.snapshot + [page] + self.snapshot
        self.assertEqual(self.check(), Receipt("applied", LANDED))
        self.assertEqual(self.calls[3], PATH + "/commits?sha=" + NEXT + "&per_page=20")

    def test_reachable_only_via_second_parent_never_clears(self):
        self.ref["object"]["sha"] = NEXT
        mid, side = "1" * 40, "2" * 40
        page = [commit(NEXT, mid, side), commit(side, LANDED), commit(LANDED, BASE, HEAD),
                commit(mid, BASE)]
        self.responses = self.snapshot + [page]
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 4)

    def partial(self):
        self.ref["object"]["sha"] = NEXT
        one, two, three = [str(i) * 40 for i in (1, 2, 3)]
        self.responses = self.snapshot + [
            [commit(NEXT, one)], [commit(one, two)], [commit(two, three)]]
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 6)
        return three

    def test_verified_cursor_continues_after_segment_boundary(self):
        cursor = self.partial()
        self.responses = self.snapshot + [[commit(cursor, LANDED)]] + self.snapshot
        self.assertEqual(self.check(), Receipt("applied", LANDED))
        self.assertEqual(self.calls[9], PATH + "/commits?sha=" + cursor + "&per_page=20")
        self.assertFalse(list(self.directory.glob(".github-chain-*")))

    def test_changed_tip_invalidates_cursor(self):
        self.partial()
        tip = "4" * 40
        self.ref["object"]["sha"] = tip
        self.responses = self.snapshot + [[commit(tip, BASE, LANDED)]]
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(self.calls[9], PATH + "/commits?sha=" + tip + "&per_page=20")

    def test_corrupt_cursor_cannot_claim_applied(self):
        self.partial()
        (cursor,) = self.directory.glob(".github-chain-*")
        cursor.write_text(LANDED + " " + "e" * 64)
        self.responses = self.snapshot + [[commit(NEXT, BASE, LANDED)]]
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(self.calls[9], PATH + "/commits?sha=" + NEXT + "&per_page=20")

    def test_budget_header_stops_mid_read_then_recovers(self):
        self.headers.update({"X-RateLimit-Remaining": "2", "X-RateLimit-Reset": "10029"})
        self.responses = self.snapshot * 2
        self.assertEqual(self.check().state, "pending")
        self.clock.return_value += 29
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 1)
        self.clock.return_value += 1
        self.headers.update({"X-RateLimit-Remaining": "55", "X-RateLimit-Reset": "13000"})
        self.responses = self.snapshot * 2
        self.assertEqual(self.check().state, "applied")

    def test_rate_limit_reset_dominates_shorter_retry_after(self):
        self.status = 403
        self.headers.update({"Retry-After": "10", "X-RateLimit-Remaining": "0",
                             "X-RateLimit-Reset": "10030"})
        self.assertEqual(self.check().state, "pending")
        self.status = 200
        self.clock.return_value += 20
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 1)
        self.clock.return_value += 11
        self.headers.pop("Retry-After")
        self.headers.update({"X-RateLimit-Remaining": "55", "X-RateLimit-Reset": "13000"})
        self.responses = self.snapshot * 2
        self.assertEqual(self.check().state, "applied")

    def test_retry_after_service_unavailable_is_honored(self):
        self.status = 503
        self.headers["Retry-After"] = "120"
        self.assertEqual(self.check().state, "pending")
        self.clock.return_value += 110
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 1)
        self.status = 200
        self.headers.pop("Retry-After")
        self.clock.return_value += 11
        self.responses = self.snapshot * 2
        self.assertEqual(self.check().state, "applied")

    def test_pr_creator_must_still_be_authorized(self):
        other = {"id": 57, "type": "Bot"}
        with self.assertRaises(ValueError):
            merge_key(dict(opened(), user=other), number=17, base=BASE, head=HEAD)
        self.responses = [dict(self.pr, user=other)]
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 1)

    def test_secondary_limit_without_retry_after_backs_off_then_recovers(self):
        self.status = 429
        self.assertEqual(self.check().state, "pending")
        self.clock.return_value += 59
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 1)
        self.clock.return_value += 2
        self.status = 403
        self.responses = [{"message": "You have exceeded a secondary rate limit."}]
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 2)
        self.status = 200
        self.responses = self.snapshot * 2
        self.clock.return_value += 119
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 2)
        self.clock.return_value += 2
        self.assertEqual(self.check().state, "applied")

    def test_ambiguous_forbidden_stays_blocked(self):
        self.status = 403
        self.responses = [b'{"message":"Forbidden","message":"You have exceeded a secondary rate limit."}']
        self.assertEqual(self.check().state, "pending")
        self.clock.return_value += 36000
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual((self.directory / ".github-merge-next").read_text(), "blocked")

    def test_explicit_secondary_limit_does_not_require_zero_core_budget(self):
        self.status = 403
        self.responses = [{"message": "You have exceeded a secondary rate limit. Please wait."}]
        self.assertEqual(self.check().state, "pending")
        self.status = 200
        self.responses = self.snapshot * 2
        self.clock.return_value += 61
        self.assertEqual(self.check().state, "applied")

    def test_denial_stops_without_retry(self):
        self.status = 403
        self.responses = [{"message": "Forbidden"}]
        self.assertEqual(self.check().state, "pending")
        self.clock.return_value += 36000
        self.assertEqual(self.check().state, "pending")
        self.assertEqual(len(self.calls), 1)
        marker = self.directory / ".github-merge-next"
        self.assertEqual(marker.read_text(), "blocked")
        marker.unlink()  # 隔离模拟持锁者核准解除后，仍须独立查明终态。
        self.status = 200
        self.responses = self.snapshot * 2
        self.assertEqual(self.check().state, "applied")
