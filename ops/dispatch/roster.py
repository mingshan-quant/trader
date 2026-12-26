"""原生缺口：launchd 不认识 PR 优先级、写审并发和额度切换。
每分钟起一次，先派活再追平主线，下一分钟用的就是新合入的代码。每件活单独一个进程、一张上了锁的单子，单子在 online/在办。"""
import csv, fcntl, glob, json, os, re, signal, subprocess, sys, time
from pathlib import Path, PurePath
from ops.board import STATE, add, daily
from ops.dispatch.__main__ import claim, codex_limited, notice, sync, usage

FILE = re.compile(r"[^\s、，,；;。：（）()「」`]*\.[A-Za-z]\w*")
MOST = 8
WRITERS = 9


def choose(state, reviews, writes, busy, cap, used=0, *, codex=False, claude=False, root=None):
    auditing = [j[0] for j in busy if len(j) == 2]
    room = max(0, cap - len(auditing))
    # 同一个 PR 正在审，新头等它审完。
    jobs = [] if claude else list(dict.fromkeys(j for j in reviews if j[0] not in auditing))[:room]

    # 只有 Codex 用尽、临时派给 Claude 写时，才为审查留三成额度。手动领的 README 环号也占一个写作名额。
    slots = WRITERS - sum(len(j) != 2 for j in busy)
    if not writes or slots <= 0 or codex and (claude or used >= .7): return jobs
    online = state / "online"
    # 一件活一张单。旧档有领取单时以它为准，已接管可以是空标记。
    notes = {p.parent: p for pattern in ("*/已接管.json", "*/领写.json") for p in online.glob(pattern)}
    taken = {tuple(json.loads(p.read_text())["任务"]) for p in notes.values()}
    root = Path(root or state).resolve()
    def paths(job):
        return {Path(os.path.normpath(f)) for f in FILE.findall(job[2])} if len(job) == 4 else set()
    def overlap(a, b):
        # 短写的路径从末尾核对，** 可以跨零层或多层，哪怕文件还没建。
        if not a or not b: return True
        x, y = a[-1], b[-1]
        if x == "**":
            # 同根的完整路径不能吞掉根目录，短写的后缀可全部落在 ** 中。
            return overlap(a[:-1], b) or (len(b) > 1 or b[0] != a[0]) and overlap(a, b[:-1])
        if y == "**": return overlap(b, a)
        return (x == y or PurePath(x).match(y) or PurePath(y).match(x)) and overlap(a[:-1], b[:-1])
    def existing(files):
        # 只在仓库内逐层展开。新文件认父目录和文件名，已有文件还认硬链接。
        def expand(d, part):
            return d.glob("**") if part == "**" else (d/p for p in glob.iglob(part, root_dir=d))
        found = set()
        for name in files:
            if name.is_absolute() or ".." in name.parts: continue
            matches = [root]
            for part in name.parts[:-1]:
                matches = [p for d in matches for p in expand(d, part) if p.resolve().is_relative_to(root) and p.is_dir()]
            for d in matches:
                info = d.stat()
                found.add((info.st_dev, info.st_ino, name.name))
                for p in expand(d, name.name):
                    if p.resolve().is_relative_to(root) and p.is_file():
                        info = p.stat()
                        found.add((info.st_dev, info.st_ino))
        return found
    held = {f for j in busy for f in paths(j)}
    occupied = existing(held)
    for job in dict.fromkeys(j for j in writes if j not in busy and j not in taken):
        files = paths(job)
        if any(overlap(a.parts, b.parts) for a in files for b in held): continue
        actual = existing(files)
        if actual & occupied: continue
        jobs.append(job)
        held.update(files)
        occupied.update(actual)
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
        try:
            busy, resting = desks(state)
            # 断电留下的单子交回原工作树接着写。旧版已接管的算交回，不重派。
            for note in online.glob("*/领写.json"):
                if not any(note.with_name(f).exists() for f in ("result.json", "已接管.json")) and tuple(json.loads(note.read_text())["任务"]) not in busy:
                    note.rename(note.with_name("待续.json"))
            def read(name, get):  # 一边的名单读不到，另一边照起，看板每天说一声
                try: return [job for job in get() if job not in resting]
                except (OSError, KeyError, ValueError, csv.Error, subprocess.SubprocessError) as exc:
                    add("异常", f"{name}名单读不到 {type(exc).__name__}", time.strftime(f"{name}-%F"), root=host["root"])
                    return []
            def rows():
                with (online / "待写.csv").open(newline="") as f: return [tuple(r) for r in list(csv.reader(f))[1:] if len(r)==4 and all(r)]
            # 额度用尽也读待审名单，给合并队列补发结论不花额度。
            reviews = read("待审", lambda: [(str(i), sha) for _, i, sha in sorted(json.loads(subprocess.check_output(host["待审"], timeout=45)))])
            limit = usage(online / "额度.json")
            left = limit.get("resetsAt", 0) - time.time()
            cap = MOST if 0 < left < 9000 and limit.get("utilization", 1) < .5 else 6
            used = limit.get("utilization", 0) if left > 0 else 0
            claude = limit.get("status") == "rejected" and left > 0
            for job in choose(state, reviews, read("待写", rows), busy, cap, used, codex=codex_limited(state), claude=claude, root=root):
                if lock := claim(state, job):
                    with lock: start(job, lock)
        finally:
            # 先派活，出错也追平。否则坏掉的单子会挡住派工程序自己的修复。
            env = {k: os.environ[k] for k in ("HOME","USER","LOGNAME","PATH","LANG","TMPDIR") if k in os.environ}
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
