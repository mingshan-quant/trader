import base64, io, json, os, re, signal, subprocess, sys, time, types
from datetime import datetime, timezone
from pathlib import Path
import pytest
from ops.backup import FOUR
from ops.dispatch import __main__ as dispatch, app, pending, roster, yushi

HEAD, OLD, NEXT = "a" * 40, "b" * 40, "c" * 40
GENERAL, ADVISER = "lianghua-dajiangjun[bot]", "lianghua-junshi[bot]"
CI, RED, PASS, VETO = ("ci", "github-actions", "success"), ("ci", "github-actions", "failure"), ("junshi-shencha", "lianghua-junshi", "success"), ("junshi-shencha", "lianghua-junshi", "failure")


def at(sha, repo={"id": 1}):
    return {"sha": sha, "repo": repo and repo.copy()}


def file(name, status="modified", **was):
    return {"filename": name, "status": status, **was}


def commit(sha, name):
    # PR 和推送都用大将军 App，区分写手只能看提交里的 author.name。
    return {"sha": sha, "author": {"login": GENERAL}, "commit": {"author": {"name": name}, "committer": {"name": GENERAL}}}


def pull(n, head, **extra):
    return dict(number=n, state="open", draft=False, user={"login": GENERAL}, head=at(head), base={"ref": "main", "repo": {"id": 1}},
                commits=1, changed_files=1, node_id="点" if n == 7 else f"点{n}", **extra)


def checks(sha, rows, when="2026-12-28T03:00:00Z"):
    return [dict(head_sha=sha, id=i, name=name, app=slug and {"slug": slug}, conclusion=end, completed_at=when)
            for i, (name, slug, end) in enumerate(rows, 1)]


def page(runs):
    return {"check_runs": list(runs), "total_count": len(runs)}


def hub(runs=(CI,), files=([file("README.md")],), then={}, **change):
    # 假 GitHub。每条路由列着依次的回答，只答得出这几条，多读一次也报错，所以评论和外人的头提交一读就红。
    # 名单读两遍，第一页全是外人的，有删了号、删了分叉的，第二页才是自己的。7 号照 change 改，files 是它一页一页的文件，then 是第二遍读名单时它又变成什么样，关了是 None。
    # 8 号不动，碰守护，CI 绿，没审过。旧头一直是绿的。
    mine = pull(7, HEAD, title="外人的话") | {"user": {"login": ADVISER}}
    seven, eight = mine | change, mine | {"number": 8, "head": at(NEXT)}
    strangers = [mine | {"user": None, "head": at("外", None)}, mine | {"user": {"login": "junshi"}, "head": at("外")}]
    lists = {"pulls?state=open&base=main&": [[strangers] * 2, [[seven, eight], [eight] if then is None else [seven | then, eight]], [[], []]],
             "pulls/7/files?": [[file_page] for file_page in files], "pulls/8/files?": [[[file("ops/risk/halt.py")]]]}
    return {**{f"pulls/{pr['number']}": [pr | {"changed_files": sum(map(len, files)) if pr["number"] == 7 else 1}] for pr in (seven, eight)},
            **{f"pulls/{pr['number']}/commits?per_page=100&page=1": [[commit(pr["head"]["sha"], GENERAL)]] for pr in (seven, eight)},
            **{f"commits/{sha}/check-runs?per_page=100": [page(checks(sha, rows))] for sha, rows in ((HEAD, runs), (OLD, [CI]), (NEXT, [CI]))},
            **{f"{route}per_page=100&page={i}": answers for route, found in lists.items() for i, answers in enumerate(found, 1)}}


def entry(answers):
    # 假的本机受控入口。call 只收 route 一个参数，想写就报错。
    return [sys.executable, "-Bc", "import json, sys; from ops.dispatch.pending import serve; hub = json.loads(sys.argv[1]); serve(lambda route: hub[route].pop(0))", json.dumps(answers)]


# rank 是 7 号排第几，不列是 None。
@pytest.mark.parametrize("change,rank", [
    # 先审碰真钱、止损、守护的，再审候选上线的，其余最后。没登记过的新目录也先审，改名的看新旧两个名字，藏在第二页的也算。
    *(({"files": [[file(f"README{i}.md") for i in range(100)], [touched]]}, rank) for rank, touched in (
        *((0, file(name)) for name in ("ops/risk/halt.py", "ops/compose.yaml", "ops/backup.py", "ops/deploy/deploy.sh", "ops/launchd/unlock.sh", "ops/launchd/dispatch.template.plist", "ops/research/整圈.py", "ops/research/流水.py",
                                       "user_data/config-production.public.json", "user_data/strategies/BouncePair.py", ".github/check_repo.py", ".github/recheck.py", "user_data/adverse.py")),
        (0, file("user_data/strategies/BouncePair.py", "removed")), (0, file("tests/research/x.py", "renamed", previous_filename="ops/risk/halt.py")), (0, file("ops/risk/halt.py", "renamed", previous_filename="tests/research/x.py")),
        (0, file("user_data/strategies/P01.py", "added")), (1, file("ops/research/料/大单.py", "added")), (2, file("ops/research/料/大单.py")), (1, file("ops/research/登记.json")),
        *((0, file(name)) for name in ("ops/research/screen.py", "ops/research/跑满.py", "tests/research/test_screen.py", "tests/research/test_core.py", "tests/fb/futures/a.feather")),
        *((0, file(f"tests/test_{name}.py")) for name in ("adverse", "book", "deploy", "governance", "halt", "native", "recheck", "replay", "repo", "risk_nav", "step", "unlock")),
        *((2, file(name)) for name in ("AGENTS.md", "ops/dispatch/roster.py", "ops/launchd/screen.sh", "tests/test_board.py", "tests/test_dispatch.py")))),
    ({"files": [[]]}, None),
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
    assert json.loads(capsys.readouterr().out) == sorted([[0, 8, NEXT, "claude"]] + [[rank, 7, HEAD, "claude"]] * (rank is not None))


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
    (tmp_path/"online/额度.json").write_text(json.dumps(dict(utilization=.2, resetsAt=time.time()+600)))
    (tmp_path/"online/待写.csv").write_text("活,读,写,算做成\n")
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path), "待审": command}))
    calls = []
    monkeypatch.setattr(roster, "start", lambda job, lock: calls.append(job))
    monkeypatch.setattr(roster, "sync", lambda *args: None)
    monkeypatch.setattr(roster, "pace", lambda *_: {"级": 2})
    monkeypatch.setattr(roster, "capacity", lambda: 18)
    original = subprocess.check_output
    def bounded(cmd, **kw):
        if cmd == command: assert kw["timeout"] == 150  # 待审总时限，含撤令牌和落盘。
        return original(cmd, **kw)
    monkeypatch.setattr(subprocess, "check_output", bounded)
    roster.run(tmp_path)
    assert sorted(calls) == started


SECRET = "止损那段没修好，原话不能公开"


class Hub:
    # 假 GitHub，记得住发过的检查。posts 是收到的写。app 是入口拿着谁的身份，fault 是发的时候出什么事，then 是读完检查后 7 号变成什么样。
    def __init__(self, runs=(CI,), app="lianghua-junshi", fault="", then={}, **change):
        self.pulls, self.app, self.fault, self.then, self.posts = hub(**change), app, fault, then, []
        self.runs = checks(HEAD, runs)

    def __call__(self, route, method="GET", data=None, ok=(200,)):
        if method == "GET" and route == f"commits/{HEAD}/check-runs?per_page=100": return page(self.runs)
        if method == "GET":
            rows = self.pulls[route][0]
            if route.startswith("pulls/"): return rows
            return [row | self.then if row["number"] == 7 and row["head"]["sha"] == HEAD else row for row in rows]
        assert (route, method, ok) == ("check-runs", "POST", (201,))
        self.posts.append(data)
        if self.fault != "没发到": self.runs.append({"id": 99, "app": {"slug": self.app}, **data, **({"head_sha": OLD} if self.fault == "错头" else {})})
        if self.fault == "CI又红": self.runs[0]["conclusion"] = "failure"
        if self.fault in ("没发到", "回执丢了"): raise TimeoutError
        return {}


def deliver(call, number, head, light, why):
    return pending.send(call, number, head, light, why, records=[["实跑-军师", number, head, light, why]], down=set())


@pytest.mark.parametrize("light,word", [("success", "通过"), ("failure", "否决")])
# 别的 App 冒名的、作废的，不算发过。
@pytest.mark.parametrize("runs", [[CI], [CI, (PASS[0], "someone", "success"), (VETO[0], None, "failure")], [CI, (*PASS[:2], "cancelled")]])
@pytest.mark.parametrize("fault", ["", "回执丢了"])
def test_send(light, word, runs, fault):
    # 通过和否决各发各的，原话不公开。回执丢了，读回来有就算发了。再调一次不重发，相反的结论不盖掉。
    call = Hub(runs, fault=fault)
    assert [deliver(call, "7", HEAD, light, SECRET) for _ in range(2)] == [light == "success", False]
    with pytest.raises(ValueError, match="相反"): deliver(call, "7", HEAD, {"success": "failure", "failure": "success"}[light], SECRET)
    assert call.posts == [{"name": "junshi-shencha", "head_sha": HEAD, "status": "completed", "conclusion": light,
                           "output": {"title": f"PR #7 {word}", "summary": "军师的独审结论。" + "军师没按格式选否决类别。" * (light == "failure") + "理由在本机的审查记录里，不公开。"}}]


@pytest.mark.parametrize("names,who,prefix,down", [
    ([GENERAL], "御史", "【御史审】", {"claude"}), ([ADVISER], "大将军", "【大将军审】", set()),
    ([ADVISER], "御史", "【御史审】", {"codex"}), ([ADVISER, GENERAL], "御史", "【御史审】", set())])
def test_send_stand_in(names, who, prefix, down):
    call = Hub()
    call.pulls["pulls/7"][0]["commits"] = len(names)
    call.pulls["pulls/7/commits?per_page=100&page=1"] = [[commit(sha, name) for sha, name in zip((HEAD, OLD), names)][::-1]]
    why = prefix + "【否决类别：会亏钱】" + SECRET
    record = [f"实跑-{who}", "7", HEAD, "failure", why]
    assert not pending.send(call, *record[1:], records=[record], down=down)
    assert [p["output"]["summary"] for p in call.posts] == [f"{who}的独审结论。否决理由：会亏钱。细节在本机的审查记录里，不公开。"]


@pytest.mark.parametrize("mark,kinds", [
    ("【否决类别：会亏钱】", "会亏钱"), ("\n【否决类别：证据不成立、会亏钱、会亏钱】 ", "会亏钱、证据不成立"), ("【否决类别：会亏钱、越硬线、证据不成立】\n", "会亏钱、越硬线、证据不成立"),
    # 没选、写错、夹带别的、写在后面的，都不猜，照样发得出去。
    pytest.param(f"改动和 {OLD} 一样，只追平了主线，沿用那次的结论，没有重审。\n【否决类别：会亏钱】", "", id="private-prefix"),
    *((bad, "") for bad in ("会亏钱，越硬线。", "【否决类别：】", f"【否决类别：会亏钱、{SECRET}】", "【否决类别：会亏钱，越硬线】", "【否决类别：会亏钱", "不是【否决类别：会亏钱】"))])
def test_kinds(mark, kinds):
    # 只公开开头那一格里的标准类别，照固定的顺序写。通过的不写类别。
    for light, tail in (("failure", f"否决理由：{kinds}。细节" if kinds else "军师没按格式选否决类别。理由"), ("success", "理由")):
        call = Hub()
        deliver(call, "7", HEAD, light, mark + SECRET)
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
    with pytest.raises((ValueError, KeyError)): deliver(call, *job)
    assert call.posts == []


@pytest.mark.parametrize("runs,early", [([], True), ([(*CI[:2], None)], True), ([CI, (*CI[:2], None)], True), ([RED], False)])
def test_send_early(runs, early):
    # 没出结果的过会儿再发，红了的不用再发，两样分得开。
    with pytest.raises(ValueError) as said: deliver(Hub(runs), "7", HEAD, "success", "原话")
    assert (type(said.value) is pending.Early) == early


@pytest.mark.parametrize("change", [{"fault": "没发到"}, {"app": "someone"}, {"fault": "错头"}])
def test_send_unproven(change):
    # 没发到、发成了别的 App 的、落在别的提交上，都不算发了，当场也不重发。
    call = Hub(**change)
    with pytest.raises(ValueError, match="待核"): deliver(call, "7", HEAD, "success", SECRET)
    assert len(call.posts) == 1


@pytest.mark.parametrize("verdict,mark,expected,tail", [
    ("否决", "【否决类别：会亏钱、证据不成立】\n", "failure", "否决理由：会亏钱、证据不成立。细节"),
    ("通过", "", "success", "理由")])
def test_veto_reason(tmp_path, monkeypatch, verdict, mark, expected, tail):
    # 同一头提交补发时台账已把换行压成空格。两次都不带原话，只有否决写类别。
    call, prompts = Hub(fault="没发到"), []
    def invoke(args, source, log, *rest, **kw):
        if args[0] == "/bin/bash":
            log.write_text("实跑")
            return 0
        prompts.append(source.read_text())
        out = {"next": 1, "checkpoint": mark + SECRET, "stop": "", "check": "true", "verdict": verdict}
        log.write_text(json.dumps({"type": "result", "cwd": str(tmp_path), "structured_output": out}))
        return 0
    monkeypatch.setattr(dispatch, "invoke", invoke)
    monkeypatch.setattr(dispatch, "git", lambda where, env, *args: HEAD if args[0] == "rev-parse" else GENERAL if args[0] == "log" else "")
    monkeypatch.setattr(dispatch, "send", lambda host, env, job, light, why: pending.send(call, *job, light, why, records=dispatch.ledger(tmp_path), down=set()))
    (tmp_path/"online").mkdir()
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path), "junshi-shencha": ["假"]}))
    assert "待核" in dispatch.counsel("7", HEAD, state=tmp_path)
    call.fault = ""
    assert dispatch.counsel("7", HEAD, state=tmp_path) == ""
    assert [(post["conclusion"], post["output"]["summary"]) for post in call.posts] == [(expected, f"军师的独审结论。{tail}在本机的审查记录里，不公开。")] * 2
    # 只起了一次会话。教军师的写法，这边全认得。
    assert len(prompts) == 1 and f"【否决类别：{'、'.join(pending.KINDS)}】" in prompts[0]
    assert "规矩以 main 的 AGENTS.md 为准" in prompts[0] and "问题在就退出 0" in prompts[0]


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
        if route == "/graphql" and "mergeQueue(" in data["query"]: route = "queue"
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
    (["get", "pulls/7"], "pulls/7", None, '{"node_id": "点"}'),
    (["草稿", "7"], "/graphql", DRAFT, changed(DRAFT, 7, True)), (["转正", "7"], "/graphql", READY, changed(READY, 7, False))])
def test_app(github, monkeypatch, capsys, args, route, data, said):
    # 令牌用完就撤，钥匙和令牌都不打印。
    asked, replies = github
    replies.update({"pulls/7": {"node_id": "点"}, "issues": MADE, "issues/7/comments": MADE})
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


@pytest.mark.parametrize("verb,arg,route", [("issue", "题", "issues"), ("comment", "7", "issues/7/comments")])
def test_writer_issue(github, monkeypatch, capsys, verb, arg, route):
    asked, replies = github
    replies.update({"/app": {"slug": app.WRITER}, route: MADE | {"user": {"login": app.WRITER + "[bot]"}}})
    monkeypatch.setattr(sys, "stdin", io.StringIO("正文"))
    app.main(verb, arg)
    assert capsys.readouterr().out == "5 网址 lianghua-dajiangjun[bot]\n"
    assert asked[1][3] == {"repositories": ["trader"], "permissions": {"issues": "write", "metadata": "read"}}
    assert asked[2] == ("writer-token", "POST", f"/repos/{app.REPO}/{route}", {"body": "正文"} | ({"title": arg} if verb == "issue" else {}))
    assert asked[-1][:3] == ("writer-token", "DELETE", "/installation/token")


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


LIST = "pulls?state=open&base=main&per_page=100&page=1"
FILES = "pulls/7/files?per_page=100&page=1"
RUNS = f"commits/{HEAD}/check-runs?per_page=100"


def queued(*entries):
    nodes = [{"pullRequest": {"number": n, "headRefOid": h}} for n, h in entries]
    queue = {"entries": {"totalCount": len(nodes), "nodes": nodes}}
    return {"data": {"repository": {"ref": {"target": {"oid": MAIN}}, "mergeQueue": queue}}}


@pytest.fixture
def ready(github, monkeypatch, tmp_path):
    asked, replies = github
    replies["/app"] = {"slug": app.WRITER}
    replies["pulls/7"] = pull(7, HEAD)
    replies["pulls/7/commits?per_page=100&page=1"] = [commit(HEAD, GENERAL)]
    replies[FILES] = [file("README.md")]
    replies[LIST] = [replies["pulls/7"]]
    replies[LIST[:-1]+"2"] = replies[f"git/matching-refs/{pending.QUEUE}"] = []
    replies["queue"] = queued()
    replies["/graphql"] = {"data": {"enqueuePullRequest": {"mergeQueueEntry": {"id": "队"}}}}
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    waits = []
    monkeypatch.setattr(app.time, "sleep", waits.append)
    def run(*, runs=(CI,), light="success", fault="", verified=True):
        if verified:
            (tmp_path/"online").mkdir(exist_ok=True)
            dispatch.enter(tmp_path, "实跑-军师", "7", HEAD, light, SECRET)
        call = Hub(runs, fault=fault)
        def send(self, route, *args):
            assert self.name == "junshi"
            if route.startswith("pulls/7/commits"): return replies[route]
            return call(route, *args)
        with monkeypatch.context() as change:
            change.setattr(app.App, "call", send)
            change.setattr(sys, "stdin", io.StringIO(SECRET))
            app.main("7", HEAD, light)
        replies[RUNS] = page(call.runs)
        return call.posts
    def minute():
        app.main()
        sheet = tmp_path/"online/派工.json"
        return json.loads(sheet.read_text()) if sheet.exists() else {}
    return types.SimpleNamespace(run=run, minute=minute, waits=waits, asked=asked, replies=replies)


@pytest.mark.parametrize("runs,code", [([CI], None), ([(*CI[:2], None)], 75)])
def test_app_sends(ready, runs, code):
    # 发结论的参数和标准输入原样接上。ci 没出结果退 75，令牌照样撤。
    if code:
        with pytest.raises(SystemExit) as left: ready.run(runs=runs)
        assert left.value.code == code and len(ready.asked) == 2
    else:
        assert [post["conclusion"] for post in ready.run(runs=runs)] == ["success"]
        assert not any(r[2] == "/graphql" for r in ready.asked)
        assert ready.minute()["已入"] == [HEAD]
        posts = [r for r in ready.asked if r[1] == "POST"]
        assert "mergeQueue(" in posts[3][3]["query"]
        assert posts[2] == ("大将军签名", "POST", "/app/installations/4/access_tokens",
                            {"repositories": ["trader"], "permissions": {"contents": "write", "pull_requests": "write", "metadata": "read", "merge_queues": "write"}})
        assert len(posts) == 5 and posts[4][:3] == ("queue-token", "POST", "/graphql")
        query = posts[4][3]
        assert "enqueuePullRequest" in query["query"] and "expectedHeadOid:$h" in query["query"] and query["variables"] == {"p": "点", "h": HEAD}
        assert [r[0] for r in ready.asked if r[1] == "DELETE"] == ["短令牌", "queue-token", "短令牌"]
    assert not ready.waits and ready.asked[-1][1] == "DELETE"


@pytest.mark.parametrize("name", ["ops/backup.py", ".github/recheck.py", "ops/research/整圈.py"])
def test_autoqueue_without_deploy(ready, name):
    ready.replies[FILES] = [file(name)]
    ready.run()
    assert ready.minute()["已入"] == [HEAD]
    assert any(row[2] == "/graphql" for row in ready.asked)


class TestQueue:
    # 6.1 每分钟从入口跑，检查来源、部署回执、待判、领写和合并队列一起读。只换掉 GitHub 和现场快照。
    @pytest.fixture(autouse=True)
    def setup(self, ready, tmp_path, monkeypatch):
        self.root, self.ready, self.minute = tmp_path, ready, ready.minute
        self.api = ready.replies
        self.pr = self.api["pulls/7"]
        self.runs = checks(HEAD, [CI, PASS])
        self.api[RUNS] = page(self.runs)
        self.api[FILES] = [file("ops/risk/halt.py")]
        self.box = tmp_path/"策略库/御史"
        self.online = tmp_path/"online"
        self.online.mkdir()
        (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path), "御史": "fake"}))
        self.trades = tmp_path/"策略库/真钱/trades.json"
        self.deploy = self.trades.parent/"risk/deploy.json"
        self.deploy.parent.mkdir(parents=True)
        self.trades.write_text("[]")
        now = int(time.time())
        self.book = dict(verified=now-60, guard="ready", started=now-120, merged=now-3600, commit=ONE,
                         image="freqtrade", sha256={k: "1"*64 for k in FOUR}, bad=[])
        self.save()
        self.diff = ""
        def compare(*args):
            assert args == ("diff", "--name-only", "--no-renames", ONE, MAIN, "--", *FOUR, "user_data/DeepBid.py", "user_data/deepbid_live.py", "user_data/deepbid_feed.py", "user_data/deepbid_review.py", "user_data/deepbid_budget.py", "user_data/deepbid_sent.py", "user_data/deepbid_exclude.json", "user_data/native_bid_bot.py", "ops/research/流水.py", "ops/deploy/deploy.sh")
            return self.diff
        monkeypatch.setattr(pending, "host_git", compare)

    def save(self):
        self.deploy.write_text(json.dumps(self.book))

    @property
    def questions(self):
        return [d.get("variables", {}).get("h", "读") for _, _, route, d in self.ready.asked if route == "/graphql"]

    def two(self, ordinary=False):
        eight = self.api["pulls/8"] = pull(8, NEXT)
        self.api[LIST].append(eight)
        self.api["pulls/8/commits?per_page=100&page=1"] = [commit(NEXT, ADVISER)]
        self.api["pulls/8/files?per_page=100&page=1"] = [file("README.md") if ordinary else file("README.md", "renamed", previous_filename="user_data/strategies/Z.py")]
        self.api[RUNS.replace(HEAD, NEXT)] = page(checks(NEXT, [CI, PASS], "2026-12-28T02:00:00Z"))

    def live(self, head=HEAD):
        item = self.box/f"活/审-7-{head}-0.json"
        item.parent.mkdir(parents=True)
        item.touch()
        return item

    def claim(self):
        work = self.online/"领取"
        work.mkdir()
        (work/"领写.json").write_text(json.dumps({"任务": [pending.repair(7, HEAD), "读", "ops/risk/halt.py", "验"]}))
        sheet = self.minute()
        assert sheet["待修"] and not sheet["已派"]
        (work/"result.json").write_text("{}")

    def test_money(self):
        for name in ("tests/test_halt.py", "tests/test_deploy.py", "tests/test_native.py", "tests/test_repo.py",
                     "ops/research/screen.py", "ops/research/跑满.py", "user_data/strategies/X.py", "ops/deploy/deploy.sh"):
            assert pending.money([file(name)]) and pending.money([file("README.md", "renamed", previous_filename=name)])
        assert not pending.money([file("README.md")])

    def test_one_per_minute_and_confirmed(self):
        assert self.minute()["已入"] == [HEAD]
        assert self.minute()["已入"] == [HEAD] and self.questions == ["读", HEAD]

    def test_first_green_and_in_queue(self):
        self.two()
        assert self.minute()["已入"] == [NEXT] and self.questions == ["读", NEXT]
        self.api["queue"] = queued((8, NEXT))
        self.api[RUNS.replace(HEAD, NEXT)] = page(checks(NEXT, [RED, PASS]))
        assert self.minute()["已入"] == [NEXT] and HEAD not in self.questions

    def lost(self):
        def timeout(*_):
            raise TimeoutError
        self.api["/graphql"] = timeout
        assert not self.minute()["已入"] and self.questions == ["读", HEAD]

    @pytest.mark.parametrize("elapsed,enqueue", [(53, True), (109, True), (132, True), (143, True), (144, False)])
    def test_busy_queue_deadline(self, monkeypatch, elapsed, enqueue):
        # 按忙时实测耗时重放。总共 150 秒，最后 6 秒只留给清理和报错。
        self.two(ordinary=True)
        self.api["queue"] = queued((8, NEXT))
        for n in range(9, 15):
            head = f"{n:040x}"
            self.api[f"pulls/{n}"] = pull(n, head)
            self.api[LIST].append(self.api[f"pulls/{n}"])
            self.api[FILES.replace("/7/", f"/{n}/")] = [file(f"t{n}.py")]
            self.api[f"pulls/{n}/commits?per_page=100&page=1"] = [commit(head, GENERAL)]
            self.api[RUNS.replace(HEAD, head)] = page(checks(head, [CI]))
        def clock():
            asked = self.ready.asked
            return elapsed if any(route.endswith(pending.QUEUE) for _, _, route, _ in asked) else len(asked)
        monkeypatch.setattr(time, "monotonic", clock)
        assert self.minute()["已入"] == ([NEXT, HEAD] if enqueue else [])
        assert self.questions == (["读", HEAD] if enqueue else [])
        assert self.ready.asked[-1][1] == "DELETE"

    def test_lost_reply(self):
        self.lost()
        self.api["queue"] = queued((7, HEAD))
        assert self.minute()["已入"] == [HEAD] and self.questions == ["读", HEAD, "读"]

    def test_lost_then_absent(self):
        success = self.api["/graphql"]
        self.lost()
        self.api["/graphql"] = success
        assert self.minute()["已入"] == [HEAD] and self.questions == ["读", HEAD, "读", HEAD]

    def test_denied(self):
        self.api["/graphql"] = {"errors": [{"type": "FORBIDDEN"}]}
        for _ in range(2): assert self.minute()["拒绝"] == [HEAD]
        assert self.questions == ["读", HEAD]

    def test_unread_queue(self):
        self.api["queue"] = {"errors": [{"type": "INTERNAL"}]}
        assert not self.minute()["已入"] and self.questions == ["读"]

    def test_different_main(self):
        self.diff = "ops/risk/halt.py"
        for age in (3600, 10860):
            self.book["merged"] = int(time.time()) - age
            self.save()
            assert not self.minute()["已入"] and HEAD not in self.questions

    def test_stale(self):
        for mins in (16, -1):
            os.utime(self.trades, (time.time() - mins*60,)*2)
            assert not self.minute()["已入"] and HEAD not in self.questions

    def test_incomplete(self):
        raw = self.book
        for key in ("verified", "guard", "commit", "sha256", "started", "image"):
            self.book = {k: v for k, v in raw.items() if k != key}
            self.save()
            assert not self.minute()["已入"] and HEAD not in self.questions
        self.api[FILES] = [file("user_data/strategies/Z.py")]  # 这三种状态只放守护修复，策略仍等。
        for guard in ("halt", "hold", "flat", None):
            self.book = dict(raw, guard=guard)
            self.save()
            assert not self.minute()["已入"] and HEAD not in self.questions

    def test_no_stoploss_then_protected(self):
        trade = dict(is_open=True, trade_id=1, amount=.1, open_fill_timestamp=1, orders=[])
        self.trades.write_text(json.dumps([trade]))
        assert not self.minute()["已入"] and HEAD not in self.questions
        trade["orders"].append(dict(ft_order_side="stoploss", is_open=True, order_id="11", amount=.1))
        self.trades.write_text(json.dumps([trade]))
        assert self.minute()["已入"] == [HEAD]

    def test_late_report(self):
        item = self.live()
        assert self.minute()["待判"] == [[7, HEAD, "claude"]] and HEAD not in self.questions
        item.unlink()
        assert self.minute()["已入"] == [HEAD]

    def test_old_head_pending(self):
        self.live(OLD)
        assert self.minute()["待判"] == [[7, HEAD, "claude"]] and HEAD not in self.questions

    def test_red_once(self):
        self.api[RUNS] = page(checks(HEAD, [CI, VETO]))
        dispatch.enter(self.root, "实跑-军师", "7", HEAD, "failure", "测试理由")
        assert self.minute()["待修"] == [[7, HEAD, "测试理由"]]
        self.claim()
        done = self.minute()
        assert not done["待修"] and done["已派"] == [[7, HEAD]]
        self.pr["head"] = at(NEXT)
        self.api[RUNS.replace(HEAD, NEXT)] = page(checks(NEXT, [RED]))
        assert self.minute()["待修"] == [[7, NEXT, "CI 红"]] and not self.questions

    def test_occupied(self):
        self.two()
        self.api["pulls/8"]["draft"] = True
        self.api[LIST].append(pull(9, OLD) | {"user": {"login": "outsider"}})
        occupied = self.minute()["占用"]
        assert set(occupied["8"]) == {"README.md", "user_data/strategies/Z.py"} and "9" not in occupied

    def test_forged_green(self):
        self.runs[1]["app"]["slug"] = "stranger"
        assert not self.minute()["双绿"] and not self.questions
        self.runs[1].update(app={"slug": PASS[1]}, head_sha=OLD)
        assert not self.minute()["双绿"] and not self.questions

    def test_latest_red(self):
        more = [dict(self.runs[0], id=i, name="other") for i in range(3, 101)]
        self.api[RUNS] = dict(total_count=101, check_runs=self.runs + more)
        self.api[RUNS+"&page=2"] = dict(total_count=101, check_runs=[dict(self.runs[0], id=101, conclusion="failure")])
        assert self.minute()["待修"] == [[7, HEAD, "CI 红"]] and not self.questions

    def test_send_never_bypasses_queue_read(self):
        self.api[FILES] = [file("README.md")]
        assert self.ready.run()[0]["conclusion"] == "success" and not self.questions

    @pytest.mark.parametrize("entry", ["", "user_data/native_bid_bot.py", "user_data/strategies/NativeBid.py"])
    def test_flow_queue(self, monkeypatch, entry):
        self.trades.unlink()
        self.api[FILES] = [file("ops/research/流水.py")]
        def tree(*args):
            assert args[:3] == ("ls-tree", "--name-only", MAIN)
            assert entry in args or not entry
            return entry
        monkeypatch.setattr(pending, "host_git", tree)
        assert self.minute()["已入"] == ([] if entry else [HEAD])

    @pytest.mark.parametrize("queued_first,entry,want", [
        (False, "", [HEAD]), (True, "", [NEXT]), (False, "user_data/native_bid_bot.py", []),
        (False, "user_data/strategies/NativeBid.py", []),
    ])
    def test_flow_behind_deployment(self, monkeypatch, queued_first, entry, want):
        self.two()
        self.trades.unlink()
        self.api[FILES] = [file("ops/research/流水.py")]
        if queued_first: self.api["queue"] = queued((8, NEXT))
        def tree(*args):
            assert args[:3] == ("ls-tree", "--name-only", MAIN)
            return entry
        monkeypatch.setattr(pending, "host_git", tree)
        assert self.minute()["已入"] == want

    def test_ordinary(self):
        self.trades.unlink()
        self.api[FILES] = [file("README.md")]
        assert self.minute()["已入"] == [HEAD] and self.questions == ["读", HEAD]

    def test_halt_and_stop(self, capsys):
        self.two(ordinary=True)
        for head in (HEAD, NEXT): self.api[RUNS.replace(HEAD, head)] = page(checks(head, [CI]))
        (self.root/"next.json").write_text('{"stop":"20%全停"}')
        self.minute()
        assert {row[1] for row in json.loads(capsys.readouterr().out)} == {7, 8}
        (self.root/"halt-backup-v5").mkdir()
        (self.root/"halt-backup-v5/halt").touch()
        self.minute()
        assert json.loads(capsys.readouterr().out) == [[0, 7, HEAD, "claude"]]
        (self.root/"停").touch()
        self.minute()
        assert json.loads(capsys.readouterr().out) == []

    def test_csv_warns(self):
        csv = self.online/"待写.csv"
        csv.write_text('活,读,写,验\n一,二,三,四,五\n"一,二",三,四,五\n')
        old = csv.read_bytes()
        assert self.minute()["待写"] == [["一,二", "三", "四", "五"]]
        assert "第2行" in (self.root/"明山看板.md").read_text() and csv.read_bytes() == old

    def test_partial_file_or_check_read(self):
        self.pr["changed_files"] = 2
        with pytest.raises(ValueError): self.minute()
        self.api[FILES] *= 2
        with pytest.raises(ValueError): self.minute()
        self.api[FILES] = [file("README.md")]
        self.pr["changed_files"] = 1
        self.runs[1]["id"] = 1
        with pytest.raises(ValueError): self.minute()
        assert not self.questions

    def test_malformed_check_at_tail(self):
        self.api[RUNS] = page(self.runs + [dict(id=3, app={"slug": CI[1]}, name="ci", conclusion="failure")])
        assert not self.minute()["双绿"] and not self.questions

    def test_actor_fork(self):
        self.pr["user"] = {"login": "guest"}
        assert not self.minute()["双绿"]
        self.pr.update(pull(7, HEAD))
        self.pr["head"] = at(HEAD, {"id": 2})
        assert not self.minute()["双绿"] and not self.questions

    def test_head_changed_before_call(self):
        reads = iter([self.pr, pull(7, OLD)])
        self.api["pulls/7"] = lambda *_: next(reads)
        assert not self.minute()["已入"] and self.questions == ["读"]

    def test_report_after_list(self):
        def read(*_):
            self.live()
            return queued()
        self.api["queue"] = read
        assert not self.minute()["已入"] and self.questions == ["读"]

    def test_own_pr_is_not_judged(self):
        self.live()
        commits = "pulls/7/commits?per_page=100&page=1"
        self.api[commits] = [commit(HEAD, ADVISER)]
        assert self.minute()["待判"] == [[7, HEAD, "codex"]]
        self.api[commits] = [commit(HEAD, GENERAL)]
        (self.online/"额度.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+600)))
        assert self.minute()["待判"] == [[7, HEAD, "yushi"]] and not self.questions

    def test_actual_halt(self):
        self.two(ordinary=True)
        for head in (HEAD, NEXT): self.api[RUNS.replace(HEAD, head)] = page(checks(head, [RED]))
        halt = self.root/"halt-backup-v5/halt"
        halt.parent.mkdir()
        halt.touch()
        assert self.minute()["待修"] == [[7, HEAD, "CI 红"]]
        self.claim()
        halt.unlink()
        assert self.minute()["待修"] == [[8, NEXT, "CI 红"]]

    def test_no_queue_on_partial_membership(self):
        self.api["queue"]["data"]["repository"]["mergeQueue"]["entries"]["totalCount"] = 1
        assert not self.minute()["已入"] and self.questions == ["读"]

    @pytest.mark.parametrize("ctime", ["09.835361340", "09.854015999", "08.999999999"])
    def test_deploy_script_readback(self, monkeypatch, ctime):
        # 已确认四处的版本。下一份只改 deploy.sh，合出队以后四处仍相同。
        self.two()  # 还有下一份双绿。同一分钟缺证只查一次。
        site = self.root/"deploy/main"
        script = site/"ops/deploy/deploy.sh"
        script.parent.mkdir(parents=True)
        git(site, "init", "-qb", "main")
        def commit_script(source):
            script.write_text(source)
            git(site, "add", ".")
            git(site, "commit", "-qm", "换版")
            return git(site, "rev-parse", "HEAD")
        for name in ("user_data/strategies/test.py", "user_data/config-production.public.json", "ops/compose.yaml", "ops/risk/halt.py"):
            target = site/name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("核过")
        self.book["commit"] = commit_script("旧")
        self.save()
        main = commit_script("新\n")
        target = self.api["queue"]["data"]["repository"]["ref"]["target"]
        target["oid"] = main
        monkeypatch.setattr(app, "__file__", str(site/"ops/dispatch/app.py"))
        monkeypatch.setattr(pending, "host_git", lambda *args: git(site, *args))
        # 假 SSH 跑原命令。#519 的脚本比主进程早 18,654,660 ns，另测早 1 ns 和跨秒。
        start = "Tue 2026-12-29 07:39:09.854016 UTC"
        changed = f"2026-12-29 07:39:{ctime} +0000"
        run = subprocess.check_output
        calls = []
        monkeypatch.setattr(app, "add", lambda *a, **kw: pytest.fail("队列读取异常，不能当成核验拦下"))
        state = f"""ActiveState=inactive
Result=success
ExecMainStartTimestamp={start}
ExecStart={{ path=/bin/bash ; argv[]=/bin/bash {script} ; ignore_errors=no ; code=exited ; status=0 }}"""
        def ssh(cmd, *, input, timeout, **options):
            calls.append(timeout)
            assert cmd == ["/usr/bin/ssh", *app.connection(self.root), "bash -se"] and 0 < timeout <= 10
            if reply is None: raise subprocess.TimeoutExpired(cmd, timeout)
            if not reply: return ""
            stub = r"""systemctl() {
    if [[ "$*" == *--timestamp=us* ]]; then printf '%s\n' "$STATE"
    else sed -E 's/[.][0-9]{6} UTC/ UTC/g' <<<"$STATE"; fi
}
stat() { if [[ "$2" == %z ]]; then echo "$CHANGED"; else date -d "$CHANGED" +%s; fi; }
git() { return 128; }  # 丞相换版目录归属不同，不能依靠远端 Git
"""
            if sys.platform == "darwin":  # Linux 直接用 GNU date，Mac 只模拟这一分钟。
                stub += r"""date() {
    [[ $2 =~ 07:39:([0-9][0-9])([.]([0-9]+))? ]] || return 1
    printf '%s' "$((1798529940+10#${BASH_REMATCH[1]}))"
    if [[ "$3" == +%s%N ]]; then printf %.9s "${BASH_REMATCH[3]}000000000"; fi
}
"""
            env = {"HOME":str(self.root), "STATE":reply, "CHANGED":changed, "PATH":"/usr/bin:/bin:/sbin"}
            return run(["/bin/bash", "-se"], input=stub + input, timeout=timeout, env=env, **options)
        monkeypatch.setattr(subprocess, "check_output", ssh)
        def blocked():
            assert not self.minute()["已入"] and set(self.questions) == {"读"}
        invalid = (None, "", state.replace("inactive", "activating"), state.replace("success", "failed"),
                   state.replace("status=0", "status=1"), state.replace("/deploy.sh", "/other.sh"),
                   state.replace(start, ""), state.replace(start, "07:39:09.854016 UTC"),
                   state.replace("09.854016", "07.999999"), state.replace("09.854016", "10"))
        for reply in invalid:
            blocked()
        reply = state
        original = changed
        invalid_ctimes = ("", "08", "09.854016000", "09.854016001", "10.000000000")
        for invalid_time in invalid_ctimes:
            changed = f"2026-12-29 07:39:{invalid_time} +0000" if invalid_time else ""
            blocked()
        changed = original
        lock = site.parent/"pending"
        lock.touch()
        blocked()
        lock.unlink()
        lock.symlink_to("缺回执")
        blocked()
        lock.unlink()
        script.write_text("旧")
        blocked()
        script.write_text("新")  # 只差末尾一个换行也不是那一版
        blocked()
        script.write_text("新\n")
        (site/"ops/compose.yaml").write_text("四处还没对上")
        git(site, "commit", "-qam", "四处变动")
        target["oid"] = git(site, "rev-parse", "HEAD")
        blocked()
        target["oid"] = main
        git(site, "checkout", "-q", main)
        (site/"README.md").write_text("不影响四处与换版脚本")
        git(site, "add", "README.md")
        git(site, "commit", "-qm", "只改文档")
        assert git(site, "rev-parse", "HEAD") != main
        with monkeypatch.context() as delay:
            def delayed(*args, **kwargs):
                result = ssh(*args, **kwargs)
                delay.setattr(time, "time", lambda: self.trades.stat().st_mtime + 901)
                return result
            delay.setattr(subprocess, "check_output", delayed)
            blocked()
        assert self.minute()["已入"] == [NEXT] and self.questions[-1] == NEXT
        assert len(calls) == len(invalid) + len(invalid_ctimes) + 6

    def test_full_roundtrip_git(self, monkeypatch):
        root = self.root/"git"
        root.mkdir()
        git(root, "init", "-qb", "main")
        def revision(path):
            f = root/path
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("改")
            git(root, "add", path)
            git(root, "commit", "-qm", "一")
            return git(root, "rev-parse", "HEAD")
        self.book["commit"] = revision("ops/risk/guard.py")
        self.save()
        monkeypatch.setattr(pending, "host_git", lambda *args: git(root, *args))
        assert app.deployed(self.root, revision("README.md"))
        for path in ("user_data/DeepBid.py", "user_data/deepbid_live.py", "user_data/deepbid_feed.py", "user_data/deepbid_review.py", "user_data/deepbid_budget.py", "user_data/deepbid_sent.py", "user_data/deepbid_exclude.json", "user_data/native_bid_bot.py", "user_data/strategies/abc.py", "user_data/config-production.public.json", "ops/compose.yaml", "ops/risk/test.py"):
            assert not app.deployed(self.root, revision(path))
            git(root, "revert", "--no-edit", "HEAD")
            assert app.deployed(self.root, git(root, "rev-parse", "HEAD"))

        assert app.deployed(self.root, revision("ops/research/流水.py"))
        self.book["commit"] = revision("user_data/native_bid_bot.py")
        self.save()
        git(root, "revert", "--no-edit", "HEAD~1")
        assert not app.deployed(self.root, git(root, "rev-parse", "HEAD"))

    def test_one_left(self):
        (self.root/"host.json").write_text(json.dumps({"root": str(self.root)}))
        (self.online/"额度.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+600)))
        assert not self.minute()["双绿"] and not self.questions

    def test_green_then_red(self):
        reads = iter([page(self.runs), page(checks(HEAD, [RED, PASS]))])
        self.api[RUNS] = lambda *_: next(reads)
        assert not self.minute()["已入"] and self.questions == ["读"]

    def test_closed_and_draft_not_landed(self):
        self.pr["draft"] = True
        assert not self.minute()["双绿"]
        self.pr.update(state="closed", draft=False)
        assert not self.minute()["双绿"] and not self.questions

    def test_held_from_previous(self):
        self.two()
        self.api["queue"] = queued((7, HEAD))
        assert self.minute()["已入"] == [HEAD] and self.questions == ["读"]

    def test_waiting_for_result(self):
        saved = self.box/f"待驳/审-7-{HEAD}.json"
        saved.parent.mkdir(parents=True)
        saved.touch()
        assert not self.minute()["已入"] and HEAD not in self.questions
        done = self.box/"做过"/saved.name
        done.parent.mkdir()
        done.touch()
        assert self.minute()["已入"] == [HEAD]

    def test_times(self, monkeypatch):
        now = int(time.time())
        self.book.update(merged=now-2100, started=now-1800, verified=now-901)
        self.save()
        monkeypatch.setattr(time, "time", lambda: now)
        for age, expected in ((901, False), (900, True), (899, True), (-1, False)):
            os.utime(self.trades, (now-age,)*2)
            assert app.deployed(self.root, MAIN) == expected

    def test_partial_and_wrong_protection(self):
        trade = dict(is_open=True, trade_id=2, amount=.1, open_fill_timestamp=None)
        order = dict(is_open=True, filled=.05, ft_order_side="buy", order_id="3")
        stop = dict(is_open=True, ft_order_side="stoploss", amount=.1, order_id="4")
        for rows, ok in (([order], False), ([order, stop], True), ([order, dict(stop, amount=.01)], False), ([order, stop, stop], False),
                         ([order, dict(stop, is_open=False)], False), ([dict(order, filled=0)], True)):
            self.trades.write_text(json.dumps([dict(trade, orders=rows)]))
            assert app.deployed(self.root, MAIN) == ok

    @pytest.mark.parametrize("change", ["", "main", "target", "branch", "head", "pr", "draft", "closed", "queue", "deployed", "error"])
    def test_stale_pr_base(self, change):
        # #542 的 base.sha 留在旧提交。只在与队列的 main 不同时核实际目标，不能拿旧快照放行。
        self.pr["base"]["sha"] = OLD
        fresh = queued(*([(8, NEXT)] if change == "queue" else []))
        repo = fresh["data"]["repository"]
        if change == "main": repo["ref"]["target"]["oid"] = NEXT
        if change == "error": fresh["errors"] = [{"type": "INTERNAL"}]
        if change == "deployed": self.diff = "ops/risk/halt.py"
        repo["pullRequest"] = dict(id="别的" if change == "pr" else "点", headRefOid=NEXT if change == "head" else HEAD,
            state="CLOSED" if change == "closed" else "OPEN", isDraft=change == "draft",
            baseRef=dict(name="other" if change == "branch" else "main", target=dict(oid=NEXT if change == "target" else MAIN)))
        reads = iter((queued(), fresh))
        self.api["queue"] = lambda *_: next(reads)
        assert self.minute()["已入"] == ([HEAD] if not change else [])
        assert self.questions == ["读", "读"] + ([HEAD] if not change else [])
        queries = [r[3]["query"] for r in self.ready.asked if r[2] == "/graphql"]
        assert "pullRequest(" not in queries[0] and "pullRequest(number:7)" in queries[1]
        assert "baseRef{" in queries[1] and "baseRefOid" not in queries[1]

    def test_queue_alarm_recovers(self):
        board = self.root/"明山看板.md"
        other = "# 看板 ｜ 守护待核 ｜ 合并队列待核 ValueError 另案"
        board.write_text(other + "\n\n原记录")
        self.api["queue"] = {"errors": [{"type": "INTERNAL"}]}
        assert not self.minute()["已入"]
        title, rest = board.read_text().split("\n", 1)
        assert title == other + " ｜ 合并队列待核 ValueError"
        self.api["queue"] = queued()
        assert self.minute()["已入"] == [HEAD]
        assert board.read_text() == other + "\n" + rest

    @pytest.mark.parametrize("refusal", ["", " ｜ 合并队列待核 Refused"])
    def test_queue_timeout_recovers_with_another_head_blocked(self, refusal):
        board = self.root/"明山看板.md"
        keep = "# 看板 ｜ 合并队列待核 TimeoutError 另案" + refusal
        board.write_text(keep + "\n")
        (self.online/"派工.json").write_text(json.dumps({"拒绝": [HEAD], "已入": [NEXT]}))
        self.two()
        def timeout(*_):
            raise TimeoutError
        self.api["queue"] = timeout
        assert self.minute()["拒绝"] == [HEAD]
        assert board.read_text().splitlines()[0] == keep + " ｜ 合并队列待核 TimeoutError"
        self.api["queue"] = queued((8, NEXT))
        sheet = self.minute()
        assert board.read_text().splitlines()[0] == keep
        assert sheet["拒绝"] == [HEAD] and sheet["已入"] == [NEXT] and self.questions == ["读", "读"]

    def test_queue_alarm_kept_on_refusal(self):
        self.api["/graphql"] = {"errors": [{"type": "FORBIDDEN"}]}
        for _ in range(2):
            assert self.minute()["拒绝"] == [HEAD]
            assert "合并队列待核 Refused" in (self.root/"明山看板.md").read_text().partition("\n")[0]

    def test_main_moved(self):
        self.pr["base"]["sha"] = NEXT
        assert not self.minute()["已入"] and HEAD not in self.questions

    def test_invalid_current_receipt(self):
        self.book["sha256"].pop(FOUR[-1])
        self.save()
        assert not self.minute()["已入"] and HEAD not in self.questions
        self.book["sha256"][FOUR[-1]] = "2"*64
        self.book["guard"] = "margin"
        self.save()
        assert self.minute()["已入"] == [HEAD]

    def test_halted_during_list(self):
        def changed(*_):
            (self.root/"停").touch()
            return self.pr
        self.api["pulls/7"] = changed
        with pytest.raises(ValueError): self.minute()
        assert not self.questions


def test_handoff_5(ready, tmp_path):
    # 清空状态也不能自审。连 PR 和 committer 都看不出是谁写的。
    ready.replies["pulls/7/commits?per_page=100&page=1"] = [commit(HEAD, ADVISER)]
    assert not (tmp_path/"online").exists()
    with pytest.raises(ValueError, match="军师写过"): ready.run(verified=False)
    assert not any(r[2].endswith(("check-runs", "graphql")) for r in ready.asked)


@pytest.mark.parametrize("bad", [[], [commit(OLD, GENERAL)], [commit(HEAD, GENERAL)]])
def test_missing_commits(bad):
    call = Hub()
    call.pulls["pulls/7"][0]["commits"] = 2
    call.pulls["pulls/7/commits?per_page=100&page=1"] = [bad]
    with pytest.raises(ValueError): deliver(call, "7", HEAD, "success", SECRET)
    assert not call.posts


@pytest.mark.parametrize("change", [{"state": "closed"}, {"draft": True}, {"user": None}, {"head": at(HEAD, {"id": 2})}])
def test_commit_read_rechecks_source(change):
    call = Hub()
    call.pulls["pulls/7"][0].update(change)
    with pytest.raises(ValueError): deliver(call, "7", HEAD, "success", SECRET)
    assert not call.posts


def test_stand_veto_before_ci():
    # 御史实跑后否决，等 CI 时军师恢复。同头不能换人补出相反的绿灯。
    call = Hub()
    rows = [["实跑-御史", "7", HEAD, "failure", "【御史审】否决"], ["实跑-军师", "7", HEAD, "success", SECRET]]
    with pytest.raises(ValueError, match="否决"):
        pending.send(call, "7", HEAD, "success", SECRET, records=rows, down=set())
    assert not call.posts


@pytest.mark.parametrize("who,head", [("实跑-军师", OLD), ("实跑-大将军", HEAD), ("", HEAD)])
def test_app_requires_exact_run(ready, tmp_path, who, head):
    (tmp_path/"online").mkdir()
    dispatch.enter(tmp_path, who, "7", head, "success", SECRET)
    with pytest.raises(ValueError, match="实跑回执"): ready.run(verified=False)
    assert not any(r[2] == "/graphql" for r in ready.asked)


@pytest.mark.parametrize("pause", ["{", '{"refused": true, "until": 0}'])
def test_yushi_not_recovered(desk, pause):
    # 停派记录损坏或有平台拒绝未解除，不能把御史当作已经恢复的第二家。
    (desk.state/"online/停派-御史").write_text(pause)
    assert "yushi" in dispatch.unavailable(desk.state, desk.host)


def test_one_left_after_check(ready, tmp_path):
    (tmp_path/"online").mkdir()
    (tmp_path/"online/额度.json").write_text(json.dumps({"login": time.time()}))
    with pytest.raises(ValueError): ready.run()
    assert not any(r[2] == "/graphql" for r in ready.asked)


def test_late_counterexample(ready, monkeypatch):
    monkeypatch.setattr(app, "unresolved", lambda n, h: (n, h) == (7, HEAD))
    ready.replies["/graphql"] = {"data": {"dequeuePullRequest": {"mergeQueueEntry": {"id": "队"}}}}
    app.dequeue(7, OLD)
    app.dequeue(7, HEAD)
    queries = [req[3] for req in ready.asked if req[2] == "/graphql"]
    assert len(queries) == 1 and "dequeuePullRequest" in queries[0]["query"] and queries[0]["variables"]["p"] == "点"


def test_stand_receipt(ready, tmp_path, monkeypatch):
    (tmp_path/"online").mkdir(exist_ok=True)
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path), "御史": "gemini-x"}))
    (tmp_path/"online/额度.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+600)))
    why = pending.STAND + "看过"
    monkeypatch.setattr(sys.modules[__name__], "SECRET", why)
    for who, head in (("实跑-军师", HEAD), ("御史", HEAD), ("实跑-御史", OLD)):
        dispatch.enter(tmp_path, who, "7", head, "success", why)
        with pytest.raises(ValueError, match="回执"): ready.run()
    dispatch.enter(tmp_path, "实跑-御史", "7", HEAD, "success", why)
    assert ready.run()[0]["conclusion"] == "success"


@pytest.mark.parametrize("path", [f"活/审-7-{HEAD}-0.json", f"待判/审-7-{HEAD}-0.json", f"待驳/审-7-{HEAD}.json"])
def test_app_waits_for_yushi(ready, tmp_path, path):
    # 有反例没判，结论照发，但不入队。
    ready.replies[FILES] = [file("ops/backup.py")]
    report = tmp_path/"策略库/御史"/path
    report.parent.mkdir(parents=True); report.touch()
    assert [post["conclusion"] for post in ready.run()] == ["success"]
    assert ready.minute()["待判"] == [[7, HEAD, "claude"]] and not any(r[2] == "/graphql" for r in ready.asked)


@pytest.mark.parametrize("options,pr,touched", [
    ({"light": "failure"}, {}, None), ({"runs": [CI, PASS]}, {}, None), ({"fault": "CI又红"}, {}, None),
    ({}, {"draft": True}, None), ({}, {"head": at(NEXT)}, None),
    ({}, {}, file("ops/compose.yaml")), ({}, {}, file("ops/risk/halt.py")), ({}, {}, file("user_data/strategies/P01.py", "added")),
    ({}, {}, file("README.md", "renamed", previous_filename="ops/deploy/deploy.sh"))])
def test_no_autoqueue(ready, options, pr, touched):
    # 不再由发结论的入口直接放行。下一分钟的名单也要重新查这份 PR。
    ready.replies["pulls/7"].update(pr)
    if touched:
        ready.replies["pulls/7"]["changed_files"] = 101
        ready.replies[FILES] = [file(f"README{i}.md") for i in range(100)]
        ready.replies["pulls/7/files?per_page=100&page=2"] = [touched]
    ready.run(**options)
    assert not ready.waits and not any(row[0] == "大将军签名" for row in ready.asked)
    if options.get("runs"): ready.replies["queue"] = queued((7, HEAD))
    if "head" in pr: ready.replies[RUNS.replace(HEAD, NEXT)] = page([])
    assert ready.minute()["已入"] == ([HEAD] if options.get("runs") else [])
    assert not any(row[2] == "/graphql" and "enqueuePullRequest" in row[3]["query"] for row in ready.asked)


@pytest.mark.parametrize("end", ["成功", "未确认", "超时", "漏页"])
def test_queue_retry(ready, tmp_path, end):
    success, attempts = ready.replies["/graphql"], []
    if end == "漏页": ready.replies["pulls/7"]["changed_files"] = 2
    def retry(*_):
        attempts.append(1)
        if len(attempts) == 1: raise TimeoutError(SECRET)
        if len(attempts) == 2: return success | {"errors": [{"type": "INTERNAL", "message": SECRET}]}
        return success if end == "成功" else {"data": {"enqueuePullRequest": None}}
    ready.replies["/graphql"] = retry
    assert len(ready.run()) == 1 and not attempts
    if end == "漏页":
        with pytest.raises(ValueError): ready.minute()
        assert not attempts
        return
    for i in range(1 if end == "超时" else 3):
        sheet = ready.minute()
        assert len(attempts) == i+1 and not ready.waits
        assert sum(r[2] == "/graphql" and "mergeQueue(" in r[3]["query"] for r in ready.asked) == len(attempts)
    assert bool(sheet["已入"]) == (end == "成功")
    assert (tmp_path/"wake").exists()
    assert not any(s in (tmp_path/"明山看板.md").read_text() for s in (SECRET, "queue-token", "签名"))


def test_queue_deadline(monkeypatch):
    # 真计时器、假网络。已花掉的时间不能再分给下一个连接。
    monkeypatch.setattr(app, "ask", lambda: app.time.sleep(5))
    timed = app.App(until=app.time.monotonic()+.05)
    with pytest.raises(TimeoutError): timed.request()
    with pytest.raises(TimeoutError): timed.request()


@pytest.mark.parametrize("status,error,refused", [
    (401, {}, True), (403, {}, True), (429, {}, True), (429, None, True), (503, {}, False), (503, {"Retry-After":"120"}, True),
    (200, {"type":"FORBIDDEN"}, True), (200, {"type":"RATE_LIMITED"}, True),
    (200, {"type":"UNPROCESSABLE","message":"Pull request is not mergeable"}, True),
    (200, {"extensions":{"code":"UNAUTHORIZED"}}, True), (200, {"type":"INTERNAL"}, False)])
def test_queue_refusal(ready, monkeypatch, tmp_path, status, error, refused, request_api=app.ask):
    # 真解析、假连接。平台明确拒绝不换令牌重试，临时网络问题仍可重试。
    def body():
        if error is None: raise TimeoutError
        return json.dumps({"errors":[error], "message":SECRET}).encode()
    reply = types.SimpleNamespace(status=status, read=body, getheader=(error or {}).get)
    conn = types.SimpleNamespace(request=lambda *_: None, getresponse=lambda: reply, close=lambda: None)
    monkeypatch.setattr(app.http.client, "HTTPSConnection", lambda *args, **kwargs: conn)
    ready.replies["/graphql"] = request_api
    assert len(ready.run()) == 1 and not ready.waits
    for _ in range(3):
        sheet = ready.minute()
        assert not ready.waits and bool(sheet["拒绝"]) == refused
    assert sum(r[2] == "/graphql" and "enqueuePullRequest" in r[3]["query"] for r in ready.asked) == (1 if refused else 3)
    assert "合并队列" in (tmp_path/"明山看板.md").read_text()


@pytest.mark.parametrize("args", [["不认识"], ["7", HEAD, "neutral"], ["合并", "7"]])
def test_app_refuses(github, monkeypatch, args):
    monkeypatch.setattr(sys, "stdin", io.StringIO("原话"))
    with pytest.raises((SystemExit, KeyError)): app.main(*args)
    assert not [row for row in github[0][1:-1] if row[1] == "POST"]


@pytest.mark.parametrize("args", [("perm",), ("pr", "分支", "题"), ("pr", "分支", "题", "底")])
def test_app_retired(github, monkeypatch, args):
    asked, replies = github
    replies["pulls"] = MADE
    monkeypatch.setattr(sys, "stdin", io.StringIO("正文"))
    with pytest.raises(SystemExit): app.main(*args)
    assert not asked


def test_app_key(github, tmp_path):
    # 私钥别人能读，就不用它。
    (tmp_path/"private/junshi.pem").chmod(0o644)
    with pytest.raises(RuntimeError, match="权限"): app.main("get", "pulls/7")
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
    git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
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


@pytest.mark.parametrize("verb", ["add", "delete", "uncommitted"])
def test_writer_workflow(writing, github, verb):
    git, _, tree, far, made = writing
    file = tree/".github/workflows/ci.yml"
    file.parent.mkdir(parents=True)
    file.write_text("name: ci")
    if verb != "uncommitted":
        git(tree, "add", str(file))
        git(tree, "commit", "-qm", "加")
        if verb == "delete":
            git(tree, "update-ref", "refs/remotes/origin/main", "HEAD")
            git(tree, "rm", str(file))
            git(tree, "commit", "-qm", "删")
    made["head"]["sha"] = git(tree, "rev-parse", "HEAD")
    app.main("写作", BRANCH, "题")
    assert git(far, "rev-parse", f"refs/heads/{BRANCH}") == made["head"]["sha"]
    expected = {"metadata": "read", "contents": "write", "pull_requests": "write"}
    if verb != "uncommitted": expected["workflows"] = "write"
    assert github[0][1][3] == {"repositories": ["trader"], "permissions": expected}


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


@pytest.mark.parametrize("file", ["README.md", "ops/research/料/新.py", "ops/risk/halt.py", "AGENTS.md", "ops/dispatch/app.py", "ops/research/登记.json"])
def test_app_write_by_junshi(writing, github, tmp_path, monkeypatch, file):
    # 军师可接写任何一类。只改提交作者，推送、开 PR 的仍是原大将军 App。
    git, root, tree, far, made = writing
    (tree/file).parent.mkdir(parents=True, exist_ok=True)
    (tree/file).write_text('{"独验": {"甲": 1}}')
    git(tree, "add", file)
    git(tree, "commit", "-qm", file, "--author", ADVISER + " <t@t>")
    made["head"]["sha"] = git(tree, "rev-parse", "HEAD")
    monkeypatch.setenv("JUNSHI", "1")
    (tmp_path/"online").mkdir(exist_ok=True)
    app.main("写作", BRANCH, "题")
    assert git(far, "log", "-1", "--format=%an", BRANCH) == ADVISER
    assert [auth for auth, m, r, _ in github[0] if m == "POST" and r.endswith("/pulls")] == ["writer-token"]
    assert not (tmp_path/"online/军师写-5").exists()
    github[1][QUERY] = [made]
    run = subprocess.run
    def lost(args, **kwargs):
        result = run(args, **kwargs)
        if "push" in args: raise TimeoutError
        return result
    monkeypatch.setattr(subprocess, "run", lost)
    with pytest.raises(TimeoutError): app.main("写作", BRANCH, "题")
    assert not (tmp_path/"online/军师写-5").exists() and git(root, "rev-parse", BRANCH) == made["head"]["sha"]


@pytest.mark.parametrize("first,down,result", [
    ("codex", {"codex"}, "yushi"), ("claude", {"claude"}, "yushi"), ("codex", {"claude"}, "codex"),
    ("claude", {"codex"}, "claude"), ("yushi", set(), "yushi"), ("yushi", {"yushi"}, None),
    ("codex", {"claude", "yushi"}, None), ("claude", {"codex", "yushi"}, None), ("yushi", {"codex", "claude"}, None)])
def test_reviewers(first, down, result):
    assert pending.reviewer(first, down) == result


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
            return [pull(n, sha) for n, sha in heads.items()] if route.endswith("page=1") else []
        sha = route.split("/")[1]
        if route.endswith("/check-runs?per_page=100"):
            votes = [(*PASS[:2], verdicts[sha])] if sha in verdicts else []
            return page(checks(sha, [*votes, (*CI[:2], ci)]))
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
    (app.STATE/"online").mkdir(exist_ok=True)
    (app.STATE/"host.json").write_text(json.dumps({"root": "看板"}))
    app.main()
    assert told == [f"合并队列待核 {error.__name__}"]
    out = capsys.readouterr()
    assert json.loads(out.out) == [[0, 8, NEXT, "claude"], [2, 7, HEAD, "claude"]] and "断了" not in out.err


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
said = next((plan[k] for k, sign in dict(出题="只交题意", 驳="先当它是错的", 代="这份归你审", 审="审 PR #", 硬线="「硬线」第", 接口="官方文档和更新日志", 料="没检验过的数据").items() if sign in args[1]), None)
if isinstance(said, str): print(said, file=sys.stderr); sys.exit(1)
print("一句杂音", file=sys.stderr)
print(json.dumps(said if isinstance(said, dict) and "status" in said else {{"status": "SUCCESS", "usage": {{"total_tokens": 9}}, "structured_output": {{"条": said}} if isinstance(said, list) else said}}, ensure_ascii=False))
END_AGY
"""
WALL = '#!/bin/sh\necho "$@" >> "$0.log"\nwhile [ "$1" != -f ]; do shift; done; shift 2; exec "$@"\n'
TRUE, SMALL = "ops/risk/halt.py", "README.md"


def git(where, *args): return subprocess.run(["git", "-c", "user.name=a", "-c", "user.email=a@a", *args], cwd=where, check=True, capture_output=True, text=True).stdout.strip()


def test_repair_base(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-qb", "main")
    git(root, "remote", "add", "origin", ".")
    for name in ("user_data/config-production.public.json", "user_data/strategies/BouncePair.py",
                 "ops/compose.yaml", "ops/risk/nav.py", "ops/research/流水.py"):
        dest = root / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(Path(name).read_bytes())
    git(root, "add", ".")
    git(root, "commit", "-qm", "初版")
    monkeypatch.setattr(app, "__file__", str(root / "ops/dispatch/app.py"))
    monkeypatch.setattr(pending, "__file__", str(root / "ops/dispatch/pending.py"))
    def change(name, label):
        with (root / name).open("a") as stream:
            stream.write("\n# " + label + "\n")
        git(root, "commit", "-qam", label)
        return git(root, "rev-parse", "HEAD")
    path = "ops/risk/nav.py"
    bad = change(path, "一")
    main = change("ops/research/流水.py", "二")
    assert app.release(main) == app.release(bad)
    git(root, "checkout", "-qb", "next", bad)
    fix = change(path, "三")
    assert app.repairing(fix, main, path, [app.release(bad)])
    assert not app.repairing(fix, main, path, [app.release(fix)])
    mixed = change("ops/research/流水.py", "交收")
    assert app.repairing(mixed, bad, path, [app.release(bad)])
    # 修复带回候选后，流水也随版交付。即使入口都在退回清单中，也不能顺带改流水。
    added = (*app.NATIVE, "user_data/DeepBid.py", "ops/risk/beat.py")
    for name in added: (root / name).write_text("# 入口")
    git(root, "add", *added)
    git(root, "commit", "-qm", "入口")
    head = git(root, "rev-parse", "HEAD")
    assert not app.repairing(head, bad, path, [app.release(bad)])
    assert not app.repairing(head, bad, "\n".join((path, *added)), [app.release(bad)])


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
    monkeypatch.setenv("GIT_AUTHOR_NAME", GENERAL)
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
        return json.dumps({"state": "open", "draft": False, "head": at(heads[int(args[-1].split("/")[-1])]), "base": {"ref":"main","repo":{"id":1}}, "user":{"login":"lianghua-dajiangjun[bot]"}})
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


def review(check="test -f ops/risk/halt.py"):
    return dict(next=1, checkpoint="看过", stop="", check=check, verdict="通过")


@pytest.mark.parametrize("model,urgent", [("gemini-4-neon-xhigh", False), ("gemini-4-neon-high", True)])
def test_yushi_fixed_effort(desk, model, urgent):
    # 型号已带档位。另传默认 high 或真钱 xhigh 会让 agy 在开工前就拒绝，硬线和代审都拿不到回执。
    desk.host["御史"] = model
    if urgent: desk.plan(prs=(7,), dry=True, 代=review())
    else: desk.plan(硬线=[])
    assert yushi.turn(urgent, desk.state)
    args, = desk.calls()
    assert args[args.index("--model")+1] == model
    assert not any(arg == "--effort" for arg in args)


def test_yushi_model(desk):
    desk.host.update(型号={"御史": "gemini-a"}, 档位={"普通": "medium"})
    desk.plan(prs=(8,), dry=True, 代=review("test -f README.md"))
    assert yushi.turn(True, desk.state)
    desk.host.update(型号={"yushi": "gemini-b"}, 档位={"真钱": "high"})
    desk.plan(prs=(7,), dry=True, 代=dict(status="SUCCESS", model="gemini-real", structured_output=review()))
    assert yushi.turn(True, desk.state)
    assert [(a[a.index("--model")+1], a[a.index("--effort")+1]) for a in desk.calls()] == [("gemini-a", "medium"), ("gemini-b", "high")]
    why = dispatch.ledger(desk.state)[-1][-1]
    assert why == "【御史审】看过（御史，型号 gemini-real）" and why in desk.said.read_text()


@pytest.mark.parametrize("number,normal,higher", [(8, "high", "xhigh"), (7, "xhigh", "max")])
def test_yushi_promotion(desk, number, normal, higher):
    # 中间的额度拒绝和登录失效不计失败，也不能抹掉第一次失败。
    for result, login, delay in ((review("exit 3"), 0, 301), (dict(status="ERROR", error="quota"), 0, 1801),
                                  (dict(status="ERROR", error="login"), 1, 61), (review("false"), 0, 601)):
        desk.plan(prs=(number,), dry=True, 代=result, login=login)
        assert not yushi.turn(True, desk.state) and not desk.said.exists() and not dispatch.ledger(desk.state)
        desk.now += delay
    desk.plan(prs=(number,), dry=True, 代=review("test -f AGENTS.md"))
    assert yushi.turn(True, desk.state)
    assert [args[args.index("--effort")+1] for args in desk.calls()] == [normal]*4 + [higher]


def test_yushi_late_judgment(desk, monkeypatch):
    # 同头独审已经发过，后来两条仍须逐条判，代判不能再发一次独审。
    head = desk.heads[7]
    desk.plan(prs=(7,), dry=True, 代=review())
    assert yushi.turn(True, desk.state)
    sent = desk.said.read_text()
    monkeypatch.setattr(app, "STATE", desk.state)
    original = row(run=f"test -f {TRUE}")
    one, two = (desk.box/f"{folder}/审-7-{head}-{i}.json" for i, folder in enumerate(("待判", "活")))
    for item in (one, two):
        item.parent.mkdir(exist_ok=True)
        item.write_text(json.dumps(dict(original, 提交=head, 重跑=0)))
    for delay, reply in [(301, []), (601, [row("改条")]), (1201, [row("驳倒：不存在", run="exit 19")])]:
        desk.plan(prs=(7,), dry=True, 驳=reply)
        assert not yushi.turn(True, desk.state) and one.exists() and two.exists() and app.unresolved(7, head)
        desk.now += delay
    proof = row("驳倒：当前头已有保护", run=f"test -f {TRUE}")
    desk.plan(prs=(7,), dry=True, 驳=[proof])
    assert yushi.turn(True, desk.state) and not one.exists() and two.exists()
    denied = desk.files("不成立")[one.name]
    assert denied["复核命令"] == proof["命令"] and denied["判者"] == "御史" and proof["说"] in denied["为什么"]
    assert len(dispatch.ledger(desk.state)) == 1 and app.unresolved(7, head)
    desk.plan(prs=(7,), dry=True, 驳=[original])
    assert yushi.turn(True, desk.state) and not two.exists()
    assert desk.files("成立")[two.name]["复核提交"] == head and desk.said.read_text() == sent
    assert dispatch.ledger(desk.state)[-1][:4] == ["实跑-御史", "7", head, "failure"] and app.unresolved(7, head)


@pytest.fixture
def late_report(desk):
    head = desk.heads[7]
    item = desk.box/f"待判/审-7-{head}-0.json"
    item.parent.mkdir(parents=True)
    item.write_text(json.dumps(dict(row(), 提交=head, 重跑=0)))
    return item


def test_yushi_halt_reread(desk, late_report):
    # 只剩一家时名单暂空，复读后才能把迟交的反例派给第二家。
    desk.plan(left(.74, .83), dry=True, 硬线=[])
    (desk.state/"halt-backup-v5").mkdir()
    (desk.state/"halt-backup-v5/halt").touch()
    yushi.remember(desk.state, desk.now)
    assert dispatch.unavailable(desk.state, desk.host) == {"claude", "yushi"}
    yushi.turn(False, desk.state)
    assert yushi.budget.shares == [.74, .83] and dispatch.unavailable(desk.state, desk.host) == {"claude"}
    assert not desk.calls() and late_report.exists()


def test_yushi_report_replaced(desk, late_report, monkeypatch):
    desk.plan(prs=(7,), dry=True, 驳=[row()])
    verify = yushi.verify
    newer = dict(json.loads(late_report.read_text()), 说="另一条")
    def swap(*args, **kw):
        verify(*args, **kw)
        late_report.write_text(json.dumps(newer))
    monkeypatch.setattr(yushi, "verify", swap)
    yushi.turn(True, desk.state)
    assert json.loads(late_report.read_text()) == newer and not dispatch.ledger(desk.state)
    assert not desk.files("成立") and not desk.files("不成立") and not desk.said.exists()


def test_handoff_1(desk, monkeypatch):
    # 大将军停。真的在临时仓库里接写、提交，御史拿这一头独审。
    job = ("守护", "读", TRUE, "验")
    (desk.state/"online/额度-codex.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+600)))
    assert roster.choose(desk.state, [], [job], set(), 6, codex=True) == [job]
    def writer(work, tree, env, *args, **kwargs):
        assert env["GIT_AUTHOR_NAME"] == ADVISER
        (tree/TRUE).parent.mkdir(exist_ok=True)
        (tree/TRUE).write_text("接写")
        git(tree, "add", TRUE)
        dispatch.git(tree, env, "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-qm", "守护")
        head = desk.heads[7] = git(tree, "rev-parse", "HEAD")
        assert git(tree, "log", "-1", "--format=%an") == ADVISER
        git(desk.root.parent/"far", "fetch", "-q", str(tree), head + ":refs/heads/接写")
        return review() | {"verdict": ""}, tree
    monkeypatch.setattr(dispatch, "claude", writer)
    assert not dispatch.counsel(*job, state=desk.state)
    desk.plan(prs=(7,), 代=review("grep -q 接写 ops/risk/halt.py"))
    assert yushi.turn(True, desk.state)
    assert desk.said.read_text() == f"7 {desk.heads[7]} success 【御史审】看过\n"


def test_handoff_2(desk):
    # 三次都碰同一份守护。空命令和失败的命令都不能留下可补发的结论。
    for check in (" \n ", "exit 17"):
        desk.plan(prs=(7,), dry=True, 代=review(check), 审=[])
        yushi.turn(True, desk.state)
        assert not desk.said.exists() and not dispatch.ledger(desk.state) and not desk.files("做过")
        desk.now += 1300
    desk.plan(prs=(7,), dry=True, 代=review())
    assert yushi.turn(True, desk.state)
    assert desk.said.read_text() == f"7 {desk.heads[7]} success 【御史审】看过\n"
    log = (desk.home.parent/"wall.log").read_text()
    assert "LOCAL=1" in log and "/bin/bash -eo pipefail -c test -f ops/risk/halt.py" in log
    assert len([p for p in desk.state.glob("online/*/check.txt") if "退出码 0" in p.read_text()]) == 1


def test_handoff_4(desk, monkeypatch, capsys):
    # 大将军写完军师又改，互换顺序也一样。只看最后一条或第一页会漏掉另一家。
    answers = hub()
    answers["pulls/7"][0]["commits"] = 101
    answers["pulls/7/commits?per_page=100&page=1"] = [[commit(f"{i:040x}", ADVISER) for i in range(100)]]
    answers["pulls/7/commits?per_page=100&page=2"] = [[commit(HEAD, GENERAL)]]
    pending.serve(lambda route: answers[route].pop(0))
    jobs = json.loads(capsys.readouterr().out)
    assert [2, 7, HEAD, "yushi"] in jobs
    assert not roster.choose(desk.state, [("7", HEAD, "yushi")], [], set(), 6)
    git(desk.root, "checkout", "-q", "pr7")
    monkeypatch.setenv("GIT_AUTHOR_NAME", ADVISER)
    git(desk.root, "commit", "--allow-empty", "-qm", "接写")
    desk.heads[7] = git(desk.root, "rev-parse", "HEAD")
    git(desk.root, "push", "-q", str(desk.root.parent/"far"), "pr7")
    git(desk.root, "checkout", "-q", "main")
    desk.plan(prs=(7,), 代=review())
    assert yushi.turn(True, desk.state)
    assert desk.said.read_text() == f"7 {desk.heads[7]} success 【御史审】看过\n"


def test_handoff_6(desk, monkeypatch):
    # 普通 PR 在前。只有大将军在线，写作不停，审查、补发和入队都等。
    desk.plan(prs=(8, 7), dry=True, 代=review())
    model = desk.host.pop("御史")
    answers = hub(files=([file(SMALL)],))
    # 名单中 8 号是守护，7 号普通，使用临时仓库里各自的真头。
    desk.heads[7], desk.heads[8] = desk.heads[8], desk.heads[7]
    answers = json.loads(json.dumps(answers).replace(HEAD, desk.heads[7]).replace(NEXT, desk.heads[8]))
    desk.host["待审"] = entry(answers)
    (desk.state/"online/待写.csv").write_text("活,读,写,验\n下一件,读,other.md,查\n")
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job))
    monkeypatch.setattr(roster, "pace", lambda *_: {"级": 2})
    monkeypatch.setattr(roster, "sync", lambda *_: None)
    monkeypatch.setattr(roster, "daily", lambda *_: None)
    monkeypatch.setattr(roster, "capacity", lambda: 18)
    roster.run(desk.state)
    assert started == [("下一件", "读", "other.md", "查")]
    assert not yushi.turn(True, desk.state) and not desk.said.exists()
    monkeypatch.setattr(app, "STATE", desk.state)
    monkeypatch.setattr(app.App, "__enter__", lambda self: self)
    monkeypatch.setattr(app.App, "__exit__", lambda *args: None)
    monkeypatch.setattr(app.App, "call", lambda self, route: answers[route].pop(0))
    posted = []
    monkeypatch.setattr(pending, "vouch", lambda *a, **kw: posted.append("补发"))
    monkeypatch.setattr(app, "land", lambda *a: posted.append("入队"))
    app.main()
    assert not posted
    for path in (SMALL, TRUE):
        call = Hub(files=([file(path)],))
        seen = ["实跑-御史", "7", HEAD, "success", "【御史审】看过"]
        with pytest.raises(ValueError):
            pending.send(call, *seen[1:], records=[seen], down=dispatch.unavailable(desk.state, desk.host))
        assert not call.posts
    desk.host["御史"] = model
    assert yushi.turn(True, desk.state)
    assert desk.said.read_text() == f"8 {desk.heads[8]} success 【御史审】看过\n"


def test_money_first(desk):
    # 周剩一成只审真钱的，反例在墙里重跑过才留，PR 上只写有几条。
    desk.plan(left(.9, .1), prs=(8, 7), 审=[row(), row("跑不出来", run="false")])
    assert not yushi.turn(False, desk.state)
    assert yushi.turn(True, desk.state) and not desk.calls() and yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    kept, = desk.files("活").values()
    assert kept["说"] == "反例" and [r["重跑"] for r in desk.files("做过")[f"审-7-{desk.heads[7]}.json"]["条"]] == [0, 1]
    assert desk.said.read_text() == f"御史 7 御史　头提交 {desk.heads[7]}：照着跑得出来的反例 1 条。原文只在本机，由独审重放。\n" and (desk.state/"wake").exists()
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


def test_readonly_main_rules(desk, monkeypatch):
    # 御史独审不能调终端。PR 改写了规矩，仍能读到主线原件，待审文件也保持原样。
    git(desk.root, "checkout", "-q", "pr7")
    (desk.root/"AGENTS.md").write_text("待审文字")
    git(desk.root, "commit", "-qam", "改规矩")
    desk.heads[7] = git(desk.root, "rev-parse", "HEAD")
    git(desk.root.parent/"far", "fetch", "-q", str(desk.root), "pr7:refs/heads/pr7")
    git(desk.root, "checkout", "-q", "main")
    run, seen = yushi.run_model, []
    def inspect(*args):
        result = run(*args)
        tree, = (desk.home/"tree").iterdir()
        seen.append(((tree/".git/AGENTS.main.md").read_text(), (tree/"AGENTS.md").read_text()))
        return result
    monkeypatch.setattr(yushi, "run_model", inspect)
    desk.plan(prs=(7,), dry=True, 代=review())
    assert yushi.turn(True, desk.state)
    assert seen == [("规矩", "待审文字")] and ".git/AGENTS.main.md" in desk.calls()[0][1]


@pytest.mark.parametrize("verdict,light", [("通过", "success"), ("否决", "failure")])
def test_stand_in(desk, verdict, light):
    # 军师额度用尽，普通和真钱都由御史照同一份回执审。ci 没出结果的只补发，不重审。
    good = dict(next=1, checkpoint="看过\n没事", stop="", check="test -f AGENTS.md", verdict=verdict)
    desk.plan(prs=(8, 7), dry=True, 代=good, 审=[])
    early = desk.said.with_name("send.early"); early.touch()
    assert not yushi.turn(True, desk.state) and "异常" not in desk.board.read_text()
    early.unlink(); yushi.rest.clear()
    assert yushi.turn(True, desk.state) and yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    assert desk.said.read_text().splitlines() == [f"8 {desk.heads[8]} {light} 【御史审】看过 没事"] * 2 + [f"7 {desk.heads[7]} {light} 【御史审】看过 没事"]
    first, second = desk.calls()
    assert "--dangerously-skip-permissions" not in first and "command(*)" in first[first.index("--settings")+1]
    assert "不上网" in first[1] and "read_url(*)" in first[first.index("--settings")+1] and "不上网" in second[1]
    assert all("规矩以 main 的 AGENTS.md 为准" in args[1] for args in (first, second))


@pytest.mark.parametrize("same", [True, False])
def test_replay_resume(desk, monkeypatch, same):
    get = subprocess.check_output
    pr = {"state": "open", "draft": False, "head": at(desk.heads[7]), "base": {"ref":"main","repo":{"id":1}}, "user":{"login":"lianghua-dajiangjun[bot]"}}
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
    # 重放途中合入或换头，按旧提交交独审复核，不在 PR 上给新头写结论。
    desk.plan(prs=(7,), 审=[row()])
    head, invoke, get = desk.heads[7], yushi.invoke, subprocess.check_output
    pr = {"state": "open", "draft": False, "head": at(head), "base": {"ref":"main","repo":{"id":1}}, "user":{"login":"lianghua-dajiangjun[bot]"}}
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
    (desk.root/"ops/research/screen.py").write_text("改检验")
    git(desk.root, "add", "ops/research/screen.py")
    git(desk.root, "commit", "-qm", "改检验")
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
    # 读取额度失败只重放交过的反例，不补发结论，不起新会话、不撤登录提醒。
    desk.plan({"读不到": 1}, prs=(8, 7), dry=True, login=1)
    dispatch.enter(desk.state, "实跑-御史", "8", desk.heads[8], "success", "【御史审】看过")
    assert not yushi.turn(True, desk.state) and not desk.said.exists() and not desk.calls()
    (desk.box/"待驳").mkdir(parents=True)
    saved = desk.box/f"待驳/审-7-{desk.heads[7]}.json"
    saved.write_text(json.dumps({"提交": desk.heads[7], "条": [row()]}))
    assert yushi.turn(True, desk.state) and desk.files("活") and not desk.calls()
    assert "御史 登录失效" in desk.board.read_text()


def test_stand_in_waits(desk):
    # 手上正审着的不抢。带独验的也能交御史实跑。
    desk.plan(prs=(8,), dry=True, 代={}, 审=[])
    with dispatch.claim(desk.state, ("8", desk.heads[8])): assert not yushi.turn(True, desk.state)
    assert not desk.calls() and "异常" not in desk.board.read_text()
    git(desk.root, "checkout", "-q", "pr8")
    (desk.root/"ops/research/登记.json").write_text('{"独验": {"甲": 1}}')
    git(desk.root, "commit", "-qam", "独验"); head = desk.heads[8] = git(desk.root, "rev-parse", "HEAD"); git(desk.root, "checkout", "-q", "main")
    git(desk.root, "push", "-q", str(desk.root.parent/"far"), "pr8")
    desk.plan(prs=(8,), dry=True, 代=review("grep -q 独验 ops/research/登记.json"))
    assert yushi.turn(True, desk.state) and desk.said.read_text() == f"8 {head} success 【御史审】看过\n"


@pytest.mark.parametrize("reason", ["登录", "额度", "启动"])
def test_stand_after_counterexample(desk, reason):
    # 先找过反例，主审后来停了，同一头也要再独审。历史记号不参与选择。
    desk.plan(prs=(7,), 审=[], 代=review())
    (desk.state/"online/军师写-7").touch()
    assert yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    assert not dispatch.ledger(desk.state)
    info = {"登录": {"login": True}, "启动": {"startup": True}, "额度": {"status": "rejected", "resetsAt": time.time()+600}}[reason]
    dispatch.usage(desk.state/"online/额度.json", info)
    assert yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    assert desk.said.read_text().endswith(f"7 {desk.heads[7]} success 【御史审】看过\n")
    assert dispatch.ledger(desk.state)[-1][:4] == ["实跑-御史", "7", desk.heads[7], "success"]
    assert len(desk.calls()) == 2


@pytest.mark.parametrize("change", [dict(usage=left(.1)), dict(代=dict(next=1, checkpoint="x", stop="", check="false", verdict="通过")), dict(代={"verdict": "通过"})])
def test_stand_in_refused(desk, change):
    # 只剩一成、验收命令跑不过、回执不全，都不发。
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


@pytest.mark.parametrize("reply", [
    [], [row("另一条")], [row(run="true")], [row("驳倒：  ")], [row("驳倒：有保护", run=" ")],
    [row("驳倒：有保护", run="false")], [row(), row()], [dict(row(), 驳倒=True)]])
def test_rebuttal_matches(desk, reply):
    desk.plan(硬线=[row()], 驳=reply)
    assert not yushi.turn(False, desk.state) and not desk.files("活") and not desk.files("做过")
    waiting, = desk.files("待驳").values()
    assert waiting["条"][0]["重跑"] == 0 and "驳倒" not in waiting["条"][0]


def test_yushi_proof(desk, monkeypatch):
    # 原命令留下的文件不能充当证据，程序要在同提交的新克隆上跑命令。
    proof = row("驳倒：前提不成立", run='test ! -e 临时 && test -f AGENTS.md && test -z "$(git status --porcelain)"')
    desk.plan(硬线=[row(run="touch 临时")], 驳=[proof])
    original, commands = yushi.invoke, []
    def run(args, source, log, tree, *rest, **kw):
        commands.append((args[-1], tree))
        return original(args, source, log, tree, *rest, **kw)
    monkeypatch.setattr(yushi, "invoke", run)
    assert yushi.turn(False, desk.state) and not desk.files("待驳") and not desk.files("活")
    assert [c for c, _ in commands] == ["touch 临时", proof["命令"]] and commands[0][1] != commands[1][1]
    item, = desk.files("做过").values()
    result, = item["条"]
    assert result["驳倒"] is True and result["驳回执"] == proof and result["驳重跑"] == 0
    prompt = desk.calls()[-1][1]
    assert "驳倒：" in prompt and "不许交空" in prompt and "驳倒了交空" not in prompt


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
    desk.plan(驳=[row("驳倒：前提不成立")])
    assert yushi.turn(False, desk.state) and not saved.exists() and len(desk.calls()) == (1 if old else 3)
    assert desk.files("做过")[saved.name]["条"][1]["驳倒"] is True
    assert not desk.files("活") and not (desk.state/"wake").exists()


def test_idle(desk):
    # 硬线、接口逐条，做过的不重做。驳倒的不留。然后找料，考过的网址不收，报过的告诉下一个。
    desk.plan(left(.9, 1), 硬线=[row("假的")], 驳=[row("驳倒：前提不成立")])
    for _ in range(14): assert yushi.turn(False, desk.state)
    assert not desk.files("活") and len(desk.files("做过")) == 14 and "假的" in desk.calls()[-1][1] and "K 线、标记价" in desk.calls()[-1][1]
    desk.plan(料=[row("旧", "https://old.example.com/a?x=1"), row("新", "https://new.example.com/b")])
    assert yushi.turn(False, desk.state)
    assert [f["说"] for f in desk.files("活").values()] == ["新"] and "料-1.json" in desk.files("做过")
    desk.host.pop("御史")
    assert not yushi.turn(False, desk.state)


@pytest.mark.parametrize("week,days,lanes,said", [(.88, 6.9, 3, "找料三路"), (.86, 6.9, 3, "找料三路"), (.85, 6.9, 3, "找料三路"), (.5, 3.5, 3, "找料三路"), (.6, 3.5, 6, "加到六路"), (.4, 3.5, 3, "找料三路"),
                                                  (.58, 6.9, 3, "找料三路"), (4/7, 6.9, 3, "找料三路"), (.57, 6.9, 0, "用快了"),
                                                  (.14, 3.5, 0, "用快了"), (.11, 2, 6, "加到六路"),
                                                  (.2, .5, 6, "加到六路"), (.1, .5, 0, "只剩一成，只审碰真钱的")])
def test_pace_of_the_week(desk, week, days, lanes, said):
    # 一周用掉的跟日子比。提前超过两天不派新普通活，慢了多开三路，同时在办的满了不再派。
    desk.now = 1_800_000_000.0000007  # 回执转 ISO 后向上取整，距刷新恰好 48 小时也应放开。
    desk.plan(left(1, week, days))
    assert yushi.allowance(desk.state, desk.root) == (week, lanes, not lanes)
    assert said in (desk.state/"online/额度-御史.txt").read_text()
    desk.did(*(f"做过/{name}.json" for name in yushi.chores(desk.box, 0)))
    assert bool(yushi.turn(False, desk.state)) == bool(lanes)
    yushi.doing.update("一二三")
    assert bool(yushi.turn(False, desk.state)) == (lanes == 6)


@pytest.mark.parametrize("legacy", [True, False])
def test_yushi_receipt_clears_only_older_interruptions(desk, legacy):
    # 只审真钱时收到一份有效回执。重启后无需再发请求，旧中断能撤，其他活照旧等着。
    week = time.strftime("%G%V")
    prior = f"御史 硬线-1-{week} 没交回成功回执，退出码 3"
    later = f"御史 硬线-2-{week} 没交回成功回执，退出码 1"
    busy, saved = f"硬线-3-{week}", f"接口-1-{week}"
    keep = [f"御史 {busy} 没交回成功回执，退出码 1", f"御史 {saved} 复核没交回成功回执，退出码 1",
            f"御史 硬线-1-{week} 没办成 PermissionError", "御史有反例等重放", "御史 登录失效"]
    desk.plan(left(.2), prs=(7,), 审=[row()])
    assert yushi.turn(True, desk.state)
    if legacy:
        receipt, = (desk.box/"做过").glob("审-*.json")
        data = json.loads(receipt.read_bytes())
        data.pop("收件", None)
        receipt.write_text(json.dumps(data))
        log, = (desk.state/"online").glob("*/session.jsonl")
        os.utime(log, (desk.now, desk.now))
    done, active = desk.files("做过"), desk.files("活")
    assert len(done) == len(active) == 1
    stamp = desk.now
    log = desk.root/"工作记录.md"
    def entry(text, when):
        at = time.strftime("%F %T", time.gmtime(when+32400))
        return f"- {at} JST　**异常**　{text} <!-- 旧记录 -->\n"
    desk.board.write_text(" ｜ ".join(["# 明山看板", prior, later, *keep])+"\n")
    log.write_text(entry(later, stamp+60)+"".join(entry(t, stamp-60) for t in [prior, later, *keep]))
    desk.now += 120
    yushi.doing.add(busy)
    yushi.rest[saved] = desk.now + 300
    desk.did(f"待驳/{saved}.json")
    yushi.budget = yushi.Budget()
    assert not yushi.turn(False, desk.state)
    head = desk.board.read_text().splitlines()[0]
    assert prior not in head and all(t in head for t in [later, *keep])
    assert len(desk.calls()) == 1 and desk.files("做过") == done and desk.files("活") == active
    assert f"{saved}.json" in desk.files("待驳") and f"硬线-1-{week}" in yushi.chores(desk.box, 0)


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
    assert "只取开发段" in prompt and "不算收益" in prompt
    for old in (desk.box/"做过").glob("料-*.json"): old.rename(old.with_name("旧题-" + old.name))
    assert yushi.turn(False, desk.state) and len(calls) == 1


def test_source_retry(desk):
    # 命令写坏的下一件还能报，已跑通的仍按说法和料源去重。
    desk.did(*(f"做过/{name}.json" for name in yushi.chores(desk.box, 0)))
    bad, good = row("待重报", "https://a.example.com/x"), row("已跑通", "https://b.example.com/y")
    desk.plan(料=[bad | {"命令": "false"}, good])
    assert yushi.turn(False, desk.state)
    desk.plan(料=[bad, good])
    assert yushi.turn(False, desk.state)
    prompt = desk.calls()[-1][1]
    assert "待重报" not in prompt and "a.example.com/x" not in prompt
    assert "已跑通" in prompt and "b.example.com/y" in prompt
    assert [r["重跑"] for r in desk.files("做过")["料-2.json"]["条"]] == [0, "考过、下过"]
    assert sorted(f["说"] for f in desk.files("活").values()) == ["已跑通", "待重报"]


def test_keep_looking_after_twenty(desk):
    # 20 份都没找到新料，额度不足时只审真钱。恢复后接第 21 份，不重做也不多开。
    desk.did(*(f"做过/{key}.json" for key in yushi.chores(desk.box, 0)), *(f"做过/料-{n}.json" for n in range(1, 21)))
    desk.plan(left(.3))
    assert not yushi.turn(False, desk.state)
    desk.plan(left(.8, .5, 3.5))
    yushi.doing.update("一二三")
    assert not yushi.turn(False, desk.state)
    yushi.doing.clear()
    assert yushi.turn(False, desk.state) and "料-21.json" in desk.files("做过")
    assert not (desk.state/"wake").exists() and len(desk.calls()) == 1
    prompt = desk.calls()[0][1]
    assert "为什么以后还有" in prompt and "不改名重考" in prompt and "旧数据" in prompt


@pytest.mark.parametrize("five,week", [(.31, .66), (.30, .66), (.01, .01), (.8, .10), (.8, .1001)])
def test_yushi_stop(desk, five, week):
    # 两窗都高于留量才做普通活。真钱只要两窗都没见底就能做。
    desk.plan(left(five, week), prs=(7,), 审=[], 硬线=[])
    ordinary = five > .30 and week > .10
    assert bool(yushi.turn(False, desk.state)) == ordinary
    assert yushi.turn(True, desk.state) and len(desk.calls()) == 1 + ordinary


def test_yushi_week_ahead(desk):
    desk.plan(left(.9, .44, 6.9), prs=(8, 7), dry=True, 代=review())
    assert not yushi.turn(False, desk.state)
    for _ in range(2): yushi.turn(True, desk.state)
    call, = desk.calls()
    assert "审 PR #7" in call[1]


def test_yushi_waiting_for_reserve(desk):
    # 排在前面的普通代审暂时不能派，下一轮仍能找到后面的真钱 PR。
    desk.plan(left(.30), prs=(8, 7), dry=True, 代=review())
    for _ in range(2): yushi.turn(True, desk.state)
    call, = desk.calls()
    assert "审 PR #7" in call[1]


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
    # 同一审查不能重复领。普通巡检在余额不足时仍要等待。
    desk.plan(left(.30), prs=(7, 7), 审=[], 硬线=[])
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
            desk.plan(left(.30), 硬线=[])
            assert yushi.allowance(desk.state, desk.root) == (.30, 0, True)  # 另一线程已读到扣量
        else: desk.host.pop("御史", None)
        return scoped(*a, **kw)
    with monkeypatch.context() as m:
        m.setattr(yushi, "scoped", prepare)
        assert not yushi.turn(False, desk.state)
    assert not desk.calls() and not yushi.budget.logs
    assert bool(desk.files("待驳")) == (case == "待驳撤配")


def test_yushi_failed_spawn(desk, monkeypatch):
    desk.plan(left(.9, .17), prs=(7,))
    popen, failed = subprocess.Popen, []
    def launch(args, **kw):
        if "--print-timeout" in args:
            failed.append(True)
            raise OSError
        return popen(args, **kw)
    monkeypatch.setattr(subprocess, "Popen", launch)
    assert not yushi.turn(True, desk.state) and failed and not yushi.budget.logs
    assert "yushi" in dispatch.unavailable(desk.state, desk.host)


def test_yushi_unchanged_report(desk, monkeypatch):
    # 两次读数相同只刷新时刻，不重写内容。
    def read(week):
        desk.plan(left(.9, week))
        assert yushi.allowance(desk.state, desk.root)[0] == week
    read(.05)
    read(.04)
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    read(.04)
    assert yushi.budget.permits(True) and not yushi.budget.permits(False)
    monkeypatch.setattr(yushi, "replace_file", lambda *a: pytest.fail("无变化不重写"))
    status = desk.state/"online/额度-御史.txt"
    os.utime(status, (desk.now - 7200,) * 2)
    read(.04)
    assert status.stat().st_mtime > desk.now - 3600


@pytest.mark.parametrize("five", [0, None])
def test_yushi_stop_running(desk, monkeypatch, five):
    # 真钱耗尽才停。收到明确额度回执时其他线程不能再领。
    desk.plan(prs=(7,))
    launch, stopped, starts = subprocess.Popen, [], []
    if five is None:
        saved = desk.box/"待驳/硬线-1-上周.json"
        saved.parent.mkdir(parents=True)
        saved.write_text(json.dumps({"提交": desk.heads[7], "条": [row() | {"重跑": 0}]}))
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
            kw["stdout"].write(b'{"status":"ERROR","error":"quota exhausted"}\n')
        else:
            kw["stdout"].write(json.dumps({"status": "SUCCESS", "structured_output": {"条": [row()]}}).encode())
            desk.plan(left(five), prs=(7,))
            yushi.budget.checked = time.monotonic() - 31
        kw["stdout"].flush()
        return Session()
    def stop(pid, sig):
        stopped.append((pid, sig))
        if sig == signal.SIGKILL: raise ProcessLookupError
    monkeypatch.setattr(subprocess, "Popen", start)
    monkeypatch.setattr(os, "killpg", stop)
    if five is None:
        assert not yushi.turn(False, desk.state) and not yushi.turn(True, desk.state)
        assert json.loads(saved.read_text())["条"][0]["重跑"] == 0 and not desk.files("做过")
    else:
        assert yushi.turn(True, desk.state) and not yushi.turn(False, desk.state)
        assert len(desk.files("活")) == 1
    assert len(starts) == 1 and not yushi.budget.logs
    assert stopped == ([(77, signal.SIGTERM)] if five is None else []) + [(77, signal.SIGKILL)]


def test_yushi_reread(desk, monkeypatch):
    # 领任务和启动前都在锁外读。第二次读不到先停，读回后原单只做一遍。
    desk.plan(prs=(7,), 审=[])
    readings, seen = yushi.readings, []
    def flaky():
        seen.append(yushi.LOCK.locked())
        if len(seen) > 1: raise OSError()
        return readings()
    with monkeypatch.context() as m:
        m.setattr(yushi, "readings", flaky)
        assert not yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
        assert seen == [False, False] and not desk.calls() and not desk.files("做过")
    desk.now += 4 * 3600 + 1
    desk.plan(prs=(7,), 审=[])
    assert yushi.turn(True, desk.state) and not yushi.turn(True, desk.state)
    assert len(desk.calls()) == 1 and len(desk.files("做过")) == 1


@pytest.mark.parametrize("rejection", [{"status": "ERROR", "error": "quota"}, '{"error":"quota exhausted"}'])
def test_yushi_rejected(desk, monkeypatch, rejection):
    # 同一回执已重放，复驳时平台拒绝。重启不跳过半小时，复读可用后只补这一问。
    desk.plan(left(.5, .66), 硬线=[row()], 驳=rejection)
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2
    saved, = desk.files("待驳").values()
    assert saved["条"][0]["重跑"] == 0 and not desk.files("做过")
    desk.plan(硬线=[])
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2
    desk.now += 1799
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2
    desk.now += 1
    desk.plan(left(.30, .66), 硬线=[])
    assert not yushi.turn(False, desk.state) and len(desk.calls()) == 2
    desk.now += 61
    desk.plan(left(.9, .66), 硬线=[])
    assert yushi.turn(False, desk.state) and len(desk.calls()) == 3 and "先当它是错的" in desk.calls()[-1][1]
    assert len(desk.files("活")) == 1 and not desk.files("待驳")
    assert (desk.home.parent/"wall.log").read_text().count("REPLAY=1") == 1


QUOTA_REACHED = "Individual quota reached. Please upgrade your subscription to increase your limits. Resets in 4h32m16s."
AGY_EXHAUSTED = 'AGY_ERROR: {"status":"RESOURCE_EXHAUSTED","error_code":429}'


@pytest.mark.parametrize("line, wait", [
    (AGY_EXHAUSTED, 1800),
    ("error: " + QUOTA_REACHED + "\n" + json.dumps({"status": "ERROR", "response": "", "error": QUOTA_REACHED}), 16336),
    (AGY_EXHAUSTED + "\n" + json.dumps({"status": "ERROR", "error": QUOTA_REACHED + " (response may be truncated)"}), 16336),
])
def test_yushi_individual_quota(desk, monkeypatch, line, wait):
    # 余额读数仍高。平台拒绝后连派三轮、重启都不能抢跑，等满回执和半小时再复读。
    desk.now = 1_800_000_000.0000007  # 模拟时钟有亚微秒尾数，回执转成 ISO 时间后会向上取整。
    desk.plan(left(.9, .8), prs=(7,), 审=line, 硬线=[])
    for urgent in (True, False, True):
        assert not yushi.turn(urgent, desk.state)
    assert len(desk.calls()) == 1 and yushi.budget.until == desk.now + wait
    assert "yushi" in dispatch.unavailable(desk.state, desk.host)
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    desk.now += wait - 1
    desk.plan(prs=(7,), 审=[])
    assert not yushi.turn(True, desk.state) and len(desk.calls()) == 1
    desk.now += 1
    empty = left(0, .8)
    reset = empty["command"]["data"]["groups"][0]["buckets"][0]["reset_time"]
    desk.plan(empty, prs=(7,), 审=[])
    assert not yushi.turn(True, desk.state) and len(desk.calls()) == 1
    desk.now += 14400  # 还差不到一微秒，余额即使提前变正也得等回执指定的刷新时刻。
    desk.plan(left(.1, .8), prs=(7,), 审=[])
    assert not yushi.turn(True, desk.state) and len(desk.calls()) == 1
    desk.now = datetime.fromisoformat(reset).timestamp()
    assert yushi.turn(True, desk.state) and len(desk.calls()) == 2
    assert "yushi" not in dispatch.unavailable(desk.state, desk.host)


@pytest.mark.parametrize("line", ["Permission denied", "HTTP 429", 'tool log: {"error":"quota exhausted"}',
                                  'AGY_ERROR: {"status":"PERMISSION_DENIED","error_code":429}',
                                  'tool log: ' + AGY_EXHAUSTED, '{"status":"SUCCESS","error":"Individual quota reached."}',
                                  '{"status":"SUCCESS","text":"quota exhausted"}'])
def test_yushi_non_quota_output(desk, line):
    desk.plan(prs=(7,), 审=line, 硬线=[])
    assert not yushi.turn(True, desk.state)
    assert yushi.turn(False, desk.state) and len(desk.calls()) == 2


@pytest.mark.parametrize("timeout", [False, True])
def test_yushi_slow_read(desk, monkeypatch, timeout):
    # 第一次读卡在网络上，第二次先读到周余 6%。迟到的余额或超时都不能改掉这份结果。
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    started, release = Event(), Event()
    def read():
        resets = [desk.now + 3600, desk.now + 86400]
        if started.is_set(): return [.8, .06], resets
        started.set()
        assert release.wait(5)
        if timeout: raise subprocess.TimeoutExpired("agy", 40)
        return [.9, .85], resets
    monkeypatch.setattr(yushi, "readings", read)
    with ThreadPoolExecutor(2) as pool:
        slow = pool.submit(yushi.allowance, desk.state, desk.root)
        try:
            assert started.wait(2)
            fast = pool.submit(yushi.allowance, desk.state, desk.root)
            assert fast.result(timeout=2) == (.06, 0, True)
        finally:
            release.set()
        assert slow.result() == (None, 0, True)
    assert yushi.budget.until <= desk.now
    assert "一周剩 6%" in (desk.state/"online/额度-御史.txt").read_text()


def test_yushi_after_half_hour(desk, monkeypatch):
    desk.plan(prs=(7,), 审={"status": "ERROR", "error": {"code": "RESOURCE_EXHAUSTED", "message": "quota exhausted"}})
    assert not yushi.turn(True, desk.state)
    end = desk.now + 1800
    assert json.loads((desk.state/"online/停派-御史").read_text())["until"] == end
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    desk.now = end - 1
    desk.plan(prs=(7,), 审=[])
    assert not yushi.turn(True, desk.state) and len(desk.calls()) == 1
    desk.now = end
    desk.plan(left(.01, .01), prs=(7,), 审=[])
    assert yushi.turn(True, desk.state) and len(desk.calls()) == 2


@pytest.mark.parametrize("five,week,delay", [(0, .2, 14400), (.5, 0, 216000), (0, 0, 216000)])
def test_yushi_empty(desk, five, week, delay):
    desk.plan(left(five, week), prs=(7,), 审=[])
    assert not yushi.turn(True, desk.state) and not desk.calls()
    # 计划停派由 backup.watch 识别。等见底的窗口全到期，再实读恢复。
    mark = json.loads((desk.state/"online/停派-御史").read_text())
    assert mark["refused"] is False and mark["reported"] == mark["until"]
    assert "停派，到时复读" in (desk.state/"online/额度-御史.txt").read_text()
    assert abs(mark["until"] - desk.now - delay) < 1e-6
    desk.now = mark["until"]
    desk.plan(left(.02, .02), prs=(7,), 审=[])
    assert yushi.turn(True, desk.state) and len(desk.calls()) == 1


def test_yushi_late_refusal(desk, monkeypatch):
    # 慢请求迟交了明确的额度拒绝。期间另一轮余额读成，不能缩短平台要求的等待。
    desk.plan({"command": {"status": "ERROR", "error": QUOTA_REACHED}})
    agy = yushi.agy
    def late(*args):
        refused = agy(*args)
        monkeypatch.setattr(yushi, "agy", agy)
        desk.plan(left(.8, .06))
        assert yushi.allowance(desk.state, desk.root) == (.06, 0, True)
        return refused
    monkeypatch.setattr(yushi, "agy", late)
    assert yushi.allowance(desk.state, desk.root) == (None, 0, True)
    until = desk.now + 4 * 3600 + 32 * 60 + 16
    assert json.loads((desk.state/"online/停派-御史").read_text())["until"] == until
    assert not yushi.budget.permits(True)


def test_yushi_usage_receipt(desk):
    desk.plan({"command": {"status": "ERROR", "error": {"code": "QUOTA_EXCEEDED"}}}, prs=(7,))
    assert not yushi.turn(True, desk.state) and not desk.calls()
    assert json.loads((desk.state/"online/停派-御史").read_text())["until"] == desk.now + 1800


@pytest.mark.parametrize("args", [("pr", "分支", "题"), ("转正", "7"), ("7", HEAD, "success")])
def test_writer_only_uses_write_entry(github, monkeypatch, args):
    monkeypatch.setenv("JUNSHI", "1")
    monkeypatch.setattr(sys, "stdin", io.StringIO("原话"))
    with pytest.raises(SystemExit, match="写作"): app.main(*args)


def test_retire_only_finished_or_superseded(tmp_path, github, monkeypatch):
    # 真实名单第二遍核头。过期、已交退提醒，当前待驳的复核故障仍留，其他人的不碰。
    (tmp_path/"online").mkdir(exist_ok=True)
    box = tmp_path/"策略库/御史/待驳"
    box.mkdir(parents=True)
    week = time.strftime("%G%V")
    task = f"硬线-3-{week}"
    (box/f"{task}.json").write_text('{"条": [], "提交": "新"}')
    (box/f"硬线-2-{week}.json").write_text("{")
    # 刚交过同头反例，不是补交的独审也已成功。
    (box.parent/"做过").mkdir()
    (box.parent/f"做过/审-7-{HEAD}.json").write_text('{"条": []}')
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    board = tmp_path/"明山看板.md"
    keep = [f"御史 硬线-1-{week} 没交回成功回执，退出码 3", f"御史 硬线-2-{week} 没交回成功回执，退出码 3",
            f"御史 {task} 复核失败", f"御史 审-7-{HEAD} 没办成 PermissionError", "其他故障"]
    drop = [f"御史 {task} 没交回成功回执，退出码 3", f"御史 审-7-{OLD} 没办成 PermissionError", "御史 硬线-9-200001 未交"]
    board.write_text(" ｜ ".join(["# 看板", *keep, *drop])+"\n\n历史")
    before = board.read_text()
    monkeypatch.setattr(pending, "vouch", lambda *a, **kw: None)
    monkeypatch.setattr(app.App, "call", lambda *_: (_ for _ in ()).throw(OSError()))
    with pytest.raises(OSError): app.main()
    assert board.read_text() == before
    answers = hub()
    monkeypatch.setattr(app.App, "call", lambda _, route: answers[route].pop(0))
    app.main()
    assert board.read_text() == " ｜ ".join(["# 看板", *keep])+"\n\n历史"
    assert (box/f"{task}.json").exists()


def test_material_open_topics():
    # 御史和大将军并行找题，御史只交题意。只数可用的独立日，不能先看成绩再定题。
    for prompt in (dispatch.GENERAL, dispatch.WRITER, yushi.TODO["料"]):
        assert all(word in prompt for word in ("任何市场", "任何打法", "旧数据", "真正不同", "钱从谁来", "为什么以后还有",
                                               "御史找题交题意", "大将军并行找题、查重、登记和开考", "不凑数", "同一份数据", "已考题数", "收紧", "不改名重考", "不赚就写不赚"))
        assert prompt.index("先数独立日") < prompt.index("再登记") < prompt.index("最后才看成绩")
        assert "用哪段样本、跟谁比" in prompt
        assert not any(word in prompt for word in ("571", "不满 100 次", "不满 40 天", "只取三段"))
        before = prompt.split("再登记")[0]
        assert all(word in before for word in ("原始数据链接", "当时可见", "独立日数", "限价严格穿价", "市价用下根开加成本", "缺一", "不开考",
                                               "真夏普 1.5 识别率不足三成", "新市场", "只取开发段", "后段留给独立检验", "封存段"))
        assert not any(word in prompt for word in ("只做加密", "被迫", "只取加密", "拿 8、24"))
    assert "不重复下载" in yushi.TODO["料"] and "不算收益" in yushi.TODO["料"]


@pytest.mark.parametrize("exc,reason", [
    (app.Refused("GitHub POST /repos/xxx/check-runs 403 不得泄出"), "GitHub HTTP 403"),
    (ValueError("ci 没过，不发"), "ci 没过，不发"),
    (PermissionError("不得泄出"), "本机权限不足"),
    (ValueError("缺这个头的军师实跑回执"), "缺这个头的军师实跑回执"),
])
def test_review_error_public_words(monkeypatch, exc, reason):
    monkeypatch.setattr(app, "main", lambda *a: (_ for _ in ()).throw(exc))
    with pytest.raises(SystemExit) as caught: app.cli("7", HEAD, "success")
    assert str(caught.value) == reason
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 1, b"", (str(caught.value)+"\n").encode()))
    with pytest.raises(ValueError) as got: dispatch.send({"junshi-shencha": ["本机"]}, {}, ("7", HEAD), "success", "原因")
    assert str(got.value) == "审查没发出去，"+reason


@pytest.mark.parametrize("first", ["codex", "claude"])
@pytest.mark.parametrize("stage", [False, True])
def test_handoff_uncommitted(desk, monkeypatch, first, stage):
    # 前手只留下守护改动；接手者再中断一次，最后在同一工作树提交。只看提交也得判给御史。
    job, ran, names = ("改守护", "读", TRUE, "验"), [], []
    limit = desk.state/"online/额度-codex.json"
    other = "claude" if first == "codex" else "codex"
    git(desk.root, "update-ref", "refs/remotes/origin/main", "main")
    def writer(client, work, tree, env, *args, **kwargs):
        ran.append(client)
        path = tree/TRUE
        path.parent.mkdir(parents=True, exist_ok=True)
        if len(ran) == 1:
            path.write_text(first)
            if stage: git(tree, "add", TRUE)
            raise ValueError("额度用尽")
        if len(ran) == 2: raise ValueError("会话中断")
        path.write_text(path.read_text() + "+" + client)
        git(tree, "add", TRUE)
        dispatch.git(tree, env, "-c", "user.email=a@a", "-c", "user.name=a", "commit", "-qm", "守护")
        assert git(tree, "show", "HEAD:" + TRUE) == first + "+" + other
        names.extend(git(tree, "log", "--format=%an", "origin/main..HEAD").splitlines())
        out = review() | {"verdict": ""}
        return (out, tree) if client == "claude" else out
    for client in (first, other):
        monkeypatch.setattr(dispatch, client, lambda *a, client=client, **kw: writer(client, *a, **kw))
    for client, status in ((first, "额度用尽"), (other, "会话中断"), (other, "")):
        if client == "claude": limit.write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+600)))
        else: limit.unlink(missing_ok=True)
        assert dispatch.counsel(*job, state=desk.state) == status
    assert ran == [first, other, other]
    assert pending.preferred(names) == "yushi"
    assert all(who in names[0] for who in (ADVISER, GENERAL))
    assert pending.reviewer("yushi", {"yushi"}) is None


def test_handoff_amend_preserves_writers(writing, github, monkeypatch):
    # --amend 默认沿用原作者。署名丢了不能取令牌，更不能推到远端。
    git, _, tree, far, made = writing
    names = GENERAL + " + " + ADVISER
    git(tree, "commit", "--amend", "--allow-empty", "--author", GENERAL + " <t@t>", "-qm", "前手")
    monkeypatch.setenv("GIT_AUTHOR_NAME", names)
    (tree/"a").write_text("接写")
    git(tree, "add", "a")
    git(tree, "commit", "--amend", "-qm", "改同一份")
    assert git(tree, "log", "--format=%an", "-1") == GENERAL
    made["head"]["sha"] = git(tree, "rev-parse", "HEAD")
    with pytest.raises(ValueError, match="署名"): app.main("写作", BRANCH, "题")
    assert not github[0]
    (tree/"other").write_text("另一件改动")
    git(tree, "add", "other")
    dispatch.git(tree, {"GIT_AUTHOR_NAME": names, "GIT_CONFIG_GLOBAL": os.devnull}, "-c", "user.name=t", "-c", "user.email=t",
                 "commit", "--amend", "--only", "--reset-author", "--no-edit")
    assert git(tree, "diff", "--cached", "--name-only") == "other"
    made["head"]["sha"] = git(tree, "rev-parse", "HEAD")
    app.main("写作", BRANCH, "题")
    assert pending.preferred(git(far, "log", "--format=%an", BRANCH, "-1").splitlines()) == "yushi"


def test_yushi_exam_handoff(desk):
    proposal = dict(题意="清算后折价", 数据链接="https://example.org/")
    desk.plan(left(.04, .03), 出题=proposal)
    job = ("出题并开考", "读", "策略库/新料/续料-123/、策略库/开考/续料-123/", "验")
    assert dispatch.counsel(*job, state=desk.state, note={"会话类型": "yushi"}) == "等写手"
    call, = desk.calls()
    assert "--disable-slash-commands" in call and "--dangerously-skip-permissions" not in call
    assert json.loads((desk.root/"策略库/新料/续料-123/题意.json").read_text()) == proposal
    assert not (desk.root/"策略库/开考").exists()
    desk.plan(left(.01, 0), 出题=proposal)
    job = tuple(x.replace("123", "124") for x in job)
    assert dispatch.counsel(*job, state=desk.state, note={"会话类型": "yushi"}) == "额度用尽"
    assert len(desk.calls()) == 1


def test_stand_in_when_primary_restricted(desk):
    desk.plan(left(.16, .08), prs=(8,), 代=review("test -f README.md"))
    head = desk.heads[8]
    (desk.state/"online/审者.json").write_text(json.dumps({"8":[head,"yushi"]}))
    assert yushi.turn(True, desk.state)
    assert desk.said.read_text() == f"8 {head} success 【御史审】看过\n"


def test_restricted_send(tmp_path):
    (tmp_path/"online").mkdir()
    (tmp_path/"online/审者.json").write_text(json.dumps({"7":[HEAD,"yushi"]}))
    down = pending.Down(set(), tmp_path)
    record = ["实跑-御史", "7", HEAD, "success", "【御史审】通过"]
    assert pending.send(Hub([CI]), *record[1:], records=[record], down=down)
    with pytest.raises(ValueError, match="不归"):
        pending.send(Hub([CI]), "7", HEAD, "success", "通过", records=[], down=down)
