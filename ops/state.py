"""原生缺口：三家额度、净值账和 GitHub 没有同一份周报。周日首轮在 main 根用项目 Python -B -m ops.state。"""
import json, psutil, re, runpy, subprocess, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from ops import board
from ops.board import STATE, F, confirmed, drawdown, entered, replace_file, review_high
from ops.dispatch import pending
def name(s):
    return s if re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9._#·-]{1,50}", s) and not re.search(r"\d{6}|[A-Za-z0-9_-]{20}|(?i:私钥|账户|账号|密码|密钥|token|secret|password|api[_-]?key|credential)", s) else "（名称已隐去）"
def read(path): return json.loads(path.read_bytes())
def output(*cmd): return subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True, timeout=45).strip()
def get(route): return json.loads(output(sys.executable, "-IB", STATE/"host/ops/dispatch/app.py", "get", route))
def show(fn):
    try: return str(fn())
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError, ArithmeticError, StopIteration, subprocess.SubprocessError): return "读不到"
def ci(sha):
    checks = [r for r in get(f"commits/{sha}/check-runs?per_page=100")["check_runs"] if r["app"]["slug"] == "github-actions"]
    last = next(r for r in checks if r["name"] == "ci" and r["completed_at"])
    first = min(r["started_at"] for r in checks if r["check_suite"]["id"] == last["check_suite"]["id"])
    return f'{(datetime.fromisoformat(last["completed_at"]) - datetime.fromisoformat(first)).total_seconds():.0f} 秒'
def week(folder=Path("策略库/现状")):
    now = datetime.now(timezone(timedelta(hours=9)))
    start, end = (now.date() - timedelta(days=now.weekday())).isoformat(), now.date().isoformat()
    data, cash, online = Path("策略库"), Path("策略库/真钱"), STATE/"online"
    sha = show(lambda: output("git", "rev-parse", "main"))
    lines = [f"# {start} 至 {now:%F %H:%M} JST", f"main　{sha[:8]}"]
    def add(title, fn): lines.append(f"{title}　{show(fn)}")
    add("丞相换版记录", lambda: re.fullmatch("[a-f0-9]{40}", read(cash/"risk/deploy.json")["commit"])[0][:8])
    add("Mac mini", lambda: f'CPU {psutil.cpu_percent(.5)}%，内存已用 {psutil.virtual_memory().percent}%，磁盘已用 {psutil.disk_usage(".").percent}%')
    def nav():
        n = confirmed(STATE)
        return f'{datetime.fromtimestamp(n["at"], now.tzinfo):%F %H:%M} 净值 {float(F(n["value"])):.8f}，峰值 {float(max(F(n["peak"]), F(review_high(n).get("high",0)))):.8f}，回撤 {drawdown(n)}'
    add("守护快照", nav)
    def trades():
        rows = read(cash/"trades.json")
        times, held = [entered(t) for t in rows], []
        def count(stamps): return sum(start <= datetime.fromtimestamp(t/1000, now.tzinfo).date().isoformat() <= end for t in stamps if t)
        for t in (r for r in rows if r["is_open"]):
            coin = name(t.get("base_currency") or t.get("pair", "读不到").split("/")[0])
            stops = [f'{float(o["amount"]):g} @ {float(o["safe_price"]):g}' for o in t.get("orders") or []
                     if o.get("is_open") and o.get("ft_order_side") == "stoploss" and o.get("amount") and o.get("safe_price")]
            stop = "、".join(stops) or show(lambda: f'价 {float(t["stop_loss_abs"]):g}（委托量读不到）')
            held.append(f'{coin} {"空" if t["is_short"] else "多"} {float(t["amount"]):g}，止损 {stop}')
        return f'本周开仓成交 {count(times)} 笔，平仓 {count(t["close_timestamp"] for t in rows if not t["is_open"])} 笔，入场时间不明 {times.count(0)} 笔。' + ("；".join(held) or "空仓")
    add("交易库快照", trades)
    try: book = json.loads(output("git", "show", f"{sha}:ops/research/登记.json"))
    except (OSError, ValueError, subprocess.SubprocessError): book = {}
    def ledger():
        left = show(lambda: sum(not t["is_open"] for t in read(cash/"trades.json")) - len(book["真钱"]))
        nets = [F(str(r["净额"] if "净额" in r else r["实付净额USDT"])) for r in book["真钱"].values() if start <= r["退出JST"][:10] <= end]
        net = f"{float(sum(nets)):+.8f} USDT" if nets else "待入账" if left.isdigit() and int(left) else "无入账"
        return f'平仓入账 {len(nets)} 笔，实付净收益 {net}，累计已平待入账 {left} 笔。'
    def development():
        exams = [f'{name(k)} {name(r["结论"])}' for k,r in book["开发"].items() if isinstance(r, dict) and start <= r["日期"][:10] <= end]
        return f'{len(exams)} 类。' + "、".join(exams)
    add("本周台账", ledger)
    add("本周开发登记", development)
    if hasattr(board, "quotas"): add("额度快照", lambda: board.quotas(STATE))
    else:  # 一屏看板合入前的三份快照
        def counsel():
            info = read(online/"额度.json")
            if info.get("login"): return "登录失效"
            if info.get("resetsAt", 0) <= now.timestamp(): return "读不到"
            if info.get("status") == "rejected": return "额度用尽"
            return f'五小时用了 {info["utilization"]:.0%}' if 0 <= info["utilization"] <= 1 else "读不到"
        add("大将军快照", lambda: re.search(r"一周用了 [0-9]{1,3}%", read(online/"额度-大将军.json")["话"])[0])
        add("军师快照", counsel)
        add("御史快照", lambda: "、".join(re.findall(r"(?:五小时|一周)剩 [0-9]{1,3}%", (online/"额度-御史.txt").read_text())) or "读不到")
    def including_drafts(route): return [dict(p, draft=False) for p in get(route)]  # 只给本地筛选器，沿用来源与仓库校验
    add("在办 PR（含草稿）", lambda: "、".join(f"#{int(n)}" for n in sorted(pending.mine(including_drafts))) or "无")
    add("main CI", lambda: ci(sha))
    for base in (Path("."), data):
        for path in sorted(p for p in base.glob("*") if p.is_dir() and not p.is_symlink()):
            add(str(base/name(path.name)), lambda: f'{int(output("du", "-sk", path.absolute()).split()[0])/1024:.2f} MiB')
    report = "\n\n".join(lines) + "\n"
    if runpy.run_path(".github/check_repo.py")["sensitive"](report) or re.search(r"(?<![\w.])\d{8,}\b|[a-zA-Z0-9_-]{24,}", report):
        raise ValueError("周报含可疑字段，未写入")
    folder.mkdir(parents=True, exist_ok=True)
    replace_file(folder/f"{end}.md", report)

if __name__ == "__main__": week()
