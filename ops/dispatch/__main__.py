"""原生缺口：launchd 不认识未回执动作、单写锁和交易事件唤醒，两家命令行不重跑验收命令，也不按结论发 junshi-shencha。
不带参数，大将军跑一轮。带参数，起一个写手或军师做一件：
  2                README「整圈」第 2 环，第 3 环同样写法
  231 头提交       审 PR，头提交写满 40 位
  活 读 写 算做成  施工，一格一个参数
本机 host.json 的 root 是仓库，junshi-shencha 是发这个检查的命令，写成列表。程序在后面接上 PR 号、头提交、success 或 failure，理由走标准输入。退出 75 是 ci 还没出结果，过会儿再发。
待审 是列出待审 PR 的命令，写成列表，打印 [[优先级, PR 号, 头提交], …]：来源已核、ci 没红、这个头提交还没有结论的。两条命令都是 ops/dispatch/app.py。"""
import csv, fcntl, hashlib, json, os, re, shlex, shutil, signal, subprocess, sys, time, uuid
from pathlib import Path
from ops.board import STATE, add, daily, replace_file
from ops.dispatch import pending

SCHEMA = Path(__file__).resolve().with_name("schema.json")
GENERAL = """大将军，已持写锁。这一轮只做：{}。读：AGENTS.md、{}。交：{}。算做成：{}。
checkpoint 写做了什么、停在哪、下一件。一轮只做手上能做完的：先合双绿的，再核。等 CI、等审查、等判卷、等整点，都不在这轮里等，收尾退出；看板有新留言、审查有结论、真钱有新成交，会立刻再起一轮。没有新事件，下一轮要等六小时，要早点再来就在收尾前碰一下状态目录里的 wake。正常 next=1、stop 为空；暂停时 next 写复查的 Unix 秒；全停 next=0。"""
TASK = "这个会话只做：{}。读：AGENTS.md、{}。交：{}。算做成：{}，由 CI 和程序判。\n"
REPLY = "按给定格式回，退出。不合并，不登丞相，不读密钥。"
ADVISER = "军师，" + TASK + """独立审查，只审不改。先自己找反例，再看对方的说法。
找依赖只查当前审查工作树和下面的虚拟环境，不搜整个家目录或全机，不读凭据。先跑
{} -IB -c 'import importlib.util; print(importlib.util.find_spec("freqtrade"), importlib.util.find_spec("pytest"))'
缺 pytest 时，先复用本地依赖。若仍缺，用 mktemp -d 在工作树外建临时目录，照本仓 .github/workflows/ci.yml 用 pip install --target 装到那里。check 显式带上 PYTHONPATH（不加 -I），确保能重跑。不装系统级依赖，不降低验收标准。
""" + REPLY
WRITER = "大将军写手，" + TASK + "有 PR 的，CI 红了自己改到绿。" + REPLY + """
能拆的活明着派子 agent 并行：explorer 查，worker 写，另派一个专找反例；同一个文件只有一个人写；等他们都交回再收尾，没活的当场关。
本机大文件在 {}/策略库。需要提 PR 时，自己在当前工作树用大将军的 App 推当前分支 HEAD 并开 PR。正文走标准输入，分支填当前分支名。只用这个入口，不读凭据：
{} 写作 分支 标题"""


def git(where, env, *args):
    return subprocess.run(["git", *args], cwd=where, env=dict(env, GIT_TERMINAL_PROMPT="0"),
                          check=True, timeout=60, capture_output=True, text=True).stdout.strip()


def sync(root, env):
    if git(root, env, "symbolic-ref", "--short", "HEAD") != "main" or git(root, env, "status","--porcelain","-uno"):
        raise ValueError("本机分支或已跟踪文件待核")
    git(root, env, "fetch", "--no-tags", "origin", "main")
    ref = git(root, env, "rev-parse", "FETCH_HEAD")
    git(root, env, "merge", "--ff-only", ref)
    if git(root, env, "rev-parse", "HEAD") != ref:
        raise ValueError("本地主线领先，待核")


def content(tree, env, head):
    # 只追平主线，改动没变，算出来就一样。--stable 不认缩进，缩进一改意思就变，所以用 --verbatim。
    diff = subprocess.run(["git","diff","--binary",f"origin/main...{head}"], cwd=tree, env=env, check=True, timeout=60, capture_output=True).stdout
    return subprocess.run(["git","patch-id","--verbatim"], input=diff, cwd=tree, env=env, check=True, timeout=60, capture_output=True).stdout.decode().partition(" ")[0]


def only_caught_up(tree, env, head, past):
    # 从 past 到 head，中间每一步都只是把主线合进来，追了几次都算。合并得和 git 自动合的一字不差才算：
    # content 不看行号，同一处改动挪到上下文一样的另一处，它比不出来。自动合不了、手工解的冲突，重审。
    while head != past:
        parents = git(tree, env, "show", "-s", "--format=%P", head).split()
        if len(parents) != 2 or parents[1] not in (git(tree, env, "rev-parse", "origin/main"), git(tree, env, "merge-base", parents[1], "origin/main")): return False
        try: merged = git(tree, env, "merge-tree", "--write-tree", *parents)
        except subprocess.CalledProcessError: return False
        if merged != git(tree, env, "rev-parse", head + "^{tree}"): return False
        head = parents[0]
    return True


def ledger(state):
    # 审查台账一行一条，逐行读。断电留下的半行、半个汉字只丢那一行，不拖垮别的。
    # 正好断在理由前面的也丢：空理由发不出去，留着就一直补发，不会重审。
    book = state / "online/审查.csv"
    lines = book.read_text(errors="replace").splitlines() if book.exists() else ()
    return [row for line in lines for row in csv.reader([line]) if len(row) == 5 and row[4].strip()]


def enter(state, *row):
    # 上次断电留下半行的，先换行，免得这一行粘上去一起丢。
    with (state / "online/审查.csv").open("a+b") as f:
        if f.tell() and (f.seek(-1, 2), f.read(1))[1] != b"\n": f.write(b"\n")
    with (state / "online/审查.csv").open("a", newline="") as f: csv.writer(f).writerow(row)


EARLY = "结论已定，等 ci 出结果再发"
HANDOFF = ("额度用尽", "登录失效")


def send(host, env, job, light, why):
    code = subprocess.run([*host["junshi-shencha"], *job, light], input=why.encode(), env=env, timeout=60, capture_output=True).returncode
    if code: raise ValueError(EARLY if code == os.EX_TEMPFAIL else "审查没发出去")


def intact(tree, env, head):
    # 防没审过的代码动真钱。内容一样、提交不一样也不算，改过的、多出来的文件都不行。
    if git(tree, env, "rev-parse", "HEAD") != head or git(tree, env, "status", "--porcelain", "-unormal"):
        raise ValueError("工作树不是头提交的原样")


def desk(state):
    work = state / "online" / uuid.uuid4().hex
    work.mkdir(mode=0o700, parents=True)
    return work, {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","LANG","TMPDIR") if k in os.environ}


def claim(state, job):
    # 一件活一张单，办着就锁着，锁随进程走，断电、被杀都自己放开。单子的修改时刻是最早能再派的时刻。正在办的，返回空。
    note = state / "online/在办" / (hashlib.sha256("\0".join(job).encode()).hexdigest()[:32] + ".json")
    note.parent.mkdir(parents=True, exist_ok=True)
    lock = note.open("a+")
    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: return lock.close()
    lock.truncate(0)
    lock.write(json.dumps({"任务": job}, ensure_ascii=False))
    lock.flush()
    return lock


def again(state, job, mine, client):
    # 先登记原树再撤旧单。会话没起或换边也保留改动，只有同一家能用上次的会话号。
    notes = []
    for note in (state / "online").glob("*/待续.json"):
        try: data = json.loads(note.read_text())
        except FileNotFoundError: continue  # 另一件刚领走
        if tuple(data["任务"]) == job: notes.append((note, data))
    tree, resume, why = mine.with_name("tree"), None, ""
    if notes:
        note, data = max(notes, key=lambda pair: pair[0].stat().st_mtime_ns)
        log, failure = note.with_name("session.jsonl"), note.with_name("failure.txt")
        rows = events(log) if log.exists() else []
        previous = data.get("会话类型", "claude")
        if previous == "codex":
            session = next((r.get("thread_id") for r in rows if r.get("type") == "thread.started"), None)
        else:
            init = next((r for r in rows if r.get("subtype") == "init"), {})
            session = init.get("session_id")
            if init.get("cwd"): data.setdefault("工作树", init["cwd"])  # 旧版只在日志里记工作树
        if data.get("工作树") and Path(data["工作树"]).is_dir():
            tree = Path(data["工作树"])
            if previous == client: resume = session
            why = failure.read_text().partition("\n")[0] if failure.exists() else "会话中途断了"
    replace_file(mine, json.dumps({"任务": job, "工作树": str(tree), "会话类型": client}, ensure_ascii=False))
    for note, _ in notes: note.unlink()
    return tree, resume, why


def codex_limited(state):
    path = state / "online/额度-codex.json"
    info = json.loads(path.read_text()) if path.exists() else {}
    return info.get("status") == "rejected" and info.get("resetsAt", 0) > time.time()


def usage(path, window=None, *, started=0):
    if not window and not path.exists(): return {}
    with path.with_suffix(".lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = json.loads(path.read_text()) if path.exists() else {}
        row, now = dict(old), int(time.time())
        # 旧记录从落盘时刻起最多歇一小时。登录和额度各记各的，免得重新登录把限额也撤了。
        if row.get("status") == "rejected":
            row["resetsAt"] = min(row.get("resetsAt", 0), int(path.stat().st_mtime)+3600, now+3600)
        login = row.pop("login", 0)
        if window and window.get("login"): login, window = time.time(), None
        # 迟到的旧报数不能盖掉仍有效的拒绝。
        if window and (row.get("status") != "rejected" or row["resetsAt"] <= now or
                       window.get("status") == "rejected" and window.get("resetsAt", 0) > row["resetsAt"]):
            row = {k: window[k] for k in ("status","resetsAt","utilization") if k in window}
            if row.get("status") == "rejected": row["resetsAt"] = min(row.get("resetsAt", now+3600), now+3600)
        if login > started: row["login"] = login
        if row != old: replace_file(path, json.dumps(row))
        if row.get("login", 0) + 3600 > now: return dict(row, status="rejected", resetsAt=login+3600)
        return row


def quota(log, info):
    denied = info.get("status") == "rejected"
    window = info if denied else info.get("unifiedWindows", {}).get("five_hour", {})
    if window: usage(log.parents[1] / "额度.json", window)
    return denied


def invoke(args, source, log, root, env, idle, ceiling, keep=(), meter=False):
    # 输出直接进本机文件。文件 idle 秒没变长，或总共满 ceiling 秒，连子进程一起杀。
    with source.open("rb") as feed, log.open("ab") as out, subprocess.Popen(
            args, stdin=feed, stdout=out, stderr=subprocess.STDOUT, cwd=root, env=env, pass_fds=keep, start_new_session=True) as proc:
        size, start = 0, time.monotonic()
        beat, offset, waiting = start, 0, False
        while True:
            try: return proc.wait(min(1, idle / 4))
            except subprocess.TimeoutExpired:
                now, grown = time.monotonic(), os.fstat(out.fileno()).st_size
                if meter and grown != size:
                    with log.open("rb") as stream:
                        stream.seek(offset)
                        for line in stream:
                            if not line.endswith(b"\n"): break
                            offset += len(line)
                            if b'"rate_limit_event"' not in line: continue
                            try: info = json.loads(line)["rate_limit_info"]
                            except (ValueError, KeyError, TypeError): continue
                            waiting = quota(log, info)
                if waiting and meter == "review": continue  # 审查等多久由客户端定
                if grown != size: size, beat = grown, now
                if now < min(beat + idle, start + ceiling): continue
                try: os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                raise


def events(log):
    # 标准错误也进这个文件，没换行的杂音会粘在 JSON 前面，从第一个 {" 读起。
    rows = []
    for line in log.read_bytes().split(b"\n"):
        try: rows.append(json.loads(line[line.find(b'{"'):]))
        except ValueError: continue
    return [row for row in rows if isinstance(row, dict)]


def reason(log, code):
    # 额度用尽和登录失效，当时就要写上看板。看板只写固定说法，原话留在本机，防凭据跟着出去。
    said = str([row for row in events(log) if row.get("type") in ("error", "turn.failed") or row.get("is_error")][-1:])
    return next((name for name, sign in (("额度用尽", "usage[ _]limit|hit your .{0,20}limit"), ("登录失效", "unauthorized|not logged in|/login|sign in again"))
                 if re.search(sign, said, re.I)), f"客户端退出码 {code}")


def codex(work, tree, env, idle, ceiling, keep, *, main=False, effort="ultra", resume=None):
    # 写作的 result.json 是验收后的交付标记，不能让客户端提前落下。
    result, log = work / ("result.json" if main else "output.json"), work / "session.jsonl"
    args = ["codex", "-c", 'approval_policy="never"', "exec", *(["--ephemeral"] if main else []), "--ignore-user-config",
            "--sandbox", "danger-full-access", "-m", "gpt-6.3-astra", "--effort", effort,
            "-c", f"agents.max_concurrent_threads_per_session={12 if main else 4}", "-C", str(tree),
            "--output-schema", str(SCHEMA), "-o", str(result), "--json", *(["resume", resume] if resume else []), "-"]
    code = invoke(args, work / "prompt.txt", log, tree, env, idle, ceiling, keep)
    if code:
        why = reason(log, code)
        if why in HANDOFF:
            replace_file(work.parent / "额度-codex.json", json.dumps(dict(resetsAt=int(time.time())+1800, status="rejected",
                                                                        login=time.time() if why == "登录失效" else 0)))
        raise ValueError(why)
    return receipt(json.loads(result.read_text()))


def claude(work, tree, env, idle, keep, effort, *, pr=None, resume=None):
    env.update(CLAUDE_CODE_RETRY_WATCHDOG="1" if pr else "0", CLAUDE_CODE_RETRY_WATCHDOG_USAGE_LIMIT_RECHECK_MS="300000",
               # 审查最多在原会话等五个半小时。写作遇限交还原树，等进程退出才换人。
               CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS="19800000" if pr else "0",
               CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS="0",
               BASH_DEFAULT_TIMEOUT_MS="900000", BASH_MAX_TIMEOUT_MS="7200000")
    log = work / "session.jsonl"
    args = ["claude", "-p", "--model", "opus", "--effort", effort, "--permission-mode", "bypassPermissions",
            *(["--worktree", f"#{pr}"] if pr else ["--resume", resume] if resume else []),
            "--output-format", "stream-json", "--verbose", "--json-schema", SCHEMA.read_text()]
    started = time.time()
    try: code = invoke(args, work / "prompt.txt", log, tree, env, idle, float("inf"), keep, meter="review" if pr else "write")
    finally:
        # 客户端可能在两次轮询之间报限额后退出，回执不全也得记。
        rows = events(log) if log.exists() else []
        denied = quota(log, next((r["rate_limit_info"] for r in reversed(rows) if r.get("type") == "rate_limit_event" and "rate_limit_info" in r), {}))
    seen = {k: v for row in rows if row.get("type") == "result" or row.get("subtype") == "init" for k, v in row.items()}
    if code or seen.get("is_error"):
        why = reason(log, code)
        if why == "登录失效": usage(work.parent / "额度.json", {"login":True})
        elif denied and not pr: why = "额度用尽"
        elif why == "额度用尽" and not denied: quota(log, {"status":"rejected"})
        raise ValueError(why)
    out = receipt(seen.get("structured_output"), review=bool(pr))
    usage(work.parent / "额度.json", started=started)
    return out, seen["cwd"] if pr else tree


def receipt(out, review=False):
    # 两家同一份格式，只认 schema.json。
    form = json.loads(SCHEMA.read_text())["properties"]
    if not (isinstance(out, dict) and all(type(out.get(key)) is {"integer": int, "string": str}[rule["type"]] and out[key] in rule.get("enum", [out[key]])
                                          for key, rule in form.items()) and out["next"] >= 0 and out["checkpoint"].strip()):
        raise ValueError("回执字段不完整")
    if review and not out["verdict"]: raise ValueError("审查没写结论")
    return out


def verify(check, where, env, log, idle, ceiling, keep=()):
    # 写法同 GitHub Actions 的 bash：中间一步失败就算失败，防后面的命令盖掉红的测试。时限和会话一样。
    if check.strip():
        log.parent.mkdir(parents=True, exist_ok=True)
        code = invoke(["/bin/bash", "-eo", "pipefail", "-c", check], Path(os.devnull), log, where, env, idle, ceiling, keep)
        with log.open("a") as out: out.write(f"{time.strftime('%F %T %Z')} 退出码 {code}，命令 {check}\n")
        if code: raise ValueError(f"验收命令退出码 {code}")


def fail(exc, work, root, label, client):
    why = "子进程超时" if isinstance(exc, subprocess.TimeoutExpired) else str(exc) if type(exc) is ValueError else type(exc).__name__
    log = work / "session.jsonl"
    # 尾巴可能从半个汉字开始，不换掉，下一轮读它就会一直出错。
    (work / "failure.txt").write_text(why + "\n" + (log.read_bytes()[-2000:].decode(errors="replace") if log.exists() else ""))
    add("异常", f"{label} {why}", work.name, root=root)
    if why == "登录失效": notice(root, label, client, expired=True)
    return why


def notice(root, label, client=None, *, expired=False, work=None):
    # 做成了，去掉这一件的待重试。换边写成还不能撤原客户端的登录提醒。
    with (root / ".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        panel = root / "明山看板.md"
        if not panel.exists(): return
        if work:
            limit = work.parent / ("额度.json" if client == "claude" else "额度-codex.json")
            if limit.exists() and json.loads(limit.read_text()).get("login", 0) > (work / "prompt.txt").stat().st_mtime: return
        old = panel.read_text()
        front, sep, tail = old.partition("\n\n")
        lines = front.split("\n")
        if not expired: lines[0] = " ｜ ".join(s for s in lines[0].split(" ｜ ") if not s.startswith(label + " "))
        if client:
            item = f"{client.capitalize()} 登录失效，请重新登录"
            i = next((i for i, s in enumerate(lines) if s.startswith("等明山的事")), len(lines))
            if expired and i == len(lines): lines.append("等明山的事")
            if i < len(lines) and (expired or item in lines[i]):
                rest = [s for s in lines[i].removeprefix("等明山的事").strip().split(" ｜ ") if s not in ("", "没有", item)]
                if expired: rest.append(item)
                lines[i] = "等明山的事　" + (" ｜ ".join(rest) or "没有")
        if (text := "\n".join(lines) + sep + tail) != old: replace_file(panel, text)


def counsel(*job, state=STATE, idle=None, lock=None):
    """做成返回空，没做成返回原因，由派工再派。不等写锁，不限总时长。lock 是这一件的单子，交给会话一起拿着：派工的进程没了、会话还在，也不会再派一遍。"""
    host = json.loads((state / "host.json").read_text())
    root, review, cells = Path(host["root"]), re.fullmatch(r"\d+ [0-9a-f]{40}", " ".join(job)), job
    if review:
        cells = (f"审 PR #{job[0]}，头提交 {job[1]}", f"它的改动 git diff origin/main...{job[1]}，本机大文件在 {root}/策略库",
                 "verdict 写「通过」或「否决」，理由写 checkpoint；否决的，checkpoint 开头写【否决类别：会亏钱、越硬线、证据不成立】，只留成立的，会公开，后面的理由只留本机", "结论不空，工作树还是头提交的原样，check 能证明结论，清掉没入库的文件后重跑退出 0")
    elif len(job) == 1:
        cells = re.search(rf"(?m)^\| ({job[0]} [^|]*)\| 大将军[^|]*\|([^|]*)\|([^|]*)\|([^|]*)\|", (root / "README.md").read_text()).groups()
    todo, read, give, done = (cell.strip().rstrip("。") for cell in cells)
    name, number = re.split("[，。；：]", todo)[0], re.search(r"(?<![\d.])\d+\.\d+(?![\d.])", todo) if len(job) == 4 else None
    if idle is None: idle = 1800 if review else 7200
    keep = (lock.fileno(),) if lock else ()
    client = "claude" if review or codex_limited(state) else "codex"
    if not review and client == "claude":
        # 名单排好后额度也可能变。手动领单也只在用不到七成时转给军师。
        info = usage(state / "online/额度.json")
        if info.get("resetsAt", 0) > time.time() and (info.get("status") == "rejected" or info.get("utilization", 0) >= .7):
            return "额度用尽"
    work, env = desk(state)
    label = ("军师待重试 " if review else "写作待重试 ") + name
    # 条号查得到的，验收输出存 策略库/验收/条号-日期.txt，日期按日本时间。
    proof = root / "策略库/验收" / time.strftime(f"{number[0]}-%Y%m%d.txt", time.gmtime(time.time() + 32400)) if number else work / "check.txt"
    mine = work / "领写.json"
    # 客户端按 PR 号找工作树，旧的还在就直接进去，看不到新提交，也可能是别的会话正用着的。
    # 审 PR 就每次另克隆一份，在里面起会话，审完只删这一份，别的工作树一概不碰。
    own, effort = work / "repo", "high"
    try:
        if review:
            if not host.get("junshi-shencha"): raise ValueError("本机 host.json 没写 junshi-shencha 的命令")
            git(root, env, "clone", "-q", root, own)
            git(own, env, "config", "remote.origin.url", git(root, env, "config", "--default", root, "--get", "remote.origin.url"))
            git(own, env, "fetch", "-q", "origin", "main", job[1])
            same = content(own, env, job[1])
            # 一样的补丁也可能来自另一份 PR 或重写的分支。只沿用本 PR 的，而且审过以后只追平过主线。
            # 同一份改动有过否决，就按否决沿用，不管后来那份说什么。防两个会话审出相反的结论，合一次主线红灯就变绿。
            # 没改代码想复审，补一个空提交。
            history = [row for row in ledger(state) if row[1] == job[0]]
            for past in sorted(reversed(history if same else []), key=lambda row: row[3] != "failure"):
                # 就是这个头审过，只是上次没发出去，原话补发，不重审。
                resend = past[:3] == [same, *job]
                if resend or past[0] == same and only_caught_up(own, env, job[1], past[2]):
                    if not resend:
                        past[4] = f"改动和 {past[2]} 一样，只追平了主线，沿用那次的结论，没有重审。\n{past[4]}"
                    send(host, env, job, past[3], past[4])
                    if not resend: enter(state, same, *job, past[3], past[4].partition("\n")[2])
                    notice(root, "军师待重试 " + name)
                    (state / "wake").touch()  # 结论送到了，叫大将军来合或退回
                    return ""
            # 只看本 PR 最后一次审过的头。强推掉了或旧对象不在，照初审办。
            if history and re.fullmatch("[0-9a-f]{40}", history[-1][2]):
                old = history[-1][2]
                _, _, _, light, why = next((r for r in reversed(history) if r[2] == old and r[3] == "failure"), history[-1])
                try:
                    git(own, env, "merge-base", "--is-ancestor", old, job[1])
                    # 冲突时选回旧内容，旧新之间看不出撤掉了主线的改动。每个合并都能核成自动追平才缩小范围。
                    merges = git(own, env, "rev-list", "--merges", "--parents", f"{old}..{job[1]}", "^origin/main")
                    changed = git(own, env, "log", "--no-merges", "--format=", "--name-only", f"{old}..{job[1]}", "^origin/main")
                    if changed and git(own, env, "diff", "--name-only", old, job[1]) and all(only_caught_up(own, env, *line.split()[:2]) for line in merges.splitlines()):
                        read = f"只审这些改动 git diff {old} {job[1]}，主线带进来的不审，本机大文件在 {root}/策略库"
                        if merges: read += f"。核对 git log --no-merges -p {old}..{job[1]} ^origin/main，别漏掉追平后又撤回的改动"
                    read += f"。上次审过 {old}，结论 {light}，理由：{why}。有否决要核实是否解决"
                except subprocess.CalledProcessError: pass
            (work / "prompt.txt").write_text(ADVISER.format(todo, read, give, done, shlex.quote(str(state / "ft/bin/python"))))
            names = git(own, env, "diff", "--name-status", "--no-renames", "-z", f"origin/main...{job[1]}").split("\0")
            if pending.money([{"status": {"A": "added", "D": "removed"}.get(kind, "modified"), "filename": file} for kind, file in zip(names[::2], names[1::2])]): effort = "max"
            out, tree = claude(work, own, env, idle, keep, effort, pr=job[0])
            notice(root, label, client, work=work)
            intact(tree, env, job[1])
            # 被忽略的文件核对时看不见，却能让验收过，先清掉。只清自己克隆里的。
            if Path(tree).resolve().is_relative_to(own.resolve()): git(tree, env, "clean", "-ffdxq")
        else:
            tree, resume, why = again(state, job, mine, client)
            if tree == work / "tree": git(root, env, "worktree", "add", "-b", "dajiangjun/" + work.name, tree, "main")
            app = shlex.join([str(state / "ft/bin/python"), "-IB", str(state / "host/ops/dispatch/app.py")])
            prompt = WRITER.format(todo, read, give, done, root, app)
            (work / "prompt.txt").write_text(prompt + (f"\n上次没做成：{why}，在原树核对进度，接着修。" if why else ""))
            files = re.split(r"[\s、，,；;`]+", give) if len(job) == 4 else []
            money = pending.money([{"status": "modified", "filename": f} for f in files if f])
            if client == "codex":
                out = codex(work, tree, env, idle, float("inf"), keep, effort="ultra", resume=resume)
            else:
                out, tree = claude(work, tree, env, idle, keep, "max" if money else "high", resume=resume)
            notice(root, label, client, work=work)
        verify(out["check"], tree, env, proof, idle, float("inf"), keep if not review else ())
        if review:
            intact(tree, env, job[1])
            light = {"通过": "success", "否决": "failure"}[out["verdict"]]
            # 先记账再发。审的途中 PR 追平了主线，这个头就发不出去，记下了，新的头才沿用得上。
            enter(state, same, *job, light, " ".join(out["checkpoint"].split()))
            send(host, env, job, light, out["checkpoint"])
        elif out["stop"]:
            # 停在本人验证的不算交回。到它写的复查时刻接着原会话干，没写的一小时后。
            (work / "failure.txt").write_text(out["stop"])
            mine.rename(work / "待续.json")
            until = out["next"] if out["next"] > time.time() else time.time() + 3600
            if lock: os.utime(lock.fileno(), (until, until))
        # 验收过了才算交回，派工认这份。写和审都叫大将军来接。
        replace_file(work / "result.json", json.dumps(out, ensure_ascii=False))
        (state / "wake").touch()
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        if mine.exists(): mine.rename(work / "待续.json")
        if str(exc) == EARLY: return EARLY  # 已记账，下次补发，不是异常
        why = fail(exc, work, root, label, client)
        if not review and why in HANDOFF: (state / "wake").touch()
        return why
    finally:
        shutil.rmtree(own, ignore_errors=True)
    if not review and not out["stop"] and tree.parent.parent == work.parent and tree.name == "tree":
        # 只收自己开的树。没提交的改动由 git 拦住，交付已完成，不再重复提 PR。
        try: git(root, env, "worktree", "remove", tree)
        except (OSError, subprocess.SubprocessError): add("异常", f"写作工作树待清理 {name}", "tree-" + work.name, root=root)
    if out["stop"]: add("暂停", f"{name} {out['stop']}", "pause-" + work.name, root=root)
    return out["stop"]


def tick(state=STATE, timeout=1800, ceiling=3600):
    with (state / "writer.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        cursor, wake = state / "next.json", state / "wake"
        old = json.loads(cursor.read_text()) if cursor.exists() else {}
        root, stop = Path(json.loads((state / "host.json").read_text())["root"]), old.get("stop", "")
        panel = root / "明山看板.md"
        try: daily(root, state)
        except (OSError, ValueError, TypeError, KeyError, AttributeError): print("看板统计待核", flush=True)
        with (root / ".board.lock").open("ab") as board:
            fcntl.flock(board, fcntl.LOCK_EX)
            mark = wake.stat().st_mtime_ns if wake.exists() else 0
            alarms = panel.read_text(errors="replace").partition("\n")[0].split(" ｜ ")[1:] if panel.exists() else []
        # 会话记录留 14 天，回执、领取记录和审查台账不动。
        for log in (state / "online").glob("*/session.jsonl"):
            if time.time() - log.stat().st_mtime > 14 * 86400: log.unlink()
        # 干活的仓库和跑后台程序的 host，每分钟都追平主线，桌面在忙也追。仓库里正改着东西就先不动它。
        env = {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","LANG","TMPDIR") if k in os.environ}
        for tree in filter(Path.exists, (root, state / "host")):
            try: sync(tree, env); notice(root, tree.name + "没追平主线")
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                if tree != root: add("异常", f"{tree.name}没追平主线 {type(exc).__name__}", time.strftime("host-%F"), root=root)
        # 桌面上的大将军干着活就碰「桌面」。它在，后台只更新看板日报，不起第二个；停了 20 分钟，后台接上。
        if (state / "桌面").exists() and time.time() - (state / "桌面").stat().st_mtime < 1200: return
        if codex_limited(state): return  # 保留唤醒事件，到点再试，免得反复被拒把窗口往后推
        due = 0 < old.get("next", 0) <= time.time()
        if mark == old.get("seen", 0) and not due and (old.get("next") or stop == "20%全停"): return
        work, env = desk(state)
        replace_file(cursor, json.dumps(dict(old, attempt=work.name), ensure_ascii=False))
        # 看板全文不再读，首行的异常由程序带进来，被事件叫醒时才知道先处理什么。
        lost = state / "online" / old.get("attempt", "") / "failure.txt"
        # 仓库脏了或不在 main，能收拾的正是这一轮。照起，把原因带进去，不然每小时失败一次，一直等人。
        try: sync(root, env); gap = []
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            gap = [f"仓库没追平主线（{exc if type(exc) is ValueError else type(exc).__name__}），第一件先收拾：没入库的改动另存分支，不丢，再回到 main 追平"]
        todo = "；".join([*gap, "当天第一件，先资金和实盘异常，再推离真钱最近的一步", *(f"看板报 {s}" for s in alarms if not s.startswith("后台待重试 ")),
            *([f"上一轮没做成（{lost.read_text().partition(chr(10))[0] if lost.exists() else '没有回执'}），先核远端，不重复发送"] if old.get("attempt") else []),
            *([f"上次回执写的是 {old['checkpoint']}"] if old.get("checkpoint") else [])])
        (work / "prompt.txt").write_text(GENERAL.format(todo.rstrip("。"), f"README.md「整圈」、{root}/策略库/令/现行.md", f"登记、看板首页（写时持 .board.lock），证据存 {work}",
                                                        f"{ceiling // 60} 分钟内交回执，check 在仓库根目录重跑退出 0"))
        try:
            out = codex(work, root, env, timeout, ceiling, (lock.fileno(),), main=True)
            notice(root, "后台待重试", "codex", work=work)
            old["checkpoint"] = out["checkpoint"]  # 验收没过也留着，下一轮接着修
            verify(out["check"], root, env, work / "check.txt", timeout, ceiling)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            delay = min(3600, 2*old.get("retry",60))
            replace_file(cursor, json.dumps(dict(old, attempt=work.name, seen=mark,
                         next=int(time.time())+delay, retry=delay),ensure_ascii=False))
            fail(exc, work, root, "后台待重试", "codex")
            return
        if out["stop"]: add("暂停", out["stop"], "pause-"+work.name, root=root)
        # 没有新事件，六小时后再来。暂停却没写往后的复查时间，也按六小时，防每分钟起一轮。全停只等事件，回执写了时间也不认。
        if out["stop"] == "20%全停": out["next"] = 0
        elif not out["stop"] or out["next"] <= time.time(): out["next"] = int(time.time()) + 21600
        replace_file(cursor, json.dumps(dict(out, seen=mark, last=work.name), ensure_ascii=False))


def single(*args, state=STATE):
    # 派工起的是 --lock 加文件号，活写在单子里，不进命令行：本机有按命令行认下载进程的工具，会认错。手动起的自己领单。
    lock = os.fdopen(int(args[1]), "r+") if args[0] == "--lock" else claim(state, args)
    if not lock: return "这一件正在办"
    with lock:
        lock.seek(0)
        job, why = json.load(lock)["任务"], None
        try:
            why = counsel(*job, state=state, lock=lock)
            return why
        finally:
            # 写作换边不等，已审只等 ci 的下一分钟补发，仍保留本人验证的复查时刻。
            if len(job) == 2 or why not in HANDOFF:
                delay = 55 if len(job) == 2 and why == EARLY else 300
                os.utime(lock.fileno(), (max(time.time() + delay, os.fstat(lock.fileno()).st_mtime),) * 2)
            fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__": sys.exit((single(*sys.argv[1:]) if sys.argv[1:] else tick()) or None)
