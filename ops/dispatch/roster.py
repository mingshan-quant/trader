"""原生缺口：launchd 不认识 PR 优先级、并发留位和写作接管。额度等待由 Claude 自己做。"""
import csv, json, re, subprocess, time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from ops.board import add
from ops.dispatch.__main__ import STATE, counsel, ledger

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


def run(state=STATE):
    # 由本机 App 只读入口给出已核来源、CI 绿、尚无独审的 [优先级, PR号, 受审头]。不把讨论文本交给会话。
    online = state / "online"
    host = json.loads((state/"host.json").read_text())
    busy, done = {}, {}
    with ThreadPoolExecutor(MOST + EXTRA) as pool:
        while True:
            for job in list(busy):
                if busy[job].done():
                    done[job] = time.time() + 300 if busy.pop(job).result() else float("inf")
            # 断电或被杀留下的领取记录：没有回执，也没交接管，记录又半小时没长，会话已经不在，放回去重派。自己正跑着的不算。
            for claim in online.glob("*/领写.json"):
                log = claim.with_name("session.jsonl")
                if any(claim.with_name(f).exists() for f in ("result.json", "接管.json", "已接管.json")): continue
                if time.time() - (log if log.exists() else claim).stat().st_mtime > 1860 and tuple(json.loads(claim.read_text())["任务"]) not in busy: claim.unlink()
            quota = online / "额度.json"
            limit = json.loads(quota.read_text()) if quota.exists() else {}
            left = limit.get("resetsAt", 0) - time.time()
            cap = MOST if 0 < left < 9000 and limit.get("utilization", 1) < .5 else 6
            try:  # 待审读不到，写的照起，看板每天说一声
                reviews = [(str(i), sha) for _, i, sha in sorted(json.loads(subprocess.check_output(host["待审"],timeout=45)))]
            except (OSError, KeyError, ValueError, subprocess.SubprocessError) as exc:
                reviews = []
                add("异常", f"待审名单读不到 {type(exc).__name__}", time.strftime("待审-%F"), root=host["root"])
            with (online / "待写.csv").open(newline="") as f:
                writes = [tuple(r) for r in list(csv.reader(f))[1:] if len(r)==4 and all(r)]
            if limit.get("status") == "rejected" and left > 0: reviews = writes = []  # 额度没到点，谁也不起；launchd 每分钟再看，到 resetsAt 那一分钟一起起
            for job in choose(state, (j for j in reviews if done.get(j, 0) <= time.time()), (j for j in writes if done.get(j, 0) <= time.time()), busy, cap, limit.get("utilization", 0) * (left > 0)):
                busy[job] = pool.submit(counsel, *job, state=state, queued=True)
            if not busy: return
            wait(busy.values(), 60, return_when=FIRST_COMPLETED)


if __name__ == "__main__": run()
