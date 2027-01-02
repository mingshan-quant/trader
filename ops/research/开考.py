"""只核验事前登记与回执，不派题，不启动检验。"""
import hashlib, json, math, re, sys
from datetime import date, datetime, timezone, timedelta
from pathlib import Path
from statistics import NormalDist

from ops.research import evidence

RULE = "题 理 样本 对照 信号 方向 进出 持有期 改哪个决定 什么算输".split()
DEV = [["2020-01-01", "2022-08-25"], ["2023-01-06", "2025-06-28"], ["2026-03-01", "2026-12-31"]]
JST = timezone(timedelta(hours=9))


def read(path):
    return json.loads(path.read_bytes())


def checked(root, file):
    batch = prepare(root, read(file))
    scripts(file.parent, batch)
    return batch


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


def far_limit(row):
    return row.get("检验") == "提前挂远价限价单" and "限价" in str(row.get("按量成交", ""))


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
        elif row["独立日数"] < (minimum := 20 if far_limit(row) else 40): skip[name] = f"独立日不足{minimum}"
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
    # 登记的历史数包括没有结构化时点的旧行。
    previous = max(previous, sum(old.values()) + len(used - old.keys()))
    total = previous + len(plan)
    factor = (previous + 1) * (total + 1) if previous else total
    n = NormalDist()
    def adjust(z): return -n.inv_cdf(n.cdf(-z) / factor) if factor > 1 else z
    line = adjust(2.4)
    for name, row in plan.items():
        if name not in skip and not far_limit(row) and n.cdf(1.5 * math.sqrt(row["有数天数"] / 365) - line) < .3:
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
            if far_limit(plan[name]):
                days = row.get("成交日")
                mean, p, trimmed = (row.get(k) for k in ("日均","单侧p","去最好五天"))
                if not (type(days) is int and days >= 20 and
                        all(type(x) in (int, float) and math.isfinite(x) for x in (mean, p, trimmed))
                        and mean == row["成绩"] > 0 and 0 <= p <= .0125 and trimmed > 0):
                    raise ValueError("未达到远价限价单四项条件")
                row["出成绩时间"] = now
                continue
            score, t = row["成绩"], row["净t"]
            if type(t) not in (float, int) or not math.isfinite(t) or not (t > 0 and score >= batch["组合线"]):
                raise ValueError("未达到组合线")
            if row["结论"] in ("通过", "能送") and min(score,t) < batch["及格线"]:
                raise ValueError("未达到整批及格线")
        row["出成绩时间"] = now
    return result



if __name__ == "__main__":
    if len(sys.argv) not in (2, 3):
        raise SystemExit("用法：python -m ops.research.开考 登记.json [成绩.json]")
    plan = checked(Path.cwd(), Path(sys.argv[1]))
    if len(sys.argv) == 3:
        receipt(plan, read(Path(sys.argv[2])))
