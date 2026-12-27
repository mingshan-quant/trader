"""原生缺口：launchd 不认识 PR 优先级、写审并发和额度切换。
每分钟起一次，先派活再追平主线，下一分钟用的就是新合入的代码。每件活单独一个进程、一张上了锁的单子，单子在 online/在办。"""
import csv, fcntl, json, os, re, signal, subprocess, sys, time
from pathlib import Path, PurePath
from ops.board import STATE, add, daily, replace_file
from ops.dispatch import pending
from ops.dispatch.__main__ import broken, claim, codex_limited, notice, pace, sync, usage

FILE = re.compile(r"[^\s、，,；;。：（）()「」`]*\.[A-Za-z]\w*")
MOST = 8
WRITERS = 9
# 大将军的后台连着起不来，军师先修它。一天一件。
REPAIR = ("修大将军后台，codex 连着起不来", "状态目录 next.json 里 attempt 那一轮的 failure.txt 和 session.jsonl", "明山看板.md 写原因和怎么修的",
          "%F 这天 codex exec --ephemeral --skip-git-repo-check 只回一个好字 退出 0；要明山本人登录的，写进「等明山的事」就停")


def choose(state, reviews, writes, busy, cap, used=0, *, codex=False, claude=False, level=2):
    auditing = [j[0] for j in busy if len(j) == 2]
    room = max(0, cap - len(auditing))
    # 同一个 PR 正在审，新头等它审完。
    jobs = [] if claude else list(dict.fromkeys(j for j in reviews if j[0] not in auditing))[:room]

    # 只有 Codex 用尽、临时派给 Claude 写时，才为审查留三成额度。手动领的 README 环号也占一个写作名额。
    slots = WRITERS - sum(len(j) != 2 for j in busy)
    if not writes or slots <= 0 or codex and (claude or used >= .7): return jobs
    online = state / "online"
    taken = {tuple(json.loads(p.read_text())["任务"]) for p in online.glob("*/领写.json")}
    held = {f for j in busy if len(j) == 4 for f in FILE.findall(j[2])}
    for job in dict.fromkeys(j for j in writes if j not in busy and j not in taken):
        files = FILE.findall(job[2])
        if any(PurePath(a).match(b) or PurePath(b).match(a) for a in files for b in held): continue
        touched = [{"status": "modified" if os.path.exists(f) else "added", "filename": f} for f in re.split(r"[\s、，,；;`]+", job[2]) if f]  # 只写了目录的也认
        # 军师临时写，不碰真钱、规矩和派工，没写文件的看不出碰不碰，也留给大将军。大将军自己写，照一周的额度放。
        if (not files or pending.guarded(touched)) if codex else pending.rank(touched) > level: continue
        jobs.append(job)
        held.update(files)
        slots -= 1
        if not slots: break
    return jobs


def desks(state):
    # 单子锁着的正在办。没锁、没到再派时刻的先歇着。没锁又过了一天的，删。
    busy, resting = set(), set()
    for note in (state / "online/在办").glob("*.json"):
        with note.open("rb") as lock:
            try: job = tuple(json.load(lock)["任务"])
            except ValueError: continue  # 手动那边刚领、还没写完，或断电留下的空单
            try: fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError: busy.add(job); continue
            due = os.fstat(lock.fileno()).st_mtime
        if due > time.time(): resting.add(job)
        elif due < time.time() - 86400: note.unlink()
    return busy, resting


def start(job, lock):
    # 锁和单子传给子进程，这边退出也不放开。自成一个进程组，launchd 收走退出的派工时，不带走它。
    subprocess.Popen([sys.executable, "-B", "-m", "ops.dispatch", "--lock", str(lock.fileno())], cwd=Path(__file__).resolve().parents[2],
                     pass_fds=(lock.fileno(),), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, start_new_session=True)


def run(state=STATE):
    # 由本机 App 只读入口给出已核来源、CI 没红、尚无独审的 [优先级, PR号, 受审头]。不把讨论文本交给会话。
    with (state / "roster.lock").open("ab") as single:
        try: fcntl.flock(single, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        online, host = state / "online", json.loads((state / "host.json").read_text())
        root = Path(host["root"])
        env = {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","LANG","TMPDIR") if k in os.environ}
        try:
            busy, resting = desks(state)
            # 断电留下的单子交回原工作树接着写。
            for note in online.glob("*/领写.json"):
                if not note.with_name("result.json").exists() and tuple(json.loads(note.read_text())["任务"]) not in busy:
                    note.rename(note.with_name("待续.json"))
            def read(name, get):  # 一边的名单读不到，另一边照起，看板每天说一声
                try: return [job for job in get() if job not in resting]
                except (OSError, KeyError, ValueError, csv.Error, subprocess.SubprocessError) as exc:
                    add("异常", f"{name}名单读不到 {type(exc).__name__}", time.strftime(f"{name}-%F"), root=host["root"])
                    return []
            def rows():
                with (online / "待写.csv").open(newline="") as f: jobs = [tuple(r) for r in list(csv.reader(f))[1:] if len(r)==4 and all(r)]
                return [REPAIR[:3] + (time.strftime(REPAIR[3]),)] * down + jobs
            down = broken(state)
            # 额度用尽也读待审名单，给合并队列补发结论不花额度。
            def known():
                rows = [(str(i), sha) for _, i, sha in sorted(json.loads(subprocess.check_output(host["待审"], timeout=45)))]
                replace_file(online / "待审.json", json.dumps(rows))  # 御史照同一份名单审
                return [r for r in rows if not (host.get("御史") and pending.written(state, r[0]).exists())]  # 军师写的，御史审
            reviews = read("待审", known)
            limit = usage(online / "额度.json")
            left = limit.get("resetsAt", 0) - time.time()
            cap = MOST if 0 < left < 9000 and limit.get("utilization", 1) < .5 else 6
            used = limit.get("utilization", 0) if left > 0 else 0
            claude = limit.get("status") == "rejected" and left > 0
            level = pace(state, env)["级"]
            for job in choose(state, reviews, read("待写", rows), busy, cap, used, codex=codex_limited(state) or down, claude=claude, level=level):
                if lock := claim(state, job):
                    with lock: start(job, lock)
        finally:
            # 先派活，出错也追平。否则坏掉的单子会挡住派工程序自己的修复。
            for tree in filter(Path.exists, (root, state / "host")):
                try:
                    if tree == root:
                        with (state / "verify.lock").open("ab") as stable:
                            fcntl.flock(stable, fcntl.LOCK_EX | fcntl.LOCK_NB)
                            sync(root, env)
                    else: sync(tree, env)
                    notice(root, tree.name + "没追平主线")
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    if tree != root: add("异常", f"{tree.name}没追平主线 {type(exc).__name__}", time.strftime("host-%F"), root=root)
            try: daily(root, state)
            except (OSError, ValueError, TypeError, KeyError, AttributeError): print("看板统计待核", flush=True)
            # 会话记录留 14 天，回执、领取记录和审查台账不动。
            for log in online.glob("*/session.jsonl"):
                if time.time() - log.stat().st_mtime > 14 * 86400: log.unlink()


if __name__ == "__main__":
    signal.alarm(170)
    run()
