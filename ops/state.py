"""原生缺口：三家额度、净值账和 GitHub 没有同一份周报。周日首轮在 main 根用项目 Python -B -m ops.state。"""
import json, psutil, re, runpy, subprocess, sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from ops.board import READ_ERRORS, STATE, F, confirmed, drawdown, entered, quotas, replace_file, review_high
from ops.dispatch import pending
def name(s):
    return s if re.fullmatch(r"[\u3400-\u9fffA-Za-z0-9._#·-]{1,50}", s) and not re.search(r"\d{6}|[A-Za-z0-9_-]{20}|(?i:私钥|账户|账号|密码|密钥|token|secret|password|api[_-]?key|credential)", s) else "（名称已隐去）"
def read(path): return json.loads(path.read_bytes())
def output(*cmd): return subprocess.check_output(cmd, stderr=subprocess.DEVNULL, text=True, timeout=45).strip()
def get(route): return json.loads(output(sys.executable, "-IB", STATE/"host/ops/dispatch/app.py", "get", route))
def show(fn):
    try: return str(fn())
    except (*READ_ERRORS, StopIteration, subprocess.SubprocessError): return "读不到"
def ci(sha):
    checks = [r for r in get(f"commits/{sha}/check-runs?per_page=100")["check_runs"] if r["app"]["slug"] == "github-actions"]
    last = next(r for r in checks if r["name"] == "ci" and r["completed_at"])
    first = min(r["started_at"] for r in checks if r["check_suite"]["id"] == last["check_suite"]["id"])
    return f'{(datetime.fromisoformat(last["completed_at"]) - datetime.fromisoformat(first)).total_seconds():.0f} 秒'
def merge_minutes(start, end):
    # 按更新时间倒序，翻过周界。更早创建、这周合入的也算。
    minutes, page = {}, 1
    while rows := get(f"pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100&page={page}"):
        for pr in rows:
            if datetime.fromisoformat(pr["updated_at"]) < start: return round(median(minutes.values()), 1) if minutes else "无合入"
            if pr["merged_at"] and pending.trusted(dict(pr, state="open"), True):
                at = datetime.fromisoformat(pr["merged_at"])
                if start <= at < end: minutes[pr["number"]] = (at - datetime.fromisoformat(pr["created_at"])).total_seconds()/60
        page += 1
    return round(median(minutes.values()), 1) if minutes else "无合入"

def faults():
    lines = Path("明山看板.md").read_text().splitlines()
    if not lines[0].startswith("# 明山看板"): raise ValueError
    missing = next(s.split("　", 1)[1] for s in lines if s.startswith("现在的故障　"))
    return len(set(lines[0].split(" ｜ ")[1:] + missing.split("，")) - {"", "没有", "见首行"})

def utilisation(who, now):
    online = STATE/"online"
    if who == "御史":
        share, reset = re.search(r"一周剩 (\d+)%，(\d\d-\d\d \d\d:\d\d) 刷新", (online/"额度-御史.txt").read_text()).groups()
        at = datetime.fromisoformat(f"{now.year}-{reset}+09:00")
        if at < now: at = at.replace(year=at.year+1)
        used = 1-int(share)/100
    else:
        row = read(online/"额度-大将军.json") if who == "大将军" else read(online/"额度.json")["week"]
        used = row["used" if who == "大将军" else "utilization"]
        at = datetime.fromtimestamp(row["resetsAt"], now.tzinfo)
    if not (0 <= used <= 1 and now < at <= now+timedelta(days=7)): raise ValueError
    return f"{used:.0%}"

def week(folder=Path("策略库/现状")):
    now = datetime.now(timezone(timedelta(hours=9)))
    end = now.replace(hour=0, minute=0, second=0, microsecond=0)
    first = end - timedelta(days=7)
    start, end_day = first.date().isoformat(), end.date().isoformat()
    try: previous = (folder/f"{start}.md").read_text()
    except (OSError, UnicodeError): previous = ""
    data, cash = Path("策略库"), Path("策略库/真钱")
    sha = show(lambda: output("git", "rev-parse", "main"))
    lines = [f"# {start} 至 {end_day} 零点前，快照 {now:%F %H:%M} JST", "", f"- main　{sha[:8]}"]
    def add(title, fn): lines.append(f"- {title}　{show(fn)}")
    def metric(title, fn):
        old = re.search(rf"(?m)^- {title}　([+-]?\d+(?:\.\d+)?%?)(?:（|$)", previous)
        lines.append(f"- {title}　{show(fn)}（上周 {old[1] if old else '无可比数'}）")
    add("丞相换版记录", lambda: re.fullmatch("[a-f0-9]{40}", read(cash/"risk/deploy.json")["commit"])[0][:8])
    add("Mac mini", lambda: f'CPU {psutil.cpu_percent(.5)}%，内存已用 {psutil.virtual_memory().percent}%，磁盘已用 {psutil.disk_usage(".").percent}%')
    def nav():
        n = confirmed(STATE)
        return f'{datetime.fromtimestamp(n["at"], now.tzinfo):%F %H:%M} 净值 {float(F(n["value"])):.8f}，峰值 {float(max(F(n["peak"]), F(review_high(n).get("high",0)))):.8f}，回撤 {drawdown(n)}'
    add("守护快照", nav)
    try: rows = read(cash/"trades.json")
    except READ_ERRORS: rows = None
    def trades():
        times, held = [entered(t) for t in rows], []
        def count(stamps): return sum(start <= datetime.fromtimestamp(t/1000, now.tzinfo).date().isoformat() < end_day for t in stamps if t)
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
        left = sum(not t["is_open"] for t in rows) - len(book["真钱"])
        nets = [F(str(r["净额"] if "净额" in r else r["实付净额USDT"])) for r in book["真钱"].values() if start <= r["退出JST"][:10] < end_day]
        net = "待核" if left else f"{float(sum(nets)):+.8f}"
        return f'平仓入账 {len(nets)} 笔，累计已平待入账 {left} 笔。', net
    def development():
        exams = [f'{name(k)} {name(r["结论"])}' for k,r in book["开发"].items() if isinstance(r, dict) and start <= r["日期"][:10] < end_day]
        return f'{len(exams)} 类。' + "、".join(exams)
    add("本周台账", lambda: ledger()[0])
    add("本周开发登记", development)
    add("额度快照", lambda: quotas(STATE))
    metric("开仓成交数", lambda: sum(first.timestamp()*1000 <= stamp < end.timestamp()*1000 for stamp in map(entered, rows) if stamp))
    metric("平仓实付净收益（USDT）", lambda: ledger()[1])
    metric("独立检验通过数", lambda: sum(start <= r[0] < end_day and r[2] is True for r in book["独验"].values()))
    metric("未修故障", faults)
    counts = show(lambda: output("git", "grep", "--threads=1", "-c", "^", sha, "--", "*.py", "*.sh"))
    def count_lines(test):
        files = [line.split(":", 2) for line in counts.splitlines()]
        return sum(int(n) for _, path, n in files if path.startswith("tests/") == test)
    metric("代码行数", lambda: count_lines(False))
    metric("测试行数", lambda: count_lines(True))
    metric("开到合中位分钟", lambda: merge_minutes(first, end))
    for who in ("大将军","军师","御史"): metric(who+"周用量", lambda: utilisation(who, now))
    add("在办 PR（含草稿）", lambda: "、".join(f"#{int(n)}" for n in sorted(pending.opened(get))) or "无")
    add("main CI", lambda: ci(sha))
    for base in (Path("."), data):
        for path in sorted(p for p in base.glob("*") if p.is_dir() and not p.is_symlink()):
            add(str(base/name(path.name)), lambda: f'{int(output("du", "-sk", path.absolute()).split()[0])/1024:.2f} MiB')
    report = "\n".join(lines) + "\n"
    if runpy.run_path(".github/check_repo.py")["sensitive"](report) or re.search(r"(?<![\w.])\d{8,}\b|[a-zA-Z0-9_-]{24,}", report):
        raise ValueError("周报含可疑字段，未写入")
    folder.mkdir(parents=True, exist_ok=True)
    replace_file(folder/f"{end_day}.md", report)

if __name__ == "__main__": week()
