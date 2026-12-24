"""原生缺口：Freqtrade 不会拿币安公开归档重跑登记过的独立检验，再和台账对数。这里在 GitHub 上重算笔数、不利价净额和 p 值，有一样对不上就红。
防登记的数写错或写大，没赢过运气的策略拿到真钱。
  recheck.py 题 旧台账          列出“独验”里新增或改动的题号，一行 JSON
  recheck.py 备 题号 目录       从“策略提交”取策略和回测配置。只读 Git，不执行
  recheck.py 取 目录            下载检验区间的币安归档，核校验和，写成 Freqtrade 的行情文件。只有这一步联网
  recheck.py 跑 目录            原生回测，每段一个进程。只有这一步执行策略，要断网
  recheck.py 判 目录            adverse.py 复算，和登记比，对不上退出 1
登记里另有两格可以不写：“回测配置”是策略提交里的配置路径，默认生产配置，名单、槽位和每笔金额照它；“最小名义”按合约写，如 {"ETH/USDT:USDT": 20}，默认 5。
每段只给这一段的行情，预热在段内，登记时也要这样算。归档里没有合约规格：价格步长按月从行情认，和原生回测同一个函数；数量步长取这一段成交量的最大公约数。"""
import concurrent.futures as cf, io, json, re, subprocess, sys
from pathlib import Path
from statistics import NormalDist

ROOT = Path(__file__).resolve().parents[1]  # 只用主线这份旁边的 screen.py 和 adverse.py，不用 PR 里的
LEDGER, CONFIG = "ops/research/登记.json", "user_data/config-production.public.json"
SEALED, BP, NOTIONAL = ("2022-09-01", "2023-01-01"), 5, 5
# 一台机器放得下的量：币数 × 月数。一个合约一个月约 2.5 MB，回测时内存约 10 MB。
MOST = 600


def stop(ok, message):
    if not ok:
        raise SystemExit(message)


def spans(row):
    return [row["检验区间"]] if isinstance(row["检验区间"][0], str) else row["检验区间"]


def fresh(old, new):
    return [key for key, value in new["独验"].items() if key not in old["独验"] or old["独验"][key] != value]


def git(*args):
    return subprocess.check_output(["git", *args])


def prepare(key, home):
    """策略和配置都取登记的那个提交，不取 PR 现在的样子。"""
    book = json.loads(Path(LEDGER).read_bytes())
    row = book.get("独验登记", {}).get(key)
    stop(row, f"独验 {key} 没有独验登记，没有数可对。请在“独验登记”的同一题号下补齐。")
    for a, b in spans(row):
        stop(not (a < SEALED[1] and SEALED[0] < b), f"独验 {key} 的 {a} 至 {b} 碰到封存段，不下载。请换一段。")
    commit = row["策略提交"]
    stop(re.fullmatch("[0-9a-f]{40}", commit), f"独验 {key} 的策略提交不是 40 位提交号。")
    if subprocess.run(["git", "cat-file", "-e", commit + "^{commit}"], stderr=subprocess.DEVNULL).returncode:
        stop(not subprocess.run(["git", "fetch", "-q", "--no-tags", "origin", commit]).returncode,
             f"独验 {key} 的策略提交 {commit} 不在 GitHub 上，别人重算不了。请先把那个提交推上去。")
    files = git("ls-tree", "-r", "-z", "--name-only", commit).decode().split("\0")
    found = [f for f in files if f == row["策略文件"]] or [f for f in files if Path(f).name == row["策略文件"]]
    stop(len(found) == 1, f"独验 {key} 的策略文件 {row['策略文件']} 在提交 {commit} 里有 {len(found)} 个，要正好一个。请写全路径。")
    source, config = git("show", f"{commit}:{found[0]}"), json.loads(git("show", f"{commit}:{row.get('回测配置', CONFIG)}"))
    stop(b".feather" not in source, f"独验 {key} 的策略自己读新料文件，这里还没有接持仓、现货和盘口归档，重算不了。要先给 recheck.py 接上那类料。")
    (home / "in").mkdir(parents=True)
    for name in ("data", "res"):
        (home / name).mkdir()
    (home / "in" / Path(found[0]).name).write_bytes(source)
    (home / "in/trial.json").write_text(json.dumps(dict(题号=key, 判过=book["独验"].get(key, [None])[-1] is True, 登记=row, 策略=Path(found[0]).stem, 配置=config), ensure_ascii=False))


def candles(s, home, kind, coin, frame, a, b):
    """一个合约一种行情的一段。先月包，缺的整天再用日包补。包里超出这一段的行不写出去。"""
    import pandas as pd
    hour, days = (frame + "/") * (kind != "fundingRate"), pd.date_range(a, b, inclusive="left")
    months = {f"{t:%Y-%m}" for t in days}
    keys = [k for k in s.ls(f"data/futures/um/monthly/{kind}/{coin}/{hour}", "Key") if k.endswith(".zip") and k[-11:-4] in months]
    if not hour:
        stop(not (lack := months - {k[-11:-4] for k in keys}), f"{coin} 的资金费归档缺 {'、'.join(sorted(lack))}。月包次月初才出，也没有日包。等出了重跑这一项，或把检验区间登记到上月底。")
    rows = [s.pack(home, k) for k in keys]
    have = set().union(*(pd.to_datetime(t[0], unit="ms").dt.strftime("%Y-%m-%d") for t in rows))
    if hour and (lost := {f"{t:%Y-%m-%d}" for t in days} - have):
        rows += [s.pack(home, k) for k in s.ls(f"data/futures/um/daily/{kind}/{coin}/{hour}", "Key") if k.endswith(".zip") and k[-14:-4] in lost]
    stop(rows, f"{coin} 的 {kind} 在 {a} 至 {b} 没有归档。请核对名单和检验区间。")
    table = pd.concat(rows)
    table["date"] = pd.to_datetime(table[0], unit="ms", utc=True).dt.floor(frame.replace("m", "min")).astype("datetime64[ms, UTC]")
    table = table[(table.date >= a) & (table.date < b)].drop_duplicates("date", keep="last").sort_values("date")
    return table.reset_index(drop=True)


def fetch(home):
    trial = json.loads((home / "in/trial.json").read_bytes())
    sys.path.insert(0, str(ROOT / "ops/research"))
    import numpy as np, pandas as pd, screen as s
    from freqtrade.data.btanalysis import get_tick_size_over_time
    pairs, row = trial["配置"]["exchange"]["pair_whitelist"], trial["登记"]
    size = len(pairs) * sum(len(pd.period_range(a, pd.Timestamp(b) - pd.Timedelta("1ns"), freq="M")) for a, b in spans(row))
    stop(size <= MOST, f"{len(pairs)} 个合约共 {size} 个月，超过一台机器的 {MOST}。请给 recheck.yml 分段：一段检验区间一个任务，逐笔表传给最后一个任务合起来判；一段还放不下，先只用小时线回测全名单，再只给开过仓的合约下分钟线。")
    premium = b"premiumIndex" in (home / "in" / f"{trial['策略']}.py").read_bytes()
    kinds = [("klines", "1h", "futures"), ("klines", "1m", "futures"), ("markPriceKlines", "1h", "mark"), ("markPriceKlines", "1m", "mark"),
             ("fundingRate", "1h", "funding_rate"), *[("premiumIndexKlines", "1h", "premiumIndex")] * premium]

    def one(job):
        i, (a, b), pair, (kind, frame, name) = job
        coin = pair.split(":")[0].replace("/", "")
        table = candles(s, home, kind, coin, frame, a, b)
        out = pd.DataFrame({"date": table.date, **{k: table[2 if name == "funding_rate" else j].astype(float) for j, k in enumerate(("open", "high", "low", "close", "volume"), 1)}})
        path = home / "data" / str(i) / "futures" / f"{pair.replace('/', '_').replace(':', '_')}-{frame}-{name}.feather"
        path.parent.mkdir(parents=True, exist_ok=True)
        out.to_feather(path)
        hole = 0 if name == "funding_rate" else int((table.date.iloc[-1] - table.date.iloc[0]) / pd.Timedelta(frame)) + 1 - len(table)
        if hole or name != "funding_rate" and (table.date.iloc[0] > pd.Timestamp(a, tz="UTC") or table.date.iloc[-1] < pd.Timestamp(b, tz="UTC") - pd.Timedelta(frame)):
            print(f"{pair} {name} {frame} 实有 {table.date.iloc[0]} 至 {table.date.iloc[-1]}，中间缺 {hole} 根")
        if (name, frame) == ("futures", "1h"):  # 原生回测按月从小时线认价格步长，这里用同一个函数。全是整数价的月认不出，照原生沿用前一个月
            ticks = get_tick_size_over_time(out)
            ticks = ticks.ffill().fillna(ticks.min()).fillna(1.)
            return str(i), pair, "price", {f"{t:%Y-%m}": v for t, v in ticks.items()}
        if (name, frame) == ("futures", "1m"):
            return str(i), pair, "amount", float(np.gcd.reduce(np.rint(table[5].to_numpy(float) * 1e6).astype("int64")) / 1e6)
    with cf.ThreadPoolExecutor(8) as pool:
        found = [x for x in pool.map(one, [(i, span, p, k) for i, span in enumerate(spans(row)) for p in pairs for k in kinds]) if x]
    spec = {}
    for i, pair, what, value in found:
        spec.setdefault(i, {}).setdefault(pair, {})[what] = value
    (home / "data/spec.json").write_text(json.dumps(spec))
    packs = [p.stat().st_size for p in (home / "raw").rglob("*.zip")]
    print(f"下载 {len(packs)} 个包，{sum(packs) / 1e6:.1f} MB，校验和都相符。数量步长 {[(i, p, v['amount']) for i, x in spec.items() for p, v in x.items()]}")


def back(job):
    """一段的原生回测。合约规格固定，别的全走原生。"""
    from unittest.mock import patch
    from ccxt.async_support import binance
    from freqtrade.exchange import Binance
    from freqtrade.main import main
    home, i, (a, b), trial = job
    out, floor = home / "res" / str(i), trial["登记"].get("最小名义", {})
    out.mkdir()
    config = {**trial["配置"], "dry_run": True, "pairlists": [{"method": "StaticPairList"}], "strategy": trial["策略"]}
    (out / "config.json").write_text(json.dumps(config))
    market, tiers = [], {}
    for pair, size in json.loads((home / "data/spec.json").read_bytes())[str(i)].items():
        base = pair.split("/")[0]
        market.append(dict(id=base + "USDT", symbol=pair, base=base, quote="USDT", settle="USDT", type="swap", spot=False, swap=True, contract=True, linear=True, active=True, contractSize=1,
                           precision=dict(amount=size["amount"], price=min(size["price"].values())), limits=dict(amount=dict(min=size["amount"], max=None), cost=dict(min=floor.get(pair, NOTIONAL), max=None)), info={}))
        tiers[pair] = [dict(tier=1, minNotional=0, maxNotional=1e12, maintenanceMarginRate=.02, maxLeverage=20, info=dict(cum="0"))]
    with patch.object(binance, "fetch_markets", return_value=market), patch.object(Binance, "load_leverage_tiers", return_value=tiers):
        try:
            main(["backtesting", "-c", str(out / "config.json"), "--userdir", str(out), "--strategy-path", str(home / "in"), "--datadir", str(home / "data" / str(i)),
                  "--timerange", "-".join(day.replace("-", "") for day in (a, b)),
                  "--timeframe-detail", "1m", "--fee", str(BP / 1e4), "--dry-run-wallet", "1000000", "--cache", "none", "--export", "trades"])
        except SystemExit as e:
            stop(not e.code, f"第 {i + 1} 段 {a} 至 {b} 原生回测退出 {e.code}，看上面的日志。")
    stop(list(out.glob("backtest_results/*.zip")), f"第 {i + 1} 段 {a} 至 {b} 没有导出成交。")


def run(home):
    trial = json.loads((home / "in/trial.json").read_bytes())
    with cf.ProcessPoolExecutor(2) as pool:
        list(pool.map(back, [(home, i, span, trial) for i, span in enumerate(spans(trial["登记"]))]))


def chance(close, ret, parts):
    """单侧 p。检验区间每个 UTC 日一个数，是当天平掉的各笔（净额除以入场成交额）之和，没有平仓记 0，几段接成一列。"""
    import numpy as np, pandas as pd
    day = pd.Series(ret, pd.DatetimeIndex(pd.to_datetime(close, utc=True)).floor("D")).groupby(level=0).sum()
    x = np.concatenate([day.reindex(pd.date_range(a, b, inclusive="left", tz="UTC"), fill_value=0.) for a, b in parts])
    return 1 - NormalDist().cdf(x.mean() / x.std() * len(x) ** .5) if x.std() else 1.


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
    parts, spec, rows = spans(trial["登记"]), json.loads((home / "data/spec.json").read_bytes()), []
    for i in range(len(parts)):
        file, = (home / "res" / str(i) / "backtest_results").glob("*.zip")
        text = subprocess.run([sys.executable, "-B", ROOT / "user_data/adverse.py", file, home / "data" / str(i), trial["策略"],
                               json.dumps({p: v["price"] for p, v in spec[str(i)].items()}), str(BP)], check=True, stdout=subprocess.PIPE, text=True).stdout
        rows += [pd.read_csv(io.StringIO(text))] if text.strip() else []
    table = pd.concat(rows) if rows else pd.DataFrame(columns=["out", "net", "q", "entry"], dtype=float)
    print(table.to_string(index=False))
    count, net, p = len(table), float(table.net.sum()), chance(table.out, (table.net / table.q / table.entry).to_numpy(), parts)
    print(f"独验 {trial['题号']} 重算：{count} 笔，不利价净额 {net:.8f}，p 值 {p:.8f}")
    stop(not (wrong := list(compare(trial, count, net, p))), "\n".join([*wrong, "登记和重算对不上，真钱会跟着错的数走。请照登记的提交、配置和区间重算，改正这次新加的登记；数据或口径不同的写明再改。"]))
    print("和登记一致")


if __name__ == "__main__":
    what, *rest = sys.argv[1:]
    if what == "题":
        print(json.dumps(fresh(json.loads(Path(rest[0]).read_bytes()), json.loads(Path(LEDGER).read_bytes())), ensure_ascii=False))
    elif what == "备":
        prepare(rest[0], Path(rest[1]).resolve())
    else:
        dict(取=fetch, 跑=run, 判=judge)[what](Path(rest[0]).resolve())
