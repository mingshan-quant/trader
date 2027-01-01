"""离线开考。项目根执行 python -B -m ops.research.开考，--plist 只输出候选，不安装。

策略库/开考/<批号>/ 先放本机已核程序，再原子放下登记.json。登记同源、同进出、
已考题数、开发区间（UTC 左闭右开）、题目（名字到规格）。跑满用料摘要（名字到同名
.py 的 SHA256），独立程序用程序摘要（考.py 的 SHA256）。独立程序 stdin 收完整登记
和两条线，stdout 交名字到成绩行。受信代码只由本机写手交付，不从外来文本取命令。
成绩.json 交看板和派工。缺项.json 只记启动前的缺项，写手补齐后换批号投递。
中断后保留开考.json，不自动再算，由写手按原始回执核清并补成绩。
"""
import fcntl, hashlib, json, math, plistlib, re, subprocess, sys
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from statistics import NormalDist

from ops.research import evidence
from ops.risk.nav import replace_file

RULE = "题 理 样本 对照 信号 方向 进出 持有期 改哪个决定 什么算输".split()
DEV = [["2020-01-01", "2022-08-25"], ["2023-01-06", "2025-06-28"], ["2026-03-01", "2026-12-31"]]
JST = timezone(timedelta(hours=9))


def read(path):
    return json.loads(path.read_bytes())


def save(path, value):
    replace_file(path, json.dumps(value, ensure_ascii=False, allow_nan=False))


def batches(root, folder="开考"):
    if (root / "策略库" / folder).is_symlink(): return []
    return sorted((p for p in (root / "策略库" / folder).glob("*/登记.json")
                   if not p.parent.is_symlink() and not p.is_symlink()), key=lambda p: (p.stat().st_mtime, p.parent.name))


def checked(root, file):
    batch = prepare(root, read(file))
    scripts(file.parent, batch)
    return batch


def status(root):
    active, queue, missing, first = [], [], {}, None
    for file in batches(root):
        work = file.parent
        try:
            if first is None: first = file.stat().st_mtime
            if (work / "成绩.json").exists():
                rows = read(work / "成绩.json")
                if any(row.get("开考") is True and type(row.get("成绩")) in (float,int) for row in rows.values()):
                    continue
                for name, row in rows.items():
                    if row.get("差"): missing[name] = row["差"]
                continue
            if (work / "开考.json").exists():
                with (work / "开考.json").open() as f:
                    batch = json.load(f)
                    missing.update(batch["未开考"])
                    names = batch["题目"].keys() - batch["未开考"].keys()
                    try: fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError: active.extend(names)
                    else: missing[work.name] = "已启动，无成绩回执，先核对原件"
            elif (work / "缺项.json").exists():
                missing[work.name] = read(work / "缺项.json")["差"]
            else:
                batch = checked(root, file)
                missing.update(batch["未开考"])
                queue.extend(name for name in batch["题目"] if name not in batch["未开考"])
        except ValueError as exc:
            missing[work.name] = str(exc)[:160]
        except (OSError, ArithmeticError, KeyError, TypeError, AttributeError):
            missing[work.name] = "登记或回执读不到"
    reserve = []
    for file in batches(root, "备用考题"):
        if any(file.with_name(s).exists() for s in ("开考.json", "成绩.json", "缺项.json")): continue
        try:
            batch = checked(root, file)
            reserve.extend(k for k in batch["题目"] if k not in batch["未开考"])
        except (ValueError, OSError, ArithmeticError, KeyError, TypeError, AttributeError):
            continue
    return dict(在考=active, 排队=queue, 备用=reserve, 最早=first, 未开考=missing)


def groups(batch):
    def labels(key):
        items = batch[key]
        if isinstance(items, str): items = [items]
        if not items or not isinstance(items, list) or not all(isinstance(x, str) and x.strip() for x in items):
            raise ValueError("缺" + key)
        return {(key, re.sub(r"\s+", "", x)) for x in items}
    return labels("同源") | labels("同进出")


def identify(row):
    return tuple(re.sub(r"\s+", "", row[k]) for k in ("信号", "方向", "进出", "持有期"))


def prepare(root, batch):
    plan = batch["题目"]
    previous = batch["已考题数"]
    if type(previous) is not int or previous < 0 or not isinstance(plan, dict) or not plan:
        raise ValueError("缺已考题数或题目")
    days, end = 0, ""
    for a, b in batch["开发区间"]:
        if not (len(a) == len(b) == 10 and end <= a < b) or not any(lo <= a and b <= hi for lo, hi in DEV):
            raise ValueError("开发区间不符")
        days += (date.fromisoformat(b) - date.fromisoformat(a)).days
        end = b
    skip = {}
    for name, row in plan.items():
        if not re.fullmatch(r"[\w-]+", name): raise ValueError("题名不是文件名")
        missing = evidence.missing({k: row.get(k) for k in evidence.FIELDS})
        absent = [k for k in RULE if not isinstance(row.get(k), str) or not row[k].strip()]
        if absent: raise ValueError(name + " 缺" + "、".join(absent))
        if missing: skip[name] = "缺" + "、".join(missing)
        elif row["独立日数"] < 40: skip[name] = "独立日不足40"
        elif type(row.get("有数天数")) is not int or not row["独立日数"] <= row["有数天数"] <= days:
            skip[name] = "有数天数不符"
        if any(k in row for k in ("成绩", "净t", "结论", "开考")): raise ValueError("已有结果")
    book = read(root / "ops/research/登记.json")
    known = book["开发"]
    history = [read(p) for p in (root / "策略库/开考").glob("*/开考.json") if not p.parent.is_symlink()]
    old = batch.get("同源旧题", {})
    if any(k not in known or type(n) is not int or n < 1 for k,n in old.items()):
        raise ValueError("同源旧题与台账不符")
    old = old.copy()
    for name in old:
        row = known[name]
        # 同源题数是累计值，多行台账与本机回执可指向同一批，只取一次下限。
        if isinstance(row, dict) and "同源题数" in row:
            previous = max(previous, row["同源题数"])
            old[name] = 1
        elif isinstance(row, dict) and "同批" not in row and type(row.get("题数")) is int:
            old[name] = max(old[name], row["题数"])
    history.extend(dict(同源=r["同源"], 同进出=r["同进出"], 题目={k:r}, 同源题数=r.get("同源题数", 0))
                   for k,r in known.items() if isinstance(r, dict) and r.get("同源") and r.get("同进出"))
    if plan.keys() & (known.keys() | book.get("独验登记", {}).keys()): raise ValueError("台账已有")
    related, used = groups(batch), set()
    while True:
        count = len(related)
        for past in history:
            if plan.keys() & past["题目"].keys(): raise ValueError("已经启动")
            tags = groups(past)
            if related & tags:
                related |= tags
                used.update(past["题目"])
                previous = max(previous, past.get("同源题数", 0))
        if count == len(related): break
    seen = {identify(row) for p in history for name,row in p["题目"].items()
            if name in used and all(isinstance(row.get(k), str) for k in RULE)}
    for row in plan.values():
        if identify(row) in seen: raise ValueError("同一规格不能换名再考")
        seen.add(identify(row))
    # 与跑满.limits 同口径，登记的历史数还包括没有结构化时点的旧行。
    previous = max(previous, sum(old.values()) + len(used - old.keys()))
    total = previous + len(plan)
    factor = (previous + 1) * (total + 1) if previous else total
    n = NormalDist()
    def adjust(z): return -n.inv_cdf(n.cdf(-z) / factor) if factor > 1 else z
    line = adjust(2.4)
    for name, row in plan.items():
        if name not in skip and n.cdf(1.5 * math.sqrt(row["有数天数"] / 365) - line) < .3:
            skip[name] = "识别率不足三成"
    if len(skip) == len(plan) or skip and "料摘要" in batch:
        raise ValueError("、".join(k + " " + v for k,v in skip.items()))
    return dict(batch, 未开考=skip, 同源题数=total, 及格线=line, 组合线=adjust(2.0))


def scripts(work, batch):
    plan = batch["题目"]
    if "程序摘要" in batch and "料摘要" not in batch:
        files = {work / "考.py": batch["程序摘要"]}
    elif "程序摘要" not in batch and batch["料摘要"].keys() == plan.keys():
        files = {work / (name + ".py"): digest for name, digest in batch["料摘要"].items()}
    else:
        raise ValueError("缺整批程序摘要")
    for path, digest in files.items():
        if path.is_symlink() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("程序与登记不符")


def normal():
    """子进程复用跑满的双目录锁、同源追溯、考前检查及两份原回执。"""
    import runpy
    work, name, batch = json.load(sys.stdin)
    folder = Path.cwd() / "策略库"
    root, picks = folder / "screen-0101", folder / "screen/挑.txt"
    sys.path.insert(0, str(Path(__file__).parent))
    runner = runpy.run_path(str(Path(__file__).with_name("跑满.py")))
    s = runner["s"]
    s.wear(Path(work) / (name + ".py"))
    if [list(x) for x in s.DEV] != batch["开发区间"]: sys.exit("开发区间不符")
    plan = {k: (v["题"], v["理"]) for k, v in batch["题目"].items()}
    row = batch["题目"][name]
    if (getattr(s.OWN, "同批", {name: plan[name]}) != plan
            or any(getattr(s.OWN, k, None) != row[k] for k in (*evidence.FIELDS, "题", "理"))):
        sys.exit("料文件与登记不符")
    if batch.get("同源旧题"):
        if getattr(s.OWN, "同源旧题", batch["同源旧题"]) != batch["同源旧题"]:
            sys.exit("料文件同源旧题不符")
        vars(s.OWN)["同源旧题"] = batch["同源旧题"]
    vars(s.OWN)["已考题数"] = max(getattr(s.OWN, "已考题数", 0), batch["同源题数"] - len(plan))
    picks.parent.mkdir(exist_ok=True)
    runner["exam"](root, picks)


def stopped(state):
    from ops.dispatch.__main__ import halted
    return (state / "停").exists() or halted(state)


def run(root, state, work, batch, locks):
    single = "程序摘要" in batch
    eligible = {k:v for k,v in batch["题目"].items() if k not in batch["未开考"]}
    command = [sys.executable, "-I", "-B", "考.py"] if single else [
        sys.executable, "-B", "-c", "from ops.research.开考 import normal; normal()"]
    if sys.platform == "darwin":
        command = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)(deny network*)", *command]
    for name in ([None] if single else batch["题目"]):
        if stopped(state): raise ValueError("已停")
        data = dict(batch, 题目=eligible) if single else [str(work), name, batch]
        result = subprocess.run(command, input=json.dumps(data).encode(), cwd=work if single else root,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, pass_fds=locks, timeout=6*3600)
        if result.returncode: raise ValueError(f"已启动，退出码 {result.returncode}，先核对原件")
        if single:
            rows = json.loads(result.stdout)
            if rows.keys() != eligible.keys(): raise ValueError("回执与准考名单不符")
            return rows | {k: dict(开考=False, 差=v) for k,v in batch["未开考"].items()}
    rows = {}
    for name in batch["题目"]:
        file, = (root / "策略库/screen-0101" / name).glob("每边*/考过.txt")
        rows[name] = json.loads("{" + file.read_text().strip().removesuffix(",") + "}")[name]
    return rows


def receipt(batch, result):
    plan = batch["题目"]
    if result.keys() != plan.keys(): raise ValueError("整批回执不全")
    now = datetime.now(JST).isoformat(timespec="seconds")
    for name, row in result.items():
        if row.get("开考") is False and row.get("差") and row.get("成绩") is None: continue
        if row.get("开考") is not True or not row.get("结论"): raise ValueError("回执未确认")
        if row.get("成绩") is None and row.get("差"): continue
        if type(row["成绩"]) not in (float, int) or not math.isfinite(row["成绩"]):
            raise ValueError("成绩无效")
        if row["结论"] in ("通过", "能送", "进池", "留作组合"):
            score, t = row["成绩"], row["净t"]
            if type(t) not in (float, int) or not math.isfinite(t) or not (t > 0 and score >= batch["组合线"]):
                raise ValueError("未达到组合线")
            if row["结论"] in ("通过", "能送") and min(score,t) < batch["及格线"]:
                raise ValueError("未达到整批及格线")
        row["出成绩时间"] = now
    return result


def tick(root, state):
    home = root / "策略库/开考"
    if not home.is_dir() or home.is_symlink() or stopped(state): return
    with (home / ".锁").open("a") as lock:
        try: fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError: return
        for file in batches(root):
            work = file.parent
            start, output, lack = (work / s for s in ("开考.json", "成绩.json", "缺项.json"))
            if start.exists() or output.exists() or lack.exists(): continue
            try:
                batch = checked(root, file)
            except (ValueError, KeyError, TypeError, OSError, AttributeError, ArithmeticError) as exc:
                save(lack, {"差": str(exc)[:160]})
                continue
            if stopped(state): return
            # 同一批只起一次。进程或机器中途退出，也不能把未写完的成绩当成没考过。
            save(start, batch)
            with start.open() as marker:
                fcntl.flock(marker, fcntl.LOCK_EX)
                try:
                    result = receipt(batch, run(root, state, work, batch, (lock.fileno(), marker.fileno())))
                except (ValueError, KeyError, TypeError, OSError, AttributeError, ArithmeticError, subprocess.TimeoutExpired) as exc:
                    result = {k: {"差": "已启动，待核原件 " + str(exc)[:120]} for k in batch["题目"]}
                save(output, result)
                if any(r.get("成绩") is not None for r in result.values()): return


def plist(root):
    text = (root / "ops/launchd/org.mingshan.quant.screen.plist").read_text()
    job = plistlib.loads(text.replace("@HOME@", str(Path.home())).encode())
    agent = job["ProgramArguments"]
    agent[4:] = [str(root), "策略库/screen/env/bin/python", "-B", "-m", "ops.research.开考"]
    job.pop("KeepAlive")
    job.pop("ThrottleInterval")
    job.update(Label="org.mingshan.quant.exam", StartInterval=60, Nice=18)
    return plistlib.dumps(job)


if __name__ == "__main__":
    from ops.board import STATE
    if sys.argv[1:] == ["--plist"]: sys.stdout.buffer.write(plist(Path.cwd()))
    elif len(sys.argv) == 1: tick(Path.cwd(), STATE)
    else: sys.exit("只接受 --plist 或无参数")
