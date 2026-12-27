"""原生缺口：Freqtrade 没有把一个信号的所有组合考满、再只看以前的数据挑组合的工具。
把每个信号的 13500 个组合（顺逆 2、进场 6、出场 5、回看 5、持有 5、币 3、多空 3）考满，只考真题。能送的规格才补随机对照和八种行情的分格，它们只给人看，不管送不送。
放在 screen.py 旁边，数据、信号、撮合都用它的，根目录也是同一个。一类料一个文件，写法见 screen.py 的 wear，结果在 根目录/<类>/每边*/。每个信号一个成绩文件，考过的不再考，断了接着跑，改了公式、数据或成本会自己重考。台账上停了的、送过独立检验的类不再考。
  跑满.py 根目录 跑 料文件 [吃单|挂单] [信号...]  考这一类还没考过的信号。停了的类要写信号名字才考
  跑满.py 根目录 判 料文件                       考过的每个信号一行，写进 成绩表.csv
  跑满.py 根目录 挑 料文件 [吃单|挂单]           每 14 天只看以前的数据，这一类一池，挑最多三道、两两不像、每笔等额合成，拿后面 14 天；后一半的 t 到 LINE 才送。满 16 个信号、没有可挑的或后一半不为正，或满 32 个还不到 LINE，这类就停
  跑满.py 根目录 记 料文件                       印出停了的类在「开发」里的那一行
  跑满.py 根目录 收                              过一天的原生对账目录删掉"""
import concurrent.futures as cf, hashlib, inspect, itertools, json, os, re, shutil, sys, time
from pathlib import Path
import numpy as np, pandas as pd
import screen as s
PLANS = list(itertools.product(range(5), s.AXES["持有"]))  # 每次撮合一起扫的出场和持有
LINE = 2.4  # 后一半的 t 到这里才送独立检验。独验一年只有四份，没本事的一天考几十类，1.4 的线一年混进几十类，2.4 约一类。写死，不随日子走
CELLS = ("暴涨前", "暴涨中", "暴跌", "横盘", "慢涨阴跌", "插针", "轮动", "换挡")


def ledger():
    return Path(__file__).with_name("登记.json").read_text()


def tried():
    """送过独立检验的类。题号是 <类>-01；D-01 是用类名以前登记的，算盘口。"""
    return {{"D": "盘口"}.get(x[1], x[1]) for key in json.loads(ledger())["独验登记"] if (x := re.fullmatch(r"(\D+)-\d\d", key))}


def done():
    """不再考的类：台账「开发」里写着停的，和送过独立检验的。"""
    return tried() | {kind for kind, row in json.loads(ledger())["开发"].items() if isinstance(row, dict) and row["结论"] == "停"}


def read(file):
    return file.stem.split("-", 1)[1], dict(np.load(file))


def named(name, row):
    """成绩文件里的一行规格，写上信号名。"""
    return (name + "顺逆"[int(row[0])], *map(int, row[1:]))


def grade(net, stat, seen):
    """每个组合的成绩：逐日净收益的 t 值、笔数、进场天数、毛利和、净利和。笔数或天数不够记 -99。"""
    hits, mean = (seen > 0).sum(-1), net.mean(-1)
    t = mean / np.sqrt(np.maximum(np.einsum("...i,...i", net, net) / net.shape[-1] - mean ** 2, 1e-24)) * net.shape[-1] ** .5
    return np.concatenate([np.where((stat[..., 0] >= s.MIN[0]) & (hits >= s.MIN[1]), t, -99)[..., None], stat[..., :1], hits[..., None], stat[..., 1:]], -1)


def scan(job):
    """一个信号、一个回看，只考真题。best、spec：顺、逆两个方向全段最好的一个组合，成绩和规格。
    past、path、who：在每个 s.CUTS 那天只看以前最好的一个组合，成绩、逐日净收益、规格。"""
    sig, back, maker = job
    z, cuts = s.DATA["z"][:, back], len(s.CUTS)
    best, spec = np.full((2, 5), -99.), np.zeros((2, 7), np.int16)
    past, path, who = np.full((cuts, 2), -99.), np.zeros((cuts, 2, len(s.YEAR)), np.float32), np.zeros((cuts, 2, 7), np.int16)
    for flip, enter, coin, side in np.ndindex(2, 6, 3, 3):
        with np.errstate(all="ignore"):
            e, score = s.signal(enter, 1 - 2 * flip, *z[sig], z[0, 0], s.DATA["rank"], *((1, s.TOP), (1, 5), (6, s.TOP))[coin], (0, 1, -1)[side])
        e[:, s.DATA["lack"][sig]] = 0
        net, stat, seen = (x[0, :, 0] for x in s.fight(e, score, PLANS, np.zeros(1, int), maker=maker))
        name = lambda q: (flip, enter, q // 5, back, q % 5, coin, side)
        row, old = grade(net, stat, seen), s.past(net, seen)
        if row[(q := row[:, 0].argmax()), 0] > best[flip, 0]:
            best[flip], spec[flip] = row[q], name(q)
        for c in np.flatnonzero(old.max(1) > past[:, flip]):
            past[c, flip], path[c, flip], who[c, flip] = old[c, (q := old[c].argmax())], net[q], name(q)
    return best, spec, past, path, who


def excluded():
    """台账中已有规格的信号，两种方向都不再挑。同名后缀取最长的。"""
    words = re.findall(r"(\w+?)[顺逆](?:_\d+){6}(?!\w)", ledger())
    return {max((x for x in s.NAMES if word.endswith(x)), key=len, default="") for word in words} & set(s.NAMES[1:])


def fill(root, mode="吃单", *names):
    """逐个信号考满，一个信号一个文件。信号用到的代码、数据、成本都没变的不再考。"""
    if not names and (s.KIND in done() or len(s.NAMES) <= 16):
        sys.exit(f"{s.KIND} " + ("台账上停了或送过检，不再考" if s.KIND in done() else "还没写满 16 个信号，先不考"))
    cost, home = s.shelter(root)
    began, grid = time.time(), s.panel(root)
    fresh = {k: hashlib.sha256(grid[k].tobytes()).hexdigest() for k in s.FEED[7:] + s.KEYS}
    common = home.name + inspect.getsource(grade) + inspect.getsource(scan)
    key = {x: hashlib.sha256("".join((common, *s.code([x, "动量"]), *(v for k, v in fresh.items() if k in s.letters([x])))).encode()).hexdigest() for x in names or s.NAMES[1:]}
    file = {x: home / "跑满" / f"{mode}-{x}.npz" for x in key}
    todo = [x for x in key if not file[x].exists() or str(np.load(file[x])["key"]) != key[x]]
    # 成绩、信号和剔除名单都没变，又挑完过一回，就不再判、不再挑。「待挑」由「挑」做完才改名，断在中间下一轮接着判。
    mark = " ".join((mode, *key.values(), *sorted(excluded())))
    if not todo and (home / "挑过").exists() and (home / "挑过").read_text() == mark:
        sys.exit(f"{s.KIND} 没有新题，上次的成绩判过挑过")
    (home / "待挑").write_text(mark)
    if not todo:
        return
    with cf.ProcessPoolExecutor(s.WORKERS, initializer=s.load, initargs=(home.parent, cost)) as pool:
        marks = pool.map(scan, [(s.NAMES.index(x), back, s.MODES[mode]) for x in todo for back in range(5)])
        for name in todo:
            best, spec, *roll = map(np.stack, zip(*itertools.islice(marks, 5)))  # 五个回看里各取最好的
            best, spec = (np.take_along_axis(x, best[..., :1].argmax(0)[None], 0)[0] for x in (best, spec))
            np.savez_compressed(home / "考.npz", key=key[name], best=best, spec=spec, **{k: np.take_along_axis(x, roll[0].argmax(0).reshape(1, -1, 2, *[1] * (x.ndim - 3)), 0)[0] for k, x in zip(("past", "path", "who"), roll)})
            (home / "考.npz").replace(file[name])
            print(mode, name, "最好", best[:, 0].max().round(2), round(time.time() - began), "秒", flush=True)


def late_half(score, path):
    """每条都只看以前、拿后面 14 天，最近 489 天的 t。一天都没有的是 0。"""
    return s.tval(np.concatenate([path[c, :, day:day + 14] * (score[c, :, None] > -99) for c, day in enumerate(s.CUTS[:-1])], 1)[:, -489:])


def judge(root):
    """考过的每个信号一行。这里只有挑出来的最好成绩，不算数，能不能送看「挑」；能送的由「挑」在表尾补对照和分格。
    另写出题看.csv 给加信号的军师：只有 2021 年 12 月 1 日以前的成绩。后一半是考卷，写题的不看，只报最近加的十六个和其余的平均。"""
    home, rows = s.shelter(root)[1], []
    book = {m: dict(map(read, (home / "跑满").glob(f"{m}-*.npz"))) for m in s.MODES}
    line = [m for m in s.MODES if book[m]]
    for name in (x for x in s.NAMES if any(x in book[m] for m in line)):
        row = dict(信号=name, 判="测不出")
        for m in (m for m in line if name in book[m]):
            best, spec = book[m][name]["best"], book[m][name]["spec"]
            flip = best[:, 0].argmax()
            # -99 是样本不足的占位符，不能当成笔数、盈亏或一条实际选出的规格。
            if (top := best[flip])[0] != -99:
                row |= {"判": "考过", f"{m}成绩": top[0], f"{m}笔数": int(top[1]), f"{m}每笔毛利bp": top[3] / top[1] * 1e4,
                        f"{m}每笔净利bp": top[4] / top[1] * 1e4, f"{m}题": s.title(named(name, spec[flip])), f"{m}规格": s.label(named(name, spec[flip]))}
        rows.append(row)
    table = pd.DataFrame(rows, columns=None if rows else ["信号", "判"])
    if "吃单成绩" in table:
        table = table.sort_values("吃单成绩", ascending=False).round(2)
    table.to_csv(home / "成绩表.csv", index=False)
    show = {m: [(x, book[m][x]) for x in s.NAMES if x in book[m]] for m in line}
    early = []
    for mode, items in show.items():
        for name, f in items:
            score = f["past"][35]
            valid = score.max() > -99
            early.append((name, mode, score.max().round(2) if valid else None, s.label(named(name, f["who"][35, score.argmax()])) if valid else None))
    pd.DataFrame(early, columns=["信号", "成交", "前段成绩", "前段规格"]).to_csv(home / "出题看.csv", index=False)
    for m, rows in show.items():
        late = np.array([late_half(f["past"], f["path"]).mean() for _, f in rows])
        other = f"{late[:-16].mean():.2f}" if len(late) > 16 else "无"
        print(f"{m} 后一半平均：最近加的 {min(16, len(late))} 个 {late[-16:].mean():.2f}，其余 {other}")
    print(table.reindex(columns=["信号", "判", "吃单成绩", "吃单题"]).head(20).to_string(), table["判"].value_counts().to_dict())


def prove(root, home, cost, mode, specs):
    """能送的规格补 19 份随机对照，真题再按八种行情分开记，接在 成绩表.csv 后面。对照拿的是同一个规格，只把行情错开，没有搜索量。"""
    s.load(home.parent, cost, s.MODES[mode])
    book, rows, spin = home / "成绩表.csv", [], np.arange(s.K + 1) * (len(s.YEAR) * 3) // (s.K + 1)
    for spec in specs:
        net, stat, seen = s.play(spec, spin, cell=s.DATA["cell"])
        whole, part = grade(*(x.sum(1) for x in (net, stat, seen))), grade(net[0], stat[0], seen[0])
        gross, profit = whole[0, 3:5] / (whole[0, 1] or np.nan) * 1e4
        rows.append({"信号": spec[0][:-1], "判": "能送", f"{mode}成绩": whole[0, 0], f"{mode}笔数": int(whole[0, 1]), f"{mode}每笔毛利bp": gross,
                     f"{mode}每笔净利bp": profit, f"{mode}题": s.title(spec), f"{mode}规格": s.label(spec),
                     "对照最好": whole[1:, 0].max(), "胜过几份对照": int((whole[1:, 0] < whole[0, 0]).sum()),
                     **{f"{x}{word}": y for x, g in zip(CELLS, part) for word, y in (("成绩", g[0] if g[0] > -99 else np.nan), ("笔数", int(g[1])))}})
    old = [x[x["判"] != "能送"] for x in [pd.read_csv(book)]] if book.exists() else []
    pd.concat([*old, pd.DataFrame(rows).round(2)]).to_csv(book, index=False)


def pick(root, mode="吃单"):
    """能不能送检。每 14 天站在那一天，只看以前：这一类每个信号顺、逆各自那时最好的一个组合，去重后取前二十，任选一到三道、两两相关低于 0.3，
    每笔等额合成，留那时最好的一组，拿后面 14 天。看全段挑出来的成绩是挑出来的，不算数。"""
    if s.KIND in done():
        return print(f"考过 {mode} {s.KIND} 每类只考一次，不再送")
    (cost, home), told = s.shelter(root), excluded()
    book = [x for x in map(read, sorted((home / "跑满").glob(f"{mode}-*.npz"))) if x[0] in s.NAMES[1:]]
    if not book:
        return None
    score, path, who = (np.concatenate([x[k] for _, x in book], axis=1) for k in ("past", "path", "who"))
    gone = [name in told for name, _ in book for _ in "顺逆"]
    score[:, gone], out = -99, np.zeros(len(s.YEAR))
    for c, day in enumerate(s.CUTS):
        top = np.argsort(-score[c])[:300]
        top = top[score[c, top] > -99]  # 不再挑的和样本不够的都记 -99。池子小，不去掉会排进前二十
        lead = top[s.distinct(score[c, top], path[c, top, :day])[:20]]
        unit = path[c, lead]
        near = np.corrcoef(unit[:, :day])
        groups = [list(g) for n in (1, 2, 3) for g in itertools.combinations(range(len(lead)), n) if all(near[a, b] < .3 for a, b in itertools.combinations(g, 2))]
        best = max(groups, key=lambda g: s.tval(unit[g, :day].mean(0)), default=[])  # 那天一道可挑的都没有就空着
        if best:
            out[day:day + 14] = unit[best, day:day + 14].mean(0) / unit[best, :day].mean(0).std()
    late = s.tval(out[-489:])
    signals = {book[i // 2][0] for i in np.flatnonzero(np.nan_to_num(late_half(score, path)))}  # 后一半有数的。顺逆有一边可用就算一个信号，两边都有也只算一次
    # 每类只考一次。不满 16 个信号或现在没有可挑的，以前再好也不送，接着加信号。满 16 个、没有可挑的或后一半不为正，这类就停；加到 32 个还不到线也停，不占着考场。
    send = bool(best) and len(signals) >= 16 and late >= LINE
    stop = not send and (len(book) >= 32 or len(book) >= 16 and not (best and late > 0))
    specs = [named(book[lead[i] // 2][0], who[-1, lead[i]]) for i in best]
    if send:
        prove(root, home, cost, mode, specs)
    removed = f"已剔除 {'、'.join(sorted(told))}，" if told else ""
    print("能送" if send else "停这类" if stop else "先不送", f"{mode} {s.KIND} 滚动成绩 {s.tval(out[210:]):.2f}，后一半 {late:.2f}，有数的信号 {len(signals)} 个，{removed}现在挑到的", *(map(s.label, specs) if best else ["没有"]), flush=True)
    if (home / "待挑").exists() and (path := root.parent / "screen/挑.txt").exists() and os.path.samestat(os.fstat(1), path.stat()):
        (home / "待挑").replace(home / "挑过")


def note(root):
    """停了的类那一行台账。源和理是料文件里考前写死的，考法是成绩目录名。"""
    line = [x for x in (root.parent / "screen/挑.txt").read_text().splitlines() if x.split()[1:3] == ["吃单", s.KIND]][-1]
    if not line.startswith("停这类 "): raise SystemExit("本类最新吃单结果没停")
    late = re.search(r"后一半 (-?[\d.]+)，", line)[1]
    row = {"日期": f"{pd.Timestamp.now('Asia/Tokyo'):%F}", "信号": len(s.NAMES) - 1, "后一半": float(late), "结论": "停", "源": s.OWN.源, "理": s.OWN.理, "考法": s.nest(root)}
    print(json.dumps({s.KIND: row}, ensure_ascii=False)[1:-1] + ",")


def tidy(root):
    """原生对账的目录过一天就删，要看能重跑。成绩、表和旧尺子的目录都留着，停了的类不重考，成绩就这一份。"""
    for x in (x for x in root.glob("*/native-*") if time.time() - x.stat().st_mtime > 86400):
        shutil.rmtree(x, ignore_errors=True)


if __name__ == "__main__":
    os.nice(10)
    home, what, *rest = sys.argv[1:]
    if rest:
        s.wear(rest.pop(0))
    dict(跑=fill, 判=judge, 挑=pick, 记=note, 收=tidy)[what](Path(home).resolve(), *rest)
