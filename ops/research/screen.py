"""原生缺口：Freqtrade 只逐个验写好的策略，没有批量出题、同搜索量的随机对照和随题数抬高的线。题由旁边的跑满.py 出，这里管行情、信号、撮合、写策略和对账。
一类新料一个文件，叫料文件，写法见 wear。这里不放任何一类的信号，加一类不用改这里。
只读开发段，封存段和独立检验段既不下载也不读取。撮合口径与原生小时线回测一致，用 native 对账。
用法，根目录放仓库外：
  screen.py 根目录 data                        下载行情、核校验和，只跑一次。各类共用，每类自己的东西放 根目录/<类>/
  screen.py 根目录 check 料文件 [信号...]      查这一类的信号有没有用到以后的数据、实盘的历史够不够，不行就退出 1
  screen.py 根目录 native 料文件 段 规格...    把规格写成自包含策略，用原生回测跑第 0、1、2 段并逐笔对账，需要 freqtrade"""
import ast, collections, concurrent.futures as cf, contextlib, functools, hashlib, io, json, os, re, sys, tempfile, time, types, unicodedata, zipfile
import http.client, urllib.error, urllib.parse, urllib.request
from pathlib import Path
os.environ.update(dict.fromkeys(("OPENBLAS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"), "1"))  # 矩阵运算不另开线程，占多少核只由 WORKERS 定
import numpy as np, pandas as pd
try:
    from numba import njit
except ImportError:  # 官方镜像里没有，native 用不到它
    def njit(**_):
        return lambda f: f
DEV = (("2020-01-01", "2022-09-01"), ("2024-04-01", "2024-08-12"), ("2024-08-13", "2024-11-01"))
SITE, RATE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision", "https://fapi.binance.com/fapi/v1/fundingRate"
HOURS = pd.DatetimeIndex(np.concatenate([pd.date_range(a, b, freq="h", inclusive="left") for a, b in DEV]))
MONTHS = sorted({f"{t:%Y-%m}" for t in HOURS[::24]})
SEG = np.searchsorted(HOURS, [pd.Timestamp(a) for a, _ in DEV])
SKIP = re.compile(r"(USDC|BTCDOM|DEFI|FDUSD|TUSD|BUSD|EUR|BLUEBIRD|FOOTBALL)USDT$|_")
FEE, SLIP, STOP, TOP, K, WARM, NEAR = .0005, .0011, .25, 20, 19, 2494, 40  # 每边手续费、每边滑点、硬止损、币池、随机对照份数、实盘启动拿几根小时线（原生在币安上最多给这么多，再多不让启动）、持仓和盘口的日包备到进池前几天
FEED = "ohlcvfpkbiwxsqyzda"  # 行情，一个字母一张 时间×币 的表：开高低收量、资金费、溢价。第八个起是原生行情文件放不下的：k 成交笔数，b 主动买入量，i 持仓额，w、x 多空比，s 现货收盘，q、y、z 标记价收低高，d、a 盘口买卖深度。都考过了，只给新料搭配用
FILES = {"料": "kb", "持仓": "iwx", "现货": "s", "标记": "qyz", "深度": "da"}  # 实盘取来的放哪个名字下，和策略模板里的取数函数一一对着。新料放在自己的类名下
KIND, KEYS, TEXT = "", "", ""  # 接着哪一类料、它的字、料文件原文。由 wear 换
WORKERS = max(1, int(min(os.cpu_count() * .7, os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") * .7 / 1.5e9)))  # 留三成的核和内存，每个进程按 1.5 GB 算


PIPES = 40  # 下归档同时开几条线，recheck.py 也用它
# 币池只收普通永续。下面是股票、黄金、原油这类合约，2026-12-25 从币安 exchangeInfo 读的，contractType 不是 PERPETUAL 的 USDT 合约都在。归档里没有合约类型，研究、独立检验重算和策略的回测都认这一份，实盘直接看交易所给的类型。
# 名单里没有的旧合约按普通永续算。归档里今年新上、又已下架查不到的，读的那天一个也没有。头一个这类合约 2025-12-11 上线，名单从那天起算：MDT、NU、ANT 以前是加密币，后来同名换成股票，以前那段照收。
SINCE, STOCKS = "2025-12-11", """
    AAOI AAPL ABBV ACN ADBE AGPU AKAM ALAB AMAT AMC AMD AMDL AMGN AMZN ANDD ANET ANT ANTHROPIC ANUU APLD APP ARM ARTY ASE ASML ASTS AVGO AXTI BABA BAC BBX
    BE BITO BMNR BNC BOT BRKB BSP BWET BX BYD BZ CAT CBRS CCJ CEG CIEN CL COHR COIN COPPER COST CRCL CRDO CRM CRML CRWD CRWV CSCO CSOPSAMSUNG2L
    CSOPSKHYNIX2L CVNA CXMT CYPH DAMD DDOG DELL DIS DJT DKNG DRAM EBAY EIDO EQT ETN EWJ EWT EWY EWZ EWZS FLEX FLNC FOXCONN FRHC FTNT FWDI GDX GEV GIGADEV
    GLW GME GOOGL GPRO GS GTLB HANMI HD HIMS HK0625 HK0700 HK0992 HK1810 HK1888 HOOD HPE HUT HYUNDAI IBIT IBKR IBM IGV INTC INTW IONQ IREN IVV IWM JD JNJ
    JPM KLAC KO KODEX200 KORU KSTR KUAISHOU LGELECTRONICS LITE LLY LRCX LYTE MARA MCD MDB MDT MEDIATEK MEITUAN MELI META MINIMAX MOONSHOT MP MRK MRNA MRVL
    MSFT MSTR MSTU MU MUU MVLL NATGAS NAVER NBIS NET NFLX NIO NKE NOK NOW NU NVD NVDA NVDL NVO OKLO ONDS OPENAI ORCL OURA OXY PANW PATH PAYP PDD PENG PFE
    PLTR POPMART PYPL QCOM QNTX QQQ RAM RBLX RDDT RDW RIVN RKLB RUM SAMSUNG SAMSUNGEM SECZ SHAZ SHOP SKDD SKHY SKHYNIX SKUU SMCI SMH SMR SNDK SNOW SNPS
    SNXX SOFI SONY SOXL SOXS SOXX SPCX SPY SQQQ STM STRC STXX TBT TEAM TEM TENCENT TER TMF TQQQ TSLA TSLL TSM TSMC TTWO TWST TXN TZA UBER UNH UNITREE URNM
    USAR USDBRL USDEX UVXY V VKTX VRT VST WDC WEN WMT XAG XAU XBI XIAOMI XLE XOM XPD XPT ZCSH ZHIPU ZHONGJI ZM ZS
""".split()


def get(url):
    for wait in (1, 2, 4, 8, 16, 0):
        try:
            return urllib.request.urlopen(url, timeout=60).read()
        except (OSError, http.client.HTTPException) as e:  # 传到一半断掉是后一种，也重试
            if not wait or getattr(e, "code", 0) in (403, 404, 418, 429):  # 没有这个包，或对方说不行，就停；接着敲会封掉这个出口
                raise
            time.sleep(wait)


def ls(prefix, tag):
    out, mark = [], ""
    while mark is not None:
        page = get(f"{SITE}?delimiter=/&prefix={urllib.parse.quote(prefix)}&marker={urllib.parse.quote(mark)}").decode()
        out += re.findall(f"<{tag}>([^<]+)</", page)
        found = re.search("<NextMarker>([^<]+)</NextMarker>", page)
        mark = found and found[1]
    return out


def toll(root):
    """每边成本取手续费加滑点和末档中较高的基点数，防旧档低估成本。换不换由 shelter 定。"""
    steps = [float(x.split(",")[-1]) for book in root.glob("换档.csv") for x in book.read_text().split()]
    return max((FEE + SLIP) * 1e4, steps[-1] if steps else 0.)


def pack(root, key):
    """下一个包，核对校验和，读成表。下过的不再下。"""
    path = root / "raw" / re.split("monthly/|daily/", key)[1]
    if not path.exists():
        body, want = get(f"{SITE}/{urllib.parse.quote(key)}"), get(f"{SITE}/{urllib.parse.quote(key)}.CHECKSUM")
        if hashlib.sha256(body).hexdigest() != want.decode().split()[0]:
            raise ValueError("校验和不符 " + key)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_suffix(".part").write_bytes(body)
        path.with_suffix(".part").replace(path)
    text = zipfile.ZipFile(path).read(path.stem + ".csv")
    return pd.read_csv(io.BytesIO(text), header=None, skiprows=int(text[:1].isalpha()))


def fetch(job):
    """一个币一种数据的开发段，按小时排好。月包里整天缺的用日包补，也只补开发段。资金费没有日包，缺的由 settle 补。"""
    root, kind, coin = job
    hour = "1h/" * (kind != "fundingRate")
    rows = [pack(root, k) for k in ls(f"data/futures/um/monthly/{kind}/{coin}/{hour}", "Key") if k.endswith(".zip") and k[-11:-4] in MONTHS]
    if not rows:
        return coin, None
    day = pd.DatetimeIndex(pd.to_datetime(pd.concat(rows)[0], unit="ms")).floor("D")
    lost = {f"{t:%Y-%m-%d}" for t in HOURS[::24].difference(day) if day.min() < t < day.max()} if hour else ()
    rows += [pack(root, k) for k in (ls(f"data/futures/um/daily/{kind}/{coin}/{hour}", "Key") if lost else ()) if k.endswith(".zip") and k[-14:-4] in lost]
    table = pd.concat(rows)
    table.index = pd.to_datetime(table[0], unit="ms").dt.floor("h")
    return coin, table[~table.index.duplicated(keep="last")].reindex(HOURS)


def settle(fee, volume):
    """补一段开发段里月包没有的资金费，按币按月向币安公开接口取。原生 download-data 取的也是它，但不认结束日，会把开发段以后的一起存下来，所以不调原生。
    合约还在交易时，0、8、16 点必有一次交收，一、二、四小时交收的币也一样，缺了才去取。只填空着的，月包有的不动，不会重复计。
    下架以后接口照样给数，那时没人有仓，不填。取完还缺就报错，不当零，矩阵也不写；重跑 data 会接着取，下过的包不重下。"""
    traded = volume.where(volume > 0)
    begun, alive = traded.ffill().notna().shift(1, fill_value=False), traded.bfill().notna().shift(1, fill_value=True)  # 交收前一小时：已经有过成交，后面还有成交
    owed = lambda: (begun & alive & fee.isna())[fee.index.hour % 8 == 0]
    for _, gap in owed().resample("MS"):
        for coin in gap.columns[gap.any()]:
            start, end = (int(t.timestamp() * 1000) for t in (gap.index[0], gap.index[-1] + pd.Timedelta("8h")))  # 这个月落在本段里的头和尾，不出开发段
            time.sleep(1)  # 连着问会被币安拒，本机录强平也走这个出口
            rows = json.loads(get(f"{RATE}?symbol={coin}&startTime={start}&endTime={end - 1}&limit=1000"))
            paid = pd.Series({pd.Timestamp(x["fundingTime"], unit="ms").floor("h"): float(x["fundingRate"]) for x in rows}, dtype=float)
            fee[coin] = fee[coin].fillna(paid.reindex(fee.index).where(alive[coin]))
    if (left := owed()).any(axis=None):
        raise ValueError("资金费没取到，不能当零：" + "，".join(f"{c} {left.index[left[c]][0]} 起缺 {left[c].sum()} 次" for c in left.columns[left.any()]))
    return fee


def wanted(rank, first, days=NEAR):
    """日包太多，只下往后 days 天内进过币池的那些天。返回 (币, 日期)。"""
    day = rank[::24] <= TOP
    part = np.searchsorted(SEG, np.arange(0, len(HOURS), 24), "right")
    soon = pd.concat([day[part == i][::-1].rolling(days, min_periods=1).max()[::-1] for i in (1, 2, 3)]) > 0
    return [(c, d) for c in soon for d in soon.index[soon[c]] if d >= pd.Timestamp(first)]


def daily(job):
    """一个币一天的 metrics 或 bookDepth，压成 24 行。那天没有包返回 None。"""
    root, kind, coin, day = job
    if (root / "备料.csv").exists() and not (root / f"raw/{kind}/{coin}/{coin}-{kind}-{day:%Y-%m-%d}.zip").exists():
        return coin, day, None
    try:
        t = pack(root, f"data/futures/um/daily/{kind}/{coin}/{coin}-{kind}-{day:%Y-%m-%d}.zip")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return coin, day, None
        raise
    hours = pd.date_range(day, periods=24, freq="h")
    if kind == "metrics":  # 列：时间 币 持仓量 持仓额 大户账户比 大户持仓比 全体账户比 主动买卖比。只取整点那条，和接口 period=1h 同一刻；2024 年的包行序是乱的
        t.index = pd.to_datetime(t[0])
        return coin, day, t[~t.index.duplicated(keep="last")][[3, 5, 6]].apply(pd.to_numeric, errors="coerce").reindex(hours).values
    t = t[t[1].abs() == 1]  # 列：时间 百分比 数量 金额。取 1% 以内买卖两边金额的小时均值
    w = t.groupby([t[0].str[:13], 1])[3].mean().unstack().reindex(columns=[-1, 1])
    w.index = pd.to_datetime(w.index + ":00")
    return coin, day, w.reindex(hours).values


def fill(root, kind, keys, first, rank):
    """keys 是要写进 grid 的字母：metrics 对应 iwx，从 2020-09-01 起；bookDepth 对应 da，从 2023-01-01 起。断一两小时沿用，不超过三小时。"""
    out = {k: pd.DataFrame(np.nan, HOURS, rank.columns) for k in keys}
    with cf.ThreadPoolExecutor(PIPES) as pool:
        days = wanted(rank, first)
        if not (root / "备料.csv").exists():
            def listed(coin):
                return coin, {k[-14:-4] for k in ls(f"data/futures/um/daily/{kind}/{coin}/", "Key") if k.endswith(".zip")}
            exists = dict(pool.map(listed, sorted({c for c,_ in days})))
            days = [(c,d) for c,d in days if d.strftime("%Y-%m-%d") in exists[c]]
        for coin, day, v in pool.map(daily, [(root, kind, c, d) for c, d in days]):
            if v is not None:
                for k, x in zip(keys, v.T):
                    out[k].loc[day:day + pd.Timedelta("23h"), coin] = x
    if kind == "bookDepth":
        out = {k: pd.concat([v.iloc[a:b].shift(72) for a,b in blocks(len(HOURS))]) for k,v in out.items()}
    return out


def spot(job):
    root, coin = job
    for symbol, multiple in aliases(coin):
        files = sorted((root / "现货/raw/klines" / symbol / "1h").glob("*.zip"))
        keys = [f"data/spot/monthly/klines/{symbol}/1h/{p.name}" for p in files if p.name[-11:-4] in MONTHS]
        if not (root / "备料.csv").exists():
            keys = [k for k in ls(f"data/spot/monthly/klines/{symbol}/1h/", "Key") if k.endswith(".zip") and k[-11:-4] in MONTHS]
        if keys:
            t = pd.concat([pack(root / "现货", k)[[0, 4]] for k in keys])
            t.index = pd.to_datetime(t[0].where(t[0] < 10**14, t[0] // 1000), unit="ms").dt.floor("h")
            return coin, t[~t.index.duplicated(keep="last")].reindex(HOURS)[4] * multiple
    return coin, None


def build(root):
    """拼成 时间×币 的矩阵。缺的小时按原生做法用前收补平、成交量记零，资金费不许缺。"""
    coins = [p.split("/")[-2] for p in ls("data/futures/um/monthly/klines/", "Prefix")]
    coins = [c for c in coins if c.isascii() and c.endswith("USDT") and not SKIP.search(c)]
    with cf.ThreadPoolExecutor(PIPES) as pool:
        bars = {c: t for c, t in pool.map(fetch, [(root, "klines", c) for c in coins]) if t is not None}
        turn = pd.DataFrame({c: t[4] * t[5] for c, t in bars.items()})
        rank = pd.concat([ranks(turn[a:b]) for a, b in blocks(len(HOURS))])
        coins = sorted(rank.columns[(rank <= TOP).any()])
        fund = dict(pool.map(fetch, [(root, "fundingRate", c) for c in coins]))
        prem = dict(pool.map(fetch, [(root, "premiumIndexKlines", c) for c in coins]))
        mark = dict(pool.map(fetch, [(root, "markPriceKlines", c) for c in coins]))
        cash = dict(pool.map(spot, [(root,c) for c in coins]))
    grid = {k: pd.DataFrame({c: bars[c][i] for c in coins}, dtype=float) for i, k in enumerate("ohlcv", 1)}
    grid["f"] = pd.DataFrame({c: t[2] for c, t in fund.items() if t is not None}, HOURS, coins, dtype=float)
    grid["p"] = pd.DataFrame({c: prem[c][4] for c in coins}, dtype=float)
    grid |= {k: pd.DataFrame({c: bars[c][i] for c in coins}, dtype=float) for k, i in (("k", 8), ("b", 9))}
    grid["s"] = pd.DataFrame({c:v for c,v in cash.items() if v is not None}, HOURS, coins, dtype=float)
    for k, i in zip(("mark_open", "q", "y", "z"), (1, 4, 3, 2)):
        grid[k] = pd.DataFrame({c:t[i] for c,t in mark.items() if t is not None}, HOURS, coins, dtype=float)
    grid.update(fill(root, "metrics", "iwx", "2020-09-01", rank[coins]))
    grid.update(fill(root, "bookDepth", "da", "2023-01-01", rank[coins]))
    for a, b in blocks(len(HOURS)):
        last = grid["c"][a:b].bfill().notna()
        close = grid["c"][a:b].ffill().where(last)
        for k in "ohlc":
            grid[k].iloc[a:b] = grid[k][a:b].fillna(close)
        for k in "vkb":
            grid[k].iloc[a:b] = grid[k][a:b].fillna(0).where(close.notna())
        grid["f"].iloc[a:b] = settle(grid["f"][a:b].copy(), grid["v"][a:b])
    store(root, dict(grid, coins=coins, rank=rank[coins]))


def store(root, grid):
    with tempfile.TemporaryDirectory(prefix="重拼-", dir=root) as new:  # 和 prepare 一样整份换上，重拼途中别的进程读到的还是旧的整份
        np.savez(Path(new, "panel.npz"), **grid)
        Path(new, "panel.npz").replace(root / "panel.npz")


def ask(url, **params):
    """给取数函数用的：问一个网址，返回原文。没有这个文件是 None，别的问不到就报错。"""
    try:
        return get(url + ("?" + urllib.parse.urlencode(params) if params else ""))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def tables(hours, coins, folder):
    """这一类料的一段，每个字一张 时间×币 的表。研究和独立检验重算都走这里。小时错一格就是偷看；basis 把不大于零的当没有。"""
    got, out = OWN.取数(hours, list(coins), ask, folder), {}
    if set(got) != set(KEYS):
        raise ValueError(f"{KIND} 取回来的是 {''.join(got)}，该是 {KEYS}")
    for k, x in got.items():
        if not x.index.as_unit("ns").equals(hours.as_unit("ns")) or (x <= 0).any(axis=None):
            raise ValueError(f"{KIND} 的 {k} 小时对不上，或有不大于零的数")
        out[k] = (pd.DataFrame(dict.fromkeys(coins, x)) if x.ndim == 1 else x.reindex(columns=coins)).astype(float).set_axis(hours)
    return out


def gather(root):
    """取这一类的料，存成 根目录/<类>/料.npz，行情一个数不动。取数函数、原料文件夹和币没变就不再取。开发段三段分开取，段和段不连。"""
    folder, coins = root / KIND / "料", np.load(root / "panel.npz")["coins"]
    folder.mkdir(parents=True, exist_ok=True)
    def sign():
        files = sorted((str(p.relative_to(folder)), p.stat().st_size, p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file() and p.name[0] != ".")
        return hashlib.sha256(repr((KEYS, code(["取数"]), files, coins.tolist())).encode()).hexdigest()
    book = root / KIND / "料.npz"
    if book.exists() and str(np.load(book)["sign"]) == sign():
        return
    parts = [tables(HOURS[a:b], coins, folder) for a, b in blocks(len(HOURS))]
    whole = {k: np.concatenate([x[k].values for x in parts]) for k in KEYS}
    if bare := [k for k, x in whole.items() if np.isnan(x).all()]:  # 只空一段不算，有的料开始得晚
        raise ValueError(f"{KIND} 的 {'、'.join(bare)} 整张是空的，没取到")
    np.savez(root / KIND / "料.新.npz", sign=sign(), **whole)
    (root / KIND / "料.新.npz").replace(book)


def panel(root):
    """行情和这一类的料，合在一起按字读。料排前面：旧行情表里还留着以前各类的字，重了要认这一类自己的。"""
    return collections.ChainMap(*(np.load(p) for p in (root / KIND / "料.npz", root / "panel.npz") if p.exists()))


def blocks(n):
    return list(zip(SEG, [*SEG[1:], n]))


def ranks(turn):
    """每天按此前三十天成交额排名，当天内不变。缺的小时按原生做法记零。股票、黄金、原油合约没有名次，不占别人的。"""
    turn = turn.fillna(0).where(turn.ffill().notna() & turn.bfill().notna())
    turn.loc[turn.index >= SINCE, [c for c in turn if c.split("/")[0].removesuffix("USDT") in STOCKS]] = np.nan  # 列名是 BTCUSDT，重算那边是 BTC/USDT:USDT
    day = turn.index.floor("D")
    total = turn.groupby(day).sum(min_count=1).rolling(30, min_periods=1).sum().shift(1)
    return total.where(turn.groupby(day).count() > 0).rank(axis=1, ascending=False).reindex(day).set_axis(turn.index)


# 信号区开始：native 会把这一段和用到的那一行原样抄进策略文件，两边算的是同一份代码
def roll(x, n):
    return x.rolling(n, min_periods=n)


def aliases(coin):
    return [(coin, 1)] + [(coin.removeprefix(str(k)), k) for k in (1000000, 1000) if coin.startswith(str(k))]


def recent_gap(x, pool):
    return (pool & x.isna() & x.notna().shift().rolling(72, min_periods=1).max().eq(1)).any(axis=1).values


def basis(g, rank):
    g = g.copy()
    day = rank.index.floor("D")
    for k in g.keys() - set("ohlcvfpkb"):
        v = g[k].where(g[k] > 0)
        if k == "s":
            v = v.where((v / g["c"] - 1).abs() <= .2)
        # 只看此前完整的在池日。首次有料前和全市场缺失日不进分母，后来缺失不能抹去早先信号。
        has = v.notna().groupby(day).any()
        want = has.cummax() & (rank <= 20).groupby(day).first()
        missing = (~has).where(want).where(has.any(axis=1), axis=0).rolling(30,min_periods=1).mean().shift()
        g[k] = (v.ffill(limit=3) if k in "iwxda" else v).mask(missing.ge(.2).reindex(day).set_axis(rank.index))
    p = types.SimpleNamespace(**g, r=np.log(g["c"]).diff(), rank=rank.clip(upper=21), pool=rank <= 20, hour=g["c"].index.hour)
    p.m = p.r.where(p.pool).mean(axis=1)
    p.t = p.v * p.c
    p.wide = p.h - p.l
    return p


def single(x):
    """全场共用一个数的表，每列都一样，取一列。"""
    return x.iloc[:, 0]


def std(p, n):
    return roll(p.r, n).std()


def drift(p, x, n):
    return roll(x, n).sum() / std(p, n) / n ** .5


def standard(x, level, pool):
    """同一时刻币间名次（-0.5 到 0.5），和按全池近四周幅度归一的强度。水平类信号先减自己近四周均值。"""
    x = x.replace([np.inf, -np.inf], np.nan)
    inside = x.where(pool)
    count = inside.count(axis=1)
    even = inside.div(((inside ** 2).mean(axis=1) ** .5).clip(lower=1e-12), axis=0).round(4)  # 差不到万分之一算并列，累加的零头不当名次
    rank = ((even.rank(axis=1) - .5).div(count, axis=0) - .5).where(count >= 8)
    move = x - x.rolling(672, min_periods=336).mean() if level else x
    size = (move.where(pool) ** 2).mean(axis=1).rolling(672, min_periods=168).mean() ** .5
    return move.div(size, axis=0), rank


def flat(p, x):
    return pd.DataFrame({c: x for c in p.r})


# 名称: (类别, 是否水平类, 算法)。n 是回看小时数。这里只留「动量」，给「价背离」用，别的都在料文件里。
SIG = {
    "动量": ("趋势", 0, lambda p, n: drift(p, p.r, n)),
}


def signal(enter, flip, z, r, mom, rank, low, high, side):
    """进场方向 -1/0/1 和带方向的强度，形状 币×决策时刻。flip 为 -1 就是反着做。只有当天在池里的币能进。策略文件里也抄这一段。"""
    def whole_mean(x):
        got = (rank <= 20) & ~np.isnan(x)
        count = got.sum(0)
        return np.broadcast_to(np.where(count >= 8, np.where(got, x, 0).sum(0) / np.maximum(count, 1), np.nan), x.shape)
    x = r if enter == 0 else whole_mean(z) if enter == 5 else z
    size, was = abs(x), np.c_[np.full(len(z), np.nan), z[:, :-1]] if enter in (2, 3) else 0
    go = size > {0: .25, 5: .5}.get(enter, 1) if enter != 3 else (abs(was) > 1.5) & (size <= 1.5) & (was * x > 0)
    if enter == 2:
        go &= abs(was) <= 1
    if enter == 4:
        go &= mom * x < 0
    s = (x * flip).astype(np.float32, order="C")
    go &= (low <= rank) & (rank <= high) & (side * s >= 0)
    return (go * np.where(s > 0, 1, -1)).astype(np.int8), s


# 信号区结束
ENTER = ("截面", "时序", "穿越", "回落", "价背离", "全场")
LEAVE = ("定时", "信号消失", "反向信号", "追踪回撤", "止盈止损")
AXES = {"回看": (24, 72, 168, 336, 672), "持有": (8, 24, 72, 168, 336), "币": ("全部", "前五", "六到二十"), "方向": ("双向", "只多", "只空")}
NAMES, STEP = list(SIG), 8  # 每 8 小时在 0、8、16 点那根收盘后决策，下一根开盘进出，避开资金费整点


def feature(job):
    """一段、一个回看长度的全部信号，写进共享矩阵。"""
    root, new, part, back, kind, text = job
    if text != TEXT:  # 另起的进程，照主进程手上那份接料，不重读文件
        wear(kind, text)
    a, b = blocks(len(HOURS))[part]
    grid = panel(root)
    frame = lambda k: pd.DataFrame(grid[k][a:b], HOURS[a:b], grid["coins"])
    p = basis({k: frame(k) for k in FEED + KEYS if k in grid}, frame("rank"))
    out = np.load(new / "signal.npy", mmap_mode="r+")
    with np.errstate(all="ignore"):
        for i, (_, level, make) in enumerate(SIG.values()):
            for j, x in enumerate(standard(make(p, AXES["回看"][back]), level, p.pool)):
                out[i, back, j, :, a // STEP:b // STEP] = x.values[::STEP].T
    if not back:
        np.load(new / "分格.npy", mmap_mode="r+")[:, a // STEP:b // STEP] = cells(p)[::STEP].T


def cells(p):
    """行情分八格，每个币每小时归一格，只用当时已有的数据。先判急的再判缓的：0 暴涨前，1 暴涨中，2 暴跌，3 横盘，4 慢涨阴跌，5 插针，6 轮动，7 换挡。"""
    push = lambda n: roll(p.r, n).sum() / std(p, 336) / n ** .5
    day, week, three = push(24), push(168), push(72).where(p.pool)
    wick = np.maximum(np.minimum(p.o, p.c) - p.l, p.h - np.maximum(p.o, p.c)) / roll(p.wide, 168).mean().shift(1)
    turn = (three.std(axis=1) > 1.2 * three.std(axis=1).rolling(672, min_periods=168).median()) & (three.mean(axis=1).abs() < .75)
    swap = (np.sign(day) != np.sign(week)) & (day.abs() > 1) & (week.abs() > 1) | (std(p, 24) > 1.5 * std(p, 168))
    return np.select([wick.where(wick > 1.5).ffill(limit=7) > 3, (day < -2).rolling(24, min_periods=1).max() > 0, day > 2, swap, std(p, 48) / std(p, 672) < .6,
                      flat(p, turn), week.abs() > .75], [5, 2, 1, 7, 0, 6, 4], 3)


def stamp(root):
    """信号矩阵是用哪版公式、哪份数据算的。改了公式或数据就要重算。"""
    files = [p.read_bytes() for p in (root / "panel.npz", root / KIND / "料.npz") if p.exists()]
    return hashlib.sha256(b"".join([repr(code(list(SIG))).encode(), *files])).hexdigest()


def prepare(root):
    """在临时目录里算完，再整份换上，签名最后换。重建途中别的进程读到的还是旧的整份，不会把没算到的零当成没信号、记成考过。"""
    sign = stamp(root)
    with tempfile.TemporaryDirectory(prefix="重算-", dir=root / KIND) as new:
        press(root, Path(new))
        Path(new, "signal.txt").write_text(sign)
        for part in ("price.npz", "分格.npy", "signal.npy", "signal.txt"):
            Path(new, part).replace(root / KIND / part)


def press(root, new):
    """把小时线压成决策格上的开盘、极值和资金费，止损那一格再回到小时线找触发的那根。"""
    grid = panel(root)
    n, c = grid["c"].shape
    np.lib.format.open_memmap(new / "signal.npy", "w+", np.float32, (len(SIG), len(AXES["回看"]), 2, c, n // STEP))
    np.lib.format.open_memmap(new / "分格.npy", "w+", int, (c, n // STEP))
    with cf.ProcessPoolExecutor(WORKERS) as pool:
        list(pool.map(feature, [(root, new, s, b, KIND, TEXT) for s in range(len(SEG)) for b in range(len(AXES["回看"]))]))
    o, h, l, f = (grid[k].T.copy() for k in "ohlf")
    # 有交收按同钟标记价，不拿合约成交价顶替。旧格式不参与新打分。
    if "mark_open" in grid:
        mark = grid["mark_open"].T
        due = np.isfinite(f) & (f != 0) & np.isfinite(o)
        if np.any(due & ~(np.isfinite(mark) & (mark > 0))):
            raise ValueError("有资金费但没有对应标记开盘价，核对日包")
        f = np.cumsum(np.where(due, f * mark, 0), axis=1)
    else:
        f = np.full_like(o, np.nan)  # 旧表只允许复现信号，不能把未知费用当零
    ret = pd.concat([np.log(pd.DataFrame(grid["c"][a:b])).diff().rolling(336, min_periods=168).std() for a, b in blocks(n)])
    first, tick = np.isin(np.arange(n // STEP), SEG // STEP), np.full((c, n), 1e-9)
    for month in np.unique(HOURS.to_period("M").astype(str)):  # 原生按当月价格的小数位数取整止损价
        rows = HOURS.strftime("%Y-%m") == month
        bars = np.nan_to_num(np.concatenate([x[:, rows] for x in (o, h, l, grid["c"].T)], axis=1))
        for digit in range(9, -1, -1):
            near = abs(bars * 10 ** digit - np.rint(bars * 10 ** digit)).max(1) < 1e-4
            tick[np.ix_(near, rows)] = 10. ** -digit
    # 同原生策略，只停依赖缺报字段的入场。各开发段单独回看，不能跨断档。
    lack = np.zeros((len(SIG), n // STEP), bool)
    pool = (grid["rank"] <= TOP) & np.isfinite(grid["v"])
    for k in FEED[7:] + KEYS:
        if k in grid:
            x = pd.DataFrame(grid[k])
            gap = np.concatenate([recent_gap(x.iloc[a:b], pool[a:b])[::STEP] for a, b in blocks(n)])
            for i, name in enumerate(SIG):
                if k in letters([name]):
                    lack[i] |= gap
    np.savez(new / "price.npz", lack=lack, o=o, h=h, l=l, f=f, vol=ret.values[::STEP].T, tick=tick[:, ::STEP], rank=np.nan_to_num(grid["rank"][::STEP].T, nan=99),
             low=block(l, np.minimum), high=block(h, np.maximum), first=first)


def check(root, names):
    """新信号能不能照搬到实盘。实盘那一刻只有最近 WARM 根，拿这一截重算，最后一根要和整段算的一样；用到以后的数据、要更长的历史，都会对不上。"""
    grid, bad = panel(root), False
    grid = {k: grid[k] for k in (*FEED, *KEYS, "coins", "rank")}
    def cut(start, end, live=False):
        frame = lambda k: pd.DataFrame(grid[k][start:end], HOURS[start:end], grid["coins"])
        return basis({k: frame(k) for k in FEED + KEYS}, ranks(frame("v") * frame("c")) if live else frame("rank"))
    seen = []
    for a, b in blocks(len(HOURS))[:2]:  # 第二段也查：盘口深度 2023 年才有。除了隔四千根查一处，还站到每四千根里最大那一跳的前一根，只在大涨大跌才偷看的也跑不掉
        jump = pd.DataFrame(np.log(grid["c"][a:b])).diff().abs().where(grid["rank"][a:b] <= TOP).max(axis=1).fillna(0).values
        ends = [*range(b - 15, a + WARM, -4000), *(x + int(jump[x - a:x - a + 4000].argmax()) for x in range(a + WARM, b - 15, 4000))]
        seen.append((a, cut(a, b), {end: cut(end - WARM, end, True) for end in ends}))
    for name in names or SIG:
        _, level, make = SIG[name]
        off = []
        for n in AXES["回看"]:
            with np.errstate(all="ignore"):
                gap = [abs(np.nan_to_num(x[end - 1 - a], nan=99) - np.nan_to_num(y.values[-1], nan=99))[grid["rank"][end - 1] <= TOP].max()
                       for a, whole, parts in seen for long in [[x.values for x in standard(make(whole, n), level, whole.pool)]]
                       for end, p in parts.items() for x, y in zip(long, standard(make(p, n), level, p.pool))]
            if max(gap) > .02:
                off.append(f"{n}：{max(gap):.2f}")
        print(name, "对不上，最大差 " + "，".join(off) if off else "对得上", flush=True)
        bad |= bool(off)
    sys.exit(bad)


def block(x, op):
    """每个决策格（决策后第一根到下一次决策）里的极值，只用来跳过不会触发止损的格。"""
    return op.reduceat(np.c_[x, x[:, -1:]], np.arange(1, x.shape[1] + 1, STEP), axis=1)


@njit(cache=True)
def replay(e, s, plans, spin, cell, cells, rank, o, h, l, f, at, paid_at, vol, tick, low, high, first, cost, maker, days, log, shifted=None):
    """逐币逐格走一遍。spin 是每份对照整体错开的格数：同样的信号、同样的名次，换成另一时刻那个名次的币的行情，0 是真题。
    对照沿用真题的进出规则，实际笔数随行情和缺料而变。log 非空时记真题逐笔。返回逐日净收益、笔数和毛利净利、每天开几笔。
    e 和 s 按规格、币、决策格排列。单规格扫完 plans 的所有出场和持有小时，多规格每道用对应的一行，整组共用仓位。cell 是进场那一刻的行情分格，按格分开记账。
    maker 是挂单每边成本，负数就是吃单。挂在决策后那根的开盘价，一小时内穿过一个最小变动价位才成交，进场没成交就放弃，出场没成交下一根按市价出。"""
    count, c, n = e.shape
    size, line = (len(spin), len(plans) if count == 1 else 1, cells), 0
    out, stat = np.zeros((*size, days)), np.zeros((*size, 3))
    seen, swap = np.zeros((*size, days), np.uint8), np.full((TOP + 1, n), -1)
    for i in range(c):
        for t in range(n):
            if rank[i, t] <= TOP:
                swap[int(rank[i, t]), t] = i
    after = np.full(n + 1, n)
    # 换榜后同一源币的信号会落到不同目标币。按时刻处理，源和目标各占一仓。
    free, closed = np.zeros(2 * c, np.int64), np.zeros(2 * c)
    for event in range(c if shifted is None else len(shifted[4])):
        if shifted is None:
            i, start = event, 0
            if not e[:, i].any():
                continue
            stamp = n
            for t in range(n - 1, -1, -1):
                stamp = after[t] = t if e[0, i, t] or count > 1 and e[:, i, t].any() else stamp
        else:
            origin, offset, source, ready, times, targets = shifted
            start, i = times[event], targets[event]
            coin = origin[i, start]
            if start < free[i] or start < free[c + coin]:
                continue
        for k, q in np.ndindex(size[:2]):
            leave, hold = plans[q]
            way = entry = best = wide = paid = stop = side = 0.
            begin = d = g = owner = 0
            t = start - 1
            while t < n - 1:
                t += 1
                if not way:
                    if shifted is None:
                        t = after[t]
                        if t == n: break
                    elif t != start:
                        break
                j, shut, day = (t + spin[k]) % n, 0., t // 3
                a = j * STEP + 1
                if way:
                    price = at[d, j]
                    move, best = way * (price / entry - 1), max(best, way * price)
                    age, strength, signal_now = (t - begin) * STEP, s[owner, i, t], e[owner, i, t]
                    if shifted is not None and leave in (1, 2):
                        # 名次只在开仓时配一次。换榜不能换掉原信号的退出路径。
                        stamp0 = (t - offset) % n
                        if np.isfinite(strength):
                            strength = s[owner, coin, stamp0]
                        signal_now = source[owner, coin, stamp0] if ready[owner, i, t] else 0
                    flip = not strength * way > 0
                    if (leave == 0 and age >= hold or leave == 1 and (flip or age >= 2 * hold)
                            or leave == 2 and (age >= 3 * hold or signal_now == -way and not np.isnan(vol[d, j]))
                            or leave == 3 and (best - way * price >= wide * entry or age >= 3 * hold)
                            or leave == 4 and (move >= 1.5 * wide or move <= -.75 * wide or age >= 2 * hold)):
                        shut, fee, leg, near = way, cost, price, tick[d, j] * .999
                        if maker >= 0 and (h[d, a] >= price + near if way > 0 else l[d, a] <= price - near):
                            fee = maker
                        elif maker >= 0 and a + 1 < o.shape[1] and not np.isnan(o[d, a + 1]):
                            price = o[d, a + 1]
                        move = way * (price / entry - 1)
                        out[k, q, g, day] += way * (price - leg) / entry - fee * price / entry
                        stat[k, q, g, 1] += move
                        stat[k, q, g, 2] += move - paid - side - fee * price / entry
                        if line < len(log) and not spin[k]:
                            log[line - 1, 3:7] = np.array((a, price, move, paid))
                        if shifted is not None:
                            free[i] = free[c + coin] = t
                            closed[i] = closed[c + coin] = way
                            break
                        way = 0.
                if not way:
                    # 同币一仓。原生组合倒序写入，规格表中首个有效信号优先；持有期间按它的规则退出。
                    owner = 0
                    while owner + 1 < count and not e[owner, i, t]:
                        owner += 1
                    direction = e[owner, i, t]
                    if not direction or direction == shut:
                        continue
                    if shifted is not None and ((free[i] == t and closed[i] == direction)
                                                or (free[c + coin] == t and closed[c + coin] == direction)):
                        break
                    if count > 1:
                        leave, hold = plans[owner]
                    d = swap[int(rank[i, t]), j] if spin[k] else i
                    if d < 0 or np.isnan(vol[d, j]) or np.isnan(at[d, j]):
                        continue
                    near, side = tick[d, j] * .999, maker if maker >= 0 else cost
                    if maker >= 0 and not (l[d, a] <= at[d, j] - near if direction > 0 else h[d, a] >= at[d, j] + near):
                        continue
                    way, entry, begin, paid, g = direction, at[d, j], t, 0., cell[i, t]
                    stop, unit = entry * (1 - way * STOP), np.rint(1 / tick[d, j])
                    whole = np.rint(stop * unit)
                    stop = (whole if way * (whole / unit - stop) >= 0 else whole + way) / unit  # 做多向上取整、做空向下，浮点尾差也照原生算
                    best, price, wide = way * entry, entry, vol[d, j] * hold ** .5
                    out[k, q, g, day] -= side
                    stat[k, q, g, 0] += 1
                    seen[k, q, g, day] += 1
                    if line < len(log) and not spin[k]:
                        log[line] = np.array((i, way, a, 0, 0, 0, 0, price))
                        line += 1
                go = t + 1 < n and j + 1 < n and not first[j + 1] and not np.isnan(at[d, j + 1])
                hit = low[d, j] <= stop if way > 0 else high[d, j] >= stop
                if go and not hit:  # 绝大多数格走这里
                    fill, burn = at[d, j + 1], way * (paid_at[d, j + 1] - paid_at[d, j]) / entry
                else:
                    x, end, hit = a, a + STEP - 1 if go else min(a + STEP - 1, o.shape[1]) - 1, False
                    while np.isnan(o[d, end]):
                        end -= 1
                    while x <= end and not hit:
                        hit = l[d, x] <= stop if way > 0 else h[d, x] >= stop
                        x += not hit
                    last = x if hit else end
                    fill = at[d, j + 1] if go and not hit else o[d, last] if not hit or (h[d, x] < stop if way > 0 else l[d, x] > stop) else stop
                    burn = way * (f[d, last] - f[d, a - 1]) / entry
                paid += burn
                out[k, q, g, day] += way * (fill - price) / entry - burn
                if hit or not go:
                    move = way * (fill / entry - 1)
                    out[k, q, g, day] -= cost * fill / entry
                    stat[k, q, g, 1] += move
                    stat[k, q, g, 2] += move - paid - side - cost * fill / entry
                    if line < len(log) and not spin[k]:
                        log[line - 1, 3:7] = np.array((last, fill, move, paid))
                    if shifted is not None:
                        free[i] = free[c + coin] = t + 1
                        closed[i] = closed[c + coin] = 0
                        break
                    way = 0.
    return out, stat, seen


MIN, YEAR = (100, 40), np.array([t.year for t in HOURS[::24]])  # 最少笔数和进场天数
MODES = {"吃单": -1., "挂单": 2e-4}  # 每边成本，负数用 toll() 的吃单成本
AXIS = {"进场": ENTER, "出场": LEAVE, **AXES}  # 一个规格是 信号名加顺或逆，再接这几样的档位序号，写出来像 水库顺_1_0_2_3_0_0
DATA, CUTS = {}, np.append(np.arange(210, len(YEAR), 14), len(YEAR))  # 滚动挑组合的日子：每 14 天一次，最后一次看全部开发段


def load(den, cost, maker=-1.):
    grid = np.load(den / "price.npz")
    DATA.update({k: grid[k] for k in grid.files}, cell=np.load(den / "分格.npy"), z=np.load(den / "signal.npy", mmap_mode="r"), at=grid["o"][:, 1::STEP].copy(), paid_at=grid["f"][:, ::STEP].copy(), cost=cost, maker=maker)


def orders(spec, shift=False):
    word, enter, leave, back, hold, coin, side = spec
    sig, d = NAMES.index(word[:-1]), DATA
    z = d["z"][:, back]
    low, high = ((1, TOP), (1, 5), (6, TOP))[coin]
    e, s = signal(enter, 1 - 2 * (word[-1] == "逆"), *z[sig], z[0, 0], d["rank"], low, high, (0, 1, -1)[side])
    lack, plan = d["lack"][sig], (leave, AXES["持有"][hold])
    e[:, lack] = 0
    if not shift:
        return e, s, [plan]
    # 两端都要能开，不要求目标时刻也触发。反向退出和开仓看同一份有效方向。
    ready = ~lack & np.isfinite(s) & np.isfinite(d["vol"]) & np.isfinite(d["at"]) & (low <= d["rank"]) & (d["rank"] <= high)
    if enter in (2, 3):
        ready[:, d["first"]] = False
        ready[:, 1:] &= np.isfinite(s[:, :-1])
    if enter == 4:
        ready &= np.isfinite(z[0, 0])
    return e, s, plan, ready


def play(spec, spin, log=np.zeros((0, 8)), cell=None, *, same_hour=False):
    """跑一个规格。返回的和 replay 一样，少出场那一维。"""
    if same_hour:
        return clock([spec], spin, log, cell)
    return [x[:, 0] for x in fight(*orders(spec), spin, cell, DATA["maker"], log)]


def clock(specs, spin, log=np.zeros((0, 8)), cell=None):
    """整组信号按同一偏移搬到目标币，行情、资金费和分段都不挪。并列按币序一一对应，入池仍用原名次。"""
    e, s, plans, ready = map(np.stack, zip(*(orders(spec, True) for spec in specs)))
    rank = DATA["rank"]
    order = np.argsort(rank, axis=0, kind="stable")
    r, t = np.nonzero(np.take_along_axis(rank, order, 0) <= TOP)
    i, origin = order[r, t], np.empty_like(order)
    source, way, zero, rows = e * ready, np.zeros_like(e), np.zeros(1, int), []
    for offset in spin:
        if not offset:
            rows.append(fight(source, s, plans, zero, cell, DATA["maker"], log))
            continue
        src = (t - offset) % rank.shape[1]
        j = order[r, src]
        way[:, i, t] = source[:, j, src] * ready[:, i, t]
        origin[i, t] = j
        moves = (origin, offset, source, ready, *np.nonzero(way.any(0).T))
        rows.append(fight(way, s, plans, zero, cell, DATA["maker"], shifted=moves))
    return [np.concatenate(x)[:, 0] for x in zip(*rows)]


def fight(e, s, plans, spin, cell=None, maker=-1., log=np.zeros((0, 8)), shifted=None):
    """把行情和成本接到撮合上。"""
    if e.ndim == 2:
        e, s = e[None], s[None]
    cell, cells = (np.zeros(e.shape[1:], int), 1) if cell is None else (cell, 8)
    return replay(e, s, np.array(plans), spin, cell, cells, *(DATA[k] for k in ("rank", "o", "h", "l", "f", "at", "paid_at", "vol", "tick", "low", "high", "first", "cost")), maker, len(YEAR), log, shifted)


def tval(x):
    return x.mean(-1) / np.maximum(x.std(-1), 1e-12) * x.shape[-1] ** .5


def past(net, count):
    """站在每个 CUTS 那天，只用那天以前的逐日净收益算的成绩，形状 日子×条数。count 是每天开几笔：那天以前不满 100 笔，或进场不满 40 天，记 -99。"""
    total, power, trades, live = (np.cumsum(x, axis=1, dtype=float)[:, CUTS - 1].T for x in (net, net ** 2, count, count > 0))
    return np.where((trades >= MIN[0]) & (live >= MIN[1]), total / np.sqrt(np.maximum(power - total ** 2 / CUTS[:, None], 1e-12)), -99)


def ruler(root):
    """尺子的摘要：打分用到的函数和常数，加开高低收量、资金费、溢价和名次。只加新料不算变。"""
    grid, tree = np.load(root / "panel.npz"), {x.name: ast.get_source_segment(SOURCE, x) for x in ast.parse(SOURCE).body if isinstance(x, ast.FunctionDef)}
    text = repr((MODES, STOP, TOP, K, MIN)) + "".join(tree[k] for k in ("recent_gap", "basis", "standard", "signal", "press", "replay", "orders", "play", "fight", "tval", "past"))
    return hashlib.sha256(text.encode() + b"".join(grid[k].tobytes() for k in (*FEED[:7], "rank", "mark_open"))).hexdigest()[:8]


def nest(root):
    return f"每边{toll(root):g}-{ruler(root)}"


def shelter(root):
    """这把尺子的成本和这一类的结果目录。行情缺表就先重拼，料没取过就先取，信号矩阵过期就先重算；成本、打分或行情一变就换目录从头跑，旧成绩不混用。"""
    keys = set(np.load(root / "panel.npz").files)
    if set(FEED) - keys or ("coins" in keys and "mark_open" not in keys):
        build(root)
    if KIND:
        gather(root)
    den = root / KIND
    if not (den / "signal.txt").exists() or (den / "signal.txt").read_text() != stamp(root):
        prepare(root)
    # 单币实测只升不降，取整前至少升 2 bp 才换档。
    paid = [y for book in Path(__file__).parent.glob("登记.json") for x in json.loads(book.read_text())["真钱"].values() for y in x.get("cost_bp", [])]
    if len(paid) >= 30 and (real := float(np.mean(paid) + 2 * np.std(paid, ddof=1) / len(paid) ** .5)) - toll(root) >= 2:
        pd.DataFrame([[time.strftime("%FT%T"), len(paid), real, round(real)]]).to_csv(root / "换档.csv", mode="a", header=False, index=False)
    home = den / nest(root)
    (home / "跑满").mkdir(parents=True, exist_ok=True)
    return toll(root) / 1e4, home


def distinct(score, days):
    """去重：和更强的一条逐日净收益相关到 0.7，就算它的变体，不留。"""
    unit = days - days.mean(1, keepdims=True)
    unit /= np.maximum(np.linalg.norm(unit, axis=1, keepdims=True), 1e-12)
    keep = []
    for i in np.argsort(-score):
        if not keep or abs(unit[keep] @ unit[i]).max() < .7:
            keep.append(i)
    return np.array(keep, int)


SOURCE = Path(__file__).read_text()
ZONE = SOURCE.split("# 信号区开始")[1].split("\n", 1)[1].split("# 信号区结束")[0]


def split(text):
    """一份代码拆成 名字→原文：函数、常数、import 各算一份，SIG 一行一个信号。从 screen 引的不算，策略文件里本来就有。"""
    parts, lines = {}, []
    for x in ast.parse(text).body:
        part = ast.get_source_segment(text, x)
        if isinstance(x, ast.FunctionDef):
            parts[x.name] = part
        elif isinstance(x, ast.Assign) and isinstance(x.value, ast.Dict) and x.targets[0].id == "SIG":
            lines = [(ast.literal_eval(k), ast.get_source_segment(text, v)) for k, v in zip(x.value.keys, x.value.values)]
        elif isinstance(x, ast.Assign):
            parts |= {y.id: part for y in ast.walk(x) if isinstance(y, ast.Name) and isinstance(y.ctx, ast.Store)}
        elif isinstance(x, (ast.Import, ast.ImportFrom)) and getattr(x, "module", "") != "screen":
            parts |= {(y.asname or y.name).split(".")[0]: part for y in x.names}
    return parts, lines


@functools.cache
def words(part):
    """一段代码里提到的名字，和写成字符串的信号名。"""
    return {x.id if isinstance(x, ast.Name) else x.value for x in ast.walk(ast.parse(part)) if isinstance(x, ast.Name) or isinstance(x, ast.Constant) and isinstance(x.value, str)}


def wear(path, text=None):
    """接上一类料，换掉先前那类。一类一个文件，文件名就是类名，只用字，不带数字、空格和下划线。入库的放旁边的 料/，没到能送的留本机 策略库/料/。几类同时写，各写各的文件。里面要有：
      from screen import np, pd, flat, single
          用到什么引什么。公式和「实盘」只能用信号区那几个函数、np、pd 和这个文件自己的，它们要抄进策略文件。
      字 = "借还存取"
          一个汉字一张表，信号里写 p.借。数都要大于零，会是零或负的先加个常数，信号只看差。
      def 取数(hours, coins, get, folder):
          返回 {字: 表}，表的行就是 hours，每格只填那根收盘时已经拿得到的数。全场共用一个数的给一列（Series）；按币的给 时间×币，从来没有的币不列，断料的空着。
          hours 是连着的一段，不带时区。coins 像 BTCUSDT。get(网址, 参数=值) 返回原文，没有这个文件是 None。folder 放原料，本机考试时是 根目录/<类>/料/。
          独立检验重算也走它，那里 folder 是空的，所以送检的要能自己从公开的地方取齐，缺了就报错。
      def 实盘(hours, coins, get, kept):
          返回的和上面一样，hours 是最近这些根。没问到就报错或返回 None，那一刻谁都不开，歇一分钟再问。get 还能带 body=字典，用 POST 发。kept 是个字典，留着下一根再用。考试时还没写，就只写 return None。
      SIG = {信号名: (类别, 是否水平类, lambda p, n: 算法)}
          每个信号都要读到这一类的字。全场共用一个数的，用 single 取一列，算完用 flat 铺到各币。"""
    global KIND, KEYS, TEXT, OWN, SIG, NAMES, PARTS, LINES
    path = Path(path)
    kind, text = path.stem, path.read_text() if text is None else text
    sys.modules.setdefault("screen", sys.modules[__name__])
    own = types.ModuleType(kind)
    exec(compile(text, str(path), "exec"), own.__dict__)
    (base, first), (parts, lines) = split(ZONE), split(text)
    try:
        keys, names, _ = own.字, [x for x, _ in lines], (own.取数, own.实盘, own.SIG)
    except AttributeError as e:
        raise ValueError(f"料文件 {kind} 里没有 {e.name}") from None
    KIND, KEYS, TEXT, OWN, PARTS, LINES = kind, keys, text, own, base | parts, dict(first + lines)
    SIG = {"动量": SIG["动量"], **own.SIG}
    NAMES = list(SIG)
    plain = lambda x: x.isidentifier() and "_" not in x and unicodedata.normalize("NFKC", x) == x  # Python 会把名字归一，归一以后变了样就读不到
    wrong = {"类名只能用字，也不能叫行情那几样": [kind] * (not plain(kind) or bool(re.search(r"\d", kind)) or kind in FILES), "字要一个汉字一张表，不能重": [keys] * (not plain(keys) or keys.isascii() or len(set(keys)) < len(keys) or any(k < "\x80" for k in keys)),
             "信号名不能有空格、下划线和怪字": [x for x in names if not plain(x)], "信号重名，后一个会盖掉前一个": [x for x in set(names) if names.count(x) > 1 or x == "动量"],
             "函数和 screen.py 的重名": [*parts.keys() & base.keys()], "信号没用到这一类的字": [x for x in names if not letters([x]) & set(keys)]}
    if wrong := {k: v for k, v in wrong.items() if v}:
        raise ValueError(f"料文件 {kind}：" + "；".join(f"{k}：{'、'.join(v)}" for k, v in wrong.items()))


PARTS, LINES, OWN = split(ZONE)[0], dict(split(ZONE)[1]), None
STRATEGY = '''"""{title}。由 screen.py {digest} 生成，信号代码与粗筛逐字相同。"""
import concurrent.futures as cf, io, json, re, time, types, zipfile
import numpy as np, pandas as pd, requests
from freqtrade.enums import RunMode
from freqtrade.strategy import IStrategy
{helpers}
SIG = {{{lines}}}
料类 = "{kind}"
FILES = {files}
SINCE, STOCKS = "{since}", "{stocks}".split()


class {name}(IStrategy):
    timeframe, can_short, stoploss, minimal_roi, max_open_trades = "1h", True, -{stop}, {{}}, -1
    startup_candle_count = {warm}

    def __init__(self, config):
        super().__init__(config)
        self.book, self.extra, self.asked, self.pause, self.lack, self.spot, self.spot_at, self.sure, self.kept = {{}}, {{}}, 0, 0, False, {{}}, 0, {{}}, {{}}
        self.ends = {{}}
        if config.get("runmode") == RunMode.BACKTEST:
            self.startup_candle_count = 0  # 预热不足处信号本来就是空值，和粗筛同一起点

    def informative_pairs(self):
        return [(p, "1h", k) for p in self.dp.current_whitelist() for k in (("funding_rate", "premiumIndex", "mark") if set("{more}") & set("qyz") else ("funding_rate", "premiumIndex"))]

    def twins(self):
        """每个合约对着哪个现货对、几倍计价、还在不在交易。没有现货的不列。"""
        found = {{p: [(m["id"], k, m["active"]) for x, k in aliases(p.split("/")[0]) if (m := self.dp.market(f"{{x}}/USDT"))] for p in self.dp.current_whitelist()}}
        return {{p: x[0] for p, x in found.items() if x}}

    def pull_spot(self):
        """现货收盘，从公开接口取，不带密钥。原生做不到：合约模式下问现货对，ccxt 会换成同名合约的价，BONK 这种没有同名合约的直接报错。
        跟着原生收完的最后一根走，一根只取一轮，最多二十秒。取不到就空着，那一刻不开新仓，平仓照常；被限流就停到对方给的时间。"""
        last = max((int(d.date.iloc[-1].timestamp() * 1000) for d in map(self.dp.get_pair_dataframe, self.dp.current_whitelist()) if len(d)), default=0)
        if last == self.spot_at:
            return
        self.spot_at, until, old, first = last, time.time() + 20, self.spot, last - {warm} * 3600000

        def pull(pair):
            (q, on), have = pair, dict(old.get(pair[0], {{}}))
            while last not in have and self.pause < time.time() < until:
                try:
                    got = requests.get("https://api.binance.com/api/v3/klines", timeout=5, params=dict(symbol=q, interval="1h", startTime=max(have, default=first) + 3600000, limit=1000))
                    if got.status_code in (403, 418, 429, 451):  # 对方说不行就停，没说停多久就停一小时
                        wait = got.headers.get("Retry-After", "")
                        self.pause = time.time() + (int(wait) if wait.isdigit() else 3600)
                    got.raise_for_status()
                    page = got.json()
                except (requests.RequestException, ValueError):
                    time.sleep(1)
                    continue
                if not page and not on:  # 下架的没有新的一根，问清了，记个空
                    have[last] = np.nan
                    break
                sure = page and page[-1][0] > last or time.time() > until - 5  # 刚收的那根，等后面一根出来才算定，和原生一样；快到点了还没有，就用手上的
                page = {{x[0]: float(x[4]) for x in page if x[0] < last or sure and x[0] == last}}
                have.update(page)
                if not page:
                    time.sleep(1)
            return {{t: x for t, x in have.items() if t > first}}
        pairs = sorted({{(q, on) for q, _, on in self.twins().values()}})
        with cf.ThreadPoolExecutor(8) as pool:
            self.spot = dict(zip((q for q, _ in pairs), pool.map(pull, pairs)))
        with open(f"{{self.config['user_data_dir']}}/现货.csv", "a") as note:  # 收线时看到的数，留着和归档逐根核对
            for q, x in self.spot.items():
                if x.get(last, 0) > 0:
                    print(q, last, x[last], sep=",", file=note)

    def invalidate_board(self):
        self.book.clear()
        self.process_only_new_candles = False  # 横截面变了，原生只在这一轮重算各币已分析过的同一根

    def bot_loop_start(self, current_time, **kwargs):
        """原生 K 线不带成交笔数 k、主动买入量 b，也没有持仓额 i、大户持仓多空比 w、全体账户多空比 x，实盘从公开接口和公开归档补，不带密钥。跟着原生收完的最后一根走，一根只取一轮，没收完的不要。
        取不到就空着，那一刻不开新仓，平仓照常；被限流就停到对方给的时间。刚启动要补历史，一分钟最多五十页，免得挤掉全停和平仓的查询。"""
        if not "{more}" or self.config["runmode"] not in (RunMode.LIVE, RunMode.DRY_RUN):
            return
        self.process_only_new_candles = self.config.get("process_only_new_candles", super().process_only_new_candles)
        if time.time() < self.pause:
            return
        if "s" in "{more}":
            self.pull_spot()
        hour, pairs = 3600000, self.dp.current_whitelist()
        span = {{q: [int(d.date.iloc[i].timestamp() * 1000) for i in (0, -1)] for q, d in zip(pairs, map(self.dp.get_pair_dataframe, pairs)) if len(d)}}
        previous, self.ends = self.ends, {{q: x[1] for q, x in span.items()}}
        last = max(self.ends.values(), default=0)
        if last == self.asked:
            if self.ends != previous:  # 有币的 K 线迟到，原料已取过
                self.invalidate_board()
            return
        retry = not self.asked and bool(self.book)
        self.asked, until, left = last, time.time() + 20, iter(range(50))

        def pull(pair):
            have = dict(old.get(pair, {{}}))
            for _ in range(8):  # 头一回要五页，余下的次数留给重试。一页不到五百根，权重最省
                begin = max(have, default=last - {warm} * hour) + hour
                need = (last - begin) // hour + 1
                if need < 1 or time.time() > until or time.time() < self.pause:
                    break
                if need > 99 and next(left, None) is None:  # 份额用完，歇一分钟接着补；只差几根的不占份额
                    self.asked, self.pause = 0, max(self.pause, time.time() + 60)
                    break
                try:
                    got = requests.get("https://fapi.binance.com/fapi/v1/klines", timeout=5, params=dict(
                        symbol=self.dp.market(pair)["id"], interval="1h", startTime=begin, limit=min(499, need)))
                    if got.status_code in (403, 418, 429, 451):
                        wait = got.headers.get("Retry-After", "")
                        self.pause = time.time() + (int(wait) if wait.isdigit() else 3600)
                    got.raise_for_status()
                    page = {{x[0]: dict(k=float(x[8]), b=float(x[9])) for x in got.json() if x[0] <= last}}
                except (requests.RequestException, ValueError):
                    time.sleep(1)
                    continue
                if not page:
                    break
                have.update(page)
            return {{t: x for t, x in have.items() if t > last - {warm} * hour}}

        def ask(url, read, body=None, **params):
            """问一次，读成表。给了 body 就用 POST 发过去。没有这个文件返回空；三次都问不到就报错，外面停下。"""
            for _ in range(3):
                if time.time() > until or time.time() < self.pause:
                    break
                try:
                    got = requests.get(url, timeout=5, params=params) if body is None else requests.post(url, timeout=5, params=params, json=body)
                    if got.status_code in (403, 418, 429, 451):
                        wait = got.headers.get("Retry-After", "")
                        self.pause = time.time() + (int(wait) if wait.isdigit() else 3600)
                    if got.status_code == 404:
                        return None
                    got.raise_for_status()
                    return read(got)
                except (requests.RequestException, ValueError, KeyError, zipfile.BadZipFile):
                    time.sleep(1)
            raise TimeoutError(url)

        def dig(pair):
            """持仓额和多空比。日包出了的日子读归档，和研究同一份。日包次日七点多才出，没出的和今天的先问接口，它只留三十天，日包一出就换掉。只认正好整点的，放在那一点开盘的那根，比最后一根晚的不要。
            后面的日包都出了、中间缺一天，是真缺，和研究一样空着，不再问；币安事后补发的，重启才重取。先旧后新，问不到就停，所以最后一根有数，前面就都问过了。问清的每一根记「清」，跟着数据走，币出了名单再回来就重取。"""
            if pair not in span:
                return {{}}
            have, coin, day = dict(old.get(pair, {{}})), self.dp.market(pair)["id"], 24 * hour
            begin, today = span[pair][0] // day * day, last // day * day
            try:
                for at in range(begin, today, day):
                    if "清" in have.get(at, {{}}):
                        continue
                    date = f"{{pd.Timestamp(at, unit='ms'):%Y-%m-%d}}"
                    page = ask(f"{site}/data/futures/um/daily/metrics/{{coin}}/{{coin}}-metrics-{{date}}.zip", lambda got: pd.read_csv(io.BytesIO(got.content), compression="zip", header=None, dtype=str)
                               .drop_duplicates(0, keep="last").set_index(0).reindex([f"{{date}} {{h:02}}:00:00" for h in range(24)])[[3, 5, 6]].apply(pd.to_numeric, errors="coerce").values.tolist())
                    if page:
                        have.update({{t: dict(清=1) for t in range(begin, at, hour) if "清" not in have.get(t, {{}})}})
                        have.update({{at + h * hour: dict(zip("iwx", x), 清=1) for h, x in enumerate(page)}})
                for k, path, word in (("i", "openInterestHist", "sumOpenInterestValue"), ("w", "topLongShortPositionRatio", "longShortRatio"), ("x", "globalLongShortAccountRatio", "longShortRatio")):
                    gaps = [t for t in range(max(begin, today - 28 * day, last - 499 * hour), last + hour, hour) if not {{k, "清"}} & have.get(t, {{}}).keys()]
                    if k in "{more}" and gaps:
                        page = ask(f"https://fapi.binance.com/futures/data/{{path}}", lambda got: {{int(x["timestamp"]): float(x[word]) for x in got.json()}},
                                   symbol=coin, period="1h", startTime=gaps[0], endTime=last + hour - 1, limit=500)
                        if page is None:  # 接口本身不在，不能当成这个币没有
                            raise TimeoutError(path)
                        have.update({{t: {{**have.get(t, {{}}), k: page[t]}} for t in gaps if t in (page or ())}})
                self.sure["持仓", pair] = last
            except TimeoutError:
                if time.time() > until:  # 头一回一个币要一百多个日包，这一轮没取完，歇一分钟接着补
                    self.asked, self.pause = 0, max(self.pause, time.time() + 60)
            return {{t: x for t, x in have.items() if t >= begin}}
        def depth(pair):
            if pair not in span:
                return {{}}
            day, delay = 24 * hour, 72 * hour
            have, coin = dict(old.get(pair, {{}})), self.dp.market(pair)["id"]
            start = (span[pair][0] - delay) // day * day
            for at in range(start, last - delay + 1, day):
                if at + delay in have:
                    continue
                date = f"{{pd.Timestamp(at, unit='ms'):%Y-%m-%d}}"
                try:
                    t = ask(f"{site}/data/futures/um/daily/bookDepth/{{coin}}/{{coin}}-bookDepth-{{date}}.zip", lambda got: pd.read_csv(io.BytesIO(got.content), compression="zip", header=None, skiprows=1))
                except TimeoutError:
                    self.asked = 0
                    break
                if t is None:
                    continue
                w = t[t[1].abs() == 1]
                m = w.groupby([w[0].str[:13], 1])[3].mean().unstack().reindex(columns=[-1, 1])
                for h in range(24):
                    key = f"{{date}} {{h:02}}"
                    have[at + h * hour + delay] = dict(zip("da", m.loc[key])) if key in m.index else {{}}
            else:
                self.sure["深度", pair] = last
            return {{t:v for t,v in have.items() if t >= start + delay}}
        def own(pair):
            """这一类新料。怎么取是上面的「实盘」，这里只管问一次、分给各币。从来没有这个币的不挡别的；没问到就留着旧的，这一刻谁都不开，歇一分钟再问。"""
            return self.fresh.get(pair, old.get(pair, {{}}))
        if set(FILES.get(料类, "")) & set("{more}"):
            clock, self.fresh = pd.DatetimeIndex(pd.to_datetime(list(range(last - {warm} * hour, last + hour, hour)), unit="ms")), {{}}
            coins = {{q: q.split(":")[0].replace("/", "") for q in pairs}}
            try:
                got = 实盘(clock, [*coins.values()], lambda url, body=None, **params: ask(url, lambda x: x.content, body, **params), self.kept)
                if got is None:
                    raise TimeoutError("还没有数")
                got = {{k: x.reindex(clock) for k, x in got.items()}}
                for q, coin in coins.items():
                    has = {{k: x if x.ndim == 1 else x[coin] for k, x in got.items() if x.ndim == 1 or coin in x}}
                    self.fresh[q] = {{t: {{k: v for k, v in zip(has, row) if v == v}} for t, *row in zip(range(last - {warm} * hour, last + hour, hour), *has.values())}}
                    self.sure.update({{(k, q): last for k in FILES[料类] if k not in has}})
            except Exception as e:  # 料出什么错都只是不开新仓，不能带倒主循环
                print(f"{{料类}} 没取到：{{type(e).__name__}} {{e}}")
                self.asked, self.pause, self.fresh = 0, max(self.pause, time.time() + 60), {{}}
        for file, work in {{"料": pull, "持仓": dig, "深度": depth, 料类: own}}.items():
            if set(keys := FILES.get(file, "")) & set("{more}"):
                old = self.extra.get(file, {{}})
                with cf.ThreadPoolExecutor(8) as pool:
                    self.extra[file] = dict(zip(pairs, pool.map(work, pairs)))
                with open(f"{{self.config['user_data_dir']}}/{{file}}.csv", "a") as note:  # 收线时看到的数，留着和归档逐根核对
                    for q, x in self.extra[file].items():
                        if last in x and last not in old.get(q, {{}}):
                            print(self.dp.market(q)["id"], last, *(x[last].get(k, "") for k in keys), sep=",", file=note)
        if retry and self.asked:
            self.invalidate_board()

    def board(self, last):
        if last in self.book:
            return self.book[last]
        pairs = sorted(self.dp.current_whitelist())
        def table(kind, column):
            got = {{p: self.dp.get_pair_dataframe(p, "1h", kind) for p in pairs}}
            return pd.DataFrame({{p: d.set_index("date")[column] for p, d in got.items() if len(d)}}).reindex(columns=pairs)
        bars = {{k[0]: table("futures", k) for k in ("open", "high", "low", "close", "volume")}}
        index = bars["c"].index
        turn = bars["v"] * bars["c"]
        for q in pairs:  # 币池只收普通永续。实盘看交易所给的合约类型，回测的行情里没有，看名单
            kind = ((self.dp.market(q) or {{}}).get("info") or {{}}).get("contractType")
            if kind != "PERPETUAL" and (kind or q.split("/")[0] in STOCKS):
                turn.loc[index >= SINCE, q] = np.nan
        turn = turn.groupby(index.floor("D"))
        rank = turn.sum(min_count=1).rolling(30, min_periods=1).sum().shift(1).where(turn.count() > 0).rank(axis=1, ascending=False)
        rank = rank.reindex(index.floor("D")).set_axis(index)
        live, clock = self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN), [int(t.timestamp() * 1000) for t in index]
        # 研究端只备进池前 {near} 天的持仓和盘口日包，实盘照样只留这些天的，刚进池的币长回看才和考的时候一样。
        near = (rank <= {top}).astype(float).groupby(index.floor("D")).max()[::-1].rolling({near}, min_periods=1).max()[::-1].reindex(index.floor("D")).set_axis(index)
        kind = {{k: file for file, keys in FILES.items() for k in keys}}.__getitem__
        def extra(k):
            """新料：回测读 native 写好的文件，实盘读 bot_loop_start 取来的。没成交的小时，笔数和买入量记零，和粗筛补空一样。"""
            if live and k in "qyz":
                return table("mark", dict(q="close", y="low", z="high")[k]).reindex(index)
            if live and k == "s":
                twins = self.twins()
                def cash(q):
                    symbol, scale, _ = twins.get(q, ("", 1, False))
                    return pd.Series(self.spot.get(symbol, {{}}),dtype=float).reindex(clock).values * scale
                return pd.DataFrame({{q:cash(q) for q in pairs}},index)
            data = self.extra.get(kind(k), {{}})
            x = (pd.DataFrame({{q: [data.get(q, {{}}).get(t, {{}}).get(k, np.nan) for t in clock] for q in pairs}}, index) if live
                 else pd.read_feather(f"{{self.config['datadir']}}/{{k}}.feather").set_index("date").reindex(index=index, columns=pairs))
            if live and k in "iwxda":
                x = x.where((near.shift(72).bfill() if k in "da" else near) > 0)
            return x.where(bars["v"] != 0, 0) if k in "kb" else x  # 只有成交笔数、主动买入量可以记零，别的料是零就成了假数
        def none(k):
            """问清了确实没有这份料的币：没有现货对或现货下架了的，持仓、盘口这一根全问完仍没有的，新料那家从来没有这个币的。成交笔数、买入量、标记价每个合约都有，没有就是没取到。"""
            twins = self.twins() if k == "s" else {{}}
            return [q not in twins or clock[-1] in self.spot.get(twins[q][0], {{}}) if k == "s" else clock[-1] in (self.sure.get((kind(k), q)), self.sure.get((k, q))) for q in pairs]
        more = {{k: extra(k) for k in "{more}"}}
        p = basis(dict(bars, **more, f=table("funding_rate", "open").reindex(index), p=table("premiumIndex", "close").reindex(index)), rank)
        lack = np.zeros(len(index), dtype=bool)
        for x in more.values():
            lack |= recent_gap(x, p.pool & p.v.notna())
        # 原生有这根、料没有，就算没取到，谁都不开；只放过问清了确实没有的。三天内有过又断掉的，问清了也停，和粗筛一样。
        self.lack = live and (lack[-1] or any(((p.pool & p.v.notna() & x.isna()).iloc[-1] & ~np.array(none(k))).any() for k, x in more.items()))
        pick = np.isin(index.hour, (0, 8, 16))
        def score(name, n):
            _, level, make = SIG[name]
            with np.errstate(all="ignore"):
                return [x.values[pick].T for x in standard(make(p, n), level, p.pool)]
        z, r = score("{sig}", {back})
        way, s = signal({enter}, {flip}, z, r, {mom}, np.nan_to_num(rank.values[pick].T, nan=99), {low}, {high}, {side})
        vol = p.r.rolling(336, min_periods=168).std().values[pick].T
        way = np.where(np.isnan(vol) | lack[pick], 0, way)
        self.book = {{last: {{q: pd.DataFrame(dict(date=index[pick], way=way[i], score=s[i], vol=vol[i])) for i, q in enumerate(pairs)}}}}
        return self.book[last]

    def populate_indicators(self, df, metadata):
        last = 0 if self.config["runmode"] == RunMode.BACKTEST else df.date.iloc[-1]
        return df.merge(self.board(last)[metadata["pair"]], "left", "date")

    def populate_entry_trend(self, df, metadata):
        way = df.way * (not self.lack)  # 池里有一个币的料没取到，名次就不准，这一刻谁都不开
        df["enter_long"], df["enter_short"] = (way == 1).astype(int), (way == -1).astype(int)
        df["enter_tag"] = "{name}"
        return df

    def populate_exit_trend(self, df, metadata):
        return df

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        df, _ = self.dp.get_analyzed_dataframe(pair, "1h")
        row, way, leave, hold = df.iloc[-1], -1 if trade.is_short else 1, {leave}, {hold}
        age = round((current_time - trade.date_entry_fill_utc).total_seconds() / 3600)  # 实盘晚几秒成交，按整小时算
        if row.date.hour % 8 or age < 4:  # 最后一根还不是判单那根就不判
            return None
        if trade.get_custom_data("at") == str(row.date):  # 每个判单点只判一次，和回测同一刻；要平就一直报到平掉
            return trade.get_custom_data("go")
        price, entry = way * current_rate, trade.open_rate
        best = max(trade.get_custom_data("best", way * entry), price)
        trade.set_custom_data("best", best)
        wide = trade.get_custom_data("wide")
        if wide is None:
            wide = float(df.loc[df.date < trade.date_entry_fill_utc, "vol"].dropna().iloc[-1]) * hold ** .5
            trade.set_custom_data("wide", wide)
        move = way * (current_rate / entry - 1)
        flip = not row.score * way > 0
        go = "{reason}" if (leave == 0 and age >= hold or leave == 1 and (flip or age >= 2 * hold)
                or leave == 2 and (row.way == -way or age >= 3 * hold)
                or leave == 3 and (best - price >= wide * entry or age >= 3 * hold)
                or leave == 4 and (move >= 1.5 * wide or move <= -.75 * wide or age >= 2 * hold)) else None
        trade.set_custom_data("at", str(row.date))
        trade.set_custom_data("go", go)
        return go
'''


def label(spec):
    """规格写成一串，信号用名字，不用第几个：清单一删一加，旧成绩照样认得。"""
    return "_".join(map(str, spec))


def parse(text):
    word, *rest = text.split("_")
    return word, *map(int, rest)


def name(spec):
    return "S" + label(spec)


def code(names):
    """这几个信号用得到的信号行和函数，行里写 SIG["别的信号"] 的也跟着抄。策略文件抄它，跑满.py 拿它认公式变没变。"""
    used, todo = set(), {*names, "recent_gap", "basis", "standard", "signal", "aliases"}
    while todo:
        used.add(word := todo.pop())
        todo |= {w for w in words(LINES.get(word) or PARTS[word]) if w in LINES or w in PARTS} - used
    return ", ".join(f"{k!r}: {x}" for k, x in LINES.items() if k in used), "\n\n\n".join(dict.fromkeys(x for k, x in PARTS.items() if k in used))


def letters(names):
    """这几个信号读了哪几张表。"""
    return set(re.findall(r"\bp\.(\w)\b", " ".join(code(names))))


def write(folder, spec):
    """把一个规格写成自包含的原生策略文件。"""
    word, enter, leave, back, hold, coin, side = spec
    base, n = word[:-1], AXES["回看"][back]
    names = [base, *["动量"] * (enter == 4)]
    more = [k for k in FEED[7:] + KEYS if k in letters(names)]
    fresh = bool(set(more) & set(KEYS))  # 用到这一类的才抄它的「实盘」
    lines, body = code(names + ["实盘"] * fresh)
    outside = {x for part in (lines, body) for x in words("{" + part + "}" if part is lines else part) if fresh and x in vars(OWN)} - PARTS.keys() - {"SIG", "np", "pd", "cf", "io", "json", "re", "time", "types", "zipfile", "requests"}
    if outside:
        raise ValueError(f"{KIND} 的公式或「实盘」用了抄不进策略文件的：{'、'.join(sorted(outside))}")
    text = STRATEGY.format(
        name=name(spec), title=title(spec), site=SITE, digest=hashlib.sha256((SOURCE + TEXT).encode()).hexdigest()[:12], helpers="\n\n" + body + "\n\n",
        lines=lines, kind=KIND * fresh, files=FILES | ({KIND: KEYS} if fresh else {}), since=SINCE, stocks=" ".join(STOCKS), stop=STOP, warm=WARM, near=NEAR, top=TOP, sig=base, back=n, enter=enter, flip=1 - 2 * (word[-1] == "逆"),
        mom=f'score("动量", {n})[0]' if enter == 4 else 0, low=(1, 1, 6)[coin], high=(TOP, 5, TOP)[coin], side=(0, 1, -1)[side],
        leave=leave, hold=AXES["持有"][hold], reason=LEAVE[leave], more="".join(more))
    (folder / f"{name(spec)}.py").write_text(text)


def title(spec):
    enter, leave, back, hold, coin, side = (v[i] for v, i in zip(AXIS.values(), spec[1:]))
    return f"{spec[0]}·{enter}·{leave}，看{back}拿{hold}小时，{coin}{side}"


def native(root, specs, part):
    """同一批规格用原生回测跑一段，逐笔对账。币安现在的合约清单里没有下架币，这里固定一份市场规格。"""
    from unittest.mock import patch
    from ccxt.async_support import binance
    from freqtrade.data.btanalysis import load_backtest_stats
    from freqtrade.exchange import Binance
    from freqtrade.main import main
    a, b, cost = *blocks(len(HOURS))[part], toll(root) / 1e4
    packed, home = panel(root), root / KIND / f"native-{part}"
    grid = {k: packed[k] if k == "coins" else packed[k][a:b] for k in ("coins", *FEED, *KEYS, "mark_open")}
    (home / "futures").mkdir(parents=True, exist_ok=True)
    (home / "strategies").mkdir(exist_ok=True)
    pairs = {c: f"{c[:-4]}/USDT:USDT" for i, c in enumerate(map(str, grid["coins"])) if np.isfinite(grid["c"][:, i]).any()}
    for i, c in enumerate(grid["coins"]):
        for kind, keys in (("futures", "ohlcv"), ("mark", ("mark_open", "z", "y", "q", "v")), ("funding_rate", "fffff"), ("premiumIndex", "ppppp")) if c in pairs else ():
            table = pd.DataFrame({k: grid[x][:, i] for k, x in zip(("open", "high", "low", "close", "volume"), keys)})
            table.insert(0, "date", HOURS[a:b].tz_localize("UTC"))
            table.dropna().reset_index(drop=True).to_feather(home / "futures" / f"{pairs[c].replace('/', '_').replace(':', '_')}-1h-{kind}.feather")
    for k in FEED[7:] + KEYS:  # 一样料一个文件，时间×币，策略回测时自己读
        pd.DataFrame({"date": HOURS[a:b].tz_localize("UTC"), **{pairs[c]: grid[k][:, i] for i, c in enumerate(map(str, grid["coins"])) if c in pairs}}).to_feather(home / f"{k}.feather")
    for spec in specs:
        write(home / "strategies", spec)
    config = dict(dry_run=True, trading_mode="futures", margin_mode="isolated", stake_currency="USDT", stake_amount=1000, dry_run_wallet=1e9,
                  timeframe="1h", max_open_trades=-1, dataformat_ohlcv="feather", pairlists=[dict(method="StaticPairList")],
                  exchange=dict(name="binance", pair_whitelist=list(pairs.values())),
                  order_types=dict(entry="market", exit="market", stoploss="market", stoploss_on_exchange=False),
                  **{k: dict(price_side="other", use_order_book=True, order_book_top=1) for k in ("entry_pricing", "exit_pricing")})
    (home / "config.json").write_text(json.dumps(config))
    market = [dict(id=c, symbol=p, base=c[:-4], quote="USDT", settle="USDT", baseId=c[:-4], quoteId="USDT", settleId="USDT", type="swap", spot=False, swap=True, future=False,
                   option=False, contract=True, linear=True, inverse=False, active=True, contractSize=1, precision=dict(amount=1e-9, price=1e-10), info={},
                   limits=dict(amount=dict(min=1e-9, max=None), cost=dict(min=None, max=None), price=dict(min=None, max=None), leverage=dict(min=1, max=100))) for c, p in pairs.items()]
    tier = [dict(tier=1, minNotional=0, maxNotional=1e12, maintenanceMarginRate=.02, maxLeverage=20, info=dict(cum="0"))]
    from freqtrade.optimize.analysis.lookahead import LookaheadAnalysis
    cut = LookaheadAnalysis.prepare_data  # 原生前视检查切片时只留一个币，截面名次就没了，好的也报有偏差；换成全名单
    with patch.object(binance, "fetch_markets", return_value=market), patch.object(Binance, "load_leverage_tiers", return_value=dict.fromkeys(pairs.values(), tier)), patch.object(LookaheadAnalysis, "prepare_data", lambda self, x, _: cut(self, x, list(pairs.values()))):
        for spec in specs if part == 0 else ():
            with contextlib.suppress(SystemExit):
                main(["lookahead-analysis", "-c", str(home / "config.json"), "--userdir", str(home), "--datadir", str(home), "--strategy-path", str(home / "strategies"),
                      "--strategy", name(spec), "--timerange", "20210601-20220601", "--targeted-trade-amount", "5", "--minimum-trade-amount", "5"])
        with contextlib.suppress(SystemExit):
            main(["backtesting", "-c", str(home / "config.json"), "--userdir", str(home), "--datadir", str(home), "--strategy-path", str(home / "strategies"),
                  "--strategy-list", *map(name, specs), "--fee", str(cost), "--cache", "none", "--export", "trades"])
    load(root / KIND, cost)
    rows, book = [], load_backtest_stats(home / "backtest_results")["strategy"]
    for spec in specs:
        log = np.zeros((99999, 8))
        play(spec, np.zeros(1, int), log)
        mine = pd.DataFrame(log[(log[:, 1] != 0) & (log[:, 2] >= a) & (log[:, 2] < b)], columns=["coin", "way", "open", "close", "fill", "move", "paid", "entry"])
        mine["net"] = mine.move - mine.paid - cost * (1 + mine.fill / mine.entry)
        mine["key"] = pd.Series([f"{pairs[str(grid['coins'][int(i)])]} {HOURS[int(j)]}" for i, j in zip(mine.coin, mine.open)], dtype=str)
        real = pd.DataFrame(book[name(spec)]["trades"], columns=["pair", "open_date", "close_date", "profit_abs", "open_rate", "amount", "exit_reason"])
        real["key"] = real.pair + " " + real.open_date.astype(str).str[:19]
        real["net"] = real.profit_abs / real.open_rate / real.amount
        past = real.sort_values("open_date").groupby("pair")[["close_date", "exit_reason"]].shift().reindex(real.index)
        turn = real[(real.open_date == past.close_date) & (past.exit_reason == "stop_loss")]
        both = mine.merge(real, "outer", "key", suffixes=("", "_ft")).sort_values("key")
        # 止损那根里又反手：小时线原生按那根的开盘价成交，比止损还早，实盘做不到；粗筛等下一个判单点，是对的。从这一仓到同一个币下一笔对上为止，不算对不上
        lost, coin, loose = 0, "", False
        for key, good, back in zip(both.key, both.net.notna() & both.net_ft.notna(), both.key.isin(turn.key)):
            loose = back or loose and key[:-20] == coin and not good
            lost, coin = lost + (not good and not loose), key[:-20]
        rows.append(dict(规格=title(spec), 粗筛笔数=len(mine), 原生笔数=len(real), 止损当根反手=len(turn), 对不上=lost,
                         粗筛每笔=mine.net.mean() * 1e4, 原生每笔=real.net.mean() * 1e4, 单笔最大差=(both.net - both.net_ft).abs().max() * 1e4))
        both.to_csv(home / f"{name(spec)}.csv", index=False)
    print(pd.DataFrame(rows).round(3).to_string())


if __name__ == "__main__":
    os.nice(10)
    home, what, rest = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3:]
    home.mkdir(parents=True, exist_ok=True)
    if what == "data":
        build(home)
    elif what in ("check", "native"):
        wear(rest[0])
        shelter(home) if what == "native" else gather(home)
        check(home, rest[1:]) if what == "check" else native(home, [*map(parse, rest[2:])], int(rest[1]))
    else:
        raise SystemExit(__doc__)
