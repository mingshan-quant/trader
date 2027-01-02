import contextlib
import hashlib
import io
import json
import tarfile
import subprocess
import time
from types import SimpleNamespace

import pytest

from ops.dispatch import app


@pytest.fixture
def queue(monkeypatch, tmp_path):
    q = SimpleNamespace(main="1"*40, head="2"*40, sent=[], nodes=[], events=[], until=None, token=None)
    def request(token, path, method, body):
        if "enqueuePullRequest" in body["query"]:
            q.sent.append(body["variables"]["h"])
            return {"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "entry"}}}}
        repo = {"ref": {"target": {"oid": q.main}}, "mergeQueue": {"entries": {"totalCount": len(q.nodes), "nodes": q.nodes}},
                "pullRequest": {"id": "pr", "state": "OPEN", "isDraft": False, "headRefOid": q.head,
                                "timelineItems": {"nodes": q.events}}}
        if hasattr(q, "mergeable"): repo["pullRequest"]["mergeable"] = q.mergeable
        return {"data": {"repository": repo}}
    q.request = request
    q.call = lambda path: dict(number=7, head=dict(sha=q.head), node_id="pr", base={})
    monkeypatch.setattr(app, "App", lambda **kw: contextlib.nullcontext(q))
    monkeypatch.setattr(app, "STATE", tmp_path)
    monkeypatch.setattr(app.pending, "trusted", lambda pr: True)
    monkeypatch.setattr(app.pending, "lights", lambda *_: ("success", "success"))
    monkeypatch.setattr(app, "unresolved", lambda *_: False)
    q.sheet = {"双绿": [], "已入": [], "拒绝": []}
    def land(live=True):
        q.sheet["双绿"] = [[7, q.head, live]]
        app.land(q, q.sheet, tmp_path)
    q.land = land
    return q


@pytest.mark.parametrize("first", ["旧支", "冲突", "读错"])
@pytest.mark.parametrize("live", [True, False])
def test_repair_waiting_behind_another_head(queue, monkeypatch, tmp_path, first, live):
    # 两个双绿头都只改同一文件。候选从坏版之前分出，或合并冲突，不应堵住后面的修复或普通 PR。
    q = queue
    earlier, broken = "3"*40, "4"*40
    q.sheet["双绿"] = [[6, earlier, True], [7, q.head, live]]
    def pull(path):
        n = int(path.split("/")[-1])
        return dict(number=n, head=dict(sha=earlier if n == 6 else q.head), node_id=str(n), base={})
    q.call = pull
    def returned(root, main, rollback):
        rollback.update(diff="ops/risk/a", bad=[{"sum":"bad"}], expires=time.time()+900)
        return False
    def git(*args):
        if args[0] == "fetch": return ""
        if args[0] == "log":
            assert args == ("log", "-1", "--first-parent", "--format=%H", q.main, "--", *app.SOURCES)
            return broken
        if args[0] == "merge-base":
            assert args[1:3] == ("--is-ancestor", broken)
            if args[-1] == earlier and first == "旧支": raise subprocess.CalledProcessError(1, "git")
            return ""
        if args[0] == "merge-tree":
            if args[-1] == earlier and first != "旧支": raise subprocess.CalledProcessError(1 if first == "冲突" else 128, "git")
            return args[-1]
        assert args[0] == "diff"
        return "ops/risk/a"
    monkeypatch.setattr(app.pending, "host_git", git)
    monkeypatch.setattr(app, "deployed", returned)
    monkeypatch.setattr(app, "release", lambda tree: {"sum":tree})
    if first == "读错":
        with pytest.raises(subprocess.CalledProcessError): app.land(q, q.sheet, tmp_path)
        assert not q.sent
    else:
        app.land(q, q.sheet, tmp_path)
        assert q.sent == [q.head] and not q.sheet["拒绝"]


@pytest.mark.parametrize("legacy", [True, False])
def test_returned_version(queue, monkeypatch, tmp_path, legacy):
    q = queue
    old, candidate, unrelated = "0"*40, q.head, "3"*40
    versions = {old: "ok", q.main: "bad", candidate: "fixed"}
    def sources(tree):
        return app.LEGACY if legacy and tree == old else app.FOUR
    def paths(tree):
        return [name if "." in name else name+"/a" for name in sources(tree)]
    def git(*args):
        if args[0] == "fetch": return ""
        if args[0] == "log": return q.main
        if args[0] == "merge-base": return ""
        if args[0] == "diff": return "ops/risk/a" if args[4] != unrelated else "ops/risk/a\nops/risk/b"
        if args[0] == "ls-tree": return "\n".join(paths(args[3]))
        assert args[:3] == ("merge-tree", "--write-tree", q.main)
        return args[-1]
    # CI 镜像里没有 git，给 archive 原样喂文件字节，照跑摘要计算和读回脚本。
    run = subprocess.run
    def archive(cmd, **kw):
        if cmd[0] != "git": return run(cmd, **kw)
        assert cmd[1] == "archive" and cmd[5:] == paths(cmd[3])
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for path in paths(cmd[3]):
                data = versions[cmd[3]].encode() if path == "ops/risk/a" else b"ok"
                info = tarfile.TarInfo(path)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return SimpleNamespace(stdout=raw.getvalue())
    monkeypatch.setattr(subprocess, "run", archive)
    def h(s): return hashlib.sha256(s.encode()).hexdigest()
    def sums(content, tree=None):
        return {p: h("ok") if "." in p else h(h(content if p == "ops/risk" else "ok")+"  ./a\n") for p in sources(tree)}
    cash = tmp_path/"策略库/真钱"
    (cash/"risk").mkdir(parents=True)
    now = int(time.time())
    book = dict(merged=now-3, started=now-2, verified=now-1, commit=old, image="img", guard="ready",
                sha256=sums("ok", old), bad=[sums("bad")])
    receipt = cash/"risk/deploy.json"
    receipt.write_text(json.dumps(book))
    (cash/"trades.json").write_text("[]")
    monkeypatch.setattr(app.pending, "host_git", git)
    deploy = tmp_path/"deploy"
    live = deploy/f"{old}-{book['started']}"
    live.mkdir(parents=True)
    (deploy/"live").symlink_to(live)
    (tmp_path/"risk").symlink_to(cash/"risk")
    original = subprocess.check_output
    def read(cmd, **kw):
        assert cmd[0] == "/usr/bin/ssh" and "pending" in kw["input"] and old in kw["input"]
        return original(["/bin/bash", "-se"], env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin:/sbin"}, **kw)
    monkeypatch.setattr(subprocess, "check_output", read)
    (deploy/"pending").touch()
    q.land()
    (deploy/"pending").unlink()
    receipt.write_text(json.dumps(book | {"bad": [sums("other")]}))
    q.land()
    receipt.write_text(json.dumps(book | {"bad": [sums("bad"), sums("fixed")]}))
    q.land()
    receipt.write_text(json.dumps(book))
    q.head = unrelated
    q.land()
    q.head = candidate
    (cash/"trades.json").write_text('[{"is_open": true, "orders": []}]')
    q.land()
    (cash/"trades.json").write_text("[]")
    assert not q.sent
    q.land()
    assert q.sent == [q.head]


@pytest.mark.parametrize("case", [
    "group", "head", "manual", "merged", "unknown", "wrong", "single", "missing", "stale",
    "veto", "denied", "red", "queued", "old", "pending", "display", "failed_checks",
])
def test_queue_timeout(queue, monkeypatch, case):
    q = queue
    q.sheet["已入"].append(q.head)
    # #628 的两次离队是 manual 和 merged，均有 enqueuer，beforeCommit 是合并组，第二父才是当时的头。
    parents = {"totalCount": 2, "nodes": [{"oid": q.main}, {"oid": q.head}]}
    event = {"__typename": "RemovedFromMergeQueueEvent", "id": "e1", "reason": "checks_timed_out",
             "enqueuer": {"login": "owner"}, "actor": {"login": "github-merge-queue"},
             "beforeCommit": {"oid": "3"*40, "parents": parents}, "createdAt": "2024-01-01T00:10:00Z"}
    q.events = [event]
    if case == "head": event.update(beforeCommit={"oid": q.head}, enqueuer=None, actor=None)
    if case in ("manual", "merged", "failed_checks"): event["reason"] = case
    if case == "display": event.update(reason="Checks timed out", beforeCommit={"oid": q.head}, enqueuer=None)
    if case == "unknown": event["reason"] = None
    if case == "wrong": parents["nodes"].reverse()
    if case == "single": parents["totalCount"] = 1
    if case == "missing": event["beforeCommit"] = None
    if case == "stale": parents["nodes"][1] = {"oid": "4"*40}
    if case == "veto": monkeypatch.setattr(app, "unresolved", lambda *_: True)
    if case == "denied": q.sheet["拒绝"].append(q.head)
    if case == "red": monkeypatch.setattr(app.pending, "lights", lambda *_: ("success", "failure"))
    if case == "queued": q.nodes = [{"pullRequest": {"number": 7, "headRefOid": q.head}}]
    if case == "pending": event["__typename"] = "AddedToMergeQueueEvent"
    if case == "old": q.sheet["入队时间"] = {q.head: 1710000000}
    monkeypatch.setattr(time, "time", lambda: 1704067200)
    q.land(False)
    # 当地时钟慢几分钟，重复读到同一条也只能发一次。新的超时记录仍可处理。
    monkeypatch.setattr(time, "time", lambda: 1704067350)
    q.land(False)
    assert q.sent == ([q.head] if case in ("group", "head") else [])
    assert q.sheet["已入"] == [q.head]
    if case == "group":
        event.update(id="e2", createdAt="2024-01-01T00:15:00Z")
        monkeypatch.setattr(time, "time", lambda: 1704068200)
        q.land(False)
        assert q.sent == [q.head, q.head]


@pytest.mark.parametrize("state", ["MERGEABLE", "CONFLICTING", "UNKNOWN", "缺字段", "反例待判", "已领修"])
def test_queue_removed(queue, monkeypatch, state):
    q = queue
    q.sheet.update(已入=[q.head], 待修=[], 已派=[[7, q.head]] if state == "已领修" else [])
    q.events = [dict(__typename="RemovedFromMergeQueueEvent", id="r", reason="manual",
                     beforeCommit=dict(oid=q.head), createdAt="2024-01-01T00:00:00Z")]
    if state != "缺字段": q.mergeable = {"反例待判": "MERGEABLE", "已领修": "CONFLICTING"}.get(state, state)
    monkeypatch.setattr(app, "unresolved", lambda *_: state == "反例待判")
    monkeypatch.setattr(time, "time", lambda: 1704067200 + 899)
    q.land(False)
    assert not q.sent and not q.sheet["待修"]
    monkeypatch.setattr(time, "time", lambda: 1704067200 + 900)
    q.land(False)
    assert q.sent == ([q.head] if state == "MERGEABLE" else [])
    assert q.sheet["待修"] == ([[7, q.head, "与 main 冲突"]] if state == "CONFLICTING" else [])


@pytest.mark.parametrize("state", ["hold", "halt", "flat", "unknown"])
def test_only_guard_repair(queue, monkeypatch, tmp_path, state):
    q = queue
    cash = tmp_path/"策略库/真钱"
    (cash/"risk").mkdir(parents=True)
    now = int(time.time())
    book = dict(merged=now-3, started=now-2, verified=now-1, commit=q.main, image="img",
                guard=state, sha256={p: "a"*64 for p in app.FOUR})
    (cash/"risk/deploy.json").write_text(json.dumps(book))
    (cash/"trades.json").write_text("[]")
    monkeypatch.setattr(app.pending, "host_git", lambda *_: "")
    assert not app.deployed(tmp_path, q.main)
    q.sheet["占用"] = {"7": ["ops/risk/halt.py", "tests/test_halt.py", "user_data/a.py"]}
    q.land()
    assert not q.sent
    q.sheet["占用"]["7"].pop()
    q.land()
    assert q.sent == ([] if state == "unknown" else [q.head])
