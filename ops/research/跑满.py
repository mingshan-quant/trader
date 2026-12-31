"""原生缺口：Freqtrade 没有把一道事先写死的题考一次、跟错开行情的对照比着定送不送的工具。
放在 screen.py 旁边，数据、信号、撮合都用它的，根目录也是同一个。每类文件一道题，考前写死在「题」里，写法见 screen.py 的 wear。
同数据一批多题，每个文件事先写同一份 同批 = {类名: (题, 理), ...}，第一题就按全批收紧，不改原题。没有挑过，整个开发段都算成绩。
  跑满.py 根目录 考 料文件 挑.txt    考一次，往 挑.txt 添一行，台账「开发」那一行写进 根目录/<类>/每边*/考过.txt。考过的、台账上有结论的、送过独立检验的不再考。结论四种：
      能送    送独立检验
      进池    不拿真钱，不送独立检验，料留着，等几类弱信号合成一个
      没看清  数太短或笔数太少，考了也认不出，成绩不记。「差」写差什么，有数的天数满了「再开」那个数，同一题可以重开一次
      停这类  其余
  跑满.py 根目录 收           过一天的原生对账目录删掉"""
import ast, fcntl, hashlib, json, math, os, re, shutil, sys, tempfile, time
from pathlib import Path
from statistics import NormalDist
import numpy as np, pandas as pd
import screen as s
import evidence
SEND, POOL = 2.4, 2.  # 成绩是真题比对照高几个标准差。成绩和净收益 t 都到 2.4 能送；成绩到 2、净收益为正进池。写死，不随日子走
SEEN, ODD = .3, 12  # 真净夏普 1.5 的题认得出不到三成就不开考，免得把看不清的写成停；成绩过 12 先查料是不是填早了


def chance(days, send=SEND):
    """有数的这么多个日历天，真净夏普 1.5 的题有几成能到能送线。没事件的日子有料也算，不拿事件日来算。"""
    return NormalDist().cdf(1.5 * (days / 365) ** .5 - send)


def verdict(score, t, trades, days, send=SEND, pool=POOL):
    if trades < s.MIN[0] or days < s.MIN[1]: return "没看清"
    return "能送" if min(score, t) >= send else "进池" if score >= pool and t > 0 else "停"


def done():
    """不再考的类包括停了、进池、没看清又没写「再开」的，和送过独立检验的。"""
    book = json.loads(Path(__file__).with_name("登记.json").read_text())
    # 旧题号不含类名，停考按「开发」的记录。
    sent = {x[1] for key in book["独验登记"] if key != "D-01" and (x := re.fullmatch(r"(\D+)-\d\d", key))}
    return sent | {kind for kind, row in book["开发"].items() if isinstance(row, dict) and row["结论"] != "能送" and not row.get("再开")}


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


def mark(spec):
    """考一遍，返回成绩、净收益 t、真题和各份对照的笔数、真题进场的天数和真题逐笔。真题和 s.K 份对照是同一道题，对照只把行情错开，成本和涨跌大势两边都有，比出来的才是信号的本事。"""
    paired = np.empty((s.K + 1, len(s.YEAR)))
    # 每币每格至多开一笔。末行留空，和原生对账共用逐笔格式。
    log = np.zeros((np.count_nonzero(s.DATA.get("rank", np.inf) <= s.TOP) + 1, 8))
    net, stat, seen = s.play(spec, np.arange(s.K + 1) * (len(s.YEAR) * 3) // (s.K + 1), log, paired)
    t = s.tval(net)
    # 逐份扣除撞仓造成的差异。实际净收益、笔数、天数和原生对账仍用完整真题。
    delta = t[0] - t[1:]
    missed = stat[1:, 3] > 0
    if missed.any(): delta[missed] = s.tval(paired[1:][missed]) - t[1:][missed]
    return float(delta.mean() / max(delta.std(), 1e-12)), float(t[0]), stat[:, 0].astype(int), int((seen[0] > 0).sum()), log[:int(stat[0, 0])]


def late(root, cost, spec, lag):
    """料整体推迟 lag 小时，信号重算，再考一遍，返回成绩。取数填早了的，一推就没了。"""
    with tempfile.TemporaryDirectory(prefix="推迟-", dir=root / s.KIND) as new:
        (den := Path(new) / s.KIND).mkdir()
        (den.parent / "panel.npz").symlink_to(root / "panel.npz")
        with np.load(root / s.KIND / "料.npz") as raw:
            np.savez(den / "料.npz", **{k: np.concatenate([np.concatenate([np.full_like(x[:lag], np.nan), x[:-lag]]) for x in np.split(raw[k], s.SEG[1:])]) for k in s.KEYS})
        s.press(den.parent, den)
        s.load(den, cost)
        return mark(spec)[0]


def formula(name):
    """字段和信号改名、改窗口或系数都不算。只比较连接两边数据的运算，另留原式核同批。"""
    if not s.OWN.SIG.get(name) or name not in s.LINES: return None
    node = ast.parse(s.LINES[name], mode="eval").body
    if not isinstance(node, ast.Tuple) or not isinstance(node.elts[-1], ast.Lambda): return None
    body = node.elts[-1].body
    if not isinstance(body, ast.BinOp) or not isinstance(body.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)): return None
    for x in (body.left, body.right):
        if not (isinstance(x, ast.Attribute) and isinstance(x.value, ast.Name) and x.value.id == "p" and x.attr in s.KEYS): return None
    if body.left.attr != body.right.attr:
        return [type(body.op).__name__, hashlib.sha256(ast.dump(node).encode()).hexdigest()]


def schedules(batch, market):
    # screen 每八小时同一时点下单。交易标的取币池，不取生成信号的现货对。
    for name, (label, _) in batch.items():
        try:
            _, _, leave, _, hold, pool, _ = s.parse(label)
        except ValueError:  # 旧台账里也有白话原题，不能凭名字猜交易时刻。
            continue
        yield name, (market.get("市场"), pool, leave, hold)


def prior_rows(root, book, past):
    records = [(k, r) for k, r in book.items() if isinstance(r, dict)]
    records.extend((p.parent.parent.name, s.receipt(p)) for p in root.glob("*/每边*/考过.txt"))
    rows = [(k, {r.get("料摘要"), r.get("用料摘要")} - {None, ""}, r) for k, r in records]
    for line in past.splitlines():
        if not (ids := set(re.findall("[0-9a-f]{64}", line.partition("，登记 ")[0]))): continue
        m = re.fullmatch(r"\S+ 吃单 (\S+) .*，料 [0-9a-f ]+(?:，登记 (.+))?，规格 (\S+)", line)
        if not m: rows.append(("", ids, {}))
        elif m[2]: rows.append((m[1], ids, json.loads(m[2])))
        elif not any(k == m[1] and ids <= h and r.get("题") == m[3] for k, h, r in rows):
            rows.append((m[1], ids, {}))  # 旧挑.txt 没有依据，找不到对应回执就不能放行。
    for _, ids, row in rows:
        ids.update(row.get("原料摘要", ()))
    return rows


def limits(root, book, past, feed, used, rows=None):
    """锁内合并台账、原目录和换目录留下的记录。同一题只算一次，同批没跑的也先算。"""
    def refuse():
        sys.exit(f"{s.KIND} 同料考过了，须核清原登记且确是另一道题")
    plan = {k: list(v) for k, v in getattr(s.OWN, "同批", {s.KIND: (s.OWN.题, s.OWN.理)}).items()}
    if plan.get(s.KIND) != [s.OWN.题, s.OWN.理]: refuse()
    # 同批不同文件可以用同名信号。同名时本文件只给自己的题记公式。
    symbols = {k: label.split("_")[0][:-1] for k, (label, _) in plan.items()}
    forms = {k: f for k, name in symbols.items()
             if (k == s.KIND or list(symbols.values()).count(name) == 1) and (f := formula(name))}
    if rows is None:
        rows = prior_rows(root, book, past)

    # 前题用甲、后题用乙，即使加减了无关列，也要经共同的原始摘要追全。
    related, names = {feed, used}, {s.KIND}
    while True:
        n = len(related) + len(names)
        for k, ids, _ in rows:
            if ids & related or k in names:
                related.update(ids)
                if k: names.add(k)
        if n == len(related) + len(names): break
    def examined(row):
        # 旧回执用「再开」标记未开考。新回执明确区分没开考和已开考但成交笔数不足。
        return row.get("开考", not row.get("再开"))

    known, saved, maximum = {}, None, 0
    for k, ids, r in rows:
        if not ids & related and k not in names:
            if plan.keys() & r.get("同批", {}).keys(): refuse()
            continue
        if k == s.KIND and ids & {feed, used}: refuse()
        batch = r.get("同批", {k: [r.get("题"), r.get("理")]})
        size = r.get("题数", len(batch))
        # 未开考的题仍占原数据的名额，但试算的跨来源题数不能当成已考记录下限。
        if examined(r): maximum = max(maximum, size)
        if plan.keys() & batch.keys():
            if batch != plan: refuse()
            # 同批的完整输入和实用列都一致才沿用题数。换样本或仅一项相同，可能还连着别题。
            if ids - set(r.get("原料摘要", ())) == {feed, used}:
                if saved not in (None, size): refuse()
                saved = size
        # 旧回执只有整份信号摘要。当前文件完整匹配那份代码与数据，才能据此认回原公式。
        stamp = r.get("信号摘要")
        if k not in forms and stamp and re.fullmatch("[0-9a-f]{64}", stamp) and r.get("题"):
            path = root / s.KIND / "signal.txt"
            if path.is_file() and path.read_text() == stamp and (proof := formula(r["题"].split("_")[0][:-1])): forms[k] = proof
        for name, proof in r.get("信号公式", {}).items():
            if name not in batch or name == s.KIND and name not in forms: refuse()
            if forms.setdefault(name, proof) != proof: refuse()
        for name, item in batch.items():
            if known.setdefault(name, item) != item: refuse()
    # 同一组交易时刻即使改用另一份数据，也要收紧。不同数据的公式不因此判作相同。
    market = getattr(s.OWN, "新市场", {})
    clocks = {clock for _, clock in schedules(plan, market)}
    # 旧台账有列表和仓外逐批计数，换开发日期后，旧输入与新输入的摘要也会不同。
    # 先登记旧题名和各自的不重复题数，能靠摘要或交易时刻找回的同名题只计一次。
    history = dict(getattr(s.OWN, "同源旧题", {}))
    prior_count = getattr(s.OWN, "已考题数", 0)
    if type(prior_count) is not int or prior_count < 0: refuse()
    if any(k not in book or k in plan or type(v) is not int or v < 1 for k,v in history.items()): refuse()
    counted = set(known) | history.keys()
    groups = []
    for k, ids, row in rows:
        if not examined(row): continue
        batch = row.get("同批", {k: [row.get("题"), row.get("理")]})
        for name, clock in schedules(batch, row.get("新市场", {})):
            groups.append((name, clock, ids))
    # 先换数据再换时刻，或先换时刻再换数据，沿这两种关联追全，每道题只计一次。
    while True:
        n = len(counted) + len(clocks) + len(related)
        for name, clock, ids in groups:
            if clock in clocks or name in counted or ids & related:
                counted.add(name)
                clocks.add(clock)
                related.update(ids)
        if n == len(counted) + len(clocks) + len(related): break
    for k, _, row in rows:
        if k not in counted: continue
        for name, size in row.get("同源旧题", {}).items():
            if history.setdefault(name, size) != size: refuse()
        if row.get("已考题数"):
            prior_count = max(prior_count, row["已考题数"] + len(set(row.get("同批", {k:None})) - plan.keys()))
    for name in history:
        old = book.get(name)
        if not isinstance(old, dict): continue
        if "同源题数" in old:
            prior_count = max(prior_count, old["同源题数"])
            history[name] = 1
        elif "同批" not in old and type(old.get("题数")) is int:
            history[name] = max(history[name], old["题数"])
    counted.update(history)
    extra = sum(n-1 for n in history.values())
    if maximum > max(len(counted)+extra, prior_count + len(counted & plan.keys())): refuse()

    def identity(name, item):
        label, reason = item
        try: word, enter, leave, _, _, _, side = s.parse(label)
        except ValueError: refuse()
        why = s.rationale(reason)
        if not why or why == "查不到": refuse()
        # 费率加 1 后，减与除、加与乘都能产生相同的进场单。只有跨组才认不同信号。
        group = {"Sub": "减除", "Div": "减除", "Add": "加乘", "Mult": "加乘"}
        return why, (word[-1], enter, leave, side), group.get(forms[name][0]) if name in forms else None
    prior = [identity(name, item) for name, item in known.items() if name not in plan]
    for name, item in plan.items():
        why, spec, ops = identity(name, item)
        if any(why == a or spec == b and (not ops or not c or ops == c) for a, b, c in prior): refuse()
        prior.append((why, spec, ops))

    # 首批沿用原开发单侧概率，按全批均分。另给以后全部追加题至多原概率的一半。
    # 已有 p 题，追加到 n 题，这批合计分 1/(p+1) - 1/(n+1)，逐批相加不超过 1/2。
    # 不追改既有成绩，不借独立检验的年度份额。
    total = saved or max(len(counted - plan.keys()) + extra, prior_count) + len(plan)
    if saved and prior_count > saved - len(plan): refuse()
    previous = total - len(plan)
    factor = total if not previous else (previous + 1) * (total + 1)
    normal = NormalDist()
    def adjust(z): return z if factor == 1 else -normal.inv_cdf(normal.cdf(-z) / factor)
    previous_data = ({"同源旧题": history} if history else {}) | ({"已考题数": prior_count} if prior_count else {})
    return {**previous_data, "同批": plan, "信号公式": {k: forms[k] for k in plan if k in forms}, "题数": total, "及格线": adjust(SEND), "组合线": adjust(POOL)}


def grade(root, picks):
    """先算认得出几成，够了才考，再按四种结论记一行。"""
    pending = picks.with_suffix(".待")
    if pending.exists(): finish(pending, picks)
    for link in root.glob("*/每边*/考过.待"):  # 改了挑选目录，仍回原处补同一次结果
        original = Path(link.read_text())
        if (src := original.with_suffix(".待")).exists(): finish(src, original)
        else: link.unlink()
    if s.KIND in done():
        sys.exit(f"{s.KIND} 台账上有结论或送过检，不再考")
    book = json.loads(Path(__file__).with_name("登记.json").read_text())["开发"]
    old = [*map(s.receipt, (root / s.KIND).glob("每边*/考过.txt")), *(x for x in [book.get(s.KIND)] if isinstance(x, dict))]
    for x in old:  # 没看清的写了「再开」，只许同一题再来一次，第二次不再写
        if not x.get("再开") or x["题"] != getattr(s.OWN, "题", ""): sys.exit(f"{s.KIND} 考过了，题不能再改：{x}")
    past = picks.read_text() if picks.exists() else ""
    if sum(x.split()[1:3] == ["吃单", s.KIND] for x in past.splitlines()) > bool(old): sys.exit(f"{s.KIND} 考过了，不换考场重考")
    spec = s.question()
    proof = {k: getattr(s.OWN, k, None) for k in evidence.FIELDS}
    if missing := evidence.missing(proof):
        sys.exit("缺 " + "、".join(missing))
    if proof["独立日数"] < s.MIN[1]:
        print(f"{s.KIND} 独立日数只有 {proof['独立日数']} 天，补到 {s.MIN[1]} 天可开考")
        return
    rows = prior_rows(root, book, past)
    calendar = s.check_samples(s.KIND, s.OWN, ((k, r) for k, _, r in rows))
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
    registration = limits(root, book, past, feed, used, rows)
    registration.update(proof)
    send = registration["及格线"]
    s.load(home.parent, cost)
    span = s.span(spec)
    if hasattr(s.OWN, "新市场"):
        registration["新市场"] = s.OWN.新市场
        # 再开后台账只留最新回执，换目录、换挑单也要认得首次整份输入及实用列。
        if old:
            registration["原料摘要"] = sorted({h for k, ids, _ in rows if k == s.KIND for h in ids} - {feed, used})
        if calendar != s.OWN.新市场:
            registration["原开发区间"] = calendar["开发区间"]
    if any(span < x["再开"] for x in old): sys.exit(f"{s.KIND} 还看不清，有数的只有 {span} 天")
    odds, score, t, lack = chance(span, send), None, None, ""
    if odds < SEEN:
        said, lack = "没看清", f"有数的只有 {span} 天，真净夏普 1.5 的题认得出不到三成，没开考"
        need = math.ceil(365 * ((send + NormalDist().inv_cdf(SEEN)) / 1.5) ** 2)
    else:
        score, t, count, days, *logs = mark(spec)
        said = verdict(score, t, count[0], days, send, registration["组合线"])
        if said == "没看清":  # 成绩不写，免得看过再重开
            score, t, lack = None, None, f"只有 {count[0]} 笔 {days} 天，要 {s.MIN[0]} 笔 {s.MIN[1]} 天"
            need = math.ceil(span * max(s.MIN[0] / max(count[0], 1), s.MIN[1] / max(days, 1)))
        else:
            registration["BTC200日均线"] = s.btc_groups(root, logs[0] if logs else [], count[0])
        if score is not None and score > ODD and (after := late(root, cost, spec, lag := max(1, math.ceil(getattr(s.OWN, "发布", 24))))) < score / 3:
            said, lack, need = "没看清", f"疑似用了当时还没有的数，料推迟 {lag} 小时，成绩从 {score:.6g} 掉到 {after:.6g}。核清每个数几点公布，不换名字重考", 0
    registration["开考"] = odds >= SEEN  # 回执和挑单都要能区分没开考的记录。
    row = {**registration, "日期": f"{pd.Timestamp.now('Asia/Tokyo'):%F}", "题": s.OWN.题, "成绩": score, "净t": t, "结论": said, "认得出": round(odds, 4), "有数天数": span,
           "源": s.OWN.源, "理": s.OWN.理, "考法": home.name, "料摘要": feed, "用料摘要": used, "信号摘要": (home.parent / "signal.txt").read_text()}
    if lack:
        row["差"] = lack
        if need and not old:
            row["再开"] = need
            lack += f"，有数的满 {need} 天可以重开一次"
    if score is not None: row |= {"笔数": int(count[0]), "对照笔数": [int(f(count[1:])) for f in (np.min, np.median, np.max)]}
    if "新市场" in registration and "再开" in row:
        registration["再开"] = row["再开"]
    summary = " ".join(dict.fromkeys((feed, used)))  # 换考场共用的挑.txt 也认得改名的料
    result = lack or f"成绩 {score:.8g}，净收益 t {t:.8g}，{row['笔数']} 笔 {days} 天，对照笔数最少/中位/最多 {row['对照笔数']}"
    line = f"{'停这类' if said == '停' else said} 吃单 {s.KIND} {result}，认得出 {odds:.1%}，{s.title(spec)}，料 {summary}，登记 {json.dumps(registration, ensure_ascii=False)}，规格 {s.label(spec)}"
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
