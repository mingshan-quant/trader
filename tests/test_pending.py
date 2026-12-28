import base64, io, json, os, re, signal, subprocess, sys, time, types
from datetime import datetime, timezone
from pathlib import Path
import pytest
from ops.dispatch import __main__ as dispatch, app, pending, roster, yushi

HEAD, OLD, NEXT = "a" * 40, "b" * 40, "c" * 40
CI, RED, PASS, VETO = ("ci", "github-actions", "success"), ("ci", "github-actions", "failure"), ("junshi-shencha", "lianghua-junshi", "success"), ("junshi-shencha", "lianghua-junshi", "failure")


def at(sha, repo={"id": 1}):
    return {"sha": sha, "repo": repo}


def file(name, status="modified", **was):
    return {"filename": name, "status": status, **was}


def hub(runs=(CI,), files=([file("README.md")],), then={}, **change):
    # 假 GitHub。每条路由列着依次的回答，只答得出这几条，多读一次也报错，所以评论和外人的头提交一读就红。
    # 名单读两遍，第一页全是外人的，有删了号、删了分叉的，第二页才是自己的。7 号照 change 改，files 是它一页一页的文件，then 是第二遍读名单时它又变成什么样，关了是 None。
    # 8 号不动，碰守护，CI 绿，没审过。旧头一直是绿的。
    mine = {"number": 7, "title": "外人的话", "draft": False, "user": {"login": "lianghua-junshi[bot]"}, "head": at(HEAD), "base": {"ref": "main", "repo": {"id": 1}}}
    seven, eight = mine | change, mine | {"number": 8, "head": at(NEXT)}
    strangers = [mine | {"user": None, "head": at("外", None)}, mine | {"user": {"login": "junshi"}, "head": at("外")}]
    checks = {sha: [{"id": i, "name": name, "app": app and {"slug": app}, "conclusion": end} for i, (name, app, end) in enumerate(rows)] for sha, rows in ((HEAD, runs), (OLD, [CI]), (NEXT, [CI]))}
    lists = {"pulls?state=open&base=main&": [[strangers] * 2, [[seven, eight], [eight] if then is None else [seven | then, eight]], [[], []]],
             "pulls/7/files?": [[page] for page in files], "pulls/8/files?": [[[file("ops/risk/halt.py")]]]}
    return {**{f"commits/{sha}/check-runs?per_page=100": [{"check_runs": rows}] for sha, rows in checks.items()},
            **{f"{route}per_page=100&page={i}": answers for route, found in lists.items() for i, answers in enumerate(found, 1)}}


def entry(answers):
    # 假的本机受控入口。call 只收 route 一个参数，想写就报错。
    return [sys.executable, "-Bc", "import json, sys; from ops.dispatch.pending import serve; hub = json.loads(sys.argv[1]); serve(lambda route: hub[route].pop(0))", json.dumps(answers)]


# rank 是 7 号排第几，不列是 None。
@pytest.mark.parametrize("change,rank", [
    # 先审碰真钱、止损、守护的，再审候选上线的，其余最后。没登记过的新目录也先审，改名的看新旧两个名字，藏在第二页的也算。
    *(({"files": [[file("README.md")] * 100, [touched]]}, rank) for rank, touched in (
        *((0, file(name)) for name in ("ops/risk/halt.py", "ops/compose.yaml", "ops/backup.py", "ops/deploy/deploy.sh", "ops/launchd/unlock.sh", "ops/launchd/dispatch.template.plist", "ops/research/整圈.py", "ops/research/流水.py",
                                       "user_data/config-production.public.json", "user_data/strategies/BouncePair.py", ".github/check_repo.py", ".github/recheck.py", "user_data/adverse.py")),
        (0, file("user_data/strategies/BouncePair.py", "removed")), (0, file("tests/research/x.py", "renamed", previous_filename="ops/risk/halt.py")), (0, file("ops/risk/halt.py", "renamed", previous_filename="tests/research/x.py")),
        (1, file("user_data/strategies/P01.py", "added")), (1, file("ops/research/料/大单.py", "added")), (2, file("ops/research/料/大单.py")), (1, file("ops/research/登记.json")),
        *((2, file(name)) for name in ("AGENTS.md", "tests/test_book.py", "tests/test_halt.py", "tests/test_native.py", "tests/test_risk_nav.py", "ops/dispatch/roster.py", "ops/launchd/screen.sh", "ops/research/screen.py", "tests/test_board.py", "tests/research/test_screen.py")))),
    ({"files": [[]]}, 2),
    # 名单和 ci.yml 对得上。少一个，那个人的 PR 就一直没人审，也不报错。
    *(({"user": {"login": name}}, 2) for name in json.loads(re.search("AUTHORS: '(.+)'", Path(".github/workflows/ci.yml").read_text())[1])),
    # 外人开的、名字像的、分叉来的、分叉删了的、草稿、不进 main 的，不列。
    *((change, None) for change in ({"user": {"login": "lianghua-junshi"}}, {"user": None}, {"head": at(HEAD, {"id": 2})}, {"head": at(HEAD, None)}, {"draft": True}, {"base": {"ref": "别的", "repo": {"id": 1}}})),
    # 旧头绿，新头 CI 一项都没起、红了、重跑后又红了，不列。别的 App 冒名的绿不算绿，也不算起了。
    *(({"runs": runs}, None) for runs in ([], [RED], [CI, RED], [("ci", "someone", "success")], [("ci", None, "success")], [RED, ("ci", "someone", "success")])),
    # 审查和 CI 一起跑：没跑完的、又在重跑的、分头的在跑而 ci 还没轮到的，都列。
    *(({"runs": runs}, 2) for runs in ([(*CI[:2], None)], [CI, (*CI[:2], None)], [("分头跑 其余", *CI[1:])])),
    # 红了重跑绿的列。别的 App 冒名的红不算红。
    ({"runs": [RED, CI]}, 2), ({"runs": [CI, ("ci", "someone", "failure")]}, 2),
    # 军师的 App 有结论就不列，否决也算。别的 App 冒名的、它发的别的检查、作废的，不算结论。
    ({"runs": [CI, PASS]}, None), ({"runs": [CI, VETO]}, None),
    *(({"runs": [CI, run]}, 2) for run in ((PASS[0], "github-actions", "success"), (PASS[0], None, "success"), ("别的", *PASS[1:]), (*PASS[:2], "cancelled"))),
    # 先读到绿的旧头，读完一看头换了、关了、改成草稿了，不列。
    ({"head": at(OLD), "then": {"head": at(HEAD)}}, None), ({"then": None}, None), ({"then": {"draft": True}}, None)])
def test_list(capsys, change, rank):
    answers = hub(**change)
    pending.serve(lambda route: answers[route].pop(0))
    assert json.loads(capsys.readouterr().out) == sorted([[0, 8, NEXT]] + [[rank, 7, HEAD]] * (rank is not None))


# 没有身份；哪一条读不到；名单头一遍读到，第二遍读不到。
@pytest.mark.parametrize("command", [[sys.executable, "-Bm", "ops.dispatch.pending"], *(entry({k: v for k, v in hub().items() if k != gone}) for gone in hub() if OLD not in gone),
                                     entry({k: v[:1] for k, v in hub().items()})])
def test_unread(command):
    # 退出码不是 0，标准输出是空的，不冒充没有待审。
    done = subprocess.run(command, capture_output=True, text=True)
    assert (done.returncode, done.stdout) == (1, "") and done.stderr


@pytest.mark.parametrize("command,started", [(["/bin/echo", "[]"], []), (entry(hub()), [("7", HEAD), ("8", NEXT)])])
def test_roster(tmp_path, monkeypatch, command, started):
    # 旧入口是空名单，合格的两份都漏掉。换上新的，roster 照单起审，头提交一字不差。
    (tmp_path/"online").mkdir()
    (tmp_path/"online/待写.csv").write_text("活,读,写,算做成\n")
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path), "待审": command}))
    calls = []
    monkeypatch.setattr(roster, "start", lambda job, lock: calls.append(job))
    monkeypatch.setattr(roster, "sync", lambda *args: None)
    roster.run(tmp_path)
    assert sorted(calls) == started


SECRET = "止损那段没修好，原话不能公开"


class Hub:
    # 假 GitHub，记得住发过的检查。posts 是收到的写。app 是入口拿着谁的身份，fault 是发的时候出什么事，then 是读完检查后 7 号变成什么样。
    def __init__(self, runs=(CI,), app="lianghua-junshi", fault="", then={}, **change):
        self.pulls, self.app, self.fault, self.then, self.posts = hub(**change), app, fault, then, []
        self.runs = [{"id": i, "name": name, "app": slug and {"slug": slug}, "conclusion": end, "head_sha": HEAD} for i, (name, slug, end) in enumerate(runs)]

    def __call__(self, route, method="GET", data=None, ok=(200,)):
        if method == "GET" and route == f"commits/{HEAD}/check-runs?per_page=100": return {"check_runs": list(self.runs)}
        if method == "GET":
            rows = self.pulls[route][0]
            return [row | self.then if row["number"] == 7 and row["head"]["sha"] == HEAD else row for row in rows]
        assert (route, method, ok) == ("check-runs", "POST", (201,))
        self.posts.append(data)
        if self.fault != "没发到": self.runs.append({"id": 99, "app": {"slug": self.app}, **data, **({"head_sha": OLD} if self.fault == "错头" else {})})
        if self.fault == "CI又红": self.runs[0]["conclusion"] = "failure"
        if self.fault in ("没发到", "回执丢了"): raise TimeoutError
        return {}


@pytest.mark.parametrize("light,word", [("success", "通过"), ("failure", "否决")])
# 别的 App 冒名的、作废的，不算发过。
@pytest.mark.parametrize("runs", [[CI], [CI, (PASS[0], "someone", "success"), (VETO[0], None, "failure")], [CI, (*PASS[:2], "cancelled")]])
@pytest.mark.parametrize("fault", ["", "回执丢了"])
def test_send(light, word, runs, fault):
    # 通过和否决各发各的，原话不公开。回执丢了，读回来有就算发了。再调一次不重发，相反的结论不盖掉。
    call = Hub(runs, fault=fault)
    assert [pending.send(call, "7", HEAD, light, SECRET) for _ in range(2)] == [light == "success", False]
    with pytest.raises(ValueError, match="相反"): pending.send(call, "7", HEAD, {"success": "failure", "failure": "success"}[light], SECRET)
    assert call.posts == [{"name": "junshi-shencha", "head_sha": HEAD, "status": "completed", "conclusion": light,
                           "output": {"title": f"PR #7 {word}", "summary": "军师的独审结论。" + "军师没按格式选否决类别。" * (light == "failure") + "理由在本机的审查记录里，不公开。"}}]


@pytest.mark.parametrize("name,sent", [("README.md", True), ("ops/risk/halt.py", False), ("user_data/strategies/a.py", False), ("AGENTS.md", False), ("ops/dispatch/pending.py", False),
                                      ("ops/research/screen.py", False), ("ops/research/料/旧.py", False)])
def test_send_stand_in(name, sent):
    # 御史顶审的写明是御史。碰真钱的、改规矩和派工的不认它，没发出去。
    call = Hub()
    hub = lambda route, *args, **kwargs: [file(name)] if route.startswith("pulls/7/files") else call(route, *args, **kwargs)
    if sent: assert not pending.send(hub, "7", HEAD, "failure", pending.STAND + "【否决类别：会亏钱】原话")
    else:
        with pytest.raises(ValueError, match="军师"): pending.send(hub, "7", HEAD, "success", pending.STAND + "原话")
    assert [post["output"]["summary"] for post in call.posts] == ["御史的独审结论。否决理由：会亏钱。细节在本机的审查记录里，不公开。"] * sent


@pytest.mark.parametrize("mark,kinds", [
    ("【否决类别：会亏钱】", "会亏钱"), ("\n【否决类别：证据不成立、会亏钱、会亏钱】 ", "会亏钱、证据不成立"), ("【否决类别：会亏钱、越硬线、证据不成立】\n", "会亏钱、越硬线、证据不成立"),
    # 没选、写错、夹带别的、写在后面的，都不猜，照样发得出去。
    pytest.param(f"改动和 {OLD} 一样，只追平了主线，沿用那次的结论，没有重审。\n【否决类别：会亏钱】", "", id="private-prefix"),
    *((bad, "") for bad in ("会亏钱，越硬线。", "【否决类别：】", f"【否决类别：会亏钱、{SECRET}】", "【否决类别：会亏钱，越硬线】", "【否决类别：会亏钱", "不是【否决类别：会亏钱】"))])
def test_kinds(mark, kinds):
    # 只公开开头那一格里的标准类别，照固定的顺序写。通过的不写类别。
    for light, tail in (("failure", f"否决理由：{kinds}。细节" if kinds else "军师没按格式选否决类别。理由"), ("success", "理由")):
        call = Hub()
        pending.send(call, "7", HEAD, light, mark + SECRET)
        assert [post["output"]["summary"] for post in call.posts] == [f"军师的独审结论。{tail}在本机的审查记录里，不公开。"]


@pytest.mark.parametrize("job,change", [
    # 读完检查一看，头换了、关了、改成草稿、不是自己人的、分叉来的；头提交是别的 PR 的。
    *((("7", HEAD, "success", "原话"), {"then": then}) for then in ({"head": at(NEXT)}, {"draft": True}, {"user": None}, {"head": at(HEAD, {"id": 2})}, {"base": {"ref": "别的", "repo": {"id": 1}}})),
    (("9", HEAD, "success", "原话"), {}), (("8", HEAD, "success", "原话"), {}),
    # 已发过同样的也要先对来源。
    (("8", HEAD, "success", "原话"), {"runs": [CI, PASS]}),
    # ci 没跑、没跑完、红了、重跑又红、冒名的绿。否决也要等 ci。
    *((("7", HEAD, light, "原话"), {"runs": runs}) for light in ("success", "failure") for runs in ([], [(*CI[:2], None)], [RED], [CI, RED], [("ci", "someone", "success")])),
    # 已有相反的结论。没有结论，没有原话。
    (("7", HEAD, "success", "原话"), {"runs": [CI, VETO]}), (("7", HEAD, "failure", "原话"), {"runs": [CI, PASS]}),
    (("7", HEAD, "", "原话"), {}), (("7", HEAD, "neutral", "原话"), {}), (("7", HEAD, "success", " \n"), {})])
def test_send_refused(job, change):
    call = Hub(**change)
    with pytest.raises((ValueError, KeyError)): pending.send(call, *job)
    assert call.posts == []


@pytest.mark.parametrize("runs,early", [([], True), ([(*CI[:2], None)], True), ([CI, (*CI[:2], None)], True), ([RED], False)])
def test_send_early(runs, early):
    # 没出结果的过会儿再发，红了的不用再发，两样分得开。
    with pytest.raises(ValueError) as said: pending.send(Hub(runs), "7", HEAD, "success", "原话")
    assert (type(said.value) is pending.Early) == early


@pytest.mark.parametrize("change", [{"fault": "没发到"}, {"app": "someone"}, {"fault": "错头"}])
def test_send_unproven(change):
    # 没发到、发成了别的 App 的、落在别的提交上，都不算发了，当场也不重发。
    call = Hub(**change)
    with pytest.raises(ValueError, match="待核"): pending.send(call, "7", HEAD, "success", SECRET)
    assert len(call.posts) == 1


@pytest.mark.parametrize("verdict,mark,expected,tail", [
    ("否决", "【否决类别：会亏钱、证据不成立】\n", "failure", "否决理由：会亏钱、证据不成立。细节"),
    ("通过", "", "success", "理由")])
def test_veto_reason(tmp_path, monkeypatch, verdict, mark, expected, tail):
    # 同一头提交补发时台账已把换行压成空格。两次都不带原话，只有否决写类别。
    call, prompts = Hub(fault="没发到"), []
    def invoke(args, source, log, *rest, **kw):
        prompts.append(source.read_text())
        out = {"next": 1, "checkpoint": mark + SECRET, "stop": "", "check": "", "verdict": verdict}
        log.write_text(json.dumps({"type": "result", "cwd": str(tmp_path), "structured_output": out}))
        return 0
    monkeypatch.setattr(dispatch, "invoke", invoke)
    monkeypatch.setattr(dispatch, "git", lambda where, env, *args: HEAD if args == ("rev-parse", "HEAD") else "")
    monkeypatch.setattr(dispatch, "send", lambda host, env, job, light, why: pending.send(call, *job, light, why))
    (tmp_path/"online").mkdir()
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path), "junshi-shencha": ["假"]}))
    assert "待核" in dispatch.counsel("7", HEAD, state=tmp_path)
    call.fault = ""
    assert dispatch.counsel("7", HEAD, state=tmp_path) == ""
    assert [(post["conclusion"], post["output"]["summary"]) for post in call.posts] == [(expected, f"军师的独审结论。{tail}在本机的审查记录里，不公开。")] * 2
    # 只起了一次会话。教军师的写法，这边全认得。
    assert len(prompts) == 1 and f"【否决类别：{'、'.join(pending.KINDS)}】" in prompts[0]


@pytest.fixture
def github(tmp_path, monkeypatch):
    # 假身份、假私钥、假 GitHub。asked 是依次问了什么，replies 是仓库里各条路由的回答。
    (tmp_path/"private").mkdir()
    (tmp_path/"identities.json").write_text(json.dumps({"junshi": {"app": 1, "installation": 2}, "dajiangjun": {"app": 3, "installation": 4}, "yushi": {"app": 5, "installation": 6}}))
    for name in ("junshi", "dajiangjun", "yushi"):
        pem = tmp_path/f"private/{name}.pem"
        pem.write_text(name + "假私钥")
        pem.chmod(0o600)
    def encode(claims, key, algorithm):
        return {("1", "junshi假私钥"): "签名", ("3", "dajiangjun假私钥"): "大将军签名", ("5", "yushi假私钥"): "御史签名"}[claims["iss"], key.decode()]
    asked, replies = [], {}
    def ask(auth, route, method="GET", data=None, ok=(200,)):
        asked.append((auth, method, route, data))
        if route == "/app/installations/2/access_tokens": return {"token": "短令牌", "permissions": {"checks": "write"}}
        if route == "/app/installations/4/access_tokens":
            return {"token": "queue-token" if "merge_queues" in data["permissions"] else "writer-token", "permissions": data["permissions"]}
        if route == "/app/installations/6/access_tokens": return {"token": "御史令牌", "permissions": data["permissions"]}
        if route == "/installation/token": return None
        reply = replies[route.removeprefix(f"/repos/{app.REPO}/")]
        return reply(auth, route, method, data, ok) if callable(reply) else reply
    monkeypatch.setattr(app, "STATE", tmp_path)
    monkeypatch.setattr(app, "ask", ask)
    monkeypatch.setitem(sys.modules, "jwt", types.SimpleNamespace(encode=encode))
    return asked, replies


MADE = {"number": 5, "id": 6, "html_url": "网址", "user": {"login": "lianghua-junshi[bot]"}}
DRAFT, READY = "convertPullRequestToDraft", "markPullRequestReadyForReview"


def changed(verb, number, draft):
    return {verb: {"pullRequest": {"number": number, "isDraft": draft}}}


@pytest.mark.parametrize("args,route,data,said", [
    (["perm"], None, None, '{"checks": "write"}'), (["get", "pulls/7"], "pulls/7", None, '{"node_id": "点"}'),
    (["issue", "题"], "issues", {"title": "题", "body": "正文"}, "5 网址"), (["comment", "7"], "issues/7/comments", {"body": "正文"}, "5 网址"),
    (["pr", "分支", "题"], "pulls", {"title": "题", "head": "分支", "base": "main", "body": "正文"}, "5 网址"),
    (["pr", "分支", "题", "底"], "pulls", {"title": "题", "head": "分支", "base": "底", "body": "正文"}, "5 网址"),
    (["草稿", "7"], "/graphql", DRAFT, changed(DRAFT, 7, True)), (["转正", "7"], "/graphql", READY, changed(READY, 7, False))])
def test_app(github, monkeypatch, capsys, args, route, data, said):
    # 三份旧脚本的用法都在。令牌用完就撤，钥匙和令牌都不打印。
    asked, replies = github
    replies.update({"pulls/7": {"node_id": "点"}, "issues": MADE, "issues/7/comments": MADE, "pulls": MADE})
    if route == "/graphql": replies[route] = {"data": said}
    monkeypatch.setattr(sys, "stdin", io.StringIO("正文"))
    app.main(*args)
    out = capsys.readouterr().out
    assert out == f"{said}\n" if route == "/graphql" else out.startswith(said)
    assert not any(word in out for word in ("私钥", "签名", "短令牌"))
    assert asked[0][0] == "签名" and asked[-1][:3] == ("短令牌", "DELETE", "/installation/token") and len(asked) == 2 + bool(route) + (route == "/graphql")
    if route:
        auth, _, last, sent = asked[-2]
        assert (auth, last) == ("短令牌", route if route == "/graphql" else f"/repos/{app.REPO}/{route}")
        assert data in sent["query"] and sent["variables"] == {"i": "点"} if route == "/graphql" else sent == data


def test_app_yushi(github, monkeypatch, capsys):
    # 御史用自己的名字写评论，令牌只领读和写评论的权限，用完就撤。
    asked, replies = github
    replies["issues/7/comments"] = MADE
    monkeypatch.setattr(sys, "stdin", io.StringIO("正文"))
    app.main("御史", "7")
    assert capsys.readouterr().out.startswith("5 网址")
    assert [row[:3] for row in asked] == [("御史签名", "POST", "/app/installations/6/access_tokens"), ("御史令牌", "POST", f"/repos/{app.REPO}/issues/7/comments"), ("御史令牌", "DELETE", "/installation/token")]
    assert asked[0][3]["permissions"] == {"issues": "write", "pull_requests": "write", "metadata": "read"}


@pytest.mark.parametrize("way,reply", [
    ("草稿", {"errors": [{"message": "拒绝"}]}), ("转正", {"errors": [{"message": "拒绝"}], "data": changed(READY, 7, False)}),
    ("草稿", None), ("转正", {}), ("草稿", {"data": None}), ("转正", {"data": {READY: None}}),
    ("草稿", {"data": {DRAFT: {"pullRequest": None}}}), ("转正", {"data": {READY: {"pullRequest": {"number": 7}}}}),
    ("草稿", {"data": changed(DRAFT, 8, True)}), ("转正", {"data": changed(READY, 7, True)}),
    ("草稿", {"data": changed(DRAFT, 7, 1)}), ("转正", {"data": changed(READY, 7, 0)})])
def test_app_draft_failed(github, capsys, way, reply):
    # HTTP 200 也可能没改成。不能报成功，也不能重发。
    asked, replies = github
    replies.update({"pulls/7": {"node_id": "点"}, "/graphql": reply})
    error, why = (RuntimeError, "GraphQL") if reply and reply.get("errors") else (ValueError, "未确认")
    with pytest.raises(error, match=why): app.main(way, "7")
    assert capsys.readouterr().out == ""
    assert len(asked) == 4 and asked[-2][1:3] == ("POST", "/graphql") and asked[-1][:3] == ("短令牌", "DELETE", "/installation/token")


@pytest.fixture
def ready(github, monkeypatch, tmp_path):
    asked, replies = github
    replies["/app"] = {"slug": app.WRITER}
    replies["pulls/7"] = {"state": "open", "draft": False, "head": at(HEAD), "base": {"ref": "main"}, "changed_files": 1, "node_id": "点"}
    replies["pulls/7/files?per_page=100&page=1"] = [file("README.md")]
    replies["/graphql"] = {"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "队"}}}}
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    waits = []
    monkeypatch.setattr(app.time, "sleep", waits.append)
    def run(*, runs=(CI,), light="success", fault=""):
        call = Hub(runs, fault=fault)
        read = app.App.call
        def send(self, route, *args):
            assert self.name == "junshi"
            return read(self, route, *args) if route.startswith("pulls/7") else call(route, *args)
        monkeypatch.setattr(app.App, "call", send)
        monkeypatch.setattr(sys, "stdin", io.StringIO(SECRET))
        app.main("7", HEAD, light)
        return call.posts
    return types.SimpleNamespace(run=run, waits=waits, asked=asked, replies=replies)


@pytest.mark.parametrize("runs,code", [([CI], None), ([(*CI[:2], None)], 75)])
def test_app_sends(ready, runs, code):
    # 发结论的参数和标准输入原样接上。ci 没出结果退 75，令牌照样撤。
    if code:
        with pytest.raises(SystemExit) as left: ready.run(runs=runs)
        assert left.value.code == code and len(ready.asked) == 2
    else:
        assert [post["conclusion"] for post in ready.run(runs=runs)] == ["success"]
        posts = [r for r in ready.asked if r[1] == "POST"]
        assert posts[1] == ("大将军签名", "POST", "/app/installations/4/access_tokens",
                            {"repositories": ["trader"], "permissions": {"contents": "write", "pull_requests": "write", "metadata": "read", "merge_queues": "write"}})
        assert len(posts) == 3 and posts[2][:3] == ("queue-token", "POST", "/graphql")
        query = posts[2][3]
        assert "enqueuePullRequest" in query["query"] and "expectedHeadOid:$h" in query["query"] and query["variables"] == {"p": "点", "h": HEAD}
        assert [r[0] for r in ready.asked if r[1] == "DELETE"] == ["queue-token", "短令牌"]
    assert not ready.waits and ready.asked[-1][1] == "DELETE"


@pytest.mark.parametrize("name", ["ops/backup.py", ".github/recheck.py", "ops/research/整圈.py"])
def test_autoqueue_without_deploy(ready, name):
    ready.replies["pulls/7/files?per_page=100&page=1"] = [file(name)]
    ready.run()
    assert any(row[2] == "/graphql" for row in ready.asked)


def test_no_self_review(ready, tmp_path):
    (tmp_path/"online").mkdir()
    (tmp_path/"online/军师写-7").touch()
    with pytest.raises(ValueError, match="军师写过"): ready.run()


def test_rename_material():
    assert not pending.guarded([file("ops/research/料/新.py", "renamed", previous_filename="tests/research/x.py")])
    assert pending.guarded([file("tests/research/x.py", "renamed", previous_filename="ops/research/料/旧.py")])


def test_late_counterexample(ready, monkeypatch):
    monkeypatch.setattr(app, "unresolved", lambda n, h: (n, h) == (7, HEAD))
    ready.replies["/graphql"] = {"data": {"dequeuePullRequest": {"mergeQueueEntry": {"id": "队"}}}}
    app.dequeue(7, OLD)
    app.dequeue(7, HEAD)
    queries = [req[3] for req in ready.asked if req[2] == "/graphql"]
    assert len(queries) == 1 and "dequeuePullRequest" in queries[0]["query"] and queries[0]["variables"]["p"] == "点"


def test_stand_receipt(ready, tmp_path, monkeypatch):
    (tmp_path/"online").mkdir(exist_ok=True)
    pending.written(tmp_path, "7").touch()
    why = pending.STAND + "看过"
    monkeypatch.setattr(sys.modules[__name__], "SECRET", why)
    for who, head in (("", HEAD), ("御史", OLD)):
        dispatch.enter(tmp_path, who, "7", head, "success", why)
        with pytest.raises(ValueError, match="回执"): ready.run()
    dispatch.enter(tmp_path, "御史", "7", HEAD, "success", why)
    assert ready.run()[0]["conclusion"] == "success"


@pytest.mark.parametrize("path", [f"活/审-7-{HEAD}-0.json", f"待驳/审-7-{HEAD}.json"])
def test_app_waits_for_yushi(ready, tmp_path, path):
    # 御史交了还没重放的反例，结论照发，不自动入队，等大将军清完。
    ready.replies["pulls/7/files?per_page=100&page=1"] = [file("ops/backup.py")]
    report = tmp_path/"策略库/御史"/path
    report.parent.mkdir(parents=True); report.touch()
    assert [post["conclusion"] for post in ready.run()] == ["success"] and not any("graphql" in r[2] for r in ready.asked)


@pytest.mark.parametrize("options,pr,touched", [
    ({"light": "failure"}, {}, None), ({"runs": [CI, PASS]}, {}, None), ({"fault": "CI又红"}, {}, None),
    ({}, {"draft": True}, None), ({}, {"head": at(NEXT)}, None),
    ({}, {}, file("ops/compose.yaml")), ({}, {}, file("ops/risk/halt.py")), ({}, {}, file("user_data/strategies/P01.py", "added")),
    ({}, {}, file("README.md", "renamed", previous_filename="ops/deploy/deploy.sh"))])
def test_no_autoqueue(ready, options, pr, touched):
    # 转草稿、换头、第二页才看到要换版的文件，都不拿入队令牌。旧绿灯不重复入队。
    ready.replies["pulls/7"].update(pr)
    if touched:
        ready.replies["pulls/7"]["changed_files"] = 101
        ready.replies["pulls/7/files?per_page=100&page=1"] *= 100
        ready.replies["pulls/7/files?per_page=100&page=2"] = [touched]
    ready.run(**options)
    assert not ready.waits and not any(row[0] == "大将军签名" for row in ready.asked)


@pytest.mark.parametrize("end", ["成功", "用完三次", "超时", "漏页"])
def test_queue_retry(ready, tmp_path, monkeypatch, end):
    success, clock = ready.replies["/graphql"], [0]
    monkeypatch.setattr(app.time, "monotonic", lambda: clock[0])
    if end == "漏页": ready.replies["pulls/7"]["changed_files"] = 2
    def retry(*_):
        if end == "超时": clock[0] = 59
        if not ready.waits: raise TimeoutError(SECRET)
        if len(ready.waits) == 1: return success | {"errors": [{"type": "INTERNAL", "message": SECRET}]}
        return success if end == "成功" else {"data": {"enqueuePullRequest": None}}
    ready.replies["/graphql"] = retry
    assert len(ready.run()) == 1  # 结论不重发
    assert ready.waits == ([] if end == "超时" else [5, 5])
    assert len([row for row in ready.asked if row[2] == "/graphql"]) == {"超时": 1, "漏页": 0}.get(end, 3)
    panel = tmp_path/"明山看板.md"
    assert panel.exists() == (end != "成功")
    if panel.exists():
        assert "PR #7" in panel.read_text() and (tmp_path/"wake").exists()
        assert not any(word in panel.read_text() for word in (SECRET, "queue-token", "签名"))


def test_queue_deadline(monkeypatch):
    # 真计时器、假网络。已花掉的时间不能再分给下一个连接。
    monkeypatch.setattr(app, "ask", lambda: app.time.sleep(5))
    timed = app.App(until=app.time.monotonic()+.05)
    with pytest.raises(TimeoutError): timed.request()
    with pytest.raises(TimeoutError): timed.request()


@pytest.mark.parametrize("status,error,wait", [
    (401, {}, []), (403, {}, []), (429, {}, []), (429, None, []), (503, {}, [5, 5]), (503, {"Retry-After":"120"}, []),
    (200, {"type":"FORBIDDEN"}, []), (200, {"type":"RATE_LIMITED"}, []),
    (200, {"type":"UNPROCESSABLE","message":"Pull request is not mergeable"}, []),
    (200, {"extensions":{"code":"UNAUTHORIZED"}}, []), (200, {"type":"INTERNAL"}, [5, 5])])
def test_queue_refusal(ready, monkeypatch, tmp_path, status, error, wait, request_api=app.ask):
    # 真解析、假连接。平台明确拒绝不换令牌重试，临时网络问题仍可重试。
    def body():
        if error is None: raise TimeoutError
        return json.dumps({"errors":[error], "message":SECRET}).encode()
    reply = types.SimpleNamespace(status=status, read=body, getheader=(error or {}).get)
    conn = types.SimpleNamespace(request=lambda *_: None, getresponse=lambda: reply, close=lambda: None)
    monkeypatch.setattr(app.http.client, "HTTPSConnection", lambda *args, **kwargs: conn)
    ready.replies["/graphql"] = request_api
    assert len(ready.run()) == 1 and ready.waits == wait
    assert len([row for row in ready.asked if row[2] == "/graphql"]) == 1 + len(wait)
    assert "PR #7" in (tmp_path/"明山看板.md").read_text()


@pytest.mark.parametrize("args", [["不认识"], ["7", HEAD, "neutral"], ["合并", "7"]])
def test_app_refuses(github, monkeypatch, args):
    monkeypatch.setattr(sys, "stdin", io.StringIO("原话"))
    with pytest.raises((SystemExit, KeyError)): app.main(*args)
    assert not [row for row in github[0][1:-1] if row[1] == "POST"]


def test_app_key(github, tmp_path):
    # 私钥别人能读，就不用它。
    (tmp_path/"private/junshi.pem").chmod(0o644)
    with pytest.raises(RuntimeError, match="权限"): app.main("perm")
    assert github[0] == []


BRANCH = "work/a+b"
QUERY = "pulls?state=open&base=main&head=mingshan-quant%3Awork%2Fa%2Bb"
HEADER = "Authorization: Basic " + base64.b64encode(b"x-access-token:writer-token").decode()


@pytest.fixture
def writing(github, tmp_path, monkeypatch):
    # 真工作树和本地裸仓。只把固定的 HTTPS 目标换成本地路径，拒绝其余传输。
    root, tree, far = (tmp_path/name for name in ("root", "tree", "far"))
    run = subprocess.run
    def git(at, *args):
        env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file"}
        return run(["git", "-c", "user.name=t", "-c", "user.email=t", *args], env=env, cwd=at, check=True, capture_output=True, text=True).stdout.strip()
    git(tmp_path, "init", "-q", "-b", "main", str(root))
    git(root, "commit", "--allow-empty", "-qm", "底")
    git(root, "worktree", "add", "-qb", BRANCH, str(tree))
    git(tree, "commit", "--allow-empty", "-qm", "头")
    git(tmp_path, "init", "--bare", "-q", str(far))
    url = "https://github.com/mingshan-quant/trader.git"
    git(tree, "config", "url.file:///不存在.insteadOf", str(far))
    hook = root/".git/hooks/pre-push"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o700)
    def local(args, *, env, **kw):
        assert "GIT_TRACE_CURL" not in env and not any(word in str(args) for word in ("writer-token", HEADER.split()[-1]))
        if "push" in args:
            assert url in args and env["AUTH"] == HEADER and "--config-env=http.extraHeader=AUTH" in args
            args = [str(far) if arg == url else arg for arg in args]
        else: assert HEADER not in env.values()
        return run(args, env=env | {"GIT_ALLOW_PROTOCOL": "file"}, **kw)
    monkeypatch.setattr(subprocess, "run", local)
    monkeypatch.setenv("GIT_TRACE_CURL", "1")
    monkeypatch.chdir(tree)
    head = git(tree, "rev-parse", "HEAD")
    made = MADE | {"user": {"login": "lianghua-dajiangjun[bot]"}, "base": {"ref": "main"},
                   "head": {"ref": BRANCH, "sha": head, "repo": {"full_name": app.REPO}}}
    github[1].update({"/app": {"slug": "lianghua-dajiangjun"}, QUERY: [], "pulls": made})
    monkeypatch.setattr(sys, "stdin", io.StringIO("正文\n第二行"))
    return git, root, tree, far, made


def test_app_write(writing, github, capsys):
    git, _, _, far, made = writing
    asked, replies = github
    scope = {"repositories": ["trader"], "permissions": {"contents": "write", "pull_requests": "write", "metadata": "read"}}
    token = ("大将军签名", "POST", "/app/installations/4/access_tokens", scope)
    create = ("writer-token", "POST", f"/repos/{app.REPO}/pulls", {"head": BRANCH, "base": "main", "title": "题", "body": "正文\n第二行"})
    for _ in range(2):
        app.main("写作", BRANCH, "题")
        assert git(far, "show-ref") == f"{made['head']['sha']} refs/heads/{BRANCH}"
        assert asked[-1][:3] == ("writer-token", "DELETE", "/installation/token")
        replies[QUERY] = [made]  # 上次开成了，交回前中断
    assert [row for row in asked if row[1] == "POST"] == [token, create, token]
    out = capsys.readouterr()
    assert out.out == "5 网址 lianghua-dajiangjun[bot]\n" * 2 and not out.err


@pytest.mark.parametrize("file,text,ok", [("README.md", "话", True), ("ops/research/料/新.py", "", True), ("ops/risk/halt.py", "", False), ("AGENTS.md", "", False), ("ops/research/登记.json", '{"独验": {"甲": 1}}', False), ("ops/research/登记.json", '{"开发": {"甲": 1}}', True)])
def test_app_write_by_junshi(writing, github, tmp_path, monkeypatch, file, text, ok):
    # 军师临时写的，开成就记下号，以后归御史审。碰真钱、规矩、派工和独验的，推都不推。
    git, root, tree, far, made = writing
    for name, said in ("ops/research/登记.json", "{}"), (file, text):
        (tree/name).parent.mkdir(parents=True, exist_ok=True)
        (tree/name).write_text(said)
        git(tree, "add", name)
        git(tree, "commit", "-qm", name)
        if said == "{}": git(root, "update-ref", "refs/remotes/origin/main", git(tree, "rev-parse", "HEAD"))
    made["head"]["sha"] = git(tree, "rev-parse", "HEAD")
    monkeypatch.setenv("JUNSHI", "1")
    (tmp_path/"online").mkdir(exist_ok=True)
    if ok:
        made.update(draft=True, node_id="点")
        def promote(*args):
            assert (tmp_path/"online/军师写-5").exists()
            return {"data": changed(READY, 5, False)}
        github[1].update({"pulls/5": made, "/graphql": promote})
        app.main("写作", BRANCH, "题")
        assert next(d for _, m, r, d in github[0] if m == "POST" and r.endswith("/pulls"))["draft"] and any(r == "/graphql" for _, _, r, _ in github[0])
        (tmp_path/"online/军师写-5").unlink()
        github[1][QUERY] = [made]
        run = subprocess.run
        def lost(args, **kwargs):
            result = run(args, **kwargs)
            if "push" in args: raise TimeoutError
            return result
        monkeypatch.setattr(subprocess, "run", lost)
        with pytest.raises(TimeoutError): app.main("写作", BRANCH, "题")
    else:
        with pytest.raises(ValueError, match="军师写过的"): app.main("写作", BRANCH, "题")
    assert (tmp_path/"online/军师写-5").exists() == ok == bool(git(far, "for-each-ref")) == any("/pulls" in row[2] and row[1] == "POST" for row in github[0])
    # 开成以后换大将军接着推，照样不许。
    monkeypatch.delenv("JUNSHI")
    github[1][QUERY] = [made]
    (tmp_path/"online/军师写-5").touch()
    if not ok:
        with pytest.raises(ValueError, match="军师写过的"): app.main("写作", BRANCH, "题")


@pytest.mark.parametrize("key", ["独验", "独验登记", "真钱", "已揭区间", "说明", "规则基线", "留样", "加仓线", "撤下线", "原因", "开发"])
def test_send_exams(key, monkeypatch, tmp_path):
    # 独验和实盘规则交军师，开发记录和索引备注照样能交御史。
    row = {"策略索引":{"甲":{key:"改"}}} if key in ("加仓线", "撤下线", "原因") else {key:[1]}
    call = Hub()
    def hub(route, *args, **kwargs):
        return [file("ops/research/登记.json")] if route.startswith("pulls/7/files") else call(route, *args, **kwargs)
    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 0, {"fetch":"", "merge-base":OLD, "show":json.dumps(row if args[-1].startswith(HEAD) else {})}[args[1]])
    monkeypatch.setattr(pending.subprocess, "run", run)
    if key not in ("开发", "原因"):
        with pytest.raises(ValueError, match="军师"): pending.send(hub, "7", HEAD, "success", pending.STAND + "通过")
        assert not call.posts
    else: assert pending.send(hub, "7", HEAD, "success", pending.STAND + "通过")


def test_app_write_refused(writing, github, monkeypatch):
    git, root, tree, far, _ = writing
    for at, branch in ((root, "main"), (tree, "别的"), (tree, "+main:main")):
        monkeypatch.chdir(at)
        with pytest.raises(ValueError): app.main("写作", branch, "题")
    assert github[0] == []
    github[1]["/app"]["slug"] = "lianghua-junshi"
    with pytest.raises(ValueError): app.main("写作", BRANCH, "题")
    assert not git(far, "for-each-ref") and not any(row[1] == "POST" for row in github[0])


def test_app_write_no_force(writing, github, capsys):
    git, _, tree, far, made = writing
    app.main("写作", BRANCH, "题")
    github[0].clear()
    git(tree, "commit", "--allow-empty", "--amend", "-qm", "换头")
    with pytest.raises(subprocess.CalledProcessError) as failed: app.main("写作", BRANCH, "题")
    assert git(far, "rev-parse", BRANCH) == made["head"]["sha"]
    assert github[0][-1][1] == "DELETE" and not any("/pulls" in row[2] and row[1] == "POST" for row in github[0])
    out = capsys.readouterr()
    assert not any(word in str(failed.value) + out.out + out.err for word in ("writer-token", HEADER.split()[-1]))


def test_app_imports_its_own_tree(tmp_path):
    # 站在别的目录里起，也只用它自己那棵树的代码，不用当前目录那份。
    (tmp_path/"ops").mkdir()
    (tmp_path/"ops/__init__.py").write_text("raise SystemExit('用了当前目录的')")
    script = Path(app.__file__).resolve()
    done = subprocess.run([sys.executable, "-IB", "-c", f"import runpy; m = runpy.run_path({str(script)!r}); print(m['pending'].__file__)"], cwd=tmp_path, capture_output=True, text=True)
    assert Path(done.stdout.strip()) == script.with_name("pending.py"), done.stderr


MAIN, ONE, TWO = "d" * 40, "e" * 40, "f" * 40


def queue(rows, heads, verdicts, ci="success"):
    # 假 GitHub 的合并队列。rows 是排着的：PR 号、合好的提交、两个上家。heads 是各 PR 现在的头，verdicts 是哪些提交上已有军师的结论。
    posts = []
    def call(route, method="GET", data=None, ok=(200,)):
        if method == "POST":
            posts.append((data["head_sha"], data["conclusion"]))
            return {}
        if route == "git/matching-refs/heads/gh-readonly-queue/main/":
            return [{"ref": f"refs/heads/gh-readonly-queue/main/pr-{number}-{parents[0]}", "object": {"sha": sha}} for number, sha, parents in rows]
        if route.startswith("pulls?"):
            return [] if not route.endswith("page=1") else [{"number": n, "user": {"login": "lianghua-junshi[bot]"}, "head": at(sha), "base": {"ref": "main", "repo": {"id": 1}}} for n, sha in heads.items()]
        sha = route.split("/")[1]
        if route.endswith("/check-runs?per_page=100"):
            checks = [{"id": 1, "name": "junshi-shencha", "app": {"slug": "lianghua-junshi"}, "conclusion": verdicts[sha]}] if sha in verdicts else []
            return {"check_runs": checks + [{"id": 2, "name": "ci", "app": {"slug": "github-actions"}, "conclusion": ci}]}
        return {"sha": MAIN} if sha == "main" else {"parents": [{"sha": up} for number, own, parents in rows if own == sha for up in parents]}
    return call, posts


@pytest.mark.parametrize("rows,heads,verdicts,posted", [
    ([], {7: HEAD}, {HEAD: "success"}, []),  # 没开队列，或没人排
    ([(7, ONE, [MAIN, HEAD])], {7: HEAD}, {HEAD: "success"}, [ONE]),
    ([(7, ONE, [MAIN, HEAD])], {7: HEAD}, {HEAD: "success", ONE: "success"}, []),  # 补过的不重发
    ([(7, ONE, [MAIN, HEAD])], {7: HEAD}, {}, []),  # 没审过
    ([(7, ONE, [MAIN, HEAD])], {7: HEAD}, {HEAD: "failure"}, []),
    ([(7, ONE, [MAIN, HEAD])], {7: NEXT}, {HEAD: "success", NEXT: "success"}, []),  # 带进来的是旧头
    ([(7, ONE, [MAIN, HEAD])], {}, {HEAD: "success"}, []),  # 关了，或是外人的
    ([(7, ONE, [OLD, HEAD])], {7: HEAD}, {HEAD: "success"}, []),  # 接着的不是主线
    ([(7, ONE, [MAIN])], {7: HEAD}, {HEAD: "success"}, []),  # 压成一个提交的，看不出带进来的是哪个头
    # 两个排成一串，名单里后一个写在前头。前一个没审过，后一个也不补。
    ([(8, TWO, [ONE, NEXT]), (7, ONE, [MAIN, HEAD])], {7: HEAD, 8: NEXT}, {HEAD: "success", NEXT: "success"}, [ONE, TWO]),
    ([(8, TWO, [ONE, NEXT]), (7, ONE, [MAIN, HEAD])], {7: HEAD, 8: NEXT}, {NEXT: "success"}, []),
    # 合好的提交上已经有否决，不盖掉，接在它后面的也不补。
    ([(8, TWO, [ONE, NEXT]), (7, ONE, [MAIN, HEAD])], {7: HEAD, 8: NEXT}, {HEAD: "success", NEXT: "success", ONE: "failure"}, []),
])
def test_vouch(rows, heads, verdicts, posted):
    call, posts = queue(rows, heads, verdicts)
    def plain(sha, parents):
        assert (sha, parents) in [(own, up) for _, own, up in rows]
        return True
    assert len(pending.vouch(call, plain)) == len(posted) and posts == [(sha, "success") for sha in posted]
    posts.clear()
    assert pending.vouch(call, lambda *_: False) == posts == []  # 内容对不上，一个也不补


def test_vouch_waits_for_yushi(tmp_path, monkeypatch):
    # 第一份排进去以后御史才交，第一份哪怕已经绿了也不替后面补发。
    monkeypatch.setattr(app, "STATE", tmp_path)
    (tmp_path/"host.json").write_text(json.dumps({"root":str(tmp_path)}))
    live = tmp_path/f"策略库/御史/活/审-7-{HEAD}-0.json"
    live.parent.mkdir(parents=True)
    verdicts = {HEAD: "success", NEXT: "success"}
    for ci in (None, "failure"):
        wait, sent = queue([(7, ONE, [MAIN, HEAD])], {7: HEAD}, verdicts, ci)
        assert not pending.vouch(wait, lambda *_: True, app.unresolved) and not sent
    call, posts = queue([(7, ONE, [MAIN, HEAD]), (8, TWO, [ONE, NEXT])], {7: HEAD, 8: NEXT}, verdicts)
    saved = tmp_path/f"策略库/御史/待驳/审-7-{HEAD}.json"
    saved.parent.mkdir(); saved.touch()
    assert not pending.vouch(call, lambda *_: True, app.unresolved) and not posts
    done = saved.parent.parent/"做过"/saved.name
    done.parent.mkdir(); done.touch()  # 完成落盘后断电，待驳尚未删
    assert not app.unresolved(7, HEAD)
    done.unlink()
    saved.rename(saved.with_name(f"审-7-{OLD}.json"))
    def plain(sha, parents):
        if sha == TWO: live.touch()
        return True
    assert pending.vouch(call, plain, app.unresolved) == [7] and posts == [(ONE, "success")]
    verdicts[ONE] = "success"
    late = []
    assert not pending.vouch(call, plain, app.unresolved, lambda n, h: late.append((n, h)))
    assert late == [(7, HEAD)]
    live.unlink()
    assert pending.vouch(call, lambda *_: True, app.unresolved) == [8]


def test_vouch_reads_what_was_merged(tmp_path, monkeypatch):
    # 真 git。自动合出来的才补；夹带一个文件、少合一个文件、上家写反的，都不补。
    monkeypatch.setattr(pending, "__file__", str(tmp_path/"host/ops/dispatch/pending.py"))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    def git(at, *args): return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *args], cwd=at, check=True, capture_output=True, text=True).stdout.strip()
    def commit(name, text):
        (far/name).write_text(text)
        git(far, "add", "-A")
        git(far, "commit", "-qm", name)
        return git(far, "rev-parse", "HEAD")
    far = tmp_path/"far"
    far.mkdir()
    git(far, "init", "-q", "-b", "main")
    git(far, "config", "uploadpack.allowAnySHA1InWant", "true")
    old = commit("a", "1")
    git(tmp_path, "clone", "-q", str(far), "host")
    main = commit("b", "1")
    git(far, "checkout", "-q", "-b", "pr", old)
    head = commit("c", "1")
    tree = git(far, "merge-tree", "--write-tree", main, head)
    git(far, "read-tree", tree)
    git(far, "update-index", "--add", "--cacheinfo", "100644", git(far, "hash-object", "-w", "a"), "夹带")
    trees = {"对": tree, "夹带": git(far, "write-tree"), "少合": git(far, "rev-parse", main + "^{tree}")}
    made = {name: git(far, "commit-tree", one, "-p", main, "-p", head, "-m", "合") for name, one in trees.items()}
    assert {name: pending.plain(sha, [main, head]) for name, sha in made.items()} == {"对": True, "夹带": False, "少合": False}
    assert not pending.plain(made["对"], [head, main]) and not (tmp_path/"host/.git/FETCH_HEAD").exists()
    with pytest.raises(subprocess.CalledProcessError): pending.plain("0" * 40, [main, head])  # 取不到要抛错，不当成内容不对


@pytest.mark.parametrize("step,code", [("show", 128), ("rev-parse", 128), ("merge-tree", 128), ("merge-tree", 1)])
def test_vouch_git_failure(monkeypatch, step, code):
    # 取回后只有 merge-tree 返回 1 是合并冲突。读错要交给入口报，哪种都不补发。
    call, posts = queue([(7, ONE, [MAIN, HEAD])], {7: HEAD}, {HEAD: "success"})
    def run(args, **kw):
        out = {"fetch": "", "show": f"{MAIN} {HEAD}", "merge-tree": TWO, "rev-parse": TWO}
        result = subprocess.CompletedProcess(args, code if args[1] == step else 0, out[args[1]])
        if kw.get("check"): result.check_returncode()
        return result
    monkeypatch.setattr(pending.subprocess, "run", run)
    if code == 1:
        assert pending.vouch(call) == []
    else:
        with pytest.raises(subprocess.CalledProcessError) as failed: pending.vouch(call)
        assert (failed.value.cmd[1], failed.value.returncode) == (step, code)
    assert posts == []


@pytest.mark.parametrize("cut", ["git/", "pulls?"])
def test_vouch_when_github_is_down(cut):
    # 读队列或随后读 PR 失败，都交给入口报错。
    call, _ = queue([(7, ONE, [MAIN, HEAD])], {7: HEAD}, {HEAD: "success"})
    def down(route, *more):
        if route.startswith(cut): raise OSError("断了")
        return call(route, *more)
    with pytest.raises(OSError, match="断了"): pending.vouch(down)


@pytest.mark.parametrize("error", [OSError, ZeroDivisionError])
def test_vouch_does_not_block_the_list(github, monkeypatch, capsys, error):
    # 只有队列读不到，入口也要报错，待审名单照样出。
    answers = hub()
    def call(self, route):
        if route == f"git/matching-refs/{pending.QUEUE}": raise error("断了")
        return answers[route].pop(0)
    monkeypatch.setattr(app.App, "call", call)
    told = []
    monkeypatch.setattr(app, "add", lambda *args, **_: told.append(args[1]))
    (app.STATE/"host.json").write_text(json.dumps({"root": "看板"}))
    app.main()
    assert told == [f"合并队列没补发成 {error.__name__}"]
    out = capsys.readouterr()
    assert json.loads(out.out) == [[0, 8, NEXT], [2, 7, HEAD]] and f"{error.__name__} 断了" in out.err


# 假 agy：usage、login 照 plan.json 回，干活时记下参数和提示词，按提示词里的字挑交回什么。假墙只记一笔，照样起里面的命令。
AGY = """#!/bin/sh
exec "{python}" -B - "$@" <<'END_AGY'
import json, os, sys
from pathlib import Path
home, args = Path(os.environ["HOME"]), sys.argv[1:]
plan = json.loads((home/"plan.json").read_text())
if args[0] == "usage": sys.exit(print(json.dumps(plan["usage"])))
if args[0] == "login": sys.exit(plan.get("login", 0))
with (home/"calls").open("a") as out: print(json.dumps(args, ensure_ascii=False), file=out)
said = next((plan[k] for k, sign in dict(驳="先当它是错的", 代="这份归你审", 审="审 PR #", 硬线="「硬线」第", 接口="官方文档和更新日志", 料="没考过的数据").items() if sign in args[1]), None)
if isinstance(said, str): print(said, file=sys.stderr); sys.exit(1)
print("一句杂音", file=sys.stderr)
print(json.dumps(said if isinstance(said, dict) and "status" in said else {{"status": "SUCCESS", "usage": {{"total_tokens": 9}}, "structured_output": {{"条": said}} if isinstance(said, list) else said}}, ensure_ascii=False))
END_AGY
"""
WALL = '#!/bin/sh\necho "$@" >> "$0.log"\nwhile [ "$1" != -f ]; do shift; done; shift 2; exec "$@"\n'
TRUE, SMALL = "ops/risk/halt.py", "tests/新.py"


def git(where, *args): return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@a", *args], cwd=where, check=True, capture_output=True, text=True).stdout.strip()


def left(five=.9, week=.8, days=2.5):
    def bucket(key, share, seconds):
        reset = datetime.fromtimestamp(time.time() + seconds, timezone.utc)
        return {"id": key, "remaining_fraction": share, "reset_time": reset.isoformat()}
    buckets = [bucket("gemini-5h", five, 4 * 3600), bucket("gemini-weekly", week, days * 86400)]
    return {"command": {"data": {"groups": [{"name": "Gemini Models", "buckets": buckets}, {"name": "没有桶的"}]}}}


def row(say="反例", where="ops/risk/halt.py", run="test -f AGENTS.md"): return {"说": say, "在哪": where, "命令": run}


@pytest.fixture
def desk(tmp_path, monkeypatch):
    # 真 git，远端换成本地的裸仓库。PR 7 碰真钱，PR 8 不碰。
    monkeypatch.setenv("HOME", str(tmp_path))
    root, state, home, far = (tmp_path/x for x in ("repo", "state", "yushi", "far"))
    for folder in (root/"ops/research", root/"ops/risk", state/"online", home/".local/bin", home/"tmp"): folder.mkdir(parents=True)
    git(root, "init", "-q", "-b", "main")
    (root/"AGENTS.md").write_text("规矩")
    (root/"ops/research/登记.json").write_text('{"源": "old.example.com/a"}')
    (root/"明山看板.md").write_text("# 明山看板\n走到哪　x\n等明山的事　没有\n\n")
    git(root, "add", "AGENTS.md", "ops"); git(root, "commit", "-qm", "一")
    heads = {}
    for number, file in {7: TRUE, 8: SMALL}.items():
        git(root, "checkout", "-qb", f"pr{number}", "main")
        (root/file).parent.mkdir(exist_ok=True); (root/file).write_text("改")
        git(root, "add", file); git(root, "commit", "-qm", "改"); heads[number] = git(root, "rev-parse", "HEAD")
        git(root, "checkout", "-q", "main")
    git(tmp_path, "clone", "-q", "--bare", root, far)
    (tmp_path/".gitconfig").write_text(f'[url "{far}"]\n\tinsteadOf = https://github.com/mingshan-quant/trader.git\n[uploadpack]\n\tallowAnySHA1InWant = true\n')
    for file, text in {home/".local/bin/agy": AGY.format(python=sys.executable), tmp_path/"wall": WALL, tmp_path/"send": '#!/bin/sh\necho "$@" "$(cat)" >> "$0.log"\n[ ! -e "$0.early" ] || exit 75\n'}.items():
        file.write_text(text); file.chmod(0o700)
    host = {"root": str(root), "junshi-shencha": [str(tmp_path/"send")], "御史": "gemini-x"}
    read = Path.read_text
    monkeypatch.setattr(Path, "read_text", lambda p, *a, **kw: json.dumps(host) if p == state/"host.json" else read(p, *a, **kw))
    monkeypatch.setattr(yushi, "HOME", home); monkeypatch.setattr(yushi, "WALL", str(tmp_path/"wall"))
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    get = subprocess.check_output
    def read_pr(args, **kw):
        if args[-2] != "get": return get(args, **kw)
        return json.dumps({"state": "open", "head": at(heads[int(args[-1].split("/")[-1])]), "base": {"ref":"main","repo":{"id":1}}, "user":{"login":"lianghua-dajiangjun[bot]"}})
    monkeypatch.setattr(subprocess, "check_output", read_pr)
    for seen in (yushi.doing, yushi.plain, yushi.rest, yushi.failed): seen.clear()
    class Desk:
        box, board, said = root/"策略库/御史", root/"明山看板.md", tmp_path/"send.log"
        def did(self, *names):
            for name in names: (self.box/name).parent.mkdir(parents=True, exist_ok=True); (self.box/name).write_text('{"条": []}')
        def plan(self, usage=None, prs=(), dry=False, **said):
            (home/"plan.json").write_text(json.dumps({"usage": usage or left(), "驳": [row()], "接口": [], "料": [], **said}))
            (state/"online/待审.json").write_text(json.dumps([[str(n), heads[n]] for n in prs]))
            os.utime(state/"online/待审.json", (time.time(), time.time()))
            (state/"online/额度.json").write_text(json.dumps({"status": "rejected", "resetsAt": time.time() + 900} if dry else {}))
        def calls(self): return [json.loads(x) for x in (home/"calls").read_text().splitlines()] if (home/"calls").exists() else []
        def files(self, name): return {f.name: json.loads(f.read_text()) for f in (self.box/name).glob("*.json")}
    desk = Desk()
    desk.root, desk.state, desk.home, desk.heads = root, state, home, heads
    desk.host, desk.now = host, time.time()
    monkeypatch.setattr(time, "time", lambda: desk.now)
    return desk


def test_money_first(desk):
    # 周剩一成只审真钱的，反例在墙里重跑过才留，PR 上只写有几条。
    desk.plan(left(.9, .1), prs=(8, 7), 审=[row(), row("跑不出来", run="false")])
    assert not yushi.turn(False, desk.state)
    assert yushi.turn(True, desk.state) and not desk.calls() and yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    kept, = desk.files("活").values()
    assert kept["说"] == "反例" and [r["重跑"] for r in desk.files("做过")[f"审-7-{desk.heads[7]}.json"]["条"]] == [0, 1]
    assert desk.said.read_text() == f"御史 7 御史　头提交 {desk.heads[7]}：照着跑得出来的反例 1 条。原文只在本机，由大将军重放。\n" and (desk.state/"wake").exists()
    args, = desk.calls()
    assert args[args.index("--model")+1] == "gemini-x" and json.loads(args[args.index("--settings")+1])["useG1Credits"] is False
    walls = (desk.home.parent/"wall.log").read_text()
    assert walls.count("/bin/bash") == walls.count("REPLAY=1") == 2 and not list((desk.home/"tree").iterdir())
    said = (desk.state/"online/额度-御史.txt").read_text()
    assert "五小时剩 90%" in said and "一周剩 10%" in said


@pytest.mark.skipif(sys.platform != "darwin", reason="系统自带的 sandbox-exec")
def test_check_writes(monkeypatch):
    import tempfile
    # /private/tmp 本就不许读写。在墙内可读写的临时目录模拟共享样本与核验克隆。
    with tempfile.TemporaryDirectory(dir="/private/var/tmp") as directory:
        home = Path(directory)
        tree, sample = home/"tree/a", home/"data/b"
        tree.mkdir(parents=True); sample.parent.mkdir(); sample.write_text("原样")
        monkeypatch.setattr(yushi, "HOME", home)
        front, env = yushi.wall()
        assert subprocess.run([*front, "/usr/bin/security", "help"], cwd=home, env=env, capture_output=True).returncode != 0
        for local in (True, False):
            cmd = yushi.scoped(front, tree, True) if local else yushi.scoped(front, tree, replay=True)
            check = subprocess.run([*cmd, "/bin/sh", "-c", 'cat "$1" > here && ! echo 改 > "$1"', "sh", str(sample)], cwd=tree, env=env, capture_output=True)
            assert check.returncode == 0 and (tree/"here").read_text() == sample.read_text() == "原样"


@pytest.mark.parametrize("verdict,light", [("通过", "success"), ("否决", "failure")])
def test_stand_in(desk, verdict, light):
    # 军师额度用尽，不碰真钱的由御史照同一份回执审，写明是御史。ci 没出结果的只补发，不重审。碰真钱的照旧只找反例。
    good = dict(next=1, checkpoint="看过\n没事", stop="", check="test -f AGENTS.md", verdict=verdict)
    desk.plan(prs=(8, 7), dry=True, 代=good, 审=[])
    early = desk.said.with_name("send.early"); early.touch()
    assert not yushi.turn(True, desk.state) and "异常" not in desk.board.read_text()
    early.unlink(); yushi.rest.clear()
    assert yushi.turn(True, desk.state) and yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    assert desk.said.read_text().splitlines() == [f"8 {desk.heads[8]} {light} 【御史审】看过 没事"] * 2 + [f"御史 7 御史　头提交 {desk.heads[7]}：照着跑得出来的反例 0 条。"]
    first, second = desk.calls()
    assert "--dangerously-skip-permissions" not in first and "command(*)" in first[first.index("--settings")+1]
    assert "不上网" in first[1] and "read_url(*)" in first[first.index("--settings")+1] and "不上网" not in second[1]


@pytest.mark.parametrize("same", [True, False])
def test_replay_resume(desk, monkeypatch, same):
    get = subprocess.check_output
    pr = {"state": "open", "head": at(desk.heads[7]), "base": {"ref":"main","repo":{"id":1}}, "user":{"login":"lianghua-dajiangjun[bot]"}}
    monkeypatch.setattr(subprocess, "check_output", lambda args, **kw: json.dumps(pr) if args[-2:] == ["get", "pulls/7"] else get(args, **kw))
    desk.plan(prs=(7,), 审=[row(run=f"test -f {TRUE}"), row("打断", run="false")])
    invoke = yushi.invoke
    with monkeypatch.context() as m:
        m.setattr(yushi, "invoke", lambda *a, **k: (_ for _ in ()).throw(OSError()) if a[0][-1] == "false" else invoke(*a, **k))
        assert not yushi.turn(True, desk.state)
    saved, = desk.files("待驳").values()
    assert saved["条"][0]["重跑"] == 0 and "重跑" not in saved["条"][1]
    yushi.rest.clear()
    desk.plan(left(0., .8), prs=())  # 军师已审完，待审名单清空，额度用完也接着核
    if same:
        pr["draft"] = True
        assert not yushi.turn(True, desk.state) and desk.files("待驳")
        pr["draft"] = False
        yushi.rest.clear()
    else:
        pr["head"] = at(desk.heads[8])  # 新提交已经没有旧版反例的条件。
    assert yushi.turn(True, desk.state) and len(desk.calls()) == 1 and not desk.files("待驳")
    live, = desk.files("活").values()
    assert live["提交"] == desk.heads[7] and live["重跑"] == 0 and desk.said.exists() == same and (desk.state/"wake").exists()
    if not same:
        saved, = desk.files("做过").values()
        assert saved["条"][0]["复查提交"] == desk.heads[8] and saved["条"][0]["复查"] == 1
    assert not yushi.turn(True, desk.state) and len(desk.calls()) == 1
    assert (desk.home.parent/"wall.log").read_text().count("REPLAY=1") == (2 if same else 3)


@pytest.mark.parametrize("change_to", [{"head": at(NEXT)}, {"state": "closed", "merged": True}, {"draft": True}])
def test_replay_head_changes(desk, monkeypatch, change_to):
    # 重放途中合入或换头，按旧提交交大将军复核，不在 PR 上给新头写结论。
    desk.plan(prs=(7,), 审=[row()])
    head, invoke, get = desk.heads[7], yushi.invoke, subprocess.check_output
    pr = {"state": "open", "head": at(head), "base": {"ref":"main","repo":{"id":1}}, "user":{"login":"lianghua-dajiangjun[bot]"}}
    monkeypatch.setattr(subprocess, "check_output", lambda args, **kw: json.dumps(pr) if args[-2:] == ["get", "pulls/7"] else get(args, **kw))
    def change(args, *a, **kw):
        if "/bin/bash" in args: pr.update({"head": at(desk.heads[8])} if "head" in change_to else change_to)
        return invoke(args, *a, **kw)
    monkeypatch.setattr(yushi, "invoke", change)
    draft = bool(change_to.get("draft"))
    assert yushi.turn(True, desk.state) != draft
    assert bool(desk.files("待驳")) == draft and not desk.said.exists()
    live, = desk.files("活").values()
    assert live["提交"] == head and (desk.state/"wake").exists()


def test_replay_reopened(desk, monkeypatch):
    # 同一提交关了又开，哪怕军师已发结论，交过的反例仍挡合并，原样接着核。
    desk.plan(left(0, .8))
    head = desk.heads[7]
    saved = desk.box/f"待驳/审-7-{head}.json"
    saved.parent.mkdir(parents=True)
    saved.write_text(json.dumps({"提交": head, "条": [row()]}))
    monkeypatch.setattr(app, "STATE", desk.state)
    get = subprocess.check_output
    with monkeypatch.context() as m:
        m.setattr(subprocess, "check_output", lambda *a, **kw: json.dumps(json.loads(get(*a, **kw)) | {"state": "closed", "merged": False}))
        assert not yushi.turn(True, desk.state) and app.unresolved(7, head)
    yushi.rest.clear()
    assert yushi.turn(True, desk.state) and not saved.exists() and desk.files("活") and not desk.calls()


def test_closed_replays_rotate(desk, monkeypatch):
    # 前两份关了未合，两路都歇满一分钟再来时也得轮到第三份。
    desk.plan(left(0, .8))
    head, now = desk.heads[7], time.time()
    saved = desk.box/"待驳"
    saved.mkdir(parents=True)
    for n in (7, 8, 9):
        desk.heads[n] = head
        (saved/f"审-{n}-{head}.json").write_text(json.dumps({"提交": head, "条": [row()]}))
    opened = list(saved.glob("审-*.json"))[-1]
    get = subprocess.check_output
    def read_pr(args, **kw):
        if args[-2] != "get" or args[-1] == "pulls/" + opened.name.split("-")[1]: return get(args, **kw)
        return json.dumps(json.loads(get(args, **kw)) | {"state": "closed", "merged": False})
    monkeypatch.setattr(subprocess, "check_output", read_pr)
    monkeypatch.setattr(time, "time", lambda: now)
    assert not yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    now += 61
    assert yushi.turn(True, desk.state) and not opened.exists() and len(desk.files("待驳")) == 2


@pytest.mark.parametrize("case", ["failed", "success", "obsolete"])
def test_replay_cleared(desk, monkeypatch, case):
    # 不换版的 PR，双绿时正在重放，反例全没跑通。放行后叫醒大将军续排。
    git(desk.root, "checkout", "-q", "pr8")
    (desk.root/"AGENTS.md").write_text("改规矩")
    git(desk.root, "commit", "-qam", "改规矩")
    desk.heads[8] = git(desk.root, "rev-parse", "HEAD")
    git(desk.root, "checkout", "-q", "main")
    git(desk.root, "push", "-q", str(desk.root.parent/"far"), "pr8")
    desk.plan(prs=(8,), 审=[row(run="true" if case == "success" else "false")])
    if case == "obsolete": desk.heads[8] = NEXT
    touch, blocked = Path.touch, []
    def wake(path, *a, **kw):
        if path == desk.state/"wake": blocked.append(bool(desk.files("待驳")))
        return touch(path, *a, **kw)
    monkeypatch.setattr(Path, "touch", wake)
    assert yushi.turn(True, desk.state) and bool(desk.files("活")) == (case == "success")
    assert blocked == ([] if case == "obsolete" else [False])


def test_replay_no_usage(desk):
    # 读取额度失败，只补发已有的结论和重放交过的反例，不起新会话、不撤登录提醒。
    desk.plan({"读不到": 1}, prs=(8, 7), login=1)
    pending.written(desk.state, 8).touch()
    dispatch.enter(desk.state, "御史", "8", desk.heads[8], "success", "【御史审】看过")
    assert yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    assert desk.said.read_text().startswith("8 ") and not desk.calls()
    saved = desk.box/f"待驳/审-7-{desk.heads[7]}.json"
    saved.write_text(json.dumps({"提交": desk.heads[7], "条": [row()]}))
    assert yushi.turn(True, desk.state) and desk.files("活") and not desk.calls()
    assert "御史 登录失效" in desk.board.read_text()


def test_stand_in_waits(desk):
    # 军师手上正审着的不抢。带独验的等军师，御史只找反例。
    desk.plan(prs=(8,), dry=True, 代={}, 审=[])
    with dispatch.claim(desk.state, ("8", desk.heads[8])): assert not yushi.turn(True, desk.state)
    assert not desk.calls() and "异常" not in desk.board.read_text()
    git(desk.root, "checkout", "-q", "pr8")
    (desk.root/"ops/research/登记.json").write_text('{"独验": {"甲": 1}}')
    git(desk.root, "commit", "-qam", "独验"); head = desk.heads[8] = git(desk.root, "rev-parse", "HEAD"); git(desk.root, "checkout", "-q", "main")
    git(desk.root, "push", "-q", str(desk.root.parent/"far"), "pr8")
    desk.plan(prs=(8,), dry=True, 代={}, 审=[])
    assert yushi.turn(True, desk.state) and desk.said.read_text().startswith(f"御史 8 御史　头提交 {head}")


def test_written_by_junshi(desk):
    # 军师写的，军师有额度也归御史审。又碰了真钱的没人能审，看板写明。
    desk.plan(prs=(8, 7), 代=dict(next=1, checkpoint="看过", stop="", check="", verdict="通过"))
    for number in (7, 8): (desk.state/f"online/军师写-{number}").touch()
    assert yushi.turn(True, desk.state) and desk.said.read_text() == f"8 {desk.heads[8]} success 【御史审】看过\n"
    assert dispatch.ledger(desk.state)[-1][:4] == ["御史", "8", desk.heads[8], "success"]
    assert not yushi.turn(True, desk.state) and "PR #7 军师写过又碰真钱" in desk.board.read_text()


@pytest.mark.parametrize("change", [dict(usage=left(.1)), dict(代=dict(next=1, checkpoint="x", stop="", check="false", verdict="通过")), dict(代={"verdict": "通过"})])
def test_stand_in_refused(desk, change):
    # 只剩一成、验收命令跑不过、回执不全，都不发，等军师。
    desk.plan(**{"prs": (8,), "dry": True, **change})
    assert not yushi.turn(True, desk.state) and not desk.said.exists() and not desk.files("做过")


@pytest.mark.parametrize("change", [dict(usage={"command": {}}), dict(usage=left("多")), dict(usage={"command": {"data": {"groups": []}}}), dict(login=1),
                                    dict(硬线={"条": None}), dict(硬线=[{"说": "少两格"}])])
def test_not_done(desk, change):
    # 字段不认识或没登录先停派。交回的格式不对，这一件往后放，看板说一声，下一件照派。
    desk.plan(**({"硬线": []} | change | ({"usage": {"没登录": 1}} if "login" in change else {})))
    assert not yushi.turn(False, desk.state) and not desk.files("做过")
    assert ("御史 登录失效" if "login" in change else "**异常**　御史") in desk.board.read_text()
    desk.now += 61
    desk.plan(硬线=[])
    if "硬线" in change:
        assert yushi.turn(False, desk.state) and "御史" in desk.board.read_text().partition("\n")[0]
        yushi.rest.clear()
    assert yushi.turn(False, desk.state) and "登录失效" not in desk.board.read_text() and "御史" not in desk.board.read_text().partition("\n")[0]


def test_rebuttal_matches(desk):
    desk.plan(硬线=[row()], 驳=[row("另一条")])
    assert not yushi.turn(False, desk.state) and not desk.files("活") and desk.files("待驳")


@pytest.mark.parametrize("kind,old", [("硬线", False), ("接口", True)])
def test_yushi_rebuttal_handoff(desk, monkeypatch, kind, old):
    # 第二条超时或停派，已核的一条先交。旧待驳同样能补交，续办只问剩下的。
    saved = desk.box/f"待驳/{kind}-1-上周.json"
    saved.parent.mkdir(parents=True)
    rows = [row() | {"重跑": 0}, row("乙") | {"重跑": 0}]
    if old: rows[0]["驳倒"] = False
    saved.write_text(json.dumps({"提交": desk.heads[7], "条": rows}))
    desk.plan(left(week=.1 if old else .8))
    run = yushi.run_model
    def first(*args):
        code = run(*args)
        desk.plan(驳={"status": "ERROR", "finished_reason": "print_timeout"})
        return code
    monkeypatch.setattr(yushi, "run_model", first)
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == (0 if old else 2)
    a, b = json.loads(saved.read_text())["条"]
    assert a["驳倒"] is False and "驳倒" not in b and not desk.files("做过")
    name = saved.stem+"-0.json"
    assert desk.files("活") == {name: a | {"提交": desk.heads[7]}} and (desk.state/"wake").exists()
    (desk.box/"活"/name).rename(desk.box/"成立"/name)
    (desk.state/"wake").unlink()
    desk.now += 3 * 86400  # 模拟跨到下一周窗口，退避也已结束
    desk.plan(驳=[])
    assert yushi.turn(False, desk.state) and not saved.exists() and len(desk.calls()) == (1 if old else 3)
    assert desk.files("做过")[saved.name]["条"][1]["驳倒"] is True
    assert not desk.files("活") and not (desk.state/"wake").exists()


def test_idle(desk):
    # 硬线、接口逐条，做过的不重做。驳倒的不留。然后找料，考过的网址不收，报过的告诉下一个。
    desk.plan(left(.9, 1), 硬线=[row("假的")], 驳=[])
    for _ in range(14): assert yushi.turn(False, desk.state)
    assert not desk.files("活") and len(desk.files("做过")) == 14 and "假的" in desk.calls()[-1][1] and "K 线、标记价" in desk.calls()[-1][1]
    desk.plan(料=[row("旧", "https://old.example.com/a?x=1"), row("新", "https://new.example.com/b")])
    assert yushi.turn(False, desk.state)
    assert [f["说"] for f in desk.files("活").values()] == ["新"] and "料-1.json" in desk.files("做过")
    desk.host.pop("御史")
    assert not yushi.turn(False, desk.state)


@pytest.mark.parametrize("week,days,lanes,said", [(.88, 6.9, 3, "找料三路"), (.86, 6.9, 0, "用快了，先不找料"), (.85, 6.9, 0, "用快了，先不找料"), (.5, 3.5, 3, "找料三路"), (.6, 3.5, 6, "加到六路"), (.4, 3.5, 0, "先不找料"),
                                                  (.2, .5, 6, "加到六路"), (.1, .5, 0, "只剩一成，只审碰真钱的")])
def test_pace_of_the_week(desk, week, days, lanes, said):
    # 一周用掉的跟日子比。快了硬线照做、不找料，慢了多开三路，同时在办的满了不再派。
    desk.plan(left(1, week, days))
    assert yushi.left(desk.state) == (week, lanes) and said in (desk.state/"online/额度-御史.txt").read_text()
    desk.did(*(f"做过/{name}.json" for name in yushi.chores(desk.box, 0)))
    assert bool(yushi.turn(False, desk.state)) == bool(lanes)
    yushi.doing.update("一二三")
    assert bool(yushi.turn(False, desk.state)) == (lanes == 6)


def test_source_once(desk, monkeypatch):
    # 第一件重跑时第二件交回相同的源。改题后，旧题里已经交过的也不再下。
    desk.plan(left(1, 1), 料=[row("一", "https://new.example.com/b/?x=1")])
    desk.did(*(f"做过/{name}.json" for name in yushi.chores(desk.box, 0)))
    invoke, calls = yushi.invoke, []
    def overlap(args, *a, **kw):
        if "/bin/bash" in args:
            calls.append(1)
            if len(calls) == 1:
                desk.plan(left(1, 1), 料=[row("二", "http://new.example.com/b#x")])
                assert yushi.turn(False, desk.state)
        return invoke(args, *a, **kw)
    monkeypatch.setattr(yushi, "invoke", overlap)
    assert yushi.turn(False, desk.state) and len(calls) == len(desk.files("活")) == 1
    prompt = desk.calls()[0][1]
    assert "重跑时该目录只读" in prompt and "只写 $TMPDIR 或标准输出" in prompt
    for old in (desk.box/"做过").glob("料-*.json"): old.rename(old.with_name("旧题-" + old.name))
    assert yushi.turn(False, desk.state) and len(calls) == 1


def test_no_luck(desk):
    # 料连着 20 件没一件站得住就停，看板写明。有一件站得住，从它往后再数 20。
    desk.plan()
    desk.did(*(f"做过/{name}.json" for name in yushi.chores(desk.box, 3)))
    assert not yushi.turn(False, desk.state) and "御史连着 20 件料没一件站得住" in desk.board.read_text() and (desk.state/"wake").exists()
    desk.did("成立/料-3-0.json")
    assert yushi.turn(False, desk.state) and "料-21.json" in desk.files("做过")


@pytest.mark.parametrize("five", [.31, .30, .21, .20, .09])
def test_yushi_stop(desk, five):
    # 周第 5 天，余额足够加开。冷启动剩 31% 时单件上界也会用到 70%，不派。
    desk.plan(left(five, .66), prs=(7,), 审=[], 硬线=[])
    assert not yushi.turn(False, desk.state) and not yushi.turn(True, desk.state)
    desk.plan(left(five, .66), prs=(8,), dry=True, 代={})
    assert not yushi.turn(True, desk.state) and not desk.calls() and not desk.files("做过")
    if five <= .20: assert "超停线" in (desk.state/"online/额度-御史.txt").read_text()


@pytest.mark.parametrize("invalid", ["分组", "重复", "无时区", "过期", "缺周", "未知"])
def test_yushi_unknown(desk, invalid):
    usage = left()
    groups = usage["command"]["data"]["groups"]
    buckets = groups[0]["buckets"]
    if invalid == "分组": groups[1]["buckets"] = [buckets.pop()]
    if invalid == "重复": buckets.append(buckets[0].copy())
    if invalid == "无时区": buckets[0]["reset_time"] = "2030-01-01T04:00:00"
    if invalid == "过期": buckets[1]["reset_time"] = "2000-01-01T00:00:00Z"
    if invalid == "缺周": buckets.pop()
    if invalid == "未知": buckets[0].pop("remaining_fraction")
    desk.plan(usage, prs=(7,), 审=[], 硬线=[])
    assert not yushi.turn(True, desk.state) and not yushi.turn(False, desk.state)
    assert not desk.calls()


def test_yushi_inflight(desk, monkeypatch):
    # 首个会话在途，重复来领同一审查，以及另一路来领巡检，都不能再用这 3%。
    desk.plan(left(.33), prs=(7, 7), 审=[], 硬线=[])
    run, overlap = yushi.run_model, []
    def busy(*a, **kw):
        overlap.append(1)
        if len(overlap) == 1:
            assert not yushi.turn(True, desk.state) and not yushi.turn(False, desk.state)
        return run(*a, **kw)
    with monkeypatch.context() as m:
        m.setattr(yushi, "run_model", busy)
        assert yushi.turn(True, desk.state)
    assert not yushi.turn(True, desk.state) and len(overlap) == len(desk.calls()) == 1
    # 首件交回，余额还没扣，不能再借这 2%。单笔迟到实扣 0.5%，还够预扣下一件。
    for share in (.33, .34, .33):  # 同窗读数抖动，仍未扣量
        desk.plan(left(share), 硬线=[])
        assert not yushi.turn(False, desk.state) and len(desk.calls()) == 1
    desk.plan(left(.325), 硬线=[])
    assert yushi.turn(False, desk.state) and len(desk.calls()) == 2


@pytest.mark.parametrize("case", ["撤配", "待驳撤配", "并发扣量"])
def test_yushi_before_spawn(desk, monkeypatch, case):
    desk.plan(left(.35), 硬线=[])
    if case == "待驳撤配":
        saved = desk.box/"待驳/硬线-1-上周.json"
        saved.parent.mkdir(parents=True)
        saved.write_text(json.dumps({"提交": desk.heads[7], "条": [row() | {"重跑": 0}]}))
    scoped = yushi.scoped
    def prepare(*a, **kw):
        if case == "并发扣量":
            desk.plan(left(.31), 硬线=[])
            yushi.left(desk.state)  # 另一线程在准备命令期间已读到扣量
        else: desk.host.pop("御史", None)
        return scoped(*a, **kw)
    with monkeypatch.context() as m:
        m.setattr(yushi, "scoped", prepare)
        assert not yushi.turn(False, desk.state)
    assert not desk.calls() and not yushi.budget.active
    assert bool(desk.files("待驳")) == (case == "待驳撤配")


def test_yushi_meter():
    # 同类实扣半个百分点。剩 31% 能再派一件；第一件已体现在读数里时不重复预扣。
    budget = yushi.Budget()
    resets = [time.time() + 3600, time.time() + 86400]
    before = [.34, .68]
    budget.observe(before, resets)
    budget.reserve("初次", "审", True, 6)
    budget.observe([.335, .675], resets)
    budget.settle("初次", "审", before, resets)
    budget.observe([.315, .665], resets)
    budget.reserve("甲", "审", True, 6)
    budget.observe([.31, .66], resets)
    budget.reserve("乙", "审", True, 6)
    with pytest.raises(yushi.Paused): budget.reserve("丙", "审", True, 6)
    # 周余额不够下一件，不因五小时宽裕放行。
    budget.settle("甲", "审", [.315, .665], resets)
    budget.settle("乙", "审", [.31, .66], resets)
    budget.observe([.9, .005], resets)
    with pytest.raises(yushi.Paused): budget.reserve("丁", "审", True, 6)


@pytest.mark.parametrize("five", [.33, .35])
def test_yushi_out_of_order(five):
    # 同类各预扣 2%。乙先结，读数只扣了乙，不能连甲的一并释放。
    budget = yushi.Budget()
    resets = [time.time() + 3600, time.time() + 86400]
    before = [.35, .66]
    budget.recent["审"].append([.02, .02])
    budget.observe(before, resets)
    for key in ("甲", "乙"): budget.reserve(key, "审", True, 6)
    budget.observe([five, .64], resets)
    budget.settle("乙", "审", before, resets)
    with pytest.raises(yushi.Paused): budget.reserve("丙", "审", True, 6)
    # 两件的预扣都已入账，仍可用剩下的 1%，不重复扣。
    budget.observe([.31, .62], resets)
    budget.recent["硬线"].append([.005, .005])
    budget.reserve("丁", "硬线", False, 6)
    budget.settle("甲", "审", before, resets)
    budget.observe([.309, .619], resets)
    budget.settle("丁", "硬线", [.31,.62], resets)
    # 丁进场时甲仍在跑。0.1% 可能是甲尾款，不能据此退还丁的全部预扣。
    assert not budget.price("硬线", False, 6)
    budget.observe([.305, .615], resets)
    assert budget.price("审小", True, 6) is None
    budget.recent["审小"].append([.004, .004])
    assert budget.price("审小", False, 6)


@pytest.mark.parametrize("balance,cost", [([.38, .66], [.03, .01]), ([.9, .15], [.03, .02])])
def test_yushi_once(balance, cost):
    # 甲还未交回，实扣已到。乙交回，账未到。不许再用甲这一笔给乙销账。
    meter = yushi.Budget()
    at = [time.time() + 3600, time.time() + 86400]
    meter.observe(balance, at)
    meter.recent["审"].append(cost)
    meter.reserve("甲", "审", False, 3)
    after = [round(a-b, 10) for a, b in zip(balance, cost)]
    meter.observe(after, at)
    meter.reserve("乙", "审", False, 3)
    meter.settle("乙", "审", after, at)
    meter.settle("甲", "审", balance, at)
    assert not meter.price("审", False, 3)


def test_yushi_partial():
    meter = yushi.Budget()
    at = [time.time() + 3600, time.time() + 86400]
    before = [.9, .15]
    meter.observe(before, at)
    meter.recent["审"].append([.02, .03])
    meter.reserve("甲", "审", False, 3)
    for week in (.145, .14):
        meter.observe([.9, week], at)
        assert meter.projected[1] == .12 and not meter.price("审", False, 3)
    meter.settle("甲", "审", before, at)
    assert meter.projected[1] == .14 and meter.price("审", False, 3)


def test_yushi_overlap(desk):
    m = yushi.budget
    at = [desk.now + 3600, desk.now + 86400]
    m.observe([.9, .17], at)
    m.recent["审"].append([.02, .03])
    m.reserve("甲", "审", False, 3)
    m.observe([.9, .165], at)
    m.reserve("乙", "审", False, 3)
    for week in (.145, .125):
        m.observe([.9, week], at)
    m.settle("甲", "审", [.9, .17], at)
    assert m.projected[1] <= .125 and not m.price("审", False, 3)


@pytest.mark.parametrize("lag", [False, True])
def test_yushi_mixed_charges(desk, lag):
    m = yushi.budget
    at = [desk.now + 3600, desk.now + 86400]
    m.observe([.9, .17], at)
    m.recent["审"].append([.02, .02])
    m.reserve("甲", "审", False, 3)
    m.observe([.88, .15], at)
    m.reserve("乙", "审", False, 3)
    m.settle("乙", "审", m.shares, at)
    if lag:
        desk.now += 86401
        at = [desk.now+3600, desk.now+86400]
    m.observe([.87, .14], at)
    assert m.projected[1] == .12 and not m.price("审", False, 3)


@pytest.mark.parametrize("week", [(.17, .16, .15, .14), (.16, .14), (.15, .14)])
def test_yushi_billed_in_parts(desk, week):
    m = yushi.budget
    at = [desk.now + 3600, desk.now + 86400]
    m.observe([.9, .18], at)
    for key, size in zip("甲乙", [.03, .02]):
        m.recent[key].append([.01, size])
        m.reserve(key, key, False, 3)
        if key == "甲": m.settle(key, key, m.shares, at)
    for value in week: m.observe([.9, value], at)
    assert m.projected[1] == .11 and not m.price("乙", False, 3)


def test_yushi_cheaper_first(desk):
    m = yushi.budget
    at = [desk.now + 3600, desk.now + 86400]
    before = [.9, .17]
    m.observe(before, at)
    for k, cost in zip("甲乙", [.01, .05]):
        m.recent[k].append([.01, cost])
        m.reserve(k, k, False, 3)
        if k == "甲": m.settle(k, k, before, at)
    m.observe([.89, .16], at)
    m.settle("乙", "乙", before, at)
    assert m.projected[1] == .11 and not m.price("丙", False, 3)


@pytest.mark.parametrize("start,delay,expected", [(.16, True, .11), (.08, False, .04)])
def test_yushi_unambiguous(desk, start, delay, expected):
    m = yushi.budget
    at = [desk.now + 3600, desk.now + 86400]
    before = [.9, start]
    m.observe(before, at)
    m.recent["甲"].append([.01, .02 if delay else .03])
    m.recent["乙"].append([.01, .03])
    m.reserve("甲", "甲", True, 3)
    if delay: m.settle("甲", "甲", before, at)
    else: m.observe([.9, .07], at)
    m.reserve("乙", "乙", True, 3)
    if delay:
        m.observe([.9, .14], at)
        m.observe([.9, .13], at)
        m.settle("乙", "乙", before, at)
    else:
        m.settle("甲", "甲", before, at)
        m.observe([.9, .04], at)
    assert m.projected[1] == expected


@pytest.mark.parametrize("start,first,second,finish,limit", [(.17,.04,.02,"甲",.13), (.18,.02,.03,"乙",.11)])
def test_yushi_shared_debit(desk, start, first, second, finish, limit):
    # 甲还在跑。乙进场后的一点也可能由甲扣掉，不能退款时把别人的预扣一起退了。
    m, at = yushi.budget, [desk.now + 3600, desk.now + 86400]
    before = [.9, start]
    m.observe(before, at)
    for key, size in zip("甲乙丙", (first, second, .02)): m.recent[key].append([.01, size])
    m.reserve("甲", "甲", True, 3)
    m.observe([.9, .16], at)
    m.reserve("乙", "乙", True, 3)
    m.observe([.9, .15], at)
    if finish == "乙": m.reserve("丙", "丙", True, 3)
    m.settle(finish, finish, before if finish == "甲" else [.9, .16], at)
    assert m.projected[1] <= limit


@pytest.mark.parametrize("cross", [False, True])
def test_yushi_paid_and_unknown(desk, cross):
    # 相同输入既可能是乙在单独扣量，也可能是甲的尾款；直到实扣覆盖预扣，不能释放乙。
    m, at = yushi.budget, [desk.now + 3600, desk.now + 3600]
    m.observe([.9, .17], at)
    for key, cost in zip("甲乙", [.02, .03]):
        m.recent[key].append([.01, cost])
        m.reserve(key, key, True, 3)
        if key == "甲": m.observe([.9, .15], at)
    m.settle("甲", "甲", [.9, .17], at)
    if cross:
        desk.now += 3601
        at = [desk.now + 3600, desk.now + 3600]
    m.observe([.9, .14], at)
    m.settle("乙", "乙", [.9, .15], at)
    assert m.projected[1] <= .12 and not m.price("乙", False, 3)


def test_yushi_partial_before_overlap(desk):
    m, at = yushi.budget, [desk.now + 3600, desk.now + 3600]
    m.observe([.9, .1], at)
    m.recent["审"].append([.01, .03])
    for key, left in zip("甲乙", [.09, .08]):
        m.reserve(key, "审", True, 3)
        m.observe([.9, left], at)
    m.settle("甲", "审", [.9, .1], at)
    assert m.projected[1] <= .05
    m.observe([.9, .05], at)
    m.settle("乙", "审", [.9, .09], at)
    # 这三点也可能都由甲扣，不能凭数额恰好相等就认定乙已付。先保留乙的三点。
    assert m.projected[1] == .02 and not m.price("审", True, 3)
    m.observe([.9, .04], at)
    assert m.projected[1] == .04 and not m.unbilled[1]


def test_yushi_overlap_across_reset(desk):
    m, at = yushi.budget, [desk.now + 3600, desk.now + 1]
    m.observe([.9, .09], at)
    m.recent["审"].append([.01, .04])
    for key in "甲乙": m.reserve(key, "审", True, 3)
    desk.now += 2
    at = [at[0], at[1] + 1000]
    m.observe([.9, .09], at)
    m.settle("甲", "审", m.shares, at)
    for left in (.14, .13): m.observe([.9, left], at)
    m.settle("乙", "审", m.shares, at)
    assert not m.price("审", False, 3)


def test_yushi_ambiguous_tail(desk):
    m, at = yushi.budget, [desk.now + 3600, desk.now + 3600]
    m.observe([.9, .17], at)
    m.recent["审"].append([.01, .03])
    for key, left in zip("甲乙", [.16, .15]):
        m.reserve(key, "审", True, 3)
        m.observe([.9, left], at)
    for k in "甲乙": m.settle(k, "审", m.shares, at)
    m.observe([.9, .14], at)
    assert m.projected[1] <= .11


@pytest.mark.parametrize("alone", [False, True])
def test_yushi_refresh_lag(desk, alone):
    m, at = yushi.budget, [desk.now + 3600, desk.now + 1]
    m.observe([.9, .06 if alone else .09], at)
    m.recent["审"].append([.01, .02 if alone else .05])
    m.reserve("甲", "审", True, 3)
    m.settle("甲", "审", m.shares, at)
    if alone:
        m.reserve("乙", "审", True, 3)
        m.observe([.9, .02], at)
    desk.now += 2
    at = [at[0], at[1]+1000]
    if alone:
        for left in (.035, .025): m.observe([.9, left], at)
        m.settle("乙", "审", m.shares, at)
        assert m.projected[1] == .025
    else:
        m.observe([.9, .09], at)
        m.recent["迟"].append([.01, .03])
        m.reserve("乙", "迟", True, 3)
        m.settle("乙", "迟", m.shares, at)
        for left in (.04, .039, .14): m.observe([.9, left], at)
        assert m.projected[1] == .11


def test_yushi_late_charge(desk):
    # 刷新时间到了，余额还没恢复。确认前至少留贵的一笔，确认后留过点才派的那笔。
    m = yushi.budget
    for key, cost in zip("甲乙", (.05, .01)):
        at = [desk.now + 3600, desk.now + 1]
        m.observe([.9, .17], at)
        m.recent[key].append([.01, cost])
        m.reserve(key, key, True, 3)
        m.settle(key, key, m.shares, at)
        if key == "甲": desk.now += 2
    m.observe([.9, .16], at)
    assert m.projected[1] <= .11
    m.observe([.9, .12], at)
    assert m.projected[1] == .11
    m.observe([.9, .30], at)
    assert m.projected[1] == .29


def test_yushi_solo_across_reset(desk):
    m, at = yushi.budget, [desk.now + 3600, desk.now + 1]
    m.observe([.9, .03], at)
    m.reserve("甲", "审", True, 3)
    desk.now += 2
    for week in (.035, .025): m.observe([.9, week], [at[0], desk.now + 86400])
    m.settle("甲", "审", [.9, .03], at)
    assert m.projected[1] == .025 and m.price("审", True, 3)


@pytest.mark.parametrize("reuse", [False, True])
def test_yushi_refresh_owner(desk, reuse):
    m, at = yushi.budget, [desk.now+3600, desk.now+1]
    before = [.9, .155 if reuse else .03]
    m.observe(before, at)
    if reuse:
        m.recent["查"].append([.01, .01])
        m.reserve("甲", "查", True, 3)
    desk.now += 2
    nxt = [at[0], desk.now+86400]
    m.observe(before, nxt)
    if reuse: m.settle("甲", "查", before, at)
    m.recent["驳"].append([.01, .04 if reuse else .02])
    m.reserve("甲", "驳", True, 3)
    for left in ([.16, .15] if reuse else [.04, .03]): m.observe([.9, left], nxt)
    m.settle("甲", "驳", before, nxt)
    assert m.projected[1] == (.12 if reuse else .03)


def test_yushi_solo_at_deadline(desk):
    m, at = yushi.budget, [desk.now + 1, desk.now + 86400]
    m.observe([.35, .7], at)
    m.recent["查"].append([.04, .01])
    m.reserve("甲", "查", True, 3)
    desk.now += 2
    for left in (.35, .34): m.observe([left, .7], [desk.now + 3600, at[1]])
    m.settle("甲", "查", [.35, .7], at)
    assert m.projected[0] == .34 and m.price("审", True, 3)


@pytest.mark.parametrize("refused", [False, True])
def test_yushi_second_boundary(desk, refused):
    m = yushi.budget
    for delay, share in [(0,.33), (2,.33), (0,.31), (2,.34)]:
        desk.now += delay
        m.observe([share, .65], [desk.now + 1, desk.now + 86400])
        if delay and share == .33:
            m.reserve("甲", "审", True, 3)
            m.settle("甲", "审", m.shares, m.resets)
        if share == .31: m.refused = refused
    assert m.projected[0] == .34 and m.price("审", True, 3)


def test_yushi_total_billed(desk):
    m, at = yushi.budget, [desk.now+3600, desk.now+86400]
    m.observe([.38, .66], at)
    for key, cost in zip("甲乙", [.03, .02]):
        m.recent[key].append([cost, .01])
        m.reserve(key, key, True, 3)
        if key == "甲": m.settle(key, key, m.shares, at)
    m.observe([.35, .66], at)
    assert m.projected[0] == .32
    m.observe([.33, .66], at)
    m.settle("乙", "乙", [.38, .66], at)
    # 乙本轮实际读到五点降幅，同类不能再发。不同的短件只需两点。
    assert m.projected[0] == .33 and not m.price("乙", True, 3) and m.price("丙", True, 3)


def test_yushi_old_solo(desk):
    m, at = yushi.budget, [desk.now+3600, desk.now+1]
    m.observe([.8, .12], at)
    m.recent["审"].append([.01,.04])
    m.reserve("甲","审",True,3)
    m.observe([.8, .11], at)
    m.reserve("乙","审",True,3)
    desk.now += 2
    nxt = [at[0], desk.now+86400]
    m.observe([.8, .11], nxt)
    m.settle("乙","审",[.8,.11],at)
    for share in (.14,.13): m.observe([.8, share], nxt)
    m.settle("甲","审",[.8,.12],at)
    assert m.projected[1] == .10


def test_yushi_solo_failed_spawn(desk, monkeypatch):
    desk.plan(left(.9, .17), prs=(7,))
    m, popen, failed = yushi.budget, subprocess.Popen, []
    yushi.left(desk.state)
    before, at = m.shares, m.resets
    m.recent["审"].append([.01, .02])
    m.reserve("甲", "审", True, 3)
    def launch(args, **kw):
        if "--print-timeout" in args:
            failed.append(True)
            raise OSError
        return popen(args, **kw)
    monkeypatch.setattr(subprocess, "Popen", launch)
    assert not yushi.turn(True, desk.state) and failed and list(m.active) == ["甲"]
    m.observe([.9, .16], at)
    m.settle("甲", "审", before, at)
    assert m.projected[1] == .16


def test_yushi_waiting_reset(desk):
    m = yushi.budget
    at = [desk.now + 3600, desk.now + 1]
    m.observe([.9, .09], at)
    m.recent["审"].append([.01, .02])
    m.reserve("甲", "审", True, 3)
    desk.now += 2
    at = [at[0], at[1] + 1000]
    m.observe([.9, .09], at)
    m.reserve("乙", "审", True, 3)
    m.settle("乙", "审", m.shares, at)
    m.observe([.9, .07], at)
    m.settle("甲", "审", m.shares, at)
    m.observe([.9, .13], at)
    assert m.projected[1] == .11


def test_yushi_full_read(desk):
    m = yushi.budget
    for elapsed, five in [(0, .31), (1, 1.), (3601, 1.)]:
        desk.now += elapsed
        m.observe([five, .66], [desk.now + 3600, desk.now + 86400])
    assert m.price("审", True, 3)


def test_yushi_full_window(desk):
    m = yushi.budget
    for elapsed, five in [(0, 1.), (3601, 1.), (1, .30), (3601, 1.)]:
        desk.now += elapsed
        m.observe([five, .66], [desk.now + 3600, desk.now + 86400])
    assert m.price("审", True, 3)


@pytest.mark.parametrize("early", [False, True, "first"])
def test_yushi_split_debits(desk, early):
    m = yushi.budget
    at = [desk.now + 3600, desk.now + 86400]
    before = [.9, .09]
    m.observe(before, at)
    m.recent["审"].append([.02, .02])
    for k in "甲乙": m.reserve(k, "审", True, 3)
    if early == "first": m.settle("甲", "审", before, at)
    for week in (.08, .07, .06, .05):
        m.observe([.9, week], at)
        if early is True and week == .07: m.settle("甲", "审", before, at)
    for k in list(m.active): m.settle(k, "审", before, at)
    assert m.projected[1] == .05 and m.price("审", True, 3)


@pytest.mark.parametrize("readings", [(.19, .09, .19, .19), (1., .12, .09, 1.)])
def test_yushi_stale_balance(desk, readings):
    m = yushi.budget
    for elapsed, week in zip([0, 3601, 1, 1 if readings[0] == 1 else 3601], readings):
        desk.now += elapsed
        m.observe([.9, week], [desk.now + 86400, desk.now + 3600])
    assert m.projected[1] == .09 and not m.price("审", False, 3)


def test_yushi_after_boundary(desk):
    meter = yushi.budget
    at = [desk.now + 1, desk.now + 86400]
    meter.observe([.5, .66], at)
    desk.now += 2
    at = [at[0] + 3600, at[1]]
    meter.observe([.5, .66], at)
    meter.reserve("甲", "审", True, 3)
    meter.settle("甲", "审", meter.shares, at)
    meter.observe([.6, .66], at)
    assert meter.projected[0] == .58


def test_yushi_batched(desk, monkeypatch):
    # 两笔各预扣 2%，两次分开实扣 0.5%，余额 4%，可以接下一笔 2%。
    def read(week):
        desk.plan(left(.9, week))
        assert yushi.allowance(desk.state, desk.root)[0] == week
    meter = yushi.budget
    read(.05)
    for key in ("甲", "乙"):
        meter.reserve(key, "审", True, 3)
        meter.settle(key, "审", meter.shares, meter.resets)
    yushi.remember(desk.state)
    assert not meter.price("审", True, 3)
    for balance in (.045, .04): read(balance)
    assert meter.price("审", True, 3)
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    read(.04)
    assert yushi.budget.price("审", True, 3)
    monkeypatch.setattr(yushi, "replace_file", lambda *a: pytest.fail("无变化不重写"))
    status = desk.state/"online/额度-御史.txt"
    os.utime(status, (desk.now - 7200,) * 2)
    read(.04)
    assert status.stat().st_mtime > desk.now - 3600


def test_yushi_week(desk):
    meter = yushi.budget
    at = [desk.now + 3600, desk.now + 3.5 * 86400]
    meter.observe([.9, .44], at)
    assert not meter.price("料", False, 3) and meter.price("审", False, 3)
    meter.observe([.34, .1], [at[0], desk.now + 1])
    meter.recent["审"].append([.05, .01])
    desk.now += 2
    meter.observe([.34, 1], at)
    assert not meter.price("审", True, 3)  # 周已刷新，五小时未刷，不能丢掉 5% 上界


def test_yushi_moving_deadline(desk):
    meter, at = yushi.budget, [desk.now + 18000, desk.now + 5 * 86400]
    before = [1., .49]
    meter.observe(before, at)
    assert meter.reserve("甲", "审", True, 6)
    desk.now += 300
    later = [at[0] + 60, at[1]]
    meter.observe([.948, .469], later)
    meter.settle("甲", "审", before, at)
    # 预告后移不等于额度刷新。未完整归因的降幅只影响派前判断，保持短会话、原预扣和核销。
    assert meter.price("审", True, 6) == ([.02, .021], True)
    meter.observe([.352, .46], later)
    assert not meter.price("审", True, 6) and meter.price("驳", True, 6)
    desk.now += 18000
    meter.observe([1., .46], [desk.now + 18000, later[1]])
    meter.observe([.352, .46], [desk.now + 18000, later[1]])
    assert meter.price("审", True, 6)


@pytest.mark.parametrize("postponed", [True, False])
def test_yushi_superseded_deadline(desk, postponed):
    # 到点前推迟预告仍属同窗。到点后读到余额恢复，不能把两窗的差额算给这一件。
    meter, before = yushi.budget, [.404, .49]
    at = [desk.now + 60, desk.now + 86400]
    later = [desk.now + 1800, at[1]]
    meter.observe(before, at)
    assert meter.reserve("甲", "审", True, 6)
    desk.now += 30
    if postponed: meter.observe(before, later)
    desk.now += 31
    if not postponed: meter.observe([1., .49], later)
    meter.observe([.352, .469], later)
    meter.settle("甲", "审", before, at)
    assert meter.price("审", True, 6) == (None if postponed else ([.02, .021], True))


def test_yushi_cross_window(desk):
    meter = yushi.budget
    at = [desk.now + 1, desk.now + 86400]
    before = [.9, .03]
    meter.observe(before, at)
    meter.reserve("甲", "审", True, 6)
    desk.now += 2
    meter.observe([1., .025], [desk.now + 3600, at[1]])
    meter.settle("甲", "审", before, at)
    assert meter.price("审", True, 6)


@pytest.mark.parametrize("restart", [True, False])
def test_yushi_outstanding(desk, monkeypatch, restart):
    desk.plan(left(.33), 硬线=[])
    assert yushi.turn(False, desk.state)
    if restart: monkeypatch.setattr(yushi, "budget", yushi.Budget())
    else: desk.now += 4 * 3600 + 1
    desk.plan(left(.33), 硬线=[])
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 1
    if restart: desk.now += 4 * 3600 + 1
    desk.plan(left(.9), 硬线=[])
    assert yushi.turn(False, desk.state) and len(desk.calls()) == 2


def test_yushi_slow_after_overrun(desk):
    # 达到八成后的第一批即使有历史、已刷新，也只放一路。
    budget = yushi.budget
    desk.plan(left(.20), prs=(7,))
    assert not yushi.turn(True, desk.state)
    desk.now += 4 * 3600 + 1
    desk.plan()
    assert yushi.left(desk.state)[1] == 6
    budget.recent["审"].append([.005, .005])
    assert budget.reserve("甲", "审", True, 6)
    with pytest.raises(yushi.Paused): budget.reserve("乙", "审", True, 6)


@pytest.mark.parametrize("five", [.30, .21, .20, None])
def test_yushi_stop_running(desk, monkeypatch, five):
    # 七成先请组长退出，再停残余进程；八成立即停整组。若在途已报拒绝，另一线程也不能再领。
    desk.plan(prs=(7,))
    launch, stopped, starts = subprocess.Popen, [], []
    if five is None:
        saved = desk.box/"待驳/硬线-1-上周.json"
        saved.parent.mkdir(parents=True)
        saved.write_text(json.dumps({"提交": desk.heads[7], "条": [row() | {"重跑": 0}]}))
        for kind in ("驳", "审"): yushi.budget.recent[kind].append([.01, .01])
    class Session:
        pid, returncode, waited = 77, None, False
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def wait(self, timeout):
            if stopped:
                self.returncode = -stopped[-1][1]
                return self.returncode
            assert not self.waited
            self.waited = True
            if five is None: assert not yushi.turn(True, desk.state)
            raise subprocess.TimeoutExpired("会话", timeout)
    def start(args, *a, **kw):
        if "-p" not in args: return launch(args, *a, **kw)
        starts.append(1)
        assert len(starts) == 1 and kw["start_new_session"]
        if five is None:
            kw["stdout"].write(b"HTTP 429\n")
        else:
            kw["stdout"].write(json.dumps({"status": "SUCCESS", "structured_output": {"条": [row()]}}).encode())
            desk.plan(left(five), prs=(7,))
            yushi.budget.checked = time.monotonic() - 31
        kw["stdout"].flush()
        return Session()
    def stop(pid, sig):
        stopped.append((pid, sig))
        if five == .21 and sig == signal.SIGKILL: raise ProcessLookupError
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(os, "killpg", stop)
    if five is None:
        assert not yushi.turn(False, desk.state) and not yushi.turn(True, desk.state)
        assert json.loads(saved.read_text())["条"][0]["重跑"] == 0 and not desk.files("做过")
    else:
        assert yushi.turn(True, desk.state) and not yushi.turn(False, desk.state)
        assert len(desk.files("活")) == 1
    assert len(starts) == 1 and not yushi.budget.active
    assert stopped == ([(77, signal.SIGTERM)] if five != .20 else []) + [(77, signal.SIGKILL)]


def test_yushi_reread(desk, monkeypatch):
    # 领任务时额度可用，启动前读不到。到刷新时读回，原单只做一遍。
    desk.plan(prs=(7,), 审=[])
    readings, seen = yushi.readings, []
    def flaky():
        seen.append(1)
        if len(seen) > 1: raise OSError()
        return readings()
    with monkeypatch.context() as m:
        m.setattr(yushi, "readings", flaky)
        assert not yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
        assert len(seen) == 2 and not desk.calls() and not desk.files("做过")
    desk.now += 4 * 3600 + 1
    desk.plan(prs=(7,), 审=[])
    assert yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    assert len(desk.calls()) == 1 and len(desk.files("做过")) == 1


@pytest.mark.parametrize("rejection", [{"status": "ERROR", "error": "quota"}, "HTTP 429", '{"error":"quota exhausted"}'])
def test_yushi_rejected(desk, monkeypatch, rejection):
    # 同一回执已重放，复驳时平台拒绝。即使重启也要等到刷新后只补这一问。
    desk.plan(left(.5, .66), 硬线=[row()], 驳=rejection)
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2
    saved, = desk.files("待驳").values()
    assert saved["条"][0]["重跑"] == 0 and not desk.files("做过")
    desk.plan(硬线=[])
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2
    desk.now += 4 * 3600 + 1
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2  # 时刻到了，仍是旧读数
    for share in (.49, .5):
        desk.now += 61
        desk.plan(left(share, .66), 硬线=[])
        assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2  # 刷新时间已滚，余额没恢复
    desk.now += 61
    desk.plan(left(.9, .66), 硬线=[])
    assert yushi.turn(False, desk.state) and len(desk.calls()) == 3 and "先当它是错的" in desk.calls()[-1][1]
    assert len(desk.files("活")) == 1 and not desk.files("待驳")
    assert (desk.home.parent/"wall.log").read_text().count("REPLAY=1") == 1


def test_yushi_full_refusal(desk, monkeypatch):
    desk.plan(left(1), prs=(7,), 审="HTTP 429")
    assert not yushi.turn(True, desk.state)
    desk.now += 4 * 3600 + 1
    for _ in range(2):
        desk.plan(left(1), prs=(7,), 审=[])
        assert not yushi.turn(True, desk.state) and len(desk.calls()) == 1
        desk.now += 61
    assert "大将军" in desk.board.read_text() and "谷歌" in desk.board.read_text()
    mark = desk.state/"online/停派-御史"
    saved = json.loads(mark.read_text())
    saved["refused"], saved["crossed"][0] = False, None
    mark.write_text(json.dumps(saved))
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    assert yushi.turn(True, desk.state) and len(desk.calls()) == 2


@pytest.mark.parametrize("args", [("pr", "分支", "题"), ("转正", "7"), ("7", HEAD, "success")])
def test_writer_uses_marked_path(github, monkeypatch, args):
    monkeypatch.setenv("JUNSHI", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO("原话"))
    with pytest.raises(SystemExit, match="写作"): app.main(*args)
