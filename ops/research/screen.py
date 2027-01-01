"""原生缺口：Freqtrade 只逐个验写好的策略，没有行情错开的随机对照和送检线。一类一道题，由旁边的跑满.py 考，这里管行情、信号、撮合、写策略和对账。
一类新料一个文件，叫料文件，写法见 wear。这里不放任何一类的信号，加一类不用改这里。
只读开发段，封存段和独立检验段既不下载也不读取。撮合口径与原生小时线回测一致，用 native 对账。
用法，根目录放仓库外：
  screen.py 根目录 data [料文件]               新市场给单独根目录和事前文件，只取开发月份。旧料仍用原三段。
  screen.py 根目录 check 料文件 [信号...]      查这一类的信号有没有用到以后的数据、实盘的历史够不够，不行就退出 1
  screen.py 根目录 native 料文件 段 规格...    把规格写成自包含策略，用原生回测跑第 0、1、2 段并逐笔对账，需要 freqtrade"""
import ast, collections, concurrent.futures as cf, dis, functools, hashlib, io, json, os, re, sys, tempfile, time, types, unicodedata, zipfile
import http.client, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from xml.etree import ElementTree
os.environ.update(dict.fromkeys(("OPENBLAS_NUM_THREADS", "VECLIB_MAXIMUM_THREADS"), "1"))  # 矩阵运算不另开线程，占多少核只由 WORKERS 定
import numpy as np, pandas as pd
try:
    from numba import njit
except ImportError:  # 官方镜像里没有，native 用不到它
    def njit(**_):
        return lambda f: f
LEGACY = (("2020-01-01", "2022-08-25"), ("2023-01-06", "2025-06-28"), ("2026-03-01", "2026-12-31"))
SITE, RATE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision", "https://fapi.binance.com/fapi/v1/fundingRate"

def calendar(sample):
    global SAMPLE, DEV, HOURS, MONTHS, DAYS, SEG, YEAR, DATA
    SAMPLE = sample
    DEV = (tuple(sample["开发区间"]),) if sample else LEGACY
    HOURS = pd.DatetimeIndex(np.concatenate([pd.date_range(a, b, freq="h", inclusive="left") for a, b in DEV]))
    # 边界落在月中时，只取在开发段内的日包，整月包连本机缓存也不读。
    days = HOURS[::24]
    counts = collections.Counter(days.to_period("M"))
    MONTHS = {str(m) for m, n in counts.items() if n == m.days_in_month}
    DAYS = {f"{d:%Y-%m-%d}" for d in days if f"{d:%Y-%m}" not in MONTHS}
    SEG = np.searchsorted(HOURS, [pd.Timestamp(a) for a, _ in DEV])
    YEAR = np.array([t.year for t in HOURS[::24]])
    DATA = {}


calendar(None)
SKIP = re.compile(r"(USDC|BTCDOM|DEFI|FDUSD|TUSD|BUSD|EUR|BLUEBIRD|FOOTBALL)USDT$|_")
FEE, SLIP, STOP, TOP, K, WARM = .0005, .0011, .25, 20, 199, 2494  # 每边手续费、每边滑点、硬止损、币池、随机对照份数、实盘启动拿几根小时线（原生在币安上最多给这么多，再多不让启动）
# 信号日以前 30 天和 7 天日均都满 1 亿 USDT 的币先用每边 9 基点。登记 4c69d5a 此档还没有样本。
# 其余档保留每边 16 基点。登记 4c69d5a 的 22 个成本值仅 2 个对应当时可入池的币，未满同档 20 个。
BIG, BIG_SLIP = 1e8, .0004
FEED = "ohlcvfp"  # 行情，一个字母一张 时间×币 的表：开高低收量、资金费、溢价
KIND, KEYS, TEXT = "", "", ""  # 接着哪一类料、它的字、料文件原文。由 wear 换
WORKERS = max(1, int(min(os.cpu_count() * .7, os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") * .7 / 1.5e9)))  # 留三成的核和内存，每个进程按 1.5 GB 算


PIPES = 40  # 下归档同时开几条线，recheck.py 也用它
SUMS = {}  # 列目录时按完整对象名记单段包的 MD5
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
        body = get(f"{SITE}?delimiter=/&prefix={urllib.parse.quote(prefix)}&marker={urllib.parse.quote(mark)}").strip()
        if not body or body.startswith((b"<Key>", b"<Prefix>")):
            body = b"<ListBucketResult>" + body + b"</ListBucketResult>"
        page = ElementTree.fromstring(body)
        out.extend(x.text for x in page.iterfind(f".//{{*}}{tag}") if x.text)
        for key in page.iterfind("{*}Key"):
            SUMS.pop(key.text, None)
        for obj in page.iterfind("{*}Contents"):
            key = obj.findtext("{*}Key")
            if match := re.fullmatch(r'("?)([0-9a-fA-F]{32})\1', obj.findtext("{*}ETag", "").strip()):
                SUMS[key] = match[2].lower()
            else:
                SUMS.pop(key, None)
        mark = page.findtext("{*}NextMarker") or None
    return out


def pack(root, key):
    """下一个包，核对校验和，读成表。下过的不再下。"""
    path = root / "raw" / re.split("monthly/|daily/", key)[1]
    if not path.exists():
        url = f"{SITE}/{urllib.parse.quote(key)}"
        body = get(url)
        if want := SUMS.get(key):
            got = hashlib.md5(body, usedforsecurity=False).hexdigest()
        else:
            got, want = hashlib.sha256(body).hexdigest(), get(url + ".CHECKSUM").decode().split()[0]
        if got != want:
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
    if hour:
        lost = DAYS.copy()
        if rows:
            day = pd.DatetimeIndex(pd.to_datetime(pd.concat(rows)[0], unit="ms")).floor("D")
            lost.update(f"{t:%Y-%m-%d}" for t in HOURS[::24].difference(day) if day.min() < t < day.max())
        if lost:
            rows += [pack(root, k) for k in ls(f"data/futures/um/daily/{kind}/{coin}/{hour}", "Key")
                     if k.endswith(".zip") and k[-14:-4] in lost]
    if not rows:
        return coin, None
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
            time.sleep(1)  # 连着问会被币安拒
            rows = json.loads(get(f"{RATE}?symbol={coin}&startTime={start}&endTime={end - 1}&limit=1000"))
            paid = pd.Series({pd.Timestamp(x["fundingTime"], unit="ms").floor("h"): float(x["fundingRate"]) for x in rows}, dtype=float)
            fee[coin] = fee[coin].fillna(paid.reindex(fee.index).where(alive[coin]))
    if (left := owed()).any(axis=None):
        raise ValueError("资金费没取到，不能当零：" + "，".join(f"{c} {left.index[left[c]][0]} 起缺 {left[c].sum()} 次" for c in left.columns[left.any()]))
    return fee


def prices(root):
    """只核区间标记，旧版未标日期的面板不能当成扩展后的行情。"""
    grid = np.load(root / "panel.npz")
    if json.loads(str(grid.get("sample", "null"))) != (SAMPLE or list(map(list, DEV))):
        grid.close()
        raise ValueError("行情与事前区间不符，请按登记区间另建目录")
    return grid


def build(root):
    """拼成 时间×币 的矩阵。缺的小时按原生做法用前收补平、成交量记零，资金费不许缺。"""
    if (root / "panel.npz").exists():
        prices(root).close()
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
    grid = {k: pd.DataFrame({c: bars[c][i] for c in coins}, dtype=float) for i, k in enumerate("ohlcv", 1)}
    grid["f"] = pd.DataFrame({c: t[2] for c, t in fund.items() if t is not None}, HOURS, coins, dtype=float)
    grid["p"] = pd.DataFrame({c: prem[c][4] for c in coins}, dtype=float)
    grid["mark_open"] = pd.DataFrame({c: t[1] for c, t in mark.items() if t is not None}, HOURS, coins, dtype=float)
    for a, b in blocks(len(HOURS)):
        last = grid["c"][a:b].bfill().notna()
        close = grid["c"][a:b].ffill().where(last)
        for k in "ohlc":
            grid[k].iloc[a:b] = grid[k][a:b].fillna(close)
        grid["v"].iloc[a:b] = grid["v"][a:b].fillna(0).where(close.notna())
        grid["f"].iloc[a:b] = settle(grid["f"][a:b].copy(), grid["v"][a:b])
    store(root, dict(grid, coins=coins, rank=rank[coins], candle=turn[coins].notna()))


def store(root, grid):
    with tempfile.TemporaryDirectory(prefix="重拼-", dir=root) as new:  # 和 prepare 一样整份换上，重拼途中别的进程读到的还是旧的整份
        grid = dict(grid, sample=json.dumps(SAMPLE or DEV, sort_keys=True))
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
    """取这一类的料，存成 根目录/<类>/料.npz，行情一个数不动。取数函数、原料文件夹和币没变就不再取。开发各段分开取，段和段不连。"""
    folder, coins = root / KIND / "料", prices(root)["coins"]
    folder.mkdir(parents=True, exist_ok=True)
    def sign():
        files = sorted((str(p.relative_to(folder)), p.stat().st_size, p.stat().st_mtime_ns) for p in folder.rglob("*") if p.is_file() and p.name[0] != ".")
        keys = (KEYS, code(["取数"]), files, coins.tolist())
        return hashlib.sha256(repr((*keys, DEV)).encode()).hexdigest()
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
    feed = root / KIND / "料.npz"
    return collections.ChainMap(np.load(feed), prices(root)) if feed.exists() else prices(root)


def blocks(n):
    return list(zip(SEG, [*SEG[1:], n]))


def ranks(turn):
    """股票、黄金、原油合约没有名次，不占别人的。"""
    turn = turn.copy()
    turn.loc[turn.index >= SINCE, [c for c in turn if c.split("/")[0].removesuffix("USDT") in STOCKS]] = np.nan  # 列名是 BTCUSDT，重算那边是 BTC/USDT:USDT
    return hourly_rank(turn)


# 信号区开始：native 会把这一段和用到的那一行原样抄进策略文件，两边算的是同一份代码
def hourly_rank(turn):
    """按此前三十个整天成交额排名。本小时有 K 线就排，零量也排，不能等到后来复牌再补名次。"""
    day = turn.index.floor("D")
    total = turn.groupby(day).sum(min_count=1).rolling(30, min_periods=1).sum().shift(1)
    return total.reindex(day).set_axis(turn.index).where(turn.notna()).rank(axis=1, ascending=False)


def roll(x, n):
    return x.rolling(n, min_periods=n)


def recent_gap(x, pool, traded, warm):
    """凡参与排名的币都查断报，保留上市前的报数。证明全场有料，只认当时在池且有成交的币。"""
    has = x.notna()
    gap = (pool & ~has & has.shift().rolling(72, min_periods=1).max().eq(1)).any(axis=1)
    present = (has & pool & traded).any(axis=1)
    return (gap | present.rolling(warm, min_periods=1).max().eq(0)).values, present.values


def basis(g, rank):
    g = g.copy()
    day = rank.index.floor("D")
    for k in g.keys() - set("ohlcvfp"):
        v = g[k].where(g[k] > 0)
        # 只看此前完整的在池日。首次有料前和全市场缺失日不进分母，后来缺失不能抹去早先信号。
        reported = (v.notna() & (rank <= 20)).any(axis=1).groupby(day).any()
        has = v.notna().groupby(day).any()
        want = has.cummax() & (rank <= 20).groupby(day).first()
        missing = (~has).where(want).where(reported, axis=0).rolling(30,min_periods=1).mean().shift()
        g[k] = v.mask(missing.ge(.2).reindex(day).set_axis(rank.index))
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
    """进场方向、带方向的强度和判反向退出用的双向信号。形状 币×决策时刻。flip 为 -1 就是反着做。"""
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
    go &= (low <= rank) & (rank <= high)
    reverse = (go * np.where(s > 0, 1, -1)).astype(np.int8)
    return np.where(side * s >= 0, reverse, 0), s, reverse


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


def stamp(root):
    """信号矩阵是用哪版公式、哪份数据算的。改了公式或数据就要重算。"""
    used = [sorted(letters([name]) & set(KEYS)) for name in SIG]  # 每个信号的断报掩码也在矩阵里
    sign = hashlib.sha256(repr((ruler(root), code(list(SIG)), KEYS, used)).encode())
    sign.update((root / "panel.npz").read_bytes())
    if KIND:  # 取数缓存的 sign 含文件时间，时间变但实际数据没变，原回执仍可核
        with np.load(root / KIND / "料.npz") as raw:
            for k in KEYS: sign.update(raw[k].tobytes())
    return sign.hexdigest()


def prepare(root):
    """在临时目录里算完，再整份换上，签名最后换。重建途中别的进程读到的还是旧的整份，不会把没算到的零当成没信号、记成考过。"""
    sign = stamp(root)
    with tempfile.TemporaryDirectory(prefix="重算-", dir=root / KIND) as new:
        press(root, Path(new))
        Path(new, "signal.txt").write_text(sign)
        for part in ("price.npz", "signal.npy", "signal.txt"):
            Path(new, part).replace(root / KIND / part)


def estimated(candles):
    """止损步长只取本段已收盘线和成交当时的开盘价，跨月保留。估计值不是交易所历史规则。"""
    from freqtrade.data.btanalysis import get_tick_size_over_time
    get_tick_size_over_time(candles)
    when = candles.date + pd.Timedelta(hours=1)
    opening = candles.open_count.set_axis(candles.date).reindex(when)
    digits = np.fmax(candles.max_count.fillna(0).cummax().values, opening.values)
    return pd.Series(1 / 10 ** digits, index=when)


def thick(turn):
    """此前三十个整天和近七天日均成交额都满 BIG 的小时。只看三十天，拉过盘又冷下来的也算大币。不看当天。上市不满三十天，缺的日子算零。"""
    day = turn.index.floor("D")
    long, short = (turn.groupby(day).sum().rolling(n, min_periods=1).sum().shift(1) / n >= BIG for n in (30, 7))
    return (long & short).reindex(day).set_axis(turn.index)


def press(root, new):
    """把小时线压成决策格上的开盘、极值和资金费，止损那一格再回到小时线找触发的那根。"""
    grid = panel(root)
    close = grid["c"]  # npz 按整张解包，不能每个币再读一遍。
    n, c = close.shape
    np.lib.format.open_memmap(new / "signal.npy", "w+", np.float32, (len(SIG), len(AXES["回看"]), 2, c, n // STEP))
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
    ret = pd.concat([np.log(pd.DataFrame(close[a:b])).diff().rolling(336, min_periods=168).std() for a, b in blocks(n)])
    big = pd.concat([thick(pd.DataFrame(grid["v"][a:b] * close[a:b], HOURS[a:b])) for a, b in blocks(n)]).values[::STEP].T
    first, tick = np.isin(np.arange(n // STEP), SEG // STEP), np.ones((c, n))
    for a, b in blocks(n):
        for i in range(c):
            bars = dict(open=o[i, a:b], high=h[i, a:b], low=l[i, a:b], close=close[a:b, i])
            if not all(np.isnan(x).all() for x in bars.values()):
                tick[i, a:b] = estimated(pd.DataFrame(dict(date=HOURS[a:b], **bars))).values
    # 同原生策略，只停依赖缺报字段的入场。各开发段单独回看，不能跨断档。
    lack = np.zeros((len(SIG), n // STEP), bool)
    cover = np.ones_like(lack)
    pool, traded = grid["rank"] <= TOP, grid["v"] > 0
    for k in KEYS:
        if k in grid:
            x = pd.DataFrame(grid[k])
            parts = [recent_gap(x.iloc[a:b], pool[a:b], traded[a:b], WARM) for a, b in blocks(n)]
            gap, present = (np.concatenate(v)[::STEP] for v in zip(*parts))
            for i, name in enumerate(SIG):
                if k in letters([name]):
                    lack[i] |= gap
                    cover[i] &= present & ~gap
    np.savez(new / "price.npz", lack=lack, cover=cover, big=big, o=o, h=h, l=l, f=f, vol=ret.values[::STEP].T, tick=tick[:, ::STEP], rank=np.nan_to_num(grid["rank"][::STEP].T, nan=99),
             low=block(l, np.minimum), high=block(h, np.maximum), first=first)


def check(root, names):
    """新信号能不能照搬到实盘。实盘那一刻只有最近 WARM 根，拿这一截重算，最后一根要和整段算的一样；用到以后的数据、要更长的历史，都会对不上。"""
    grid, bad = panel(root), False
    if "candle" not in grid:
        raise ValueError("旧行情无法区分补齐和真实零量，先用 data 重拼行情")
    grid = {k: grid[k] for k in (*FEED, *KEYS, "coins", "rank", "candle")}
    def cut(start, end, live=False):
        frame = lambda k: pd.DataFrame(grid[k][start:end], HOURS[start:end], grid["coins"])
        return basis({k: frame(k) for k in FEED + KEYS}, ranks(frame("v").where(frame("candle")) * frame("c")) if live else frame("rank"))
    seen = []
    for a, b in blocks(len(HOURS)):  # 除了隔四千根查一处，还站到每四千根里最大那一跳的前一根，只在大涨大跌才偷看的也跑不掉
        jump = pd.DataFrame(np.log(grid["c"][a:b])).diff().abs().where(grid["rank"][a:b] <= TOP).max(axis=1).fillna(0).values
        ends = [*range(b - 15, a + WARM, -4000), *(x + int(jump[x - a:x - a + 4000].argmax()) for x in range(a + WARM, b - 15, 4000))]
        if b - a <= WARM:
            # 短段也能查出前视，但不能替满窗取证。
            ends = [b - 15, a + int(jump.argmax())]
            seen.append((a, cut(a, b), {end: cut(a, end, True) for end in ends if end > a}))
            continue
        # 全场缺 K 的抽查点退到上一根有名次的，仍须有完整预热，且不跨段。
        ranked = a + WARM + np.flatnonzero((grid["rank"][a + WARM - 1:b - 1] <= TOP).any(axis=1))
        if len(ranked):
            # 排名从段末才恢复时，取本段第一个能和下一根对照的时刻。
            ends = {ranked[max(i - 1, 0)] for i in ranked.searchsorted(ends, side="right")} or {ranked[0]}
            seen.append((a, cut(a, b), {end: cut(end - WARM, end, True) for end in sorted(ends)}))
    if not seen:
        raise ValueError("预热后没有可比的在池币，无法核对信号")
    for name in names or SIG:
        _, level, make = SIG[name]
        errors = []
        for n in AXES["回看"]:
            overlap = mismatch = infinite = False
            with np.errstate(all="ignore"):
                for a, whole, parts in seen:
                    long = standard(make(whole, n), level, whole.pool)
                    for end, p in parts.items():
                        pool = grid["rank"][end - 1] <= TOP
                        for i, (x, y) in enumerate(zip(long, standard(make(p, n), level, p.pool))):
                            left, right = x.values[end - 1 - a, pool], y.values[-1, pool]
                            infinite |= np.isinf(left).any() or np.isinf(right).any()
                            if not np.allclose(left, right, atol=.02, rtol=0, equal_nan=True):
                                mismatch = True
                            if end - a >= WARM:
                                # 满窗的强度或非并列名次才可比，两边全空不能算对。
                                overlap |= np.isfinite(left).any() if i == 0 else left[np.isfinite(left)].any()
            if infinite or mismatch or not overlap:
                errors.append(f"{'对不上' if infinite or overlap else '不可核验'}，回看 {n} 小时")
        print(name, "，".join(errors) or "对得上", flush=True)
        bad |= bool(errors)
    sys.exit(bad)


def block(x, op):
    """每个决策格（决策后第一根到下一次决策）里的极值，只用来跳过不会触发止损的格。"""
    return op.reduceat(np.c_[x, x[:, -1:]], np.arange(1, x.shape[1] + 1, STEP), axis=1)


@njit(cache=True)
def replay(e, s, plans, spin, rank, o, h, l, f, at, paid_at, vol, tick, low, high, first, cost, days, log, cover, reverse, band, paired):
    """逐笔撮合。spin 是每份对照整体错开的格数：同样的信号，换成另一时刻同名次的行情，撞仓只借同档最近的空位，0 是真题。
    对照沿用真题的进出规则，实际笔数随行情和缺料而变。log 非空时记真题逐笔。返回逐日净收益、笔数和毛利净利、同档占满跳过数和逐日净持仓格数、每天开几笔。
    plans 每行是一种出场和持有小时，一次扫完。
    cost 是 币×格 的每边成本，进出两边都按信号那个币、信号那一刻取。对照也取原信号的，两边成本一样，比出来的不掺成本差。"""
    c, n = e.shape
    size, line = (len(spin), len(plans)), 0
    out, stat = np.zeros((*size, days)), np.zeros((*size, 4 + days))
    seen = np.zeros((*size, days), np.uint8)
    # 对照只错开进场行情。持仓连续走下去，不能把断料两头的价格拼成一根。
    ix, cells, count = np.full(n, -1, np.int64), np.empty(n, np.int64), 0
    for t in range(n):
        if not cover[t]: continue
        for i in range(c):
            if rank[i, t] <= TOP and np.isfinite(vol[i, t]):
                ix[t], cells[count] = count, t
                count += 1
                break
    # 两条时间线都只能走到各自的段尾。分段在开考前已定，不能用后面的行情或止损判断。
    remaining = np.zeros(n, np.int64)
    for t in range(n - 2, -1, -1):
        if not first[t + 1]: remaining[t] = remaining[t + 1] + 1
    # 真题保持逐币顺序，便于原生逐笔对账。对照按时间先到先占，换名次也不能在同一个币上叠仓。
    by_coin, by_time = np.nonzero(e), np.nonzero(e.T)[::-1]
    # 对照同档已满时，标记它错过的原币和原信号时刻。仅这份对照重放相应的真题。
    skipped = np.full(e.shape, -1, np.int32)
    for k, q, again in np.ndindex(len(spin), len(plans), 2 if len(paired) else 1):
        if again and not stat[k, q, 3]: continue
        shift = 0 if again else spin[k]
        daily = paired[k] if again else out[k, q]
        totals = np.zeros(4 + days) if again else stat[k, q]
        leave, hold = plans[q]
        span = ((1, 2, 3, 3, 2)[leave] * hold + STEP - 1) // STEP  # 按出场规则最多持有几格
        free = np.zeros((3 * c, 2), np.int64)  # 原时刻的信号币，错位时刻的信号币、成交币
        head, direction = np.full(2 * c, n), np.zeros(2 * c, np.int64)
        coins, times = by_time if shift else by_coin
        for i, t in zip(coins, times):
            if again and skipped[i, t] == k: continue
            pos = int(e[i, t] > 0)
            if t < free[i, pos]: continue
            if shift:
                if ix[t] < 0: continue
                slot = ix[t] + (shift * count + n - 1) // n
                j, lap = cells[slot % count], n if slot >= count else 0
                def occupied(x):
                    return (j + lap < free[c + x, pos] or
                            lap and j + min(remaining[t], remaining[j], span - int(direction[x] != pos)) >= head[x])
                if occupied(i): continue
                # 按实际币遍历，并列也各有一席。只看决策时已知的名次、预热及占用。
                want, d, best_rank, present = rank[i, t], -1, (TOP + 1., TOP + 1.), False
                for coin in range(c):
                    r = rank[coin, j]
                    if not band[0] <= r <= band[1] or not np.isfinite(vol[coin, j]): continue
                    if int(r) == int(want): present = True
                    if occupied(c + coin): continue
                    key = abs(r - want), r
                    if key < best_rank: d, best_rank = coin, key
                    if r == want: break
                if not present: continue
                if d < 0:
                    skipped[i, t] = k
                    totals[3] += 1  # 同档占满只跳过这一笔，不跨档、不叠仓。
                    continue
            else:
                j, d, lap = t, i, 0
            if np.isnan(vol[d, j]) or np.isnan(at[d, j]): continue
            begin, way, day, a = t, float(e[i, t]), t // 3, j * STEP + 1
            side, entry, paid = cost[i, t], at[d, j], 0.
            stop, unit = entry * (1 - way * STOP), np.rint(1 / tick[d, j])
            whole = np.rint(stop * unit)
            stop = (whole if way * (whole / unit - stop) >= 0 else whole + way) / unit  # 做多向上取整、做空向下，浮点尾差也照原生算
            best, price, wide = way * entry, entry, vol[d, j] * hold ** .5
            if not lap:
                for x in (i, c + d):
                    if head[x] == n: head[x], direction[x] = j, pos
            daily[day] -= side
            totals[0] += 1
            if line < len(log) and not spin[k]:
                log[line] = np.array((i, way, a, 0, 0, 0, 0, price))
                line += 1
            while True:
                day, a = t // 3, j * STEP + 1
                if t > begin:
                    price = at[d, j]
                    move, best = way * (price / entry - 1), max(best, way * price)
                    if (t - begin >= span or leave == 1 and not s[i, t] * way > 0
                            or leave == 2 and reverse[i, t] == -way and not np.isnan(vol[d, j])
                            or leave == 3 and best - way * price >= wide * entry
                            or leave == 4 and (move >= 1.5 * wide or move <= -.75 * wide)):
                        daily[day] -= side * price / entry
                        totals[1] += move
                        totals[2] += move - paid - side - side * price / entry
                        if line < len(log) and not spin[k]:
                            log[line - 1, 3:7] = np.array((a, price, move, paid))
                        # 按信号平仓的同一格只许反手。
                        delay = 0
                        break
                go = remaining[t] > 0 and remaining[j] > 0 and not np.isnan(at[d, j + 1])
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
                totals[4 + day] += way * (1. if go and not hit else (last - a) / STEP)
                paid += burn
                daily[day] += way * (fill - price) / entry - burn
                if hit or not go:
                    move = way * (fill / entry - 1)
                    daily[day] -= side * fill / entry
                    totals[1] += move
                    totals[2] += move - paid - side - side * fill / entry
                    if line < len(log) and not spin[k]:
                        log[line - 1, 3:7] = np.array((last, fill, move, paid))
                    delay = 1
                    break
                t += 1
                j += 1
            if not again: seen[k, q, begin // 3] += 1
            free[i, pos], free[i, 1 - pos] = t + 1, t + delay
            for x in (i, c + d):
                free[c + x, pos], free[c + x, 1 - pos] = j + lap + 1, j + lap + delay
    return out, stat, seen


MIN = (100, 40)  # 最少笔数和进场天数
AXIS = {"进场": ENTER, "出场": LEAVE, **AXES}  # 一个规格是 信号名加顺或逆，再接这几样的档位序号，写出来像 水库顺_1_0_2_3_0_0


def load(den, cost):
    grid = np.load(den / "price.npz")
    DATA.update({k: grid[k] for k in grid.files}, z=np.load(den / "signal.npy", mmap_mode="r"), at=grid["o"][:, 1::STEP].copy(), paid_at=grid["f"][:, ::STEP].copy(), cost=np.where(grid["big"], FEE + BIG_SLIP, cost))


def pose(spec):
    """照这道题摆好 fight 要的东西：进场、强度、有料的格、断报的格、反向信号和名次范围。不看收益。"""
    word, enter, _, back, _, coin, side = spec
    sig, d = NAMES.index(word[:-1]), DATA
    z = d["z"][:, back]
    band = ((1, TOP), (1, 5), (6, TOP))[coin]
    way, s, reverse = signal(enter, 1 - 2 * (word[-1] == "逆"), *z[sig], z[0, 0], d["rank"], *band, (0, 1, -1)[side])
    e = np.where(d["lack"][sig], 0, way)  # 断报和单边限制只挡开仓，反向信号仍可平仓。
    return e, s, d["cover"][sig] if "cover" in d else None, d["lack"][sig], reverse, band


def play(spec, spin, log=np.zeros((0, 8)), paired=np.zeros((0, 0))):
    """跑一个规格。返回的和 replay 一样，少出场那一维。传入 paired 时，撞仓的行写同样跳过这些信号的真题逐日净收益。"""
    e, s, *more = pose(spec)
    return [x[:, 0] for x in fight(e, s, [(spec[2], AXES["持有"][spec[4]])], spin, log, *more, paired)]


def btc_days(root):
    """进场 UTC 日只看前一天结束时已收盘的连续 200 日，小时缺口的补价不能作日收盘。"""
    dates = HOURS[::24]
    try:
        with prices(root) as panel:
            i, = np.flatnonzero(panel["coins"] == "BTCUSDT")
            close = panel["c"][23::24, i]
            valid = panel["candle"][23::24, i] & np.isfinite(close) & (close > 0)
            daily = pd.Series(np.where(valid, close, np.nan), index=dates)
    except (OSError, KeyError, ValueError, IndexError, zipfile.BadZipFile):
        return pd.Series(np.nan, index=dates)
    side = np.sign(daily - daily.rolling("200D", min_periods=200).mean())
    return side.shift(freq="D").reindex(dates)


def btc_groups(root, log, count):
    """只拆真题。净额除以每笔入场金额，扣两边费用、滑点和实际资金费，与 replay 同口径。"""
    groups = {name: {"笔数": 0, "每笔净基点": None} for name in ("上方", "下方", "持平", "查不到")}
    if len(log) < count or not (log[:count, 7] > 0).all():
        groups["查不到"]["笔数"] = int(count)
        return groups
    coin, _, hour, _, fill, move, paid, entry = log[:count].T
    hour = hour.astype(int)
    cost = np.broadcast_to(DATA["cost"], DATA["rank"].shape)[coin.astype(int), hour // STEP]
    net = (move - paid - cost - cost * fill / entry) * 10000
    side = btc_days(root).to_numpy()[hour // 24]
    for name, mask in zip(groups, (side > 0, side < 0, side == 0, np.isnan(side))):
        if mask.any():
            groups[name] = {"笔数": int(mask.sum()), "每笔净基点": float(net[mask].mean())}
    return groups


def span(spec):
    """这道题有数的天数。考前算，不看收益。"""
    days = int(able(*pose(spec)[1:4]).reshape(-1, 3).any(1).sum())
    if SAMPLE:
        events = getattr(OWN, "独立日数", None)
        if type(events) is not int or not 0 < events <= len(YEAR):
            raise ValueError("新市场需先按开发区间登记独立日数")
    return days


def able(s, cover=None, lack=None):
    """有数的格。滞后指标只要算得出就算，不看有没有达到进场线。每段预热后，有原料但没事件的格也保留。"""
    valid = ((DATA["rank"] <= TOP) & np.isfinite(DATA["vol"]) & np.isfinite(s)).any(0)
    if lack is not None: valid[lack] = False
    if cover is not None:
        starts = np.flatnonzero(DATA["first"])
        for a, b in zip(starts, (*starts[1:], len(valid))):
            valid[a:b] |= cover[a:b] & np.logical_or.accumulate(valid[a:b])
    return valid


def fight(e, s, plans, spin, log=np.zeros((0, 8)), cover=None, lack=None, reverse=None, band=(1, TOP), paired=np.zeros((0, 0))):
    """把行情和成本接到撮合上。"""
    if len(paired):
        if len(plans) != 1 or paired.shape != (len(spin), len(YEAR)): raise ValueError("逐份配对只考一个规格")
        paired.fill(0.)
    cost = np.array(np.broadcast_to(DATA["cost"], e.shape), float)
    return replay(e, s, np.array(plans), spin, *(DATA[k] for k in ("rank", "o", "h", "l", "f", "at", "paid_at", "vol", "tick", "low", "high", "first")), cost, len(YEAR), log, able(s, cover, lack), e if reverse is None else reverse, band, paired)


def tval(x):
    return x.mean(-1) / np.maximum(x.std(-1), 1e-12) * x.shape[-1] ** .5


def ruler(root):
    """尺子的摘要：打分用到的函数和常数，加开高低收量、资金费、溢价和名次。只加新料不算变。"""
    grid, tree = prices(root), {x.name: ast.get_source_segment(SOURCE, x) for x in ast.parse(SOURCE).body if isinstance(x, ast.FunctionDef)}
    text = repr((STOP, TOP, K, MIN, AXES, STEP, WARM, BIG)) + "".join(tree[k] for k in (
        "hourly_rank", "roll", "recent_gap", "basis", "standard", "signal", "feature", "block", "estimated", "thick", "press", "replay", "pose", "play", "able", "fight", "tval"))
    return hashlib.sha256(text.encode() + b"".join(grid[k].tobytes() for k in (*FEED, "rank", "mark_open"))).hexdigest()[:8]


def nest(root):
    return f"每边{(FEE + BIG_SLIP) * 1e4:g}和{(FEE + SLIP) * 1e4:g}-{ruler(root)}"


def shelter(root):
    """这把尺子的成本和这一类的结果目录。行情缺表就先重拼，料没取过就先取，信号矩阵过期就先重算；成本、打分或行情一变就换目录从头跑，旧成绩不混用。"""
    keys = set(prices(root).files)
    if set(FEED) - keys or ("coins" in keys and {"mark_open", "candle"} - keys):
        build(root)
    if KIND:
        gather(root)
    den = root / KIND
    if not (den / "signal.txt").exists() or (den / "signal.txt").read_text() != stamp(root):
        prepare(root)
    home = den / nest(root)
    home.mkdir(parents=True, exist_ok=True)
    return FEE + SLIP, home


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
    """只跟随外部引用和 SIG 的常量键，同名的形参、局部变量不引入别的料。"""
    # Python 3.12 会内联推导式，同一行可以既有局部 SIG 又有全局 SIG。逐次看编译器认定的全局读取。
    def external(code):
        for op in dis.get_instructions(code):
            if isinstance(op.argval, types.CodeType):
                yield from external(op.argval)
            elif op.opname in ("LOAD_GLOBAL", "LOAD_NAME"):
                yield op.positions.lineno, op.positions.col_offset, op.argval
    tree = ast.parse(part)
    loads = set(external(compile(tree, "<signal>", "exec")))
    refs = {name for _, _, name in loads}
    keys = {(x.value.lineno, x.value.col_offset): x.slice for x in ast.walk(tree)
            if isinstance(x, ast.Subscript) and isinstance(x.value, ast.Name) and x.value.id == "SIG"}
    for line, col, name in loads:
        if name != "SIG": continue
        key = keys.get((line, col))
        if isinstance(key, ast.Name):
            if (key.lineno, key.col_offset, key.id) in loads:
                key = ast.Constant(getattr(OWN, key.id, None))
            else:  # 立即调用的简单 lambda 可以直接认出传入的常量。
                for call in ast.walk(tree):
                    if not isinstance(call, ast.Call) or not isinstance(f := call.func, ast.Lambda) or key not in ast.walk(f.body): continue
                    if any(isinstance(n, (ast.Lambda, ast.NamedExpr, ast.comprehension)) for n in ast.walk(f.body)): break
                    if any(isinstance(arg, ast.Starred) for arg in call.args): break
                    key = dict(zip((p.arg for p in f.args.posonlyargs + f.args.args), call.args)).get(key.id)
                    break
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            raise ValueError('认不出信号依赖，请直接写 SIG["信号名"]')
        refs.add(key.value)
    return refs


def rationale(text):
    return re.sub(r"[\W_]", "", text or "")


def check_samples(kind, own, records):
    """换目录时数据摘要会变。先核对原登记，再取开发行情和信号。"""
    sample = getattr(own, "新市场", None)
    calendar, peers = sample, []
    for name, row in records:
        if not isinstance(row, dict):
            continue
        old = row.get("新市场")
        if not old and not sample:
            continue
        # 再开只延长本题的尾日。同市场其他题沿用首次登记，不能拿补过的日期当新起点。
        original = dict(old, 开发区间=row["原开发区间"]) if old and "原开发区间" in row else old
        if name == kind:
            if not old or not sample:
                raise ValueError("旧题不能重新划分日期")
            if old == sample:
                calendar = original
                continue
            # 仅原题获准再开时可补齐预留空档。原独立段不能后移。
            if (row.get("再开") and old["市场"] == sample["市场"]
                    and old["检验区间"] == sample["检验区间"]
                    and old["开发区间"][0] == sample["开发区间"][0]
                    and old["开发区间"][1] < sample["开发区间"][1]
                    and row.get("同批", {}).get(kind, [row.get("题"), row.get("理")]) == [own.题, own.理]):
                calendar = original
                continue
            raise ValueError("旧题不能重新划分日期区间")
        if old and sample and old["市场"] == sample["市场"]:
            peers.append(original)
            # 同批每份回执都列全批题目，本题自身不算换名。仍逐条核对登记与再开资格。
            if kind in row.get("同批", {}) and row["同批"] == {k: list(v) for k, v in getattr(own, "同批", {}).items()}:
                continue
        if old != sample:
            for label, why in row.get("同批", {name: [row.get("题"), row.get("理")]}).values():
                if label == getattr(own, "题", None) or why and rationale(why) == rationale(getattr(own, "理", None)):
                    raise ValueError("同料考过，不能改名换区间重考")
    # 只挪一个月也会改变数据摘要，换持有期就会漏计已考题数。
    if any(other != calendar for other in peers):
        raise ValueError("同一新市场已有登记区间，开发和检验日期须一致")
    return calendar


def sample_for(kind, own):
    """先分样本再取整月包。不得把已留作独立检验的月份挪回开发。"""
    if not hasattr(own, "新市场"):
        return None
    sample = own.新市场
    if not isinstance(sample, dict) or set(sample) != {"市场", "开发区间", "检验区间"} or not isinstance(sample["市场"], str) or not sample["市场"].strip():
        raise ValueError("新市场需要名称、开发区间、检验区间")
    dev, test = sample["开发区间"], sample["检验区间"]
    for period in (dev, test):
        if not isinstance(period, list) or len(period) != 2 or not all(isinstance(x, str) and re.fullmatch(r"[0-9]{4}-(0[1-9]|1[012])-01", x) for x in period):
            raise ValueError("新市场区间用两个 UTC 月首日期")
        a, b = period
        if a >= b or a < "2023-01-01" and b > "2022-09-01":
            raise ValueError("新市场区间为空、倒序或碰到封存")
    if dev[1] > test[0] or dev[1] > pd.Timestamp.now("UTC").date().isoformat():
        raise ValueError("开发区间必须已经结束且早于独立检验")
    old = json.loads(Path(__file__).with_name("登记.json").read_text())["开发"]
    check_samples(kind, own, old.items())
    return sample


def wear(path, text=None):
    """接上一类料，换掉先前那类。一类一个文件，文件名就是类名，只用字，不带数字、空格和下划线。入库的放旁边的 料/，没到能送的留本机 策略库/料/，进池的不清数，等合成。几类同时写，各写各的文件。里面要有：
      from screen import np, pd, flat, single
          用到什么引什么。公式和「实盘」只能用信号区那几个函数、np、pd 和这个文件自己的，它们要抄进策略文件。
      源 = "域名和路径，或链、合约和事件。不写密钥、令牌或节点 IP。"
      理 = "谁付钱或谁先知道，之后为什么涨或跌。"
      谁付钱 = "到期要交货的空头，合同义务。没有义务的照样能考，写成：急着用钱的持币人，推断。"
      为何还付 = "合约每季照样到期，空头每次都得买回。"
      原始凭据 = "https://example.com/规则页"
      当时可见 = "结算时刻前一日已公布。"
      按量成交 = "每次 0.01 ETH，之前五分钟穿价至少 0.05 ETH。"
      题 = "信号名顺_1_0_1_2_0_0"
          这一类只考这一道，照「理」写，开考前写死，没看过成绩。信号名后面写顺或逆，再接 AXIS 里六样的档位序号：进场、出场、回看、持有、币、方向。
      新市场 = {"市场": "市场名", "开发区间": ["2023-01-01", "2026-01-01"], "检验区间": ["2026-01-01", "2027-01-01"]}
          仅新市场填写，同一市场共用一套区间，整月 UTC 左闭右开，后段只登记。开发前单独建目录，data 时传同一文件。
          原题写有「再开」才由研究者补齐缺失日期或延长开发尾日，至多到原检验起日，其他日期不变。
      独立日数 = 177
          事前按开发区间去重的事件日，至少 40 个。识别率另按预热后有数的日历天算，没事件的日子填常数才算有数，留空算断料。
          同料、同进出时刻都没考过别的题，要 571 个有数的日历天，不是 571 个事件日。考过的题越多，要得越多。
      发布 = 24
          这份料几小时出一次，不写当 24。成绩好得不像真的，跑满.py 把料整体推迟这么久再考一遍，查取数有没有填早。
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
    sample = sample_for(kind, own)
    if sample != SAMPLE:
        calendar(sample)
    KIND, KEYS, TEXT, OWN, PARTS, LINES = kind, keys, text, own, base | parts, dict(first + lines)
    words.cache_clear()  # SIG[常量] 的键随料文件变。
    SIG = {"动量": SIG["动量"], **own.SIG}
    NAMES = list(SIG)
    plain = lambda x: x.isidentifier() and "_" not in x and unicodedata.normalize("NFKC", x) == x  # Python 会把名字归一，归一以后变了样就读不到
    wrong = {"类名只能用字": [kind] * (not plain(kind) or bool(re.search(r"\d", kind))), "字要一个汉字一张表，不能重": [keys] * (not plain(keys) or keys.isascii() or len(set(keys)) < len(keys) or any(k < "\x80" for k in keys)),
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
        self.book, self.extra, self.asked, self.pause, self.lack, self.sure, self.kept = {{}}, {{}}, 0, 0, False, {{}}, {{}}
        self.ends, self.candles = {{}}, {{}}
        if config.get("runmode") not in (RunMode.LIVE, RunMode.DRY_RUN):  # 回测和前视检查
            self.startup_candle_count = 0  # 预热不足处信号本来就是空值，和粗筛同一起点

    def bot_start(self, **kwargs):
        # 原生补线后，缺报和交易所实报的零量已无法区分。只记缓存里原报的时间，不改行情。
        if self.config["runmode"] not in (RunMode.LIVE, RunMode.DRY_RUN):
            return
        from freqtrade.exchange import Exchange
        from weakref import ref
        owner = ref(self)
        process = getattr(Exchange._process_ohlcv_df, "native", Exchange._process_ohlcv_df)
        def record(ex, pair, timeframe, c_type, ticks, cache, *args, **kw):
            bot = owner()
            watch = bot and cache and timeframe == "1h" and c_type == "futures"
            existing = watch and not ex.klines((pair, timeframe, c_type), copy=False).empty
            df = process(ex, pair, timeframe, c_type, ticks, cache, *args, **kw)
            # 只认策略主缓存，币表另取的短行情不改实报。原生补线后只保留缓存内时间。
            if watch and (not hasattr(bot.dp, "ohlcv") or bot.dp.ohlcv(pair, timeframe, copy=False, candle_type=c_type) is df):
                seen = pd.to_datetime([r[0] for r in ticks if pd.notna(r[4]) and pd.notna(r[5])], unit="ms", utc=True).floor("h")
                old = bot.candles.get(pair)
                if existing and old is not None: seen = old.union(seen)
                bot.candles[pair] = pd.DatetimeIndex(df.date[df.date.isin(seen)])
                if pair in bot.ends and not bot.candles[pair].equals(old): del bot.ends[pair]
            return df
        record.native = process
        Exchange._process_ohlcv_df = record

    def informative_pairs(self):
        return [(p, "1h", k) for p in self.dp.current_whitelist() for k in ("funding_rate", "premiumIndex")]

    def invalidate_board(self):
        self.book.clear()
        self.process_only_new_candles = False  # 横截面变了，原生只在这一轮重算各币已分析过的同一根

    def bot_loop_start(self, current_time, **kwargs):
        """跟着原生收完的最后一根取新料。取不到就暂停进场，平仓照常。被限流就停到对方给的时间。"""
        if not "{more}" or self.config["runmode"] not in (RunMode.LIVE, RunMode.DRY_RUN):
            return
        self.process_only_new_candles = self.config.get("process_only_new_candles", super().process_only_new_candles)
        if time.time() < self.pause:
            return
        hour, pairs = 3600000, self.dp.current_whitelist()
        previous, self.ends = self.ends, {{q: int(d.date.iloc[-1].timestamp() * 1000) for q, d in zip(pairs, map(self.dp.get_pair_dataframe, pairs)) if len(d)}}
        last = max(self.ends.values(), default=0)
        if last == self.asked:
            if self.ends != previous:  # 有币的 K 线迟到，原料已取过
                self.invalidate_board()
            return
        retry = not self.asked and bool(self.book)
        self.asked, until = last, time.time() + 20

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

        def own(pair):
            """这一类新料。怎么取是上面的「实盘」，这里只管问一次、分给各币。从来没有这个币的不挡别的；没问到就留着旧的，这一刻谁都不开，歇一分钟再问。"""
            return self.fresh.get(pair, old.get(pair, {{}}))

        keys, old = FILES[料类], self.extra.get(料类, {{}})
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
                self.sure.update({{(k, q): last for k in keys if k not in has}})
        except Exception as e:  # 料出什么错都只是不开新仓，不能带倒主循环
            print(f"{{料类}} 没取到：{{type(e).__name__}} {{e}}")
            self.asked, self.pause, self.fresh = 0, max(self.pause, time.time() + 60), {{}}
        self.extra[料类] = {{q: own(q) for q in pairs}}
        with open(f"{{self.config['user_data_dir']}}/{{料类}}.csv", "a") as note:  # 收线时看到的数，留着和归档逐根核对
            for q, x in self.extra[料类].items():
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
        live, clock = self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN), [int(t.timestamp() * 1000) for t in index]
        def extra(k):
            """新料：回测读 native 写好的文件，实盘读 bot_loop_start 取来的。"""
            if not live:
                return pd.read_feather(f"{{self.config['datadir']}}/{{k}}.feather").set_index("date").reindex(index=index, columns=pairs)
            data = self.extra.get(料类, {{}})
            return pd.DataFrame({{q: [data.get(q, {{}}).get(t, {{}}).get(k, np.nan) for t in clock] for q in pairs}}, index)
        def none(k):
            return [self.sure.get((k, q)) == clock[-1] for q in pairs]
        # 独验和本机都读原生小时线，不再另存一份是否有线的表。
        for q in turn.columns[turn.notna().any()]:
            if not live:
                from freqtrade.misc import pair_to_filename
                path = f"{{self.config['datadir']}}/futures/{{pair_to_filename(q)}}-1h-futures.feather"
                raw = pd.read_feather(path, columns=["date", "close", "volume"])
                self.candles[q] = raw.date[(raw.close * raw.volume).notna()]
            if q in self.candles:
                if live: self.candles[q] = self.candles[q].intersection(index)
                turn.loc[~index.isin(self.candles[q]), q] = np.nan
        rank = hourly_rank(turn)
        more = {{k: extra(k) for k in "{more}"}}
        p = basis(dict(bars, **more, f=table("funding_rate", "open").reindex(index), p=table("premiumIndex", "close").reindex(index)), rank)
        lack, traded = np.zeros(len(index), dtype=bool), p.v > 0
        for x in more.values():
            lack |= recent_gap(x, p.pool, traded, {warm})[0]
        # 原生有这根、料没有，就算没取到，谁都不开；只放过问清了确实没有的。三天内有过又断掉的，问清了也停，和粗筛一样。
        self.lack = live and (lack[-1] or any(((p.pool & x.isna()).iloc[-1] & ~np.array(none(k))).any() for k, x in more.items()))
        pick = np.isin(index.hour, (0, 8, 16))
        def score(name, n):
            _, level, make = SIG[name]
            with np.errstate(all="ignore"):
                return [x.values[pick].T for x in standard(make(p, n), level, p.pool)]
        z, r = score("{sig}", {back})
        way, s, reverse = signal({enter}, {flip}, z, r, {mom}, np.nan_to_num(rank.values[pick].T, nan=99), {low}, {high}, {side})
        vol = p.r.rolling(336, min_periods=168).std().values[pick].T
        reverse = np.where(np.isnan(vol), 0, reverse)
        way = np.where(lack[pick] | np.isnan(vol), 0, way)
        self.book = {{last: {{q: pd.DataFrame(dict(date=index[pick], way=way[i], reverse=reverse[i], score=s[i], vol=vol[i])) for i, q in enumerate(pairs)}}}}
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
                or leave == 2 and (row.reverse == -way or age >= 3 * hold)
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
    word, *rest = str(text).split("_")
    if not word.endswith(("顺", "逆")) or len(rest) != len(AXIS) or any(i not in map(str, range(len(v))) for i, v in zip(rest, AXIS.values())):
        raise ValueError(f"题写错了：{text}")
    return word, *map(int, rest)


def question():
    if lack := [x for x in "源理题" if not (v := str(getattr(OWN, x, "") or "").strip()) or v == "查不到"]: raise SystemExit(f"{KIND} 缺 {'、'.join(lack)}，不考")
    spec = parse(OWN.题)
    if spec[0][:-1] not in OWN.SIG: raise ValueError(f"题写错了：{OWN.题}")
    return spec


def name(spec):
    return "S" + label(spec)


def code(names):
    """这几个信号用得到的信号行和函数，行里写 SIG["别的信号"] 的也跟着抄。策略文件抄它，跑满.py 拿它认公式变没变。"""
    used, todo = set(), {*names, "hourly_rank", "recent_gap", "basis", "standard", "signal"}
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
    used = letters(names)
    more = [k for k in KEYS if k in used]
    fresh = bool(more)  # 用到这一类的才抄它的「实盘」
    lines, body = code(names + ["实盘"] * fresh)
    outside = {x for part in (lines, body) for x in words("{" + part + "}" if part is lines else part) if fresh and x in vars(OWN)} - PARTS.keys() - {"SIG", "np", "pd", "cf", "io", "json", "re", "time", "types", "zipfile", "requests"}
    if outside:
        raise ValueError(f"{KIND} 的公式或「实盘」用了抄不进策略文件的：{'、'.join(sorted(outside))}")
    text = STRATEGY.format(
        name=name(spec), title=title(spec), digest=hashlib.sha256((SOURCE + TEXT).encode()).hexdigest()[:12], helpers="\n\n" + body + "\n\n",
        lines=lines, kind=KIND * fresh, files={KIND: KEYS} if fresh else {}, since=SINCE, stocks=" ".join(STOCKS), stop=STOP, warm=WARM, sig=base, back=n, enter=enter, flip=1 - 2 * (word[-1] == "逆"),
        mom=f'score("动量", {n})[0]' if enter == 4 else 0, low=(1, 1, 6)[coin], high=(TOP, 5, TOP)[coin], side=(0, 1, -1)[side],
        leave=leave, hold=AXES["持有"][hold], reason=LEAVE[leave], more="".join(more))
    (folder / f"{name(spec)}.py").write_text(text)


def title(spec):
    enter, leave, back, hold, coin, side = (v[i] for v, i in zip(AXIS.values(), spec[1:]))
    return f"{spec[0]}·{enter}·{leave}，看{back}拿{hold}小时，{coin}{side}"


def receipt(path):
    return next(iter(json.loads("{" + path.read_text().strip().removesuffix(",") + "}").values()))


def monthly_at_open(candles):
    """对账专用。把原生按月方法截在入场开盘，没见小数就沿用前月。不能拿事后全月精度倒推止损。"""
    from freqtrade.data.btanalysis import get_tick_size_over_time
    get_tick_size_over_time(candles)
    month = candles.date.dt.strftime("%Y-%m")
    closed = candles.max_count.fillna(0).groupby(month).cummax().replace(0, np.nan)
    seen = np.fmax(closed.shift().where(month == month.shift()), candles.open_count)
    return 1 / 10 ** seen.fillna(closed.ffill().shift()).fillna(0).values


def native(root, specs, part):
    """同一批规格用原生回测跑一段，逐笔对账。币安现在的合约清单里没有下架币，这里固定一份市场规格。"""
    papers = [p for p in (root / KIND).glob("每边*/考过.txt") if not receipt(p).get("再开")]  # 等着重开的还没有成绩
    if KIND and not papers:
        book = json.loads(Path(__file__).with_name("登记.json").read_text())
        old = book["开发"].get(KIND, {})
        sent = any(x["类别"] == KIND and x["编号"] in book["独验登记"] for x in book.get("策略索引", {}).values())
        if hasattr(OWN, "题") or "后一半" not in old and (old or not sent):
            raise ValueError("没有考过.txt，请回原考场补齐回执")
    for paper in papers:
        row = receipt(paper)
        if [label(x) for x in specs] != [row["题"]] or row["信号摘要"] != (paper.parent.parent / "signal.txt").read_text():
            raise ValueError("规格、公式或输入与考过的题不一致")
        if row.get("考法") != nest(root): raise ValueError("成本或考法与考过的题不一致")
    from unittest.mock import patch
    from ccxt.async_support import binance
    from freqtrade.commands import Arguments
    from freqtrade.data.btanalysis import get_tick_size_over_time, load_backtest_stats
    from freqtrade.exchange import Binance
    a, b, cost = *blocks(len(HOURS))[part], FEE + SLIP
    packed, home = panel(root), root / KIND / f"native-{part}"
    grid = {k: packed[k] if k == "coins" else packed[k][a:b] for k in ("coins", *FEED, *KEYS, "mark_open")}
    if "candle" not in packed and (grid["v"] == 0).any():
        raise ValueError("旧行情无法区分补齐和真实零量，先用 data 重拼行情")
    candle = packed["candle"][a:b] if "candle" in packed else grid["v"] > 0
    (home / "futures").mkdir(parents=True, exist_ok=True)
    (home / "strategies").mkdir(exist_ok=True)
    pairs = {c: f"{c[:-4]}/USDT:USDT" for i, c in enumerate(map(str, grid["coins"])) if np.isfinite(grid["c"][:, i]).any()}
    monthly = np.ones((len(grid["coins"]), (b - a) // STEP))
    original = monthly.copy()
    for i, c in enumerate(grid["coins"]):
        # 原生交收只用标记开盘价，按 OHLCV 格式补齐列。
        for kind, keys in (("futures", "ohlcv"), ("mark", ("mark_open",) * 4 + ("v",)), ("funding_rate", "fffff"), ("premiumIndex", "ppppp")) if c in pairs else ():
            table = pd.DataFrame({k: grid[x][:, i] for k, x in zip(("open", "high", "low", "close", "volume"), keys)})
            table.insert(0, "date", HOURS[a:b].tz_localize("UTC"))
            if kind == "futures":  # 缺量不排名，仍保留能触发止损的价格。原生读入时把空量计为零。
                monthly[i] = monthly_at_open(table.copy())[1::STEP]
                # 独验用原生全月步长。只在对账时复现，不把平仓后的小数位借给考题。
                tick = get_tick_size_over_time(table.copy())
                original[i] = tick.ffill().reindex(table.date[1::STEP], method="ffill").fillna(1e-10)
                table.loc[~candle[:, i], "volume"] = np.nan
            table = table.dropna(subset=["open", "high", "low", "close"] if kind == "futures" else None)
            table.reset_index(drop=True).to_feather(home / "futures" / f"{pairs[c].replace('/', '_').replace(':', '_')}-1h-{kind}.feather")
    for k in KEYS:  # 一样料一个文件，时间×币，策略回测时自己读
        pd.DataFrame({"date": HOURS[a:b].tz_localize("UTC"), **{pairs[c]: grid[k][:, i] for i, c in enumerate(map(str, grid["coins"])) if c in pairs}}).to_feather(home / f"{k}.feather")
    for spec in specs:
        write(home / "strategies", spec)
    config = dict(dry_run=True, trading_mode="futures", margin_mode="isolated", stake_currency="USDT", stake_amount=1000, dry_run_wallet=1e9,
                  timeframe="1h", startup_candle_count=0, max_open_trades=-1, dataformat_ohlcv="feather", pairlists=[dict(method="StaticPairList")],
                  exchange=dict(name="binance", pair_whitelist=list(pairs.values())),
                  order_types=dict(entry="market", exit="market", stoploss="market", stoploss_on_exchange=False),
                  **{k: dict(price_side="other", use_order_book=True, order_book_top=1) for k in ("entry_pricing", "exit_pricing")})
    (home / "config.json").write_text(json.dumps(config))
    market = [dict(id=c, symbol=p, base=c[:-4], quote="USDT", settle="USDT", baseId=c[:-4], quoteId="USDT", settleId="USDT", type="swap", spot=False, swap=True, future=False,
                   option=False, contract=True, linear=True, inverse=False, active=True, contractSize=1, precision=dict(amount=1e-9, price=1e-10), info={},
                   limits=dict(amount=dict(min=1e-9, max=None), cost=dict(min=None, max=None), price=dict(min=None, max=None), leverage=dict(min=1, max=100))) for c, p in pairs.items()]
    tier = [dict(tier=1, minNotional=0, maxNotional=1e12, maintenanceMarginRate=.02, maxLeverage=20, info=dict(cum="0"))]
    from freqtrade.exceptions import StrategyError
    from freqtrade.optimize import backtesting
    from freqtrade.optimize.analysis.lookahead import LookaheadAnalysis
    from freqtrade.strategy import IStrategy
    from freqtrade.strategy.strategy_wrapper import strategy_safe_wrapper

    def run(command, *options):
        args = Arguments([command, "-c", str(home / "config.json"), "--userdir", str(home), "--datadir", str(home),
                          "--strategy-path", str(home / "strategies"), *options]).get_parsed_arg()
        try:
            if status := args["func"](args): raise SystemExit(status)
        except StrategyError as error:
            raise SystemExit(2) from error

    def strict(callback, message="", **_):
        # 原生允许回调失败后用默认值继续，不能把平仓异常按正常持仓对账。
        return strategy_safe_wrapper(callback, message)

    cut = LookaheadAnalysis.prepare_data
    def prepare(check, holder, selected):
        # 全名单才能重算截面名次。原生多留一根做撮合，信号只许看到决策时已收的柱。
        if holder is check.full_varHolder:
            return cut(check, holder, list(pairs.values()))
        advise = IStrategy.advise_all_indicators
        def visible(strategy, data):
            strategy.dp._set_dataframe_max_date(holder.compared_dt)
            return advise(strategy, data)
        with patch.object(IStrategy, "advise_all_indicators", visible):
            cut(check, holder, list(pairs.values()))
        frame = holder.indicators[selected[0]]
        holder.indicators[selected[0]] = frame[frame.date < holder.compared_dt]

    with (
        patch.object(binance, "fetch_markets", return_value=market),
        patch.object(Binance, "load_leverage_tiers", return_value=dict.fromkeys(pairs.values(), tier)),
        patch.object(LookaheadAnalysis, "prepare_data", prepare),
        patch("freqtrade.strategy.interface.strategy_safe_wrapper", strict),
        patch.object(backtesting, "strategy_safe_wrapper", strict),
    ):
        note = home / "前视.csv"
        span = f"{HOURS[a]:%Y%m%dT%H%M}-{HOURS[b-1]:%Y%m%dT%H%M}"
        for spec in specs:
            note.unlink(missing_ok=True)
            # 原生查出偏差也可正常退出。稀疏段从一笔起查，放行仍要求每段每个规格查满五笔。
            run("lookahead-analysis", "--strategy", name(spec), "--timerange", span, "--targeted-trade-amount", "5",
                "--minimum-trade-amount", "1", "--lookahead-analysis-exportfilename", str(note))
            try:
                report = pd.read_csv(note)
                if report.strategy.tolist() != [name(spec)] or report.has_bias.tolist() != [False] or not report.total_signals.ge(5).all():
                    raise ValueError
            except (OSError, ValueError, AttributeError, TypeError):
                print(f"{title(spec)}，第 {part} 段前视未核清、有偏差或成交不足 5 笔")
                raise SystemExit(1) from None
        exports, save = [], backtesting.store_backtest_results
        def store(*args, **kwargs):
            exports.append(save(*args, **kwargs))
            return exports[-1]
        with patch.object(backtesting, "store_backtest_results", store):
            run("backtesting", "--strategy-list", *map(name, specs), "--fee", str(cost), "--cache", "none", "--export", "trades")
    # 不按目录找最新卷。本轮唯一一份导出要含全部规格，空白对账不作数。
    try:
        archive, = exports
        if archive.suffix != ".zip" or not archive.is_file(): raise ValueError
        book = load_backtest_stats(archive)["strategy"]
        if set(book) != set(map(name, specs)) or any(not v.get("trades") for v in book.values()): raise ValueError
    except (OSError, ValueError, TypeError, KeyError, AttributeError, zipfile.BadZipFile):
        print(f"第 {part} 段未收到本次唯一完整且有成交的原生回测")
        raise SystemExit(1) from None
    load(root / KIND, cost)
    # 一列对一根信号，下一根开盘进。粗筛与原生各用自己的币、进场时刻，不能用平仓那一档。
    rates = np.broadcast_to(DATA["cost"], DATA["tick"].shape)
    openings = HOURS[1::STEP].tz_localize("UTC")
    contracts = {pairs[c]: i for i, c in enumerate(grid["coins"]) if c in pairs}
    def same_price(x, y):
        # 乘除步长只容浮点尾差，不能用绝对误差抹掉微价的一格。
        return np.isclose(x.astype(float), y.astype(float), rtol=4 * np.finfo(float).eps, atol=0)
    def trades(spec, tick):
        log = np.zeros((99999, 8))
        with patch.dict(DATA, tick=tick):
            play(spec, np.zeros(1, int), log)
        frame = pd.DataFrame(log[(log[:, 1] != 0) & (log[:, 2] >= a) & (log[:, 2] < b)], columns=["coin", "way", "open", "close", "fill", "move", "paid", "entry"])
        frame["tick"] = tick[frame.coin.astype(int), frame.open.astype(int) // STEP]
        return frame
    rows = []
    for spec in specs:
        mine = trades(spec, DATA["tick"])
        for column, ticks in (("month", monthly), ("native", original)):
            other = DATA["tick"].copy()
            other[:, a // STEP:b // STEP] = ticks
            probe = trades(spec, other)[["coin", "way", "open", "close", "fill", "tick"]]
            mine = mine.merge(probe, "left", ["coin", "way", "open"], suffixes=("", "_" + column), validate="one_to_one")
        mine["side_cost"] = rates[mine.coin.astype(int), mine.open.astype(int) // STEP]
        mine["net"] = mine.move - mine.paid - mine.side_cost * (1 + mine.fill / mine.entry)
        mine["key"] = pd.Series([f"{pairs[str(grid['coins'][int(i)])]} {HOURS[int(j)]}" for i, j in zip(mine.coin, mine.open)], dtype=str)
        mine["closed"] = HOURS[mine.close.astype(int)].tz_localize("UTC")
        real = pd.DataFrame(book[name(spec)]["trades"], columns=["pair", "open_date", "close_date", "is_short", "profit_abs", "open_rate", "close_rate", "amount", "exit_reason"])
        real["key"] = real.pair + " " + pd.to_datetime(real.open_date, utc=True).dt.strftime("%Y-%m-%d %H:%M:%S")
        # Freqtrade 的 --fee 只能设一个数。保留原始损益和交收，只换两边按成交额扣的费率。
        col = openings.get_indexer(pd.to_datetime(real.open_date, utc=True))
        coin = np.array([contracts.get(c, -1) for c in real.pair], int)
        if (col < 0).any() or (coin < 0).any():
            raise ValueError("原生成交找不到对应币或信号时刻")
        real["side_cost"] = rates[coin, col]
        real["net"] = real.profit_abs / real.open_rate / real.amount + (cost - real.side_cost) * (1 + real.close_rate / real.open_rate)
        past = real.sort_values("open_date").groupby("pair")[["close_date", "exit_reason", "is_short"]].shift().reindex(real.index)
        turn = real[(real.open_date == past.close_date) & (past.exit_reason == "stop_loss") & (real.is_short != past.is_short)]
        both = mine.merge(real, "outer", "key", suffixes=("", "_ft"), validate="one_to_one").sort_values("key")
        # 止损当根原生可按开盘价反手，粗筛等下个判单点。同币同刻同向再开就结束宽免，这笔的出场也要核对。
        opened = both.way.notna() & (both.is_short == (both.way < 0))
        # 原生会按入场步长重舍入平仓价，可能改价甚至晚平。缺精度不能靠净差容限过关，也不能借以后报价回改止损。
        fits = lambda x, step: same_price(x, np.rint(x / step) * step)
        # 月档提前止损可能改掉后续占仓。只对同一笔入场比退出，跳空成交还要能按该档报价。
        paired = both.tick_month.notna()  # 粗筛和月档已按币、方向、入场时刻配对，不受原生当根反手宽免。
        unknown = opened & ~(fits(both.entry, both.tick) & fits(both.fill, both.tick))
        sensitive = pd.Series(False, index=both.index)
        for col in ("month", "native"):
            tick, fill = both["tick_" + col], both["fill_" + col]
            unknown |= tick.notna() & ~fits(fill, tick)
            sensitive |= tick.notna() & ((both.close != both["close_" + col]) | ~same_price(both.fill, fill))
        same = (opened & same_price(both.entry, both.open_rate) & same_price(both.fill, both.close_rate)
                & (np.sign(both.net) == np.sign(both.net_ft)) & ((both.net - both.net_ft).abs() < .001) & (both.closed == pd.to_datetime(both.close_date, utc=True)))
        verdict, coin, loose = [], "", False
        for key, together, good, back in zip(both.key, opened, same, both.key.isin(turn.key)):
            loose = not together and (back or loose and key[:-20] == coin)
            verdict.append("反手宽免" if loose else "相符" if good else "对不上")
            coin = key[:-20]
        both["判定"] = verdict
        both.loc[same & ~paired, "判定"] = "相符，月档无同笔"
        both.loc[sensitive, "判定"] = "止损精度敏感，不可裁决"
        both.loc[unknown, "判定"] = "精度不足，不可裁决"
        missing = int((unknown | sensitive).sum())
        rows.append(dict(规格=title(spec), 粗筛笔数=len(mine), 原生笔数=len(real), 止损当根反手=len(turn), 对不上=int((both.判定 == "对不上").sum()) + missing, 不可裁决=missing,
                         粗筛每笔=mine.net.mean() * 1e4, 原生每笔=real.net.mean() * 1e4, 单笔最大差=(both.net - both.net_ft).abs().max() * 1e4))
        both.to_csv(home / f"{name(spec)}.csv", index=False)
    print(pd.DataFrame(rows).round(3).to_string())
    if any(row["对不上"] for row in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    os.nice(10)
    home, what, rest = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3:]
    home.mkdir(parents=True, exist_ok=True)
    if what == "data":
        if rest: wear(rest[0])
        build(home)
    elif what in ("check", "native"):
        wear(rest[0])
        if what == "check": print("只考这一道：", title(spec := question()), "，", SIG[spec[0][:-1]][0], sep="")
        shelter(home) if what == "native" else gather(home)
        check(home, rest[1:]) if what == "check" else native(home, [*map(parse, rest[2:])], int(rest[1]))
    else:
        raise SystemExit(__doc__)
