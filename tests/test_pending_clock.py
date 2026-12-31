import json
from types import SimpleNamespace

import pytest

from ops.dispatch import app, pending, yushi


@pytest.mark.parametrize("case", [
    "准时", "超时", "队列超时", "拒绝", "名单", "头", "作者", "文件", "提交", "来源", "草稿", "漏一份", "检查",
], ids=["complete", "slow", "late-queue", "denied", "list", "head", "author", "files", "commits", "fork", "draft", "partial", "checks"])
def test_minute_with_fifteen_prs(tmp_path, monkeypatch, capsys, case):
    # 15 份，9 待审，6 双绿。一轮单次请求一秒，核全再给普通 PR 入队。模拟 GitHub，不读令牌。
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    (tmp_path/"online").mkdir()
    monkeypatch.setattr(app, "STATE", tmp_path)
    monkeypatch.setattr(app.dispatch, "unavailable", lambda *_: [])
    monkeypatch.setattr(app.dispatch, "halted", lambda *_: False)
    monkeypatch.setattr(app, "vetoes", dict)
    monkeypatch.setattr(app, "unresolved", lambda *_: False)
    monkeypatch.setattr(yushi, "retire", lambda *_: None)
    alerts = []
    monkeypatch.setattr(app, "add", lambda kind, message, *args, **kw: alerts.append(message))
    elapsed, commits, checks, files, sent, pages = 0, [], [], [], [], 0
    if case == "队列超时": elapsed = 3
    monkeypatch.setattr(app, "time", SimpleNamespace(monotonic=lambda: elapsed, time=lambda: 1000+elapsed, strftime=app.time.strftime))
    def enter(client):
        client.token = None
        client.call("start")
        client.call("start")
        return client
    monkeypatch.setattr(app.App, "__enter__", enter)
    def sha(n): return f"{n:040x}"
    def pr(n):
        return dict(number=n, node_id=str(n), draft=False, state="open", user={"login":pending.OURS[1]},
                    head={"sha": sha(n), "repo":{"id":1}}, base={"ref":"main", "repo":{"id":1}}, changed_files=1, commits=1)
    def github(_, path, *args, **kwargs):
        nonlocal elapsed, pages
        elapsed += 2 if case=="超时" else 1
        route = path.removeprefix(f"/repos/{app.REPO}/")
        if route == "start" or path == "/installation/token": return
        if route.startswith("git/matching-refs/"): return []
        if path == "/graphql":
            query = args[1]["query"]
            if "mutation" in query:
                sent.append(args[1]["variables"]["h"])
                return {"data":{"enqueuePullRequest":{"mergeQueueEntry":{"id":"entry"}}}}
            if "mergeQueue(" in query:
                return {"data":{"repository":{"mergeQueue":{"entries":{"nodes":[],"totalCount":0}}}}}
            if case == "拒绝": return {"errors":[{"type":"FORBIDDEN"}]}
            rows = {}
            for n in range(1,16):
                assert f"p{n}:pullRequest(number:{n})" in query
                rows[f"p{n}"] = dict(number=n, headRefOid=sha(n), isDraft=False, state="OPEN", baseRefName="main",
                                     author={"login":"lianghua-dajiangjun","__typename":"Bot"}, headRepository={"id":1},
                                     baseRepository={"id":1}, changedFiles=1, commits={"totalCount":1})
            if case=="漏一份": del rows["p15"]
            rows["p1"].update({"头":{"headRefOid":sha(50)}, "文件":{"changedFiles":2}, "提交":{"commits":{"totalCount":2}},
                               "来源":{"headRepository":{"id":2}}, "作者":{"author":{"login":"visitor","__typename":"User"}},
                               "草稿":{"isDraft":True}}.get(case, {}))
            return {"data":{"repository":rows}}
        if route.startswith("pulls?"):
            if route.endswith("page=2"): return []
            pages += 1
            return [pr(i) for i in range(1,15 if case=="名单" and pages==2 else 16)]
        if route.startswith("commits/"):
            key=route.split("/")[1]
            n=int(key,16)
            checks.append(n)
            runs=[dict(id=1,name="ci",app={"slug":"github-actions"},head_sha=key,conclusion="success")]
            if n>9: runs.append(dict(id=2,name="junshi-shencha",app={"slug":"lianghua-junshi"},head_sha=key,conclusion="success"))
            return {"check_runs":runs,"total_count":len(runs)+int(case=="检查")}
        assert route.startswith("pulls/")
        n=int(route.split("/")[1])
        if "/commits?" in route:
            commits.append(n)
            return [{"sha":sha(n),"commit":{"author":{"name":pending.OURS[1]}}}]
        if "/files?" in route:
            files.append(n)
            return [{"filename":f"ops/view{n}.py","status":"modified"}]
        return pr(n)
    monkeypatch.setattr(app, "ask", github)
    client=app.App(until=54)
    client.token=None
    client.call("start")
    if case in ("准时", "队列超时"):
        app.minute(client)
        assert len(json.loads(capsys.readouterr().out))==9
        assert len(files)==15 and len(checks)==16 and len(commits)==9 and pages==2
        sheet = json.loads((tmp_path/"online/派工.json").read_text())
        if case == "准时":
            assert elapsed <= 54 and not alerts and sent == [sha(10)]
            assert sheet["已入"] == [sha(10)] and sheet["入队时间"][sha(10)] <= 1000+elapsed
        else:
            assert not sent and not sheet["已入"] and alerts == ["合并队列待核 TimeoutError"]
    else:
        expected = {"超时":TimeoutError, "漏一份":KeyError}.get(case, ValueError)
        with pytest.raises(expected): app.minute(client)
        assert not sent and not (tmp_path/"online/派工.json").exists()


@pytest.mark.parametrize("name", ["app", "roster_money", "pending_clock"])
def test_dispatch_pr_runs_each_suite(tmp_path, name):
    import re
    import subprocess
    from pathlib import Path

    # 模拟只改派工代码的 PR，分别让三份用例失败，流水线必须跟着失败。
    ci = Path(".github/workflows/ci.yml").read_text()
    steps = re.search(r'          touched=.+?\n            exit \$r\n          fi\n', ci, re.S)[0]
    (tmp_path / "mainline/tests").mkdir(parents=True)
    script = r"""
RUNNER_TEMP=$PWD GITHUB_WORKSPACE=$PWD BASE=x PART=其余 GITHUB_EVENT_NAME=pull_request
git() { echo ops/dispatch/pending.py; }
docker() {
  if [[ "$1" == compose ]]; then printf 'freqtradeorg/freqtrade@sha256:%064d\n' 1
  else echo "$@"; [[ "$*" != *"$FAIL"* ]]; fi
}
python3() { echo "$@"; }
""" + steps
    path = f"tests/test_{name}.py"
    result = subprocess.run(["bash", "-ec", script], cwd=tmp_path, text=True, capture_output=True,
                            env=dict(PATH="/usr/bin:/bin", FAIL=path))
    assert result.stdout.split().count(path) == 1
    assert result.returncode == 1
