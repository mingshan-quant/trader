import fcntl, json, os, re, shlex, shutil, signal, subprocess, sys, time
from pathlib import Path
from ops.dispatch import __main__ as desk, roster
from ops.dispatch.__main__ import SCHEMA, counsel, tick, quota
import pytest

HEAD, TREE, MOVED = "a" * 40, ".claude/worktrees/pr-231", "工作树不是头提交的原样"
REAL = shutil.which("git")
GOOD = dict(next=1, checkpoint="做完", stop="", check="", verdict="")
SEND = '#!/bin/sh\necho "$@" "$(/bin/cat)" >> "$0.log"\n'
PARALLEL = "能拆的活明着派子 agent 并行：explorer 查，worker 写，另派一个专找反例；同一个文件只有一个人写；等他们都交回再收尾，没活的当场关。"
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
    *) /bin/cat head 2>/dev/null || echo x;;
    esac;;
status) [ ! -e dirty ] || echo M;;
clone) /bin/mkdir -p "$4/.git";;
clean) /bin/rm -f 残留 dirty;;
diff) echo "$3";;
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
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    client = f'#!/bin/sh\nexport CLIENT="${{0##*/}}"\nexec "{sys.executable}" -B "${{0%/*}}/client.py" "$@"\n'
    for name, text in {"codex": client, "claude": client, "client.py": CLIENT, "plan.json": json.dumps(GOOD),
                       "send": SEND,
                       "git": GIT,
                       "host.json": json.dumps({"root": str(tmp_path), "junshi-shencha": [str(tmp_path/"send")]})}.items():
        (tmp_path/name).write_text(text)
        (tmp_path/name).chmod(0o700)
    # 在临时仓库按写作两格的新分工走，保留原表的列和行文。
    (tmp_path/"README.md").write_text(re.sub(r"(?m)^(\| [23] [^|]*\| )军师", r"\1大将军", Path("README.md").read_text()))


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


def waiting(state, *rows):
    (state/"list").write_text(f"#!/bin/sh\necho '{json.dumps(rows)}'\n")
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
    assert row["retry"] == 120 and head.endswith(f" ｜ 后台待重试 {why}") and "key=" not in (tmp_path/"明山看板.md").read_text()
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
    assert back == why and head == (f"# 明山看板 ｜ 军师待重试 审 PR #231 {why}" if why else "")
    assert [log.read_text() for log in tmp_path.glob("*.log")] == [f"231 {HEAD} {sent} 做完\n"]*bool(sent) and not [*tmp_path.glob("online/*/repo")]
    assert "待重试" not in turn(tmp_path, counsel, "231", "b"*40, verdict="否决")[2]


@pytest.fixture
def real_git(tmp_path):
    (tmp_path/"git").write_text(f'#!/bin/sh\nexport GIT_ALLOW_PROTOCOL=file GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null\nexec "{REAL}" "$@"\n')
    def sh(script, finish="git rev-parse pr"):
        return subprocess.run(["/bin/sh", "-ec", f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null PATH={os.path.dirname(REAL)}:/usr/bin:/bin
{script}
{finish}"""], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.split()[-1]
    return sh


@pytest.mark.parametrize("change,why", [
    ({}, ""), ({"leave": "残留", "check": "[ ! -e 残留 ]"}, ""), ({"cwd": "{home}/最新"}, MOVED), ({"cwd": "{home}/" + TREE}, MOVED),
    ({"leave": "多出来.py", "check": "[ ! -e 多出来.py ]"}, ""), ({"leave": ".gitignore"}, MOVED),
    ({"stage": ".gitignore"}, MOVED), ({"stage": ".gitignore", "restore": True}, MOVED),
    ({"cwd": "{home}/最新", "leave": "别人的"}, MOVED), ({"head": "旧"}, MOVED),
    ({"check": "git checkout -q HEAD~1"}, MOVED), ({"check": "echo 改 >> .gitignore"}, MOVED)])
def test_same_content(tmp_path, real_git, change, why):
    # 真仓库里已有一棵 pr-231，停在旧提交，内容和头提交一样。进了它不算审过，它在也不耽误审最新头。别的会话没存的东西，审完原封不动。
    tip = "HEAD~1" if change.get("head") else "HEAD"
    head = real_git(f"""git init -q -b main; echo 残留 > .gitignore; git add .gitignore; git commit -q -m 主线
git commit -q --allow-empty -m 旧; git worktree add -q --detach {TREE}; echo 没存 > {TREE}/别人的
git commit -q --allow-empty -m 新; git worktree add -q --detach 最新; echo 没存 > 最新/残留; git update-ref refs/pull/231/head {tip}""", "git rev-parse HEAD")
    assert turn(tmp_path, counsel, "231", head, **{"verdict": "通过", "cwd": TREE, **change})[0] == why
    assert [log.read_text() for log in tmp_path.glob("*.log")] == [f"231 {head} success 做完\n"]*(not why)
    if why: assert not desk.ledger(tmp_path)
    if not why: assert not list(tmp_path.glob("online/*/repo"))
    assert [(tmp_path/file).read_text() for file in (TREE + "/别人的", "最新/残留")] == ["没存\n"]*2
    if change.get("leave") == "别人的": assert (tmp_path/"最新/别人的").read_text() == "临时"


@pytest.mark.parametrize("mode", ["同头干净", "有改动", "没有回执", "返回父目录", "验收后换树", "软链接", "身份读不到"])
def test_foreign_worktree(tmp_path, real_git, monkeypatch, mode):
    # 另一仓库的工作树恰好嵌在本轮克隆中。撤销、清理和最后删克隆，哪一步都不能动它。
    head = real_git("git init -qb main; echo 原文 > a; git add a; git commit -qm 底", "git rev-parse HEAD")
    run, actions = desk.git, []
    dirty = mode not in ("同头干净", "验收后换树", "软链接")
    def git(where, env, *args):
        if args[0] in ("reset", "clean"): actions.append(args[0])
        return run(where, env, *args)
    def nest():
        git(tmp_path, os.environ, "worktree", "add", "-q", "--detach", tree, head)
        if dirty:
            (tree/"a").write_text("暂存")
            git(tree, os.environ, "add", "a")
            (tree/"a").write_text("未存")
            (tree/"临时").write_text("别人的")
    def review(work, own, env, *args, **kwargs):
        nonlocal tree
        tree = work/"别仓" if mode == "软链接" else own/TREE
        if mode == "验收后换树":
            git(own, env, "worktree", "add", "-q", "--detach", tree, head)
        else:
            nest()
        if mode == "软链接":
            (own/TREE).parent.mkdir(parents=True)
            (own/TREE).symlink_to(tree)
        if mode == "身份读不到": (tree/".git").write_text("断行")
        if mode == "没有回执": raise ValueError("会话中断")
        return dict(GOOD, verdict="通过"), str(own if mode == "返回父目录" else own/TREE)
    def verify(*args):
        if mode == "验收后换树":
            git(tree.parents[2], os.environ, "worktree", "remove", "--force", tree)
            nest()
    tree = None
    monkeypatch.setattr(desk, "git", git)
    monkeypatch.setattr(desk, "claude", review)
    monkeypatch.setattr(desk, "verify", verify)
    why = counsel("231", head, state=tmp_path)
    assert actions == (["reset", "clean"] if mode == "验收后换树" else [])
    assert why and tree.exists() and not (tmp_path/"send.log").exists() and not desk.ledger(tmp_path)
    if dirty:
        if mode != "身份读不到": assert git(tree, os.environ, "show", ":a") == "暂存"
        assert (tree/"a").read_text() == "未存" and (tree/"临时").read_text() == "别人的"


def test_review_subdirectory(tmp_path, real_git, monkeypatch):
    # 普通子目录和克隆共用 .git，在那里 reset 会改到上层的文件。
    head = real_git("git init -qb main; git commit -qm 底 --allow-empty", "git rev-parse HEAD")
    def review(work, own, *args, **kwargs):
        (own/TREE).mkdir(parents=True)
        return dict(GOOD, verdict="通过"), str(own/TREE)
    monkeypatch.setattr(desk, "claude", review)
    assert counsel("231", head, state=tmp_path) == MOVED and not (tmp_path/"send.log").exists()


def test_rereview(tmp_path, real_git, online):
    # 在临时仓库实际执行提示里的复审命令。主线自己的改动不审，合并时夹带的和后来改的都要审。
    old = real_git("git init -qb main; git commit -qm 底 --allow-empty; git checkout -qb pr; echo 旧 > a; git add a; git commit -qm 旧")
    for light in ("failure", "success"): desk.enter(tmp_path, "旧档", "231", old, light, "原话" + light)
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


@pytest.mark.parametrize("renamed", ["guard.py", "other.py"])
def test_rereview_rename(tmp_path, real_git, online, renamed):
    old = real_git("""git init -qb main; echo 原 > guard.py; echo 别处 > other.py; git add *.py; git commit -qm 底
git checkout -qb pr; echo 受审 >> guard.py; git commit -qam 改""")
    desk.enter(tmp_path, "", "231", old, "failure", "旧结论")
    head = real_git(f"""git checkout -q main; git mv {renamed} moved.py; git commit -qm 改名
git checkout -q pr; git merge -qm 合 main; git update-ref refs/pull/231/head pr; git update-ref refs/remotes/origin/main main; git checkout -q main""")
    assert turn(tmp_path, counsel, "231", head, verdict="通过", cwd=TREE)[0] == ""
    _, prompt = json.loads((tmp_path/"calls").read_text())
    full, log = f"git diff origin/main...{head}", f"git log -p --remerge-diff {old}..{head} ^origin/main"
    assert "+受审" not in subprocess.check_output(log.split(), cwd=tmp_path, text=True)
    if renamed == "guard.py":
        assert full in prompt and "+受审" in subprocess.check_output(full.split(), cwd=tmp_path, text=True)
    else: assert log in prompt and full not in prompt


@pytest.mark.parametrize("where", ["本次", "上次", "主线"])
def test_rereview_octopus(tmp_path, real_git, online, where):
    # 三父合并后还有普通提交。只有夹带落在这次复审的范围内，才需要看整份差异。
    old = real_git("git init -qb main; git commit -qm 底 --allow-empty; git checkout -qb pr; echo 旧 > a; git add a; git commit -qm 旧")
    merge = real_git("""git checkout -q %s
x=$(git commit-tree HEAD^{tree} -p HEAD -m 甲); y=$(git commit-tree HEAD^{tree} -p HEAD -m 乙)
echo 三父夹带 > b; git add b
git update-ref HEAD "$(git commit-tree "$(git write-tree)" -p HEAD -p "$x" -p "$y" -m 合)" """ % ("main" if where == "主线" else "pr"), "git rev-parse HEAD")
    if where == "上次": old = merge
    desk.enter(tmp_path, "", "231", old, "failure", "上次否决")
    head = real_git("""git checkout -q pr; git merge -q --no-edit main; echo 新 >> a; git commit -qam 新
git update-ref refs/pull/231/head pr; git update-ref refs/remotes/origin/main main; git checkout -q main""")
    assert turn(tmp_path, counsel, "231", head, verdict="通过", cwd=TREE)[0] == ""
    _, prompt = json.loads((tmp_path/"calls").read_text())
    full, log = f"git diff origin/main...{head}", f"git log -p --remerge-diff {old}..{head} ^origin/main"
    command, other = (full, log) if where == "本次" else (log, full)
    assert command in prompt and other not in prompt and "上次否决" in prompt
    patch = subprocess.check_output(command.split(), cwd=tmp_path, text=True)
    assert "+新" in patch and ("+三父夹带" in patch) == (where == "本次")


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
    (old/"领写.json").write_text('{"任务":["2"]}')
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
            # 额度单损坏不能派活，仍得拉得到修复。
            (online/"额度.json").write_text("{")
            with pytest.raises(json.JSONDecodeError): roster.run(tmp_path)
            assert not started and versions() == ["新", "新"] and updates == [["新", "新"]]
            return
        roster.run(tmp_path)
    assert started == [["旧", "旧"]] and versions() == ["新", "新"]
    assert {p.name for p in old.iterdir()} == {"领写.json", "result.json"}
    (host/"a").write_text("未存")
    roster.run(tmp_path)
    assert (host/"a").read_text() == "未存" and "host没追平主线 ValueError" in (root/"明山看板.md").read_text()


def table(ring):
    row = next(line for line in Path("README.md").read_text().splitlines() if line.startswith(f"| {ring} ")).split("|")
    return [row[i].strip() for i in (1, 3, 4, 5)]


def test_readme_writers():
    # 仓库里的两格也要随入口一起改，否则按环号派工时取不到任务。
    assert re.findall(r"(?m)^\| ([23]) [^|]*\| 大将军[^|]*\|", Path("README.md").read_text()) == ["2", "3"]


@pytest.mark.parametrize("job,cells", [(["2"], table(2)), (["3"], table(3)), (["1.1 回执，第二份", "/令.md 58-97 行", "三个文件", "测试过。"],) * 2])
def test_writer(tmp_path, job, cells, monkeypatch):
    # 空格由程序填。有条号的，验收输出存 策略库/验收。
    invoke = desk.invoke
    def timed(args, source, log, root, env, idle, ceiling, *rest, **kwargs):
        assert idle == 7200 and ceiling == float("inf")
        return invoke(args, source, log, root, env, idle, ceiling, *rest, **kwargs)
    monkeypatch.setattr(desk, "invoke", timed)
    assert turn(tmp_path, counsel, *job, check="echo 实跑")[0] == ""
    args, prompt = json.loads((tmp_path/"calls").read_text())
    tree = Path(args[args.index("-C")+1])
    assert tree.parent.parent == tmp_path/"online" and tree.name == "tree" and not tree.exists()
    assert (tmp_path/"clients").read_text().strip() == f"codex {tree}"
    assert args == ["-c", 'approval_policy="never"', "exec", "--ignore-user-config", "--sandbox", "danger-full-access", "-m", "gpt-6.3-astra",
                    "--effort", "ultra", "-c", "agents.max_concurrent_threads_per_session=8", "-C", str(tree), "--output-schema", str(SCHEMA),
                    "-o", args[-3], "--json", "-"] and Path(args[-3]).name != "result.json"
    assert prompt.startswith("大将军写手，这个会话只做：{}。读：AGENTS.md、{}。交：{}。算做成：{}，由 CI 和程序判。".format(*(cell.rstrip("。") for cell in cells)))
    assert "只审不改" not in prompt and "importlib.util.find_spec" not in prompt
    assert all(word in prompt for word in (PARALLEL, "不合并，不登丞相，不读密钥", "CI 红了自己改到绿", "标准输入", str(tmp_path/"策略库"),
               shlex.join([str(tmp_path/"ft/bin/python"), "-IB", str(tmp_path/"host/ops/dispatch/app.py")]) + " 写作 分支 标题"))
    assert [re.sub(".* 退出码", "退出码", log.read_text()) for log in tmp_path.glob("策略库/验收/1.1-*.txt")] == ["实跑\n退出码 0，命令 echo 实跑\n"] * (len(job) == 4)


def test_entry(tmp_path, launch):
    # 照 launchd 的起法走临时入口。主线和写作起 Codex，审查还是 Claude，没做成退出码不为 0。
    assert [subprocess.run([sys.executable, "-B", "-m", "ops.dispatch", *job], env=dict(os.environ, HOME=str(tmp_path))).returncode
            for job in ([], ["2"], ["231", HEAD])] == [0, 0, 1]
    (general, prompt), _, (review, audit) = map(json.loads, (tmp_path/"calls").read_text().splitlines())
    assert [line.split()[0] for line in (tmp_path/"clients").read_text().splitlines()] == ["codex", "codex", "claude"]
    assert general == ["-c", 'approval_policy="never"', "exec", "--ephemeral", "--ignore-user-config", "--sandbox", "danger-full-access", "-m", "gpt-6.3-astra",
                       "--effort", "ultra", "-c", "agents.max_concurrent_threads_per_session=12", "-C", str(tmp_path), "--output-schema", str(SCHEMA),
                       "-o", general[-3], "--json", "-"]
    assert PARALLEL not in prompt and PARALLEL not in audit
    assert str(tmp_path/"策略库/令/现行.md") in prompt and "代推" not in prompt and "接管.json" not in prompt
    assert audit.startswith("军师，这个会话只做：审 PR #231") and review[0] == "-p"
    assert review[review.index("--worktree")+1] == "#231" and review[-2:] == ["--json-schema", SCHEMA.read_text()]
    python = shlex.quote(str(tmp_path/"Library/Application Support/mingshan-quant/ft/bin/python"))
    assert python in audit and "写作 分支 标题" not in audit
    assert all(word in audit for word in ('importlib.util.find_spec("freqtrade")', 'importlib.util.find_spec("pytest")',
               "只查当前审查工作树", "不搜整个家目录或全机", "不读凭据", "工作树外", "--target", "PYTHONPATH", "不装系统级依赖", "不降低验收标准"))


@pytest.mark.parametrize("files", ["ops/research/screen.py、tests/test_dispatch.py", "README.md，`ops/risk/halt.py`",
                                   "user_data/strategies/P01.py", "ops/research/整圈.py", "新目录/x"])
def test_writer_effort(tmp_path, files):
    assert counsel("写", "读", files, "验", state=tmp_path) == ""
    args, _ = json.loads((tmp_path/"calls").read_text())
    assert args[args.index("--effort")+1] == "ultra"


def test_real_writer_tree(tmp_path, real_git):
    # 真 git、临时仓库、假客户端。失败留树，重试验收跑在同一条分支，交回才收树。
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
    (1, tick, "子进程超时"), (1, lambda state: counsel("2", state=state), ""),  # 一直有输出：主线满 1 小时收走，写作不设总时长
    (0, tick, "子进程超时"), (0, lambda state: counsel("2", state=state), ""),  # 沉默 50 分钟，写作还不能收
    (0, lambda state: counsel("2", state=state, idle=1800), "子进程超时")])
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


def test_roster_separate_limits(tmp_path, online, monkeypatch):
    # 六个审查和九个写作各占各的名额。七成只限制 Claude 临时接写，不限 Codex。
    reviews = [(str(i), HEAD) for i in range(6)]
    writes = [(name, "读", name+".py", "查") for name in "甲乙丙丁戊己庚辛壬癸"]
    assert roster.choose(tmp_path, reviews, writes, {}, 6, .7) == reviews + writes[:9]
    assert roster.choose(tmp_path, reviews, writes, {*reviews, writes[0]}, 6, .8) == writes[1:9]
    assert roster.choose(tmp_path, reviews, writes, set(writes[:9]), 6) == reviews
    jobs = reviews[:1], writes[:1], {}, 6
    assert roster.choose(tmp_path, *jobs, .69, codex=True) == reviews[:1] + writes[:1]
    assert roster.choose(tmp_path, *jobs, .7, codex=True) == reviews[:1]
    assert roster.choose(tmp_path, *jobs, claude=True) == writes[:1]
    assert not roster.choose(tmp_path, *jobs, codex=True, claude=True)
    (online/"审查.csv").write_text(f"p,7,{HEAD},success,好\n")
    assert roster.choose(tmp_path, [("7", "b"*40)], writes, set(reviews), 6) == writes[:9]
    # 军师额度用尽也不挡 Codex。名单入口先派前九件，下一轮只补第十件。
    waiting(tmp_path, [1, 231, HEAD])
    (online/"待写.csv").write_text("活,读,写,验\n" + "".join(",".join(job) + "\n" for job in writes))
    (online/"额度.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+500)))
    monkeypatch.setattr(roster, "start", lambda job, lock: desk.single("--lock", str(os.dup(lock.fileno())), state=tmp_path))
    for count in (9, 10):
        roster.run(tmp_path)
        assert [line.split()[0] for line in (tmp_path/"clients").read_text().splitlines()] == ["codex"] * count
        assert {tuple(json.loads(p.read_text())["任务"]) for p in tmp_path.glob("online/*/领写.json")} == set(writes[:count])


def test_same_file(tmp_path):
    # 甲乙都写跑满.py，乙等甲写完，后面五件照起。
    one, two = ("甲","读","ops/research/跑满.py、b.md","查"), ("乙","读","`跑满.py`","查")
    others = [(name, "读", name+".sh", "查") for name in "丙丁戊己庚"]
    assert roster.choose(tmp_path, [], [one, two, *others], {}, 6) == [one, *others]
    assert roster.choose(tmp_path, [], [two, *others], {one}, 6) == others


@pytest.mark.parametrize("a,b,same", [
    ("ops/甲/守护.service", "别的.py,ops/甲/守护.service", True),
    ("ops/a/item.py", "ops/b/item.py", False),
    ("./ops/中文/跑满.py", "中文/跑满.py", True),
    ("ops/甲/../乙/任务.py", "ops/乙/任务.py", True),
    ("ops/中文/*.py", "ops/中文/跑满.py", True),
    ("ops/中文/*.py", "跑满.py", True),
    ("ops/[甲乙].py", "ops/[甲乙].py", True),
    ("ops/*/任务.py", "ops/乙/*.py", True),
    ("ops/中文/*.py", "ops/另一处/跑满.py", False),
    ("ops/dispatch/**/fresh.py", "ops/dispatch/fresh.py", True),
    ("ops/dispatch/**/fresh.py", "ops/dispatch/a/b/fresh.py", True),
    ("ops/dispatch/**/fresh.py", "ops/risk/fresh.py", False),
    ("ops/**/roster.py", "dispatch/roster.py", True),
    ("ops/dispatch/**/fresh.py", "a/b/fresh.py", True),
    ("ops/*/跑满.py", "`ops/中文/跑满.py`；乙.md", True)])
def test_write_paths(tmp_path, a, b, same):
    one, two = ("甲", "读", a, "验"), ("乙", "读", b, "验")
    for first, second in ((one, two), (two, one)):
        wanted = [] if same else [second]
        assert roster.choose(tmp_path, [], [first, second], set(), 6) == [first, *wanted]
        assert roster.choose(tmp_path, [], [second], {first}, 6) == wanted


@pytest.mark.parametrize("a,b", [("ops/dispatch/roster.py", "ops/dispatch/Roster.py"),
                                 ("ops/Dispatch/fresh.py", "ops/dispatch/fresh.py"),
                                 ("ops/d*/fresh.py", "ops/*tch/fresh.py"),
                                 ("ops/dispatch/**/roster.py", "ops/dispatch/roster.py"),
                                 ("ops/d*/roster.py", "ops/*tch/roster.py")])
def test_existing_paths(tmp_path, online, monkeypatch, a, b):
    # 仓库与状态目录分开。Mac 默认卷两个拼法指向同一文件，区分大小写的卷用硬链接复现。
    root = tmp_path/"仓库"
    file = root/"ops/dispatch/roster.py"
    file.parent.mkdir(parents=True)
    alternate = root/"ops/Dispatch"
    if not alternate.exists(): alternate.symlink_to(file.parent, target_is_directory=True)
    file.touch()
    alias = file.with_name("Roster.py")
    if not alias.exists(): alias.hardlink_to(file)
    assert alias.samefile(file)
    (tmp_path/"host.json").write_text(json.dumps({"root": str(root)}))
    waiting(tmp_path)
    (online/"待写.csv").write_text(f"活,读,写,验\n甲,读,甲.md、`{a}`,验\n乙,读,{b},验\n丙,读,ops/别处/roster.py,验\n")
    started = []
    monkeypatch.setattr(roster, "start", lambda job, lock: started.append(job[0]))
    roster.run(tmp_path)
    assert started == ["甲", "丙"]
    started.clear()
    with desk.claim(tmp_path, ("乙", "读", b, "验")): roster.run(tmp_path)
    assert started == ["丙"]


def test_reset(tmp_path, online, monkeypatch):
    # Claude 额度没到点，不起审查，待审名单照读，给合并队列补发结论。过了 resetsAt，下一分钟就起。
    (online/"待写.csv").write_text("活,读,写,验\n")
    waiting(tmp_path)
    calls, read = [], []
    monkeypatch.setattr(roster.subprocess, "check_output", lambda *a, **kw: read.append(1) or json.dumps([[1,231,HEAD]]))
    monkeypatch.setattr(roster, "start", lambda job, lock: calls.append(job))
    for left, age, count in (500, 0, 0), (-1, 0, 1), (7*86400, 3500, 1), (7*86400, 3601, 2):
        path = online/"额度.json"
        path.write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+left)))
        os.utime(path, (time.time()-age,)*2)
        roster.run(tmp_path)
        assert len(calls) == count and read.pop() and not read


@pytest.mark.parametrize("writes,said", [("活,读,写,验\n甲,读,写,验\n", "待审名单读不到 KeyError"), (None, "待写名单读不到 FileNotFoundError"), ('活,读,写,验\n"' + "漏了引号" * 40000, "待写名单读不到 Error"), (b"\xff\xfe", "待写名单读不到 UnicodeDecodeError")], ids=["待审", "没有", "引号", "乱码"])
def test_no_list(tmp_path, launch, online, writes, said):
    # 待审、待写哪份读不到，另一份的照起，看板一天报一次。以前待写.csv 不在，派工整个退出，审查也不起。
    if writes: (online/"待写.csv").write_bytes(writes if type(writes) is bytes else writes.encode())
    if "待写" in said: waiting(tmp_path, [1, 231, HEAD])
    for _ in range(2): dispatch(tmp_path)
    calls = [json.loads(line)[0] for line in (tmp_path/"calls").read_text().splitlines()]
    assert [("#231" in args) for args in calls] == ["待写" in said] and (tmp_path/"明山看板.md").read_text().count(f"**异常**　{said}") == 1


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
    assert "今日独验 待核" in panel.read_text()
    waiting(tmp_path)
    (tmp_path/"online/待写.csv").write_text("活,读,写,验\n")
    roster.run(tmp_path)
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


@pytest.mark.parametrize("reason", ["额度用尽", "登录失效"])
@pytest.mark.parametrize("first", ["codex", "claude"])
def test_quota_handoff(tmp_path, launch, online, first, reason):
    # 限额中断，下一分钟在原树上换边开新会话。原客户端的会话号绝不传给另一边。
    job = ("3.1 真钱", "读", "ops/risk/halt.py", "查")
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
    assert args[args.index("--effort")+1] == ("ultra" if second == "codex" else "max")
    assert not tree.exists() and not note.exists()
    assert reason not in panel.read_text().splitlines()[0]
    if reason == "登录失效":
        assert panel.read_text().splitlines()[1] == f"等明山的事　另一件 ｜ {first.capitalize()} 登录失效，请重新登录"
        desk.notice(tmp_path, "写作待重试", first)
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
def test_final_rate_even_on_error(tmp_path, broken):
    window = dict(status="rejected" if broken else "allowed_warning", utilization=.8, resetsAt=int(time.time())+500)
    event = dict(type="rate_limit_event", rate_limit_info=window if broken else {"unifiedWindows":{"five_hour":window}})
    (tmp_path/"client.py").write_text(f"import json\nprint(json.dumps({event!r}))\n" + CLIENT)
    change = {"checkpoint":""} if broken else {"exit":"断线"}
    assert turn(tmp_path, counsel, "231", HEAD, **change)[0]
    assert json.loads((tmp_path/"online/额度.json").read_text()) == window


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
    # 从派工排好名单到领单，军师用量可能刚好到七成。
    (online/"额度-codex.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+500)))
    for used, why in (.7, "额度用尽"), (.69, ""):
        (online/"额度.json").write_text(json.dumps(dict(utilization=used, resetsAt=time.time()+500)))
        assert desk.single("2", state=tmp_path) == why
    assert len((tmp_path/"clients").read_text().splitlines()) == 1


def test_no_news_no_round(tmp_path):
    # 做完一轮，没有新事件、不到六小时，不再起。以前每分钟起一轮，白烧额度。到点或被叫醒照起。
    def rounds(): tick(tmp_path); return len((tmp_path/"calls").read_text().splitlines())
    assert 21500 < turn(tmp_path, tick)[1]["next"] - time.time() <= 21600 and [rounds(), rounds()] == [1, 1]
    cursor = json.loads((tmp_path/"next.json").read_text())
    (tmp_path/"next.json").write_text(json.dumps({**cursor, "next": int(time.time())}))
    assert [rounds(), rounds()] == [2, 2]
    # 暂停却没写往后的复查时间，也不能每分钟起。
    assert turn(tmp_path, tick, stop="本人验证", next=0)[1]["next"] > time.time() + 21500 and rounds() == 3
    # 全停只等事件，回执写了时间也不认。以前写了 1，就每分钟空起一轮。
    assert turn(tmp_path, tick, stop="20%全停", next=1)[1]["next"] == 0 and [rounds(), rounds()] == [4, 4]


@pytest.mark.parametrize("said", [None, "原话", ""])
def test_review_wakes_general(tmp_path, online, said):
    # 结论送达就叫大将军。台账断在理由前面的那行不算审过，重审。
    if said is not None: (online/"审查.csv").write_text(f"旧档,231,{HEAD},success,{said}\n")
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, "verdict": "通过"}))
    (tmp_path/"next.json").write_text(json.dumps(dict(next=2**40, stop="本人验证", seen=0)))
    tick(tmp_path)
    assert not (tmp_path/"calls").exists()
    assert counsel("231", HEAD, state=tmp_path) == ""
    tick(tmp_path)
    began = [json.loads(line)[0][0] for line in (tmp_path/"calls").read_text().splitlines()]
    assert began == ["-p"] * (not said) + ["-c"]


@pytest.mark.parametrize("lights", [("failure", "success"), ("success", "failure")])
def test_same_head_veto(tmp_path, online, lights):
    # 同一头两次结论相反，补发否决。别的 PR 即使同头也要独审，断电留下的半行不粘上新记录。
    rows = "".join(f"旧档,231,{HEAD},{light},原话{light}\n" for light in lights)
    (online/"审查.csv").write_bytes(rows.encode() + '别的,9,x,success,"半'.encode()[:-1])
    assert counsel("231", HEAD, state=tmp_path) == "" and not (tmp_path/"calls").exists()
    assert (tmp_path/"send.log").read_text() == f"231 {HEAD} failure 原话failure\n"
    assert turn(tmp_path, counsel, "232", HEAD, verdict="通过")[0] == ""
    assert len((tmp_path/"calls").read_text().splitlines()) == 1
    assert desk.ledger(tmp_path)[-1][1:] == ["232", HEAD, "success", "做完"]


def test_same_pr_waits_for_its_review(tmp_path, online):
    # 旧头还在审，新头先等着；别的 PR 照起。
    assert roster.choose(tmp_path, [("7", "b" * 40), ("5", HEAD)], [], {("7", HEAD): None}, 6) == [("5", HEAD)]


@pytest.mark.parametrize("job,wait", [(("231", HEAD), "19800000"), (("2",), "0")])
def test_command_limit(tmp_path, monkeypatch, job, wait):
    # 一条命令默认 15 分钟就转到后台，再满 15 分钟停。以前默认两小时，扫全盘的 find 挂了 47 分钟没人管。额度用尽最多等五个半小时。
    monkeypatch.setattr(desk, "codex_limited", lambda state: True)
    monkeypatch.setenv("CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS", "12345")
    keys = ("BASH_DEFAULT_TIMEOUT_MS", "BASH_MAX_TIMEOUT_MS", "CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS", "CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS")
    (tmp_path/"client.py").write_text(CLIENT + f'(home/"limits").write_text(" ".join(os.environ.get(k, "缺失") for k in {keys!r}))\n')
    assert turn(tmp_path, counsel, *job, verdict="通过")[0] == ""
    assert (tmp_path/"limits").read_text() == f"900000 7200000 {wait} 0"
    # 同一个 Claude 客户端，只有临时代写才修 CI。
    _, prompt = json.loads((tmp_path/"calls").read_text())
    if len(job) == 2:
        assert "只审不改" in prompt and "CI 红了自己改到绿" not in prompt
    else:
        assert "CI 红了自己改到绿" in prompt and "只审不改" not in prompt


@pytest.mark.parametrize("kind", ["five_hour", "seven_day"])
def test_review_limit_waits(tmp_path, kind):
    # 审查碰到额度用尽，留在原会话等恢复，等得比没输出的时限久也不杀。
    (tmp_path/"client.py").write_text(f"""import json, time
for status in "rejected", "allowed":
    print(json.dumps(dict(type="rate_limit_event",rate_limit_info=dict(status=status,rateLimitType="{kind}",resetsAt=int(time.time())+500))), flush=True)
    if status == "rejected": time.sleep(4)
""" + CLIENT)
    assert turn(tmp_path, lambda state: counsel("231", HEAD, state=state, idle=2), verdict="通过")[0] == ""
    assert (tmp_path/"send.log").exists()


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
    # 旧单没有次数，连败从五分钟起。成功后重新计次，审查仍每五分钟一次。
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
    for _ in range(2):
        assert desk.single("231", HEAD, state=tmp_path) == why
        review, = set(note.parent.glob("*.json")) - {note}
        assert review.stat().st_mtime == clock + 300
        clock += 300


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
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, "verdict": "通过"}))
    assert desk.single(*job, state=tmp_path) == "" and roster.desks(tmp_path) == (set(), {job})


def test_writer_wakes_general(tmp_path, launch, online):
    # 写完交了回执就叫大将军。以前没人叫，最多等六小时。
    (online/"待写.csv").write_text("活,读,写,验\n甲,读,写,验\n")
    dispatch(tmp_path)
    assert (tmp_path/"wake").exists() and len([*tmp_path.glob("online/*/领写.json")]) == len([*tmp_path.glob("online/*/result.json")]) == 1
    dispatch(tmp_path)
    assert len((tmp_path/"calls").read_text().splitlines()) == 1


@pytest.mark.parametrize("change,why", [({"stop": "本人验证"}, "本人验证"), ({"check": "exit 3"}, "验收命令退出码 3"), ({"checkpoint": " "}, "回执字段不完整")])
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
    assert "resume" not in args and "大将军写手，" in prompt


def test_claude_resumes_own_session(tmp_path, online):
    (online/"额度-codex.json").write_text(json.dumps(dict(status="rejected", resetsAt=time.time()+500)))
    assert turn(tmp_path, counsel, "2", check="exit 3")[0]
    tree, = tmp_path.glob("online/*/tree")
    assert turn(tmp_path, counsel, "2")[0] == ""
    args, prompt = json.loads((tmp_path/"calls").read_text().splitlines()[-1])
    assert PARALLEL in prompt
    assert args[args.index("--resume")+1] == "会话一" and "--worktree" not in args
    assert (tmp_path/"clients").read_text().splitlines() == [f"claude {tree}"]*2 and not tree.exists()


def test_previous_claude_tree(tmp_path):
    # 换版前的待续单只有任务。保留旧树里的进度，不能把军师会话号当作 Codex 的线程号。
    note, tree, job = tmp_path/"online/旧", tmp_path/".claude/worktrees/旧", ("甲", "读", "写", "验")
    for place in note, tree: place.mkdir(parents=True)
    (note/"待续.json").write_text(json.dumps({"任务": job}))
    (note/"session.jsonl").write_text(json.dumps(dict(subtype="init", session_id="旧会话", cwd=str(tree))))
    assert counsel(*job, state=tmp_path) == ""
    args, _ = json.loads((tmp_path/"calls").read_text())
    assert (tmp_path/"clients").read_text().strip() == f"codex {tree}" and "resume" not in args and tree.exists()


@pytest.mark.parametrize("ahead,rest", [(7200, 7200), (-5, 3600), (60, 60), (420, 420)])
def test_pause_waits(tmp_path, ahead, rest):
    # 停在本人验证的，到回执写的复查时刻才再派，没写往后的就一小时，不每五分钟起一次。
    job = ("甲", "读", "写", "验")
    with desk.claim(tmp_path, job) as lock: desk.write_note(lock, job, 5)
    due = int(time.time()) + ahead
    (tmp_path/"plan.json").write_text(json.dumps({**GOOD, "stop": "本人验证", "next": due}))
    assert desk.single(*job, state=tmp_path) == "本人验证"
    note, = tmp_path.glob("online/在办/*.json")
    assert abs(note.stat().st_mtime - time.time() - rest) < 5 and roster.desks(tmp_path)[1]


@pytest.mark.parametrize("code,why,noise", [(75, "结论已定，等 ci 出结果再发", False), (1, "审查没发出去", True)])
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


def test_login_recovered_before_ci(tmp_path):
    assert turn(tmp_path, counsel, "231", HEAD, exit='{"type":"error","message":"401 Unauthorized"}')[0] == "登录失效"
    panel = tmp_path/"明山看板.md"
    assert "Claude 登录失效" in panel.read_text()
    (tmp_path/"send").write_text("#!/bin/sh\nexit 75\n")
    assert turn(tmp_path, counsel, "231", HEAD, verdict="通过")[0] == desk.EARLY
    assert "登录失效" not in panel.read_text().partition("\n\n")[0]
    assert json.loads((tmp_path/"online/额度.json").read_text()).get("status") != "rejected"
    (tmp_path/"send").write_text("#!/bin/sh\nexit 0\n")
    assert counsel("231", HEAD, state=tmp_path) == "" and len((tmp_path/"calls").read_text().splitlines()) == 2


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
    assert turn(tmp_path, counsel, "231", "c"*40, verdict="通过")[0] == ""
    assert desk.usage(path) == denied and "Claude 登录失效" not in panel.read_text()


@pytest.mark.parametrize("files,effort", [
    ("M\\0ops/risk/halt.py", "max"), ("M\\0README.md\\0M\\0ops/deploy/deploy.sh", "max"), ("A\\0user_data/strategies/P01.py", "max"), ("M\\0ops/research/整圈.py", "max"), ("A\\0新目录/x", "max"),
    ("M\\0ops/dispatch/roster.py\\0A\\0tests/test_board.py", "high"), ("M\\0ops/research/screen.py", "high")])
def test_effort(tmp_path, files, effort):
    # 碰真钱、守护、下单、换版的用最高档，其余用高档。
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
