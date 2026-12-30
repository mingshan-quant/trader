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


def test_returned_version(queue, monkeypatch, tmp_path):
    q = queue
    old, candidate, unrelated = "0"*40, q.head, "3"*40
    versions = {old: "ok", q.main: "bad", candidate: "fixed"}
    paths = [name if "." in name else name+"/a" for name in app.FOUR]
    def git(*args):
        if args[0] == "fetch": return ""
        if args[0] == "log": return q.main
        if args[0] == "merge-base": return ""
        if args[0] == "diff": return "ops/risk/a" if args[4] != unrelated else "ops/risk/a\nops/risk/b"
        if args[0] == "ls-tree": return "\n".join(paths)
        assert args[:3] == ("merge-tree", "--write-tree", q.main)
        return args[-1]
    # CI 镜像里没有 git，给 archive 原样喂文件字节，照跑摘要计算和读回脚本。
    run = subprocess.run
    def archive(cmd, **kw):
        if cmd[0] != "git": return run(cmd, **kw)
        assert cmd[1] == "archive" and cmd[5:] == paths
        raw = io.BytesIO()
        with tarfile.open(fileobj=raw, mode="w") as tar:
            for path in paths:
                data = versions[cmd[3]].encode() if path == "ops/risk/a" else b"ok"
                info = tarfile.TarInfo(path)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return SimpleNamespace(stdout=raw.getvalue())
    monkeypatch.setattr(subprocess, "run", archive)
    def h(s): return hashlib.sha256(s.encode()).hexdigest()
    def sums(content):
        return {p: h("ok") if "." in p else h(h(content if p == "ops/risk" else "ok")+"  ./a\n") for p in app.FOUR}
    cash = tmp_path/"策略库/真钱"
    (cash/"risk").mkdir(parents=True)
    now = int(time.time())
    book = dict(merged=now-3, started=now-2, verified=now-1, commit=old, image="img", guard="ready",
                sha256=sums("ok"), bad=[sums("bad")])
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


@pytest.mark.parametrize("case", ["timeout", "active", "unknown", "other", "veto", "denied", "red", "queued", "old", "pending"])
def test_queue_timeout(queue, monkeypatch, case):
    q = queue
    q.sheet["已入"].append(q.head)
    event = {"__typename": "RemovedFromMergeQueueEvent", "reason": "Checks timed out", "enqueuer": None,
             "actor": {"login": "github-merge-queue"}, "beforeCommit": {"oid": q.head}, "createdAt": "2024-01-01T00:10:00Z"}
    q.events = [event]
    if case == "active": event["enqueuer"] = {"login": "owner"}
    if case == "unknown": event["reason"] = None
    if case == "other": event["beforeCommit"]["oid"] = q.main
    if case == "veto": monkeypatch.setattr(app, "unresolved", lambda *_: True)
    if case == "denied": q.sheet["拒绝"].append(q.head)
    if case == "red": monkeypatch.setattr(app.pending, "lights", lambda *_: ("success", "failure"))
    if case == "queued": q.nodes = [{"pullRequest": {"number": 7, "headRefOid": q.head}}]
    if case == "pending": event["__typename"] = "AddedToMergeQueueEvent"
    if case == "old": q.sheet["入队时间"] = {q.head: 1710000000}
    q.land(False)
    monkeypatch.setattr(time, "time", lambda: 2000000000)
    q.land(False)
    assert q.sent == ([q.head] if case == "timeout" else [])
    assert q.sheet["已入"] == [q.head]
