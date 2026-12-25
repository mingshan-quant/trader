"""原生缺口：Freqtrade 没有把一个信号的所有组合考满、再只看以前的数据挑组合的工具。
把每个信号的 13500 个组合（顺逆 2、进场 6、出场 5、回看 5、持有 5、币 3、多空 3）考满，只考真题。能送的规格才补随机对照和八种行情的分格，它们只给人看，不管送不送。
放在 screen.py 旁边，数据、信号、撮合都用它的，根目录也是同一个。每个信号一个文件，考过的不再考，断了接着跑，改了公式、数据或成本会自己重考，停了的和考过的类除外。
  跑满.py 根目录 跑 吃单|挂单 [信号...]  考还没考过的信号，不写名字就只考用到新料（screen.py 的 KIND）的，别的和 DONE 里的类要写名字
  跑满.py 根目录 判                     考过的每个信号一行，写进 成绩表.csv
  跑满.py 根目录 挑 [吃单|挂单]         每 14 天只看以前的数据，跑满的一类料一池，配对的另一池，各挑最多三道、两两不像、每笔等额合成，拿后面 14 天；过检机会到五成才送。新料满 16 个信号、没有可挑的或后一半不为正，或满 32 个机会还不到五成，这类就停
  跑满.py 根目录 收                     七天没动的旧尺子目录只留表和跑满的成绩，过一天的原生对账目录删掉"""
import concurrent.futures as cf, hashlib, itertools, os, shutil, sys, time
from pathlib import Path
from statistics import NormalDist
import numpy as np, pandas as pd
import screen as s
PLANS = list(itertools.product(range(5), s.AXES["持有"]))  # 每次撮合一起扫的出场和持有
DONE = "OSDBMLNK"  # 停了的和考过的类。2026-12-25 改了样本门槛，尺子目录跟着换，它们不重考，旧成绩留在 每边10-3704f12e。以后换尺子，那时停了的也写进来
CELLS = ("暴涨前", "暴涨中", "暴跌", "横盘", "慢涨阴跌", "插针", "轮动", "换挡")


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
    best, spec = np.full((2, 5), -99.), np.zeros((2, 9), np.int16)
    past, path, who = np.full((cuts, 2), -99.), np.zeros((cuts, 2, len(s.YEAR)), np.float32), np.zeros((cuts, 2, 9), np.int16)
    for flip, enter, coin, side in np.ndindex(2, 6, 3, 3):
        with np.errstate(all="ignore"):
            e, score = s.signal(enter, 1 - 2 * flip, *z[sig], z[0, 0], 0, 0, 0, s.DATA["rank"], *((1, s.TOP), (1, 5), (6, s.TOP))[coin], (0, 1, -1)[side])
        e[:, s.DATA["lack"][sig]] = 0
        net, stat, seen = (x[0, :, 0] for x in s.fight(e, score, PLANS, np.zeros(1, int), maker=maker))
        name = lambda q: (2 * sig + flip, enter, q // 5, 0, 0, back, q % 5, coin, side)
        row, old = grade(net, stat, seen), s.past(net, seen)
        if row[(q := row[:, 0].argmax()), 0] > best[flip, 0]:
            best[flip], spec[flip] = row[q], name(q)
        for c in np.flatnonzero(old.max(1) > past[:, flip]):
            past[c, flip], path[c, flip], who[c, flip] = old[c, (q := old[c].argmax())], net[q], name(q)
    return best, spec, past, path, who


def kind(name):
    """这个信号归哪类料，用到几类的算最新那类。T 是成交笔数和主动买入量，算旧料；只用价格、成交额、资金费的，和不认得的名字，是空的。"""
    used = set(s.re.findall(r"\bp\.(\w)\b", " ".join(s.code([name])))) if name in s.NAMES else set()
    return "".join(x for x, keys in {"T": "kb", **s.KIND}.items() if used & set(keys))[-1:]


def fill(root, mode, *names):
    """逐个信号考满，一个信号一个文件。信号用到的代码、数据、成本都没变的不再考。"""
    cost, home, _ = s.shelter(root)
    began, grid = time.time(), np.load(root / "panel.npz")  # 接了新料，只重考用到它的信号
    fresh = {k: hashlib.sha256(grid[k].tobytes()).hexdigest() for k in s.FEED[7:]}
    key = {x: hashlib.sha256(s.plain("".join((home.name, *c, *(v for k, v in fresh.items() if s.re.search(rf"\bp\.{k}\b", " ".join(c)))))).encode()).hexdigest() for x in names or [x for x in s.new_material() if kind(x) not in DONE] for c in [s.code([x, "动量"])]}
    file = {x: home / "跑满" / f"{mode}-{x}.npz" for x in key}
    todo = [x for x in key if not file[x].exists() or str(np.load(file[x])["key"]) != key[x]]
    with cf.ProcessPoolExecutor(s.WORKERS, initializer=s.load, initargs=(root, cost)) as pool:
        done = pool.map(scan, [(s.NAMES.index(x), back, s.MODES[mode]) for x in todo for back in range(5)])
        for name in todo:
            best, spec, *roll = map(np.stack, zip(*itertools.islice(done, 5)))  # 五个回看里各取最好的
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
    book = {m: {p.stem[3:]: np.load(p) for p in (home / "跑满").glob(f"{m}-*.npz")} for m in s.MODES}
    line = [m for m in s.MODES if book[m]]
    for name in (x for x in s.NAMES if any(x in book[m] for m in line)):
        row = dict(信号=name, 判="测不出")
        for m in (m for m in line if name in book[m]):
            best, spec = book[m][name]["best"], book[m][name]["spec"]
            flip = best[:, 0].argmax()
            # -99 是样本不足的占位符，不能当成笔数、盈亏或一条实际选出的规格。
            if (top := best[flip])[0] != -99:
                row |= {"判": "考过", f"{m}成绩": top[0], f"{m}笔数": int(top[1]), f"{m}每笔毛利bp": top[3] / top[1] * 1e4,
                        f"{m}每笔净利bp": top[4] / top[1] * 1e4, f"{m}题": s.title(spec[flip]), f"{m}规格": "_".join(map(str, spec[flip]))}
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
            early.append((name, mode, score.max().round(2) if valid else None, "_".join(map(str, f["who"][35, score.argmax()])) if valid else None))
    pd.DataFrame(early, columns=["信号", "成交", "前段成绩", "前段规格"]).to_csv(home / "出题看.csv", index=False)
    for m, rows in show.items():
        late = np.array([late_half(f["past"], f["path"]).mean() for _, f in rows])
        other = f"{late[:-16].mean():.2f}" if len(late) > 16 else "无"
        print(f"{m} 后一半平均：最近加的 {min(16, len(late))} 个 {late[-16:].mean():.2f}，其余 {other}")
    print(table.reindex(columns=["信号", "判", "吃单成绩", "吃单题"]).head(20).to_string(), table["判"].value_counts().to_dict())


def prove(root, home, cost, mode, specs):
    """能送的规格补 19 份随机对照，真题再按八种行情分开记，接在 成绩表.csv 后面。对照拿的是同一个规格，只把行情错开，没有搜索量。"""
    s.load(root, cost, s.MODES[mode])
    book, rows, spin = home / "成绩表.csv", [], np.arange(s.K + 1) * (len(s.YEAR) * 3) // (s.K + 1)
    for spec in specs:
        net, stat, seen = s.play(spec, spin, cell=s.DATA["cell"])
        whole, part = grade(*(x.sum(1) for x in (net, stat, seen))), grade(net[0], stat[0], seen[0])
        rows.append({"信号": s.NAMES[spec[0] // 2], "判": "能送", f"{mode}成绩": whole[0, 0], f"{mode}笔数": int(whole[0, 1]), f"{mode}每笔毛利bp": whole[0, 3] / whole[0, 1] * 1e4,
                     f"{mode}每笔净利bp": whole[0, 4] / whole[0, 1] * 1e4, f"{mode}题": s.title(spec), f"{mode}规格": "_".join(map(str, spec)),
                     "对照最好": whole[1:, 0].max(), "胜过几份对照": int((whole[1:, 0] < whole[0, 0]).sum()),
                     **{f"{x}{word}": y for x, g in zip(CELLS, part) for word, y in (("成绩", g[0] if g[0] > -99 else np.nan), ("笔数", int(g[1])))}})
    old = [x[x["判"] != "能送"] for x in [pd.read_csv(book)]] if book.exists() else []
    pd.concat([*old, pd.DataFrame(rows).round(2)]).to_csv(book, index=False)


def pick(root, mode="吃单"):
    """能不能送检。每 14 天站在那一天，只看以前：跑满的（每个信号顺、逆各自那时最好的一个组合，一类料一池）和配对题（那时最好的四十道）各算一条线，
    去重后取前二十，任选一到三道、两两相关低于 0.3，每笔等额合成，留那时最好的一组，拿后面 14 天。机会大的那条最后打印。看全段挑出来的成绩是挑出来的，不算数。"""
    (cost, home, _), lines, sent = s.shelter(root), [], []
    pools = {"配对": ([np.load(p) for p in s.desk(home, mode).glob("状态.npz")], "spec")}
    for p in sorted((home / "跑满").glob(f"{mode}-*.npz")):  # 一类料一池；价格、成交额、资金费的不带字母
        pools.setdefault("跑满" + kind(p.stem[3:]), ([], "who"))[0].append(np.load(p))
    gone = [int(x) // 2 for x in s.re.findall(r"(?<![\d_])(\d+)(?:_\d+){8}(?![\d_])", Path(__file__).with_name("登记.json").read_text())]  # 台账里有规格的，送过、复核没过或料对不上，它的方向信号不再挑
    used_up = set(s.re.findall(rf'"([{"".join(s.KIND)}])-[^"]*": *\{{[^{{}}]*"误判份额"', Path(__file__).with_name("登记.json").read_text()))  # 新料送过检的，独验登记的题号写类别字母打头，像 O-01，误判份额写在第几格都算
    for pool, (book, word) in ((k, v) for k, v in pools.items() if v[0]):  # 新目录里还没有配对题
        score, path, spec = (np.concatenate([x[k] for x in book], axis=1) for k in ("past", "path", word))
        score[np.isin(spec[..., 0] // 2, gone)], out = -99, np.zeros(len(s.YEAR))
        for c, day in enumerate(s.CUTS):
            top = np.argsort(-score[c])[:300]
            top = top[score[c, top] > -99]  # 不再挑的和样本不够的都记 -99。池子小，不去掉会排进前二十
            lead = top[s.distinct(score[c, top], path[c, top, :day])[0][:20]]
            unit = path[c, lead]
            near = np.corrcoef(unit[:, :day])
            groups = [list(g) for n in (1, 2, 3) for g in itertools.combinations(range(len(lead)), n) if all(near[a, b] < .3 for a, b in itertools.combinations(g, 2))]
            best = max(groups, key=lambda g: s.tval(unit[g, :day].mean(0)), default=[])  # 那天一道可挑的都没有就空着
            if best:
                out[day:day + 14] = unit[best, day:day + 14].mean(0) / unit[best, :day].mean(0).std()
        late, days = s.tval(out[-489:]), 456 + (pd.Timestamp.now() - pd.Timestamp("2024-11-01")).days  # 独立检验那两段一共几天，只数天数，不看数据
        walk = (walk := late_half(score, path))[walk != 0]  # 全池后一半。平均和真本事只打印，不往机会里算：往平均拉，一类里只有一个真的就送不出去
        mid, real = (walk.mean(), max(walk.var() - 1, 0) / max(walk.var(), 1)) if len(walk) >= 32 else (0., 0.)
        # 单侧 p 0.0125 对应 2.24。不满 16 个信号（顺、逆各一条）当没有机会。现在没有可挑的，以前再好也不送。
        odds = 1 - NormalDist(late * (days / 489) ** .5, (1 + days / 489) ** .5).cdf(2.24) if best and len(walk) >= 32 else 0.
        if pool[-1] in used_up:
            lines.append((False, 0., f"考过 {mode} {pool} 每类只考一次，不再送"))
            continue
        # 新料每类只考一次，机会不到五成就考，多半白用掉，接着加信号。满 16 个、没有可挑的或后一半不为正，这类就停；加到 32 个机会还不到五成也停，不占着考场。
        stop = pool[-1] in s.KIND and (len(book) >= 16 and not (best and late > 0) or len(book) >= 32 and odds < .5)
        send = bool(best) and odds >= .5 and not stop
        sent += [tuple(map(int, spec[-1, lead[i]])) for i in best] if send else []
        lines.append((send, odds, " ".join(["能送" if send else "停这类" if stop else "先不送", f"{mode} {pool} 滚动成绩 {s.tval(out[210:]):.2f}，后一半 {late:.2f}，全池平均{mid:.2f}，真本事占{real:.0%}，过检机会 {odds:.0%}，现在挑到的", *(["_".join(map(str, spec[-1, lead[i]])) for i in best] or ["没有"])])))
    print(*(x for *_, x in sorted(lines)), sep="\n", flush=True)
    if sent:
        prove(root, home, cost, mode, sent)


def tidy(root):
    """七天没动的旧尺子，只留几张表和跑满的成绩，停了的类不重考，成绩就这一份。原生对账的目录过一天就删。题和种子都写死，要看能重跑。"""
    home = s.shelter(root)[1]
    for old in (x for x in root.glob("每边*") if x != home and time.time() - max((y.stat().st_mtime for y in x.glob("*")), default=0) > 7 * 86400):
        for x in [y for y in old.rglob("*") if y.is_dir() and y.name in ("库", "批")]:
            shutil.rmtree(x, ignore_errors=True)
        for x in old.rglob("状态*.npz"):
            x.unlink()
    for x in (x for x in root.glob("native-*") if time.time() - x.stat().st_mtime > 86400):
        shutil.rmtree(x, ignore_errors=True)


if __name__ == "__main__":
    os.nice(10)
    dict(跑=fill, 判=judge, 挑=pick, 收=tidy)[sys.argv[2]](Path(sys.argv[1]).resolve(), *sys.argv[3:])
