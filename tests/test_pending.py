import base64, io, json, os, re, subprocess, sys, types
from pathlib import Path
import pytest
from ops.dispatch import __main__ as dispatch, app, pending, roster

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
        *((0, file(name)) for name in ("ops/risk/halt.py", "ops/compose.yaml", "ops/backup.py", "ops/deploy/deploy.sh", "ops/launchd/unlock.sh", "ops/launchd/org.mingshan.quant.backup.plist", "ops/research/整圈.py", "ops/research/流水.py",
                                       "user_data/config-production.public.json", "user_data/strategies/BouncePair.py", "tests/test_book.py", "tests/test_halt.py", "tests/test_native.py", "tests/test_risk_nav.py")),
        (0, file("user_data/strategies/BouncePair.py", "removed")), (0, file("tests/research/x.py", "renamed", previous_filename="ops/risk/halt.py")), (0, file("ops/risk/halt.py", "renamed", previous_filename="tests/research/x.py")),
        (1, file("user_data/strategies/P01.py", "added")), (1, file("ops/research/料/大单.py", "added")), (2, file("ops/research/料/大单.py")), (1, file("ops/research/登记.json")), (1, file("user_data/adverse.py")),
        *((2, file(name)) for name in ("AGENTS.md", ".github/check_repo.py", "ops/dispatch/roster.py", "ops/launchd/screen.sh", "ops/research/screen.py", "tests/test_board.py", "tests/research/test_screen.py")))),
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
    roster.run(tmp_path)
    assert sorted(calls) == started


SECRET = "止损那段没修好，原话不能公开"
CARRY = f"改动和 {OLD} 一样，只追平了主线，沿用那次的结论，没有重审。"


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
@pytest.mark.parametrize("why,note", [(SECRET, "军师的独审结论。"), (f"{CARRY}\n{SECRET}", CARRY), (CARRY + SECRET, "军师的独审结论。")])
# 别的 App 冒名的、作废的，不算发过。
@pytest.mark.parametrize("runs", [[CI], [CI, (PASS[0], "someone", "success"), (VETO[0], None, "failure")], [CI, (*PASS[:2], "cancelled")]])
@pytest.mark.parametrize("fault", ["", "回执丢了"])
def test_send(light, word, why, note, runs, fault):
    # 通过和否决各发各的，原话不公开。回执丢了，读回来有就算发了。再调一次不重发，相反的结论不盖掉。
    call = Hub(runs, fault=fault)
    assert [pending.send(call, "7", HEAD, light, why) for _ in range(2)] == [light == "success", False]
    with pytest.raises(ValueError, match="相反"): pending.send(call, "7", HEAD, {"success": "failure", "failure": "success"}[light], why)
    assert call.posts == [{"name": "junshi-shencha", "head_sha": HEAD, "status": "completed", "conclusion": light,
                           "output": {"title": f"PR #7 {word}", "summary": note + "军师没按格式选否决类别。" * (light == "failure") + "理由在本机的审查记录里，不公开。"}}]


@pytest.mark.parametrize("before,note", [("", "军师的独审结论。"), (CARRY + "\n", CARRY)])
@pytest.mark.parametrize("mark,kinds", [
    ("【否决类别：会亏钱】", "会亏钱"), ("\n【否决类别：证据不成立、会亏钱、会亏钱】 ", "会亏钱、证据不成立"), ("【否决类别：会亏钱、越硬线、证据不成立】\n", "会亏钱、越硬线、证据不成立"),
    # 没选、写错、夹带别的、写在后面的，都不猜，照样发得出去。
    *((bad, "") for bad in ("会亏钱，越硬线。", "【否决类别：】", f"【否决类别：会亏钱、{SECRET}】", "【否决类别：会亏钱，越硬线】", "【否决类别：会亏钱", "不是【否决类别：会亏钱】"))])
def test_kinds(before, note, mark, kinds):
    # 只公开开头那一格里的标准类别，照固定的顺序写。通过的不写类别。
    for light, tail in (("failure", f"否决理由：{kinds}。细节" if kinds else "军师没按格式选否决类别。理由"), ("success", "理由")):
        call = Hub()
        pending.send(call, "7", HEAD, light, before + mark + SECRET)
        assert [post["output"]["summary"] for post in call.posts] == [f"{note}{tail}在本机的审查记录里，不公开。"]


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


@pytest.mark.parametrize("runs,light", [((CI,), "success"), ((CI,), "failure"), ((RED,), "success")])
def test_entry(tmp_path, runs, light):
    # 派工现有的 send 起受控入口，参数和标准输入原样接上。没发成，派工要知道。
    code = """import json, sys
from pathlib import Path
from test_pending import Hub
from ops.dispatch.pending import send
call = Hub(json.loads(sys.argv.pop(1)))
out = Path(sys.argv.pop(1))
send(call, *sys.argv[1:], sys.stdin.read())
out.write_text(json.dumps(call.posts))"""
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(Path(__file__).parent), os.getcwd(), *sys.path]), "PYTHONIOENCODING": "utf-8"}
    def go(): dispatch.send({"junshi-shencha": [sys.executable, "-Bc", code, json.dumps(runs), str(tmp_path/"posts")]}, env, ("7", HEAD), light, SECRET)
    if runs == (RED,):
        with pytest.raises(ValueError, match="审查没发出去"): go()
        assert not (tmp_path/"posts").exists()
    else:
        go()
        assert [(post["head_sha"], post["conclusion"]) for post in json.loads((tmp_path/"posts").read_text())] == [(HEAD, light)]


@pytest.mark.parametrize("verdict,mark,expected,tail", [
    ("否决", "【否决类别：会亏钱、证据不成立】\n", "failure", "否决理由：会亏钱、证据不成立。细节"),
    ("通过", "", "success", "理由")])
def test_veto_reason(tmp_path, monkeypatch, verdict, mark, expected, tail):
    # 从派工走到检查。初审和追平后沿用都不带原话，只有否决写类别。沿用时台账已把换行压成空格。
    whys, prompts, heads = [], [], []
    def invoke(args, source, log, *rest, **kw):
        prompts.append(source.read_text())
        out = {"next": 1, "checkpoint": mark + SECRET, "stop": "", "check": "", "verdict": verdict}
        log.write_text(json.dumps({"type": "result", "cwd": str(tmp_path), "structured_output": out}))
        return 0
    monkeypatch.setattr(dispatch, "invoke", invoke)
    monkeypatch.setattr(dispatch, "content", lambda *job: "同样的改动")
    monkeypatch.setattr(dispatch, "git", lambda where, env, *args: {("rev-parse", "HEAD"): heads[-1:], ("rev-parse", "origin/main"): [NEXT], ("show", "-s"): [f"{OLD} {NEXT}"]}.get(args[:2], [""])[0])
    monkeypatch.setattr(dispatch, "send", lambda host, env, job, light, why: whys.append((light, why)))
    (tmp_path/"online").mkdir()
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path), "junshi-shencha": ["假"]}))
    for head in OLD, HEAD:
        heads.append(head)
        assert dispatch.counsel("7", head, state=tmp_path) == ""
    said = []
    for light, why in whys:
        call = Hub()
        pending.send(call, "7", HEAD, light, why)
        said.extend((post["conclusion"], post["output"]["summary"]) for post in call.posts)
    assert said == [(expected, f"{note}{tail}在本机的审查记录里，不公开。") for note in ("军师的独审结论。", CARRY)]
    # 只起了一次会话。教军师的写法，这边全认得。
    assert len(prompts) == 1 and f"【否决类别：{'、'.join(pending.KINDS)}】" in prompts[0]


@pytest.fixture
def github(tmp_path, monkeypatch):
    # 假身份、假私钥、假 GitHub。asked 是依次问了什么，replies 是仓库里各条路由的回答。
    (tmp_path/"private").mkdir()
    (tmp_path/"identities.json").write_text(json.dumps({"junshi": {"app": 1, "installation": 2}, "dajiangjun": {"app": 3, "installation": 4}}))
    for name in ("junshi", "dajiangjun"):
        pem = tmp_path/f"private/{name}.pem"
        pem.write_text(name + "假私钥")
        pem.chmod(0o600)
    def encode(claims, key, algorithm):
        return {("1", "junshi假私钥"): "签名", ("3", "dajiangjun假私钥"): "大将军签名"}[claims["iss"], key.decode()]
    asked, replies = [], {}
    def ask(auth, route, method="GET", data=None, ok=(200,)):
        asked.append((auth, method, route, data))
        if route == "/app/installations/2/access_tokens": return {"token": "短令牌", "permissions": {"checks": "write"}}
        if route == "/app/installations/4/access_tokens":
            return {"token": "queue-token" if "merge_queues" in data["permissions"] else "writer-token", "permissions": data["permissions"]}
        if route == "/installation/token": return None
        return replies[route.removeprefix(f"/repos/{app.REPO}/")]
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
    _, replies = github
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
    return run, waits


@pytest.mark.parametrize("runs,code", [([CI], None), ([(*CI[:2], None)], 75)])
def test_app_sends(github, ready, runs, code):
    # 发结论的参数和标准输入原样接上。ci 没出结果退 75，令牌照样撤。
    run, waits = ready
    if code:
        with pytest.raises(SystemExit) as left: run(runs=runs)
        assert left.value.code == code and len(github[0]) == 2
    else:
        assert [post["conclusion"] for post in run(runs=runs)] == ["success"]
        posts = [r for r in github[0] if r[1] == "POST"]
        assert posts[1] == ("大将军签名", "POST", "/app/installations/4/access_tokens",
                            {"repositories": ["trader"], "permissions": {"contents": "write", "pull_requests": "write", "metadata": "read", "merge_queues": "write"}})
        assert len(posts) == 3 and posts[2][:3] == ("queue-token", "POST", "/graphql")
        query = posts[2][3]
        assert "enqueuePullRequest" in query["query"] and "expectedHeadOid:$h" in query["query"] and query["variables"] == {"p": "点", "h": HEAD}
        assert [r[0] for r in github[0] if r[1] == "DELETE"] == ["queue-token", "短令牌"]
    assert not waits and github[0][-1][1] == "DELETE"


@pytest.mark.parametrize("options,pr,touched", [
    ({"light": "failure"}, {}, None), ({"runs": [CI, PASS]}, {}, None), ({"fault": "CI又红"}, {}, None),
    ({}, {"draft": True}, None), ({}, {"head": at(NEXT)}, None),
    ({}, {}, file("ops/risk/halt.py")), ({}, {}, file("user_data/strategies/P01.py", "added")),
    ({}, {}, file("README.md", "renamed", previous_filename="ops/deploy/deploy.sh"))])
def test_no_autoqueue(github, ready, options, pr, touched):
    # 转草稿、换头、第二页才碰真钱，都不拿入队令牌。旧绿灯不重复入队。
    asked, replies = github
    run, waits = ready
    replies["pulls/7"].update(pr)
    if touched:
        replies["pulls/7"]["changed_files"] = 101
        replies["pulls/7/files?per_page=100&page=1"] *= 100
        replies["pulls/7/files?per_page=100&page=2"] = [touched]
    run(**options)
    assert not waits and not any(row[0] == "大将军签名" for row in asked)


@pytest.mark.parametrize("end", ["成功", "用完三次", "超时", "漏页"])
def test_queue_retry(github, ready, tmp_path, monkeypatch, end):
    asked, replies = github
    run, waits = ready
    ask, clock = app.ask, [0]
    monkeypatch.setattr(app.time, "monotonic", lambda: clock[0])
    if end == "漏页": replies["pulls/7"]["changed_files"] = 2
    def retry(*args, **kwargs):
        result = ask(*args, **kwargs)
        if args[1] != "/graphql": return result
        if end == "超时": clock[0] = 59
        if not waits: raise TimeoutError(SECRET)
        if len(waits) == 1: return result | {"errors": [{"type": "INTERNAL", "message": SECRET}]}
        return result if end == "成功" else {"data": {"enqueuePullRequest": None}}
    monkeypatch.setattr(app, "ask", retry)
    assert len(run()) == 1  # 结论不重发
    assert waits == ([] if end == "超时" else [5, 5])
    assert len([row for row in asked if row[2] == "/graphql"]) == {"超时": 1, "漏页": 0}.get(end, 3)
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
def test_queue_refusal(github, ready, monkeypatch, tmp_path, status, error, wait, request_api=app.ask):
    # 真解析、假连接。平台明确拒绝不换令牌重试，临时网络问题仍可重试。
    asked, _ = github
    run, waits = ready
    ask = app.ask
    def body():
        if error is None: raise TimeoutError
        return json.dumps({"errors":[error], "message":SECRET}).encode()
    reply = types.SimpleNamespace(status=status, read=body, getheader=(error or {}).get)
    conn = types.SimpleNamespace(request=lambda *_: None, getresponse=lambda: reply, close=lambda: None)
    monkeypatch.setattr(app.http.client, "HTTPSConnection", lambda *args, **kwargs: conn)
    def send(*args, **kwargs):
        result = ask(*args, **kwargs)
        return request_api(*args, **kwargs) if args[1] == "/graphql" else result
    monkeypatch.setattr(app, "ask", send)
    assert len(run()) == 1 and waits == wait
    assert len([row for row in asked if row[2] == "/graphql"]) == 1 + len(wait)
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
    assert github[0][-1][1] == "DELETE" and not any("/pulls" in row[2] for row in github[0])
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


def queue(rows, heads, verdicts):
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
            return {"check_runs": [{"id": 1, "name": "junshi-shencha", "app": {"slug": "lianghua-junshi"}, "conclusion": verdicts[sha]}] if sha in verdicts else []}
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
