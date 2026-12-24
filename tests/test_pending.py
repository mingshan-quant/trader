import json, re, subprocess, sys
from pathlib import Path
import pytest
from ops.dispatch import pending, roster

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
