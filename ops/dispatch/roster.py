"""原生缺口：launchd 不认识 PR 优先级、写审并发和额度切换。
每分钟起一次，派完就退，下一分钟用的就是新合入的代码。每件活单独一个进程、一张上了锁的单子，单子在 online/在办。"""
import csv, fcntl, json, os, re, subprocess, sys, time
from pathlib import Path
from ops.board import add
from ops.dispatch.__main__ import STATE, claim, ledger, usage

FILE = re.compile(r"[^\s/、，；。：（）()「」`]+\.(?:py|json|md|yaml|yml|sh|plist)(?![A-Za-z0-9])")


MOST, EXTRA = 8, 2  # 审查最多几个，审过的 PR 可以再多开几个
WRITERS = 6


def choose(state, reviews, writes, busy, cap, used=0, *, codex=False, claude=False):
    auditing = [j[0] for j in busy if len(j) == 2]
    room = max(0, cap - len(auditing))
    # 同一个 PR 正在审，新头等它审完：只追平了主线的几秒就沿用，不必两边各审一遍。
    waiting = [] if claude else list(dict.fromkeys(j for j in reviews if j[0] not in auditing))
    jobs = waiting[:room]
    # 上次通过的再来，多半只是追平了主线，几秒就沿用完，不排队。上次否决的要整份重审，照排，不挤没审过的。
    if len(waiting) > room:
        passed = {number for number, light in {row[1]: row[3] for row in ledger(state)}.items() if light == "success"}
        extra = max(0, cap + EXTRA - len(auditing) - len(jobs))
        jobs += [j for j in waiting[room:] if j[0] in passed][:extra]

    # 只有 Codex 用尽、临时派给 Claude 写时，才为审查留三成额度。手动领的 README 环号也占一个写作名额。
    slots = WRITERS - sum(len(j) != 2 for j in busy)
    if not writes or slots <= 0 or codex and (claude or used >= .7): return jobs
    online = state / "online"
    # 一件活一张单。旧档有领取单时以它为准，已接管可以是空标记。
    notes = {p.parent: p for pattern in ("*/已接管.json", "*/领写.json") for p in online.glob(pattern)}
    taken = {tuple(json.loads(p.read_text())["任务"]) for p in notes.values()}
    held = {f for j in busy if len(j) == 4 for f in FILE.findall(j[2])}
    for job in dict.fromkeys(j for j in writes if j not in busy and j not in taken):
        files = set(FILE.findall(job[2])) if len(job) == 4 else set()
        if files & held: continue  # 有人正在写同一个文件，后一件等它做完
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
    from ops.dispatch.__main__ import codex_limited
    # 由本机 App 只读入口给出已核来源、CI 没红、尚无独审的 [优先级, PR号, 受审头]。不把讨论文本交给会话。
    with (state / "roster.lock").open("ab") as single:
        try: fcntl.flock(single, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        online, host = state / "online", json.loads((state / "host.json").read_text())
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
        # 提前复查只派一件用 Claude 的，避免向仍受限的平台同时送六件。Codex 能写就照写。
        codex = codex_limited(state)
        probe = left <= 0 and limit.get("providerResetsAt", 0) > time.time()
        testing = any(len(job) == 2 or codex for job in busy)
        for job in choose(state, reviews, read("待写", rows), busy, cap, used, codex=codex, claude=claude):
            if probe and testing and (len(job) == 2 or codex): continue
            if lock := claim(state, job):
                with lock: start(job, lock)
                if len(job) == 2 or codex: testing = True


if __name__ == "__main__": run()
