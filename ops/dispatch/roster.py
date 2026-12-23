"""原生缺口：launchd 不认识 PR 优先级、并发留位和写作接管。额度等待由 Claude 自己做。"""
import csv, json, subprocess, time
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from ops.dispatch.__main__ import STATE, counsel


def choose(state, reviews, writes, busy, cap):
    online = state / "online"
    taken = {tuple(json.loads(p.read_text())["任务"]) for pattern in ("*/领写.json","*/*接管.json") for p in online.glob(pattern)}
    jobs = list(dict.fromkeys(j for j in reviews if j not in busy))[:max(0, cap-len(busy))]
    writing = sum(len(j)==4 for j in busy)
    slots = min(cap - 1 - writing, cap - len(busy) - len(jobs))
    return jobs + list(dict.fromkeys(j for j in writes if j not in busy and j not in taken))[:max(0,slots)]


def run(state=STATE):
    # 由本机 App 只读入口给出已核来源、CI 绿、尚无独审的 [优先级, PR号, 受审头]。不把讨论文本交给会话。
    online = state / "online"
    host = json.loads((state/"host.json").read_text())
    busy, done = {}, {}
    with ThreadPoolExecutor(8) as pool:
        while True:
            for job in list(busy):
                if busy[job].done():
                    done[job] = time.time() + 300 if busy.pop(job).result() else float("inf")
            quota = online / "额度.json"
            limit = json.loads(quota.read_text()) if quota.exists() else {}
            left = limit.get("resetsAt", 0) - time.time()
            cap = 8 if 0 < left < 9000 and limit.get("utilization", 1) < .5 else 6
            reviews = [(str(i), sha) for _, i, sha in sorted(json.loads(subprocess.check_output(host["待审"],timeout=45)))]
            with (online / "待写.csv").open(newline="") as f:
                writes = [tuple(r) for r in list(csv.reader(f))[1:] if len(r)==4 and all(r)]
            if limit.get("status") == "rejected" and left > 0: writes = []
            for job in choose(state, (j for j in reviews if done.get(j, 0) <= time.time()), (j for j in writes if done.get(j, 0) <= time.time()), busy, cap):
                busy[job] = pool.submit(counsel, *job, state=state, queued=True)
            if not busy: return
            wait(busy.values(), 60, return_when=FIRST_COMPLETED)


if __name__ == "__main__": run()
