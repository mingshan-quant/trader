import fcntl, json, os, re, shutil, subprocess, sys, time
from pathlib import Path
from ops.dispatch import roster
from ops.dispatch.__main__ import SCHEMA, counsel, tick, quota
import pytest

HEAD, TREE, MOVED = "a" * 40, ".claude/worktrees/pr-231", "工作树不是头提交的原样"
REAL = shutil.which("git")
GOOD = dict(next=1, checkpoint="做完", stop="", check="", verdict="")
# 两家共用的假客户端。记下参数和提示词，照 plan.json 交回执。cwd 是进哪棵工作树，照真客户端的规矩，在就直接进去，不在才从 PR 头新建。
# head 是停在别的提交，leave 是留下一个文件，exit 是只说这一句就报错退出。
CLIENT = """
import json, subprocess, sys
from pathlib import Path
home, args, prompt = Path(__file__).parent, sys.argv[1:], sys.stdin.read()
with (home/"calls").open("a") as out: print(json.dumps([args, prompt]), file=out)
plan = json.loads((home/"plan.json").read_text())
if "exit" in plan: sys.exit(print(plan["exit"]) or 1)
tree = Path(plan.pop("cwd", ".").format(home=home)).absolute()
if not tree.exists():
    for line in "fetch -q origin pull/231/head", f"worktree add -q -B worktree-pr-231 {tree} FETCH_HEAD": subprocess.run(["git", *line.split()], check=True)
Path("head").write_text(plan.pop("head", prompt.partition("头提交 ")[2][:40]))
if "leave" in plan: (tree/plan.pop("leave")).touch()
if "-o" in args: Path(args[args.index("-o")+1]).write_text(json.dumps(plan))
for row in {"type":"system","subtype":"init","cwd":str(tree)}, {"type":"result","structured_output":plan}: print(json.dumps(row))
"""
# 假 git。提交号看当前目录的 head，改没改过看有没有 dirty，被忽略的只有 残留，删工作树记一笔。
GIT = """#!/bin/sh
case $1 in
symbolic-ref) echo main;;
rev-parse) /bin/cat head 2>/dev/null || echo x;;
status) [ ! -e dirty ] || echo M;;
clone) /bin/mkdir "$4";;
clean) /bin/rm -f 残留;;
diff) echo "$3";;
patch-id) /bin/cat;;
worktree) echo "$@" >> "$0.log";;
esac
"""


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    # PATH 里只有这几个假命令，仓库、看板和台账都在临时目录，碰不到远端和真钱。
    monkeypatch.setenv("PATH", str(tmp_path))
    client = f'#!/bin/sh\nexec "{sys.executable}" -B "${{0%/*}}/client.py" "$@"\n'
    for name, text in {"codex": client, "claude": client, "client.py": CLIENT, "plan.json": json.dumps(GOOD),
                       "send": '#!/bin/sh\necho "$@" "$(/bin/cat)" >> "$0.log"\n',
                       "git": GIT,
                       "host.json": json.dumps({"root": str(tmp_path), "junshi-shencha": [str(tmp_path/"send")]})}.items():
        (tmp_path/name).write_text(text)
        (tmp_path/name).chmod(0o700)
    (tmp_path/"README.md").symlink_to(Path("README.md").resolve())


def turn(state, start, **change):
    # 值写 None，回执就缺这一格。返回起会话的结果、游标和看板首行。
    (state/"plan.json").write_text(json.dumps({k: v for k, v in {**GOOD, **change}.items() if v is not None}))
    (state/"wake").touch()
    why, cursor, panel = start(state), state/"next.json", state/"明山看板.md"
    return why, json.loads(cursor.read_text()) if cursor.exists() else {}, panel.read_text().partition("\n")[0] if panel.exists() else ""


BAD = [*(({key: None}, "回执字段不完整") for key in GOOD),
       *((change, "回执字段不完整") for change in ({"next": "1"}, {"next": True}, {"next": -1}, {"stop": "歇着"}, {"checkpoint": " "})),
       ({"check": "exit 3"}, "验收命令退出码 3"), ({"check": "false | true"}, "验收命令退出码 1"), ({"check": "false\ntrue"}, "验收命令退出码 1"),
       # 额度用尽和登录失效写明，原话不上看板。
       ({"exit": '{"type":"turn.failed","error":{"message":"You\'ve hit your usage limit. Please try again at 10:00."}}'}, "额度用尽"),
       ({"exit": '{"type":"result","is_error":true,"result":"You\'ve hit your limit · resets later"}'}, "额度用尽"),
       ({"exit": '{"type":"error","message":"401 Unauthorized, key=abc"}'}, "登录失效"), ({"exit": "半个汉字" * 200 + "usage limit"}, "客户端退出码 1")]


@pytest.mark.parametrize("change,why", BAD)
def test_retry(tmp_path, change, why):
    # 大将军没做成，记异常、退避，下一轮说清原因。做成了，首行的待重试就去掉。
    _, row, head = turn(tmp_path, tick, **change)
    assert row["retry"] == 120 and head.endswith(f" ｜ 后台待重试 {why}") and "key=" not in (tmp_path/"明山看板.md").read_text()
    _, row, head = turn(tmp_path, tick)
    assert row["checkpoint"] == "做完" and "retry" not in row and "待重试" not in head
    assert f"上一轮没做成（{why}），先核远端" in json.loads((tmp_path/"calls").read_text().splitlines()[-1])[1]


@pytest.mark.parametrize("change,why,sent", [
    ({"verdict": "通过"}, "", "success"), ({"verdict": "否决"}, "", "failure"), ({}, "审查没写结论", ""),
    # 验收跑在会话审的那棵树上，被忽略的残留先清掉。
    ({"verdict": "通过", "leave": "残留", "check": "[ -e head ] && [ ! -e 残留 ]"}, "", "success"),
    # 会话停在别的提交、留下改动，验收命令挪了提交、留下改动，都不算审过这个头提交。
    *(({"verdict": "通过", **change}, MOVED, "") for change in ({"head": "c"*40}, {"leave": "dirty"}, {"check": "echo c > head"}, {"check": "> dirty"})),
    *(({"verdict": "通过", **change}, why, "") for change, why in BAD)])
def test_verdict(tmp_path, change, why, sent):
    # 写了通过、检查重跑也过，才发绿灯。否决发红灯。别的都不发，记异常，等再起一次。只删自己的克隆，上一次留下的改动带不进下一次。
    back, _, head = turn(tmp_path, lambda state: counsel("231", HEAD, state=state), **change)
    assert back == why and head == (f"# 明山看板 ｜ 军师待重试 审 PR #231 {why}" if why else "")
    assert [log.read_text() for log in tmp_path.glob("*.log")] == [f"231 {HEAD} {sent} 做完\n"]*bool(sent) and not [*tmp_path.glob("online/*/repo")]
    assert "待重试" not in turn(tmp_path, lambda state: counsel("231", "b"*40, state=state), verdict="否决")[2]


@pytest.mark.skipif(not REAL, reason="这台机器没有 git，由 test_verdict 的假 git 守着")
@pytest.mark.parametrize("change,why", [
    ({}, ""), ({"leave": "残留", "check": "[ ! -e 残留 ]"}, ""), ({"cwd": "{home}/最新"}, ""), ({"cwd": "{home}/" + TREE}, MOVED),
    ({"leave": "多出来.py"}, MOVED), ({"check": "git checkout -q HEAD~1"}, MOVED), ({"check": "echo 改 >> .gitignore"}, MOVED)])
def test_same_content(tmp_path, change, why):
    # 真仓库里已有一棵 pr-231，停在旧提交，内容和头提交一样。进了它不算审过，它在也不耽误审最新头。别的会话没存的东西，审完原封不动。
    (tmp_path/"git").write_text(f'#!/bin/sh\nexec "{REAL}" "$@"\n')
    head = subprocess.run(["/bin/sh", "-ec", f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null
git init -q -b main; echo 残留 > .gitignore; git add .gitignore; git commit -q -m 主线; git commit -q --allow-empty -m 旧; git worktree add -q --detach {TREE}; echo 没存 > {TREE}/别人的
git commit -q --allow-empty -m 新; git worktree add -q --detach 最新; echo 没存 > 最新/残留; git update-ref refs/pull/231/head HEAD; git rev-parse HEAD"""], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()
    assert turn(tmp_path, lambda state: counsel("231", head, state=state), **{"verdict": "通过", "cwd": TREE, **change})[0] == why
    assert [log.read_text() for log in tmp_path.glob("*.log")] == [f"231 {head} success 做完\n"]*(not why)
    assert [(tmp_path/file).read_text() for file in (TREE + "/别人的", "最新/残留")] == ["没存\n"]*2


@pytest.mark.skipif(not REAL, reason="这台机器没有 git")
@pytest.mark.parametrize("other", ["231", "232"])
def test_carry(tmp_path, other):
    # 只追平主线，沿用原结论，不起军师。只改了缩进也算变了，要重审。
    (tmp_path/"git").write_text(f'#!/bin/sh\nexec "{REAL}" "$@"\n')
    def sh(script): return subprocess.run(["/bin/sh", "-ec", f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null PATH={os.path.dirname(REAL)}:/usr/bin:/bin
{script}
git rev-parse pr"""], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.split()[-1]
    first = sh("git init -q -b main; printf 'if x:\\n    a()\\n' > a.py; git add a.py; git commit -qm 主线; git checkout -q -b pr; printf '    b()\\n' >> a.py; git commit -qam 改; git checkout -q main")
    caught = sh("echo 别的 > c; git add c; git commit -qm 别人; git checkout -q pr; git merge -q -m 追平 main; git checkout -q main")
    moved = sh("git checkout -q pr; printf 'if x:\\n    a()\\nb()\\n' > a.py; git commit -qam 缩进; git checkout -q main")
    for head, count in (first, 1), (caught, 1), (moved, 2):
        sh(f"git update-ref refs/pull/231/head {head}")
        assert turn(tmp_path, lambda state: counsel("231", head, state=state), verdict="通过", cwd="pr-"+head[:7])[0] == ""
        assert len((tmp_path/"calls").read_text().splitlines()) == count
    sent = (tmp_path/"send.log").read_text().split("231 ")[1:]
    assert [s[:48] for s in sent] == [f"{h} success" for h in (first, caught, moved)] and f"改动和 {first} 一样" in sent[1] and "没有重审" in sent[1]
    # 同样的差异重新提交，或别的 PR 带着同样的差异追平，都不能借用旧结论。
    again = sh("git checkout -q pr; git commit -q --amend -m 改写; git checkout -q main")
    if other == "232":
        again = sh(f"echo 补 > d; git add d; git commit -qm 补; git checkout -q pr; git reset -q --hard {moved}; git merge -q -m 又追平 main; git checkout -q main")
    sh(f"git update-ref refs/pull/231/head {again}")
    assert turn(tmp_path, lambda state: counsel(other, again, state=state), verdict="否决", cwd="pr-"+again[:7])[0] == ""
    assert len((tmp_path/"calls").read_text().splitlines()) == 3
    assert f"{other} {again} failure" in (tmp_path/"send.log").read_text()



def test_follow(tmp_path, monkeypatch):
    # 桌面在忙，仓库和 host 照样追平主线；host 追不上，看板报。旧会话记录满 14 天删，领取记录留着。
    from ops.dispatch import __main__ as desk
    done, old = [], tmp_path/"online/旧"
    old.mkdir(parents=True); (tmp_path/"host").mkdir(); (tmp_path/"桌面").touch()
    for name in ("session.jsonl", "领写.json"): (old/name).write_text("{}"); os.utime(old/name, (0, 0))
    monkeypatch.setattr(desk, "sync", lambda tree, env: done.append(tree))
    assert not turn(tmp_path, tick)[1] and done == [tmp_path, tmp_path/"host"] and [p.name for p in old.iterdir()] == ["领写.json"]
    def stuck(tree, env): raise ValueError("领先")
    monkeypatch.setattr(desk, "sync", stuck)
    assert "host没追平主线 ValueError" in turn(tmp_path, tick)[2]


def table(ring):
    row = next(line for line in Path("README.md").read_text().splitlines() if line.startswith(f"| {ring} ")).split("|")
    return [row[i].strip() for i in (1, 3, 4, 5)]


@pytest.mark.parametrize("job,cells", [(["2"], table(2)), (["3"], table(3)), (["1.1 回执，第二份", "/令.md 58-97 行", "三个文件", "测试过。"],) * 2])
def test_adviser(tmp_path, job, cells):
    # 空格由程序填。有条号的，验收输出存 策略库/验收。
    assert turn(tmp_path, lambda state: counsel(*job, state=state), check="echo 实跑")[0] == ""
    assert json.loads((tmp_path/"calls").read_text())[1] == """军师，这个会话只做：{}。读：AGENTS.md、{}。交：{}。算做成：{}，由 CI 和程序判。
有 PR 的，CI 红了自己改到绿。按给定格式回，退出。不合并，不登丞相，不读密钥。""".format(*(cell.rstrip("。") for cell in cells))
    assert [re.sub(".* 退出码", "退出码", log.read_text()) for log in tmp_path.glob("策略库/验收/1.1-*.txt")] == ["实跑\n退出码 0，命令 echo 实跑\n"] * (len(job) == 4)


def test_entry(tmp_path):
    # 照 launchd 的起法走真入口。不带参数是大将军，带参数是军师，没做成退出码不为 0。
    (tmp_path/"Library/Application Support").mkdir(parents=True)
    (tmp_path/"Library/Application Support/mingshan-quant").symlink_to(tmp_path)
    assert [subprocess.run([sys.executable, "-B", "-m", "ops.dispatch", *job], env=dict(os.environ, HOME=str(tmp_path))).returncode
            for job in ([], ["2"], ["231", HEAD])] == [0, 0, 1]
    general, _, review = (json.loads(line)[0] for line in (tmp_path/"calls").read_text().splitlines())
    assert " --sandbox danger-full-access -c model_reasoning_effort=xhigh -C " in " ".join(general) and f" -C {tmp_path} --output-schema {SCHEMA} " in " ".join(general) and (
        review[review.index("--worktree")+1] == "#231" and review[-2:] == ["--json-schema", SCHEMA.read_text()])


@pytest.mark.parametrize("talk,start,why", [
    (1, tick, "子进程超时"), (1, lambda state: counsel("2", state=state), ""),  # 一直有输出：大将军满 1 小时收走，军师不设总时长
    (0, tick, "子进程超时"), (0, lambda state: counsel("2", state=state), "子进程超时")])  # 30 分钟没有新输出，两家都收走
def test_deadline(tmp_path, monkeypatch, talk, start, why):
    monkeypatch.setattr(time, "monotonic", lambda clock=time.monotonic: clock() * 2400)  # 一秒当 40 分钟
    (tmp_path/"client.py").write_text(f"""
import subprocess, time
child = subprocess.Popen(["/bin/sleep", "60"], close_fds=False)
for _ in range({14 if talk else 8}): print("没换行的杂音" * {talk}, end="", flush=True); time.sleep(.2)
child.kill()
""" + CLIENT)
    assert turn(tmp_path, start)[2][-5:] == why
    with (tmp_path/"writer.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)  # 子进程没跟着收走，锁就还占着


def test_busy(tmp_path):
    with (tmp_path/"writer.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
        tick(tmp_path)
    assert not (tmp_path/"next.json").exists()
    (tmp_path/"桌面").touch()
    assert not turn(tmp_path, tick)[1]
    os.utime(tmp_path/"桌面", (0, 0))
    assert turn(tmp_path, tick)[1]["checkpoint"] == "做完"


def test_reserve(tmp_path):
    # 额度用过七成，只起审查，不起写作。
    jobs = [("231", HEAD)], [("写", "读", "写", "查")], {}, 6
    assert [len(roster.choose(tmp_path, *jobs, used)) for used in (.69, .7)] == [2, 1]


def test_same_file(tmp_path):
    # 两件都写跑满.py，只起先来的；写别的文件的照起。
    one, two, other = (("甲","读","ops/research/跑满.py、b.md","查"), ("乙","读","`跑满.py`","查"), ("丙","读","c.sh","查"))
    assert roster.choose(tmp_path, [], [one, two, other], {}, 6) == [one, other]
    assert roster.choose(tmp_path, [], [two, other], {one: None}, 6) == [other]


def test_reset(tmp_path, monkeypatch):
    # 额度没到点，一个也不起；过了 resetsAt，下一分钟就起。
    (tmp_path/"online").mkdir()
    (tmp_path/"online/待写.csv").write_text("活,读,写,验\n")
    (tmp_path/"host.json").write_text('{"待审":["假列表"]}')
    calls = []
    monkeypatch.setattr(roster.subprocess, "check_output", lambda *a, **kw: json.dumps([[1,231,HEAD]]))
    monkeypatch.setattr(roster, "counsel", lambda *job, **kw: calls.append(job) or "")
    for left, count in (500, 0), (-1, 1):
        (tmp_path/"online/额度.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+left)))
        roster.run(tmp_path)
        assert len(calls) == count


def test_no_list(tmp_path, monkeypatch):
    # 待审名单读不到，待写的照起，看板报。
    (tmp_path/"online").mkdir()
    (tmp_path/"online/待写.csv").write_text("活,读,写,验\n甲,读,写,验\n")
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    calls = []
    monkeypatch.setattr(roster, "counsel", lambda *job, **kw: calls.append(job) or "")
    roster.run(tmp_path)
    assert calls == [("甲","读","写","验")] and "待审名单读不到 KeyError" in (tmp_path/"明山看板.md").read_text()


def test_inherited_writer_and_wake(tmp_path):
    cursor, panel = tmp_path/"next.json", tmp_path/"明山看板.md"
    (tmp_path/"client.py").write_text("""
import json, os, sys
from pathlib import Path
def inherited(fd):
    try: return os.path.samestat(os.stat("writer.lock"),os.fstat(fd))
    except OSError: return False
assert any(inherited(fd) for fd in range(3,1024))
p=Path("count")
n=int(p.read_text())+1 if p.exists() else 1
p.write_text(str(n))
prompt=sys.stdin.read()
if n == 1: sys.exit("usage limit")
if n == 3: Path("wake").touch()
assert prompt.startswith("大将军，已持写锁。这一轮只做：当天第一件") and "；看板报 12-23 10:00 账户全停；" in prompt and ("上次回执写的是 ok" in prompt) == (n > 2)
assert not any(word in prompt for word in ("主动出题","待核空头","后台待重试","阶段验收","receipts","junshi","next.json"))
Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps(dict(checkpoint="ok",next=[1,2**40,0,2**40][n-2],stop="" if n==2 else "本人验证",check="",verdict="")))
""")
    # 旧版留下的游标还带着 research，接着用不出错。
    cursor.write_text(json.dumps(dict(next=2**40,stop="额度用尽",research=["待核空头"])))
    (tmp_path/"ops/research").mkdir(parents=True)
    panel.write_text("# 明山看板 ｜ 12-23 10:00 账户全停\n\n\n\n今日独验 待核\n")
    day = time.strftime("%F", time.gmtime(time.time()+32400))
    (tmp_path/"ops/research/登记.json").write_text(json.dumps(dict(开发={},搜索={"a":2,"b":5},反证={"x":"退役"},独验={"x":[day,"甲",True],"z":[day,"甲",False],"y":["2000-01-01","乙",False]},真钱={},迁移比较={"x":4,"z":2},归属核对={"x":2})))
    (tmp_path/"wake").touch()
    for _ in range(2): tick(tmp_path)
    assert "attempt" in json.loads(cursor.read_text()) and (tmp_path/"count").read_text()=="1"
    # 第三轮干活时又来了事件，做完要接着起，不能等到六小时后。第三次不碰，就是核这个。
    began = []
    for call in (1, 1, 0, 1, 0):
        if call: (tmp_path/"wake").touch()
        tick(tmp_path); began.append((tmp_path/"count").read_text())
    assert began == ["2", "3", "4", "5", "5"]
    assert set(json.loads(cursor.read_text())) == {*GOOD, "seen", "last"}
    board = panel.read_text()
    assert board.startswith("# 明山看板 ｜ 12-23 10:00 账户全停 ｜ 本人验证\n")
    # 7.1 退掉历史搜索统计。仍要保留当天独验分组，不串昨天，不因反复接续而重复。
    assert board.count("甲")==1 and "甲2/1" in board and "乙" not in board and "待核" not in board


def test_failure_recovery(tmp_path, monkeypatch):
    cursor, clock = tmp_path/"next.json", 2000000000
    # 0.179.0 exec --json，缺少输出格式文件时只有 stderr。
    actual = 'Failed to read output schema file nonexistent-schema.json: No such file or directory (os error 2)'
    (tmp_path/"codex").write_text("#!/bin/sh\necho '"+actual+"' >&2\nexit 1\n")
    monkeypatch.setattr(time, "time", lambda: clock)
    cursor.write_text('{"next":1,"checkpoint":"a"}')
    for delay in (120, 240, 480, 960, 1920, 3600, 3600):
        tick(tmp_path)
        failed = cursor.read_text()
        row = json.loads(failed)
        assert row["checkpoint"] == "a" and row["next"] == clock+delay
        assert actual in (tmp_path/"online"/row["attempt"]/"failure.txt").read_text()
        clock += delay-1
        tick(tmp_path)
        assert cursor.read_text()==failed
        clock += 1
    (tmp_path/"wake").touch()
    (tmp_path/"codex").write_text("#!/bin/sh\nexit 0\n")
    tick(tmp_path)
    assert json.loads(cursor.read_text())["attempt"] != row["attempt"]
    cursor.write_text(json.dumps(dict(stop="20%全停", next=0, seen=(tmp_path/"wake").stat().st_mtime_ns)))
    tick(tmp_path)
    assert "attempt" not in json.loads(cursor.read_text())


def test_quota_handoff(tmp_path):
    job, review, online = ("3.1 真钱", "读", "写", "查"), ("231", HEAD), tmp_path/"online"
    (tmp_path/"client.py").write_text("""import sys, time, json
if "#231" not in sys.argv:
    print(json.dumps(dict(type="rate_limit_event",rate_limit_info=dict(status="rejected",rateLimitType="seven_day",resetsAt=int(time.time())+500))), flush=True)
    time.sleep(30)
""" + CLIENT)
    assert counsel(*job, state=tmp_path, idle=4) == "大将军接管"
    assert (tmp_path/"wake").exists() and json.loads(next(online.glob("*/接管.json")).read_text())["任务"] == list(job)
    # 同窗另一会话收尾时重读旧用量，不能在恢复前误派下一件。
    assert not quota(next(online.glob("*/session.jsonl")), {"unifiedWindows":{"five_hour":{"status":"allowed_warning","utilization":.99}}}) and (
        json.loads((online/"额度.json").read_text())["status"] == "rejected")
    assert roster.choose(tmp_path, [review], [job, ("新题", "读", "写", "查")], {}, 6) == [review, ("新题", "读", "写", "查")]
    assert turn(tmp_path, lambda state: counsel(*roster.choose(state, [review], [job], {}, 6)[0], state=state), verdict="通过")[0] == "" and "#231" in json.loads((tmp_path/"calls").read_text())[0]


def test_no_news_no_round(tmp_path):
    # 做完一轮，没有新事件、不到六小时，不再起。以前每分钟起一轮，白烧额度。到点或被叫醒照起。
    def rounds(): tick(tmp_path); return len((tmp_path/"calls").read_text().splitlines())
    assert 21500 < turn(tmp_path, tick)[1]["next"] - time.time() <= 21600 and [rounds(), rounds()] == [1, 1]
    cursor = json.loads((tmp_path/"next.json").read_text())
    (tmp_path/"next.json").write_text(json.dumps({**cursor, "next": int(time.time())}))
    assert [rounds(), rounds()] == [2, 2]
    # 暂停却没写往后的复查时间，也不能每分钟起。
    assert turn(tmp_path, tick, stop="本人验证", next=0)[1]["next"] > time.time() + 21500 and rounds() == 3


@pytest.mark.parametrize("carried", [None, "原话", ""])
def test_review_wakes_general(tmp_path, monkeypatch, carried):
    # 审查结论送达，沿用旧结论的也算，马上叫大将军来合或退回。以前没人叫，等到六小时后。
    # 台账断在理由前面的那行不算审过，重审。以前拿空理由去发，发不出去，一直补发。
    from ops.dispatch import __main__ as desk
    old, new = "b" * 40, "c" * 40
    monkeypatch.setattr(desk, "content", lambda *job: "同样的改动")
    def git(where, env, *args):
        if args[0] == "clone": args[-1].mkdir()
        return {("rev-parse", "HEAD"): HEAD, ("rev-parse", "origin/main"): new, ("show", "-s"): f"{old} {new}"}.get(args[:2], "")
    monkeypatch.setattr(desk, "git", git)
    monkeypatch.setattr(desk, "sync", lambda *job: None)
    (tmp_path/"online").mkdir()
    if carried is not None: (tmp_path/"online/审查.csv").write_text(f"同样的改动,231,{old},success,{carried}\n")
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, "verdict": "通过"}))
    (tmp_path/"next.json").write_text(json.dumps(dict(next=2**40, stop="本人验证", seen=0)))
    tick(tmp_path)
    assert not (tmp_path/"calls").exists()
    assert counsel("231", HEAD, state=tmp_path) == ""
    tick(tmp_path)
    began = [json.loads(line)[0][0] for line in (tmp_path/"calls").read_text().splitlines()]
    assert began == ["-p"] * (not carried) + ["-a"]


@pytest.mark.skipif(not REAL, reason="这台机器没有 git")
def test_carry_after_many_catch_ups(tmp_path):
    # 审过后主线动了两次，追平了两次，还是那份改动，沿用，不起会话。以前只认追平一次，第二次就整份重审。
    # 追平时夹带了改动、把改动挪到上下文一样的另一处、手工解过冲突，追平以后又改了，都要重审。
    (tmp_path/"git").write_text(f'#!/bin/sh\nexec "{REAL}" "$@"\n')
    def sh(script): return subprocess.run(["/bin/sh", "-ec", f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null PATH={os.path.dirname(REAL)}:/usr/bin:/bin
{script}
git update-ref refs/pull/231/head pr; git checkout -q main; git rev-parse pr"""], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.split()[-1]
    news = "git checkout -q main; echo {0} > {0}; git add {0}; git commit -qm {0}; git checkout -q pr; git merge -q -m 追平 {1} main"
    sent = lambda: (tmp_path/"send.log").read_text().split("231 ")[1:]
    for script, sessions in (("git init -q -b main; echo 一 > a.py; seq 9 > 段; cat 段 段 > b.py; git add a.py b.py; git commit -qm 主线; git checkout -q -b pr; echo 二 >> a.py; (sed 's/5/改/' 段; cat 段) > b.py; git commit -qam 改", 1),
                             (news.format("甲", "") + "; " + news.format("乙", ""), 1), (news.format("丙", ""), 1),
                             (news.format("丁", "--no-commit") + "; echo 夹带 >> a.py; git commit -qam 追平", 2),
                             (news.format("戊", ""), 2), (news.format("己", "--no-commit") + "; (cat 段; sed 's/5/改/' 段) > b.py; git commit -qam 追平", 3),
                             # 主线改了又改回去，两次都撞上，手工解完还是那份改动。
                             ("; ".join(f"git checkout -q main; echo {line} > a.py; git commit -qam {line}; git checkout -q pr; ! git merge -q main; printf '{line}\\n二\\n夹带\\n' > a.py; git commit -qam 解" for line in "壹一"), 4),
                             ("git checkout -q pr; echo 又改 >> a.py; git commit -qam 又改", 5)):
        head = sh(script)
        assert turn(tmp_path, lambda state: counsel("231", head, state=state), verdict="通过", cwd="pr-"+head[:7])[0] == ""
        assert len((tmp_path/"calls").read_text().splitlines()) == sessions and sent()[-1].startswith(f"{head} success")
    assert ["没有重审" in s for s in sent()] == [False, True, True, False, True, False, False, False]


def test_unsent_verdict_is_kept(tmp_path, monkeypatch):
    # 审完那一刻发不出去：网断了，或 PR 刚追平主线、换了头。以前结论白丢，要重审一遍。
    from ops.dispatch import __main__ as desk
    new, heads = "c" * 40, []
    def git(where, env, *args):
        if args[0] == "clone": args[-1].mkdir()
        return {("rev-parse", "HEAD"): heads[-1:], ("rev-parse", "origin/main"): [new], ("show", "-s"): [f"{HEAD} {new}"]}.get(args[:2], [""])[0]
    monkeypatch.setattr(desk, "content", lambda *job: "同样的改动")
    monkeypatch.setattr(desk, "git", git)
    (tmp_path/"online").mkdir()
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, "verdict": "否决"}))
    (tmp_path/"send").write_text('#!/bin/sh\nexit 1\n')
    def review(head):
        heads.append(head)
        return counsel("231", head, state=tmp_path)
    assert review(HEAD) == "审查没发出去" and not (tmp_path/"wake").exists()
    (tmp_path/"send").write_text('#!/bin/sh\necho "$@" "$(/bin/cat)" >> "$0.log"\n')
    # 同一个头补发原话，追平后的新头沿用，都不再起会话，台账一个头一行。
    assert [review(HEAD), review("b" * 40)] == ["", ""] and (tmp_path/"wake").exists()
    first, second = (tmp_path/"send.log").read_text().split("231 ")[1:]
    assert first == f"{HEAD} failure 做完\n" and second.startswith(f"{'b'*40} failure 改动和 {HEAD} 一样") and second.endswith("没有重审。\n做完\n")
    assert len((tmp_path/"calls").read_text().splitlines()) == 1
    assert (tmp_path/"online/审查.csv").read_text().splitlines() == [f"同样的改动,231,{head},failure,做完" for head in (HEAD, "b" * 40)]


@pytest.mark.parametrize("lights", [("failure", "success"), ("success", "failure")])
def test_veto_survives_catch_up(tmp_path, monkeypatch, lights):
    # 同一个头审了两次，结论相反。追平主线后只能是否决，不能因为后一份写着通过就变绿灯。末尾断电留下的半行不碍事。
    from ops.dispatch import __main__ as desk
    new = "c" * 40
    def git(where, env, *args):
        if args[0] == "clone": args[-1].mkdir()
        return {("rev-parse", "origin/main"): new, ("show", "-s"): f"{HEAD} {new}"}.get(args[:2], "")
    monkeypatch.setattr(desk, "content", lambda *job: "同样的改动")
    monkeypatch.setattr(desk, "git", git)
    (tmp_path/"online").mkdir()
    rows = "".join(f"同样的改动,231,{HEAD},{light},原话{light}\n" for light in lights)
    (tmp_path/"online/审查.csv").write_bytes(rows.encode() + '别的,9,x,success,"半'.encode()[:-1])
    (tmp_path/"send").write_text('#!/bin/sh\necho "$@" "$(/bin/cat)" >> "$0.log"\n')
    for head in (HEAD, "b" * 40): assert counsel("231", head, state=tmp_path) == ""
    first, second = (tmp_path/"send.log").read_text().split("231 ")[1:]
    assert first == f"{HEAD} failure 原话failure\n" and second.startswith(f"{'b'*40} failure") and not (tmp_path/"calls").exists()
    assert desk.ledger(tmp_path)[-1] == ["同样的改动", "231", "b" * 40, "failure", "原话failure"]  # 新记的没粘在半行后面


def test_same_pr_waits_for_its_review(tmp_path):
    # 旧头还在审，新头先等着；别的 PR 照起。
    (tmp_path/"online").mkdir()
    assert roster.choose(tmp_path, [("7", "b" * 40), ("5", HEAD)], [], {("7", HEAD): None}, 6) == [("5", HEAD)]


def test_known_review_skips_the_line(tmp_path):
    # 上次通过的 PR 追平后再来，会话满了也不排队，最多多开两个；没审过的、上次否决的照排，写作不许超。
    (tmp_path/"online").mkdir()
    (tmp_path/"online/审查.csv").write_text(f"p,7,{HEAD},failure,差\np,7,{HEAD},success,好\np,8,{HEAD},success,好\np,8,{HEAD},failure,差\np,9,{HEAD},success,好\np,6,{HEAD},success,好\n")
    six, seven, eight, nine, fresh = ((n, "b" * 40) for n in "6 7 8 9 5".split())
    full = {(str(i), HEAD): None for i in range(20, 26)}
    write = ("甲", "读", "a.py", "查")
    for busy, reviews, want in ((full, [fresh, seven, eight, nine, six], [seven, nine]), ({**full, ("30", HEAD): None}, [seven, nine], [seven]),
                                ({**full, ("30", HEAD): None, ("31", HEAD): None}, [seven], []), ({}, [fresh, seven], [fresh, seven, write])):
        assert roster.choose(tmp_path, reviews, [write], busy, 6) == want


def test_command_limit(tmp_path):
    # 一条命令默认 15 分钟就转到后台，再满 15 分钟停。以前默认两小时，扫全盘的 find 挂了 47 分钟没人管。
    (tmp_path/"client.py").write_text(CLIENT + 'import os\n(home/"limits").write_text(" ".join(os.environ[f"BASH_{k}_TIMEOUT_MS"] for k in ("DEFAULT", "MAX")))\n')
    assert counsel("2", state=tmp_path) == "" and (tmp_path/"limits").read_text() == "900000 7200000"


def test_five_hour_waits(tmp_path):
    # 写作碰到五小时额度用尽，留在原会话等恢复，等得比没输出的时限久也不杀，不转大将军。
    (tmp_path/"client.py").write_text("""import json, time
for status in "rejected", "allowed":
    print(json.dumps(dict(type="rate_limit_event",rate_limit_info=dict(status=status,rateLimitType="five_hour",resetsAt=int(time.time())+500))), flush=True)
    if status == "rejected": time.sleep(4)
""" + CLIENT)
    assert counsel("3.1 真钱", "读", "写", "查", state=tmp_path, idle=2, queued=True) == ""
    assert not [*tmp_path.glob("online/*/接管.json")] and len([*tmp_path.glob("online/*/领写.json")]) == 1 and not (tmp_path/"wake").exists()


def test_review_retries_while_writing(tmp_path, monkeypatch):
    from unittest.mock import MagicMock, Mock
    (tmp_path / "online").mkdir()
    (tmp_path / "online/待写.csv").write_text("活,读,写,验\n写作,读,写,验\n")
    (tmp_path / "host.json").write_text('{"待审":["假列表"]}')
    monkeypatch.setattr(roster.subprocess, "check_output", lambda *a, **kw: json.dumps([[1,231,HEAD]]))
    clock, pool, calls = Mock(now=0), MagicMock(), []
    # 写作到 301 秒才结束；第一次审查在 0 秒返回失败。
    writing = Mock(done=Mock(side_effect=[False, False, False, True]), result=lambda: "")
    reviews = iter(["待重试", ""])
    def submit(fn, *job, **kw):
        if len(job) == 4: return writing
        calls.append(clock.now)
        return Mock(done=lambda: True, result=lambda: next(reviews))
    pool.return_value.__enter__.return_value.submit = submit
    ticks = iter([0, 299, 300, 301])
    monkeypatch.setattr(roster, "ThreadPoolExecutor", pool)
    monkeypatch.setattr(roster, "time", Mock(time=lambda: clock.now))
    monkeypatch.setattr(roster, "wait", lambda *a, **kw: setattr(clock, "now", next(ticks)))
    roster.run(tmp_path)
    assert calls == [0, 300]


def test_dead_claim_is_released(tmp_path, monkeypatch):
    # 断电留下的领取记录半小时后放回；还在写的、已交回执的不动。
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path), "待审": ["x"]}))
    kept = {"dead": False, "alive": True, "done": True}
    for name in kept:
        (tmp_path/"online"/name).mkdir(parents=True)
        claim = tmp_path/"online"/name/"领写.json"
        claim.write_text(json.dumps({"任务": [name, "读", name + ".py", "验"]}))
        if name != "alive": os.utime(claim, (0, 0))
    (tmp_path/"online/done/result.json").write_text("{}")
    (tmp_path/"online/待写.csv").write_text("活,读,写,验\n" + "".join(f"{n},读,{n}.py,验\n" for n in kept))
    calls = []
    monkeypatch.setattr(roster.subprocess, "check_output", lambda *a, **k: "[]")
    monkeypatch.setattr(roster, "counsel", lambda *job, **kw: calls.append(job[0]) or "")
    roster.run(tmp_path)
    assert calls == ["dead"] and {n: (tmp_path/"online"/n/"领写.json").exists() for n in kept} == kept


def test_dirty_tree_still_starts_the_round(tmp_path, monkeypatch):
    # 仓库没追平也要起这一轮，把原因带进去，由它自己收拾。
    def broken(*a): raise ValueError("本机分支或已跟踪文件待核")
    monkeypatch.setattr("ops.dispatch.__main__.sync", broken)
    (tmp_path/"client.py").write_text("""
import json, sys
from pathlib import Path
prompt = sys.stdin.read()
assert prompt.startswith("大将军，已持写锁。这一轮只做：仓库没追平主线（本机分支或已跟踪文件待核）") and "不丢" in prompt and "当天第一件" in prompt
Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps(dict(checkpoint="ok",next=1,stop="",check="",verdict="")))
""")
    tick(tmp_path)
    assert json.loads((tmp_path/"next.json").read_text())["checkpoint"] == "ok"


def test_claim_dies_while_others_run(tmp_path, monkeypatch):
    # 断电后一分钟就重新拉起，那时记录还没满 31 分钟。手上一直有活也要按时放回；自己正跑着的、已交接管的不动。
    from unittest.mock import MagicMock, Mock
    online, clock, pool, calls = tmp_path/"online", Mock(now=time.time()), MagicMock(), []
    jobs = {n: (n, "读", n + ".py", "验") for n in ("断电", "在跑", "接管")}
    for name in ("断电", "接管"):
        (online/name).mkdir(parents=True)
        (online/name/"领写.json").write_text(json.dumps({"任务": jobs[name]}))
        (online/name/"session.jsonl").touch()
    (online/"接管/接管.json").write_text(json.dumps({"任务": jobs["接管"]}))
    (online/"待写.csv").write_text("活,读,写,验\n" + "".join(",".join(j) + "\n" for j in jobs.values()))
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path), "待审": ["x"]}))
    def submit(fn, *job, **kw):
        calls.append((job[0], clock.now - start))
        (online/("新" + job[0])).mkdir()
        (online/("新" + job[0])/"领写.json").write_text(json.dumps({"任务": job}))
        return Mock(done=lambda: clock.now - start >= 4000, result=lambda: (online/("新" + job[0])/"result.json").write_text("{}") and "")
    start, ticks = clock.now, iter([1800, 1900, 4000])
    pool.return_value.__enter__.return_value.submit = submit
    monkeypatch.setattr(roster.subprocess, "check_output", lambda *a, **k: "[]")
    monkeypatch.setattr(roster, "ThreadPoolExecutor", pool)
    monkeypatch.setattr(roster, "time", Mock(time=lambda: clock.now, strftime=time.strftime))
    monkeypatch.setattr(roster, "wait", lambda *a, **kw: setattr(clock, "now", start + next(ticks)))
    roster.run(tmp_path)
    assert calls == [("在跑", 0), ("断电", 1900)]
    assert sorted(p.parent.name for p in online.glob("*/领写.json")) == ["接管", "新在跑", "新断电"]
