import csv, fcntl, json, os, re, shlex, shutil, signal, subprocess, sys, time
from pathlib import Path
from ops.dispatch import __main__ as desk, roster
from ops.dispatch.__main__ import SCHEMA, counsel, tick, quota
import pytest

HEAD, TREE, MOVED = "a" * 40, ".claude/worktrees/pr-231", "工作树不是头提交的原样"
NEW_DATA = ("写新料", "读", "策略库/料/新.py", "查")
REAL = shutil.which("git")
GOOD = dict(next=1, checkpoint="做完", stop="", check="", verdict="")
SEND = '#!/bin/sh\necho "$@" "$(/bin/cat)" >> "$0.log"\n'
# 两家共用的假客户端。记下参数和提示词，照 plan.json 交回执。cwd 是进哪棵工作树，照真客户端的规矩，在就直接进去，不在才从 PR 头新建。
# head 是停在别的提交，leave 是留下一个文件，exit 是只说这一句就报错退出。
CLIENT = """
import json, os, subprocess, sys
from pathlib import Path
home, args, prompt = Path(__file__).parent, sys.argv[1:], sys.stdin.read()
client = os.environ["CLIENT"]
with (home/"calls").open("a") as out: print(json.dumps([args, prompt]), file=out)
with (home/"clients").open("a") as out: print(client, Path.cwd(), file=out)
plan = json.loads((home/"plan.json").read_text())
tree = Path(plan.pop("cwd", ".").format(home=home)).absolute()
if not tree.exists():
    subprocess.run(["git", "fetch", "-q", "origin", "pull/231/head"], check=True)
    subprocess.run(["git", "worktree", "add", "-q", "-B", "worktree-pr-231", tree, "FETCH_HEAD"], check=True)
if client == "codex": print(json.dumps({"type":"thread.started","thread_id":"线程一"}))
else: print(json.dumps({"type":"system","subtype":"init","session_id":"会话一","cwd":str(tree)}))
if "--worktree" in args: Path("head").write_text(plan.pop("head", prompt.partition("头提交 ")[2][:40]))
if "leave" in plan: (tree/plan.pop("leave")).write_text("临时")
if "stage" in plan:
    target = tree/plan.pop("stage")
    original = target.read_bytes()
    target.write_text("暂存")
    subprocess.run(["git", "add", target.name], cwd=tree, check=True)
    if plan.pop("restore", False): target.write_bytes(original)
if "exit" in plan: sys.exit(print(plan["exit"]) or 1)
if client == "codex": Path(args[args.index("-o")+1]).write_text(json.dumps(plan))
else: print(json.dumps({"type":"result","structured_output":plan}))
"""
# 假 git。提交号看当前目录的 head，改没改过看有没有 dirty，被忽略的只有 残留，删工作树记一笔。
GIT = """#!/bin/sh
if [ "$1" = -C ]; then cd "$2" || exit 1; shift 2; fi
case $1 in
symbolic-ref) echo main;;
rev-parse) case "$2" in
    --path-format=absolute) echo "$PWD/.git";;
    refs/remotes/origin/review) /bin/cat "$HOME/remote-head" 2>/dev/null || echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa;;
    *) /bin/cat head 2>/dev/null || echo x;;
    esac;;
status) [ ! -e dirty ] || echo M;;
clone) /bin/mkdir -p "$4/.git";;
log) echo 'lianghua-dajiangjun[bot]';;
checkout) for arg do echo "$arg" > head; done;;
clean) /bin/rm -f 残留 dirty;;
diff) echo "$3";;
merge-base) echo x;;
show) echo "{}";;
worktree) echo "$@" >> "$0.log"
    case "$2" in
    add) /bin/mkdir "$5";;
    remove) /bin/rmdir "$3";;
    esac;;
esac
"""


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    # PATH 里只有这几个假命令，仓库、看板和台账都在临时目录，碰不到远端和真钱。
    monkeypatch.setattr(os, "cpu_count", lambda: 18)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    client = f'#!/bin/sh\n[ "$1" != app-server ] || exec "${{0%/*}}/week"\nexport CLIENT="${{0##*/}}"\nexec "{sys.executable}" -B "${{0%/*}}/client.py" "$@"\n'
    for name, text in {"codex": client, "claude": client, "client.py": CLIENT, "plan.json": json.dumps(GOOD),
                       "send": SEND, "week": "#!/bin/sh\nexit 1\n",
                       "git": GIT, "top": "#!/bin/sh\necho 'CPU usage: 99% idle'\necho 'CPU usage: 100% idle'\n",
                       "host.json": json.dumps({"root": str(tmp_path), "junshi-shencha": [str(tmp_path/"send")], "御史": "gemini-x"})}.items():
        (tmp_path/name).write_text(text)
        (tmp_path/name).chmod(0o700)


@pytest.fixture
def launch(tmp_path):
    # 照 launchd 的起法走真入口，状态目录就是临时目录。
    (tmp_path/"Library/Application Support").mkdir(parents=True)
    (tmp_path/"Library/Application Support/mingshan-quant").symlink_to(tmp_path)


@pytest.fixture
def online(tmp_path):
    path = tmp_path/"online"
    path.mkdir()
    return path


@pytest.fixture
def spare_week(online):
    # 并发、续办测试要有明确的周余额，缺报的行为另测。
    (online/"额度-大将军.json").write_text(json.dumps(dict(级=2, 话="余量足", used=.02, resetsAt=time.time()+432000)))


def waiting(state, *rows):
    rows = [r if len(r) == 4 else [*r, "claude"] for r in rows]
    (state/"list").write_text(f'#!/bin/sh\n[ "$1" != get ] || {{ echo "[]"; exit 0; }}\necho \'{json.dumps(rows)}\'\n')
    (state/"list").chmod(0o700)
    (state/"host.json").write_text(json.dumps({**json.loads((state/"host.json").read_text()), "待审": [str(state/"list")]}))


def settle(state):
    # 等派出去的都办完。
    for note in state.glob("online/在办/*.json"):
        with note.open("rb") as lock: fcntl.flock(lock, fcntl.LOCK_SH)


def dispatch(state, wait=True):
    subprocess.run([sys.executable, "-B", "-m", "ops.dispatch.roster"], env=dict(os.environ, HOME=str(state)), check=True, timeout=120)
    if wait: settle(state)


def turn(state, start, *job, **change):
    # 值写 None，回执就缺这一格。返回起会话的结果、游标和看板首行。
    if len(job) == 2:
        (state/"remote-head").write_text(job[1])
        change.setdefault("check", "git rev-parse HEAD")
    (state/"plan.json").write_text(json.dumps({k: v for k, v in {**GOOD, **change}.items() if v is not None}))
    (state/"wake").touch()
    why = start(*job, state=state)
    cursor, panel = state/"next.json", state/"明山看板.md"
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
    assert row["retry"] == 120 and f" ｜ 后台待重试 {why}" in head and "key=" not in (tmp_path/"明山看板.md").read_text()
    if why in ("额度用尽", "登录失效"):
        assert turn(tmp_path, tick)[1] == row and len((tmp_path/"calls").read_text().splitlines()) == 1
        (tmp_path/"online/额度-codex.json").write_text('{"status":"rejected","resetsAt":0}')
    _, row, head = turn(tmp_path, tick)
    assert row["checkpoint"] == "做完" and "retry" not in row and "待重试" not in head
    assert f"上一轮没做成（{why}），先核远端" in json.loads((tmp_path/"calls").read_text().splitlines()[-1])[1]


@pytest.mark.parametrize("change,why,sent", [
    ({"verdict": "通过"}, "", "success"), ({"verdict": "否决"}, "", "failure"), ({}, "审查没写结论", ""),
    # 验收跑在会话审的那棵树上，被忽略的残留先清掉。
    ({"verdict": "通过", "leave": "残留", "check": "[ -e head ] && [ ! -e 残留 ]"}, "", "success"),
    # 会话停在别的提交、验收命令挪了提交或留下改动，都不算审过这个头提交。
    *(({"verdict": "通过", **change}, MOVED, "") for change in ({"head": "c"*40}, {"check": "echo c > head"}, {"check": "> dirty"})),
    *(({"verdict": "通过", **change}, why, "") for change, why in BAD)])
def test_verdict(tmp_path, change, why, sent):
    # 写了通过、检查重跑也过，才发绿灯。否决发红灯。别的都不发，记异常，等再起一次。只删自己的克隆，上一次留下的改动带不进下一次。
    back, _, head = turn(tmp_path, counsel, "231", HEAD, **change)
    assert back == why and (f"军师待重试 审 PR #231 {why}" in head if why else not head)
    assert [log.read_text() for log in tmp_path.glob("*.log")] == [f"231 {HEAD} {sent} 做完\n"]*bool(sent) and not [*tmp_path.glob("online/*/repo")]
    (tmp_path/"online/额度.json").unlink(missing_ok=True)  # 客户端已恢复
    assert "待重试" not in turn(tmp_path, counsel, "231", "b"*40, verdict="否决")[2]


@pytest.mark.parametrize("writer", ["dajiangjun", "junshi"])
@pytest.mark.parametrize("check", ["", "  \n", "exit 3", "echo 换头 > head", "> dirty"])
def test_review_needs_run_on_head(tmp_path, online, writer, check):
    # 老台账没有实跑证明。不能补发，也不能把这次空跑、跑错或跑在另一版的结论记成审过。
    (tmp_path/"git").write_text(GIT.replace("lianghua-dajiangjun", "lianghua-" + writer).replace('diff) echo "$3"', "diff) printf 'M\\0tests/test_halt.py'"))
    desk.enter(tmp_path, "", "231", HEAD, "success", "旧结论")
    old = desk.ledger(tmp_path)
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过", check=check)[0]
    assert (tmp_path/"clients").read_text().startswith("codex " if writer == "junshi" else "claude ")
    assert desk.ledger(tmp_path) == old and not (tmp_path/"send.log").exists()


@pytest.mark.parametrize("writer,client", [("dajiangjun", "claude"), ("junshi", "codex")])
@pytest.mark.parametrize("error", ["登录失效", "起不来", "退出码"])
def test_reviewer_unavailable(tmp_path, online, monkeypatch, writer, client, error):
    # 审者没登录、起不来和没额度同样处理，不能下一分钟又派回去。
    (tmp_path/"git").write_text(GIT.replace("lianghua-dajiangjun", "lianghua-" + writer))
    if error == "起不来": (tmp_path/client).unlink()
    why = turn(tmp_path, counsel, "231", HEAD, exit='{"type":"error","message":"401 Unauthorized"}' if error == "登录失效" else "启动失败")[0]
    assert why and not (tmp_path/"send.log").exists() and not desk.ledger(tmp_path)
    front = (tmp_path/"明山看板.md").read_text().splitlines()[0]
    assert f"{client.capitalize()} {'登录失效' if error == '登录失效' else '起不来'}" in front
    if client == "codex": assert desk.codex_limited(tmp_path)
    else: assert desk.usage(online/"额度.json")["status"] == "rejected"
    waiting(tmp_path, [0, 231, HEAD, client])
    (online/"待写.csv").write_text("活,读,写,验\n")
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job))
    roster.run(tmp_path)
    assert not started and json.loads((online/"待审.json").read_text()) == [["231", HEAD]]


@pytest.fixture
def real_git(tmp_path):
    (tmp_path/"git").write_text(f'#!/bin/sh\nexport GIT_ALLOW_PROTOCOL=file GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null\nexec "{REAL}" "$@"\n')
    def sh(script, finish="git rev-parse pr"):
        return subprocess.run(["/bin/sh", "-ec", f"""export GIT_AUTHOR_NAME='lianghua-dajiangjun[bot]' GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null PATH={os.path.dirname(REAL)}:/usr/bin:/bin
{script}
{finish}"""], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.split()[-1]
    return sh


def test_handoff_3(tmp_path, real_git, online, monkeypatch):
    # 主线有大将军的提交，PR 只由军师写。验收必须真跑在军师这次提交上。
    head = real_git("""git init -qb main; GIT_AUTHOR_NAME='lianghua-dajiangjun[bot]' git commit -qm 底 --allow-empty
git checkout -qb pr; mkdir -p ops/risk; echo 新 > ops/risk/halt.py; git add ops
GIT_AUTHOR_NAME='lianghua-junshi[bot]' git commit -qm 守护; git update-ref refs/pull/231/head pr; git checkout -q main""")
    check = 'test -f ops/risk/halt.py && git rev-parse HEAD > "$HOME/实跑"'
    why = turn(tmp_path, counsel, "231", head, verdict="通过", check=check)[0]
    assert (tmp_path/"clients").read_text().split()[0] == "codex" and not why
    assert (tmp_path/"实跑").read_text().strip() == head
    assert (tmp_path/"send.log").read_text() == f"231 {head} success 【大将军审】做完\n"
    # 下一份也由军师写。大将军停时，军师不能审自己，留给御史。
    waiting(tmp_path, [0, 232, head, "codex"])
    (online/"待写.csv").write_text("活,读,写,验\n")
    (online/"额度-codex.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+500)))
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job))
    monkeypatch.setattr(roster, "sync", lambda *a: None)
    roster.run(tmp_path)
    assert not started and json.loads((online/"待审.json").read_text()) == [["232", head]]


def test_codex_skips_replaced_head(tmp_path, real_git):
    # 待审名单列的是旧头。领单前只多了一个空提交，内容没变也不能审旧头。
    old = real_git("""git init -qb main; git commit -qm 底 --allow-empty; git checkout -qb pr
export GIT_AUTHOR_NAME='lianghua-junshi[bot]'
echo 旧 > a; git add a; git commit -qm 旧; git commit -qm 新 --allow-empty
git update-ref refs/pull/231/head pr; git checkout -q main""", "git rev-parse pr~1")
    assert turn(tmp_path, counsel, "231", old, verdict="通过")[0]
    assert not (tmp_path/"clients").exists() and not (tmp_path/"send.log").exists() and not desk.ledger(tmp_path)


@pytest.mark.parametrize("change,why", [
    ({}, ""), ({"leave": "残留", "check": "[ ! -e 残留 ]"}, ""), ({"cwd": "{home}/" + TREE}, MOVED),
    ({"leave": "多出来.py", "check": "[ ! -e 多出来.py ]"}, ""), ({"leave": ".gitignore"}, MOVED),
    ({"stage": ".gitignore"}, MOVED), ({"stage": ".gitignore", "restore": True}, MOVED),
    ({"cwd": "{home}/最新", "leave": "别人的"}, MOVED), ({"head": "旧"}, MOVED),
    ({"check": "git checkout -q HEAD~1"}, MOVED), ({"check": "echo 改 >> .gitignore"}, MOVED)])
def test_same_content(tmp_path, real_git, change, why):
    # 真仓库里已有一棵 pr-231，停在旧提交，内容和头提交一样。进了它不算审过，它在也不耽误审最新头。别的会话没存的东西，审完原封不动。
    tip = "HEAD~1" if change.get("head") else "HEAD"
    head = real_git(f"""git init -q -b main; echo 残留 > .gitignore; git add .gitignore; git commit -q -m 主线; git checkout -qb pr
git commit -q --allow-empty -m 旧; git worktree add -q --detach {TREE}; echo 没存 > {TREE}/别人的
git commit -q --allow-empty -m 新; git worktree add -q --detach 最新; echo 没存 > 最新/残留; git update-ref refs/pull/231/head {tip}; git checkout -q main""")
    assert turn(tmp_path, counsel, "231", head, **{"verdict": "通过", "cwd": TREE, **change})[0] == why
    assert [log.read_text() for log in tmp_path.glob("*.log")] == [f"231 {head} success 做完\n"]*(not why)
    if why: assert not desk.ledger(tmp_path)
    if not why: assert not list(tmp_path.glob("online/*/repo"))
    assert [(tmp_path/file).read_text() for file in (TREE + "/别人的", "最新/残留")] == ["没存\n"]*2
    if change.get("leave") == "别人的": assert (tmp_path/"最新/别人的").read_text() == "临时"


def test_rereview(tmp_path, real_git, online):
    # 在临时仓库实际执行提示里的复审命令。主线自己的改动不审，合并时夹带的和后来改的都要审。
    old = real_git("git init -qb main; git commit -qm 底 --allow-empty; git checkout -qb pr; echo 旧 > a; git add a; git commit -qm 旧")
    for light in ("failure", "success"): desk.enter(tmp_path, "实跑-军师", "231", old, light, "原话" + light)
    head = real_git("""git checkout -q main; echo 主线改动 > b; git add b; git commit -qm 主线
git checkout -q pr; git merge -q --no-commit main; echo 夹带 >> a; git commit -qam 合
echo 新提交 >> a; git commit -qam 新; git update-ref refs/pull/231/head pr; git checkout -q main""")
    assert turn(tmp_path, counsel, "231", head, verdict="通过", cwd=TREE)[0] == ""
    _, prompt = json.loads((tmp_path/"calls").read_text())
    command = f"git log -p --remerge-diff {old}..{head} ^origin/main"
    assert command in prompt and "原话failure" in prompt and "原话success" not in prompt and "git diff origin/main..." not in prompt
    real_git("git update-ref refs/remotes/origin/main main")
    patch = subprocess.check_output(command.split(), cwd=tmp_path, text=True)
    assert [line for line in patch.splitlines() if line.startswith("+") and not line.startswith("+++")] == ["+新提交", "+夹带"]


def test_new_head(tmp_path, real_git):
    # 即使只合了主线，头提交变了也要另审。强推后旧头不再是祖先，按初审看整份。
    def review(script):
        head = real_git(script, "git update-ref refs/pull/231/head pr; git checkout -q main; git rev-parse pr")
        assert turn(tmp_path, counsel, "231", head, verdict="通过", cwd=TREE)[0] == ""
        return head
    review("git init -qb main; git commit -qm 底 --allow-empty; git checkout -qb pr; echo 改 > a; git add a; git commit -qm 改")
    review("echo 主线 > b; git add b; git commit -qm 新; git checkout -q pr; git merge -qm 追平 main")
    head = review("git checkout -qB pr main; git commit -qm 重写 --allow-empty")
    _, second, third = map(json.loads, (tmp_path/"calls").read_text().splitlines())
    assert "git log -p --remerge-diff" in second[1] and f"git diff origin/main...{head}" in third[1]


@pytest.mark.parametrize("mode", ["正常", "坏单", "验收"])
def test_follow(tmp_path, real_git, online, monkeypatch, mode):
    # 拿着写锁，先派活再追两个本地仓库。host 有未存的改动先不动，看板报。
    root, host, old = tmp_path/"仓库", tmp_path/"host", online/"旧"
    real_git("""git init -qb main 源; echo 旧 > 源/a; git -C 源 add a; git -C 源 commit -qm 旧
git clone -q 源 仓库; git clone -q 源 host; echo 新 > 源/a; git -C 源 commit -qam 新""", "git -C 源 rev-parse HEAD")
    old.mkdir()
    (old/"领写.json").write_text(json.dumps({"任务": NEW_DATA}))
    (old/"result.json").touch()
    (old/"session.jsonl").touch()
    os.utime(old/"session.jsonl", (0, 0))
    (tmp_path/"host.json").write_text(json.dumps({"root": str(root)}))
    waiting(tmp_path, [1, 231, HEAD])
    (online/"待写.csv").write_text("活,读,写,验\n")
    def versions(): return [(tree/"a").read_text().strip() for tree in (root, host)]
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(versions()))
    updates = []
    monkeypatch.setattr(roster, "daily", lambda root, state: updates.append(versions()))
    if mode == "验收":
        # 验收两步之间派一次活。host 照追，验收中的仓库等下一拍。
        monkeypatch.setattr(desk, "sync", lambda *a: None)
        def check(*args):
            assert versions() == ["旧", "旧"]
            roster.run(tmp_path)
            assert versions() == ["旧", "新"]
        monkeypatch.setattr(desk, "verify", check)
        assert turn(tmp_path, tick, check="验收")[1]["checkpoint"] == "做完" and started
        roster.run(tmp_path)
        assert versions() == ["新", "新"]
        return
    with (tmp_path/"writer.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if mode == "坏单":
            # 损坏的额度单按未知办，军师只起一件，仍得拉得到修复。
            (online/"额度.json").write_text("{")
            waiting(tmp_path, [1, 231, HEAD], [1, 232, HEAD])
        roster.run(tmp_path)
    assert started == [["旧", "旧"]] and versions() == ["新", "新"]
    assert {p.name for p in old.iterdir()} == {"领写.json", "result.json"}
    (host/"a").write_text("未存")
    roster.run(tmp_path)
    assert (host/"a").read_text() == "未存" and "host没追平主线 ValueError" in (root/"明山看板.md").read_text()


def test_writer(tmp_path, monkeypatch):
    job = ("1.1 回执，第二份", "/令.md 58-97 行", "三个文件", "测试过。")
    # 空格由程序填。有条号的，验收输出存 策略库/验收。
    invoke = desk.invoke
    def timed(args, source, log, root, env, idle, ceiling, *rest, **kwargs):
        assert idle == 7200 and ceiling == float("inf")
        return invoke(args, source, log, root, env, idle, ceiling, *rest, **kwargs)
    monkeypatch.setattr(desk, "invoke", timed)
    assert turn(tmp_path, counsel, *job, check="echo 实跑")[0] == ""
    args, prompt = json.loads((tmp_path/"calls").read_text())
    assert prompt.startswith("写手，这个会话只做：1.1 回执，第二份。读：AGENTS.md、/令.md 58-97 行。交：三个文件。算做成：测试过，")
    tree = Path(args[args.index("-C")+1])
    assert tree.parent.parent == tmp_path/"online" and tree.name == "tree" and not tree.exists()
    assert (tmp_path/"clients").read_text().strip() == f"codex {tree}"
    assert args == ["-c", 'approval_policy="never"', "exec", "--ignore-user-config", "--sandbox", "danger-full-access",
                    "--effort", "high", "-c", "agents.max_concurrent_threads_per_session=8", "-C", str(tree), "--output-schema", str(SCHEMA),
                    "-o", args[-3], "--json", "-"] and Path(args[-3]).name != "result.json"
    assert [re.sub(".* 退出码", "退出码", log.read_text()) for log in tmp_path.glob("策略库/验收/1.1-*.txt")] == ["实跑\n退出码 0，命令 echo 实跑\n"]


def test_adviser_replay(tmp_path):
    # #550、#553 旧测确实失败，grep 找对了，整条管道仍然红。照提示原样重放。
    def replay(command, old=1, actual="test_a", new=0):
        fake = """old_test() { echo "FAILED tests.py::$actual"; echo "1 failed"; return "$old"; }
check_failures() { test "$1" = 'FAILED tests.py::test_a
1 failed'; }
new_test() { return "$new"; }
"""
        desk.verify(fake + command, tmp_path, dict(old=str(old), actual=actual, new=str(new)), tmp_path/"check", 5, 10)
    for pipe in ("old_test | /usr/bin/grep failed", "old_test | /usr/bin/tail | /usr/bin/grep failed"):
        with pytest.raises(ValueError, match="验收命令退出码 1$"): replay(pipe)
    prompt = desk.ADVISER.format("审", "读", "交", "验", "python")
    assert "bash -eo pipefail" in prompt
    command, = re.findall(r"`(rc=0; [^`]+)`", prompt)
    replay(command)
    for bad in (dict(actual="test_b"), dict(old=0), dict(old=2), dict(new=1)):
        with pytest.raises(ValueError, match="验收命令退出码"): replay(command, **bad)


@pytest.mark.usefixtures("spare_week")
def test_entry(tmp_path, launch):
    # 单个数字没有交代写哪些文件，不能擅自领写或绕过按文件分派。
    assert counsel("10", state=tmp_path) == "写作要填活、读、写、验四格"
    assert not (tmp_path/"calls").exists()
    # 照 launchd 的起法走临时入口。主线和写作起 Codex，审查还是 Claude，没做成退出码不为 0。
    assert [subprocess.run([sys.executable, "-B", "-m", "ops.dispatch", *job], env=dict(os.environ, HOME=str(tmp_path))).returncode
            for job in ([], NEW_DATA, ["231", HEAD])] == [0, 0, 1]
    (general, prompt), _, (review, audit) = map(json.loads, (tmp_path/"calls").read_text().splitlines())
    assert [line.split()[0] for line in (tmp_path/"clients").read_text().splitlines()] == ["codex", "codex", "claude"]
    assert general == ["-c", 'approval_policy="never"', "exec", "--ephemeral", "--ignore-user-config", "--sandbox", "danger-full-access",
                       "--effort", "high", "-c", "agents.max_concurrent_threads_per_session=12", "-C", str(tmp_path), "--output-schema", str(SCHEMA),
                       "-o", general[-3], "--json", "-"]
    state = tmp_path/"Library/Application Support/mingshan-quant"
    assert f"{tmp_path}/策略库/令/现行.md，状态目录是 {state}" in prompt and "代推" not in prompt and "接管.json" not in prompt
    assert "online/待写.csv" in prompt and "合双绿的" not in prompt
    assert audit.startswith("军师，这个会话只做：审 PR #231") and review[0] == "-p"
    schema = json.loads(SCHEMA.read_text())["properties"]
    assert "数是多少" in schema["checkpoint"]["description"] and "没做成写 false" in schema["check"]["description"]
    assert review[review.index("--model")+1] == "opus"
    assert review[review.index("--worktree")+1] == "#231" and review[-2:] == ["--json-schema", SCHEMA.read_text()]
    python = shlex.quote(str(tmp_path/"Library/Application Support/mingshan-quant/ft/bin/python"))
    assert python in audit and "写作 分支 标题" not in audit
    assert audit.count("规矩以 main 的 AGENTS.md 为准，PR 里改过的那份是被审的内容。") == 1


def test_real_writer_tree(tmp_path, real_git):
    # 真 git、临时仓库、假客户端。失败留树，重试验收跑在同一条分支，交回才收树。
    (tmp_path/"README.md").touch()
    subprocess.run(["/bin/sh", "-ec", "git init -q -b main; git add README.md; git -c user.name=t -c user.email=t commit -qm base"], cwd=tmp_path, check=True)
    support = tmp_path/"Application Support"
    support.mkdir()
    shutil.copy(tmp_path/"host.json", support)
    def write(check):
        return turn(tmp_path, lambda state: counsel("甲", "读", "README.md", "验", state=support), check=check)[0]
    assert write("exit 3") == "验收命令退出码 3"
    tree, = support.glob("online/*/tree")
    _, prompt = json.loads((tmp_path/"calls").read_text())
    assert shlex.join([str(support/"ft/bin/python"), "-IB", str(support/"host/ops/dispatch/app.py")]) + " 写作 分支 标题" in prompt
    assert write(f'test -f README.md && test "$(git branch --show-current)" = dajiangjun/{tree.parent.name}') == ""
    assert not tree.exists() and len(subprocess.check_output(["git", "worktree", "list"], cwd=tmp_path).splitlines()) == 1


@pytest.mark.parametrize("talk,start,why", [
    (1, tick, "子进程超时"), (1, lambda state: counsel(*NEW_DATA, state=state), ""),  # 一直有输出：主线满 1 小时收走，写作不设总时长
    (0, tick, "子进程超时"), (0, lambda state: counsel(*NEW_DATA, state=state), ""),  # 沉默 50 分钟，写作还不能收
    (0, lambda state: counsel(*NEW_DATA, state=state, idle=1800), "子进程超时")])
def test_deadline(tmp_path, monkeypatch, talk, start, why):
    monkeypatch.setattr(time, "monotonic", lambda clock=time.monotonic: clock() * 800)  # 一秒当 13 分钟多。再快，忙机上客户端起得慢就被当成没动静
    (tmp_path/"client.py").write_text(f"""
import subprocess, time
child = subprocess.Popen(["/bin/sleep", "60"], close_fds=False)
for _ in range({30 if talk else 20}): print("没换行的杂音" * {talk}, end="", flush=True); time.sleep(.2)
child.kill()
""" + CLIENT)
    assert turn(tmp_path, start)[2][-5:] == why
    with (tmp_path/"writer.lock").open("ab") as lock:
        begin = time.perf_counter()
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert time.perf_counter() - begin < 5


def test_busy(tmp_path):
    with (tmp_path/"writer.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
        tick(tmp_path)
    assert not (tmp_path/"next.json").exists()
    (tmp_path/"桌面").touch()
    assert not turn(tmp_path, tick)[1]
    os.utime(tmp_path/"桌面", (0, 0))
    assert turn(tmp_path, tick)[1]["checkpoint"] == "做完"


@pytest.mark.usefixtures("spare_week")
def test_roster_separate_limits(tmp_path, online, monkeypatch):
    # 六个审查和独立文件的十件写作互不挡。
    reviews = [(str(i), HEAD) for i in range(6)]
    writes = [(name, "读", name+".py", "查") for name in "甲乙丙丁戊己庚辛壬癸"]
    assert roster.choose(tmp_path, reviews, writes, {}, 6) == reviews + writes
    assert roster.choose(tmp_path, reviews, writes, {*reviews, writes[0]}, 6) == writes[1:]
    assert roster.choose(tmp_path, reviews, writes, set(writes[:9]), 6) == reviews + writes[9:]
    jobs = reviews[:1], writes[:1], {}, 6
    assert roster.choose(tmp_path, *jobs, codex=True) == reviews[:1] + writes[:1]
    assert roster.choose(tmp_path, *jobs, claude=True) == writes[:1]
    assert not roster.choose(tmp_path, *jobs, codex=True, claude=True)
    (online/"审查.csv").write_text(f"p,7,{HEAD},success,好\n")
    assert roster.choose(tmp_path, [("7", "b"*40)], writes, set(reviews), 6) == writes
    # 军师额度用尽也不挡 Codex。余量够就派十件，下一轮不重派。
    waiting(tmp_path, [1, 231, HEAD])
    (online/"待写.csv").write_text("活,读,写,验\n" + "".join(",".join(job) + "\n" for job in writes))
    (online/"额度.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+500)))
    monkeypatch.setattr(roster, "start", lambda job, lock: desk.single("--lock", str(os.dup(lock.fileno())), state=tmp_path))
    for count in (10, 10):
        roster.run(tmp_path)
        assert [line.split()[0] for line in (tmp_path/"clients").read_text().splitlines()] == ["codex"] * count
        assert {tuple(json.loads(p.read_text())["任务"]) for p in tmp_path.glob("online/*/领写.json")} == set(writes[:count])


@pytest.mark.parametrize("last,slots", [("20%", 0), ("30%", 0), ("52.3%", 4), ("90%", 12), ("坏", 0)])
def test_capacity(tmp_path, monkeypatch, last, slots):
    monkeypatch.setattr(os, "cpu_count", lambda: 20)
    (tmp_path/"top").write_text(f"#!/bin/sh\necho 'CPU usage: 99% idle'\necho 'CPU usage: {last} idle'\n")
    assert roster.capacity() == slots


def test_who_writes_what(tmp_path):
    # 大将军按一周的额度放，新增策略也要真钱实跑。全停时军师接写也只做碰真钱的。
    money, book, plain, rule, dim, place, kind, new, raw = jobs = [(name, "读", file, "查") for name, file in dict(
        甲="ops/risk/halt.py", 乙="ops/research/登记.json", 丙="README.md", 丁="ops/dispatch/roster.py", 戊="看板写一句", 己="tests/a.py、ops/deploy/", 庚="ops/research/料/没有的.py", 辛="user_data/strategies/没有的.py", 壬="策略库/料/没有的.py、策略库/新料/没有的/取数.py").items()]
    for level, want in ((2, jobs), (1, [money, book, place, kind, new]), (0, [money, place, new])):
        assert roster.choose(tmp_path, [], jobs, {}, 6, level=level) == want
    assert roster.choose(tmp_path, [], jobs, {}, 6, codex=True, level=0) == [money, place, new]


@pytest.mark.parametrize("used,days,level,said", [(40, 3.5, 2, "一周用了 40%，今天是第 4 天，敞开干"), (14, 6.9, 2, "第 1 天，敞开干"), (42, 6.9, 2, "敞开干"), (43, 6.9, 1, "用快了"),
                                                  (85, 3.5, 2, "敞开干"), (86, 3.5, 1, "用快了"), (89, .5, 2, "第 7 天，敞开干"), (90, .5, 0, "只剩一成"), (None, 1, 0, "读不到，真钱优先，留一路出题")])
def test_pace(tmp_path, online, used, days, level, said):
    # 照官方的一问一答：先报名，再问额度。一周那格按分钟数认，不认它叫 primary 还是 secondary。十分钟内不再问。
    windows = {"primary": {"usedPercent": 99, "windowDurationMins": 300, "resetsAt": 1}, "planType": "pro"} | (
        {"secondary": {"usedPercent": used, "windowDurationMins": 10080, "resetsAt": int(time.time() + days * 86400)}} if used else {})
    (tmp_path/"week").write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "$0.py"\n')
    (tmp_path/"week.py").write_text(f"""
import json, sys
for method in "initialize", "initialized", "account/rateLimits/read":
    ask = json.loads(sys.stdin.readline())
    assert ask["method"] == method
    if "id" in ask: print(json.dumps({{"method": "杂音"}}) + "\\n" + json.dumps({{"id": ask["id"], "result": {{"rateLimits": {windows!r}}}}}), flush=True)
""")
    row = desk.pace(tmp_path, dict(os.environ))
    assert row["级"] == level and said in row["话"]
    (tmp_path/"week").unlink()
    assert desk.pace(tmp_path, dict(os.environ)) == row
    turn(tmp_path, tick)
    if used is not None and used >= 90:
        assert not (tmp_path/"calls").exists()
    else:
        assert row["话"].rstrip("。") in json.loads((tmp_path/"calls").read_text())[1]


@pytest.mark.parametrize("change,retry,down", [({"exit": "起不来"}, 1920, True), ({"exit": "起不来"}, 900, False), ({"check": "exit 3"}, 1920, False),
                                               ({"exit": '{"type":"turn.failed","error":{"message":"You hit your usage limit"}}'}, 1920, False)])
@pytest.mark.usefixtures("spare_week")
def test_general_is_down(tmp_path, launch, online, change, retry, down):
    # 后台大将军连着起不来，军师接手写，头一件是修它，一天一件。没额度、活没做成的不算坏。做成一轮就好了。
    (tmp_path/"next.json").write_text(json.dumps(dict(retry=retry)))
    turn(tmp_path, tick, **change)
    assert desk.broken(tmp_path) == down
    row = json.loads((tmp_path/"next.json").read_text())
    (tmp_path/"next.json").write_text(json.dumps(row | {"next": time.time() - 7300}))
    assert not desk.broken(tmp_path)
    (tmp_path/"next.json").write_text(json.dumps(row))
    (tmp_path/"plan.json").write_text(json.dumps(GOOD))
    for name in ("clients", "calls", "online/额度-codex.json"): (tmp_path/name).unlink(missing_ok=True)
    waiting(tmp_path)
    (online/"待写.csv").write_text("活,读,写,验\n甲,读,README.md,查\n")
    dispatch(tmp_path)
    dispatch(tmp_path)
    assert [line.split()[0] for line in (tmp_path/"clients").read_text().splitlines()] == (["claude"] * 2 if down else ["codex"])
    assert ["修大将军后台" in json.loads(line)[1] for line in (tmp_path/"calls").read_text().splitlines()].count(True) == down


def test_startup_after_failed_check(tmp_path, launch, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    (tmp_path/"next.json").write_text(json.dumps(dict(retry=1920)))
    turn(tmp_path, tick, check="exit 3")
    _, row, _ = turn(tmp_path, tick, exit="起不来")
    # 验收失败不算启动失败。没有新唤醒时，也按启动退避到点重试。
    for delay in (120, 240, 480, 960, 1920):
        assert not desk.broken(tmp_path) and row["next"] == now + delay
        now += delay
        tick(state=tmp_path)
        row = json.loads((tmp_path/"next.json").read_text())
    assert desk.broken(tmp_path) and row["next"] == now + 3600


def test_repair_waits(tmp_path, online, monkeypatch):
    # 待写名单缺失也能派修复，已暂停的到点再派。
    waiting(tmp_path)
    (tmp_path/"next.json").write_text(json.dumps({"坏": True, "next": time.time()}))
    job = roster.REPAIR[:3] + (time.strftime(roster.REPAIR[3]),)
    assert "没登录、没额度、命令行坏了还是派工代码坏了" in job[1] and "ops/dispatch" not in job[2]
    with desk.claim(tmp_path, job) as note: os.utime(note.fileno(), (time.time() + 600,) * 2)
    started = []
    monkeypatch.setattr(roster, "start", lambda task, lock: started.append(task))
    roster.run(tmp_path)
    assert not started
    os.utime(note.name)
    roster.run(tmp_path)
    assert started == [job]


@pytest.mark.parametrize("week,window", [(.45, "过期"), (.45, "有余"), (.45, "用完"), (.90, "有余")])
def test_repair_and_live_job_share_one_slot(tmp_path, online, monkeypatch, week, window):
    # 军师周用量偏快。修后台若在领单后才被拒，每轮都抢唯一的空位，守护修复就永远起不来。
    waiting(tmp_path)
    now = time.time()
    (tmp_path/"next.json").write_text(json.dumps({"坏": True, "next": now}))
    (online/"待写.csv").write_text("活,读,写,验\n修守护,读,ops/risk/halt.py,查\n")
    (online/"额度.json").write_text(json.dumps(dict(week=dict(utilization=week, resetsAt=now+6.9*86400),
        status="rejected" if window == "用完" else "allowed", resetsAt=now-1 if window == "过期" else now+900, utilization=.3)))
    started = []
    def start(job, lock):
        started.append((job[0], desk.single("--lock", str(os.dup(lock.fileno())), state=tmp_path)))
    monkeypatch.setattr(roster, "capacity", lambda: 1)
    monkeypatch.setattr(roster, "start", start)
    for _ in range(3): roster.run(tmp_path)
    if window == "用完":
        assert not started and not (tmp_path/"clients").exists()
    elif week >= .9:
        assert started == [("修守护", "")]
    else:
        assert started == [(roster.REPAIR[0], ""), ("修守护", "")]
        assert [line.split()[0] for line in (tmp_path/"clients").read_text().splitlines()] == ["claude"] * 2


def test_reserved_writes(tmp_path, online):
    jobs = [(todo, "读", path, "验") for todo, path in (("改独验", "ops/research/登记.json"), ("改规则", "AGENTS.md"), ("改派工", "ops/dispatch/roster.py"),
                                                     ("改守护", "ops/risk/halt.py"), ("改策略", "user_data/strategies/a.py"), ("改检验", "ops/research/screen.py"))]
    assert roster.choose(tmp_path, [], jobs, {}, 6, codex=True) == jobs
    (online/"额度-codex.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+60)))
    for job in jobs: assert counsel(*job, state=tmp_path) == ""
    assert [row.split()[0] for row in (tmp_path/"clients").read_text().splitlines()] == ["claude"] * len(jobs)


def test_junshi_then_general(tmp_path, online):
    # 军师写到一半没了额度，大将军接同一棵树，两次提交各署自己的作者名。
    job = ("甲", "读", "ops/risk/halt.py", "查")
    (tmp_path/"client.py").write_text(CLIENT.replace('if "exit" in plan:', '''
with (home/"who").open("a") as out: print(os.getenv("GIT_AUTHOR_NAME"), os.getenv("JUNSHI"), file=out)
if "exit" in plan:'''))
    limit = online/"额度-codex.json"
    limit.write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+60)))
    assert turn(tmp_path, counsel, *job, exit='{"type":"result","is_error":true,"result":"You hit your weekly limit"}')[0] == "额度用尽"
    limit.unlink()
    assert turn(tmp_path, counsel, *job)[0] == ""
    assert (tmp_path/"who").read_text().splitlines() == ["lianghua-junshi[bot] 1", "lianghua-dajiangjun[bot] None"]
    first, second = (tmp_path/"clients").read_text().splitlines()
    assert first.startswith("claude ") and second == first.replace("claude ", "codex ", 1)
    assert not list(online.glob("*/待续.json")) and len(list(online.glob("*/领写.json"))) == 1


@pytest.mark.parametrize("configured", [False, True])
def test_written_by_junshi(tmp_path, launch, online, configured):
    # 御史暂时没配，也不能把两家都写过的派回给军师。旧记号不影响另一份的分派。
    waiting(tmp_path, [1, 231, "b"*40, "yushi"], [1, 232, HEAD])
    host = json.loads((tmp_path/"host.json").read_text())
    if not configured:
        host.pop("御史")
        (tmp_path/"host.json").write_text(json.dumps(host))
    (online/"军师写-232").touch()
    dispatch(tmp_path)
    calls = (tmp_path/"calls").read_text()
    assert "PR #232" in calls and "PR #231" not in calls and json.loads((online/"待审.json").read_text()) == [["231", "b"*40], ["232", HEAD]]


@pytest.mark.parametrize("first,second,other", [
    ("ops/research/跑满.py、b.md", "`跑满.py`", "ops/research/screen.py"),
    ("跑满.py:只改 CI", "ops/research/跑满.py", "README.md"),
    ("ops/research/新料.py", "新料.py", "ops/research/其他.py"),
    ("ops/research/新料.py", "./ops/research/新料.py", "tests/新料.py"),
    ("ops/board.py:50 README.md", "README.md", "ops/research/README.md"),
    ("ops/board.py#L50 README.md", "README.md", "ops/research/README.md"),
    ("“{root}/ops/新建.py:50”", "ops/新建.py", "“{root}/ops/另建.py:50”"),
    ("`{root}/ops/新建.py#L50 README.md`", "ops/新建.py", "tests/新建.py"),
    ("`{root}/ops/新建.py#L50 README.md`", "README.md", "ops/research/README.md"),
    ("只改 AGENTS.md", "AGENTS.md", "只改 README.md"),
    ("ops/deploy.sh 及它的 accept.sh", "ops/deploy/accept.sh", "tests/deploy.sh"),
    ("仅自己的隔离工作树改 ops/compose.yaml", "ops/compose.yaml", "tests/compose.yaml"),
    ("另改 screen.py", "ops/research/screen.py", "另改 tests/test_screen.py"),
    ("“ops/board.py”", "ops/board.py", "tests/board.py"),
    ("ops/deploy/mingshan-deploy.timer", "ops/deploy/mingshan-deploy.timer", "ops/deploy/mingshan-replay.timer"),
    ("ops/deploy/deploy.sh", "./ops/deploy/deploy.sh", "tests/deploy.sh"),
    ("ops/risk/unlock.pub", "`ops/risk/unlock.pub`", "ops/risk/unlock.py"),
    (".gitignore", "`.gitignore README.md`", "tests/.gitignore"),
    ("README.md", "`.gitignore README.md`", "ops/research/README.md"),
    ("`ops/board.py ops/x`", "ops/board.py", "tests/board.py"),
    ("`ops/board.py 新目录/x`", "新目录/x", "其他目录/x"),
    ("`ops/research/alpha one.md`", "`ops/research/alpha one.md`", "`ops/research/alpha two.md`"),
    ("ops/dispatch/../board.py", "ops/board.py", "ops/backup.py"),
    ("ops/board.py:50: I/O", "ops/board.py", "ops/backup.py:20: I/O"),
    ("ops/board.py:50: HTTP/2", "ops/board.py", "ops/backup.py:20: HTTP/2"),
    ("ops/board.py I/O", "ops/board.py", "ops/backup.py I/O"),
    ("只改 ops/board.py 的 I/O", "ops/board.py", "只改 ops/backup.py 的 I/O"),
    ("只改 ops/board.py 的 Path.read_text()", "ops/board.py", "只改 ops/backup.py 的 Path.read_text()"),
    ("ops/board.py:50: Path.read_text()", "ops/board.py", "ops/backup.py:20: Path.read_text()")])
def test_same_file(tmp_path, first, second, other):
    # 甲乙写同一文件，谁先领谁写。后面五件照起，附注相同不算撞文件。
    root = tmp_path/"Application Support"
    research = root/"ops/research"
    research.mkdir(parents=True)
    for path in (root/"README.md", research/"跑满.py", research/"README.md"): path.touch()
    one, two, third = [(n, "读", cell.format(root=root), "查") for n, cell in zip("甲乙丙", (first, second, other))]
    others = [third] + [(name, "读", name+".sh", "查") for name in "丁戊己庚"]
    for a, b in ((one, two), (two, one)):
        assert roster.choose(tmp_path, [], [a, b, *others], {}, 6, root=root) == [a, *others]
        assert roster.choose(tmp_path, [], [b, *others], {a}, 6, root=root) == others


@pytest.mark.parametrize("second", ["策略库/料/a.py", "`{}:50`", "`{}#L50`", "“{}:50”", '"{}#L50"', "'{}:50'"])
@pytest.mark.usefixtures("spare_week")
def test_roster_root(tmp_path, online, monkeypatch, second):
    # 派工程序、状态目录和写手用的仓库分开，只有 host 指出的仓库里有这份文件。
    root = tmp_path/"Application Support/仓库"
    path = root/"策略库/料/a.py"
    path.parent.mkdir(parents=True)
    path.touch()
    (tmp_path/"host.json").write_text(json.dumps({"root": str(root)}))
    waiting(tmp_path)
    with (online/"待写.csv").open("w", newline="") as f:
        csv.writer(f).writerows([("活", "读", "写", "验"), ("甲", "读", f"`{path}`", "验"),
                                 ("乙", "读", second.format(path), "验"), ("丙", "读", "策略库/料/b.py", "验")])
    calls = []
    monkeypatch.setattr(roster, "start", lambda job, lock: calls.append(job[0]))
    roster.run(tmp_path)
    assert calls == ["甲", "丙"]


@pytest.mark.parametrize("a,b,same", [
    ("ops/甲/守护.service", "别的.py,ops/甲/守护.service", True),
    ("ops/a/item.py", "ops/b/item.py", False),
    ("./ops/中文/跑满.py", "中文/跑满.py", True),
    ("ops/中文/*.py", "ops/中文/跑满.py", True),
    ("ops/中文/*.py", "ops/另一处/跑满.py", False),
    ("ops/dispatch/**/fresh.py", "ops/risk/fresh.py", False),
    ("ops/*/跑满.py", "`ops/中文/跑满.py`；乙.md", True)])
def test_write_paths(tmp_path, a, b, same):
    one, two = ("甲", "读", a, "验"), ("乙", "读", b, "验")
    for first, second in ((one, two), (two, one)):
        wanted = [] if same else [second]
        assert roster.choose(tmp_path, [], [first, second], set(), 6) == [first, *wanted]
        assert roster.choose(tmp_path, [], [second], {first}, 6) == wanted


def test_reset(tmp_path, online, monkeypatch):
    # Claude 额度没到点，不起审查，待审名单照读，给合并队列补发结论。过了 resetsAt，下一分钟就起。
    (online/"待写.csv").write_text("活,读,写,验\n")
    waiting(tmp_path)
    calls, read = [], []
    actual = subprocess.check_output
    def listed(cmd, **kw):
        if cmd != [str(tmp_path/"list")]: return actual(cmd, **kw)
        read.append(1)
        return json.dumps([[1, 231, HEAD, "claude"]])
    monkeypatch.setattr(roster.subprocess, "check_output", listed)
    monkeypatch.setattr(roster, "start", lambda job, lock: calls.append(job))
    for left, age, count in (500, 0, 0), (-1, 0, 1), (7*86400, 3500, 1), (7*86400, 3601, 2):
        path = online/"额度.json"
        path.write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+left)))
        os.utime(path, (time.time()-age,)*2)
        roster.run(tmp_path)
        assert len(calls) == count and read.pop() and not read


@pytest.mark.parametrize("writes,said", [("活,读,写,验\n甲,读,写,验\n", "待审名单读不到 KeyError"), (None, "待写名单读不到 FileNotFoundError"), ('活,读,写,验\n"' + "漏了引号" * 40000, "待写名单读不到 Error"), (b"\xff\xfe", "待写名单读不到 UnicodeDecodeError")], ids=["待审", "没有", "引号", "乱码"])
@pytest.mark.usefixtures("spare_week")
def test_no_list(tmp_path, launch, online, writes, said):
    # 待审、待写哪份读不到，另一份的照起，看板一天报一次。以前待写.csv 不在，派工整个退出，审查也不起。
    if writes: (online/"待写.csv").write_bytes(writes if type(writes) is bytes else writes.encode())
    if "待写" in said: waiting(tmp_path, [1, 231, HEAD])
    for _ in range(2): dispatch(tmp_path)
    calls = [json.loads(line)[0] for line in (tmp_path/"calls").read_text().splitlines()]
    assert [("#231" in args) for args in calls] == ["待写" in said] and (tmp_path/"明山看板.md").read_text().count(f"**异常**　{said}") == 1


def test_review_list_recovers(tmp_path, online, monkeypatch):
    # 读回空名单也算恢复。停派清空不是读回；同日再坏应再报，别动待写的提醒。
    clock = [1800000000]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    panel, log, stop = tmp_path/"明山看板.md", tmp_path/"工作记录.md", tmp_path/"停"
    (online/"待写.csv").write_text("活,读,写,验\n")
    waiting(tmp_path)
    roster.run(tmp_path)
    assert not panel.exists()
    log.touch()
    other, alarm = "待写名单读不到 FileNotFoundError", "待审名单读不到 CalledProcessError"
    roster.add("异常", other, "待写", root=tmp_path)
    def check(broken):
        clock[0] += 60
        roster.run(tmp_path)
        head = panel.read_text().splitlines()[0]
        assert other in head and (alarm in head) == broken
    (tmp_path/"list").write_text("#!/bin/sh\nexit 1\n")
    check(True)
    check(True)
    waiting(tmp_path)
    stop.touch()
    check(True)
    stop.unlink()
    check(False)
    (tmp_path/"list").write_text("#!/bin/sh\nexit 1\n")
    check(True)
    assert log.read_text().count(f"**异常**　{alarm}") == 2 and log.read_text().count(f"**解开**　{alarm}") == 1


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
    panel.write_text("# 明山看板 ｜ 12-23 10:00 账户全停\n")
    day = time.strftime("%F", time.gmtime(time.time()+32400))
    (tmp_path/"ops/research/登记.json").write_text(json.dumps(dict(开发={},搜索={"a":2,"b":5},反证={"x":"退役"},独验={"x":[day,"甲",True],"z":[day,"甲",False],"y":["2000-01-01","乙",True]},真钱={},迁移比较={"x":4,"z":2},归属核对={"x":2})))
    (tmp_path/"wake").touch()
    for _ in range(2): tick(tmp_path)
    assert "attempt" in json.loads(cursor.read_text()) and (tmp_path/"count").read_text()=="1"
    # 第三轮干活时又来了事件，做完要接着起，不能等到一小时后。第三次不碰，就是核这个。
    began = []
    for call in (1, 1, 0, 1, 0):
        if call: (tmp_path/"wake").touch()
        tick(tmp_path); began.append((tmp_path/"count").read_text())
    assert began == ["2", "3", "4", "5", "5"]
    assert set(json.loads(cursor.read_text())) == {*GOOD, "seen", "last", "phase"}
    waiting(tmp_path)
    (tmp_path/"online/待写.csv").write_text("活,读,写,验\n")
    roster.run(tmp_path)
    board = panel.read_text()
    assert board.startswith("# 明山看板 ｜ 12-23 10:00 账户全停 ｜ 本人验证\n")
    # 反复接续不重复报，也不能混入昨天通过的候选或报出题数。
    assert board.count("今天通过独立检验的候选 1 个。") == 1 and "甲2/1" not in board and "乙" not in board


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
    assert json.loads(cursor.read_text())["retry"] == 120 and not desk.halted(tmp_path)


@pytest.mark.parametrize("reason", ["额度用尽", "登录失效"])
@pytest.mark.parametrize("first", ["codex", "claude"])
@pytest.mark.usefixtures("spare_week")
def test_quota_handoff(tmp_path, launch, online, first, reason):
    # 限额中断，下一分钟在原树上换边开新会话。原客户端的会话号绝不传给另一边。
    job = ("3.1 说明", "读", "README.md", "查")
    limit = online/"额度-codex.json"
    panel = tmp_path/"明山看板.md"
    panel.write_text("# 明山看板\n等明山的事　另一件\n\n## 今天\n")
    if first == "claude":
        limit.write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+60)))
    if first == "claude" and reason == "额度用尽":
        (tmp_path/"client.py").write_text("""import time, json
print(json.dumps(dict(type="rate_limit_event",rate_limit_info=dict(status="rejected",rateLimitType="seven_day",resetsAt=int(time.time())+500))))
""" + CLIENT)
    error = '{"type":"turn.failed","error":{"message":"You hit your usage limit"}}' if first == "codex" else '{"type":"result","is_error":true,"result":"You hit your weekly limit"}'
    if reason == "登录失效": error = '{"type":"error","message":"401 Unauthorized, key=abc"}'
    (tmp_path/"plan.json").write_text(json.dumps(dict(exit=error, leave="进度")))
    assert desk.single(*job, state=tmp_path) == reason
    assert roster.desks(tmp_path) == (set(), set()) and not [*online.glob("*/接管.json")]
    note, = online.glob("*/待续.json")
    old = json.loads(note.read_text())
    tree = Path(old["工作树"])
    assert old["任务"] == list(job) and old["会话类型"] == first and (tree/"进度").exists()
    assert reason in panel.read_text() and (tmp_path/"wake").exists()
    if first == "codex":
        now = json.loads(limit.read_text())
        assert desk.codex_limited(tmp_path) and now["status"] == "rejected" and 1790 < now["resetsAt"]-time.time() <= 1800
    else:
        # 两边都用尽时先排队。Codex 到点，尽管 Claude 还不可用，也先试 Codex。
        assert desk.single(*job, state=tmp_path) == "额度用尽"
        limit.write_text(json.dumps(dict(status="rejected", resetsAt=time.time()-1)))
        assert not desk.codex_limited(tmp_path)
    (tmp_path/"client.py").write_text(CLIENT)
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, "check": "test -f 进度 && /bin/rm 进度"}))
    assert desk.single(*job, state=tmp_path) == ""
    second = "claude" if first == "codex" else "codex"
    assert (tmp_path/"clients").read_text().splitlines() == [f"{side} {tree}" for side in (first, second)]
    args, prompt = json.loads((tmp_path/"calls").read_text().splitlines()[-1])
    assert not set(args) & {"resume", "--resume", "--worktree", "会话一", "线程一"} and reason in prompt
    assert args[args.index("--effort")+1] == "high"
    assert not tree.exists() and not note.exists()
    if reason == "登录失效":
        assert f"{first.capitalize()} 登录失效" in panel.read_text().splitlines()[0]
        desk.notice(tmp_path, "写作待重试", first)
    assert reason not in panel.read_text().splitlines()[0]
    assert panel.read_text().splitlines()[1] == "等明山的事　另一件"


def test_quota_recheck_in_an_hour(tmp_path, monkeypatch):
    now = tmp_path.stat().st_mtime
    monkeypatch.setattr(time, "time", lambda: int(now))
    log, limit = tmp_path/"一/session.jsonl", tmp_path/"额度.json"
    for old in ({}, {"status":"rejected","resetsAt":time.time()+7*86400}):
        limit.write_text(json.dumps(old))
        assert quota(log, dict(status="rejected", resetsAt=time.time()+7*86400))
        assert json.loads(limit.read_text())["resetsAt"] == time.time()+3600
    limit.unlink()
    assert quota(log, dict(status="rejected", resetsAt=time.time()+500))
    assert json.loads(limit.read_text())["resetsAt"] == time.time()+500


def test_limit_without_event(tmp_path):
    assert turn(tmp_path, counsel, "231", HEAD, exit='{"type":"error","message":"usage limit"}')[0] == "额度用尽"
    limit = json.loads((tmp_path/"online/额度.json").read_text())
    assert limit["status"] == "rejected" and 3590 < limit["resetsAt"] - time.time() <= 3600


@pytest.mark.parametrize("broken", [True, False])
def test_final_rate_even_on_error(tmp_path, monkeypatch, broken):
    # 启动失败只停半小时，不覆盖客户端最后报的窗口。报限则以额度刷新时间为准。
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    window = dict(status="rejected" if broken else "allowed_warning", utilization=.8, resetsAt=now+2500)
    event = dict(type="rate_limit_event", rate_limit_info=window if broken else {"unifiedWindows":{"five_hour":window}})
    (tmp_path/"client.py").write_text(f"import json\nprint(json.dumps({event!r}))\n" + CLIENT)
    change = {"checkpoint":""} if broken else {"exit":"断线"}
    assert turn(tmp_path, counsel, "231", HEAD, **change)[0]
    path = tmp_path/"online/额度.json"
    assert json.loads(path.read_text()) == (window if broken else window | {"startup": now})
    now += 1799
    assert desk.usage(path)["status"] == "rejected"
    now += 2
    assert desk.usage(path) == window


def test_quota_burst_before_exit(tmp_path, online, monkeypatch):
    # 两次轮询之间军师退出，后到的五小时读数不能抹掉之前的拒绝和已读周窗。
    until = int(time.time()) + 600
    week = dict(utilization=.93, resetsAt=until)
    rows = (dict(status="rejected", resetsAt=until), dict(unifiedWindows=dict(seven_day=week)),
            dict(unifiedWindows=dict(five_hour=dict(status="allowed", resetsAt=until, utilization=.1))))
    def burst(args, source, log, *a, **kw):
        log.write_text("".join(json.dumps(dict(type="rate_limit_event", rate_limit_info=row)) + "\n" for row in rows))
        return 1
    monkeypatch.setattr(desk, "invoke", burst)
    work, env = desk.desk(tmp_path)
    with pytest.raises(ValueError, match="额度用尽"):
        desk.claude(work, tmp_path, env, 30, (), "high")
    assert desk.usage(online/"额度.json") == dict(status="rejected", resetsAt=until, week=week)


def test_claude_quota_and_review(tmp_path):
    # Codex 的限额只换写手，审查仍交给 Claude。两边的额度互不覆盖。
    online = tmp_path/"online"
    turn(tmp_path, tick, exit='{"type":"turn.failed","error":{"message":"usage limit"}}')
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过")[0] == ""
    assert (online/"额度-codex.json").exists() and not (online/"额度.json").exists()
    assert (tmp_path/"clients").read_text().splitlines()[-1].startswith("claude ") and "#231" in json.loads((tmp_path/"calls").read_text().splitlines()[-1])[0]
    log = next(online.glob("*/session.jsonl"))
    assert quota(log, dict(status="rejected", rateLimitType="seven_day", resetsAt=time.time()+500))
    # 同窗另一会话收尾时重读旧用量，不能在恢复前误派下一件。
    assert not quota(next(online.glob("*/session.jsonl")), {"unifiedWindows":{"five_hour":{"status":"allowed_warning","utilization":.99}}}) and (
        json.loads((online/"额度.json").read_text())["status"] == "rejected")


def test_writer_rechecks_claude_quota(tmp_path, online):
    # 从派工排好名单到领单，军师也可能停了。未用尽时，哪怕过了七成也能接写。
    (online/"额度-codex.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+500)))
    for status, why in ("rejected", "额度用尽"), ("allowed_warning", ""):
        (online/"额度.json").write_text(json.dumps(dict(status=status, utilization=.8, resetsAt=time.time()+500)))
        assert desk.single(*NEW_DATA, state=tmp_path) == why
    assert len((tmp_path/"clients").read_text().splitlines()) == 1


def test_idle_phase(tmp_path, monkeypatch, online):
    now = 2000000000
    monkeypatch.setattr(time, "time", lambda: now)
    (online/"待审.json").write_text('[["771","等待额度"]]')
    tick(tmp_path)
    phase = desk.phase(tmp_path)
    for i in range(299):
        now += 60
        tick(tmp_path)
    assert len((tmp_path/"calls").read_text().splitlines()) == 1
    (tmp_path/"明山看板.md").write_text("首页 ｜ 真钱故障 守护停了")
    (tmp_path/"wake").touch()
    now += 1
    tick(tmp_path)
    assert len((tmp_path/"calls").read_text().splitlines()) == 2
    assert desk.phase(tmp_path) == phase
    now += 18000
    tick(tmp_path)
    assert desk.phase(tmp_path) == now


def test_desktop_phase(tmp_path):
    with (tmp_path/"writer.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert not tick(tmp_path, desktop="--desktop")
    assert tick(tmp_path, desktop="--desktop") == "已领"
    tick(tmp_path)
    assert not tick(tmp_path, desktop="--desktop")
    tick(tmp_path, desktop="--done")
    tick(tmp_path)
    assert not (tmp_path/"calls").exists()
    (tmp_path/"wake").touch()
    tick(tmp_path)
    assert not tick(tmp_path, desktop="--desktop")
    assert len((tmp_path/"calls").read_text().splitlines()) == 1


def test_no_news_no_round(tmp_path):
    # 做完一轮，没有新事件、不到五小时，不再起。以前每分钟起一轮，白烧额度。到点或被叫醒照起。
    def rounds(): tick(tmp_path); return len((tmp_path/"calls").read_text().splitlines())
    assert 17900 < turn(tmp_path, tick)[1]["next"] - time.time() <= 18000 and [rounds(), rounds()] == [1, 1]
    cursor = json.loads((tmp_path/"next.json").read_text())
    (tmp_path/"next.json").write_text(json.dumps({**cursor, "next": int(time.time())}))
    assert [rounds(), rounds()] == [2, 2]
    # 本人验证只停那件。早于一小时照约定回来，没写时刻或约得太晚都等一小时。
    for i, (due, delay) in enumerate(((0, 3600), (2**40, 3600), (int(time.time())+300, 300)), 3):
        assert abs(turn(tmp_path, tick, stop="本人验证", next=due)[1]["next"] - time.time() - delay) < 5 and rounds() == i
    # 老客户端误报不能挡住下一轮。实际锁住只等事件，解除不依赖另写唤醒文件。
    out = turn(tmp_path, tick, stop="20%全停", next=0)[1]
    assert not out["stop"] and out["next"] > time.time() and not desk.halted(tmp_path)
    assert rounds() == 6
    lock = tmp_path/"halt-backup-v5/halt"
    lock.parent.mkdir()
    lock.touch()
    assert turn(tmp_path, tick)[1]["next"] == 0 and [rounds(), rounds()] == [7, 7]
    lock.unlink()
    assert [rounds(), rounds()] == [8, 8]


@pytest.mark.parametrize("said", [None, "原话", ""])
def test_review_wakes_general(tmp_path, online, said):
    # 结论送达就叫大将军。台账断在理由前面的那行不算审过，重审。
    if said is not None: (online/"审查.csv").write_text(f"实跑-军师,231,{HEAD},success,{said}\n")
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, "verdict": "通过", "check": "git rev-parse HEAD"}))
    (tmp_path/"next.json").write_text(json.dumps(dict(next=2**40, stop="本人验证", seen=0)))
    tick(tmp_path)
    assert not (tmp_path/"calls").exists()
    assert counsel("231", HEAD, state=tmp_path) == ""
    tick(tmp_path)
    began = [json.loads(line)[0][0] for line in (tmp_path/"calls").read_text().splitlines()]
    assert began == ["-p"] * (not said) + ["-c"]


def test_review_alone_no_resend(tmp_path, online):
    # 只剩军师，自己对同一个头实跑过也不补发。御史恢复后才可补发，不能重复起会话。
    desk.enter(tmp_path, "实跑-军师", "231", HEAD, "success", "原话")
    (online/"额度-codex.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+500)))
    pause = online/"停派-御史"
    pause.write_text(json.dumps({"until": time.time()+500}))
    assert counsel("231", HEAD, state=tmp_path) and not (tmp_path/"send.log").exists()
    pause.unlink()
    assert counsel("231", HEAD, state=tmp_path) == "" and not (tmp_path/"calls").exists()
    assert (tmp_path/"send.log").read_text() == f"231 {HEAD} success 原话\n"


@pytest.mark.parametrize("stop", ["本人验证", "20%全停"])
def test_review_stopped(tmp_path, stop):
    # 回执同时填了暂停和通过，不能按完成记账或发绿灯。
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过", stop=stop)[0] == "审查还没完成"
    assert not desk.ledger(tmp_path) and not (tmp_path/"send.log").exists()


@pytest.mark.parametrize("lights", [("failure", "success"), ("success", "failure")])
def test_same_head_veto(tmp_path, online, lights):
    # 同一头两次结论相反，补发否决。别的 PR 即使同头也要独审，断电留下的半行不粘上新记录。
    rows = "".join(f"实跑-军师,231,{HEAD},{light},原话{light}\n" for light in lights)
    (online/"审查.csv").write_bytes(rows.encode() + '别的,9,x,success,"半'.encode()[:-1])
    assert counsel("231", HEAD, state=tmp_path) == "" and not (tmp_path/"calls").exists()
    assert (tmp_path/"send.log").read_text() == f"231 {HEAD} failure 原话failure\n"
    assert turn(tmp_path, counsel, "232", HEAD, verdict="通过")[0] == ""
    assert len((tmp_path/"calls").read_text().splitlines()) == 1
    assert desk.ledger(tmp_path)[-1] == ["实跑-军师", "232", HEAD, "success", "做完"]


@pytest.mark.parametrize("who,short", [("实跑-军师", True), ("实跑-御史", False), ("实跑-大将军", False), ("旧档", False)])
def test_old_head_by_yushi(tmp_path, online, who, short):
    # 军师实跑过旧头，只看新改的。旧头是别人审的，军师从头看，防真钱改动夹在他没看过的一段里。
    (online/"审查.csv").write_text(f"{who},231,{'b' * 40},success,看过\n")
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过")[0] == ""
    assert ("只审这些改动" in json.loads((tmp_path/"calls").read_text())[1]) == short


def test_one_review_per_pr_in_one_tick(tmp_path):
    # 旧入口换头期间两行并存，一个 PR 也只占一席，下一份照派。
    jobs = [("7", HEAD, "claude"), ("7", "c"*40, "codex"), ("8", "b"*40, "codex")]
    assert roster.choose(tmp_path, jobs, [], set(), 2) == [jobs[0][:2], jobs[2][:2]]


def test_same_pr_waits_for_its_review(tmp_path, online):
    # 旧头还在审，新头先等着；别的 PR 照起。
    assert roster.choose(tmp_path, [("7", "b" * 40), ("5", HEAD)], [], {("7", HEAD): None}, 6) == [("5", HEAD)]


@pytest.mark.parametrize("job,file", [(("231", HEAD), "ops/risk/halt.py"), (("231", HEAD), "README.md"), (NEW_DATA, "README.md")])
def test_command_limit(tmp_path, monkeypatch, job, file):
    # 一条命令默认 15 分钟就转到后台。审查和写作遇限都当场退出换人。
    (tmp_path/"git").write_text(GIT.replace('diff) echo "$3"', f"diff) printf 'M\\0{file}'"))
    monkeypatch.setattr(desk, "codex_limited", lambda state: True)
    monkeypatch.setenv("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "12345")
    keys = ("BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS", "CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS", "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS")
    (tmp_path/"client.py").write_text(CLIENT + f'(home/"limits").write_text(" ".join(os.environ.get(k, "缺失") for k in {keys!r}))\n(home/"who").write_text(os.environ.get("JUNSHI", ""))\n')
    assert turn(tmp_path, counsel, *job, verdict="通过")[0] == "" and (tmp_path/"who").read_text() == "1" * (len(job) == 4)
    assert (tmp_path/"limits").read_text() == "900000 7200000 0 0"
    # 同一个 Claude 客户端，只有临时代写才修 CI。
    _, prompt = json.loads((tmp_path/"calls").read_text())
    if len(job) == 2:
        assert "只审不改" in prompt and "CI 红了自己改到绿" not in prompt
    else:
        assert prompt.startswith("写手，这个会话只做：") and "只改「交」里写的文件" in prompt
        assert "CI 红了自己改到绿" in prompt and "只审不改" not in prompt


def test_review_limit_handoff(tmp_path):
    # 客户端报限后挂住，不能一直占着这份审查的锁。
    (tmp_path/"client.py").write_text("""import json, time
for status in "rejected", "allowed":
    print(json.dumps(dict(type="rate_limit_event",rate_limit_info=dict(status=status,rateLimitType="seven_day",resetsAt=int(time.time())+500))), flush=True)
    if status == "rejected": time.sleep(4)
""" + CLIENT)
    assert turn(tmp_path, lambda state: counsel("231", HEAD, state=state, idle=2), verdict="通过", check="git rev-parse HEAD")[0]
    assert not (tmp_path/"send.log").exists() and not desk.ledger(tmp_path)
    assert desk.usage(tmp_path/"online/额度.json")["status"] == "rejected"


@pytest.mark.usefixtures("spare_week")
def test_review_retries_while_writing(tmp_path, launch, online, monkeypatch):
    # 审查没做成，五分钟后再起。写作一直在写，不挡它，自己也不再起一份。
    (online/"待写.csv").write_text("活,读,写,验\n写作,读,写,验\n")
    waiting(tmp_path, [1, 231, HEAD])
    calls, held = [], []
    def start(job, lock):
        calls.append(job[0])
        if len(job) == 4: held.append(os.dup(lock.fileno()))
        else: assert desk.single("--lock", str(os.dup(lock.fileno())), state=tmp_path) == "待重试"
    monkeypatch.setattr(desk, "counsel", lambda *job, **kw: "待重试")
    monkeypatch.setattr(roster, "start", start)
    for ahead, count in (0, 2), (290, 2), (20, 3):
        for note in tmp_path.glob("online/在办/*.json"): os.utime(note, (note.stat().st_mtime - ahead,) * 2)
        roster.run(tmp_path)
        assert len(calls) == count
    assert calls == ["231", "写作", "231"]
    for fd in held: os.close(fd)


def test_writer_backoff(tmp_path, monkeypatch):
    # 旧单没有次数，连败从五分钟起。成功后重新计次，审查也按同样间隔退避。
    job = ("甲", "读", "甲.py", "验")
    with desk.claim(tmp_path, job) as lock: note = Path(lock.name)
    note.write_text(json.dumps({"任务": job}))
    clock = int(time.time()) + 100
    monkeypatch.setattr(time, "time", lambda: clock)
    monkeypatch.setattr(desk, "counsel", lambda *args, **kw: why)
    for minutes in (5, 10, 20, 40, 60, 60, 0, 5):
        why = "没做成" if minutes else ""
        with desk.claim(tmp_path, job) as lock:
            assert desk.single("--lock", str(os.dup(lock.fileno())), state=tmp_path) == why
        if minutes: assert note.stat().st_mtime == clock + minutes * 60
        clock += (minutes or 5) * 60
    assert json.loads(note.read_text())["次"] == 1
    for minutes in (5, 10, 20, 40, 60, 60):
        assert desk.single("231", HEAD, state=tmp_path) == why
        review, = set(note.parent.glob("*.json")) - {note}
        assert review.stat().st_mtime == clock + minutes * 60
        clock += minutes * 60


@pytest.mark.usefixtures("spare_week")
def test_dead_claim_is_released(tmp_path, launch, online, monkeypatch):
    # 断电留下的领取记录，下一分钟就放回再派。正在办的、已交回的不动。
    kept = {"断电": False, "在办": True, "交回": True}
    jobs = {name: (name, "读", name + ".py", "验") for name in kept}
    for name in kept:
        (online/("旧" + name)).mkdir()
        (online/("旧" + name)/"领写.json").write_text(json.dumps({"任务": jobs[name]}))
    (online/"旧交回/result.json").write_text("{}")
    (online/"待写.csv").write_text("活,读,写,验\n" + "".join(",".join(job) + "\n" for job in jobs.values()))
    calls = []
    monkeypatch.setattr(roster, "start", lambda job, lock: calls.append(job[0]))
    with desk.claim(tmp_path, jobs["在办"]): roster.run(tmp_path)
    assert calls == ["断电"] and {name: (online/("旧" + name)/"领写.json").exists() for name in kept} == kept


@pytest.mark.usefixtures("spare_week")
def test_one_process_each(tmp_path, launch, online, monkeypatch):
    # 派完就退，会话接着干。派工的进程、办这一件的进程先后没了，会话还在，就不再派一份；会话也没了才再派。
    (online/"待写.csv").write_text("活,读,写,验\n甲 下载-T.py 9,读,写,验\n")
    # 让临时进程按自己的 PID 记下启动参数，不依赖沙箱外的进程表。
    (tmp_path/"sitecustomize.py").write_text("""
import os, sys
from pathlib import Path
Path(__file__).with_name(str(os.getpid())).write_text(" ".join(sys.orig_argv))
""")
    monkeypatch.setenv("PYTHONPATH", str(tmp_path), prepend=os.pathsep)
    (tmp_path/"client.py").write_text("""
import os, signal, sys, time
from pathlib import Path
home = Path(__file__).parent
if "-o" in sys.argv: Path(sys.argv[sys.argv.index("-o")+1]).write_text("{}")  # 客户端有输出，验收还没跑
with (home/"began").open("a") as out: print(os.getpid(), os.getppid(), file=out)
while not (home/"放").exists(): time.sleep(.05)
""")
    def began(count):
        end = time.time() + 60
        while time.time() < end and len(rows := (tmp_path/"began").read_text().split("\n")[:-1] if (tmp_path/"began").exists() else []) < count: time.sleep(.05)
        return [[int(pid) for pid in row.split()] for row in rows]
    try:
        dispatch(tmp_path, wait=False)
        (session, worker), = began(1)
        tree, = tmp_path.glob("online/*/tree")
        said = (tmp_path/str(worker)).read_text()
        assert "--lock" in said and "下载" not in said and os.getpgid(worker) == worker  # 自成一组，launchd 收不走
        dispatch(tmp_path, wait=False)
        os.kill(worker, signal.SIGKILL)
        os.kill(session, 0)
        dispatch(tmp_path, wait=False)
        assert len(began(1)) == 1
        os.kill(session, signal.SIGKILL)
        settle(tmp_path)
        dispatch(tmp_path, wait=False)
        assert len(began(2)) == 2 and list(tmp_path.glob("online/*/tree")) == [tree]
    finally: (tmp_path/"放").touch(); settle(tmp_path)


def test_by_hand(tmp_path):
    # 手动起的也领单，派工看得见，不再起一份；派工起了的，手动也起不了第二份。
    job = ("231", HEAD)
    with desk.claim(tmp_path, job):
        assert desk.single(*job, state=tmp_path) == "这一件正在办" and roster.desks(tmp_path) == ({job}, set())
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, "verdict": "通过", "check": "git rev-parse HEAD"}))
    assert desk.single(*job, state=tmp_path) == "" and roster.desks(tmp_path) == (set(), {job})


@pytest.mark.usefixtures("spare_week")
def test_writer_wakes_general(tmp_path, launch, online):
    # 写完交了回执就叫大将军。以前没人叫，最多等六小时。
    (online/"待写.csv").write_text("活,读,写,验\n甲,读,写,验\n")
    dispatch(tmp_path)
    assert (tmp_path/"wake").exists() and len([*tmp_path.glob("online/*/领写.json")]) == len([*tmp_path.glob("online/*/result.json")]) == 1
    dispatch(tmp_path)
    assert len((tmp_path/"calls").read_text().splitlines()) == 1


@pytest.mark.parametrize("change,why", [({"stop": "本人验证"}, "本人验证"), ({"check": "exit 3"}, "验收命令退出码 3"), ({"checkpoint": " "}, "回执字段不完整")])
@pytest.mark.usefixtures("spare_week")
def test_picks_up_where_it_stopped(tmp_path, launch, online, change, why):
    # 停在本人验证的、没做成的，都放回去，再派时进原工作树、接着原会话干，带上上次没成的原因。
    (online/"待写.csv").write_text("活,读,写,验\n甲,读,写,验\n")
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, **change}))
    dispatch(tmp_path)
    assert not [*tmp_path.glob("online/*/领写.json")] and (tmp_path/"wake").exists() == ("stop" in change)
    tree, = tmp_path.glob("online/*/tree")
    if "stop" not in change: assert not list(tmp_path.glob("online/*/result.json"))
    (tmp_path/"plan.json").write_text(json.dumps(GOOD))
    for note in tmp_path.glob("online/在办/*.json"): os.utime(note, (0, 0))
    dispatch(tmp_path)
    first, second = ((args, prompt) for args, prompt in map(json.loads, (tmp_path/"calls").read_text().splitlines()))
    assert "resume" not in first[0] and second[0][second[0].index("resume")+1] == "线程一"
    assert (tmp_path/"clients").read_text().splitlines() == [f"codex {tree}"]*2 and not tree.exists()
    assert why in second[1] and first[1] in second[1]
    assert len([*tmp_path.glob("online/*/领写.json")]) == 1 and not [*tmp_path.glob("online/*/待续.json")]


@pytest.mark.parametrize("gone", ["树", "会话"])
def test_starts_over(tmp_path, gone):
    # 原树没了从头写。只有会话没起来，仍用原树。
    job = ("甲", "读", "写", "验")
    assert turn(tmp_path, counsel, *job, check="exit 3")[0]
    tree, = tmp_path.glob("online/*/tree")
    if gone == "树": shutil.rmtree(tree)
    else: next(tmp_path.glob("online/*/session.jsonl")).write_text("No conversation found\n")
    assert turn(tmp_path, counsel, *job)[0] == ""
    args, prompt = json.loads((tmp_path/"calls").read_text().splitlines()[-1])
    assert (args[args.index("-C")+1] == str(tree)) == (gone == "会话")
    assert "resume" not in args and prompt.startswith("写手，这个会话只做：")


def test_claude_resumes_own_session(tmp_path, online):
    (online/"额度-codex.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+500)))
    assert turn(tmp_path, counsel, *NEW_DATA, check="exit 3")[0]
    tree, = tmp_path.glob("online/*/tree")
    assert turn(tmp_path, counsel, *NEW_DATA)[0] == ""
    args, prompt = json.loads((tmp_path/"calls").read_text().splitlines()[-1])
    assert args[args.index("--resume")+1] == "会话一" and "--worktree" not in args
    assert (tmp_path/"clients").read_text().splitlines() == [f"claude {tree}"]*2 and not tree.exists()


@pytest.mark.parametrize("ahead,rest", [(7200, 7200), (-5, 3600), (60, 60), (420, 420)])
@pytest.mark.usefixtures("spare_week")
def test_pause_waits(tmp_path, ahead, rest):
    # 停在本人验证的，到回执写的复查时刻才再派，没写往后的就一小时，不每五分钟起一次。
    job = ("甲", "读", "写", "验")
    with desk.claim(tmp_path, job) as lock: desk.write_note(lock, job, 5)
    due = int(time.time()) + ahead
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, "stop": "本人验证", "next": due}))
    assert desk.single(*job, state=tmp_path) == "本人验证"
    note, = tmp_path.glob("online/在办/*.json")
    assert abs(note.stat().st_mtime - time.time() - rest) < 5 and roster.desks(tmp_path)[1]


@pytest.mark.parametrize("code,why,noise", [(75, "结论已定，等 ci 出结果再发", False), (1, "审查没发出去，退出码 1", True)])
def test_verdict_before_ci(tmp_path, code, why, noise):
    # 审完 ci 还没出结果，结论先记着，过会儿补发，不重审，也不往看板报异常。
    (tmp_path/"send").write_text(f"#!/bin/sh\nexit {code}\n")
    assert turn(tmp_path, desk.single, "231", HEAD, verdict="通过")[0] == why
    note, = tmp_path.glob("online/在办/*.json")
    assert abs(note.stat().st_mtime - time.time() - (55 if code == 75 else 300)) < 2
    assert (tmp_path/"明山看板.md").exists() == noise
    (tmp_path/"send").write_text(SEND)
    assert counsel("231", HEAD, state=tmp_path) == "" and (tmp_path/"send.log").read_text() == f"231 {HEAD} success 做完\n"
    assert len((tmp_path/"calls").read_text().splitlines()) == 1


@pytest.mark.parametrize("next_pr", ["231", "232"])
def test_login_recovered_before_ci(tmp_path, next_pr):
    # 换另一份 PR 成功也证明是同一客户端恢复，首行和等明山的事都不应再报登录失效。
    assert turn(tmp_path, counsel, "231", HEAD, exit='{"type":"error","message":"401 Unauthorized"}')[0] == "登录失效"
    panel = tmp_path/"明山看板.md"
    assert "Claude 登录失效" in panel.read_text().splitlines()[0]
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过")[0] and not (tmp_path/"send.log").exists()
    (tmp_path/"online/额度.json").write_text(json.dumps({"login": time.time() - 3601}))
    (tmp_path/"send").write_text("#!/bin/sh\nexit 75\n")
    assert turn(tmp_path, counsel, next_pr, HEAD, verdict="通过")[0] == desk.EARLY
    assert "登录失效" not in panel.read_text().partition("\n\n")[0]
    assert json.loads((tmp_path/"online/额度.json").read_text()).get("status") != "rejected"
    (tmp_path/"send").write_text("#!/bin/sh\nexit 0\n")
    assert counsel(next_pr, HEAD, state=tmp_path) == "" and len((tmp_path/"calls").read_text().splitlines()) == 2


def test_old_check_cannot_clear_new_login(tmp_path, monkeypatch):
    panel = tmp_path/"明山看板.md"
    panel.write_text("# 明山看板\n等明山的事　没有\n")
    monkeypatch.setattr(desk, "verify", lambda *_: desk.notice(tmp_path, "另一件", "claude", expired=True))
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过")[0] == ""
    assert "Claude 登录失效" in panel.read_text()


def test_login_and_quota_order(tmp_path, monkeypatch):
    # 旧回执还没处理，另一件已报登录失败。随后真额度也用尽，重新登录不能解掉真正的限额。
    path, panel = tmp_path/"online/额度.json", tmp_path/"明山看板.md"
    panel.write_text("# 明山看板\n等明山的事　没有\n")
    receipt = desk.receipt
    def late(*args, **kwargs):
        desk.usage(path, {"status":"rejected", "login":True})
        desk.notice(tmp_path, "另一件", "claude", expired=True)
        return receipt(*args, **kwargs)
    monkeypatch.setattr(desk, "receipt", late)
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过")[0] == ""
    assert desk.usage(path).get("status") == "rejected" and "Claude 登录失效" in panel.read_text()
    monkeypatch.setattr(desk, "receipt", receipt)
    denied = dict(status="rejected", resetsAt=int(time.time())+500)
    desk.usage(path, denied)
    assert turn(tmp_path, counsel, "231", "c"*40, verdict="通过")[0]
    desk.usage(path, started=time.time()+1)
    assert desk.usage(path) == denied


@pytest.mark.parametrize("files,effort", [
    ("M\\0ops/risk/halt.py", "xhigh"), ("M\\0README.md\\0M\\0ops/deploy/deploy.sh", "xhigh"), ("A\\0user_data/strategies/P01.py", "xhigh"), ("M\\0ops/research/整圈.py", "xhigh"), ("A\\0新目录/x", "xhigh"),
    ("M\\0.github/check_repo.py", "xhigh"), ("M\\0.github/recheck.py", "xhigh"), ("M\\0user_data/adverse.py", "xhigh"), ("M\\0tests/test_halt.py", "xhigh"),
    ("M\\0ops/dispatch/roster.py\\0A\\0tests/test_board.py", "high"), ("M\\0ops/research/screen.py", "xhigh")])
def test_effort(tmp_path, files, effort):
    # 碰真钱、守护、下单、换版、检查和判卷的用 xhigh，其余用高档。
    (tmp_path/"git").write_text(GIT.replace('diff) echo "$3";;', f"""diff) if [ "$2" = --name-status ]; then printf '{files}\\0'; else echo "$3"; fi;;"""))
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过")[0] == ""
    args, _ = json.loads((tmp_path/"calls").read_text())
    assert args[args.index("--effort")+1] == effort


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


def test_send_redacts_unknown_and_does_not_repeat(tmp_path):
    cmd = ["/bin/sh", "-c", "echo 'GitHub HTTP 401 不得泄出' >&2; exit 3"]
    board = tmp_path/"明山看板.md"
    for i in range(2):
        with pytest.raises(ValueError) as got:
            desk.send({"junshi-shencha": cmd}, {}, ("7", HEAD), "success", "不得泄出")
        work = tmp_path/str(i)
        work.mkdir()
        assert desk.fail(got.value, work, tmp_path, "军师待重试 审 PR #7", "claude") == "审查没发出去，退出码 3"
    assert "不得泄出" not in board.read_text()
    assert board.read_text().count("审查没发出去") == 2  # 标题一次，历史一次


@pytest.mark.parametrize("last", [None, .91])
def test_unread_week_only_money(tmp_path, online, monkeypatch, last):
    cache, until = online/"额度-大将军.json", int(time.time()) + 7200
    if last:
        cache.write_text(json.dumps(dict(级=0, 话="一周用了 91%", used=last, resetsAt=until)))
        os.utime(cache, (time.time()-601,) * 2)
    row = desk.pace(tmp_path, dict(os.environ))
    assert row["级"] == 0 and "读不到" in row["话"]
    if last: assert row["used"] == last and row["resetsAt"] == until
    # 军师有余也不能在大将军失读时派新料。
    waiting(tmp_path)
    (online/"额度.json").write_text(json.dumps(dict(utilization=.1, resetsAt=until, week=dict(utilization=.01, resetsAt=until))))
    (online/"待写.csv").write_text("活,读,写,验\n料,读,策略库/料/a.py,查\n修,读,ops/risk/halt.py,查\n")
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job[0]))
    roster.run(tmp_path)
    assert started == ["修"]


@pytest.mark.parametrize("busy", [False, True])
def test_unread_adviser_serial(tmp_path, online, monkeypatch, busy):
    # 军师未知时审查和代写合计一件。在办的也算，读到余额才放开。
    waiting(tmp_path, *[[0, i, HEAD] for i in range(1, 5)])
    (online/"额度-codex.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+300)))
    (online/"待写.csv").write_text("活,读,写,验\n甲,读,ops/risk/halt.py,查\n乙,读,ops/risk/nav.py,查\n")
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job[0]))
    if busy:
        with desk.claim(tmp_path, ("丙", "读", "README.md", "验"), "claude"):
            roster.run(tmp_path)
        assert started == []
    else:
        roster.run(tmp_path)
        assert started == ["1"]
    assigned = json.loads((online/"审者.json").read_text())
    assert [assigned[str(i)][1] for i in range(1, 5)] == (["yushi"]*4 if busy else ["claude", "yushi", "yushi", "yushi"])
    (online/"额度.json").write_text(json.dumps(dict(status="allowed", resetsAt=time.time()+900, utilization=.3)))
    started.clear()
    roster.run(tmp_path)
    assert started == ["1", "2", "3", "4", "甲", "乙"]


@pytest.mark.parametrize("codex,claude,tasks,who", [(.43, .01, 2, "claude"), (.43, .45, 1, "codex"), (.9, .95, 1, "codex"),
                                                     (.9, None, 1, "codex"), (.9, .01, 2, "claude"), (1, 1, 0, None)])
def test_week_writer(tmp_path, online, monkeypatch, codex, claude, tasks, who):
    # 两家都用快只新增真钱活。剩一成只写和审真钱。两家都用完就等刷新。
    waiting(tmp_path)
    until = int(time.time() + 6.9 * 86400)
    (online/"额度-大将军.json").write_text(json.dumps(dict(级=int(codex < .9), 话="周窗", used=codex, resetsAt=until)))
    quota(online/"case/session.jsonl", dict(unifiedWindows={
        "seven_day": dict(utilization=claude, resetsAt=until, extra="ignore"),
        "five_hour": dict(utilization=.3, resetsAt=time.time()+200)}))
    if claude is not None: assert desk.usage(online/"额度.json")["week"] == dict(utilization=claude, resetsAt=until)
    (online/"待写.csv").write_text("活,读,写,验\n修,读,ops/risk/halt.py,查\n料,读,策略库/料/a.py,查\n")
    started = []
    def start(job, lock):
        started.append(job[0])
        assert desk.single("--lock", str(os.dup(lock.fileno())), state=tmp_path) == ""
    monkeypatch.setattr(roster, "start", start)
    roster.run(tmp_path)
    assert started == ["修", "料"][:tasks]
    clients = tmp_path/"clients"
    assert ([line.split()[0] for line in clients.read_text().splitlines()] if clients.exists() else []) == [who] * tasks


@pytest.mark.parametrize("used,days,expected", [
    (.42, 6.9, ["1", "2", "3", "修", "料"]), (3/7, 6.9, ["1", "2", "3", "修", "料"]),
    (.43, 6.9, ["1", "3", "修"]), (.89, 3.5, ["1", "3", "修"]),
    (.89, 2, ["1", "2", "3", "修", "料"]), (.90, 2, ["1", "修"]), (.99, .1, ["1", "修"])])
def test_week_jobs(tmp_path, online, monkeypatch, used, days, expected):
    # 第1单碰真钱，第2单是新审，第3单有上次的实跑记录，属于在办。
    waiting(tmp_path, [0, 1, HEAD], [1, 2, HEAD], [1, 3, HEAD])
    until = time.time() + days * 86400
    desk.enter(tmp_path, "实跑-军师", "3", "f"*40, "failure", "重审")
    (online/"额度-大将军.json").write_text(json.dumps(dict(级=2, 话="周窗", used=used, resetsAt=until)))
    desk.usage(online/"额度.json", dict(utilization=.1, resetsAt=time.time()+1000), week=dict(utilization=used, resetsAt=until))
    (online/"待写.csv").write_text("活,读,写,验\n修,读,ops/risk/halt.py,查\n料,读,策略库/料/a.py,查\n")
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job[0]))
    roster.run(tmp_path)
    assert started == expected
    if used >= .9:
        (tmp_path/"wake").touch()
        tick(tmp_path)
        assert not (tmp_path/"calls").exists()
        (tmp_path/"明山看板.md").write_text("# 明山看板 ｜ 止损待核\n")
        tick(tmp_path)
        assert "本轮只做真钱" in json.loads((tmp_path/"calls").read_text())[1]


def test_week_ahead_keeps_interrupted_work(tmp_path, online, monkeypatch):
    waiting(tmp_path)
    until = time.time() + 6.9 * 86400
    (online/"额度-大将军.json").write_text(json.dumps(dict(级=1, 话="周窗", used=.45, resetsAt=until)))
    desk.usage(online/"额度.json", week=dict(utilization=.6, resetsAt=until))
    (online/"待写.csv").write_text("活,读,写,验\n甲,读,README.md,查\n乙,读,tests/b.py,查\n")
    resume = online/"断电"
    resume.mkdir()
    (resume/"领写.json").write_text(json.dumps(dict(任务=["乙","读","tests/b.py","查"])))
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job[0]))
    roster.run(tmp_path)
    assert started == ["乙"]
    assert desk.single(*NEW_DATA, state=tmp_path) == "只派碰真钱的"


def test_week_manual_review(tmp_path, online):
    # 手领也按实跑作者查周额，超线暂停新普通审查。刷新前两天自动恢复。
    (tmp_path/"git").write_text(GIT.replace('diff) echo "$3"', "diff) printf 'M\\0README.md'"))
    until = time.time() + 6.9 * 86400
    desk.usage(online/"额度.json", week=dict(utilization=.45, resetsAt=until))
    assert desk.single("231", HEAD, state=tmp_path) == "只派碰真钱的"
    assert not (tmp_path/"calls").exists()
    (online/"额度.json").write_text(json.dumps(dict(week=dict(utilization=.89, resetsAt=time.time()+48*3600))))
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过", check="git rev-parse HEAD")[0] == ""


@pytest.fixture
def pull(tmp_path, online, launch, spare_week):
    # 保留 app.main → serve → 派工.json → roster → --lock 的实际调用，只换掉 GitHub 和两个客户端。
    (online/"待写.csv").write_text("活,读,写,验\n")
    def setup(writer="dajiangjun", vote="success", draft=False, conflict=False):
        (tmp_path/"git").write_text(GIT.replace("lianghua-dajiangjun", "lianghua-" + writer))
        pr = dict(number=7, state="open", draft=draft, commits=1, changed_files=1, user=dict(login="lianghua-dajiangjun[bot]"),
                  base=dict(ref="main", repo=dict(id=1)), head=dict(sha=HEAD, repo=dict(id=1)))
        runs = [dict(id=i, name=k, app=dict(slug=a), head_sha=HEAD, conclusion=v) for i, (k, a, v) in
                enumerate([("ci", "github-actions", "success"), ("junshi-shencha", "lianghua-junshi", vote)], 1)]
        routes = {"pulls?state=open&base=main&per_page=100&page=1": [pr], "pulls?state=open&base=main&per_page=100&page=2": [],
                  "pulls/7": pr, "pulls/7/files?per_page=100&page=1": [dict(status="renamed", filename="ops/new.py", previous_filename="old.py")],
                  "pulls/7/commits?per_page=100&page=1": [dict(sha=HEAD, commit=dict(author=dict(name=f"lianghua-{writer}[bot]")))],
                  f"commits/{HEAD}/check-runs?per_page=100": dict(check_runs=runs, total_count=2), "git/matching-refs/heads/gh-readonly-queue/main/": []}
        if conflict:
            other = dict(pr, number=8, draft=True, head=dict(sha="b"*40, repo=dict(id=1)))
            routes["pulls?state=open&base=main&per_page=100&page=1"].append(other)
            routes["pulls/8"] = other
            routes["pulls/8/files?per_page=100&page=1"] = [dict(status="modified", filename="ops/new.py")]
        host = tmp_path/"host.json"
        cmd = [sys.executable, "-Bc", """
import contextlib, json, sys, types
from ops.dispatch import app
assert len(sys.argv) == 2
app.App = lambda **kw: contextlib.nullcontext(types.SimpleNamespace(call=json.loads(sys.argv[1]).__getitem__))
app.main()
""", json.dumps(routes)]
        host.write_text(json.dumps(dict(json.loads(host.read_text()), 待审=cmd)))
    return setup


def test_csv_and_open_pull(tmp_path, online, monkeypatch, pull):
    # 第一件占两个物理行。五格那行报真实行号。已开 PR 不在待审名单里，新旧路径仍都占用。
    pull(draft=True)
    (online/"待写.csv").write_text('活,读,写,验\n甲,"先读\n再读",old.py,查\n乙,读,b.py,查,多了\n丙,读,./ops/new.py,查\n丁,读,d.py,查\n')
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job[0]))
    roster.run(tmp_path)
    assert started == ["丁"]
    front = (tmp_path/"明山看板.md").read_text().splitlines()[0]
    assert front.count("待写.csv") == 1 and re.search(r"第\s*4\s*行.*格数不对", front)


def test_repair_claim(tmp_path, online, monkeypatch, pull):
    # 启动后没领、领了验收失败都要再派。过了退避时间也不能再派已交回的同一个头。
    pull(vote="failure")
    desk.enter(tmp_path, "实跑-军师", "7", HEAD, "failure", "验收漏了边界")
    sheet = online/"派工.json"
    with monkeypatch.context() as m:
        m.setattr(roster, "start", lambda job, lock: None)
        roster.run(tmp_path)
    assert not json.loads(sheet.read_text())["已派"]
    for check in ("exit 3", "true", "true"):
        (tmp_path/"plan.json").write_text(json.dumps(dict(GOOD, check=check)))
        dispatch(tmp_path)
        for lock in (online/"在办").glob("*.json"): os.utime(lock)
    assert json.loads(sheet.read_text())["已派"] == [[7, HEAD]]
    prompts = [json.loads(line)[1] for line in (tmp_path/"calls").read_text().splitlines()]
    assert len(prompts) == 2 and all(HEAD in p and "验收漏了边界" in p for p in prompts)
    assert len(list(online.glob("*/领写.json"))) == 1


def test_repair_waits_for_draft(tmp_path, online, pull):
    # 修本 PR 要能写自己的文件，另一份草稿也占着就先等。
    pull(vote="failure", conflict=True)
    dispatch(tmp_path)
    snap = json.loads((online/"派工.json").read_text())
    assert set(snap["占用"]) == {"7", "8"} and not snap["已派"] and not (tmp_path/"clients").exists()
    pull(vote="failure")
    dispatch(tmp_path)
    assert len(list(online.glob("*/领写.json"))) == 1 and HEAD in (tmp_path/"calls").read_text()


def test_same_repair_gets_new_reason(tmp_path, online, pull):
    pull(vote="failure")
    (tmp_path/"plan.json").write_text(json.dumps(dict(GOOD, check="exit 1")))
    dispatch(tmp_path)
    desk.enter(tmp_path, "实跑-军师", "7", HEAD, "failure", "补交的具体理由")
    (tmp_path/"plan.json").write_text(json.dumps(GOOD))
    dispatch(tmp_path)
    assert len((tmp_path/"calls").read_text().splitlines()) == 1
    lock, = (online/"在办").glob("*.json")
    os.utime(lock)
    dispatch(tmp_path)
    first, second = (tmp_path/"clients").read_text().splitlines()
    assert first == second and "补交的具体理由" in json.loads((tmp_path/"calls").read_text().splitlines()[-1])[1]
    assert not list(online.glob("*/待续.json"))


def test_old_entry_ignores_previous_sheet(tmp_path, online, pull, monkeypatch):
    pull(vote="failure")
    with monkeypatch.context() as m:
        m.setattr(roster, "start", lambda job, lock: None)
        roster.run(tmp_path)
    assert json.loads((online/"派工.json").read_text())["待修"]
    waiting(tmp_path)
    (online/"待写.csv").write_text("活,读,写,验\n今天,读,今天.py,查\n")
    dispatch(tmp_path)
    only, = (tmp_path/"calls").read_text().splitlines()
    assert "今天.py" in json.loads(only)[1]


@pytest.fixture
def report(tmp_path):
    box = tmp_path/"策略库/御史"
    item = box/f"活/审-7-{HEAD}-0.json"
    item.parent.mkdir(parents=True)
    item.write_text(json.dumps(dict(说="反例一", 在哪="ops/new.py", 命令="true", 提交=HEAD, 重跑=0)))
    return box, item


@pytest.mark.parametrize("writer,client", [("dajiangjun", "claude"), ("junshi", "codex")])
def test_judge_claim(tmp_path, online, pull, writer, client, report):
    # 同一头已双绿，后来交的反例仍要另判。空命令留在队上，不能沿用前一份独审回执。
    pull(writer)
    box, item = report
    desk.enter(tmp_path, "实跑-" + desk.pending.NAMES[client], "7", HEAD, "success", "已审")
    for check in (" ", 'echo 重放 > "$HOME/已跑"'):
        (tmp_path/"plan.json").write_text(json.dumps(dict(GOOD, verdict="通过", check=check)))
        dispatch(tmp_path)
        snap = json.loads((online/"派工.json").read_text())
        assert snap["待判"] == [[7, HEAD, client]] and not snap["双绿"]
        if not check.strip(): assert item.exists() or (box/"待判"/item.name).exists()
        for lock in (online/"在办").glob("*.json"): os.utime(lock)
    assert [x.split()[0] for x in (tmp_path/"clients").read_text().splitlines()] == [client, client]
    assert (tmp_path/"已跑").exists() and (box/"不成立"/item.name).exists()
    assert not (tmp_path/"send.log").exists() and len(desk.ledger(tmp_path)) == 1


def test_judge_handoff(tmp_path, online, pull, report):
    pull()
    (online/"额度.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+600)))
    dispatch(tmp_path)
    assert json.loads((online/"待审.json").read_text()) == [["7", HEAD]]
    assert json.loads((online/"派工.json").read_text())["待判"] == [[7, HEAD, "yushi"]]
    assert not (tmp_path/"clients").exists() and report[1].exists()


def test_late_veto(tmp_path, online, pull, report):
    # 实跑时又来一条，上一条的结论不能替它作判。后来的一条驳倒，先前成立的仍然挡合、交修。
    pull()
    box, item = report
    late = item.with_name(f"审-7-{HEAD}-1.json")
    row = json.dumps(dict(json.loads(item.read_text()), 说="反例二"))
    check = f"echo {shlex.quote(row)} > {shlex.quote(str(late))}"
    plan = tmp_path/"plan.json"
    plan.write_text(json.dumps(dict(GOOD, checkpoint="验收确认反例一", verdict="否决", check=check)))
    dispatch(tmp_path)
    assert (box/"成立"/item.name).exists() and (late.exists() or (box/"待判"/late.name).exists())
    plan.write_text(json.dumps(dict(GOOD, checkpoint="第二条不成立", verdict="通过", check="true")))
    for _ in range(2):
        for lock in (online/"在办").glob("*.json"): os.utime(lock)
        dispatch(tmp_path)
        assert not json.loads((online/"派工.json").read_text())["双绿"]
    assert (box/"不成立"/late.name).exists() and len(list(online.glob("*/领写.json"))) == 1


@pytest.mark.usefixtures("spare_week")
@pytest.mark.parametrize("stop", ["halt-backup-v5/journal.ndjson", "halt-backup-v5/halt", "停"])
def test_dispatch_stop(tmp_path, online, launch, stop):
    # 走 launchd 的两个真入口，客户端、仓库和锁全在临时目录。
    waiting(tmp_path, [2, 231, HEAD], [0, 232, HEAD])
    (tmp_path/"git").write_text(GIT.replace('diff) echo "$3"', "diff) printf 'M\\0ops/risk/halt.py'"))
    (online/"额度.json").write_text(json.dumps(dict(utilization=.2, resetsAt=time.time()+900)))
    (online/"待写.csv").write_text("活,读,写,验\n新料,读,策略库/料/a.py,查\n修守护,读,ops/risk/halt.py,查\n")
    path = tmp_path/stop
    path.parent.mkdir(exist_ok=True)
    if path.name == "journal.ndjson":
        from ops.risk.nav import encode, sha256
        data = dict(state=dict(sequence=1, nav=dict(locked=True, sure=False, shares="1", peak="1")))
        path.write_bytes(encode(dict(data, digest=sha256(encode(data)).hexdigest())) + b"\n")
    else: path.touch()
    dispatch(tmp_path)
    # 手工领写也要尊重停派。读了守护文件，不代表写的就是守护文件。
    for job in (NEW_DATA, ("复核能送的题", "ops/risk/halt.py", "ops/research/登记.json", "查")):
        assert desk.single(*job, state=tmp_path) == ("停" if stop == "停" else "只派碰真钱的")
    if stop == "停":
        tick(tmp_path)
        desk.single("修守护", "读", "ops/risk/halt.py", "查", state=tmp_path)
        assert not (tmp_path/"calls").exists()
    else:
        prompts = [json.loads(line)[1] for line in (tmp_path/"calls").read_text().splitlines()]
        assert len(prompts) == 2 and any("修守护" in p for p in prompts) and any("审 PR #232" in p for p in prompts)
        assert json.loads((online/"待审.json").read_text()) == [["232", HEAD]]


def test_rerun_money(tmp_path, online, real_git):
    # 空命令不能放行。用临时仓库在原目录重审，第三次升档，验收仍在同一份头提交上。
    head = real_git("""git init -qb main; git commit -qm 底 --allow-empty; git checkout -qb pr
mkdir -p ops/risk; echo 新 > ops/risk/halt.py; git add ops; git commit -qm 守护
git update-ref refs/pull/231/head pr; git checkout -q main""")
    for _ in range(2):
        assert turn(tmp_path, desk.single, "231", head, cwd=TREE, verdict="通过", check="  ")[0]
        assert not desk.ledger(tmp_path) and not (tmp_path/"send.log").exists()
    check = f'test -f ops/risk/halt.py && test "$(git rev-parse HEAD)" = {head} && echo 重跑 > "$HOME/验收"'
    assert turn(tmp_path, desk.single, "231", head, cwd=TREE, verdict="通过", check=check)[0] == ""
    assert (tmp_path/"验收").read_text().strip() == "重跑" and len(desk.ledger(tmp_path)) == 1
    assert "success" in (tmp_path/"send.log").read_text()
    assert len(set((tmp_path/"clients").read_text().splitlines())) == 1
    calls = list(map(json.loads, (tmp_path/"calls").read_text().splitlines()))
    assert [args[args.index("--effort")+1] for args, _ in calls] == ["xhigh", "xhigh", "max"]


@pytest.mark.parametrize("error", ["401 Unauthorized", "You hit your usage limit"])
@pytest.mark.usefixtures("spare_week")
def test_writer_promotion(tmp_path, online, error):
    job = ("甲", "读", "README.md", "查")
    for _ in range(2):
        assert turn(tmp_path, desk.single, *job, exit=json.dumps(dict(type="error", message=error)))[0] in desk.HANDOFF
        (online/"额度-codex.json").unlink()
    for _ in range(2):
        assert turn(tmp_path, desk.single, *job, check="exit 3")[0] == "验收命令退出码 3"
    assert turn(tmp_path, desk.single, *job)[0] == ""
    assert [args[args.index("--effort")+1] for args, _ in map(json.loads, (tmp_path/"calls").read_text().splitlines())] == ["high"] * 4 + ["xhigh"]


@pytest.mark.parametrize("client,writer,flag", [("codex", "junshi", "-m"), ("claude", "dajiangjun", "--model")])
def test_config_and_actual_model(tmp_path, client, writer, flag):
    host = tmp_path/"host.json"
    (tmp_path/"git").write_text(GIT.replace("lianghua-dajiangjun", "lianghua-" + writer).replace('diff) echo "$3"', "diff) printf 'M\\0README.md'"))
    (tmp_path/"client.py").write_text(CLIENT.replace('"subtype":"init"', '"subtype":"init","model":"实读军师"').replace(
        '"type":"thread.started","thread_id":"线程一"', '"type":"turn_context","payload":{"model":"实读大将军"}'))
    real = "实读军师" if client == "claude" else "实读大将军"
    for number, model, effort in (("231", "one", "high"), ("232", "two", "xhigh")):
        host.write_text(json.dumps(dict(json.loads(host.read_text()), 型号={client: model}, 档位={"普通": effort, "真钱": "xhigh"})))
        assert turn(tmp_path, counsel, number, HEAD, verdict="否决", checkpoint="【否决类别：越硬线】理由")[0] == ""
        args, _ = json.loads((tmp_path/"calls").read_text().splitlines()[-1])
        assert args[args.index(flag)+1] == model and args[args.index("--effort")+1] == effort
        why = desk.ledger(tmp_path)[-1][-1]
        assert "【否决类别：越硬线】理由" in why and real in why and real in (tmp_path/"send.log").read_text().splitlines()[-1]


def test_unread_manual_and_exhausted_tick(tmp_path, online):
    # 手领也要查周额。读坏只等真钱，平台报用完后保留唤醒，刷新后还能接着跑。
    cache = online/"额度-大将军.json"
    cache.write_text("null")
    assert desk.single(*NEW_DATA, state=tmp_path) == "只派碰真钱的"
    cache.write_text(json.dumps(dict(级=0, 话="已用尽", used=1, resetsAt=time.time()+7200)))
    (tmp_path/"wake").touch()
    tick(tmp_path)
    assert not (tmp_path/"calls").exists() and not (tmp_path/"next.json").exists()
    cache.write_text(json.dumps(dict(级=2, 话="刷新", used=0, resetsAt=time.time()+6*86400)))
    tick(tmp_path)
    assert json.loads((tmp_path/"next.json").read_text())["checkpoint"] == "做完"


def test_one_unknown_adviser_leaves_other_writer_free(tmp_path, online, monkeypatch):
    waiting(tmp_path)
    reset = time.time() + 6.9 * 86400
    (online/"额度-大将军.json").write_text(json.dumps(dict(级=1, 话="用快了", used=.45, resetsAt=reset)))
    desk.usage(online/"额度.json", week=dict(utilization=.02, resetsAt=reset))
    (online/"待写.csv").write_text("活,读,写,验\n甲,读,a.py,查\n乙,读,b.py,查\n")
    started = []
    def start(job, lock):
        lock.seek(0)
        started.append((job[0], json.load(lock)["会话类型"]))
    monkeypatch.setattr(roster, "start", start)
    roster.run(tmp_path)
    assert started == [("甲", "claude")]  # 另一家已超线，不拿普通单补位。
    started.clear()
    (online/"额度-大将军.json").write_text(json.dumps(dict(级=2, 话="正常", used=.32, resetsAt=reset)))
    roster.run(tmp_path)
    assert started == [("甲", "codex"), ("乙", "codex")]


@pytest.mark.usefixtures("spare_week")
def test_unknown_adviser_does_not_fill_review_slots(tmp_path, online, monkeypatch):
    waiting(tmp_path, *[[0, i, HEAD, "claude"] for i in range(1, 7)], [0, 7, HEAD, "codex"])
    (online/"待写.csv").write_text("活,读,写,验\n")
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job[0]))
    roster.run(tmp_path)
    assert started == ["1", "7"]


@pytest.fixture
def materials(tmp_path, online, spare_week):
    waiting(tmp_path)
    order = tmp_path/"策略库/令/现行.md"
    order.parent.mkdir(parents=True)
    order.write_text("研究不断，先数独立日再登记")
    path = online/"待写.csv"
    path.write_text("活,读,写,验\n")
    return path


def test_material_chain(tmp_path, online, materials, monkeypatch):
    # 每轮写手交完不重派，下一轮自动续。御史并行另测。
    (online/"停派-御史").write_text('{"refused":true}')
    def jobs(): return roster.rows(online, tmp_path, pytest.fail)
    def finish(job):
        work = online/job[2].rstrip("/").split("/")[-1]
        work.mkdir()
        (work/"领写.json").write_text(json.dumps(dict(任务=job)))
        (work/"result.json").write_text(json.dumps(GOOD))
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job))
    with materials.open("a", newline="") as f: csv.writer(f).writerow(NEW_DATA)
    with desk.claim(tmp_path, NEW_DATA):
        for _ in range(3): roster.run(tmp_path)
        assert not started and len(jobs()) == 2
        finish(NEW_DATA)
    first = jobs()[1]
    assert first[2].startswith("策略库/新料/") and roster.rank(first[2], tmp_path) == 2
    assert first[0] == "出题并开考"
    for word in ("在考", "查重", "任何市场", "任何打法", "旧数据", "谁付钱", "推断", "链接",
                 "触发时刻", "独立事件", "日历天", "成交", "识别率", "缺项", "不看收益", "Bitstamp", "不凑题", "严格穿价", "整批登记"):
        assert word in first[3]
    assert "只做加密" not in first[3] and "扣成本后的结论" not in first[3]
    roster.run(tmp_path)
    assert started == [first]
    with desk.claim(tmp_path, first) as lock:
        for _ in range(2): roster.run(tmp_path)
        assert started == [first] and len(jobs()) == 2
        os.utime(lock.fileno(), (time.time()+300,)*2)
    # 失败退避期间，不能拿预备的下一份代替重试。
    roster.run(tmp_path)
    assert started == [first] and len(jobs()) == 2
    finish(first)
    roster.run(tmp_path)
    assert started == [first] and len(jobs()) == 2
    (tmp_path/"next.json").write_text('{"phase": 1}')
    roster.run(tmp_path)
    assert started == jobs()[1:] and len({j[2] for j in jobs()}) == 3


@pytest.mark.parametrize("name", ["接续研究选题", "接续交易所新料", "找证据"])
def test_material_old_queue(tmp_path, online, materials, monkeypatch, name):
    (online/"停派-御史").write_text('{"refused":true}')
    # 升级前待派的自动单仍要求拿成绩，不能当手工单发出去，也不能绕过退避。
    old = (name, "读", "策略库/新料/续料-1/", "待考的能考先考完")
    with materials.open("a", newline="") as f: csv.writer(f).writerow(old)
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job))
    with desk.claim(tmp_path, old) as lock:
        os.utime(lock.fileno(), (time.time()+300,)*2)
    roster.run(tmp_path)
    assert not started
    with desk.claim(tmp_path, old) as lock: os.utime(lock.fileno(), (time.time()-1,)*2)
    roster.run(tmp_path)
    assert [job[0] for job in started] == ["出题并开考"]
    assert started[0][2] != old[2]
    assert roster.rows(online, tmp_path, pytest.fail) == [old, *started]


def test_material_priority(tmp_path, online, materials, monkeypatch):
    (online/"停派-御史").write_text('{"refused":true}')
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job))
    monkeypatch.setattr(roster, "capacity", lambda: 0)
    roster.run(tmp_path)
    roster.run(tmp_path)
    assert not started and len(roster.rows(online, tmp_path, pytest.fail)) == 1
    urgent = ("修守护", "读", "ops/risk/halt.py", "验")
    with materials.open("a", newline="") as f: csv.writer(f).writerows([urgent, NEW_DATA])
    monkeypatch.setattr(roster, "capacity", lambda: 1)
    roster.run(tmp_path)
    assert started == [urgent]
    with desk.claim(tmp_path, urgent):
        monkeypatch.setattr(roster, "capacity", lambda: 8)
        roster.run(tmp_path)
    assert started == [urgent, NEW_DATA]
    assert len(roster.rows(online, tmp_path, pytest.fail)) == 3


def test_material_concurrent_append(tmp_path, online, materials, monkeypatch):
    # 桌面刚好也在补一张真钱单，后台不能从上次读到的文件末尾盖过去。
    writer = csv.writer
    urgent = ("修守护", "读", "ops/risk/halt.py", "验")
    def append(f):
        with materials.open("a", newline="") as out: writer(out).writerow(urgent)
        return writer(f)
    monkeypatch.setattr(csv, "writer", append)
    monkeypatch.setattr(roster, "capacity", lambda: 0)
    roster.run(tmp_path)
    assert urgent in roster.rows(online, tmp_path, pytest.fail)


@pytest.mark.parametrize("case", ["停", "halt-backup-v5/halt", "额度", "乱码", "格数", "缺名单", "候补后坏行"])
def test_material_pause(tmp_path, materials, case, monkeypatch):
    if case == "额度": monkeypatch.setattr(roster, "availability", lambda *a: ({"codex","claude","yushi"}, {"claude": 3, "codex": 3}, {}))
    elif case == "乱码": materials.write_bytes(b"\xff\xfe")
    elif case == "格数": materials.write_text("活,读,写,验\n甲,读,坏了\n")
    elif case == "缺名单": materials.unlink()
    elif case == "候补后坏行":
        with monkeypatch.context() as m:
            m.setattr(roster, "capacity", lambda: 0)
            roster.run(tmp_path)
        with materials.open("a") as f: f.write("丙,读,写\n")
    else:
        file = tmp_path/case
        file.parent.mkdir(exist_ok=True)
        file.touch()
    before = materials.exists() and materials.read_bytes()
    monkeypatch.setattr(roster, "start", lambda *a: pytest.fail("不应派活"))
    roster.run(tmp_path)
    assert before == (materials.exists() and materials.read_bytes())


@pytest.mark.parametrize("a,g,b,who", [
    (1, False, 0, "codex"), (2, False, 0, "codex"), (3, False, 0, "yushi"),
    (1, True, 1, "codex"), (3, True, 1, "claude"), (3, True, 3, None),
])
def test_exam_lane(tmp_path, materials, online, monkeypatch, a, g, b, who):
    down = ({k for k, band in (("codex", a), ("claude", b)) if band == 3} |
            ({"yushi"} if g else set()))
    monkeypatch.setattr(roster, "availability", lambda *args: (down, {"codex": a, "claude": b}, {}))
    monkeypatch.setattr(roster, "pace", lambda *a: {})
    sent = []
    def record(job, lock):
        lock.seek(0)
        sent.append((job[0], json.load(lock)["会话类型"]))
    monkeypatch.setattr(roster, "start", record)
    roster.run(tmp_path)
    expected = [who] if who else []
    if who == "codex" and not g: expected.append("yushi")
    assert sent == [("出题并开考", client) for client in expected]


def test_exam_proposal_handoff(tmp_path, materials, online, monkeypatch):
    monkeypatch.setattr(roster, "availability", lambda *args: ({"codex"}, {"codex":3, "claude":2}, {}))
    sent = []
    def record(job, lock):
        lock.seek(0)
        sent.append((job, json.load(lock)["会话类型"]))
    monkeypatch.setattr(roster, "start", record)
    roster.run(tmp_path)
    job, client = sent[0]
    assert client == "yushi"
    idea = tmp_path/job[2].split("、")[0]/"题意.json"
    idea.parent.mkdir(parents=True)
    idea.write_text("{}")
    roster.run(tmp_path)
    assert sent == [(job, "yushi"), (job, "claude")]


@pytest.mark.parametrize("value,done", [(None,False), (True,False), (float("nan"),False), (-1,True), (0, True)])
def test_exam_receipt(tmp_path, materials, online, monkeypatch, value, done):
    monkeypatch.setattr(desk, "availability", lambda *args: (set(), {"codex":2,"claude":0}, {}))
    job = roster.replenish(online, tmp_path, [], set(), set())
    folder = tmp_path/job[2].split("、")[-1]
    for path, result in [(folder, dict(开考=False, 成绩=1)), (Path(str(folder)+"0"), dict(开考=True,成绩=1)),
                         (Path(str(folder)+"-1"), dict(开考=True,成绩=value))]:
        path.mkdir(parents=True)
        (path/"成绩.json").write_text(json.dumps({"甲":result}))
    reason = desk.counsel(*job, state=tmp_path, note={"会话类型":"codex"})
    assert reason == ("" if done else "未交本单成绩或缺项，保留原单")


def test_exam_continues_on_review_error(tmp_path, materials, online, monkeypatch):
    (tmp_path/"list").write_text("#!/bin/sh\nexit 1\n")
    with materials.open("a", newline="") as f: csv.writer(f).writerow(("写文档","读","README.md","验"))
    sent = []
    monkeypatch.setattr(roster, "start", lambda job, lock: sent.append(job[0]))
    roster.run(tmp_path)
    assert sent == ["出题并开考"] * 2


@pytest.mark.parametrize("file,band", [("ops/research/登记.json", 1), ("AGENTS.md", 2)])
def test_review_handoff(tmp_path, online, monkeypatch, file, band):
    level = roster.pending.rank([dict(filename=file,status="modified")])
    assert level == band
    waiting(tmp_path, [level, 771, HEAD])
    monkeypatch.setattr(roster, "availability", lambda *a: (set(), {"codex":0,"claude":band}, {}))
    monkeypatch.setattr(roster, "start", lambda *a: pytest.fail("主审已收窄范围"))
    roster.run(tmp_path)
    assert json.loads((online/"审者.json").read_text()) == {"771":[HEAD,"yushi"]}
    down = roster.pending.Down(set(), tmp_path)
    assert roster.pending.reviewer("claude", down, "771", HEAD) == "yushi"
    assert roster.pending.reviewer("claude", down, "771", "other") == "claude"
    monkeypatch.setattr(roster, "availability", lambda *a: ({"yushi"}, {"codex":0,"claude":band}, {}))
    roster.run(tmp_path)
    assert json.loads((online/"审者.json").read_text()) == {"771":[HEAD,None]}


def test_parallel_proposal(tmp_path, materials, online, monkeypatch):
    sent = {}
    def start(job, lock):
        lock.seek(0)
        sent[json.load(lock)["会话类型"]] = job
    monkeypatch.setattr(roster, "start", start)
    roster.run(tmp_path)
    assert set(sent) == {"codex", "yushi"} and sent["codex"][2] != sent["yushi"][2]
    job = sent["yushi"]
    idea = tmp_path/job[2].split("、")[0]/"题意.json"
    idea.parent.mkdir(parents=True)
    idea.write_text("{}")
    with desk.claim(tmp_path, sent["codex"], "codex"):
        sent.clear()
        roster.run(tmp_path)
        assert not sent
    roster.run(tmp_path)
    assert sent == {"codex":job}


def test_exam_shortage(tmp_path, materials, online, monkeypatch):
    monkeypatch.setattr(desk, "availability", lambda *args: (set(), {"codex":2,"claude":0}, {}))
    job = roster.replenish(online, tmp_path, [], set(), set())
    folder = tmp_path/job[2].split("、")[-1]
    folder.mkdir(parents=True)
    (folder/"成绩.json").write_text(json.dumps({"甲":dict(开考=False,差="不足40天")}))
    assert desk.counsel(*job, state=tmp_path, note={"会话类型":"codex"}) == ""


def test_research_prompt_quality(tmp_path, materials, online):
    job = roster.replenish(online, tmp_path, [], set(), set())
    assert "没有合格的题" in job[3] and "全部够条件的币" in job[3]
    assert not re.search(r"至少一[道题]|每份.*成绩|另备几道", job[3])


def test_research_empty_five_hours(tmp_path, materials, online, monkeypatch):
    monkeypatch.setattr(desk, "availability", lambda *args: (set(), {"codex": 0, "claude": 0}, {}))
    job = roster.replenish(online, tmp_path, [], set(), set())
    (tmp_path/"plan.json").write_text(json.dumps(dict(GOOD, checkpoint="没有合格的题")))
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    assert desk.counsel(*job, state=tmp_path, note={"会话类型":"codex"}) == ""
    (tmp_path/"next.json").write_text('{"phase":12345}')
    started = []
    monkeypatch.setattr(roster, "start", lambda j, lock: started.append(j))
    now += 5*3600-1
    roster.run(tmp_path)
    assert not started
    now += 1
    roster.run(tmp_path)
    assert any(j[0] == "出题并开考" for j in started)


def test_research_eligible_runs(tmp_path, materials, online, monkeypatch):
    monkeypatch.setattr(desk, "availability", lambda *args: (set(), {"codex": 0, "claude": 0}, {}))
    job = roster.replenish(online, tmp_path, [], set(), set())
    folder = tmp_path/job[2].split("、")[-1]
    folder.mkdir(parents=True)
    (folder/"成绩.json").write_text(json.dumps({"跨币规则":dict(开考=True, 成绩=-1)}))
    assert desk.counsel(*job, state=tmp_path, note={"会话类型":"codex"}) == ""
    (tmp_path/"next.json").write_text('{"phase":12345}')
    assert roster.replenish(online, tmp_path, [job], set(), {job})


def test_research_expired_instructions(tmp_path, materials, online):
    job = roster.replenish(online, tmp_path, [], set(), set())
    old = (*job[:3], "按旧办法交成绩")
    with (online/"待写.csv").open("w") as f:
        csv.writer(f).writerows([["活","读","写","验"], old])
    new = roster.replenish(online, tmp_path, [old], set(), set())
    assert new and new[2] != old[2] and "没有合格的题" in new[3]


def test_research_no_empty_proposal_handoff(tmp_path, materials, online, monkeypatch):
    job = roster.replenish(online, tmp_path, [], set(), set(), propose=True)
    dest = tmp_path/job[2].split("、")[0]/"题意.json"
    dest.parent.mkdir(parents=True)
    dest.write_text(json.dumps({"题意":"没有合格的题","数据链接":"无"}))
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    desk.defer_topics(tmp_path)
    for propose in (True, False):
        assert not roster.replenish(online, tmp_path, [job], set(), set(), propose=propose)
    now += 5*3600
    new = roster.replenish(online, tmp_path, [job], set(), set())
    assert new and new[2] != job[2]
