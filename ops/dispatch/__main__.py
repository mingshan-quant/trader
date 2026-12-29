"""原生缺口：launchd 不认识未回执动作、单写锁和交易事件唤醒，两家命令行不重跑验收命令，也不按结论发 junshi-shencha。
不带参数，大将军跑一轮。带参数，起一个写手或审者做一件：
  2                README「整圈」第 2 环，第 3 环同样写法
  231 头提交       审 PR，头提交写满 40 位
  活 读 写 算做成  施工，一格一个参数
本机 host.json 的 root 是仓库，junshi-shencha 是发这个检查的命令，写成列表。程序在后面接上 PR 号、头提交、success 或 failure，理由走标准输入。退出 75 是 ci 还没出结果，过会儿再发。
待审 是列出待审 PR 的命令，写成列表，打印 [[优先级, PR 号, 头提交, 首选审者], …]：来源已核、ci 没红、这个头提交还没有结论的。两条命令都是 ops/dispatch/app.py。"""
import csv, fcntl, hashlib, json, os, re, shlex, shutil, signal, subprocess, sys, threading, time, uuid
from pathlib import Path
from ops.board import STATE, add, replace_file
from ops.dispatch import pending

SCHEMA = Path(__file__).resolve().with_name("schema.json")
MATERIAL = "选题只做加密市场自己的数据。先写谁被迫买卖、结果能改哪个决定、什么数算输。三段分别预热，有数的天数合计至少 571 天才开考。"
GENERAL = """大将军，已持写锁。这一轮只做：{}。读：AGENTS.md、{}。交：{}。算做成：{}。
checkpoint 写做了什么、停在哪、下一件。一轮只做手上能做完的：先合双绿的，再核。等 CI、等审查、等判卷、等整点，都不在这轮里等，收尾退出；看板有新留言、审查有结论、真钱有新成交，会立刻再起一轮。没有新事件，下一轮要等一小时，要早点再来就在收尾前碰一下状态目录里的 wake。正常 next=1、stop 为空；暂停时 next 写复查的 Unix 秒；全停 next=0。""" + MATERIAL
TASK = "这个会话只做：{}。读：AGENTS.md、{}。交：{}。算做成：{}，由 CI 和程序判。\n"
REPLY = "按给定格式回，退出。不合并，不登丞相，不读密钥。"
ADVISER = "军师，" + TASK + """独立审查，只审不改。只否决这份改动带来的错；主线上本来就有的写一句，不否决；ops/risk 以外，要两处同时坏才出事的也写一句，不否决。硬线照旧。先自己找反例，再看对方的说法。
找依赖只查当前审查工作树和下面的虚拟环境，不搜整个家目录或全机，不读凭据。先跑
{} -IB -c 'import importlib.util; print(importlib.util.find_spec("freqtrade"), importlib.util.find_spec("pytest"))'
缺 pytest 时，先复用本地依赖。若仍缺，用 mktemp -d 在工作树外建临时目录，照本仓 .github/workflows/ci.yml 用 pip install --target 装到那里。check 显式带上 PYTHONPATH（不加 -I），确保能重跑。不装系统级依赖，不降低验收标准。
""" + REPLY
AUDIT = ("审 PR #{}，头提交 {}", "verdict 写「通过」或「否决」，理由写 checkpoint；否决的，checkpoint 开头写【否决类别：会亏钱、越硬线、证据不成立】，只留成立的，会公开，后面的理由只留本机",
         "结论和 check 都不空，工作树还是头提交的原样，check 能证明结论，清掉没入库的文件后重跑退出 0")
WRITER = "大将军写手，" + TASK + MATERIAL + "有 PR 的，CI 红了自己改到绿。" + REPLY + """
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


def ledger(state):
    # 审查台账一行一条，逐行读。断电留下的半行、半个汉字只丢那一行，不拖垮别的。
    # 正好断在理由前面的也丢：空理由发不出去，留着就一直补发，不会重审。
    book = state / "online/审查.csv"
    lines = book.read_text(errors="replace").splitlines() if book.exists() else ()
    return [row for line in lines for row in csv.reader([line]) if len(row) == 5 and row[4].strip()]


def verdict(history, head):
    # 同一头两份结论相反，认否决，防后来的绿灯盖掉红灯。
    return max((r for r in reversed(history) if r[2] == head), key=lambda r: r[3] == "failure", default=None)


def enter(state, *row):
    # 上次断电留下半行的，先换行，免得这一行粘上去一起丢。
    with (state / "online/审查.csv").open("a+b") as f:
        if f.tell() and (f.seek(-1, 2), f.read(1))[1] != b"\n": f.write(b"\n")
    with (state / "online/审查.csv").open("a", newline="") as f: csv.writer(f).writerow(row)


EARLY = "结论已定，等 ci 出结果再发"
HANDOFF = ("额度用尽", "登录失效")


def send(host, env, job, light, why):
    sent = subprocess.run([*host["junshi-shencha"], *job, light], input=why.encode(), env=env, timeout=60, capture_output=True)
    if sent.returncode == os.EX_TEMPFAIL: raise ValueError(EARLY)
    if sent.returncode:
        why = pending.public_reason((sent.stderr or b"").decode(errors="replace").strip()) or f"退出码 {sent.returncode}"
        raise ValueError("审查没发出去，" + why)


def intact(tree, env, head):
    # 防没审过的代码动真钱。内容一样、提交不一样也不算，改过的、多出来的文件都不行。
    if git(tree, env, "rev-parse", "HEAD") != head or git(tree, env, "status", "--porcelain", "-unormal"):
        raise ValueError("工作树不是头提交的原样")


def desk(state):
    work = state / "online" / uuid.uuid4().hex
    work.mkdir(mode=0o700, parents=True)
    return work, {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","LANG","TMPDIR") if k in os.environ}


def write_note(lock, job, count=0):
    # 就地写，换文件会丢掉这张单的锁。
    note = {"任务": job}
    if len(job) != 2: note["次"] = count
    lock.seek(0)
    lock.truncate()
    lock.write(json.dumps(note, ensure_ascii=False))
    lock.flush()


def claim(state, job):
    # 一件活一张单，办着就锁着，锁随进程走，断电、被杀都自己放开。单子的修改时刻是最早能再派的时刻。正在办的，返回空。
    note = state / "online/在办" / (hashlib.sha256("\0".join(job).encode()).hexdigest()[:32] + ".json")
    note.parent.mkdir(parents=True, exist_ok=True)
    lock = note.open("a+")
    try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError: return lock.close()
    count = 0
    if len(job) != 2:
        lock.seek(0)
        try: count = json.load(lock).get("次", 0)
        except ValueError: pass  # 新单或断电留下的半张单
    write_note(lock, job, count + 1)
    return lock


def again(state, job, mine, client, env):
    # 先登记原树再撤旧单。会话没起或换边也保留改动，只有同一家能用上次的会话号。
    notes = []
    for note in (state / "online").glob("*/待续.json"):
        try: data = json.loads(note.read_text())
        except FileNotFoundError: continue  # 另一件刚领走
        if tuple(data["任务"]) == job: notes.append((note, data))
    tree, resume, why, joint = mine.with_name("tree"), None, "", False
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
        if data.get("工作树") and Path(data["工作树"]).is_dir():
            tree = Path(data["工作树"])
            # 未提交的前手改动也算写过。接手后再中断，仍要在提交里留下两家署名。
            joint = data.get("合写", False)
            if previous == client: resume = session
            elif git(tree, env, "status", "--porcelain", "-unormal") or git(tree, env, "rev-list", "-1", "main..HEAD"):
                joint = True
            why = failure.read_text().partition("\n")[0] if failure.exists() else "会话中途断了"
    env["GIT_AUTHOR_NAME"] = pending.JOINT if joint else pending.AUTHORS[client]
    replace_file(mine, json.dumps({"任务": job, "工作树": str(tree), "会话类型": client, "合写": joint}, ensure_ascii=False))
    for note, _ in notes: note.unlink()
    return tree, resume, why


def codex_limited(state):
    path = state / "online/额度-codex.json"
    info = json.loads(path.read_text()) if path.exists() else {}
    return info.get("startup", 0) + 1800 > time.time() or info.get("status") == "rejected" and info.get("resetsAt", 0) > time.time()


def broken(state):
    """后台大将军连着起不来，间隔拉到一小时了，见 tick。它自己照旧每小时再试，做成一轮就清掉。桌面一直在干、两小时没轮到它试，也不算坏。"""
    old = json.loads(f.read_text()) if (f := state / "next.json").exists() else {}
    return bool(old.get("坏") and time.time() < old["next"] + 7200)


def weekday(resets):
    """一周的额度到 resets 刷新，今天是第几天，1 到 7。"""
    return 7 - max(0, min(6, int((resets - time.time()) // 86400)))


def pace(state, env):
    """大将军一周的额度，十分钟读一次。用掉的不比日子过掉的多，敞开派；多了停新料，只派碰真钱的、登记、能送的料和候选；剩一成只派碰真钱的。读不到照敞开。「级」是还派的最后一级，见 pending.RANK。"""
    path = state / "online/额度-大将军.json"
    if path.exists() and time.time() - path.stat().st_mtime < 600: return json.loads(path.read_text())
    try:
        with subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, text=True) as proc:
            late = threading.Timer(20, proc.kill)
            late.start()
            try:
                for rows in ([{"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "trader", "title": "trader", "version": "1"}}}],
                             [{"method": "initialized"}, {"id": 2, "method": "account/rateLimits/read"}]):
                    print(*map(json.dumps, rows), sep="\n", file=proc.stdin, flush=True)
                    reply = next(r for r in map(json.loads, proc.stdout) if r.get("id") == rows[-1]["id"])
            finally:
                late.cancel()
                proc.kill()
        week = next(w for w in reply["result"]["rateLimits"].values() if isinstance(w, dict) and w.get("windowDurationMins") == 10080)
        used, day = week["usedPercent"] / 100, weekday(week["resetsAt"])
        level = 0 if used >= .9 else 1 if used > (day + 2) / 7 else 2
        said = f"一周用了 {used:.0%}，今天是第 {day} 天，" + ("只剩一成，只做碰真钱的急修", "用快了，先停新料，只做碰真钱的、登记、能送的料和候选", "敞开干，最多九路")[level]
    except Exception: level, said = 2, "读不到，照最多九路干"
    row = {"级": level, "话": f"大将军额度：{said}。"}
    replace_file(path, json.dumps(row, ensure_ascii=False))
    return row


def usage(path, window=None, *, started=0):
    if not window and not path.exists(): return {}
    with path.with_suffix(".lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = json.loads(path.read_text()) if path.exists() else {}
        row, now = dict(old), int(time.time())
        # 旧记录从落盘时刻起最多歇一小时。登录和额度各记各的，免得重新登录把限额也撤了。
        if row.get("status") == "rejected":
            row["resetsAt"] = min(row.get("resetsAt", 0), int(path.stat().st_mtime)+3600, now+3600)
        login, startup = row.pop("login", 0), row.pop("startup", 0)
        # 启动失败不改写平台的用量和刷新时刻，半小时后自动重试。
        if window and window.get("startup"): startup, window = time.time(), None
        if window and window.get("login"): login, window = time.time(), None
        # 迟到的旧报数不能盖掉仍有效的拒绝。
        if window and (row.get("status") != "rejected" or row["resetsAt"] <= now or
                       window.get("status") == "rejected" and window.get("resetsAt", 0) > row["resetsAt"]):
            row = {k: window[k] for k in ("status","resetsAt","utilization") if k in window}
            if row.get("status") == "rejected": row["resetsAt"] = min(row.get("resetsAt", now+3600), now+3600)
        if login > started: row["login"] = login
        if startup > started and startup + 1800 > now: row["startup"] = startup
        if row != old: replace_file(path, json.dumps(row))
        until = max(row.get("login", 0) + 3600, row.get("startup", 0) + 1800)
        if until > now: return dict(row, status="rejected", resetsAt=until)
        return row


def unavailable(state, host):
    """只剩一家时继续写，等第二家恢复再独审、发结论和入队。"""
    down = set()
    if codex_limited(state) or broken(state): down.add("codex")
    info = usage(state / "online/额度.json")
    if info.get("status") == "rejected" and info.get("resetsAt", 0) > time.time(): down.add("claude")
    path = state / "online/停派-御史"
    # 停派记录读坏时，御史本身也不会接活，不能把它算成已恢复的第二家。
    try:
        pause = json.loads(path.read_text()) if path.exists() else {}
        if not host.get("御史") or pause.get("refused") or pause.get("until", 0) > time.time(): down.add("yushi")
    except (OSError, ValueError, TypeError, AttributeError): down.add("yushi")
    return down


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
        beat, offset = start, 0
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
                            if quota(log, info):
                                try: os.killpg(proc.pid, signal.SIGKILL)
                                except ProcessLookupError: pass
                                raise ValueError("额度用尽")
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


def codex(work, tree, env, idle, ceiling, keep, *, main=False, effort="ultra", resume=None, review=False):
    # 写作的 result.json 是验收后的交付标记，不能让客户端提前落下。
    result, log = work / ("result.json" if main else "output.json"), work / "session.jsonl"
    args = ["codex", "-c", 'approval_policy="never"', "exec", *(["--ephemeral"] if main else []), "--ignore-user-config",
            "--sandbox", "danger-full-access", "-m", "gpt-6.3-astra", "--effort", effort,
            "-c", f"agents.max_concurrent_threads_per_session={12 if main else 8}", "-C", str(tree),
            "--output-schema", str(SCHEMA), "-o", str(result), "--json", *(["resume", resume] if resume else []), "-"]
    code = invoke(args, work / "prompt.txt", log, tree, env, idle, ceiling, keep)
    if code:
        why = reason(log, code)
        if why in HANDOFF:
            replace_file(work.parent / "额度-codex.json", json.dumps(dict(resetsAt=int(time.time())+1800, status="rejected",
                                                                        login=time.time() if why == "登录失效" else 0)))
        raise ValueError(why)
    return receipt(json.loads(result.read_text()), review=review)


def claude(work, tree, env, idle, keep, effort, *, pr=None, resume=None):
    env.update(CLAUDE_CODE_RETRY_WATCHDOG="0", CLAUDE_CODE_RETRY_WATCHDOG_USAGE_LIMIT_RECHECK_MS="300000",
               CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS="0", CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS="0",
               BASH_DEFAULT_TIMEOUT_MS="900000", BASH_MAX_TIMEOUT_MS="7200000")
    log = work / "session.jsonl"
    args = ["claude", "-p", "--model", "opus", "--effort", effort, "--permission-mode", "bypassPermissions",
            *(["--worktree", f"#{pr}"] if pr else ["--resume", resume] if resume else []),
            "--output-format", "stream-json", "--verbose", "--json-schema", SCHEMA.read_text()]
    started = time.time()
    try: code = invoke(args, work / "prompt.txt", log, tree, env, idle, float("inf"), keep, meter=True)
    finally:
        # 客户端可能在两次轮询之间报限额后退出，回执不全也得记。
        rows = events(log) if log.exists() else []
        denied = quota(log, next((r["rate_limit_info"] for r in reversed(rows) if r.get("type") == "rate_limit_event" and "rate_limit_info" in r), {}))
    seen = {k: v for row in rows if row.get("type") == "result" or row.get("subtype") == "init" for k, v in row.items()}
    if code or seen.get("is_error"):
        why = reason(log, code)
        if why == "登录失效": usage(work.parent / "额度.json", {"login":True})
        elif denied: why = "额度用尽"
        elif why == "额度用尽" and not denied: quota(log, {"status":"rejected"})
        raise ValueError(why)
    out = receipt(seen.get("structured_output"), review=bool(pr))
    usage(work.parent / "额度.json", started=started)
    return out, seen["cwd"] if pr else tree


def receipt(out, review=False):
    # 几家同一份格式，只认 schema.json。
    form = json.loads(SCHEMA.read_text())["properties"]
    if not (isinstance(out, dict) and all(type(out.get(key)) is {"integer": int, "string": str}[rule["type"]] and out[key] in rule.get("enum", [out[key]])
                                          for key, rule in form.items()) and out["next"] >= 0 and out["checkpoint"].strip()):
        raise ValueError("回执字段不完整")
    if review and not out["verdict"]: raise ValueError("审查没写结论")
    if review and not out["check"].strip(): raise ValueError("审查缺实跑命令")
    if review and out["stop"]: raise ValueError("审查还没完成")
    return out


def verify(check, where, env, log, idle, ceiling, keep=(), front=()):
    # 写法同 GitHub Actions 的 bash：中间一步失败就算失败，防后面的命令盖掉红的测试。时限和会话一样。
    if check.strip():
        log.parent.mkdir(parents=True, exist_ok=True)
        code = invoke([*front, "/bin/bash", "-eo", "pipefail", "-c", check], Path(os.devnull), log, where, env, idle, ceiling, keep)
        with log.open("a") as out: out.write(f"{time.strftime('%F %T %Z')} 退出码 {code}，命令 {check}\n")
        if code: raise ValueError(f"验收命令退出码 {code}")


def fail(exc, work, root, label, client):
    why = "子进程超时" if isinstance(exc, subprocess.TimeoutExpired) else str(exc) if type(exc) is ValueError else type(exc).__name__
    log = work / "session.jsonl"
    # 尾巴可能从半个汉字开始，不换掉，下一轮读它就会一直出错。
    (work / "failure.txt").write_text(why + "\n" + (log.read_bytes()[-2000:].decode(errors="replace") if log.exists() else ""))
    panel = root / "明山看板.md"
    text = f"{label} {why}"
    if not (why.startswith("审查没发出去") and panel.exists() and text in panel.read_text().partition("\n")[0].split(" ｜ ")):
        add("异常", text, work.name, root=root)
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
        cells = (AUDIT[0].format(*job), f"它的改动 git diff origin/main...{job[1]}，本机大文件在 {root}/策略库", *AUDIT[1:])
    elif len(job) == 1:
        cells = re.search(rf"(?m)^\| ({job[0]} [^|]*)\| 大将军[^|]*\|([^|]*)\|([^|]*)\|([^|]*)\|", (root / "README.md").read_text()).groups()
    todo, read, give, done = (cell.strip().rstrip("。") for cell in cells)
    name, number = re.split("[，。；：]", todo)[0], re.search(r"(?<![\d.])\d+\.\d+(?![\d.])", todo) if len(job) == 4 else None
    if idle is None: idle = 1800 if review else 7200
    keep = (lock.fileno(),) if lock else ()
    down = unavailable(state, host)
    client = "claude" if review or "codex" in down else "codex"
    if not review and client in down: return "额度用尽"
    work, env = desk(state)
    label = ("军师待重试 " if review else "写作待重试 ") + name
    # 条号查得到的，验收输出存 策略库/验收/条号-日期.txt，日期按日本时间。
    proof = root / "策略库/验收" / time.strftime(f"{number[0]}-%Y%m%d.txt", time.gmtime(time.time() + 32400)) if number else work / "check.txt"
    mine = work / "领写.json"
    # 客户端按 PR 号找工作树，旧的还在就直接进去，看不到新提交，也可能是别的会话正用着的。
    # 审 PR 就每次另克隆一份，在里面起会话，审完只删这一份，别的工作树一概不碰。
    own = work.resolve() / "repo"

    def session(tree, money, resume=None):
        # 只把客户端起不来当停派。git、验收命令、发检查出错都不能触发换人。
        try:
            if client == "codex":
                return codex(work, tree, env, idle, float("inf"), keep, effort="ultra" if not review or money else "high",
                             resume=resume, review=bool(review)), tree
            return claude(work, tree, env, idle, keep, "max" if money else "high", pr=job[0] if review else None, resume=resume)
        except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
            if isinstance(exc, (OSError, subprocess.TimeoutExpired)) or str(exc).startswith("客户端退出码"):
                path = work.parent / ("额度.json" if client == "claude" else "额度-codex.json")
                usage(path, {"startup": True})
            raise

    try:
        if review:
            if not host.get("junshi-shencha"): raise ValueError("本机 host.json 没写 junshi-shencha 的命令")
            git(root, env, "clone", "-q", root, own)
            git(own, env, "config", "remote.origin.url", git(root, env, "config", "--default", root, "--get", "remote.origin.url"))
            # 名单到领单之间可能换头。只取 PR 现在的头，旧 SHA 仍可下载也不审。
            ref = "refs/remotes/origin/review"
            git(own, env, "fetch", "-q", "origin", "main", f"+refs/pull/{job[0]}/head:{ref}")
            if git(own, env, "rev-parse", ref) != job[1]: raise ValueError("工作树不是头提交的原样")
            first = pending.preferred(git(own, env, "log", "--format=%an", f"origin/main..{job[1]}").splitlines())
            client = pending.reviewer(first, down)
            if not client or client == "yushi": return "等独审"
            who = pending.NAMES[client]
            label = who + "待重试 " + name
            history = [r for r in ledger(state) if r[:2] == ["实跑-" + who, job[0]]]
            if past := verdict(history, job[1]):
                send(host, env, job, *past[3:])
                notice(root, label)
                (state / "wake").touch()
                return ""
            # 上次的头被强推掉或旧对象不在，照初审办。复审也要看合并时夹带的改动。
            if history and re.fullmatch("[0-9a-f]{40}", history[-1][2]):
                old = history[-1][2]
                span = f"{old}..{job[1]}"
                try:
                    git(own, env, "merge-base", "--is-ancestor", old, job[1])
                    read = f"只审这些改动 git log -p --remerge-diff {span} ^origin/main，本机大文件在 {root}/策略库"
                except subprocess.CalledProcessError: pass
                else:
                    light, why = verdict(history, old)[3:]
                    read += f"。上次审过 {old}，结论 {light}，理由：{why}。有否决要核实是否解决"
            prompt = ADVISER.replace("军师，", who + "，", 1)
            (work / "prompt.txt").write_text(prompt.format(todo, read, give, done, shlex.quote(str(state / "ft/bin/python"))))
            if client == "codex": git(own, env, "checkout", "-q", "--detach", job[1])
            out, tree = session(own, pending.money(pending.changes(lambda *args: git(own, env, *args), job[1])))
            notice(root, label, client, work=work)
            if git(tree, env, "status", "--porcelain", "-uno"): raise ValueError("工作树不是头提交的原样")
            if Path(tree).resolve().is_relative_to(own): git(tree, env, "clean", "-ffdxq")
            intact(tree, env, job[1])
        else:
            tree, resume, why = again(state, job, mine, client, env)
            if client == "claude": env["JUNSHI"] = "1"
            if tree == work / "tree": git(root, env, "worktree", "add", "-b", "dajiangjun/" + work.name, tree, "main")
            app = shlex.join([str(state / "ft/bin/python"), "-IB", str(state / "host/ops/dispatch/app.py")])
            prompt = WRITER.replace("大将军写手", pending.NAMES[client] + "写手", 1).format(todo, read, give, done, root, app)
            (work / "prompt.txt").write_text(prompt + (f"\n上次没做成：{why}，在原树核对进度，接着修。" if why else ""))
            out, tree = session(tree, pending.money(pending.writes(give)), resume)
            notice(root, label, client, work=work)
        verify(out["check"], tree, env, proof, idle, float("inf"), keep if not review else ())
        if review:
            intact(tree, env, job[1])
            light = {"通过": "success", "否决": "failure"}[out["verdict"]]
            # 只有同一审者在这个头实跑过的结论能补发，旧台账没有这份证明。
            why = pending.PREFIX[client] + " ".join(out["checkpoint"].split())
            enter(state, "实跑-" + who, *job, light, why)
            send(host, env, job, light, why)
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
        if review: shutil.rmtree(own, ignore_errors=True)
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
        with (root / ".board.lock").open("ab") as board:
            fcntl.flock(board, fcntl.LOCK_EX)
            mark = wake.stat().st_mtime_ns if wake.exists() else 0
            alarms = panel.read_text(errors="replace").partition("\n")[0].split(" ｜ ")[1:] if panel.exists() else []
        # 桌面上的大将军干着活就碰「桌面」。停了 20 分钟，后台接上。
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
        todo = "；".join([*gap, "当天第一件，先资金和实盘异常，再推离真钱最近的一步", *(f"看板报 {s}" for s in alarms if not s.startswith("后台待重试 ")), pace(state, env)["话"].rstrip("。"),
            *([f"上一轮没做成（{lost.read_text().partition(chr(10))[0] if lost.exists() else '没有回执'}），先核远端，不重复发送"] if old.get("attempt") else []),
            *([f"上次回执写的是 {old['checkpoint']}"] if old.get("checkpoint") else [])])
        (work / "prompt.txt").write_text(GENERAL.format(todo.rstrip("。"), f"README.md「整圈」、{root}/策略库/令/现行.md", f"登记、看板首页（写时持 .board.lock），证据存 {work}",
                                                        f"{ceiling // 60} 分钟内交回执，check 在仓库根目录重跑退出 0"))
        out = None
        try:
            env["GIT_AUTHOR_NAME"] = pending.AUTHORS["codex"]
            out = codex(work, root, env, timeout, ceiling, (lock.fileno(),), main=True)
            notice(root, "后台待重试", "codex", work=work)
            old["checkpoint"] = out["checkpoint"]  # 验收没过也留着，下一轮接着修
            # 同一条验收命令的前后两步不能各跑在一版。只在重跑时挡仓库追平。
            if out["check"].strip():
                with (state / "verify.lock").open("ab") as stable:
                    fcntl.flock(stable, fcntl.LOCK_EX)
                    verify(out["check"], root, env, work / "check.txt", timeout, ceiling)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            delay, why = min(3600, 2*old.get("retry",60)), fail(exc, work, root, "后台待重试", "codex")
            # 起不来才算坏，军师见了接着写、来修。没额度、没登录、活没做成的不算。
            start = out is None and why.startswith(("客户端退出码", "子进程超时", "FileNotFoundError", "PermissionError"))
            streak = min(3600, 2 * old.get("启动退避", old.get("retry", 60))) if start else 60
            if start: delay = streak  # 验收失败的长间隔不能拖慢启动重试和军师接手。
            replace_file(cursor, json.dumps(dict(old, attempt=work.name, seen=mark, next=int(time.time())+delay, retry=delay,
                         启动退避=streak, 坏=streak == 3600), ensure_ascii=False))
            return
        if out["stop"]: add("暂停", out["stop"], "pause-"+work.name, root=root)
        # 本人验证只停那件，其他事最迟一小时再看。全停只等事件。
        now = int(time.time())
        out["next"] = 0 if out["stop"] == "20%全停" else min(out["next"], now + 3600) if out["stop"] and out["next"] > now else now + 3600
        replace_file(cursor, json.dumps(dict(out, seen=mark, last=work.name), ensure_ascii=False))


def single(*args, state=STATE):
    # 派工起的是 --lock 加文件号，活写在单子里，不进命令行：本机有按命令行认下载进程的工具，会认错。手动起的自己领单。
    lock = os.fdopen(int(args[1]), "r+") if args[0] == "--lock" else claim(state, args)
    if not lock: return "这一件正在办"
    with lock:
        lock.seek(0)
        note = json.load(lock)
        job, why = note["任务"], None
        try:
            why = counsel(*job, state=state, lock=lock)
            return why
        finally:
            # 写作换边不等，已审只等 ci 的下一分钟补发，仍保留本人验证的复查时刻。
            due = os.fstat(lock.fileno()).st_mtime
            if len(job) == 2:
                delay = 55 if why == EARLY else 300
            elif why in ("", "本人验证", "20%全停") or why in HANDOFF:
                write_note(lock, job)
                delay = 0 if why else 300
            else:
                delay = min(3600, 300 * 2 ** (note.get("次", 1) - 1))
            if len(job) == 2 or why not in HANDOFF:
                os.utime(lock.fileno(), (max(time.time() + delay, due),) * 2)
            fcntl.flock(lock, fcntl.LOCK_UN)


if __name__ == "__main__": sys.exit((single(*sys.argv[1:]) if sys.argv[1:] else tick()) or None)
