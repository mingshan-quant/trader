import inspect, json, os, re, subprocess, sys
from pathlib import Path
import pytest
from ops.dispatch import __main__ as dispatch, pending, roster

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
        (1, file("user_data/strategies/P01.py", "added")), (1, file("ops/research/登记.json")), (1, file("user_data/adverse.py")),
        *((2, file(name)) for name in ("AGENTS.md", ".github/check_repo.py", "ops/dispatch/roster.py", "ops/launchd/screen.sh", "ops/research/screen.py", "tests/test_board.py", "tests/research/test_screen.py")))),
    ({"files": [[]]}, 2),
    # 名单和 ci.yml 对得上。少一个，那个人的 PR 就一直没人审，也不报错。
    *(({"user": {"login": name}}, 2) for name in json.loads(re.search("AUTHORS: '(.+)'", Path(".github/workflows/ci.yml").read_text())[1])),
    # 外人开的、名字像的、分叉来的、分叉删了的、草稿、不进 main 的，不列。
    *((change, None) for change in ({"user": {"login": "lianghua-junshi"}}, {"user": None}, {"head": at(HEAD, {"id": 2})}, {"head": at(HEAD, None)}, {"draft": True}, {"base": {"ref": "别的", "repo": {"id": 1}}})),
    # 旧头绿，新头还没跑、没跑完、红了、重跑后又红了、又在重跑，不列。别的 App 冒名的绿不算绿。
    *(({"runs": runs}, None) for runs in ([], [(*CI[:2], None)], [RED], [CI, RED], [CI, (*CI[:2], None)], [("ci", "someone", "success")], [("ci", None, "success")], [RED, ("ci", "someone", "success")])),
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
    monkeypatch.setattr(roster, "counsel", lambda *job, **kw: calls.append(job) or "")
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
    for _ in range(2): pending.send(call, "7", HEAD, light, why)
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


def test_carry_words():
    # counsel 改了沿用的那句，这边认不出，检查上就少了「没有重审」。
    assert CARRY.partition(OLD)[2] + "\\n" in inspect.getsource(dispatch.counsel)


def test_veto_reason(tmp_path, monkeypatch):
    # 旧的发出去只剩「去本机看」。从派工走到检查，头一次和追平主线后沿用的，都要带着军师选的类别，不带原话。沿用的那份换行已被台账压成空格。
    whys, prompts, heads = [], [], []
    def invoke(args, source, log, *rest, **kw):
        prompts.append(source.read_text())
        out = {"next": 1, "checkpoint": f"【否决类别：会亏钱、证据不成立】\n{SECRET}", "stop": "", "check": "", "verdict": "否决"}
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
        said.append(call.posts[0]["output"]["summary"])
    assert said == [f"{note}否决理由：会亏钱、证据不成立。细节在本机的审查记录里，不公开。" for note in ("军师的独审结论。", CARRY)]
    # 只起了一次会话。教军师的写法，这边全认得。
    assert len(prompts) == 1 and f"【否决类别：{'、'.join(pending.KINDS)}】" in prompts[0]
