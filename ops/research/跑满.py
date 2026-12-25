"""原生缺口：Freqtrade 没有连同搜索量的随机对照一起把一个信号考满、再只看以前的数据挑组合的工具。
把每个信号的 13500 个组合（顺逆 2、进场 6、出场 5、回看 5、持有 5、币 3、多空 3）连同全部随机对照考满，八种行情分开记分，吃单、挂单各一遍。
放在 screen.py 旁边，数据、信号、撮合都用它的，根目录也是同一个。每个信号一个文件，考过的不再考，断了接着跑，改了公式、数据或成本会自己重考。
  跑满.py 根目录 跑 吃单|挂单 [信号...]  考还没考过的信号，不写名字就只考用到新料（持仓、现货、标记价、盘口）的，别的要写名字
  跑满.py 根目录 判                     每个信号一行：行、只在一格行、不行、测不出、没测满
  跑满.py 根目录 挑 [吃单|挂单]         每 14 天只看以前的数据，跑满的一类料一池，配对的另一池，各挑最多三道、两两不像、每笔等额合成，拿后面 14 天；新料满 16 个信号、没有可挑的或后一半不为正，这类就停；别的过检机会到三成才送
  跑满.py 根目录 收                     七天没动的旧尺子目录只留表，过一天的原生对账目录删掉"""
import concurrent.futures as cf, hashlib, itertools, os, shutil, sys, time
from pathlib import Path
from statistics import NormalDist
import numpy as np, pandas as pd
import screen as s
PLANS = list(itertools.product(range(5), s.AXES["持有"]))  # 每次撮合一起扫的出场和持有
KIND = dict(k="T", b="T", i="O", w="O", x="O", s="S", q="S", y="S", z="S", d="D", a="D")  # FEED 里的字母是哪一类料，同令 4.5 的表
CELLS = ("全部", "暴涨前", "暴涨中", "暴跌", "横盘", "慢涨阴跌", "插针", "轮动", "换挡")


def grade(net, stat, seen):
    """每个组合的成绩：逐日净收益的 t 值、笔数、进场天数、毛利和、净利和。笔数或天数不够记 -99。"""
    hits, mean = (seen > 0).sum(-1), net.mean(-1)
    t = mean / np.sqrt(np.maximum(np.einsum("...i,...i", net, net) / net.shape[-1] - mean ** 2, 1e-24)) * net.shape[-1] ** .5
    return np.concatenate([np.where((stat[..., 0] >= s.MIN[0]) & (hits >= s.MIN[1]), t, -99)[..., None], stat[..., :1], hits[..., None], stat[..., 1:]], -1)


def scan(job):
    """一个信号、一个回看。真题和每份对照，在顺、逆两个方向和九格里各留自己最好的一个组合，搜索量相同。第 0 份是真题。
    past、path、who：真题在每个 s.CUTS 那天只看以前最好的一个组合，成绩、逐日净收益、规格。"""
    sig, back, maker = job
    z, spin = s.DATA["z"][:, back], np.arange(s.K + 1) * (len(s.YEAR) * 3) // (s.K + 1)
    best, spec, cuts = np.full((s.K + 1, 2, 9, 5), -99.), np.zeros((s.K + 1, 2, 9, 9), np.int16), len(s.CUTS)
    past, path, who = np.full((cuts, 2), -99.), np.zeros((cuts, 2, len(s.YEAR)), np.float32), np.zeros((cuts, 2, 9), np.int16)
    for flip, enter, coin, side in np.ndindex(2, 6, 3, 3):
        with np.errstate(all="ignore"):
            e, score = s.signal(enter, 1 - 2 * flip, *z[sig], z[0, 0], 0, 0, 0, s.DATA["rank"], *((1, s.TOP), (1, 5), (6, s.TOP))[coin], (0, 1, -1)[side])
        e[:, s.DATA["lack"][sig]] = 0
        for part in np.array_split(np.arange(s.K + 1), 5):  # 一次扫四份，内存小，快
            net, *rest = s.fight(e, score, PLANS, spin[part], s.DATA["cell"], maker)
            total = net.sum(2, keepdims=True)
            row = np.concatenate([grade(total, *(x.sum(2, keepdims=True) for x in rest)), grade(net, *rest)], axis=2)
            for i, g in np.ndindex(len(part), 9):
                k, q = part[i], row[i, :, g, 0].argmax()
                if row[i, q, g, 0] > best[k, flip, g, 0]:
                    best[k, flip, g], spec[k, flip, g] = row[i, q, g], (2 * sig + flip, enter, q // 5, 0, 0, back, q % 5, coin, side)
            old = s.past(total[0, :, 0] * (not part[0]))  # 只记真题，对照乘零就都不够天数
            for c in np.flatnonzero(old.max(1) > past[:, flip]):
                past[c, flip], path[c, flip], who[c, flip] = old[c, (q := old[c].argmax())], total[0, q, 0], (2 * sig + flip, enter, q // 5, 0, 0, back, q % 5, coin, side)
    return best, spec, past, path, who


def fill(root, mode, *names):
    """逐个信号考满，一个信号一个文件。信号用到的代码、数据、成本都没变的不再考。"""
    cost, home, _ = s.shelter(root)
    began, grid = time.time(), np.load(root / "panel.npz")  # 接了新料，只重考用到它的信号
    fresh = {k: hashlib.sha256(grid[k].tobytes()).hexdigest() for k in s.FEED[7:]}
    key = {x: hashlib.sha256("".join((home.name, *c, *(v for k, v in fresh.items() if s.re.search(rf"\bp\.{k}\b", " ".join(c))))).encode()).hexdigest() for x in names or s.new_material() for c in [s.code([x, "动量"])]}
    file = {x: home / "跑满" / f"{mode}-{x}.npz" for x in key}
    todo = [x for x in key if not file[x].exists() or str(np.load(file[x])["key"]) != key[x]]
    with cf.ProcessPoolExecutor(s.WORKERS, initializer=s.load, initargs=(root, cost)) as pool:
        done = pool.map(scan, [(s.NAMES.index(x), back, s.MODES[mode]) for x in todo for back in range(5)])
        for name in todo:
            best, spec, *roll = map(np.stack, zip(*itertools.islice(done, 5)))
            best, spec = (np.take_along_axis(x, best[..., :1].argmax(0)[None], 0)[0] for x in (best, spec))
            np.savez_compressed(home / "考.npz", key=key[name], best=best, spec=spec, **{k: np.take_along_axis(x, roll[0].argmax(0).reshape(1, -1, 2, *[1] * (x.ndim - 3)), 0)[0] for k, x in zip(("past", "path", "who"), roll)})
            (home / "考.npz").replace(file[name])
            print(mode, name, "真题", best[0, :, 0, 0].max().round(2), "对照", best[1:, :, 0, 0].max().round(2), round(time.time() - began), "秒", flush=True)


def late_half(score, path):
    """每条都只看以前、拿后面 14 天，最近 489 天的 t。一天都没有的是 0。"""
    return s.tval(np.concatenate([path[c, :, day:day + 14] * (score[c, :, None] > -99) for c, day in enumerate(s.CUTS[:-1])], 1)[:, -489:])


def judge(root):
    """一个信号一行。不行要几样都齐：组合全考、八格都记、吃单挂单各一遍。差一样就写没测满。
    另写出题看.csv 给加信号的军师：只有 2021 年 12 月 1 日以前的成绩。后一半是考卷，写题的不看，只报最近加的十六个和其余的平均。"""
    home, rows = s.shelter(root)[1], []
    book = {m: {p.stem[3:]: np.load(p) for p in (home / "跑满").glob(f"{m}-*.npz")} for m in s.MODES}
    line = {m: (s.peaks(home, m).max(), max(x["best"][1:, :, 1:, 0].max() for x in book[m].values())) for m in s.MODES if book[m]}
    pair = (s.recall(home)["seen"][..., 1:, :] > 0).sum((1, 2, 4)).reshape(len(s.NAMES), 2, len(s.NAMES), 2).sum((1, 3))
    for i, name in enumerate(s.NAMES):
        row, over = dict(信号=name, 判="", 配对题数=pair[i].sum() + pair[:, i].sum()), []
        for m in (m for m in line if name in book[m]):
            best, spec = book[m][name]["best"][0], book[m][name]["spec"][0]
            flip, (way, cell) = best[:, 0, 0].argmax(), np.unravel_index(best[:, 1:, 0].argmax(), (2, 8))
            top, part = best[flip, 0], best[way, cell + 1, 0]
            # -99 是样本不足的占位符，不能当成笔数、盈亏或一条实际选出的规格。
            if top[0] != -99:
                row |= {f"{m}成绩": top[0], f"{m}线": line[m][0], f"{m}笔数": int(top[1]), f"{m}每笔毛利bp": top[3] / top[1] * 1e4,
                        f"{m}每笔净利bp": top[4] / top[1] * 1e4, f"{m}题": s.title(spec[flip, 0]), f"{m}规格": "_".join(map(str, spec[flip, 0]))}
            if part != -99:
                row |= {f"{m}最好的一格": CELLS[cell + 1], f"{m}一格成绩": part, f"{m}一格线": line[m][1]}
            over.append("行" if top[0] > line[m][0] else "只在一格行" if part > line[m][1] else "测不出" if top[0] == -99 else "不行")
        row["判"] = next((w for w in ("行", "只在一格行") if w in over), "没测满" if len(over) < 2 else "测不出" if "测不出" in over else "不行")
        rows.append(row)
    table = pd.DataFrame(rows)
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
    print(table.reindex(columns=["信号", "判", "吃单成绩", "吃单线", "吃单题"]).head(20).to_string(), table["判"].value_counts().to_dict())


def pick(root, mode="吃单"):
    """能不能送检。每 14 天站在那一天，只看以前：跑满的（每个信号顺、逆各自那时最好的一个组合，一类料一池）和配对题（那时最好的四十道）各算一条线，
    去重后取前二十，任选一到三道、两两相关低于 0.3，每笔等额合成，留那时最好的一组，拿后面 14 天。机会大的那条最后打印。看全段挑出来的成绩是挑出来的，不算数。"""
    home, lines = s.shelter(root)[1], []
    pools = {"配对": ([np.load(p) for p in s.desk(home, mode).glob("状态.npz")], "spec")}
    for p in sorted((home / "跑满").glob(f"{mode}-*.npz")):  # 一类料一池，用到几类的算最新那类；价格、成交额、资金费的不带字母
        used = " ".join(s.code([p.stem[3:]])) if p.stem[3:] in s.NAMES else ""
        pools.setdefault("跑满" + max([KIND.get(k, k) for k in s.FEED[7:] if s.re.search(rf"\bp\.{k}\b", used)], key="TOSMD".find, default=""), ([], "who"))[0].append(np.load(p))
    gone = [int(x) // 2 for x in s.re.findall(r"(?<![\d_])(\d+)(?:_\d+){8}(?![\d_])", Path(__file__).with_name("登记.json").read_text())]  # 台账里有规格的，送过、复核没过或料对不上，它的方向信号不再挑
    used_up = set(s.re.findall(r'"([OSD])-[^"]*": *\{[^{}]*"误判份额"', Path(__file__).with_name("登记.json").read_text()))  # 新料送过检的，独验登记的题号写 O-、S-、D- 打头，误判份额写在第几格都算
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
        # 挑出来的成绩先打折再算机会：看全池后一半散得比纯运气（方差 1）宽多少。不比运气宽，挑出来的就按全池平均算。不满 16 个信号（顺、逆各一条）分不出，当没有。
        walk = (walk := late_half(score, path))[walk != 0]
        mid, real = (walk.mean(), max(walk.var() - 1, 0) / max(walk.var(), 1)) if len(walk) >= 32 else (0., 0.)
        odds = 1 - NormalDist((mid + real * (late - mid)) * (days / 489) ** .5, (1 + real * days / 489) ** .5).cdf(2.24) if best and len(walk) >= 32 else 0.  # 单侧 p 0.0125 对应 2.24。现在没有可挑的，以前再好也不送
        if pool[-1] in used_up:
            lines.append((False, 0., f"考过 {mode} {pool} 每类只考一次，不再送"))
            continue
        # 新料每类只考一次，机会不到三成就考，多半白用掉（D-01 估 0%，照送，没过）。不到就接着加信号。满 16 个、没有可挑的或后一半不为正，这类就停，先于机会：机会会被全池平均抬高，挑到的后一半亏着也能估到九成。
        stop = pool[-1] in "OSD" and len(book) >= 16 and not (best and late > 0)
        send = bool(best) and odds >= .3 and not stop
        lines.append((send, odds, " ".join(["能送" if send else "停这类" if stop else "先不送", f"{mode} {pool} 滚动成绩 {s.tval(out[210:]):.2f}，后一半 {late:.2f}，全池平均{mid:.2f}，真本事占{real:.0%}，过检机会 {odds:.0%}，现在挑到的", *(["_".join(map(str, spec[-1, lead[i]])) for i in best] or ["没有"])])))
    print(*(x for *_, x in sorted(lines)), sep="\n")


def tidy(root):
    """七天没动的旧尺子，结果只留几张表，原生对账的目录过一天就删。题和种子都写死，要看能重跑。"""
    home = s.shelter(root)[1]
    for old in (x for x in root.glob("每边*") if x != home and time.time() - max((y.stat().st_mtime for y in x.glob("*")), default=0) > 7 * 86400):
        for x in [y for y in old.rglob("*") if y.is_dir() and y.name in ("库", "批", "跑满")]:
            shutil.rmtree(x, ignore_errors=True)
        for x in old.rglob("状态*.npz"):
            x.unlink()
    for x in (x for x in root.glob("native-*") if time.time() - x.stat().st_mtime > 86400):
        shutil.rmtree(x, ignore_errors=True)


if __name__ == "__main__":
    os.nice(10)
    dict(跑=fill, 判=judge, 挑=pick, 收=tidy)[sys.argv[2]](Path(sys.argv[1]).resolve(), *sys.argv[3:])
