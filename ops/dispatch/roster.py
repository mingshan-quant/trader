"""原生缺口：launchd 不认识 PR 优先级、并发留位和写作接管。额度等待由 Claude 自己做。
每分钟起一次，派完就退，下一分钟用的就是新合入的代码。每件活单独一个进程、一张上了锁的单子，单子在 online/在办。"""
import csv, fcntl, json, os, re, subprocess, sys, time
from pathlib import Path
from ops.board import add
from ops.dispatch.__main__ import STATE, claim, ledger

FILE = re.compile(r"[^\s/、，；。：（）()「」`]+\.(?:py|json|md|yaml|yml|sh|plist)(?![A-Za-z0-9])")


MOST, EXTRA = 8, 2  # 会话最多几个，审过的 PR 可以再多开几个


def choose(state, reviews, writes, busy, cap, used=0):
    online = state / "online"
    taken = {tuple(json.loads(p.read_text())["任务"]) for pattern in ("*/领写.json","*/*接管.json") for p in online.glob(pattern)}
    room, auditing = max(0, cap-len(busy)), {j[0] for j in busy if len(j) == 2}
    # 同一个 PR 正在审，新头等它审完：只追平了主线的几秒就沿用，不必两边各审一遍。
    waiting = list(dict.fromkeys(j for j in reviews if j[0] not in auditing))
    # 上次通过的再来，多半只是追平了主线，几秒就沿用完，不排队。上次否决的要整份重审，照排，不挤没审过的。
    passed = {number for number, light in {row[1]: row[3] for row in ledger(state)}.items() if light == "success"}
    jobs = waiting[:room] + [j for j in waiting[room:] if j[0] in passed][:max(0, cap + EXTRA - max(cap, len(busy)))]
    writing = sum(len(j)==4 for j in busy)
    slots = (used < .7) * min(cap - 1 - writing, cap - len(busy) - len(jobs))  # 额度用过七成，不起新的写作，剩下的全给审查
    held = {f for j in busy if len(j) == 4 for f in FILE.findall(j[2])}
    for job in dict.fromkeys(j for j in writes if j not in busy and j not in taken):
        files = set(FILE.findall(job[2]))
        if slots > 0 and not files & held:  # 有人正在写同一个文件，后一件等它做完
            jobs, held, slots = jobs + [job], held | files, slots - 1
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
        busy, resting = desks(state)
        # 领了却没人在办，也没交回、没交接管，是断电或被杀留下的，马上再派，接着原会话干。
        for note in online.glob("*/领写.json"):
            if not any(note.with_name(f).exists() for f in ("result.json", "接管.json", "已接管.json")) and tuple(json.loads(note.read_text())["任务"]) not in busy:
                note.rename(note.with_name("待续.json"))
        quota = online / "额度.json"
        limit = json.loads(quota.read_text()) if quota.exists() else {}
        left = limit.get("resetsAt", 0) - time.time()
        cap = MOST if 0 < left < 9000 and limit.get("utilization", 1) < .5 else 6
        def read(name, get):  # 一边的名单读不到，另一边照起，看板每天说一声
            try: return [job for job in get() if job not in resting]
            except (OSError, KeyError, ValueError, csv.Error, subprocess.SubprocessError) as exc:
                add("异常", f"{name}名单读不到 {type(exc).__name__}", time.strftime(f"{name}-%F"), root=host["root"])
                return []
        def rows():
            with (online / "待写.csv").open(newline="") as f: return [tuple(r) for r in list(csv.reader(f))[1:] if len(r)==4 and all(r)]
        reviews = read("待审", lambda: [(str(i), sha) for _, i, sha in sorted(json.loads(subprocess.check_output(host["待审"], timeout=45)))])
        # 额度没到点，谁也不起；到 resetsAt 那一分钟一起起。名单照读：它顺手给合并队列补发结论，不花额度，停了审过的也合不进去。
        if limit.get("status") == "rejected" and left > 0: return
        for job in choose(state, reviews, read("待写", rows), busy, cap, limit.get("utilization", 0) * (left > 0)):
            if lock := claim(state, job):
                with lock: start(job, lock)


if __name__ == "__main__": run()
