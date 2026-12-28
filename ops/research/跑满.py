"""原生缺口：Freqtrade 没有把一道事先写死的题考一次、跟错开行情的对照比着定送不送的工具。
放在 screen.py 旁边，数据、信号、撮合都用它的，根目录也是同一个。一类料一道题，考前写死在料文件的「题」里，写法见 screen.py 的 wear。没有挑过，整个开发段都算成绩。
  跑满.py 根目录 考 料文件 挑.txt    考一次，往 挑.txt 添一行「能送」或「停这类」，台账「开发」那一行写进 根目录/<类>/每边*/考过.txt。考过的、台账上停了的、送过独立检验的不再考
  跑满.py 根目录 收           过一天的原生对账目录删掉"""
import fcntl, hashlib, json, os, re, shutil, sys, time
from pathlib import Path
import numpy as np, pandas as pd
import screen as s
LINE = 3.5  # 真题的 t 比对照高出几个标准差才送独立检验。独验一年只有四份，没本事的一天考五到十类，一年约混进一类。写死，不随日子走


def done():
    """不再考的类：台账「开发」里写着停的，和送过独立检验的。题号是 <类>-01；D-01 是用类名以前登记的，算盘口。"""
    book = json.loads(Path(__file__).with_name("登记.json").read_text())
    sent = {{"D": "盘口"}.get(x[1], x[1]) for key in book["独验登记"] if (x := re.fullmatch(r"(\D+)-\d\d", key))}
    return sent | {kind for kind, row in book["开发"].items() if isinstance(row, dict) and row["结论"] == "停"}


def finish(pending, picks):
    """两份回执之间中断，只补原题的回执。"""
    folder, record, result = json.loads(pending.read_text())
    with Path(picks).open("a+") as f:
        f.seek(0)
        if result not in f.read(): f.write(result)
    new = Path(folder) / "考过.新"
    new.write_text(record)
    new.replace(new.with_suffix(".txt"))
    new.with_suffix(".待").unlink(missing_ok=True)
    pending.unlink()


def exam(root, picks):
    # 同考场或同挑选目录都不能同时判两遍，同目录的不同写法只取一把锁。
    root.mkdir(parents=True, exist_ok=True)
    picks = Path(picks).resolve()
    folders = {root.resolve(), picks.parent}
    while True:
        locks = []
        try:
            for _, folder in sorted({((v := d.stat()).st_dev, v.st_ino): d for d in folders}.items()):
                locks.append(os.open(folder, os.O_RDONLY))
                fcntl.flock(locks[-1], fcntl.LOCK_EX)
            # 两边都能找回同一份回执。缺原考场或原挑选目录的锁，全部放开再顺序取。
            home = Path(json.loads(p.read_text())[0]) if (p := picks.with_suffix(".待")).exists() else None
            needed = {Path(link.read_text()).parent for link in root.glob("*/每边*/考过.待") if not home or not link.parent.samefile(home)}
            if home: needed.add(home.parents[1])  # 挑选目录搬过，认回原考场，不再找旧址
            if needed <= folders: return grade(root, picks)
            folders.update(needed)
        finally:
            for fd in locks: os.close(fd)


def grade(root, picks):
    """真题和 s.K 份对照是同一道题，对照只把行情错开，成本和涨跌大势两边都有，比出来的才是信号的本事。"""
    pending = picks.with_suffix(".待")
    if pending.exists(): finish(pending, picks)
    for link in root.glob("*/每边*/考过.待"):  # 改了挑选目录，仍回原处补同一次结果
        original = Path(link.read_text())
        if (src := original.with_suffix(".待")).exists(): finish(src, original)
        else: link.unlink()
    if s.KIND in done():
        sys.exit(f"{s.KIND} 台账上停了或送过检，不再考")
    for paper in (root / s.KIND).glob("每边*/考过.txt"):
        sys.exit(f"{s.KIND} 考过了，题不能再改：{paper.read_text()}")
    past = picks.read_text() if picks.exists() else ""
    if any(x.split()[1:3] == ["吃单", s.KIND] for x in past.splitlines()): sys.exit(f"{s.KIND} 考过了，不换考场重考")
    spec = s.question()
    cost, home = s.shelter(root)
    # 同一网站可提供不同的料，按数据列认，不按文件名、网址、列名或打包时间认。
    with np.load(home.parent / "料.npz") as raw:
        cols = {}
        for k in s.KEYS:
            x = raw[k]  # 全场共用的序列还原成一列，换币池不改变料的身份
            if x.ndim == 2 and all(np.array_equal(c, x[:, 0], equal_nan=True) for c in x.T): x = x[:, 0]
            h = hashlib.sha256()
            if x.ndim == 2:  # 只认有观测的币，换池后空列和列顺序不算新料。
                with np.load(root / "panel.npz") as panel: coins = panel["coins"]
                for coin, c in sorted(zip(coins, x.T, strict=True)):
                    if not np.isnan(c).all(): h.update(coin.encode() + b"\0" + c.tobytes())
            else: h.update(x.tobytes())
            cols[k] = h.digest()
    def digest(keys): return hashlib.sha256(b"".join(sorted(cols[k] for k in keys))).hexdigest()
    feed, used = digest(cols), digest(cols.keys() & s.letters([spec[0][:-1]]))
    rows = list(json.loads(Path(__file__).with_name("登记.json").read_text())["开发"].values())
    rows.extend(s.receipt(p) for p in root.glob("*/每边*/考过.txt"))
    known = {r.get(k) for r in rows if isinstance(r, dict) for k in ("料摘要", "用料摘要")}
    if any(x in known or x in past for x in (feed, used)):
        sys.exit(f"{s.KIND} 同料考过了，不换名字重考")
    s.load(home.parent, cost)
    net, stat, seen = s.play(spec, np.arange(s.K + 1) * (len(s.YEAR) * 3) // (s.K + 1))
    t, days = s.tval(net), int((seen[0] > 0).sum())
    def relative(x):
        return (x[0] - x[1:].mean()) / max(x[1:].std(), 1e-12)
    score = relative(t) if stat[0, 0] >= s.MIN[0] and days >= s.MIN[1] else 0.
    # 同档占满时，等额逐笔收益或恒定多空行情本身就能过线，不能归功于信号。
    reason = ""
    if stat[1:, 3].any() and max(relative(s.tval(seen)), abs(relative(s.tval(stat[:, 4:])))) >= LINE:
        reason = "撞仓后持仓不可比"
    send = t[0] > 0 and score >= LINE and not reason
    row = {"日期": f"{pd.Timestamp.now('Asia/Tokyo'):%F}", "题": s.OWN.题, "成绩": round(float(score), 2), "净t": round(float(t[0]), 2), "结论": "能送" if send else "停", "源": s.OWN.源, "理": s.OWN.理, "考法": home.name, "料摘要": feed, "用料摘要": used, "信号摘要": (home.parent / "signal.txt").read_text()}
    if reason: row["原因"] = reason
    row["笔数"] = int(stat[0, 0])
    row["对照笔数"] = [int(stat[1:, 0].min()), int(np.median(stat[1:, 0])), int(stat[1:, 0].max())]
    summary = " ".join(dict.fromkeys((feed, used)))  # 换考场共用的挑.txt 也认得改名的料
    line = " ".join(("能送" if send else "停这类", f"吃单 {s.KIND} 成绩 {score:.2f}，净收益 t {t[0]:.2f}，{row['笔数']} 笔 {days} 天，对照笔数最少/中位/最多 {row['对照笔数']}{reason}，{s.title(spec)}，料 {summary}，规格", s.label(spec)))
    record = json.dumps({s.KIND: row}, ensure_ascii=False)[1:-1] + ",\n"
    (new := pending.with_suffix(".新")).write_text(json.dumps([str(home.resolve()), record, f"{pd.Timestamp.now('Asia/Tokyo'):%F %T}\n{line}\n"], ensure_ascii=False))
    (link := home / "考过.新").write_text(str(picks))
    link.replace(link.with_suffix(".待"))
    new.replace(pending)
    finish(pending, picks)


def tidy(root):
    """原生对账的目录过一天就删，要看能重跑。成绩都留着。"""
    for x in (x for x in root.glob("*/native-*") if time.time() - x.stat().st_mtime > 86400):
        shutil.rmtree(x, ignore_errors=True)


if __name__ == "__main__":
    os.nice(10)
    home, what, *rest = sys.argv[1:]
    if rest:
        s.wear(rest.pop(0))
    dict(考=exam, 收=tidy)[what](Path(home).resolve(), *rest)
