"""原生缺口：Freqtrade 不会拿币安公开归档重跑登记过的独立检验，再和台账对数。这里在 GitHub 上重算笔数、不利价净额和 p 值，有一样对不上就红。
防登记的数写错或写大，没赢过运气的策略拿到真钱。
  recheck.py 题 旧台账          列出“独验”里新增或改动的题号，一行 JSON
  recheck.py 备 题号 目录       按“策略提交”取策略和回测配置，不执行策略。本地找不到提交才用 git fetch 从 origin 补取，报“不在 GitHub 上”表示补取失败
  recheck.py 取 目录            下载检验区间的币安归档，核校验和，写成 Freqtrade 的行情文件和策略自己读的新料文件。要联网
  recheck.py 粗 目录            分批时只用小时线、不限仓数回测，找出有仓的合约和月份。执行策略，要断网
  recheck.py 分 目录            分批时按粗跑结果补取分钟线，范围见 minutes()。要联网
  recheck.py 跑 目录            原生回测，每段一个进程。执行策略，要断网
  recheck.py 判 目录            adverse.py 复算，和登记比，对不上退出 1
登记里另有几格可以不写：“让开”列只供参考的币名，如 "ETH AAVE"，判卷时略过；“回测配置”是策略提交里的配置路径，默认生产配置，名单、槽位和每笔金额照它；“最小名义”按合约写，如 {"ETH/USDT:USDT": 20}，默认 5；
“归档缺”写币安自己就没有的包，如 {"klines 1h 2024-04-18": "BTCUSDT SOLUSDT"}，没写的缺包一律红。分批时若正式回测的持仓月份超出补取范围，会判红并提示把“分钟全取”写成 true。
“币池”写 true，名单里这一段从没进过成交额前二十的合约先去掉，和 screen.py 的 native 一样，前二十的名次不变。名单写全市场时要写，不然内存放不下。
股票、黄金、原油合约不排名，认的是 screen.py 的 STOCKS，和研究、策略同一份。
“数量步长”按合约写，如 {"SOL/USDT:USDT": 0.01}。登记值比归档推算值粗会高估成交量下限，重算终止。更细时警告，仍按登记值算。
每段只给这一段的行情，预热在段内，登记时也要这样算。归档里没有合约规格，价格步长按月用原生回测的函数推算，数量步长默认按近期小时成交量推算，各段共用。
新料一类一个文件，在 ops/research/料/。策略里写着类名，取数用主线上那个料文件的「取数」，PR 里带来的不执行，所以料文件要先合，再送检。"""
import concurrent.futures as cf, io, json, re, subprocess, sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]  # 只用主线这份旁边的 screen.py 和 adverse.py，不用 PR 里的
sys.path.insert(0, str(ROOT))
LEDGER, CONFIG = "ops/research/登记.json", "user_data/config-production.public.json"
SEALED, BP, NOTIONAL = ("2022-09-01", "2023-01-01"), 5, 5
# 币数 × 各段月数之和不超过这个数就全下分钟线，最多两段并行。超过就先跑小时线，分批补分钟线，各段串行回测。
MOST = 600
# 分钟线全下时同时开几条线。一个合约一个月的分钟线有四万多行，开到 screen.PIPES 那么多，解开的表一起放在内存里放不下。
FEW = 12
# 一段的小时线，币数 × 月数到这里为止。
HEAVY = 8000


def stop(ok, message):
    if not ok:
        raise SystemExit(message)


def spans(row):
    return [row["检验区间"]] if isinstance(row["检验区间"][0], str) else row["检验区间"]


def fresh(old, new):
    # 工作流把主线的本文件单独取到临时目录。旧登记不追改，新登记在取数前按每段核。
    for key, row in new.get("独验登记", {}).items():
        if key in old.get("独验登记", {}) or not row: continue
        for a, b in spans(row):
            if "2022-08-25" <= a < b <= "2023-01-06" or "2025-06-28" <= a < b <= "2026-03-01":
                continue
            try:
                valid = date(2027,1,1) <= date.fromisoformat(row.get("登记日期","")) < date.fromisoformat(a) < date.fromisoformat(b)
            except (ValueError, TypeError):
                valid = False
            stop(valid, f"独验 {key} 只能用预留段或登记后新增日期")
    return [key for key, value in new["独验"].items() if key not in old["独验"] or old["独验"][key] != value]


def git(*args):
    return subprocess.check_output(["git", *args])


def material(kind):
    """主线上这一类料文件里写的字。只读原文，不执行。没有这一类是空的。"""
    file = {f.stem: f for f in (ROOT / "ops/research/料").glob("*.py")}.get(kind)
    found = file and re.search(r'^字 = "(\w+)"', file.read_text(), re.M)
    return found[1] if found else ""


def check_active(trial):
    # 只读主线的事前登记。停掉的题不能换个入口当作市价单重算。
    row = trial["登记"]
    book = json.loads((ROOT / "ops/research/登记.json").read_bytes())
    for name, item in book["开发"].items():
        if not isinstance(item, dict) or item.get("结论") != "停": continue
        spec = item.get("独立检验事前日期")
        if not spec: continue
        if (name in (trial.get("题号"), row.get("委托"))
                or Path(row.get("策略文件", "")).name == Path(spec["策略文件"]).name
                or str(row.get("登记Issue")) == str(spec["登记Issue"])):
            raise SystemExit(f"{name} 已停，不取数、不计分。")


def prepare(key, home):
    """策略和配置都取登记的那个提交，不取 PR 现在的样子。"""
    book = json.loads(Path(LEDGER).read_bytes())
    row = book.get("独验登记", {}).get(key)
    stop(row, f"独验 {key} 没有独验登记，没有数可对。请在“独验登记”的同一题号下补齐。")
    check_active({"题号":key,"登记":row})
    for a, b in spans(row):
        stop(not (a < SEALED[1] and SEALED[0] < b), f"独验 {key} 的 {a} 至 {b} 碰到封存段，不下载。请换一段。")
    commit = row.get("策略提交")
    stop(isinstance(commit, str) and re.fullmatch("[0-9a-f]{40}", commit), f"独验 {key} 的策略提交须写成 40 位小写十六进制字符串。")
    if subprocess.run(["git", "cat-file", "-e", commit + "^{commit}"], stderr=subprocess.DEVNULL).returncode:
        stop(not subprocess.run(["git", "fetch", "-q", "--no-tags", "origin", commit]).returncode,
             f"独验 {key} 的策略提交 {commit} 不在 GitHub 上，别人重算不了。请先把那个提交推上去。")
    files = git("ls-tree", "-r", "-z", "--name-only", commit).decode().split("\0")
    found = [f for f in files if f == row["策略文件"]] or [f for f in files if Path(f).name == row["策略文件"]]
    stop(len(found) == 1, f"独验 {key} 的策略文件 {row['策略文件']} 在提交 {commit} 里有 {len(found)} 个，要正好一个。请写全路径。")
    source, config = git("show", f"{commit}:{found[0]}"), json.loads(git("show", f"{commit}:{row.get('回测配置', CONFIG)}"))
    # 只认 screen.py 模板的写法。认不出就红，不猜它读了什么。
    said = re.findall(r'extra\(k\) for k in "(\w*)"', source.decode())
    kind = "".join(re.findall(r'^料类 = "(.*)"$', source.decode(), re.M))
    mine = material(kind)
    stop(mine or not kind, f"独验 {key} 的策略写着料类 {kind}，主线的 ops/research/料/ 里没有这个文件，或文件里没写「字」。请核对类名，新料文件要先单独合入，再送检。")
    stop(len(said) == (b".feather" in (source.replace(b"-1h.feather", b"") if b'"taker"' in source else source)) and set("".join(said)) <= set(mine), f"独验 {key} 的策略自己读新料文件，认不出读的是哪几样，重算不了。请照 screen.py 的模板写，用到新料的写上料类。")
    lots, pairs = row.get("数量步长", {}), config.get("exchange", {}).get("pair_whitelist", [])
    stop(all(p in pairs and type(v) in (int, float) and v > 0 for p, v in lots.items()), f"独验 {key} 的数量步长要按回测配置名单里的合约写正数，如 {{\"SOL/USDT:USDT\": 0.01}}。现在是 {lots}。")
    (home / "in").mkdir(parents=True)
    for name in ("data", "res"):
        (home / name).mkdir()
    (home / "in" / Path(found[0]).name).write_bytes(source)
    (home / "in/trial.json").write_text(json.dumps(dict(题号=key, 判过=book["独验"].get(key, [None])[-1] is True, 登记=row, 策略=Path(found[0]).stem, 配置=config, 料="".join(said), 料类=kind), ensure_ascii=False))


def edge_hours(first, last):
    """首日首柱之前、末日末柱之后的小时。整天缺包另算。"""
    return [first.replace(hour=h) for h in range(first.hour)] + [last.replace(hour=h) for h in range(last.hour + 1, 24)]


def verify_hours(s, home, coin, holes, reopen):
    """只豁免分钟完整且零量、或停市后同名合约两级归档一致的复市前缀。"""
    import pandas as pd
    if not holes: return []
    days = {f"{h:%Y-%m-%d}" for h in holes}
    end = (max(holes) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    m = candles(s, home, "futures/um/*/klines", coin, "1m", min(days), end, set(), days, edges=holes)
    if m is None: return holes
    minutes = m.groupby(m.date.dt.floor("h"))[5]
    zero = set(minutes.size().loc[lambda x: x == 60].index) - set(m.date[m[5] != 0].dt.floor("h"))
    # 前段末柱已停，重开日从零点起整段无记录，两种粒度同时恢复；盘中缺柱不能套用。
    for day, first in m.groupby(m.date.dt.normalize()).date.min().items():
        if first.floor("h") in reopen and first.hour:
            prefix = pd.date_range(day, periods=first.hour, freq="h")
            if set(prefix).issubset(holes): zero.update(prefix)
    missing = [h for h in holes if h not in zero]
    if len(missing) < len(holes): print(f"{coin} 缺小时中有 {len(holes)-len(missing)} 个未见分钟成交，保留原缺口")
    return missing


def candles(s, root, place, coin, frame, a, b, gaps, due=None, monthly=None, edges=(), paid=None):
    """一个合约一种行情的一段。先月包，再用日包补缺日和合约缺小时。包里超出这一段的行不写出去。
    due 是该有的天，补完还没有的记进 gaps。不给就看这样行情自己的头尾：归档里头一天以前算没上市；末一天以后，最后一根没走完那天或没有成交的算下架，不然就是缺包。"""
    import pandas as pd
    hour, kind = (frame + "/") * ("fundingRate" not in place), place.split("/")[-1]
    days = {f"{t:%Y-%m-%d}" for t in pd.date_range(a, b, inclusive="left")}
    want = days if due is None else due
    listed = lambda step: [k for k in s.ls(f"data/{place.replace('*', step)}/{coin}/{hour}", "Key") if k.endswith(".zip")]
    known = [monthly] if monthly else listed("monthly")
    if not hour:
        lack = {d[:7] for d in want} - {k[-11:-4] for k in known}
        gaps.update((f"{kind} {month}", coin) for month in lack)
    rows = [s.pack(root, k) for k in known if k[-11:-4] in {d[:7] for d in (want if frame == "1m" else days)}]
    known = [k[-11:-4] for k in known]
    def dates(t):
        return pd.to_datetime(t[0].where(t[0] < 10**14, t[0] // 1000), unit="ms", utc=True).dt.floor(frame.replace("m", "min")).astype("datetime64[ms, UTC]")
    hourly = frame == "1h" and kind == "klines"
    if (hourly or edges or paid is not None) and rows:
        stamps = pd.concat([dates(t) for t in rows]).drop_duplicates()
        counts = stamps.dt.normalize().value_counts()
        seen = set(counts[counts >= (24 if hourly else 1)].index.strftime("%Y-%m-%d"))
        if edges:  # 只为待核小时补查日包，缺分钟本身不判缺小时。
            counts = stamps.dt.floor("h").value_counts()
            seen -= {f"{t:%Y-%m-%d}" for t in edges if counts.get(t, 0) < 60}
        if paid is not None:  # 交收同刻缺标记价会漏算资金费，先用日包补。
            seen.difference_update(paid.difference(stamps).strftime("%Y-%m-%d"))
    else:
        seen = set().union(*(dates(t).dt.strftime("%Y-%m-%d") for t in rows)) if hour else set()
    if hour and (lost := want - seen):
        extra = listed("daily")
        rows[:0] = [s.pack(root, k) for k in extra if k[-14:-4] in lost]  # 重叠小时仍认月包
        known += [k[-14:-4] for k in extra]
    if not rows:
        if hour and (due or due is None and (not known or min(known) <= max(days) and max(known) >= a[:7])):  # 归档里从头到尾都没有的，多半是名字写错，也不放过
            gaps.update((f"{kind} {frame} {day}", coin) for day in want)
        return None
    table = pd.concat(rows)
    table["date"] = dates(table)  # 现货从 2025 年起是微秒
    early = min(known) < a[:7] or table.date.min() < pd.Timestamp(a, tz="UTC")
    table = table[(table.date >= a) & (table.date < b)].drop_duplicates("date", keep="last").sort_values("date")
    have = set(table.date.dt.strftime("%Y-%m-%d"))
    if paid is not None:  # 整天缺包仍按天登记。
        gaps.update((f"{kind} 1h {t:%Y-%m-%d %H:%M}", coin) for t in paid.difference(table.date) if f"{t:%Y-%m-%d}" in have)
    if hourly:
        # 只查已有首末柱之间。零成交的相邻一小时也可能有量，不能当作未上市或已下架。
        if len(table) > 1:
            missing = pd.date_range(table.date.iloc[0], table.date.iloc[-1], freq="h").difference(table.date)
            holes = [t for t in missing if f"{t:%Y-%m-%d}" in have]
            check = [t for t in holes if f"{t:%Y-%m-%d}" in want]  # 借量月不取段外分钟
            reopen = set(table.date[(table.date.dt.hour.shift() == 23) & (table[5].shift() == 0)]) if check else set()
            gaps.update((f"{kind} 1h {t:%Y-%m-%d %H:%M}", coin) for t in (set(holes) - set(check)) | set(verify_hours(s, root, coin, check, reopen)))
    if hour and due is not None:
        gaps.update((f"{kind} {frame} {day}", coin) for day in want - have)
    elif hour and have:
        last = table.iloc[-1]
        over = max(known) <= max(have) and ((last.date + pd.Timedelta(frame)).hour or not last[5] > 0)
        gaps.update((f"{kind} {frame} {day}", coin) for day in want - have if (early or day > min(have)) and not (over and day > max(have)))
    return table.reset_index(drop=True)


def wide(bars, a, b):
    """名单里每个合约的小时线，排到这一段的每个小时上。"""
    import pandas as pd
    hours = pd.date_range(a, b, freq="h", inclusive="left")
    return {p.split(":")[0].replace("/", ""): t.set_index(t.date.dt.tz_localize(None)).reindex(hours) for p, t in bars.items()}


def pool_only(s, bars, a, b, gaps):
    """这一段进过币池的合约。"""
    import pandas as pd
    rank = s.ranks(pd.DataFrame({p: t[4] * t[5] for p, t in zip(bars, wide(bars, a, b).values())}, dtype=float))
    near = set(rank.columns[(rank <= s.TOP).any()])
    # 未进池的合约只影响次日起的排名。按同一张排名表排除末日、退市后和被剔除后的小时。
    until = {p: str(rank[p].last_valid_index() or "")[:10] for p in bars}
    out = {p.split(":")[0].replace("/", ""): until[p] for p in bars if p not in near}
    gaps.difference_update({(w, c) for w, c in gaps if ":" in w and c in out and w.split()[2] >= out[c]})
    probes = [p for p, t in bars.items() if (first := t.date.iloc[0]).hour and f"{first:%Y-%m-%d}" < until[p]]
    # 对照只取第一次有此前整日排名的名单。此后才进前二十的币不追溯买入。
    first = rank.le(s.TOP).any(axis=1)
    when = first.idxmax() if first.any() else None
    basket = {p: when.isoformat() for p in near if rank.at[when, p] <= s.TOP}
    return near, probes, basket


def feeds(s, home, folder, letters, own, bars, a, b):
    """只取主线上的料文件，和研究端共用取数函数。"""
    import pandas as pd
    hours, coins = pd.date_range(a, b, freq="h", inclusive="left"), {p.split(":")[0].replace("/", ""): p for p in bars}
    s.wear(ROOT / "ops/research/料" / f"{own}.py")
    (home / "料").mkdir(exist_ok=True)
    grid = s.tables(hours, [*coins], home / "料")
    stop(not (bare := [k for k in letters if grid[k].isna().all(axis=None)]), f"{own} 的 {'、'.join(bare)} 在 {a} 至 {b} 整张是空的，没取到，不能当成没有信号。先重跑一次。")
    for k in letters:
        out = grid[k].rename(columns=coins)
        out.insert(0, "date", hours.tz_localize("UTC"))
        out.to_feather(folder / f"{k}.feather")


def lot(s, home, coin, own, checked=(), skipped=(), known=(), declared=()):
    """从新到旧逐月取小时成交量的最大公约数，累计满 24 个有成交的小时就停。优先用 own 里已下好的月份，跳过封存月。"""
    import numpy as np, pandas as pd
    files = {k[-11:-4]: k for k in s.ls(f"data/futures/um/monthly/klines/{coin}/1h/", "Key") if k.endswith(".zip")}
    amount = hours = 0
    edges, used = set(), set()
    for month in sorted(files.keys() | own.keys(), reverse=True):
        if hours < 24 and not SEALED[0] <= month + "-01" < SEALED[1]:
            used.add(month)
            if month in own:
                values = own[month]
            else:
                # 借量的月包也核内部缺口。只在检验段补日包，不另取段外行情。
                start = month + "-01"
                end = (pd.Timestamp(start) + pd.offsets.MonthBegin()).strftime("%Y-%m-%d")
                gaps = {(w, c) for w, c in skipped if c == coin and w.split()[2][:7] == month}
                days = checked[month] if month in checked else set()
                table = candles(s, home, "futures/um/*/klines", coin, "1h", start, end, gaps, days, files[month])
                values = table[5]
                if len(table):
                    edges.update((table.date.iloc[0], table.date.iloc[-1]))
                settle({}, {(w, c) for w, c in gaps if ":" in w})
            volume = np.rint(values.to_numpy(float) * 1e3).astype("int64")  # 最细到 0.001，再放大可能超出浮点整数精度
            amount, hours = np.gcd(amount, np.gcd.reduce(volume)), hours + (volume > 0).sum()
    # 落选段可证明借量月的边界；本身没有用于排名、回测或定量的缺柱不拦。
    active = edges.union(t for first, last, kept, *_ in known if kept for t in (first, last))
    seen = sorted(edges.union(t for first, last, *_ in known for t in (first, last)))
    for last, first in zip(seen, seen[1:]):
        if not edges.intersection((last, first)) or f"{last:%Y-%m}" == f"{first:%Y-%m}": continue
        if last.hour == 23 and not first.hour: continue
        days = pd.date_range(last.normalize(), first.normalize(), inclusive="neither")
        if all((f"klines 1h {day:%Y-%m-%d}", coin) in declared for day in days):
            settle({}, {(f"klines 1h {t:%Y-%m-%d} {h:02}:00", coin) for t, h in ((last, 23), (first, 0)) if t.hour != h and t in active})
    # 落选段借用的月份只核参与定量的一侧。入池段已经逐段核过。
    for first, last, kept, probed, a, b in known:
        if kept: continue
        holes = [t for t in edge_hours(first, last) if f"{t:%Y-%m}" in used and (first if t < first else last) in edges
                 and not (probed and t < first)]
        if holes:
            gaps = set()
            probe(s, home, coin, pd.Series([first, last]), a, b, holes, gaps)
            settle({}, gaps.difference(declared))  # 已核准整日缺包，具体小时仍要核。
    return float(amount / 1e3) or 1.


def desk(s, a, b):
    """借 screen.py 的下载和拼表，只把时间换成这一段。包读完就删，一台机器放不下全部原包。"""
    import pandas as pd
    from unittest.mock import patch
    sizes, take = [], s.pack

    def pack(root, key):
        table, path = take(root, key), root / "raw" / re.split("monthly/|daily/", key)[1]
        sizes.append(path.stat().st_size)
        path.unlink()
        return table
    hours = pd.date_range(a, b, freq="h", inclusive="left")
    return sizes, patch.multiple(s, HOURS=hours, SEG=[0], pack=pack)


def settle(row, gaps):
    """缺包不当成没有。币安自己就缺的，写进登记才放行，谁都看得见。"""
    # 归档和公开流水都没有的交收点可按合约、UTC 钟点精确登记。行情和标记价的缺小时不能这样免掉。
    holes = sorted(f"{coin} {what}" for what, coin in gaps if ":" in what and not what.startswith("fundingRate 1h "))
    stop(not holes, "有效时段缺小时，不能判卷。请补齐后重跑这一项。UTC " + "、".join(holes))
    told = {(what, coin) for what, coins in row.get("归档缺", {}).items() for coin in coins.split()}
    lack = {}
    for what, coin in sorted(gaps - told):
        lack.setdefault(what, []).append(coin)
    import pandas as pd
    due = {x.split()[1]: pd.Period(x.split()[1], "M").end_time + pd.Timedelta("5D") > pd.Timestamp.now("UTC").tz_localize(None) for x in lack if re.fullmatch(r"fundingRate [0-9]{4}-[0-9]{2}", x)}
    fund = "".join(f"{m} 的资金费归档缺月包，还没出：它次月初才出，也没有日包。等出了重跑这一项，检验区间登记过就不要再动。\n" if wait else
                   f"{m} 的资金费归档缺月包，早该出了，等不来。多半是合约那个月才上市或刚下架，没结过资金费。\n" for m, wait in due.items())
    stop(not lack, fund + "归档缺包，不能当成没有这份料。先重跑一次；币安那边确实没有的，把下面这格并进独验登记：\n"
         + json.dumps({"归档缺": {k: " ".join(v) for k, v in lack.items()}}, ensure_ascii=False))


def write(home, i, pair, frame, name, table):
    import pandas as pd
    out = pd.DataFrame({"date": table.date, **{k: table[2 if name == "funding_rate" else j].astype(float) for j, k in enumerate(("open", "high", "low", "close", "volume"), 1)}})
    path = home / "data" / str(i) / "futures" / f"{pair.replace('/', '_').replace(':', '_')}-{frame}-{name}.feather"
    path.parent.mkdir(parents=True, exist_ok=True)
    out.to_feather(path)
    hole = 0 if name == "funding_rate" else int((table.date.iloc[-1] - table.date.iloc[0]) / pd.Timedelta(frame)) + 1 - len(table)
    if hole and frame == "1h":
        print(f"{pair} {name} {frame} 实有 {table.date.iloc[0]} 至 {table.date.iloc[-1]}，中间缺 {hole} 根")


def load():
    sys.path.insert(0, str(ROOT / "ops/research"))
    import screen
    return screen


def minute_edges(gaps, pair, hours, minutes, holes=None):
    # 分钟线有实际成交才证明首尾缺小时，不据零成交推断上市、退市时刻。
    first, last = hours.iloc[0], hours.iloc[-1]
    hits = minutes.date[(minutes[5] > 0) & ((minutes.date < first) | (minutes.date > last))].dt.floor("h")
    if hits.empty: return
    coin = pair.split(":")[0].replace("/", "")
    gaps.update((f"klines 1h {day}", coin) for day in set(hits.dt.date) - {first.date(), last.date()})
    left, right = hits.min(), hits.max()
    gaps.update((f"klines 1h {t:%Y-%m-%d %H:%M}", coin) for t in (edge_hours(first, last) if holes is None else holes)
                if left <= t < first or last < t <= right)


def probe(s, home, coin, hours, a, b, holes, gaps):
    # 分批、全下共用检验段内的边界依据。相邻日有成交也能证明首末日少柱。
    import pandas as pd
    due = {f"{d:%Y-%m-%d}" for t in holes for d in (t, t + pd.Timedelta(days=-1 if t < hours.iloc[0] else 1))
           if a <= f"{d:%Y-%m-%d}" < b}
    minutes = candles(s, home, "futures/um/*/klines", coin, "1m", a, b, set(), due, edges=holes)
    if minutes is not None: minute_edges(gaps, coin, hours, minutes, holes)


def settlements(rates, live, coin, gaps, traded):
    """只在交收时核标记价。月包第 2 列是当期交收间隔，变档时不把旧间隔外推。"""
    import pandas as pd
    if rates is None or not len(live):
        return live[:0]
    rates = rates[rates.date.isin(live)]
    paid = pd.DatetimeIndex(rates.date)
    # 停牌时没有成交，不能推算欠交收。已交收的仍要核同刻标记价。
    due = traded[1:][traded[1:].hour % 8 == 0]
    step, elapsed = pd.to_timedelta(rates[1], unit="h"), rates.date.diff()
    # 变档可在两个旧周期之间生效。只在前后同档时逐个查中间漏掉的钟点。
    skipped = (elapsed > step) & (step == step.shift())
    for end, width, span in zip(rates.date[skipped], step[skipped], elapsed[skipped]):
        due = due.union(pd.date_range(end - span, end, freq=width, inclusive="neither").intersection(traded))
    gaps.update((f"fundingRate 1h {t:%Y-%m-%d %H:%M}", coin) for t in due.difference(paid) if (f"fundingRate {t:%Y-%m}", coin) not in gaps)
    return paid


def fetch(home):
    trial = json.loads((home / "in/trial.json").read_bytes())
    check_active(trial)
    s = load()
    import pandas as pd
    from freqtrade.data.btanalysis import get_tick_size_over_time
    pairs, row, gaps, spec, letters = trial["配置"]["exchange"]["pair_whitelist"], trial["登记"], set(), {}, trial.get("料", "")
    size = len(pairs) * sum(len(pd.period_range(a, pd.Timestamp(b) - pd.Timedelta("1ns"), freq="M")) for a, b in spans(row))
    small, sizes, lacks, own = size <= MOST, [], set(), {}
    source = (home / "in" / f"{trial['策略']}.py").read_bytes()
    premium, taker = b"premiumIndex" in source, b'"taker"' in source
    kinds = [("markPriceKlines", "1h", "mark"), *[("premiumIndexKlines", "1h", "premiumIndex")] * premium,
             *[("klines", "1m", "futures"), ("markPriceKlines", "1m", "mark")] * small]
    print(f"{len(pairs)} 个合约共 {size} 个月，" + ("分钟线全下。" if small else f"超过 {MOST}，先只下小时线。"))
    checked, skipped, end, tail, known = {}, set(), None, {}, {}
    for i, (a, b) in sorted(enumerate(spans(row)), key=lambda part: part[1]):
        for day in pd.date_range(a, b, inclusive="left"):
            checked.setdefault(f"{day:%Y-%m}", set()).add(f"{day:%Y-%m-%d}")
        got, swap = desk(s, a, b)
        with swap, cf.ThreadPoolExecutor(FEW if small else s.PIPES) as pool:
            def one(pair, kind="klines", frame="1h", name="futures", days=None):
                coin, paid = pair.split(":")[0].replace("/", ""), None
                if (frame, name) == ("1h", "mark"):
                    rates = candles(s, home, "futures/um/*/fundingRate", coin, frame, a, b, gaps, days)
                    if rates is not None and not rates.empty:
                        write(home, i, pair, frame, "funding_rate", rates)
                    t = bars[pair]
                    traded = t.date[t[5] > 0]
                    live = pd.DatetimeIndex(t.date[t.date.between(traded.min(), traded.max())])
                    paid = settlements(rates, live, coin, gaps, pd.DatetimeIndex(traded))
                edges = edge_hours(bars[pair].date.iloc[0], bars[pair].date.iloc[-1]) if (frame, kind) == ("1m", "klines") else ()
                table = candles(s, home, f"futures/um/*/{kind}", coin, frame, a, b, gaps, days, edges=edges, paid=paid)
                if table is None or table.empty:
                    return None
                if (frame, kind) == ("1m", "klines"):
                    minute_edges(gaps, pair, bars[pair].date, table)
                write(home, i, pair, frame, name, table)
                return table if (frame, name) == ("1h", "futures") else None
            bars = {p: t for p, t in zip(pairs, pool.map(one, pairs)) if t is not None}
            stop(bars, f"{'、'.join(pairs)} 在 {a} 至 {b} 没有归档。请核对名单和检验区间。")
            print(f"第 {i + 1} 段没有行情的合约（没上市或已下架）：", *(p for p in pairs if p not in bars))
            # 相邻段只核两端实际有行情的日子，中间整天缺包仍按归档缺处理。
            if a != end: tail.clear()
            for p in tail.keys() & bars.keys():
                last, kept, quiet = tail[p]
                first = bars[p].date.iloc[0]
                for t in verify_hours(s, home, p.split(":")[0].replace("/", ""), edge_hours(first, last), {first} if quiet and last.hour == 23 else set()):
                    missing = gaps if t.date() == first.date() else lacks if kept else skipped
                    missing.add((f"klines 1h {t:%Y-%m-%d %H:%M}", p.split(":")[0].replace("/", "")))
            end, near = b, set(bars)
            if row.get("币池"):
                before = gaps.copy()
                near, probes, basket = pool_only(s, bars, a, b, gaps)
                skipped.update(before - gaps)  # 可能借去定步长，单月重读看不出跨月缺口。
                print(f"第 {i + 1} 段 {len(bars)} 个合约里 {len(near)} 个进过前 {s.TOP}")
            def boundary(p):
                hours = bars[p].date
                holes = edge_hours(hours.iloc[0], hours.iloc[-1])
                if p not in near:
                    holes = [t for t in holes if p in probes and t < hours.iloc[0]]
                if holes: probe(s, home, p.split(":")[0].replace("/", ""), hours, a, b, holes, gaps)
            list(pool.map(boundary, bars))
            for p, t in bars.items():
                tail[p] = t.date.iloc[-1], p in near, t[5].iloc[-1] == 0
                known.setdefault(p, []).append((t.date.iloc[0], t.date.iloc[-1], p in near, row.get("币池") and p in probes, a, b))
            bars = {p: t for p, t in bars.items() if p in near}
            weigh = sum(map(len, bars.values())) / 730
            stop(weigh <= HEAVY, f"第 {i + 1} 段 {len(bars)} 个合约的小时线共 {weigh:.0f} 个月，超过 {HEAVY}，一台机器的内存放不下。策略只做成交额前二十的，在独验登记里写“币池”: true；不是的，先给 recheck.py 换省内存的办法，检验区间登记过就不要再动。")
            days = {p: set(t.date.dt.strftime("%Y-%m-%d")) for p, t in bars.items()}
            jobs = [(p, *k, days[p]) for p in bars for k in kinds]
            list(pool.map(lambda job: one(*job), jobs))
            if letters:
                feeds(s, home, home / "data" / str(i), letters, trial["料类"], bars, a, b)
        if taker:  # 历史复算按小时读取时间、收盘价、成交额和主动买成交额。
            (folder := home / "data" / str(i) / "taker").mkdir(exist_ok=True)
            for pair, table in bars.items():
                pd.DataFrame({"date": table.date, **{k: table[j].astype(float) for k, j in dict(close=4, quote=7, buy=10).items()}}).to_feather(folder / f"{pair.split(':')[0].replace('/', '')}-1h.feather")
        for pair, table in bars.items():  # 原生回测按月从小时线认价格步长，这里用同一个函数。全是整数价的月认不出，照原生沿用前一个月
            ticks = get_tick_size_over_time(pd.DataFrame({"date": table.date, **{k: table[j].astype(float) for j, k in enumerate(("open", "high", "low", "close"), 1)}}))
            ticks = ticks.ffill().fillna(ticks.min()).fillna(1.)
            spec.setdefault(str(i), {})[pair] = {"price": {f"{t:%Y-%m}": v for t, v in ticks.items()}}
            if row.get("币池"):
                spec[str(i)][pair]["持有起点"] = basket.get(pair)
            own.setdefault(pair, {}).update((month, part[5]) for month, part in table.groupby(table.date.dt.strftime("%Y-%m")))
        sizes += got
        traded = {p.split(":")[0].replace("/", ""): {d[:n] for d in t.date[t[5] > 0].dt.strftime("%Y-%m-%d") for n in (7, 10)} for p, t in bars.items()}
        lacks |= {(what, coin) for what, coin in gaps if ":" in what or what.startswith("klines 1h") or what.split()[-1] in traded.get(coin, ())}  # 没成交的那几天，别的料没有也不用
        gaps.clear()
    settle(row, lacks)
    got, swap = desk(s, a, b)
    with swap, cf.ThreadPoolExecutor(s.PIPES) as pool:
        lots = dict(zip(own, pool.map(lambda p: lot(s, home, p.split(":")[0].replace("/", ""), own[p], checked, skipped, known[p], lacks), own)))
    sizes += got
    for pair, amount in row.get("数量步长", {}).items():
        stop(not amount > lots.get(pair, amount), f"{pair} 登记的数量步长 {amount} 比归档认出来的 {lots.get(pair)} 粗，每笔的量会高于订单数量下限，净额是放大的。请照归档改登记，或不写。")
        if amount < lots.get(pair, amount):
            print(f"::warning::{pair} 的数量步长照登记的 {amount} 算，归档最近一个月认出来是 {lots[pair]}。登记的更细，会多出实盘发不出的单，合并前请核对。")
    lots |= row.get("数量步长", {})
    for part in spec.values():
        for pair, size in part.items():
            size["amount"] = lots[pair]
    (home / "data/spec.json").write_text(json.dumps(spec))
    if not small:
        (home / "data/分批").touch()
    print(f"下载 {len(sizes)} 个包，{sum(sizes) / 1e6:.1f} MB，校验和都相符。数量步长 {lots}")


def held(home, trial, i, rough):
    """一段回测里每笔仓从开到平占了哪些月。"""
    import pandas as pd
    from freqtrade.data.btanalysis import load_backtest_stats
    file, = (home / "res" / f"{i}{'粗' * rough}" / "backtest_results").glob("*.zip")
    for t in load_backtest_stats(file)["strategy"][trial["策略"]]["trades"]:
        yield t["pair"], pd.period_range(*(pd.to_datetime(t[k], unit="ms") for k in ("open_timestamp", "close_timestamp")), freq="M")


def minutes(home):
    """分批时按粗跑每笔的持仓月和平仓次月补分钟线。“分钟全取”写 true 时，有仓合约取整段。整段无仓就选规格表第一个合约和本段首月。按段内有成交的日期选包。"""
    trial = json.loads((home / "in/trial.json").read_bytes())
    check_active(trial)
    if not (home / "data/分批").exists():
        return print("量小，分钟线已经全下，不用分批")
    import pandas as pd
    s, row, gaps, spec = load(), trial["登记"], set(), json.loads((home / "data/spec.json").read_bytes())
    for i, (a, b) in enumerate(spans(row)):
        need, whole = {}, {str(m) for m in pd.period_range(a, b, freq="M")}
        for pair, months in held(home, trial, i, True):
            need.setdefault(pair, set()).update(whole if row.get("分钟全取") else {str(m) for m in (*months, months[-1] + 1)})
        need = need or {next(iter(spec[str(i)])): {a[:7]}}  # 一笔都没有也要有一份分钟线，原生才肯跑
        got, swap = desk(s, a, b)

        def one(job):
            pair, (kind, name) = job
            bars = pd.read_feather(home / "data" / str(i) / "futures" / f"{pair.replace('/', '_').replace(':', '_')}-1h-futures.feather")
            days = {d for d in bars.date[bars.volume > 0].dt.strftime("%Y-%m-%d") if d[:7] in need[pair]}
            edges = edge_hours(bars.date.iloc[0], bars.date.iloc[-1]) if kind == "klines" else ()
            extra = {f"{t:%Y-%m-%d}" for t in edges if f"{t:%Y-%m}" in need[pair]}
            absent = set()
            table = candles(s, home, f"futures/um/*/{kind}", pair.split(":")[0].replace("/", ""), "1m", a, b, absent, days | extra, edges=edges)
            gaps.update((w, c) for w, c in absent if w.split()[-1] in days)
            if table is not None and len(table):
                if kind == "klines":
                    minute_edges(gaps, pair, bars.date, table)
                write(home, i, pair, "1m", name, table)
        with swap, cf.ThreadPoolExecutor(8) as pool:
            list(pool.map(one, [(p, k) for p in need for k in (("klines", "futures"), ("markPriceKlines", "mark"))]))
        (home / "data" / str(i) / "分钟.json").write_text(json.dumps({p: sorted(m) for p, m in need.items()}))
        print(f"第 {i + 1} 段 {len(need)} 个合约有仓，下 {sum(map(len, need.values()))} 个月的分钟线，{len(got)} 个包，{sum(got) / 1e6:.1f} MB")
    settle(row, gaps)


def ungated(load):
    """粗跑时还没有分钟线。策略定下单量、定价、确认入场时读不到分钟价，就一笔都不开，后面便不知道该下哪些月。这三处都放行，只留信号。"""
    def loaded(self, strategy):
        load(self, strategy)
        vars(strategy).update(custom_stake_amount=lambda proposed_stake, **_: proposed_stake,
                              custom_entry_price=lambda proposed_rate, **_: proposed_rate, confirm_trade_entry=lambda **_: True)
    return loaded


def back(job):
    """一段的原生回测。合约规格固定，别的全走原生。rough 是只用小时线、不限仓数的那遍。"""
    from unittest.mock import patch
    from ccxt.async_support import binance
    from freqtrade.exchange import Binance
    from freqtrade.data.dataprovider import DataProvider
    from freqtrade.main import main
    from freqtrade.optimize.backtesting import Backtesting
    home, i, (a, b), trial, rough = job
    out, floor = home / "res" / f"{i}{'粗' * rough}", trial["登记"].get("最小名义", {})
    out.mkdir()
    sizes = json.loads((home / "data/spec.json").read_bytes())[str(i)]
    config = {**trial["配置"], "dry_run": True, "pairlists": [{"method": "StaticPairList"}], "strategy": trial["策略"]}
    config["exchange"] = {**config["exchange"], "pair_whitelist": list(sizes)}  # 这一段还没上市或已经下架的不在里面
    if rough:
        config |= dict(max_open_trades=-1, stake_amount=1000)
    (out / "config.json").write_text(json.dumps(config))
    market, tiers = [], {}
    for pair, size in sizes.items():
        base = pair.split("/")[0]
        market.append(dict(id=base + "USDT", symbol=pair, base=base, quote="USDT", settle="USDT", type="swap", spot=False, swap=True, contract=True, linear=True, active=True, contractSize=1,
                           precision=dict(amount=size["amount"], price=min(size["price"].values())), limits=dict(amount=dict(min=size["amount"], max=None), cost=dict(min=floor.get(pair, NOTIONAL), max=None)), info={}))
        tiers[pair] = [dict(tier=1, minNotional=0, maxNotional=1e12, maintenanceMarginRate=.02, maxLeverage=20, info=dict(cum="0"))]
    read, lack = DataProvider._historic_ohlcv, set()
    ready = {f.stem for f in (home / "data" / str(i) / "futures").glob("*.feather")}
    kinds = {name.split("-", 1)[1] for name in ready}

    def known(self, pair, timeframe, candle_type="", exchange_name=None):
        # 2026.12 的两个行情入口都经此处，其他交易所的同名合约不能拿本地数据顶替。
        if exchange_name:
            lack.add(f"{exchange_name} {pair} {timeframe}")

        # 没备的行情，原生只警告一声，给张空表接着跑，那条信号就悄悄没了。照这一段真写出来的文件认合约、周期、种类，对不上就记下，跑完就红。
        # 分批时分钟线只有一部分合约有。放过标记价，定下单量要读；拿分钟成交线做信号的不放过。
        kind = f"{timeframe}-{candle_type or 'futures'}"
        file = f"{pair.replace('/', '_').replace(':', '_')}-{kind}"
        if pair not in sizes or kind != "1m-mark" and (file not in ready if timeframe == "1m" else kind not in kinds):
            lack.add(f"{pair} {kind}")
        return read(self, pair, timeframe, candle_type, exchange_name)

    def asked(what, call):
        # 逐笔、盘口、报价和实时资金费，重算都没备。
        return lambda *args, **k: lack.add(f"dp.{what}") or call(*args, **k)
    with patch.multiple(DataProvider, _historic_ohlcv=known, **{what: asked(what, getattr(DataProvider, what)) for what in ("trades", "ticker", "orderbook", "funding_rate")}), patch.object(binance, "fetch_markets", return_value=market), patch.object(Binance, "load_leverage_tiers", return_value=tiers), \
            patch.object(Backtesting, "_set_strategy", ungated(Backtesting._set_strategy) if rough else Backtesting._set_strategy):
        try:
            main(["backtesting", "-c", str(out / "config.json"), "--userdir", str(out), "--strategy-path", str(home / "in"), "--datadir", str(home / "data" / str(i)),
                  "--timerange", "-".join(day.replace("-", "") for day in (a, b)),
                  *["--timeframe-detail", "1m"] * (not rough), "--fee", str(BP / 1e4), "--dry-run-wallet", "1000000", "--cache", "none", "--export", "trades"])
        except SystemExit as e:
            stop(not lack, f"策略还要读 {'、'.join(sorted(lack))}，重算没备。请先给 recheck.py 接上这份行情。")
            stop(not e.code, f"第 {i + 1} 段 {a} 至 {b} 原生回测退出 {e.code}，看上面的日志。")
    stop(not lack, f"策略还要读 {'、'.join(sorted(lack))}，重算没备。读不到会当成没信号，算出来的数是错的。请先给 recheck.py 接上这份行情。")
    stop(list(out.glob("backtest_results/*.zip")), f"第 {i + 1} 段 {a} 至 {b} 没有导出成交。")


def run(home, rough=False):
    trial, split = json.loads((home / "in/trial.json").read_bytes()), (home / "data/分批").exists()
    if rough and not split:
        return print("量小，分钟线已经全下，不用先跑小时线")
    check_active(trial)
    with cf.ProcessPoolExecutor(1 if split else 2, max_tasks_per_child=1) as pool:
        list(pool.map(back, [(home, i, span, trial, rough) for i, span in enumerate(spans(trial["登记"]))]))
    if split and not rough:
        covered(home, trial)


def covered(home, trial):
    """有仓的月份都要有分钟线。没有的，原生会拿上一根收盘价填，成交是假的。"""
    for i in range(len(spans(trial["登记"]))):
        have = json.loads((home / "data" / str(i) / "分钟.json").read_bytes())
        late = {f"{pair} {m}" for pair, months in held(home, trial, i, False) for m in months if str(m) not in have.get(pair, ())}
        stop(not late, f"第 {i + 1} 段有仓走到了没下分钟线的月份：{'、'.join(sorted(late))}。请在独验登记里写“分钟全取”: true，再推一次。")


def chance(close, ret, parts):
    """单侧 p。各段按 UTC 日补齐空仓日，从段首每七天合计一次，几段接成一列。"""
    import numpy as np, pandas as pd
    from scipy.stats import ttest_1samp
    day = pd.Series(ret, pd.DatetimeIndex(pd.to_datetime(close, utc=True)).floor("D")).groupby(level=0).sum()
    x = np.concatenate([day.reindex(pd.date_range(a, b, inclusive="left", tz="UTC"), fill_value=0.).resample("7D").sum() for a, b in parts])
    return float(ttest_1samp(x, 0, alternative="greater").pvalue) if np.count_nonzero(x) >= 7 else 1.


# 仅复算已有判卷时保留当时的平仓日口径。
PAST = {"二层提现-01": "d3c0efd3476ef33f595396d1953702193c67532b", "点燃-01": "7d2b0862d35e4c0d4bcb3f4242360f3d51073568",
        "WM01": "c42c980e2320c8ca00596a04071d38a69dc3b840", "D-01": "5dec499fcac5212b2587395b981ca1f801e8a81f"}


def marked(home, i, span, trades, pairs, _slots, basket=None):
    """两边各一份本金。策略按当日及此前的并发名义本金折算，不用未来交易量、槽位或名单长度放大。
    对照名单开始后不换币，停牌前亏损照算，退市后留现金。两边按实付时刻扣资金费。"""
    import numpy as np, pandas as pd
    days = pd.date_range(*span, inclusive="left", tz="UTC")
    daily, hold = np.zeros(len(days)), np.zeros(len(days))
    stop(set(trades.pair) <= pairs, "有成交不在本段名单中")
    if not pairs: return pd.Series(daily, days), pd.Series(hold, days)
    if basket is None: basket = dict.fromkeys(pairs, span[0])
    stop(basket, "对照名单为空，请核对首日排名和让开名单")
    events = []
    for pair in sorted(set(trades.pair) | basket.keys()):
        def hours(kind):
            file = home / "data" / str(i) / "futures" / f"{pair.replace('/', '_').replace(':', '_')}-1h-{kind}.feather"
            cols = ["date", "open"] + (["close"] if kind != "funding_rate" else []) + (["volume"] if kind == "futures" else [])
            return pd.read_feather(file, columns=cols, use_threads=False).set_index("date")
        bars = hours("futures")
        bars = bars[(bars.index >= days[0]) & (bars.index < pd.Timestamp(span[1], tz="UTC")) & (bars.volume > 0)]
        own = trades[trades.pair == pair]
        if bars.empty:
            stop(own.empty, f"{pair} 有仓无成交柱，请核对持仓时段")
            continue
        begin, finish = bars.index[0], bars.index[-1]
        mark = hours("mark").loc[begin:finish]
        rate = hours("funding_rate").open.loc[begin:finish]
        for frame in (bars, mark, rate):
            stop(frame.index.is_monotonic_increasing and frame.index.is_unique and np.isfinite(frame.values).all(), "小时行情重复、乱序或缺数")
        stop(not mark.empty and (mark.values > 0).all(), f"{pair} 缺标记价，请核对成交时段")
        flow = rate * mark.open.reindex(rate.index)
        stop(flow.notna().all(), f"{pair} 资金费缺同期标记价，请补齐有效时段归档")
        first, last = ((t.normalize()-days[0]).days for t in (begin, finish))
        ends = mark.close.reindex(days[first:last]+pd.Timedelta(hours=23)).to_numpy()
        stop(np.isfinite(ends).all(), f"{pair} 缺日末标记价，请补齐持有期归档")
        if pair in basket:
            start = pd.Timestamp(basket[pair], tz="UTC")
            if start in bars.index:
                initial = bars.open.at[start]
                stop(initial > 0 and bars.close.iloc[-1] > 0, f"{pair} 缺对照首末成交价")
                day = (start.normalize()-days[0]).days
                hold[day:last+1] += np.diff(np.r_[initial, ends[day-first:], bars.close.iloc[-1]]) / initial
                paid = flow.loc[start:]
                np.add.at(hold, (paid.index.normalize()-days[0]).days, -paid.values/initial)
        for row in own.itertuples():
            a, b = pd.to_datetime([row.a, row.out], utc=True, format="mixed")
            start, end = ((t.normalize()-days[0]).days for t in (a, b))
            stop(a <= b and a.floor("h") in bars.index and b.floor("h") in bars.index, f"{pair} 持仓超出成交时段，请核对交割")
            events.extend([(a, row.q*row.entry), (max(b, a+pd.Timedelta(microseconds=1)), -row.q*row.entry)])
            change = row.side * np.diff(np.r_[row.entry, ends[start-first:end-first], row.exit])
            change[0] -= row.entry * BP / 10000
            change[-1] -= row.exit * BP / 10000
            paid = flow.loc[a:b]
            np.add.at(change, (paid.index.normalize()-days[start]).days, -row.side * paid.values)
            stop(np.isclose(change.sum()*row.q, row.net, rtol=1e-9, atol=1e-8), f"{pair} 逐日盯市与不利价净额不符")
            daily[start:end+1] += change * row.q
    # 整段空仓也要扣掉同期持有收益，只跳过策略本金折算。
    if events:
        when, amounts = zip(*events)
        used = pd.Series(amounts, index=when).groupby(level=0).sum().cumsum()
        capital = used.groupby(used.index.normalize()).max().reindex(days, fill_value=0.).cummax()
        daily /= capital.where(capital>0, 1.).to_numpy()
    return pd.Series(daily, days), pd.Series(hold/len(basket), days)


def market_chance(home, table, parts, spec, slots, skip):
    import pandas as pd
    if table.empty: return 1.
    rows = []
    for i, part in enumerate(parts):
        pairs = {p for p in spec[str(i)] if p.split("/")[0] not in skip}
        basket = {p: spec[str(i)][p].get("持有起点", part[0]) for p in pairs}
        rows.append(marked(home, i, part, table[table.segment == i], pairs, slots, {p: t for p, t in basket.items() if t}))
    daily, hold = (pd.concat(series) for series in zip(*rows))
    # 两项都须过线，熊市里少亏不能代替正收益。舍去纯浮点相消的残差。
    excess = (daily-hold).where((daily-hold).abs() > 1e-14, 0.)
    return max(chance(daily.index, x.to_numpy(), parts) for x in (daily, excess))


def compare(trial, count, net, p):
    """净额差要小于半分，p 值差要小于万分之零点五。判过的，拿重算的数再过一遍线，四舍五入凑不过去。"""
    row, key = trial["登记"], trial["题号"]
    if count != row["笔数"]:
        yield f"独验 {key} 登记 {row['笔数']} 笔，重算 {count} 笔。"
    if not abs(net - row["净额"]) < .005:
        yield f"独验 {key} 登记净额 {row['净额']}，重算 {net:.8f}。"
    if not abs(p - row["p值"]) < .00005:
        yield f"独验 {key} 登记 p 值 {row['p值']}，重算 {p:.8f}。"
    if trial["判过"] and not (net > 0 and p <= min(row["误判份额"], .0125)):
        yield f"独验 {key} 判过，重算净额 {net:.8f}、p 值 {p:.8f} 没过线。"


def judge(home):
    import pandas as pd
    trial = json.loads((home / "in/trial.json").read_bytes())
    check_active(trial)
    parts, spec, rows = spans(trial["登记"]), json.loads((home / "data/spec.json").read_bytes()), []
    for i in range(len(parts)):
        file, = (home / "res" / str(i) / "backtest_results").glob("*.zip")
        traded = {pair for pair, _ in held(home, trial, i, False)}  # 只传有成交的，全名单会超过一个参数的长度上限
        text = subprocess.run([sys.executable, "-B", ROOT / "user_data/adverse.py", file, home / "data" / str(i), trial["策略"],
                               json.dumps({p: v["price"] for p, v in spec[str(i)].items() if p in traded}), str(BP)], check=True, stdout=subprocess.PIPE, text=True).stdout
        rows += [pd.read_csv(io.StringIO(text)).assign(segment=i)] if text.strip() else []
    table = pd.concat(rows) if rows else pd.DataFrame(columns=["pair", "out", "net", "q", "entry"], dtype=float)
    print(table.to_string(index=False))
    skip = set(trial["登记"].get("让开", "").split())
    table = table[~table.pair.astype(str).str.split("/").str[0].isin(skip)]
    count, net = len(table), float(table.net.sum())
    if trial["题号"] in PAST and PAST[trial["题号"]] == trial["登记"].get("策略提交"):
        p = chance(table.out, (table.net / table.q / table.entry).to_numpy(), parts)
    else:
        p = market_chance(home, table, parts, spec, trial["配置"]["max_open_trades"], skip)
    print(f"独验 {trial['题号']} 重算：{count} 笔，不利价净额 {net:.8f}，p 值 {p:.8f}")
    stop(not (wrong := list(compare(trial, count, net, p))), "\n".join([*wrong, "登记和重算对不上，真钱会跟着错的数走。请照登记的提交、配置和区间重算，改正这次新加的登记；数据或口径不同的写明再改。"]))
    print("和登记一致")


if __name__ == "__main__":
    what, *rest = sys.argv[1:]
    if what == "初验":
        raise SystemExit("初验已停，不取数、不计分。")
    elif what == "题":
        print(json.dumps(fresh(json.loads(Path(rest[0]).read_bytes()), json.loads(Path(LEDGER).read_bytes())), ensure_ascii=False))
    elif what == "备":
        prepare(rest[0], Path(rest[1]).resolve())
    else:
        dict(取=fetch, 粗=lambda home: run(home, True), 分=minutes, 跑=run, 判=judge)[what](Path(rest[0]).resolve())
