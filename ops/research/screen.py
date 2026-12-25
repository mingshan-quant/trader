"""原生缺口：Freqtrade 只逐个验写好的策略，没有批量出题、同搜索量的随机对照和随题数抬高的线。不带条件的题由旁边的跑满.py 全考，这里只出两个不相似信号配成的题。
只读开发段，封存段和独立检验段既不下载也不读取。撮合口径与原生小时线回测一致，用 native 对账。
用法，根目录放仓库外：
  screen.py 根目录 data                下载、核校验和、算信号，只跑一次
  screen.py 根目录 loop 批数 [每批题数] [吃单|挂单]  连着跑，断了再运行就从下一批接着
  screen.py 根目录 check [信号...]      查新信号有没有用到以后的数据、实盘的历史够不够，不行就退出 1
  screen.py 根目录 native 段 规格...    把规格写成自包含策略，用原生回测跑第 0、1、2 段并逐笔对账，需要 freqtrade"""
import ast, concurrent.futures as cf, contextlib, hashlib, io, json, os, re, sys, tempfile, time, types, zipfile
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
FEE, SLIP, STOP, TOP, K, SHELF, WARM, NEAR = .0005, .0005, .25, 20, 19, 100, 2494, 40  # 每边手续费、每边滑点、硬止损、币池、随机对照份数、每个信号留几道、实盘启动拿几根小时线（原生在币安上最多给这么多，再多不让启动）、持仓和盘口的日包备到进池前几天
FEED = "ohlcvfpkbiwxsqyzda资冲散空多均以月季二十实占价费远次基贵满块酬笔重新难龄现旁添对增撤众币亡议息通胀非农静"  # 一个字母一张 时间×币 的表：开高低收量、资金费、溢价。第八个起是原生行情文件放不下的料：k 成交笔数，b 主动买入量。料下好了才往末尾加，加早了会去重拼行情
# 新料分几类、各是哪几个字，只写在这一处：跑满.py 按它分池，ops/board.py 和 ops/backup.py 读这一段认题号。越往后越新，用到几类的算最新那类。
# 一个字一张表。小写字母用完了，大写又会在不分大小写的磁盘上和小写重名，B 起用汉字，按单字找料的地方都不用改。以后加一类：这里一行，FILES 一行，basis 补上字，策略模板配取数函数，漏了测试红。
# 取数函数的约定：对方从来没有这个币，返回 None，不挡别的币；没问到、问到了但缺这一根，返回已有的，不许返回 None，那一刻谁都不开。
KIND = {
    "O": "iwx", "S": "sqyz", "D": "da",  # 持仓，现货和标记价，盘口
    "B": "占价费远次",  # 币本位合约：占 成交额比 U 本位，价 标记价比 U 本位，费 1 加资金费率差，远 90 天远期比永续，次 次季比当季。只有 BTC、ETH 两列有数，信号合成一个数用 flat
    # 官方宏观，全场共用一个数，每个币那一列都填它，信号用 flat。CFTC 的份额：资 资管净持仓，冲 对冲基金净持仓，散 小户净持仓，空 前四家净空，多 前四家净多，均 对冲基金空头每家张数，以 以太坊资管净持仓。
    # 国债收益率，百分点：月 一个月，季 三个月，二 两年，十 十年，实 十年实际。basis 把不大于零的当没有，这里净持仓和利率会是零或负：存的时候资冲散以加 1，月季二十实加 10，信号只看差，加了不变。
    # standard：同一刻人人并列，名次都是 0，「截面」进场一笔不开，别的进场看强度。lack：取不到就是人人没有，没有哪个币能算「确实没有」，谁都不开。
    "M": "资冲散空多均以月季二十实",
    # 链上拥堵，也是全场共用一个数，信号用 flat；「随堵而涨」每个币不一样，能排名。以太坊：基 每小时平均基础费，贵 最贵一块，满 满块比例加 1。
    # 比特币：块 块数，酬 手续费，笔 笔数，重 装满几份，新 新币奖励，这五样从段头累加，只看两头的差；难 难度。推后多久已经算在存档里。
    "L": "基贵满块酬笔重新难",
    # 上市时间，按币，单位是天或个数：龄 这一段合约上了几天，旁 1 加另外几种合约，添 上次多开一种合约过了几天，撤 上次撤现货对或少一种合约过了几天，从没有过记 99999。
    # 现 1 加现货上了几天，对 1 加现货对数，增 上次加现货对过了几天：还没有现货的币，这三样是「确实没有」，空着。众、币、亡 全市场累计上过几个合约、几个新币、停过几个现货对，每列一样。
    "N": "龄现旁添对增撤众币亡",
    # 公布日历，全场共用一个数，只有日期没有数值：议、通、非 离下一次议息、通胀、非农还有几小时，息、胀、农 上一次过了几小时加 1，静 静默期里是 2，平时是 1。
    "K": "议息通胀非农静",
}
# 实盘取来的料放哪个名字下，和取数函数一一对着。没写进来的字直接报错，不会混进「料」。
FILES = {"料": "kb", "持仓": KIND["O"], "现货": "s", "标记": "qyz", "深度": KIND["D"], "币本位": KIND["B"], "宏观": KIND["M"], "链上": KIND["L"], "上市": "龄旁添撤众币亡", "现货上市": "现对增", "日历": KIND["K"]}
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
    """现用的每边成本，基点。没换过档就是 FEE + SLIP，换过就是 换档.csv 最后一行的末位。只读，换不换由 shelter 定。"""
    return [(FEE + SLIP) * 1e4, *(float(x.split(",")[-1]) for book in root.glob("换档.csv") for x in book.read_text().split())][-1]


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


def graft(root):
    """面板缺官方宏观、币本位、链上拥堵、上市时间或公布日历就补上，别的表一个数不动，也不去重拼行情。"""
    old = dict(np.load(root / "panel.npz"))
    lost = set(FEED) - set(old)
    new = {}
    for kind, make in (("M", lambda: official(root, len(old["coins"]))), ("B", lambda: inverse(root, old)), ("L", lambda: chain(root, len(old["coins"]))), ("N", lambda: listing(root, old["coins"])), ("K", lambda: agenda(root, len(old["coins"])))):
        if lost & set(KIND[kind]):
            new |= make()
    if new:
        store(root, old | new)


def saved(folder, want):
    """按 macro_pages、coin_pages 列的页一页页问，原文存下，问过的不再问。返回 名字→原文。"""
    folder.mkdir(exist_ok=True)
    for name, url, params, _ in want:
        path = folder / name
        if not path.exists():
            time.sleep(1)  # CFTC 数据站要求两次隔一秒；连着问币安会被拒
            path.with_suffix(".part").write_text(macro_read(get(f"{url}?{urllib.parse.urlencode(params)}").decode()))
            path.with_suffix(".part").replace(path)
    return {name: (folder / name).read_text() for name, *_ in want}


def official(root, width):
    """官方宏观，全场一个数，每个币那一列都填它。只问开发段三段。怎么问、怎么读、推后多久都在 macro_ 开头那三个函数，实盘抄的是同一份。"""
    ends = [(HOURS[a], HOURS[b - 1] + pd.Timedelta("1h")) for a, b in blocks(len(HOURS))]
    table = macro_table([*saved(root / "宏观", macro_pages(ends)).values()], HOURS)
    return {k: np.repeat(table[[k]].values, width, axis=1) for k in KIND["M"]}


def inverse(root, grid):
    """币本位合约，只有 BTC、ETH 两列有数。只问开发段三段，段和段之间不连。怎么问、怎么对齐、推后多久都在 coin_ 开头那两个函数，实盘抄的是同一份。"""
    out = {k: np.full(grid["c"].shape, np.nan) for k in KIND["B"]}
    for coin in ("BTC", "ETH"):
        i = list(grid["coins"]).index(coin + "USDT")
        for a, b in blocks(len(HOURS)):
            texts = saved(root / "币本位", coin_pages(coin, HOURS[a], HOURS[b - 1] + pd.Timedelta("1h")))
            table = coin_table(coin, texts, pd.DataFrame({k: grid[k][a:b, i] for k in "vcqf"}, HOURS[a:b]))
            for k in out:
                out[k][a:b, i] = table[k]
    return out


def chain(root, width):
    """链上拥堵，全场一个数。读 根目录/链上/对齐-L.feather，从 策略库/新料/链上拥堵/ 抄来：那里的 工具/下载-L.py、对齐-L.py 从 AWS 公开归档算出开发段三段，已按实盘能拿到的时刻推后。"""
    table = pd.read_feather(root / "链上/对齐-L.feather").set_index("date")
    if not table.index.equals(HOURS.as_unit(table.index.unit)) or (table <= 0).any(axis=None):  # 小时错一格就是偷看；basis 会把不大于零的当没有
        raise ValueError("链上的小时和开发段对不上，或有不大于零的数")
    return {k: np.repeat(table[[x]].values, width, axis=1) for k, x in zip(KIND["L"], ("lef", "lex", "leh", "lbh", "lbf", "lbt", "lbw", "lbs", "lbd"))}


def listing(root, coins):
    """上市时间，一个币一列。读 根目录/上市/对齐-N.feather，从 策略库/新料/上市时间/ 抄来：那里的 工具/对齐-N.py 从归档文件名认首日、末日，上了的第二天零点才算知道，停了满七天才算。
    存档里「现」是 1 就是还没有现货，那几格的 现、对、增 改成空着：确实没有，不是零天。"""
    table = pd.read_feather(root / "上市/对齐-N.feather").set_index("date")
    if not table.index.equals(HOURS.as_unit(table.index.unit)) or (table <= 0).any(axis=None):
        raise ValueError("上市时间的小时和开发段对不上，或有不大于零的数")
    out = {k: table[[f"{k}:{c}" for c in coins]].values.astype(float) for k in KIND["N"]}
    bare = out["现"] == 1
    return out | {k: np.where(bare, np.nan, out[k]) for k in FILES["现货上市"]}


def agenda(root, width):
    """公布日历，全场一个数。读 根目录/日历/对齐-K.feather，从 策略库/新料/公布日历/ 抄来：那里的 工具/对齐-K.py 用事先公布的日程排出来，新增和取消满 24 小时才算知道。"""
    table = pd.read_feather(root / "日历/对齐-K.feather").set_index("date")
    if not table.index.equals(HOURS.as_unit(table.index.unit)) or (table <= 0).any(axis=None):
        raise ValueError("日历的小时和开发段对不上，或有不大于零的数")
    return {k: np.repeat(table[[x]].values, width, axis=1) for k, x in zip(KIND["K"], ("kfn", "kfl", "kcn", "kcl", "kjn", "kjl", "kq"))}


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
    for k in g.keys() & set("iwxsqyzda占价费远次资冲散空多均以月季二十实基贵满块酬笔重新难龄现旁添对增撤众币亡议息通胀非农静"):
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
    p.fr = p.f.ffill()
    p.wide = p.h - p.l
    return p


def macro_pages(spans):
    """官方宏观要问哪些页，每页是（名字，网址，参数，截止日）。spans 是一段段起止日，左闭右开。CFTC 一段一页，按报告日；财政部一个月一页，名义和实际各一份。"""
    fields = "open_interest_all,asset_mgr_positions_long,asset_mgr_positions_short,lev_money_positions_long,lev_money_positions_short,nonrept_positions_long_all,nonrept_positions_short_all,conc_net_le_4_tdr_short_all,conc_net_le_4_tdr_long_all,traders_lev_money_short_all"
    out = {}
    for a, b in spans:
        out[f"cftc-{a:%Y%m%d}-{b:%Y%m%d}.json"] = ("https://publicreporting.cftc.gov/resource/gpe5-46if.json", {"$select": ":created_at,report_date_as_yyyy_mm_dd,cftc_contract_market_code," + fields, "$limit": 5000, "$order": "report_date_as_yyyy_mm_dd,cftc_contract_market_code",
            "$where": f"report_date_as_yyyy_mm_dd >= '{a:%Y-%m-%d}' and report_date_as_yyyy_mm_dd < '{b:%Y-%m-%d}' and cftc_contract_market_code in('133741','146021')"}, b)
        for m in pd.period_range(a, b - pd.Timedelta("1D"), freq="M"):
            for kind in ("daily_treasury_yield_curve", "daily_treasury_real_yield_curve"):
                out[f"{kind}-{m:%Y%m}.xml"] = ("https://home.treasury.gov/resource-center/data-chart-center/interest-rates/pages/xml", dict(data=kind, field_tdr_date_value_month=f"{m:%Y%m}"), m.end_time.ceil("D"))
    return [(name, *x) for name, x in out.items()]


def macro_read(text):
    """网页给了 200 不等于给了数：财政部的要读到收尾，CFTC 和币安的要是一串行。不是就报错，当没问到。"""
    if "</feed>" not in text and not isinstance(json.loads(text), list):
        raise ValueError("不是要的那种页")
    return text


def macro_table(texts, hours):
    """原文读成 小时×字 的表。每个小时只用那时已经能用的、日期最新的一份：
    CFTC 公布时刻加一小时、进到整点起可用，十二天没有新的，或报告日离现在超过十四天，就空着；停摆以后补发的旧报告因此不会当新的用。国债 D 日的数从次日 4 点（协调世界时）那根起可用，六天没有新的就空着。
    2022 年 9 月 13 日那天旧报告一次性搬进数据站，看不出当年几点公布，按报告日后第三个联邦工作日美东 15:30 算，2024 年 31 份拿它对过全中。
    资冲散以加 1，月季二十实加 10：basis 把不大于零的当没有。"""
    from pandas.tseries.holiday import USFederalHolidayCalendar
    hour, clock = pd.Timedelta("1h"), pd.DatetimeIndex(hours).values.astype("datetime64[ns]")

    def lay(use, day, value, keep):
        t = pd.DataFrame(dict(use=pd.DatetimeIndex(use).values.astype("datetime64[ns]"), day=pd.DatetimeIndex(day).values.astype("datetime64[ns]"), value=np.asarray(value, float))).replace([np.inf, -np.inf], np.nan).dropna().sort_values(["use", "day"])
        t = t[t.day >= t.day.cummax()].drop_duplicates("use", keep="last")
        if t.empty:
            return np.full(len(clock), np.nan)
        at = np.searchsorted(t.use.values, clock, "right") - 1
        got = t.iloc[at.clip(0)]
        return np.where((at >= 0) & (clock - got.use.values <= keep.to_timedelta64()) & (clock - got.day.values < np.timedelta64(15, "D")), got.value.values, np.nan)
    rows = pd.DataFrame([x for text in texts if "</feed>" not in text for x in json.loads(text)])
    days = [{"day": re.search(r"NEW_DATE[^>]*>([^<]+)", x)[1], **{k: float(v) for k, v in re.findall(r"<d:([BT]C_\w+) [^>]*>([-\d.]+)<", x)}} for text in texts if "</feed>" in text for x in re.findall(r"<entry>(.*?)</entry>", text, re.S)]
    out = {}
    for code, plan in (("133741", {"资": ("asset_mgr_positions_long", "asset_mgr_positions_short"), "冲": ("lev_money_positions_long", "lev_money_positions_short"), "散": ("nonrept_positions_long_all", "nonrept_positions_short_all"),
                                   "空": ("conc_net_le_4_tdr_short_all",), "多": ("conc_net_le_4_tdr_long_all",), "均": ("lev_money_positions_short", "traders_lev_money_short_all")}),
                       ("146021", {"以": ("asset_mgr_positions_long", "asset_mgr_positions_short")})):
        t = rows[rows.cftc_contract_market_code == code] if len(rows) else pd.DataFrame(columns=[":created_at", "report_date_as_yyyy_mm_dd"])
        day, made = pd.to_datetime(t.report_date_as_yyyy_mm_dd), pd.to_datetime(t[":created_at"], utc=True)
        off = pd.offsets.CustomBusinessDay(3, holidays=[*USFederalHolidayCalendar().holidays("2019-12-01", "2022-12-31"), pd.Timestamp("2020-12-24")])
        due = pd.to_datetime([(d + off + 15.5 * hour).tz_localize("America/New_York") for d in day], utc=True)
        use = pd.DatetimeIndex(np.where(made > pd.Timestamp("2022-09-14", tz="UTC"), made.dt.tz_localize(None), due.tz_localize(None))) + hour
        col = lambda k: pd.to_numeric(t[k], errors="coerce").values if k in t else np.full(len(t), np.nan)
        for k, (x, *y) in plan.items():
            value = col(x) / 100 if not y else col(x) / np.where(col(y[0]) > 0, col(y[0]), np.nan) if k == "均" else (col(x) - col(y[0])) / col("open_interest_all") + 1
            out[k] = lay(use.ceil("h"), day, value, 288 * hour)
    t = pd.DataFrame(days, columns=["day", "BC_1MONTH", "BC_3MONTH", "BC_2YEAR", "BC_10YEAR", "TC_10YEAR"])
    for k, x in zip("月季二十实", t.columns[1:]):
        out[k] = lay(pd.to_datetime(t.day) + 28 * hour, pd.to_datetime(t.day), t[x] + 10, 144 * hour)
    return pd.DataFrame(out, hours)


def coin_pages(coin, a, b):
    """币本位合约从 a 到 b（不含 b）要问哪些页，每页是（名字，网址，参数，截止时刻）。一页最多一千小时，按固定的格子切，过去的页名字和内容都不再变。
    季度合约到期后按代码查不到，只能问连续合约，过去的换季都在里面。"""
    who, zero, step, out = dict(symbol=coin + "USD_PERP"), pd.Timestamp(0), pd.Timedelta("1000h"), []
    while a < b:
        end = min(b, zero + ((a - zero) // step + 1) * step)
        for kind, path, ask in (("永续", "klines", who), ("标记", "markPriceKlines", who), ("资金费", "fundingRate", who),
                                *((k, "continuousKlines", dict(pair=coin + "USD", contractType=x + "_QUARTER")) for k, x in (("当季", "CURRENT"), ("次季", "NEXT")))):
            out.append((f"{coin}-{kind}-{a:%Y%m%d%H}.json", "https://dapi.binance.com/dapi/v1/" + path,
                        dict(ask, startTime=int(a.timestamp() * 1000), endTime=int(end.timestamp() * 1000) - 1, limit=1000, **({} if path == "fundingRate" else {"interval": "1h"})), end))
        a = end
    return out


def coin_table(coin, texts, um):
    """币本位原文和同一个币的 U 本位小时表 um（v 量、c 收盘、q 标记收盘、f 资金费，小时要连着）对齐成 小时×字 的表，整张推后一小时：收线后二十秒内就有，按整小时往上取。
    占：成交额之比，币本位一张 BTC 是 100 美元，ETH 是 10 美元。价：标记价之比。费：1 加同一次交收的资金费率之差，八小时一次，中间沿用。
    远：当季、次季按离到期天数插到固定 90 天，比永续，换季不跳。次：次季比当季，折成 90 天。断料沿用不超过三小时。
    季度合约三、六、九、十二月最后一个周五 8 点（协调世界时）交割，那天 7 点那根一边到期、一边还没挂牌，不算。"""
    hours, hour = um.index, pd.Timedelta("1h")
    def lay(kind, at, col):
        x = {x[at]: float(x[col]) for name, text in texts.items() if name.split("-")[1] == kind for x in json.loads(text)}
        x = pd.Series([*x.values()], pd.DatetimeIndex([pd.Timestamp(t, unit="ms").floor("h") for t in x]), float)
        return x[~x.index.duplicated(keep="last")].reindex(hours)
    perp, end = lay("永续", 0, 4), hours + hour
    fridays = pd.date_range(hours[0].floor("D"), hours[-1] + pd.Timedelta("280D"), freq=pd.offsets.LastWeekOfMonth(weekday=4))
    due = fridays[fridays.month % 3 == 0] + 8 * hour
    i = due.searchsorted(end, "right")
    t1, t2 = ((due[i + k] - end) / pd.Timedelta("1D") for k in (0, 1))
    b1, b2 = (np.log(lay(kind, 0, 4) / perp).where(~end.isin(due)) for kind in ("当季", "次季"))
    base = um.v * um.c
    base = base.where(base > .05 * base.rolling(24, min_periods=12).median().shift(1))  # U 本位停机那种小时（2021-03-02 01 点）不算占比，沿用上一小时；只看以前的数
    t = pd.DataFrame({"占": lay("永续", 0, 5) * dict(BTC=100, ETH=10)[coin] / base, "价": lay("标记", 0, 4) / um.q,
                      "费": 1 + lay("资金费", "fundingTime", "fundingRate") - um.f.where(hours.hour % 8 == 0),
                      "远": np.exp(b1 + (b2 - b1) * (90 - t1) / (t2 - t1)), "次": np.exp((b2 - b1) * 90 / (t2 - t1))}, hours).replace([np.inf, -np.inf], np.nan)
    t["费"] = t["费"].ffill(limit=7)
    return t.ffill(limit=3).shift(1)


def leg(x, name):
    """只取一个币那一列的对数。粗筛的列名是 BTCUSDT，策略文件里是 BTC/USDT:USDT，两种都认。"""
    return np.log(x[next(c for c in x if c.replace("/", "").startswith(name + "USDT"))])


def duo(x):
    """BTC、ETH 取对数再平均，缺一个就空着。"""
    return (leg(x, "BTC") + leg(x, "ETH")) / 2


def lately(x, n, k=8):
    """近 n/k 小时均值减近 n 小时均值。"""
    return x.rolling(max(n // k, 1)).mean() - x.rolling(n, min_periods=n // 3).mean()


def single(x):
    """全场共用一个数的表，每列都一样，取一列。"""
    return x.iloc[:, 0]


def full_weeks(n):
    """回看小时数换成整周的小时数，一到五周。报告一周一份，短于一周没有新东西。"""
    return 168 * round((n / 24) ** .5)


def news(x, n, k=1):
    """现值比近几周均值高多少。刚公布时最大，没有新数就慢慢退掉。k 把窗口放长几倍。"""
    x = single(x) if x.ndim == 2 else x
    return x - x.rolling(k * full_weeks(n), min_periods=168).mean()


def tame(x):
    """按自己近四周的幅度归一，封在正负三之内，两样东西才好相加相乘。"""
    return (x / (x ** 2).rolling(672, min_periods=24).mean() ** .5).clip(-3, 3)


def tide(p, n):
    """全场这几周的涨跌，按自己的波动归一。"""
    m = full_weeks(n)
    return p.m.rolling(m, min_periods=168).sum() / p.m.rolling(672, min_periods=168).std() / m ** .5


def rate_beta(p, n):
    """近几周全场币价对十年实际利率日变动的反应。利率每天 20 点左右定价、次日 4 点才入表，币价退八小时才是同一天。
    最长只看六周：实盘启动那一截头 30 天的币池排名还没攒够，再长就和回测对不上。"""
    m, dy, day = 168 + full_weeks(n), single(p.实).diff(24), p.m.rolling(24).sum().shift(8)
    return day.rolling(m, min_periods=168).cov(dy) / dy.rolling(m, min_periods=168).var()


def stretch(n):
    """回看换成一短一长两段小时数，短的约一半，都凑成整天，盖住一天里的钟点起伏；长的是四倍，最长六周，再长实盘启动那一截不够。"""
    short = 24 * max(1, round(n / 48))
    return short, min(4 * short, 1008)


def lately_vs(x, n):
    """短的一段均值减长的一段均值。"""
    short, long = stretch(n)
    return x.rolling(short, min_periods=24).mean() - x.rolling(long, min_periods=72).mean()


def evened(x):
    """按自己近四周的幅度归一，封在正负三之内，两样东西才好相加相乘。"""
    return (x / (x ** 2).rolling(672, min_periods=48).mean() ** .5).clip(-3, 3)


def pace(x, n):
    """累加的数，近 n 小时平均每小时加多少。段头不够 n 小时，满三天就先用有的。"""
    age = pd.Series(np.arange(len(x)), x.index).where(x.notna())
    back = (age - age.min()).clip(upper=n)
    first = x.dropna().iloc[:1].sum()
    return ((x - x.shift(n).fillna(first)) / back).where(back >= min(n, 72))


def pace_vs(x, n):
    """每小时加多少，短的一段比长的一段，取对数。"""
    short, long = stretch(n)
    return np.log(pace(x, short) / pace(x, long))


def tape(p, n):
    """全场近 n 小时涨跌，按自己近四周的波动归一。"""
    return p.m.rolling(n, min_periods=24).sum() / p.m.rolling(672, min_periods=48).std() / n ** .5


def in_step(p, x, n):
    """每个币近几周一天的涨跌，和同一天链上变化同不同向，减掉全场平均。一到五周。"""
    m = max(n, 168)
    day, dx = p.r.rolling(24, min_periods=24).sum(), x.diff(24)
    tie = day.rolling(m, min_periods=96).corr(dx)
    return tie.sub(tie.where(p.pool).mean(axis=1), axis=0)


def newly(x, days):
    """刚发生是 1，过了 days 天是一半，越久越接近 0，永远不到 0，免得全池并列。"""
    return days / (days + x)


def ahead_of(p):
    """现货比合约早上几天，合约先上的是负数。"""
    return p.现 - 1 - p.龄


def born(p):
    """这个币的现货上了几天。"""
    return p.现 - 1


def surge(x, n):
    """累计个数近 n 小时每小时加几个，减平常数，按平常数开方归一。平常数看近 3n 小时、最多六周，不低于两周一个：一直没动静也算比平常慢，不是没料。"""
    d = single(x).diff()
    base = d.rolling(min(3 * n, 1008), min_periods=n // 3).mean().clip(lower=1 / 336)
    return (d.rolling(n, min_periods=n // 3).mean() - base) / base ** .5 * n ** .5


def hung(p):
    """挂得多宽：现货对和别种合约一共几个，取对数。还没有现货就是零对，后来补上现货算变宽。"""
    return np.log(p.旁 + p.对.fillna(1) - 1)


def unaged(p, x, y):
    """同一刻在池里拿 x 对 y 做一条直线，留下 y 解释不了的那部分。"""
    a, b = (v.sub(v.where(p.pool).mean(axis=1), axis=0) for v in (x, y))
    return a - b.mul((a * b).where(p.pool).mean(axis=1) / (b ** 2).where(p.pool).mean(axis=1).clip(lower=1e-9), axis=0)


def cohort(p, days):
    """池里有多少合约和它差不多时候上的，离得越近越算数，自己不算。"""
    first = ~p.龄.index.floor("D").duplicated()  # 天数和币池一天只变一次，每天算一格就够
    age, pool = p.龄.values[first], (p.pool & p.龄.notna()).values[first]
    out = np.full(age.shape, np.nan)
    for j in range(age.shape[1]):
        out[:, j] = (np.where(pool, days / (days + np.abs(age - age[:, [j]])), 0).sum(1) - pool[:, j]) / np.maximum(pool.sum(1) - pool[:, j], 1)
    return p.龄 * 0 + out[first.cumsum() - 1]


def spotted(p, make):
    """只算有现货的币，十六个信号都过这一道：没有现货的不给信号、不开仓，池里比来比去也不算它。实盘前二十里很多是股票类合约，它们没有现货，
    开发段里几乎没考到（池里没有现货的只占千分之四，全是等着上现货的新币），成绩说不了它们。"""
    has = p.现.notna()
    return make(types.SimpleNamespace(**{**vars(p), "pool": p.pool & has})).where(has)


def gone(x):
    """上一次过了几小时。存的时候加过 1，这里减回来。"""
    return x - 1


def bell(on, ahead, behind):
    """一件事前后的那一阵记 on，别的时候垫一个慢慢缩到零的负数。
    议息隔六七周才一次，只记 on 的话近四周可能全是零，归一时没有分母；垫的数一路变小，强度到不了 1，平时不会误进场。"""
    return on - .3 * ahead / (ahead + behind)


def soonest(p):
    """三样里最近的下一件还有几小时，离上一件过了几小时。"""
    return (pd.concat([single(p.议), single(p.通), single(p.非)], axis=1).min(axis=1),
            pd.concat([gone(single(p.息)), gone(single(p.胀)), gone(single(p.农))], axis=1).min(axis=1))


def tally(p, n, way):
    """前后 n 小时里有几件，越近算得越重。way 为 1 数还没来的，-1 数已经过去的。"""
    return sum((1 - x / n).clip(lower=0) for x in ((single(p.议), single(p.通), single(p.非)) if way > 0 else (gone(single(p.息)), gone(single(p.胀)), gone(single(p.农)))))


def mtide(p, n):
    """全场近 n 小时涨跌，按近四周波动归一。"""
    return p.m.rolling(n, min_periods=n // 2).sum() / p.m.rolling(672, min_periods=168).std() / n ** .5


def since_news(p):
    """从上一件公布前那根收盘算起，全场走了多少，按波动归一。"""
    last = soonest(p)[1]
    path = p.m.fillna(0).cumsum()
    base = path.shift(1).where(last < 1).ffill()
    return (path - base) / p.m.rolling(672, min_periods=168).std() / (last + 1) ** .5


def habit(p, n):
    """眼下是公布前、公布后还是空档，近六周里同一种时候全场平均怎么走，比不分时候的平均好多少。
    只看六周：实盘启动那一截头 30 天的币池排名还没攒够，再长就和回测对不上。"""
    m, (ahead, behind) = min(n, 168) // 2, soonest(p)
    state = pd.Series(np.select([ahead <= m, behind <= m], [1, 2], 0), p.m.index)
    far = lambda x: x.rolling(1008, min_periods=336).mean()
    edge = sum((far(p.m.where(state == k, 0)) / far((state == k) * 1.).clip(lower=1e-3) - far(p.m)).where(state == k, 0) for k in (0, 1, 2))
    return edge / p.m.rolling(672, min_periods=168).std() * 10


def std(p, n):
    return roll(p.r, n).std()


def drift(p, x, n):
    return roll(x, n).sum() / std(p, n) / n ** .5


def beta(p, n):
    m = pd.DataFrame({c: p.m for c in p.r})
    return roll(p.r, n).cov(m).div(roll(p.m, n).var(), axis=0)


def link(p, n):
    return beta(p, n).mul(roll(p.m, n).std(), axis=0) / std(p, n)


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


def once(p, key, make):
    """同一份行情里反复用到的中间量只算一次。"""
    if not hasattr(p, key):
        setattr(p, key, make())
    return getattr(p, key)


def sd(p):
    return once(p, "_sd", lambda: std(p, 336))


def unit(p):
    return once(p, "_unit", lambda: p.r / sd(p).shift(1))


def lc(p):
    return once(p, "_lc", lambda: np.log(p.c))


def push(p, n):
    """n 小时涨跌，按近两周波动归一。"""
    return roll(p.r, n).sum() / sd(p) / n ** .5


def pct(x, n):
    """在自己过去 n 小时里排第几成。"""
    return x.round(8).rolling(n, min_periods=n // 3).rank(pct=True)


def flat(p, x):
    return pd.DataFrame({c: x for c in p.r})


def ratio(x, n, k=4):
    """近 n/k 小时均值比近 n 小时均值，取对数。"""
    return np.log(roll(x, max(n // k, 1)).mean() / roll(x, n).mean())


def pooled(p, x):
    return x.where(p.pool).mean(axis=1)


def after(p, way, x=None):
    """近三天里有过一天涨或跌超过两倍日波动。x 不给就看本币，给 1 就看全场。"""
    day = push(p, 24) if x is None else flat(p, pooled(p, push(p, 24)))
    return (day * way > (2 if x is None else 1.5)).rolling(72, min_periods=1).max()


def tilt(x, n, how):
    """把近 n 小时切成四段，各取最高或最低，看这四个点的斜率。"""
    q = n // 4
    f = getattr(roll(x, q), how)()
    return (3 * f + f.shift(q) - f.shift(2 * q) - 3 * f.shift(3 * q)) / 10


def place(p, n):
    """现价在近 n 小时高低之间的位置，-1 到 1。"""
    low, high = roll(p.l, n).min(), roll(p.h, n).max()
    return 2 * (p.c - low) / (high - low) - 1


def zed(p, n):
    return (lc(p) - roll(lc(p), n).mean()) / roll(lc(p), n).std()


def calm(p, n):
    """横盘：近 n 小时净涨跌不到四分之三倍波动。"""
    return (push(p, n).abs() < .75).astype(float)


def streak(mask):
    """连续为真的小时数。"""
    m = mask.astype(float)
    total = m.cumsum()
    return total - total.where(m == 0).ffill().fillna(0)


def hits(p, k):
    return (unit(p).abs() > k).astype(float).where(unit(p).notna())


def ahead(p, h=8):
    """每根收盘往回数的 h 小时涨跌。取 shift(L-h) 就是上一个周期里接下来那 h 小时，L 不小于 h 时都是已知的。"""
    return once(p, f"_ahead{h}", lambda: roll(p.r, h).sum())


def echo(p, period, count, h=8, w=None):
    """固定周期：过去 count 个周期里，同一相位接下来 h 小时的平均涨跌除以标准误。"""
    x = ahead(p, h) if w is None else w
    past = [x.shift(period * k - h) for k in range(1, count + 1)]
    mean = sum(past) / count
    if count < 3:
        return mean / sd(p) / h ** .5
    return mean / (sum((y - mean) ** 2 for y in past) / (count - 1)) ** .5 * count ** .5


def grid(p, x, n, fn):
    """只在 0、8、16 点那根算：逐币取近 n 小时窗口交给 fn，八小时内沿用。x 可以是一列行情的元组。"""
    xs = x if isinstance(x, tuple) else (x,)
    at = np.flatnonzero((p.hour % 8 == 0) & (np.arange(len(p.hour)) >= n - 1))
    out = np.full(p.r.shape, np.nan)
    for j in range(out.shape[1]):
        w = [np.lib.stride_tricks.sliding_window_view(y.values[:, j], n)[at - n + 1] for y in xs]
        ok = np.isfinite(w[0]).all(1)
        if ok.any():
            out[at[ok], j] = fn(*(y[ok] for y in w))
    return hold(p, out)


def hold(p, out):
    return pd.DataFrame(out, p.r.index, p.r.columns).ffill(limit=7)


def since(p, x, n, how):
    """距近 n 小时最高或最低过去了几小时。"""
    return grid(p, x, n, lambda w: n - 1 - getattr(np, how)(w, axis=1).astype(float))


def rate(p, up, n):
    """近 n 小时里事件的频率，加一点底防止除零。"""
    return roll(up.astype(float), n).mean() + .5 / n


def burst(p, k=4):
    return once(p, f"_gap{k}", lambda: streak(hits(p, k) == 0).clip(upper=720))


def order(p, n):
    """排列熵：相邻三个收盘谁大谁小只有六种次序，越有规律熵越低。"""
    a, b, c = lc(p).shift(2), lc(p).shift(1), lc(p)
    code = (a < b) * 4 + (b < c) * 2 + (a < c) * 1
    share = [roll((code == v).astype(float), n).mean() for v in range(8)]
    return -sum(s * np.log(s + 1e-9) for s in share)


def bubble(p, n):
    """对数周期泡沫公式：网格找破裂时间、指数和角频率，线性部分直接解。正数是加速上冲的泡沫，越近破裂越大。"""
    t = np.linspace(0, 1, 24 if n < 48 else 48)
    pick = np.round(t * (n - 1)).astype(int)
    fits = []
    for tc in (1.05, 1.15, 1.3):
        for m in (.3, .6):
            for freq in (5, 8, 12):
                d = tc - t
                a = np.c_[np.ones_like(t), d ** m, d ** m * np.cos(freq * np.log(d)), d ** m * np.sin(freq * np.log(d))]
                fits.append((np.linalg.qr(a)[0], np.linalg.pinv(a), tc, tc ** m - (tc - 1) ** m))

    def fit(w):
        y = w[:, pick] - w[:, pick].mean(1, keepdims=True)
        whole, best, out = (y ** 2).sum(1), np.full(len(y), -1.), np.zeros(len(y))
        for q, inv, tc, span in fits:
            r2 = ((y @ q) ** 2).sum(1) / np.maximum(whole, 1e-12)
            coef = y @ inv.T
            good = (r2 > best) & (abs(coef[:, 1]) > np.hypot(coef[:, 2], coef[:, 3]))
            best, out = np.where(good, r2, best), np.where(good, -coef[:, 1] * span * r2 / tc ** 4, out)
        return out
    return grid(p, lc(p), n, fit) / sd(p) / n ** .5


def waves(p, n):
    """两层拐点：大浪的方向，和这一浪里逆着它的小浪已经出现几次、此刻是不是正在小浪里。"""
    x, big = lc(p).values, 1.5 * sd(p).values * min(n, 336) ** .5
    c = x.shape[1]
    way, top, turn, tip, count = np.zeros(c), np.full(c, np.nan), np.zeros(c), np.full(c, np.nan), np.zeros(c)
    out = np.full((3, *x.shape), np.nan)
    for t in range(len(x)):
        ok = np.isfinite(x[t]) & np.isfinite(big[t])
        new = ok & (way == 0)
        way[new], turn[new], top[new], tip[new] = 1, 1, x[t, new], x[t, new]
        top = np.where(ok, np.where(way > 0, np.fmax(top, x[t]), np.fmin(top, x[t])), top)
        flip = ok & ((top - x[t]) * way > big[t])
        way[flip] *= -1
        top[flip], turn[flip], tip[flip], count[flip] = x[t, flip], way[flip], x[t, flip], 0
        tip = np.where(ok, np.where(turn > 0, np.fmax(tip, x[t]), np.fmin(tip, x[t])), tip)
        bend = ok & ((tip - x[t]) * turn > big[t] / 4)
        turn[bend] *= -1
        tip[bend] = x[t, bend]
        count += bend & (turn != way)
        out[:, t, ok] = way[ok], count[ok], turn[ok]
    return [pd.DataFrame(y, p.r.index, p.r.columns) for y in out]


def weeks(p, first):
    """每周一零点重估一次，时刻跟日历走，实盘和回测同一刻。只看当时池里的币，返回 (行号, 那时在池里的)。"""
    return [(t, p.pool.values[t - 1]) for t in np.flatnonzero((p.r.index.dayofweek == 0) & (p.hour == 0)) if t >= first]


def peers(p):
    """每周按近四周相关，给每个币找五个最像的。返回 周起点行号 -> (币, 伙伴) 权重矩阵。"""
    def make():
        u, out = (p.r / sd(p)).clip(-5, 5).values, {}
        for t, pool in weeks(p, 672):
            x = u[t - 672:t]
            ok = pool & np.isfinite(x).all(0) & (np.ptp(np.nan_to_num(x), axis=0) > 0)
            m = np.zeros((x.shape[1],) * 2)
            if ok.sum() > 8:
                r = np.corrcoef(x[:, ok].T)
                np.fill_diagonal(r, -2)
                top = np.argsort(-r, 1)[:, :5]
                block = np.zeros_like(r)
                np.put_along_axis(block, top, .2, 1)
                m[np.ix_(ok, ok)] = block
            out[t] = m
        return out
    return once(p, "_peers", make)


def among(p, x):
    """伙伴们在 x 上的平均。"""
    v, out = np.nan_to_num(x.values), np.full(x.shape, np.nan)
    for t, m in peers(p).items():
        rows = slice(t, min(t + 168, len(v)))
        got = v[rows] @ m.T
        got[:, m.sum(1) == 0] = np.nan
        out[rows] = got
    return pd.DataFrame(out, x.index, x.columns)


def leads(p, n):
    """滞后相关：上一个八小时谁的涨跌，领先谁接下来八小时。每周用近 n 小时（不少于四周）重估。返回预测和净影响力。"""
    def make():
        u = (ahead(p) / sd(p) / 8 ** .5).clip(-4, 4).values
        a, b, w = np.full(u.shape, np.nan), np.full(u.shape, np.nan), max(n, 672)
        for t, pool in weeks(p, w + 8):
            x, y = u[t - w - 8:t - 8:2], u[t - w:t:2]
            ok = pool & np.isfinite(x).all(0) & np.isfinite(y).all(0) & (np.ptp(np.nan_to_num(x), axis=0) > 0) & (np.ptp(np.nan_to_num(y), axis=0) > 0)
            if ok.sum() < 9:
                continue
            x, y, rows = x[:, ok] - x[:, ok].mean(0), y[:, ok] - y[:, ok].mean(0), slice(t, min(t + 168, len(u)))
            r = (x / x.std(0)).T @ (y / y.std(0)) / len(x)      # r[i, j]：i 领先 j
            np.fill_diagonal(r, 0)
            a[rows][:, ok] = np.nan_to_num(u[rows][:, ok]) @ r / ok.sum() ** .5
            b[rows][:, ok] = (r.sum(1) - r.sum(0)) / ok.sum()
        return tuple(pd.DataFrame(z, p.r.index, p.r.columns) for z in (a, b))
    return once(p, f"_leads{max(n, 672)}", make)


def galaxy(p):
    """去掉三个共同因子后剩下的小时涨跌，因子每周用此前四周估。"""
    def make():
        u = p.r.values
        out = np.full(u.shape, np.nan)
        for t, pool in weeks(p, 672):
            x, rows = u[t - 672:t], slice(t, min(t + 168, len(u)))
            ok = pool & np.isfinite(x).all(0) & (np.ptp(np.nan_to_num(x), axis=0) > 0)
            if ok.sum() < 8:
                continue
            x, size = x[:, ok], x[:, ok].std(0)
            v = np.linalg.svd(x / size, full_matrices=False)[2][:3]
            now = u[rows][:, ok] / size
            out[rows][:, ok] = (now - np.nan_to_num(now) @ v.T @ v) * size
        return pd.DataFrame(out, p.r.index, p.r.columns)
    return once(p, "_galaxy", make)


def memory(p, word, h, life):
    """把每个决策时刻归成一个词，记住过去同一个词之后 h 小时平均怎么走，给出这份平均的可信度。life 是记忆半衰期，按决策次数算。"""
    at = np.flatnonzero(p.hour % 8 == 0)
    w = np.where(p.pool & word.notna(), word, -1).astype(int)[at]
    y = (roll(p.r, h).sum() / sd(p).shift(h) / h ** .5).clip(-5, 5).values[at]
    size, fade, step = int(w.max(initial=0)) + 1, .5 ** (1 / life), h // 8
    n, s, q, out = np.zeros(size), np.zeros(size), np.zeros(size), np.full(p.r.shape, np.nan)
    for t in range(len(at)):
        n, s, q = n * fade, s * fade, q * fade
        if t >= step:
            old, got = w[t - step], y[t]
            ok = (old >= 0) & np.isfinite(got)
            np.add.at(n, old[ok], 1); np.add.at(s, old[ok], got[ok]); np.add.at(q, old[ok], got[ok] ** 2)
        m = s / np.maximum(n, 1)
        score = np.where(n >= 20, m / np.sqrt(np.maximum(q / np.maximum(n, 1) - m ** 2, 1e-6) / np.maximum(n, 1)), 0)
        out[at[t]] = np.where(w[t] >= 0, score[np.maximum(w[t], 0)], np.nan)
    return hold(p, out)


def alike(p, n):
    """相似日：走势形状、波动、放量和资金费拼成一组特征，在近三十天全池里找五十个最像的时刻，看它们之后的平均走法和分歧。"""
    h, at = min(max(n // 3 // 8 * 8, 8), 72), np.flatnonzero(p.hour % 8 == 0)
    q = max(n // 6, 1)
    f = [push(p, q).shift(q * j) for j in range(6)] + [2 * np.log(std(p, max(q, 12)) / sd(p)), ratio(p.t, n), (roll(p.fr, 24).mean() - 1e-4) * 3e3]
    f = np.stack([x.clip(-4, 4).values[at] for x in f], 2)
    y = (roll(p.r, h).sum() / sd(p).shift(h) / h ** .5).clip(-5, 5).values[at]
    y = np.r_[y[h // 8:], np.full((h // 8, y.shape[1]), np.nan)]      # 第 j 行是 j 之后 h 小时，下面只取 j + h 不晚于现在的
    ok, out = np.isfinite(f).all(2) & p.pool.values[at], np.full(p.r.shape, np.nan)
    for t in range(90, len(at)):
        a, b = max(0, t - h // 8 - 90), t - h // 8 + 1
        good, me = ok[a:b] & np.isfinite(y[a:b]), np.flatnonzero(ok[t])
        if good.sum() < 1000 or not len(me):
            continue
        base, then, now = f[a:b][good], y[a:b][good], f[t, me]
        gap = (now ** 2).sum(1)[:, None] + (base ** 2).sum(1) - 2 * now @ base.T
        near = then[np.argpartition(gap, 50, 1)[:, :50]]
        out[at[t], me] = near.mean(1) / near.std(1) * 50 ** .5
    return hold(p, out)


def transit(p, n):
    """凌星搜索：8 小时到 n/3 的各种周期都折叠一遍，取最显著的那个周期，看它接下来八小时该涨还是该跌。"""
    best = None
    for period in sorted({int(round(x / 4)) * 4 for x in np.geomspace(8, max(n // 3, 8), 14)}):
        if n // period >= 3:
            x = echo(p, period, min(n // period, 28)).clip(-20, 20)
            best = x if best is None else best.where(best.abs() >= x.abs(), x)
    return best


def crowd(p, n):
    """近 n 小时成交在各价位的分布，24 格。返回离最密价位多远，和上方、下方一倍波动内的成交占比之差。"""
    def make():
        spot, void = np.full(p.r.shape, np.nan), np.full(p.r.shape, np.nan)
        at = np.flatnonzero((p.hour % 8 == 0) & (np.arange(len(p.hour)) >= n - 1))
        for j in range(p.r.shape[1]):
            w, v = (np.lib.stride_tricks.sliding_window_view(y.values[:, j], n)[at - n + 1] for y in (lc(p), p.t))
            ok = np.isfinite(w).all(1) & np.isfinite(v).all(1)
            if not ok.any():
                continue
            w, v = w[ok], v[ok]
            low, wide = w.min(1, keepdims=True), np.maximum(np.ptp(w, axis=1, keepdims=True), 1e-9)
            bin_ = np.minimum(((w - low) / wide * 24).astype(int), 23)
            count = np.bincount((np.arange(len(w))[:, None] * 24 + bin_).ravel(), v.ravel(), len(w) * 24).reshape(-1, 24)
            level = low + (np.argmax(count, 1)[:, None] + .5) / 24 * wide
            spot[at[ok], j] = w[:, -1] - level[:, 0]
            gap, near, total = w - w[:, -1:], wide / 4, v.sum(1)
            void[at[ok], j] = ((v * ((gap < 0) & (gap > -near))).sum(1) - (v * ((gap > 0) & (gap < near))).sum(1)) / np.maximum(total, 1e-9)
        return hold(p, spot), hold(p, void)
    return once(p, f"_crowd{n}", make)


def spike(p):
    """每根小时线的下影和上影，按近一周平均振幅归一。"""
    def make():
        size = roll(p.wide, 168).mean().shift(1)
        return (np.minimum(p.o, p.c) - p.l) / size, (p.h - np.maximum(p.o, p.c)) / size
    return once(p, "_spike", make)


def needle(p, n):
    """近 n/12 小时（不少于八小时）里最近一根插针：方向（下插为正）、长短、针尖、针根、过了几小时。"""
    def make():
        w, (down, up) = max(8, n // 12), spike(p)
        way = np.sign(down - up).where(np.maximum(down, up) > 1.5)
        size = np.maximum(down, up).where(way.notna())
        tip = p.l.where(way > 0, p.h).where(way.notna())
        root = np.minimum(p.o, p.c).where(way > 0, np.maximum(p.o, p.c)).where(way.notna())
        age = streak(way.isna())
        return [x.ffill(limit=w - 1) for x in (way, size, tip, root)] + [age.where(age < w)]
    return once(p, f"_needle{max(8, n // 12)}", make)


def hurt(p, n):
    """针还剩几成没弹回，0 到 1。"""
    way, size, tip, root, age = needle(p, n)
    return (1 - (p.c - tip) / (root - tip)).clip(0, 1)


def freeze(p, n):
    """三个状态（涨、平、跌）的隐马尔可夫滤波，换状态的概率是 1/n。返回涨的概率减跌的概率。"""
    def make():
        u, stay = unit(p).clip(-4, 4).values, 1 / n
        mean = np.array([1, 0, -1])[:, None] * min(3 / n ** .5, .8)
        prob, out = np.full((3, u.shape[1]), 1 / 3), np.full(u.shape, np.nan)
        for t in range(len(u)):
            ok = np.isfinite(u[t])
            prob = prob * (1 - 1.5 * stay) + .5 * stay
            like = prob * np.exp(-.5 * (np.nan_to_num(u[t]) - mean) ** 2)
            prob = np.where(ok, like / like.sum(0), 1 / 3)
            out[t] = np.where(ok, prob[0] - prob[2], np.nan)
        return pd.DataFrame(out, p.r.index, p.r.columns)
    return once(p, f"_freeze{n}", make)


def cusum(p, n):
    """累积和变点：往上和往下各攒一个，超过门槛就报警清零。返回还没散掉的报警。"""
    u, slack, bar = unit(p).clip(-4, 4).fillna(0).values, 1.5 / n ** .5, .75 * n ** .5
    up, down, out = np.zeros(u.shape[1]), np.zeros(u.shape[1]), np.zeros(u.shape)
    for t in range(len(u)):
        up, down = np.maximum(up + u[t] - slack, 0), np.maximum(down - u[t] - slack, 0)
        out[t] = (up > bar) * 1. - (down > bar)
        up, down = np.where(up > bar, 0, up), np.where(down > bar, 0, down)
    return pd.DataFrame(out, p.r.index, p.r.columns).ewm(halflife=max(n // 8, 4)).mean().where(sd(p).notna())


def elo(p, n):
    """等级分：每八小时两两比谁涨得多，赢了加分，赢强的加得多。"""
    at, x = np.flatnonzero(p.hour % 8 == 0), ahead(p).where(p.pool).values
    score, out = np.zeros(x.shape[1]), np.full(x.shape, np.nan)
    for t in at:
        score *= 1 - 16 / n
        ok = np.isfinite(x[t])
        if ok.sum() > 7:
            v, s = x[t, ok], score[ok]
            won, hope = (v[:, None] > v).mean(1), (1 / (1 + 10 ** ((s - s[:, None]) / 4))).mean(1)
            score[ok] = s + 16 / n ** .5 * (won - hope)
            out[t, ok] = score[ok]
    return hold(p, out)


def purse(p, bets, n):
    """几种简单做法各自近 n 小时在全池赚没赚，按成绩加权合成一个方向。"""
    total = 0
    for x in bets:
        way = np.sign(x)
        won = pooled(p, way.shift(8) * ahead(p) / sd(p))
        total = total + way.mul(np.tanh(roll(won, max(n, 72)).mean() / roll(won, max(n, 72)).std() * (max(n, 72) / 8) ** .5 / 2), axis=0)
    return total / len(bets)


def shift_of(p):
    """换岗：亚洲、欧洲、美洲三个八小时，谁的涨跌近来最能延续。"""
    return pooled(p, (ahead(p).shift(8) / sd(p)).clip(-9, 9) * (ahead(p) / sd(p)).clip(-9, 9))


def together(p, n):
    """全池平均两两相关。"""
    u = unit(p).clip(-5, 5).where(p.pool)
    count, mean = u.count(axis=1), u.mean(axis=1)
    return (roll(mean ** 2, n).mean() / roll((u ** 2).mean(axis=1), n).mean() * count.clip(lower=2) - 1) / (count.clip(lower=2) - 1)


def tier(p, low, high, x):
    return x.where((p.rank >= low) & (p.rank <= high)).mean(axis=1)


def both(a, b):
    """两样同时升才算数。"""
    return np.minimum(a, b).clip(lower=0)


def stick(p, n):
    """一小时自相关。"""
    return roll(p.r, n).corr(p.r.shift(1))


def spring(p, n):
    """回中速度：价格每小时往均值收回几成，按窗口长度放大。负数是不回中。"""
    x = lc(p).shift(1)
    return -roll(p.r, n).cov(x) / roll(x, n).var() * n / 4


def loose(p, n):
    """方差比：n/6 小时的波动比一小时的波动，小于一是原地打转。"""
    q = max(n // 6, 4)
    return roll(roll(p.r, q).sum() ** 2, n).mean() / q / roll(p.r ** 2, n).mean()


def clock(p, n):
    """接下来这个八小时时段，过去每单位成交能推多远，比三个时段的平均低多少。"""
    x = np.log(roll(p.r.abs(), 8).sum() / roll(p.t, 8).sum())
    days = max(n // 24, 3)
    same = sum(x.shift(24 * k - 8) for k in range(1, days + 1)) / days
    return same - sum(x.shift(8 * k) for k in range(3 * days)) / 3 / days


def near(p, g):
    """离最近整数关口多远，按八小时波动归一。g 是关口密度。"""
    step = 10 ** np.floor(lc(p) / np.log(10)) / g
    return (p.c - np.round(p.c / step) * step) / p.c / sd(p) / 8 ** .5, np.floor(p.c / step) - np.floor(p.c.shift(8) / step)


def ages(p, x):
    """当前连续同向走了多久，和过去各段平均寿命比。"""
    way = np.sign(x)
    run = streak((way == way.shift(1)) & way.ne(0)).clip(upper=720)
    ended = run.shift(1).where(run == 0)
    return way * (1 - run / ended.rolling(720, min_periods=1).mean().clip(lower=2)).clip(-3, 1)


def weekday(p):
    return p.r.index.dayofweek.values


def bands(p, a, b):
    return np.log(roll(p.c, max(a, 1)).mean() / roll(p.c, b).mean()) / sd(p) / b ** .5


def oddity(x, m=168):
    """比自己近 m 小时常态高出几个标准差。"""
    return ((x - roll(x, m).mean()) / roll(x, m).std()).clip(-4, 4)


def stillness(p, n):
    """越没走动越接近 1。"""
    return np.exp(-push(p, n) ** 2)


def eve(p, n):
    """近一天成交额的起伏形状，和全池大涨之前一天的平均形状有多像，大跌之前的算反的。"""
    z = oddity(np.log(p.t.where(p.t > 0)).ffill())
    then = (roll(p.r.sub(p.m, axis=0), 24).sum() / sd(p).shift(24) / 24 ** .5).clip(-4, 4).where(p.pool.shift(24, fill_value=False))
    form = [roll((z.shift(24 + j) * then).mean(axis=1), n).mean() for j in range(24)]
    return sum(z.shift(j).mul(f - sum(form) / 24, axis=0) for j, f in enumerate(form))


def curve(p, n):
    """上涨而且越涨越快时，对数价格的二次弯曲有多明显，其余记零。"""
    a = np.linspace(-1, 1, n)
    b = a ** 2 - (a ** 2).mean()
    a, b = a / np.linalg.norm(a), b / np.linalg.norm(b)

    def fit(w):
        w = w - w.mean(1, keepdims=True)
        x, y = w @ a, w @ b
        return np.where((x > 0) & (y > 0), y / np.sqrt(np.maximum((w ** 2).sum(1) - x ** 2 - y ** 2, 0) + 1e-10 * n), 0.)
    return grid(p, lc(p), n, fit)


def swell(p, n):
    """成交最大那小时之前的量比之后大多少，乘当时的涨跌方向：慢慢堆起来的，还是突然冒出来的。"""
    w, row = max(4, n // 6), np.arange(n)

    def fit(t, u):
        peak = t.argmax(1)[:, None]
        old, new = (row < peak) & (row >= peak - w), (row > peak) & (row <= peak + w)
        a, b = ((t * x).sum(1) / np.maximum(x.sum(1), 1) + 1 for x in (old, new))
        way = (u * ((row == peak) | (row == peak - 1))).sum(1).clip(-4, 4)
        return np.where((old.sum(1) >= 3) & (new.sum(1) >= 2), np.log(a / b) * way, 0.)
    return grid(p, (p.t, unit(p).clip(-6, 6).fillna(0)), n, fit)


def slide(p, n):
    """下跌越来越快时，按现在的加速推离失速还有多近。"""
    m = max(4, n // 6)
    now = -push(p, m)
    old = now.shift(m)
    return roll(((now - old) / now * now.clip(0, 4)).where((old > 0) & (now > old), 0).where(old.notna()), m).mean()


def plunges(p, n):
    """超过中位幅度的下跌小时里，大跌的比重比自己更长时间高多少。"""
    cut = roll(p.r.abs(), 168).median()
    hit = (p.r < 0) & (-p.r > cut) & (cut > 0)
    over = np.log((-p.r / cut).where(hit)).fillna(0).where(cut.notna())
    part = [roll(over, k).sum() / (roll(hit * 1., k).sum() + 2) for k in (n, min(4 * n, 1344))]
    return part[0] - part[1]


def rumble(p, n):
    """最大下跌那小时之后的波动，比按时间反比衰减该剩下的多多少。"""
    w, row, harm = max(12, n // 4), np.arange(n), np.r_[0, np.cumsum(1 / np.arange(1, n + 1))]

    def fit(u, size):
        worst = u.argmin(1)
        age, peak = n - 1 - worst, worst[:, None]
        old, new = ((size * x).sum(1) / np.maximum(x.sum(1), 1) + 1e-9 for x in ((row < peak) & (row >= peak - w), row > peak))
        due = np.log1p(np.maximum(-u.min(1), 0) * harm[age] / np.maximum(age, 1))
        return np.where((age >= 3) & (worst >= 6), np.log(new / old) - due, 0.)
    return grid(p, (unit(p).clip(-12, 12), p.r.abs()), n, fit)


def zigzag(p, n):
    """近三分之一时间里价格掉头比之前密多少，乘整段涨跌方向。"""
    way, m = np.sign(roll(lc(p), 3).mean().diff().round(10)), n // 3
    turned = (way * way.shift(1) < 0).astype(float).where(way.shift(1).notna())
    return np.log((roll(turned, m).sum() + 1) / (roll(turned, n - m).mean().shift(m) * m + 1)) * push(p, n).clip(-2, 2)


def walls(p, n):
    """到箱顶附近和箱底附近之后四小时的平均涨跌相加，看哪一边更挡不住，越横盘越算数。"""
    low, high = roll(lc(p), n).min(), roll(lc(p), n).max()
    spot, step = ((lc(p) - low) / (high - low)).shift(4), push(p, 4).clip(-4, 4)
    return sum(roll(step * x, n).sum() / (roll(x, n).sum() + 4) for x in ((spot > .75) * 1., (spot < .25) * 1.)).where(spot.notna()) * stillness(p, n)


def knocks(p, n, edge):
    """碰到区间最高附近几次、碰到最低附近几次，离开再回来才算另一次。"""
    def fit(side):
        def times(h, l):
            top, bottom = h.max(1, keepdims=True), l.min(1, keepdims=True)
            x = l <= bottom + edge * (top - bottom) if side else h >= top - edge * (top - bottom)
            return (x[:, 1:] & ~x[:, :-1]).sum(1) + x[:, 0] * 1.
        return times
    return once(p, f"_knocks{n}-{edge}", lambda: [grid(p, (np.log(p.h), np.log(p.l)), n, fit(x)) for x in (0, 1)])


def linger(p, n):
    """振幅最大那小时之后，平均价离那小时收盘多远，来回晃得越多打折越多。"""
    row = np.arange(n)

    def fit(wide, x, r):
        peak = wide.argmax(1)
        size, late, age = np.maximum(wide.max(1), 1e-5), row > peak[:, None], np.maximum(n - 1 - peak, 1)
        stay = (x * late).sum(1) / age - x[np.arange(len(x)), peak]
        return np.where(peak < n - 2, (stay / size).clip(-5, 5) / (1 + (r * late).sum(1) / age ** .5 / size), 0.)
    return grid(p, (np.log(p.h / p.l), lc(p), p.r.abs()), n, fit)


def outflow(p, n):
    """自己成交份额和前两名份额同动的程度，乘前两名份额近来的变化。"""
    t = roll(p.t, 8).sum()
    whole = np.log(t.where(p.pool).sum(axis=1))
    share, big = np.log(t.where(t > 0)).sub(whole, axis=0).ffill(), np.log(t.where(p.rank <= 2).sum(axis=1)) - whole
    return roll(share.diff(8), n).corr(flat(p, big.diff(8))).mul(roll(big, max(8, n // 4)).mean() - roll(big, n).mean(), axis=0)


def heralds(p, n):
    """池里哪些币过去总是早四小时动，把它们刚才四小时的涨跌按各自的带动强度传给本币。"""
    z = np.nan_to_num((roll(p.r.sub(p.m, axis=0), 4).sum() / sd(p) / 2).clip(-4, 4).values)
    out = np.full(z.shape, np.nan)
    for t in np.flatnonzero((p.hour % 8 == 0) & (np.arange(len(z)) >= n + 4)):
        first = np.flatnonzero(p.pool.values[t])
        x, y = z[t - n - 3:t - 3, first], z[t - n + 1:t + 1]
        c = x.T @ y / np.sqrt(np.outer((x ** 2).sum(0), (y ** 2).sum(0)) + 1e-6)
        c = np.sign(c) * np.maximum(abs(c) - 2 / n ** .5, 0)
        c[np.arange(len(first)), first] = 0
        out[t] = z[t, first] @ c
    return hold(p, out).where(sd(p).notna())


def waiting(p, n):
    """全池大涨（减大跌）的币正在变多时，自己还没大动过的程度，乘和全池同动的程度。"""
    z, m, out = roll(p.r.sub(p.m, axis=0), 12).sum() / sd(p) / 12 ** .5, max(8, n // 3), 0
    for way in (1, -1):
        hit = (z * way > 1.5).astype(float).where(z.notna())
        many = pooled(p, roll(hit, m).max())
        out = out + way * ((1 - (6 * roll(hit, n).mean()).clip(upper=1)) * link(p, 168).clip(lower=0)).mul(many - many.shift(m), axis=0)
    return out


def sticky(p, n):
    """偏离短期均价后一小时还留着多少，后半段比前半段高多少。"""
    gap, m = lc(p) - roll(lc(p), max(6, n // 4)).mean(), n // 2
    x = np.arctanh(roll(gap, m).corr(gap.shift(1)).clip(-.99, .99))
    return x - x.shift(m)


def next_fee(p, n):
    """用现在的溢价按交易所公式算出下次资金费，减去近段平均资金费。"""
    x = roll(p.p, 8).mean()
    return x + (1e-4 - x).clip(-5e-4, 5e-4) - roll(p.fr, n).mean()


def same_hours(p, n):
    """接下来八小时这个钟点段在过去每一天里的平均涨跌，减去所有钟点的平均。"""
    x = roll(unit(p).clip(-5, 5), 8).sum()
    return sum(x.shift(24 * k - 8) for k in range(1, n // 24 + 1)) / (n // 24) - roll(x, max(n, 48)).mean()


def follow_up(p, n):
    """别的币大涨增多后本币随后大涨的历史系数，乘现在大涨的币比平常多几成，自己已经大涨的不算。"""
    big = (push(p, 8) > 2).astype(float).where(sd(p).notna())
    hot, w = big.rolling(24, min_periods=1).max(), 2 * n + 120
    x = flat(p, pooled(p, hot))
    return roll(big, w).cov(x.shift(8)) / roll(x.shift(8), w).var() * (x - roll(x, w).mean()) * (1 - hot)


def altitude(p, n):
    """大涨途中，价格越高时每小时涨得越快还是越慢，和全池中位比。"""
    x = (-spring(p, n) * 4 / n).clip(-1, 1)
    return x.sub(x.where(p.pool).median(axis=1), axis=0) * ((lc(p) - roll(lc(p), n).min()) / sd(p) / n ** .5 - .7).clip(0, 3)


def per_trade(p, n):
    """上涨小时每单位成交额推动的幅度，比下跌小时大多少。"""
    a, b = (np.log(roll(p.r.abs().where(x, 0), n).sum() / roll(p.t.where(x, 0), n).sum()) for x in (p.r > 0, p.r < 0))
    return a - b


def sway(p, n):
    """去掉直线后找最明显的来回周期，按现在走到哪一步推接下来四分之一周期的涨跌，周期越不明显打折越多。"""
    t = np.arange(n) - (n - 1) / 2

    def fit(w):
        w = w - w.mean(1, keepdims=True)
        w = w - (w @ t / (t @ t))[:, None] * t
        tone = np.stack([w @ np.exp(-2j * np.pi * q * np.arange(1 - n, 1) / n) * 2 / n for q in (2, 3, 4, 6)])
        main = np.take_along_axis(tone, abs(tone).argmax(0)[None], 0)[0]
        return (main * (1j - 1)).real * np.clip(abs(main) ** 2 / 2 / np.maximum((w ** 2).mean(1), 1e-12), 0, 1)
    return grid(p, lc(p), n, fit) / sd(p) / n ** .5


def lookup(p, word, y, h):
    """把每个时刻归成一个词，数近千小时全池里同一个词之后 h 小时的平均结果，见得少就往零收。y 是 h 小时以后才知道的结果，所以只对 h 小时前的词。"""
    was, out = word.shift(h).where(p.pool & y.notna()), 0
    for k in np.unique(word.stack().values):
        hit = was == k
        mean = roll(y.where(hit, 0).sum(axis=1), 1000).sum() / (roll(hit.sum(axis=1) * 1., 1000).sum() + 400)
        out = out + (word == k).mul(mean, axis=0)
    return out.where(word.notna())


def next_record(p, n):
    """按距上次新高、新低各过了多久，数近来同样情形之后八小时先创新高还是新低。"""
    top, bottom = roll(lc(p), n).max(), roll(lc(p), n).min()
    word = sum(np.floor((since(p, lc(p), n, x) / n) ** .5 * 8).clip(0, 7) * k for x, k in (("argmax", 8), ("argmin", 1)))
    return lookup(p, word, (roll(lc(p), 8).max() > top.shift(8)) * 1. - (roll(lc(p), 8).min() < bottom.shift(8)) * 1., 8)


def small_big(p, n):
    """小幅波动小时的涨跌偏向，减大幅波动小时的涨跌偏向。"""
    small = p.r.abs() < roll(p.r.abs(), n).median()
    a, b = (roll(p.r.where(x, 0), n).sum() / roll(p.r.abs().where(x, 0), n).sum() for x in (small, ~small))
    return a - b


def shade(p):
    """下影、上影的对数长度，按波动归一。"""
    top, bottom = np.maximum(p.o, p.c), np.minimum(p.o, p.c)
    return np.log(bottom / p.l) / sd(p).shift(1), np.log(p.h / top) / sd(p).shift(1)


def after_wick(p, n):
    """长影线出现后第三到第八小时的涨跌，减头两小时的涨跌。"""
    size = (np.maximum(*shade(p)) - 1.5).clip(0, 5).shift(8)
    return roll(size * (roll(unit(p), 6).sum() / 6 ** .5 - roll(unit(p), 2).sum().shift(6) / 2 ** .5), n).sum() / n ** .5


def scars(p, n):
    """现价附近过去长下影最低价有多密，减长上影最高价的密度。最近八小时的不算。"""
    down, up = ((x - 1).clip(lower=0).fillna(0) for x in shade(p))

    def fit(c, a, low, b, high, w):
        a, b = (k * np.exp(-np.minimum(((c[:, -1:] - x) / w[:, -1:]) ** 2, 50)) for k, x in ((a, low), (b, high)))
        return (a - b)[:, :-8].sum(1)
    return grid(p, (lc(p), down, np.log(p.l), up, np.log(p.h), sd(p) * 12 ** .5), n, fit)


def earlier(p, n):
    """池里两两比谁总是先动，用先动的那些币最近四小时的涨跌推本币。"""
    z, w = p.r.sub(p.m, axis=0) / sd(p), n + 72
    z, out = np.nan_to_num(z.clip(-4, 4).values), np.full(p.r.shape, np.nan)
    x = np.nan_to_num(roll(pd.DataFrame(z), 4).sum().values)
    for t in np.flatnonzero((p.hour % 8 == 0) & (np.arange(len(z)) >= w)):
        j = np.flatnonzero(p.pool.values[t])
        c = x[t - w:t, j].T @ z[t - w + 1:t + 1, j] / w / 2
        c = np.where(abs(c - c.T) > 2 * (2 / w) ** .5, c - c.T, 0)
        out[t, j] = x[t, j] @ c
    return hold(p, out)


def camps(p, n):
    """前五、六到十二、十三到二十三组的涨跌差占全部差异几成，乘本币那一组的强弱。"""
    x = roll(p.r, n).sum()
    x = x.sub(pooled(p, x), axis=0).where(p.pool)
    own = sum(((p.rank >= a) & (p.rank <= b)).mul(tier(p, a, b, x).fillna(0), axis=0) for a, b in ((1, 5), (6, 12), (13, 20)))
    size = (x ** 2).mean(axis=1)
    return own.div(size ** .5, axis=0).mul(pooled(p, own ** 2) / size, axis=0)


def unled(p, n):
    """距上次进入全池涨幅前列过了多久。"""
    m = max(4, n // 6)
    return np.log1p(streak(push(p, m).where(p.pool).rank(axis=1, pct=True) <= .85).clip(upper=2 * n) / m).where(sd(p).notna())


def weary(p, n):
    """偏离均价后回来变慢、偏离又变大的程度，方向取原趋势的反向。"""
    gap, m = lc(p) - lc(p).ewm(halflife=max(3, n / 12)).mean(), n // 2
    keep, wide = roll(gap, m).corr(gap.shift(1)), np.log(roll(gap, m).std())
    return -np.tanh(push(p, n)) * ((keep - keep.shift(m)) * m ** .5 + 2 * (wide - wide.shift(m))).clip(lower=0)


def off_beat(p, n):
    """涨跌次数累计的低点比价格低点早多少，减高点早多少。"""
    s = np.sign(p.r).fillna(0).cumsum().where(p.c.notna())
    return (since(p, s, n, "argmin") - since(p, lc(p), n, "argmin") - since(p, s, n, "argmax") + since(p, lc(p), n, "argmax")) / n


def three_way(x):
    """跌、平、涨记成 0、1、2。"""
    return ((x > .5) * 1. - (x < -.5) * 1. + 1).where(x.notna())


def decouple(p, n):
    """近来和全池共有的部分比平时少了多少，乘扣掉全池后的涨跌。"""
    s, g = max(12, n // 4), max(72, 2 * n)
    tie = [-.5 * np.log(1 - link(p, w).clip(-.9995, .9995) ** 2) for w in (s, g)]
    return (tie[1] - tie[0]).clip(lower=0) * (roll(p.r, s).sum() - beta(p, g).mul(roll(p.m, s).sum(), axis=0)) / sd(p) / s ** .5


def accepted(p, n):
    """近来成交额里落在前高以上的比例，减落在前低以下的比例。"""
    w = max(6, n // 4)

    def fit(h, l, t):
        top, bottom, a, b, v = h[:, :-w].max(1, keepdims=True), l[:, :-w].min(1, keepdims=True), h[:, -w:], l[:, -w:], t[:, -w:]
        size = np.maximum(a - b, 1e-12)
        return (((a - top) / size).clip(0, 1) * v - ((bottom - b) / size).clip(0, 1) * v).sum(1) / np.maximum(v.sum(1), 1e-9)
    return grid(p, (p.h, p.l, p.t), n + w, fit)


def precedent(p, n):
    """现在正急涨时，本币过去同样急涨之后平均又走了多少，次数少就向全池平均靠。"""
    m = min(max(n // 14, 3), 48)
    now = (push(p, m) > 1.5) * 1.
    got, was = roll(p.r.sub(p.m, axis=0), 2 * m).sum() / sd(p).shift(2 * m) / (2 * m) ** .5, now.shift(2 * m)
    a, b = ((x * was).fillna(0).rolling(1008, min_periods=1).sum() for x in (got, got.notna() * 1.))
    return a.add(20 * a.where(p.pool).sum(axis=1) / (b.where(p.pool).sum(axis=1) + 100), axis=0) / (b + 20) * now.where(sd(p).notna())


def settled(p, n):
    """资金费结算后一小时涨跌减结算前一小时涨跌，按费率大小加权。"""
    w = (p.fr.abs() + 5e-5).where(p.f.notna(), 0)
    return roll((unit(p) - unit(p).shift(1)) * w, n).sum() / roll(w, n).sum()


def calmer(p, n):
    """急跌之后实际波动比按时间衰减该有的低多少。"""
    x = -roll(p.r, 8).sum() / sd(p).shift(8) / 8 ** .5
    worst, age = roll(x, n).max(), since(p, x, n, "argmax")
    return (.8 + worst / 8 ** .5 * (1 + age / 8) ** -.7 - roll(p.r.abs(), 8).mean() / sd(p).shift(8)).where((worst > 2.5) & (age >= 4), 0).where(age.notna())


def joint_fall(p, n):
    """全池大跌的小时里本币也大跌的比例，近期减长期。"""
    bad = flat(p, (p.m < -1.28 * roll(p.m, 336).std()) * 1.)
    hit = (p.r < -1.28 * sd(p)) * bad
    usual = (roll(hit, 1344).sum() + 1) / (roll(bad, 1344).sum() + 2)
    return (roll(hit, n).sum() + 3 * usual) / (roll(bad, n).sum() + 3) - usual


def friday(p, n):
    """周五传统期货收盘那刻的价到现价的距离，周日重开以后还没回去过才算，回去过就清零。"""
    c, h, l, size, out = p.c.values, p.h.values, p.l.values, sd(p).values * 7, np.zeros(p.c.shape)
    for t in np.flatnonzero((p.r.index.dayofweek == 4) & (p.hour == 20)):
        a, b = t + 49, min(len(c), t + 50 + n)
        if a < b:
            high = np.fmax.accumulate(np.r_[c[a:a + 1], h[a + 1:b]])
            low = np.fmin.accumulate(np.r_[c[a:a + 1], l[a + 1:b]])
            open_ = np.where(c[t] > c[a], high < c[t], low > c[t])
            out[a:b] += np.nan_to_num(np.where(open_, np.log(c[t] / c[a:b]) / size[a:b], 0))
    return pd.DataFrame(out, p.r.index, p.r.columns).where(sd(p).notna())


def main_cycle(p, n):
    """找出涨跌里最强的循环周期，按它推下八小时涨跌，越不明显打折越多。"""
    back = np.arange(1 - n, 1)

    def fit(w):
        w = w - w.mean(1, keepdims=True)
        rates = 2 * np.pi * np.array([q for q in (2, 3, 4, 6, 8, 12) if n / q >= 6]) / n
        tone = np.stack([w @ np.exp(-1j * f * back) for f in rates])
        power = 2 * abs(tone) ** 2 / n / np.maximum((w ** 2).sum(1), 1e-12)
        gain = np.stack([(x * np.exp(1j * f * np.arange(1, 9)).sum()).real * 2 / n for x, f in zip(tone, rates)])
        return np.take_along_axis(gain * power, power.argmax(0)[None], 0)[0]
    return grid(p, p.r, n, fit) / sd(p)


def milestone(p, n):
    """刚站上还是刚跌破最近的整数价位，离得越近数值越大。"""
    size, best, level = 10 ** np.floor(np.log10(p.c)), np.inf, p.c * np.nan
    for k in (1, 1.5, 2, 2.5, 3, 3.5, 4, 4.5, 5, 6, 7, 8, 9, 10):
        gap = np.log(p.c / size / k).abs()
        best, level = np.minimum(best, gap), level.where(gap >= best, k * size)
    under = grid(p, (p.c, level), n, lambda c, x: (c < x[:, -1:]).mean(1))
    return np.exp(-best / sd(p) / 24 ** .5) * (under - (p.c < level))


def up_hours(p, n):
    """上涨小时的占比，减按涨跌总幅度推算该有的占比。"""
    a, b = ((roll((p.r * way).clip(lower=0), n).sum() + 1e-6) ** .64 for way in (1, -1))
    return roll((p.r > 0) + .5 * (p.r == 0), n).mean() - a / (a + b)


def claims(p, n):
    """收资金费一方的收入，除以它碰上反向大波动的平均损失。"""
    paid = roll(p.f.fillna(0), n).sum() / n
    up, down = (roll((p.r * way).where(p.r * way > 1.5 * sd(p), 0), max(n, 336)).mean() + .02 * sd(p) for way in (1, -1))
    return (-paid).clip(lower=0) / down - paid.clip(lower=0) / up


def open_wicks(p, n):
    """上方还没再碰到过的长上影，减下方没再碰到过的长下影，离现价越近越算数。"""
    down, up = (x.where(x > 1.2, 0) for x in shade(p))

    def fit(c, a, low, b, high, w):
        later = lambda x: np.c_[np.maximum.accumulate(x[:, ::-1], axis=1)[:, ::-1][:, 1:], np.full(len(x), np.inf)]
        a, b = (k * (later(x * way) < x * way) * np.exp(-np.clip((x - c[:, -1:]) * way / w[:, -1:], 0, 50)) for k, x, way in ((a, low, -1), (b, high, 1)))
        return (b - a).sum(1)
    return grid(p, (lc(p), down, np.log(p.l), up, np.log(p.h), sd(p) * max(24, n / 4) ** .5), n, fit)


def surprise(p, n):
    """每一轮和池里别的币比涨跌的胜率，减按双方近来积分该有的胜率。"""
    m, c = max(2, n // 12), p.r.shape[1]
    x, score, out = roll(p.r, m).sum().values, np.zeros((2, c)), np.full(p.r.shape, np.nan)
    for t in np.flatnonzero((p.r.index.dayofyear.values * 24 + p.hour) % m == 0):
        j = np.flatnonzero(np.isfinite(x[t]) & p.pool.values[t])
        if len(j) > 7:
            a, b, s = x[t, :, None], x[t, j], score[0]
            gap = ((a > b) + .5 * (a == b)).mean(1) - (1 / (1 + 10 ** ((s[j] - s[:, None]) / 400))).mean(1)
            score = np.where(np.isfinite(x[t]), [.8 * s + 120 * gap, .6 * score[1] + .4 * gap], 0)
            out[t] = np.where(np.isfinite(x[t]), score[1], np.nan)
    return pd.DataFrame(out, p.r.index, p.r.columns).ffill(limit=m - 1)


def baton(p, n):
    """池里分四档，刚才最强的是哪一档，近千小时里这种情形之后本币那一档平均多涨多少。"""
    m, band, out = max(2, n // 12), ((1, 2), (3, 6), (7, 12), (13, 20)), 0
    x = pd.DataFrame({k: tier(p, *b, push(p, m)) for k, b in enumerate(band)})
    x = x.sub(x.mean(axis=1), axis=0).fillna(0)
    best = x.idxmax(axis=1)
    for i in range(4):
        was = (best.shift(m) == i) * 1.
        for k, (a, b) in enumerate(band):
            out = out + ((p.rank >= a) & (p.rank <= b)).mul(roll(x[k] * was, 1000).sum() / (roll(was, 1000).sum() + 6 * m) * (best == i), axis=0)
    return out.where(sd(p).notna())


def drifted(p, n):
    """近期涨跌分布和长期分布差多大，乘偏移的方向。"""
    z, s, g, out = p.r / sd(p), max(12, n // 4), min(4 * n, 1344), 0
    for a, b in ((-np.inf, -1.5), (-1.5, -.5), (-.5, .5), (.5, 1.5), (1.5, np.inf)):
        hit = ((z > a) & (z <= b)) * 1.
        old = (roll(hit, g).sum() + 1) / (g + 5)
        new = (roll(hit, s).sum() + 5 * old) / (s + 5)
        out = out + new * np.log(new / old)
    return out * np.tanh((roll(z, s).mean() - roll(z, g).mean()) * s ** .5)


def leftover(p, n):
    """最近 n 小时最大一跳之后，大波动次数比按时间倒数衰减该有的多几成，方向随那一跳。"""
    u, e, row = unit(p).clip(-8, 8).fillna(0), hits(p, 2).fillna(0).cumsum(), lambda w: np.arange(len(w))
    age, way, count = (grid(p, (u, e), n, f) for f in (lambda w, z: n - 1. - abs(w).argmax(1), lambda w, z: np.sign(w[row(w), abs(w).argmax(1)]), lambda w, z: z[:, -1] - z[row(w), abs(w).argmax(1)]))
    more = count / np.log1p(age / 2 + .5)
    return way * (np.log(more + .5) - np.log(more.rolling(672, min_periods=168).mean() + .5))


def taker(p):
    """主动净买占比，1 全是买，-1 全是卖，没成交记 0。"""
    return once(p, "_taker", lambda: (2 * p.b / p.v - 1).where(p.v > 0, 0).where(p.v.notna()))


def flow(p):
    """主动净买额，拿自己近一周平均每小时的成交额当一份。"""
    return once(p, "_flow", lambda: (2 * p.b - p.v) * p.c / roll(p.t, 168).mean())


def same_clock(x, days):
    """比前 days 天同一钟点的平均高多少。"""
    return x - sum(x.shift(24 * k) for k in range(1, days + 1)) / days


def spare(p, x, m):
    """x 里扣掉能用同一小时涨跌解释的部分，系数是近 m 小时的回归斜率。"""
    return x - roll(x, m).cov(p.r) / roll(p.r, m).var() * p.r


def impact(p, m):
    """近 m 小时一份主动净买带动多少涨跌，回归斜率。"""
    return roll(p.r, m).cov(flow(p)) / roll(flow(p), m).var()


def beyond(p, y, *xs):
    """每小时拿池里的币把 y 对 xs 回归一次，返回每个币比回归线高多少，没成交的小时记 0。"""
    good = p.pool & np.isfinite(sum(xs, y))
    left = [x.sub(x.where(good).mean(axis=1), axis=0) for x in (*xs, y)]
    while len(left) > 1:
        x = left.pop(0)
        left = [z - x.mul((z * x).where(good).sum(axis=1) / (x ** 2).where(good).sum(axis=1), axis=0) for z in left]
    return left[0].where(np.isfinite(left[0]), 0).where(p.c.notna())


def prelude(p, n):
    """窗口切六段，每段记涨跌、放量、净买占比。近八百小时里池里的币大涨前一天，这十八个数平均比平时高多少，就按多少给现在打分。"""
    q, out = n // 6, 0
    hit = (push(p, 24) > 2).astype(float).where(p.pool.shift(24, fill_value=False) & sd(p).notna())
    often = roll(hit.mean(axis=1), 800).mean()
    for x, base in ((push(p, q), 0), (np.log(roll(p.t, q).mean()), np.log(roll(p.t, n).mean())), (roll(taker(p), q).mean() / roll(taker(p), 168).std() * q ** .5, 0)):
        for j in range(6):
            now = (x.shift(q * j) - base).clip(-4, 4)
            was = now.shift(24).where(hit.notna())
            out = out + now.mul((roll((was * hit).mean(axis=1), 800).mean() - roll(was.mean(axis=1), 800).mean() * often) / (often + .01), axis=0)
    return out


def per_net(p, n):
    """净买的小时里一份净买推高多少，减净卖的小时里一份净卖压低多少，先扣掉窗口里的平均涨跌。"""
    mean = roll(p.r, n).mean()
    a, b = ((roll((p.r * way).where(flow(p) * way > 0, 0), n).sum() - way * mean * roll((flow(p) * way > 0) * 1., n).sum()) / roll((flow(p) * way).clip(lower=0), n).sum() for way in (1, -1))
    return (a - b) / sd(p)


def rebuy(p, n):
    """窗口最低点以后的净买占比，减从前高跌到最低点那一段的净买占比，跌得越深越算数，跌不到一倍波动记 0。"""
    row = np.arange(n)

    def fit(x, net, vol, size):
        low = x.argmin(1)[:, None]
        top = np.where(row <= low, x, -np.inf).argmax(1)[:, None]
        drop = (np.take_along_axis(x, top, 1) - np.take_along_axis(x, low, 1))[:, 0] / size[:, -1]
        fall, late = ((net * m).sum(1) / np.maximum((vol * m).sum(1), 1e-12) for m in ((row > top) & (row <= low), row > low))
        return np.where((drop > 1) & (low[:, 0] < n - 1), (late - fall) * drop, 0.)
    return grid(p, (lc(p), 2 * p.b - p.v, p.v, sd(p) * n ** .5), n, fit).where(sd(p).notna())


def sided(p, n):
    """净买占比比自己常态高的往一边攒，低的往另一边攒，各扣掉容许偏差，一边过了门槛就把另一边清零，返回两边之差。"""
    slack, bar = 1.5 / n ** .5, .75 * n ** .5

    def fit(u):
        up = down = np.zeros(len(u))
        for x in u.T:
            up, down = np.maximum(up + x - slack, 0), np.maximum(down - x - slack, 0)
            up, down = np.where(down > bar, 0, up), np.where(up > bar, 0, down)
        return (up - down) / n ** .5
    return grid(p, oddity(taker(p)), 2 * n, fit)


# 名称: (类别, 是否水平类, 算法)。n 是回看小时数。加一行就多一个信号。
SIG = {
    "动量": ("趋势", 0, lambda p, n: drift(p, p.r, n)),
    "通道位置": ("趋势", 0, lambda p, n: 2 * (p.c - roll(p.l, n).min()) / (roll(p.h, n).max() - roll(p.l, n).min()) - 1),
    "均线差": ("趋势", 0, lambda p, n: np.log(roll(p.c, n // 4).mean() / roll(p.c, n).mean()) / std(p, n) / n ** .5),
    "路径效率": ("趋势", 0, lambda p, n: roll(p.r, n).sum() / roll(p.r.abs(), n).sum()),
    "加速": ("趋势", 0, lambda p, n: 2 * drift(p, p.r, n // 2) - drift(p, p.r, n)),
    "涨跌次数": ("趋势", 0, lambda p, n: roll(np.sign(p.r), n).mean() * n ** .5),
    "残差动量": ("相对强弱", 0, lambda p, n: (roll(p.r, n).sum() - beta(p, n).mul(roll(p.m, n).sum(), axis=0)) / std(p, n) / n ** .5),
    "同步变化": ("相对强弱", 0, lambda p, n: link(p, n // 4) - link(p, n)),
    "贝塔": ("相对强弱", 1, lambda p, n: beta(p, n)),
    "独立波动": ("相对强弱", 1, lambda p, n: 1 - link(p, n) ** 2),
    "收盘位置": ("路径", 0, lambda p, n: roll(((2 * p.c - p.h - p.l) / p.wide).where(p.wide > 0, 0).where(p.c.notna()), n).mean()),
    "影线差": ("路径", 0, lambda p, n: roll(((p.h + p.l - p.o - p.c) / p.wide).where(p.wide > 0, 0).where(p.c.notna()), n).mean()),
    "单日最大涨": ("路径", 1, lambda p, n: roll(p.r.rolling(24).sum(), n).max()),
    "偏度": ("路径", 0, lambda p, n: roll(p.r, n).skew()),
    "上下波动差": ("路径", 0, lambda p, n: roll(p.r * p.r.abs(), n).sum() / roll(p.r ** 2, n).sum()),
    "波动水平": ("波动", 1, lambda p, n: np.log(std(p, n))),
    "波动收缩": ("波动", 0, lambda p, n: np.log(std(p, n // 4) / std(p, n))),
    "放量": ("成交", 0, lambda p, n: np.log(roll(p.t, n // 4).mean() / roll(p.t, n).mean())),
    "量价相关": ("成交", 0, lambda p, n: roll(p.r, n).corr(np.log1p(p.t))),
    "冲击成本": ("成交", 1, lambda p, n: np.log(roll(p.r.abs(), n).sum() / roll(p.t, n).sum())),
    "涨时成交占比": ("成交", 0, lambda p, n: roll(p.t * np.sign(p.r), n).sum() / roll(p.t, n).sum()),
    "份额变化": ("成交", 0, lambda p, n: np.log(roll(p.t.div(p.t.where(p.pool).sum(axis=1), axis=0), n // 4).mean() / roll(p.t.div(p.t.where(p.pool).sum(axis=1), axis=0), n).mean())),
    "资金费水平": ("资金费", 0, lambda p, n: roll(p.fr, n).mean() - .0001),
    "资金费变化": ("资金费", 0, lambda p, n: roll(p.fr, n // 4).mean() - roll(p.fr, n).mean()),
    "资金费波动": ("资金费", 1, lambda p, n: roll(p.fr, n).std()),
    "溢价水平": ("溢价", 0, lambda p, n: roll(p.p, n // 4).mean()),
    "溢价变化": ("溢价", 0, lambda p, n: roll(p.p, n // 4).mean() - roll(p.p, n).mean()),
    "溢价波动": ("溢价", 1, lambda p, n: roll(p.p, n).std()),
    "亚洲时段": ("时段", 0, lambda p, n: drift(p, p.r.mul(p.hour < 8, axis=0), n)),
    "美洲时段": ("时段", 0, lambda p, n: drift(p, p.r.mul((p.hour >= 13) & (p.hour < 21), axis=0), n)),
    "弹簧": ("暴涨前", 0, lambda p, n: push(p, max(n // 8, 4)).clip(-3, 3) * np.log1p(streak(pct(np.log(roll(p.h, n // 4).max() / roll(p.l, n // 4).min()), 720) < .25).rolling(24).max())),
    "火山": ("暴涨前", 0, lambda p, n: pct(roll(p.t, n // 4).mean(), min(4 * n, 1008)) - pct(roll(p.wide / p.c, n // 4).mean(), min(4 * n, 1008))),
    "烧水": ("暴涨前", 0, lambda p, n: np.log(rate(p, (p.h > roll(p.h, 24).max().shift(1)) & (p.c <= roll(p.h, 24).max().shift(1)), n // 4) / rate(p, (p.h > roll(p.h, 24).max().shift(1)) & (p.c <= roll(p.h, 24).max().shift(1)), n)).where(sd(p).notna())),
    "发芽": ("暴涨前", 0, lambda p, n: (tilt(np.log(p.l), n, "min") - tilt(np.log(p.h), n, "max")) / sd(p) / n ** .5),
    "拉弓": ("暴涨前", 0, lambda p, n: -roll(p.fr, n).mean().clip(upper=0) * (roll(p.l, n // 4).min() > roll(p.l, n).min())),
    "心跳间隔": ("暴涨前", 1, lambda p, n: np.log1p(burst(p, {24: 2.5, 72: 3, 168: 4}.get(n, 5)) * rate(p, burst(p, {24: 2.5, 72: 3, 168: 4}.get(n, 5)) == 0, 720)).where(sd(p).notna())),
    "凿墙": ("暴涨前", 0, lambda p, n: roll((np.log(roll(p.h, n).max() / p.h) < sd(p)).astype(float), n).sum() - roll((np.log(p.l / roll(p.l, n).min()) < sd(p)).astype(float), n).sum()),
    "结晶": ("暴涨前", 0, lambda p, n: (.5 - pct(order(p, max(n, 48)), 720)).clip(0) * push(p, n // 2)),
    "雪崩": ("暴涨中", 0, lambda p, n: (push(p, n // 4) - push(p, n)) * ratio(p.t, n).clip(0)),
    "羊群": ("暴涨中", 0, lambda p, n: flat(p, pooled(p, push(p, n)).where((pooled(p, (push(p, n) > 0) * 1.) > .5) & (pooled(p, (push(p, n) > 0) * 1.).diff(n // 4) > 0))).sub(push(p, n)).fillna(0).where(sd(p).notna())),
    "传染病": ("暴涨中", 0, lambda p, n: flat(p, pooled(p, (unit(p) > 1.5) * 1.).pipe(lambda x: roll(x * x.shift(1), n).sum() / roll(x.shift(1) ** 2, n).sum() * roll(x, max(n // 8, 1)).mean())) * (push(p, max(n // 8, 1)) < 1) * 10),
    "链式反应": ("暴涨中", 0, lambda p, n: np.sign(push(p, max(n // 4, 4))) * (1 - (roll(roll(hits(p, 2), 6).sum(), max(n, 72)).mean().add(.01) / roll(roll(hits(p, 2), 6).sum(), max(n, 72)).var().add(.01)).clip(0, 1) ** .5)),
    "马拉松": ("暴涨中", 0, lambda p, n: push(p, n) * (roll(p.r, n // 4).sum() / roll(p.t, n // 4).sum() / (roll(p.r, n).sum() / roll(p.t, n).sum()) - 1).clip(-2, 2)),
    "泡沫": ("暴涨中", 0, bubble),
    "发烧": ("暴涨中", 0, lambda p, n: (pct(roll(p.fr, 24).mean(), 720) - .8).clip(0) * (roll(p.p, max(n // 8, 1)).mean() < roll(p.p, n // 2).mean())),
    "接力赛": ("暴涨中", 0, lambda p, n: ahead(p) / sd(p) * sum((ahead(p) / sd(p)).shift(24 * k) * (ahead(p) / sd(p)).shift(24 * k - 8) for k in range(1, n // 24 + 1)) / (n // 24) / 64),
    "海浪": ("暴涨中", 0, lambda p, n: (lambda way, count, turn: ((2 - count).clip(-2, 1)).where((way > 0) & (turn < 0), 0).where(way.notna()))(*waves(p, n))),
    "回声": ("暴涨中", 0, lambda p, n: sum((ahead(p) / sd(p)).shift(24 * d - 8) * (push(p, 24) > 1.5).astype(float).shift(24 * d) for d in {max(round(j * n / 168), 1) for j in (1, 3, 7)})),
    "高压锅": ("暴涨中", 0, lambda p, n: roll(((p.h - np.maximum(p.o, p.c)) / p.wide).where(p.wide > 0, 0).where(p.c.notna()), n // 4).mean() - roll(((p.h - np.maximum(p.o, p.c)) / p.wide).where(p.wide > 0, 0).where(p.c.notna()), n).mean()),
    "热传导": ("暴涨中", 0, lambda p, n: (flat(p, tier(p, 1, 2, push(p, n // 4)).where(lambda x: x > 1)) - push(p, n // 4)).where(p.rank > 2).fillna(0).where(sd(p).notna())),
    "临界减速": ("暴跌", 0, lambda p, n: both(np.log(std(p, max(n // 2, 24)) / std(p, max(n // 2, 24)).shift(max(n // 2, 24))), 2 * (stick(p, max(n // 2, 24)) - stick(p, max(n // 2, 24)).shift(max(n // 2, 24))))),
    "齐步过桥": ("暴跌", 0, lambda p, n: flat(p, together(p, max(n // 4, 8)) - together(p, n))),
    "桥梁疲劳": ("暴跌", 0, lambda p, n: -tilt(np.log(p.h), n, "max") / sd(p) / n ** .5 * (1 - 2 * (tilt(np.log(p.l), n, "min") / sd(p) / n ** .5).abs()).clip(0)),
    "金丝雀": ("暴跌", 0, lambda p, n: flat(p, (tier(p, 11, 20, (push(p, n // 4) < -.5) * 1.) - tier(p, 1, 5, (push(p, n // 4) < -.5) * 1.)).where(tier(p, 1, 5, push(p, n // 4)).abs() < .75, 0)).where(sd(p).notna())),
    "前震": ("暴跌", 0, lambda p, n: np.log(rate(p, unit(p) < -1, n // 4) / rate(p, unit(p) < -1, n)) + np.log(((-unit(p) - 1).clip(0).rolling(n // 4).sum() + .5) / ((unit(p) < -1).rolling(n // 4).sum() + 1)) - np.log(((-unit(p) - 1).clip(0).rolling(n).sum() + .5) / ((unit(p) < -1).rolling(n).sum() + 1))),
    "雷雨前": ("暴跌", 0, lambda p, n: np.log(roll(np.log(p.wide.where(p.wide > 0) / p.c).ffill(), max(n // 4, 8)).std() / roll(np.log(p.wide.where(p.wide > 0) / p.c).ffill(), 2 * n).std())),
    "余震": ("暴跌", 0, lambda p, n: (lambda way, count, turn: (count * (1.5 - rate(p, unit(p).abs() > 2, max(n // 8, 4)) / rate(p, unit(p).abs() > 2, n // 2)).clip(0, 1)).where((way < 0) & (after(p, -1) > 0), 0).where(way.notna()))(*waves(p, n))),
    "甩过头": ("暴跌", 0, lambda p, n: -((roll(p.r, max(n // 8, 8)).sum() - beta(p, max(n, 168)).mul(roll(p.m, max(n // 8, 8)).sum(), axis=0)) / sd(p) / max(n // 8, 8) ** .5).where(after(p, -1, 1) > 0, 0)),
    "先上岸": ("暴跌", 0, lambda p, n: (since(p, p.l, n, "argmin").pipe(lambda x: x.sub(pooled(p, x), axis=0)) / n).where(after(p, -1, 1) > 0, 0)),
    "死猫": ("暴跌", 0, lambda p, n: (np.log(p.c / roll(p.l, n).min()) / sd(p) / n ** .5 * (1 - roll(p.t * (p.r > 0), max(n // 6, 8)).mean() / roll(p.t * (p.r < 0), n).mean()).clip(0)).where(after(p, -1) > 0, 0)),
    "多米诺": ("暴跌", 0, lambda p, n: push(p, max(n // 4, 8)).pipe(lambda x: x.sub(pooled(p, x), axis=0)).clip(0).where(after(p, -1, 1) > 0, 0)),
    "橡皮筋": ("横盘", 0, lambda p, n: -zed(p, n) * calm(p, n)),
    "潮汐": ("横盘", 0, lambda p, n: echo(p, 24, n // 24)),
    "单摆": ("横盘", 0, lambda p, n: -place(p, n) * (np.log((roll(p.h, n // 2).max() / roll(p.l, n // 2).min()).pipe(np.log) / (roll(p.h, n // 2).max() / roll(p.l, n // 2).min()).pipe(np.log).shift(n // 2)).abs() < .25)),
    "恒温器": ("横盘", 0, lambda p, n: -place(p, n) * (place(p, n).abs() > .6) * (std(p, max(n // 4, 6)) < std(p, n))),
    "醉汉": ("横盘", 0, lambda p, n: -zed(p, n) * (1 - loose(p, n)).clip(0)),
    "双星": ("横盘", 0, lambda p, n: -(lambda x: (x - roll(x, n).mean()) / roll(x, n).std())((p.r - among(p, p.r)).fillna(0).cumsum().where(among(p, p.r).notna()))),
    "星系": ("横盘", 0, lambda p, n: -roll(galaxy(p), n).sum() / roll(galaxy(p), n).std() / n ** .5),
    "弹簧硬度": ("横盘", 0, lambda p, n: -zed(p, n) * spring(p, n).clip(0, 3) * (sd(p) / std(p, max(n // 4, 6))).clip(0, 3)),
    "摩擦力": ("横盘", 0, lambda p, n: -zed(p, n) * (clock(p, n) < 0)),
    "钟摆结算": ("横盘", 0, lambda p, n: np.sign(p.fr) * sum((ahead(p) / sd(p)).shift(8 * k - 8) * np.sign(p.fr.shift(8 * k)) for k in range(1, n // 8 + 1)) / (n // 8)),
    "周末静水": ("横盘", 0, lambda p, n: -(p.r.mul(weekday(p) > 4, axis=0).rolling(max(n, 72), min_periods=72).sum() / sd(p) / 48 ** .5).mul(weekday(p) == 0, axis=0)),
    "磁铁": ("横盘", 0, lambda p, n: (lambda gap, cross: np.sign(cross) * np.exp(-gap.abs()) + (cross == 0) * -np.sign(gap) * np.exp(-2 * gap.abs()))(*near(p, 1 if n > 336 else 2 if n > 168 else 5 if n > 72 else 10 if n > 24 else 20))),
    "冰川": ("慢涨阴跌", 0, lambda p, n: push(p, n) * (std(p, n).where(p.pool).rank(axis=1, pct=True) < .4)),
    "温水煮蛙": ("慢涨阴跌", 0, lambda p, n: sum(np.sign(push(p, 8 if n < 72 else 24)).shift((8 if n < 72 else 24) * k) for k in range(n // (8 if n < 72 else 24))) / (n // (8 if n < 72 else 24)) / (1 + push(p, 8 if n < 72 else 24).abs().rolling(n).max())),
    "改道": ("慢涨阴跌", 0, cusum),
    "风化": ("慢涨阴跌", 0, lambda p, n: ((np.log(roll(p.h, n // 4).max() / roll(p.l, n // 4).min().shift(n // 4)).pipe(lambda x: x - x.shift(n // 2)) / sd(p) / n ** .5) * (push(p, n) < -.5)).where(sd(p).notna())),
    "年轮": ("慢涨阴跌", 0, lambda p, n: roll(p.r, n).sum().shift(max(n // 4, 24)) / sd(p) / n ** .5),
    "登山": ("慢涨阴跌", 0, lambda p, n: np.log(p.c / p.h.rolling(min(3 * n, 1008), min_periods=n).max()) / sd(p) / (min(3 * n, 1008)) ** .5),
    "顺风": ("慢涨阴跌", 0, lambda p, n: -push(p, n).abs() * np.tanh((roll(p.fr, n).mean() - 1e-4) / 2e-4) + .5 * push(p, n)),
    "老化": ("慢涨阴跌", 0, lambda p, n: ages(p, lc(p) - roll(lc(p), n).mean())),
    "三个钟": ("慢涨阴跌", 0, lambda p, n: push(p, n) * ((np.sign(push(p, n // 6)) == np.sign(push(p, n))) & (np.sign(push(p, min(7 * n, 1344))) == np.sign(push(p, n))))),
    "导航": ("慢涨阴跌", 0, lambda p, n: (lambda a: (a - a.ewm(span=n // 2).mean()) / (lc(p) - 2 * a + a.ewm(span=n // 2).mean()).shift(1).pow(2).ewm(span=n).mean() ** .5)(lc(p).ewm(span=n // 2).mean()).where(sd(p).notna())),
    "小球砸地": ("插针", 0, lambda p, n: (needle(p, n)[0] * needle(p, n)[1] * hurt(p, n)).fillna(0).where(sd(p).notna())),
    "鱼钩": ("插针", 0, lambda p, n: (needle(p, n)[0] * needle(p, n)[1] * (1 - hurt(p, n)) * ((p.t / roll(p.t, 168).mean().shift(1)).rolling(max(8, n // 12)).max() > 3)).fillna(0).where(sd(p).notna())),
    "流星上": ("插针", 0, lambda p, n: (needle(p, n)[1] * (needle(p, n)[0] < 0)).fillna(0).where(sd(p).notna())),
    "流星下": ("插针", 0, lambda p, n: (needle(p, n)[1] * (needle(p, n)[0] > 0)).fillna(0).where(sd(p).notna())),
    "水花": ("插针", 0, lambda p, n: (needle(p, n)[0] * needle(p, n)[1]).fillna(0).pipe(lambda x: x.where(flat(p, pooled(p, (x != 0) * 1.)) < .2, 0)).where(sd(p).notna())),
    "惊鸟": ("插针", 0, lambda p, n: (needle(p, n)[0] * needle(p, n)[1] * ((needle(p, n)[4] >= 3) & (roll(p.wide, 3).mean() < roll(p.wide, 168).mean()))).fillna(0).where(sd(p).notna())),
    "二次落地": ("插针", 0, lambda p, n: (lambda way, size, tip, root, age: (way * ((age >= 2) & ((p.l.where(way > 0, p.h) - tip) * way > 0) & (((p.l.where(way > 0, p.h) - tip) * way).rolling(3).min() < .5 * roll(p.wide, 168).mean()))).fillna(0))(*needle(p, max(n, 168))).ewm(halflife=max(n // 24, 1)).mean().where(sd(p).notna())),
    "老毛病": ("插针", 0, lambda p, n: (needle(p, n)[0] * (lambda e, got: got.where(e).rolling(1344, min_periods=1).mean())(needle(p, n)[4].shift(8) == 0, needle(p, n)[0].shift(8) * ahead(p) / sd(p))).fillna(0).where(sd(p).notna())),
    "水往低处": ("轮动", 0, lambda p, n: ((p.rank > 2) & (p.rank <= 8)).astype(float).mul(((tier(p, 1, 1, push(p, n)).shift(n // 4) > 1) & (tier(p, 1, 1, push(p, n // 4)).abs() < .5)) * 1., axis=0).where(sd(p).notna())),
    "雁群": ("轮动", 0, lambda p, n: among(p, push(p, n // 4)) - push(p, n // 4)),
    "领头鸟": ("轮动", 0, lambda p, n: leads(p, n)[0]),
    "候鸟": ("轮动", 0, lambda p, n: np.sign(p.rank - 8.5).mul(tier(p, 9, 20, push(p, n)) - tier(p, 1, 8, push(p, n)), axis=0)),
    "等级分": ("轮动", 0, elo),
    "新生儿": ("轮动", 0, lambda p, n: np.exp(-2 * p.c.notna().cumsum() / n).round(2).where(p.c.shift(1).isna().cummax() & p.c.isna().iloc[0], 0).where(sd(p).notna())),
    "退役": ("轮动", 0, lambda p, n: np.log(p.rank / p.rank.shift(max(n, 24)))),
    "冠军诅咒": ("轮动", 0, lambda p, n: push(p, max(n // 3, 8)).pipe(lambda x: x.where((x.where(p.pool).rank(axis=1, pct=True) - .5).abs() > .39, 0)).where(sd(p).notna())),
    "跷跷板": ("轮动", 0, lambda p, n: (p.rank > 2).astype(float).mul(tier(p, 1, 1, push(p, n)) - tier(p, 3, 20, push(p, n)), axis=0)),
    "网络中心": ("轮动", 1, lambda p, n: leads(p, n)[1]),
    "季节": ("轮动", 0, lambda p, n: echo(p, 168, max(n // 84, 2), 8 if n < 168 else 24)),
    "绕开堵车": ("轮动", 0, lambda p, n: (among(p, roll(p.fr, n // 2).mean()) - roll(p.fr, n // 2).mean()) * 1e4),
    "水结冰": ("换挡", 0, lambda p, n: freeze(p, n) - freeze(p, n).shift(max(n // 8, 8))),
    "断层": ("换挡", 0, lambda p, n: (lambda jump: np.sign(push(p, max(n // 8, 6))) * ((jump > .5) & (jump.shift(8) <= .5)))(np.log(std(p, max(n // 8, 6)) / std(p, n).shift(max(n // 8, 6)))).where(sd(p).notna())),
    "温度计": ("换挡", 0, lambda p, n: (lambda x: push(p, n // 4) * ((x > .5) & (x.rolling(n).min() < .1)))(pct(std(p, max(n // 4, 12)), 720))),
    "季风": ("换挡", 0, lambda p, n: (lambda x: push(p, n // 4) * ((x.rolling(max(n // 4, 8)).max() > .3) & (x < 0)))(np.log(std(p, max(n // 8, 8)) / std(p, n)))),
    "交棒": ("换挡", 0, lambda p, n: purse(p, [push(p, max(n // 4, 8))], n)),
    "日食": ("换挡", 0, lambda p, n: (lambda cold, fee: (fee - .5) * ((cold < .2) & ((fee - .5).abs() > .4)))(pct(std(p, max(n // 4, 12)), 720), pct(roll(p.fr, max(n // 4, 8)).mean(), 720))),
    "换岗": ("换挡", 0, lambda p, n: (ahead(p) / sd(p)).mul((lambda x: x.where((x > 0) & (x.shift(24) <= 0), 0))(sum(shift_of(p).shift(24 * k - 8) for k in range(1, max(n // 24, 2) + 1)) / max(n // 24, 2)), axis=0)),
    "雾散": ("换挡", 0, lambda p, n: push(p, n // 4).pipe(lambda x: x.sub(pooled(p, x), axis=0)).mul((lambda x: (x.shift(n // 4).rolling(n).max() - x).clip(0))(together(p, max(n // 4, 12))), axis=0)),
    "相似日": ("通用", 0, alike),
    "基因": ("通用", 0, lambda p, n: (lambda b, let: memory(p, let + 3 * let.shift(b) + 9 * let.shift(2 * b), min(b, 72), 21))(max(n // 32 * 8, 8), (push(p, max(n // 32 * 8, 8)) > .5) * 2 + (push(p, max(n // 32 * 8, 8)) < -.5) * 1.)),
    "凌星": ("通用", 0, transit),
    "雷达": ("通用", 0, lambda p, n: (lambda x, bar: (x / bar).where(x.abs() > 2.5 * bar, 0))(roll(p.r, max(n // 12, 2)).sum(), roll(p.r, max(n // 12, 2)).sum().abs().shift(max(n // 12, 2)).rolling(n).quantile(.75)).where(sd(p).notna())),
    "免疫": ("通用", 0, lambda p, n: (lambda x: np.sign(x) * memory(p, (x > 0) * 1 + 2 * (x.abs() > 1) + 4 * (pct(sd(p), 720) > .5) + 8. * (roll(p.fr, 24).mean() > 1e-4), max(n // 24 * 8, 8) if n < 336 else 72, 21) * np.sign(x) * x.abs().clip(.5, 2))(push(p, max(n // 2, 8)))),
    "快波": ("通用", 0, lambda p, n: bands(p, 1, max(n // 8, 4))),
    "中波": ("通用", 0, lambda p, n: bands(p, n // 8, n // 2)),
    "慢波": ("通用", 0, lambda p, n: bands(p, n // 2, 2 * n)),
    "菜市场": ("通用", 0, lambda p, n: -crowd(p, n)[0] / sd(p) / n ** .5),
    "药效": ("通用", 0, lambda p, n: -(p.r * (p.t > 3 * roll(p.t, 168).mean().shift(1))).ewm(halflife=max(n // 12, 2)).mean() / sd(p)),
    "词频": ("通用", 0, lambda p, n: np.sign(push(p, 24)) * (lambda now, was: sum((now.shift(j) * np.log((now.shift(j) + .004) / (was.shift(j) + .004))) for j in range(24)))(p.t / roll(p.t, 24).sum(), sum((p.t / roll(p.t, 24).sum()).shift(24 * k) for k in range(1, max(min(n // 24, 14), 3) + 1)) / max(min(n // 24, 14), 3))),
    "空地": ("通用", 0, lambda p, n: crowd(p, n)[1]),
    "能见度": ("通用", 0, lambda p, n: roll(ahead(p) / sd(p), max(n, 72)).corr((ahead(p) / sd(p)).shift(8)) * ahead(p) / sd(p)),
    "体力": ("通用", 0, lambda p, n: (lambda b: sum(np.sign(roll(p.r, b).sum()).shift(b * k) * ((sum(np.sign(roll(p.r, b).sum()).shift(b * j) for j in range(k + 1)).abs() == k + 1)) for k in range(8)))(max(n // 24, 1)).where(sd(p).notna())),
    "起涨前量形": ("暴涨前", 0, eve),
    "跟随大涨": ("暴涨前", 0, follow_up),
    "脱离全池": ("暴涨前", 0, decouple),
    "涨速弯曲": ("暴涨中", 0, curve),
    "放量渐急": ("暴涨中", 0, swell),
    "涨速随高变化": ("暴涨中", 0, altitude),
    "新高成交占比": ("暴涨中", 0, accepted),
    "以往急涨后续": ("暴涨中", 0, precedent),
    "结算前后反应": ("暴涨中", 0, settled),
    "大跳余势": ("暴涨中", 0, lambda p, n: unit(p).clip(-8, 8).where(hits(p, 3) > 0, 0).where(unit(p).notna()).ewm(halflife=max(n // 12, 3)).mean()),
    "下滑到点": ("暴跌", 0, slide),
    "大跌占比变化": ("暴跌", 0, plunges),
    "跌后余波": ("暴跌", 0, rumble),
    "掉头变密": ("暴跌", 0, zigzag),
    "涨跌推价差": ("暴跌", 0, per_trade),
    "跌后波动回落": ("暴跌", 0, calmer),
    "同跌比例": ("暴跌", 0, joint_fall),
    "大跳后次数偏多": ("暴跌", 0, leftover),
    "箱边回弹差": ("横盘", 0, walls),
    "高低测试次数": ("横盘", 0, lambda p, n: np.log((knocks(p, n, .1)[0] + 1) / (knocks(p, n, .1)[1] + 1))),
    "触边次数差": ("横盘", 0, lambda p, n: (knocks(p, n, .15)[0] - knocks(p, n, .15)[1]) / (np.log(roll(p.h, n).max() / roll(p.l, n).min()) / sd(p) / n ** .5).clip(lower=.3)),
    "来回摆动位置": ("横盘", 0, sway),
    "新高等待查表": ("横盘", 0, next_record),
    "周末缺口": ("横盘", 0, friday),
    "主周期外推": ("横盘", 0, main_cycle),
    "整数关口": ("横盘", 0, milestone),
    "时段反差": ("慢涨阴跌", 0, lambda p, n: roll(unit(p).clip(-5, 5).mul(((p.hour >= 13) & (p.hour < 21)) * 1. - (p.hour < 8), axis=0), n).sum() / n ** .5),
    "小步累计": ("慢涨阴跌", 0, lambda p, n: roll(p.r.where(p.r.abs() < roll(p.r.abs(), 168).median(), 0), n).sum() / roll(p.r.abs().where(p.r.abs() < roll(p.r.abs(), 168).median(), 0), n).sum()),
    "小幅大幅差": ("慢涨阴跌", 0, small_big),
    "涨时占比差": ("慢涨阴跌", 0, up_hours),
    "资金费赔付": ("慢涨阴跌", 0, claims),
    "针后停留": ("插针", 0, linger),
    "长影后续差": ("插针", 0, after_wick),
    "影线价位聚集": ("插针", 0, scars),
    "未回补影线": ("插针", 0, open_wicks),
    "大币份额外流": ("轮动", 0, outflow),
    "领先币带动": ("轮动", 0, heralds),
    "还没轮到": ("轮动", 0, waiting),
    "先动币带动": ("轮动", 0, earlier),
    "大小组分化": ("轮动", 0, camps),
    "久未领涨": ("轮动", 0, unled),
    "胜负超出预期": ("轮动", 0, surprise),
    "大小币轮换": ("轮动", 0, baton),
    "恢复变慢": ("换挡", 0, sticky),
    "回归变慢": ("换挡", 0, weary),
    "走势变整齐": ("换挡", 0, lambda p, n: (order(p, n).shift(n // 2) - order(p, n)).clip(lower=0) * np.tanh(push(p, n // 2)) * n ** .5),
    "次数价格错位": ("换挡", 0, off_beat),
    "涨跌分布偏移": ("换挡", 0, drifted),
    "涨跌次序规律": ("换挡", 0, lambda p, n: (lambda m: lookup(p, three_way(push(p, m)) + 3 * three_way(push(p, m)).shift(m), push(p, m).clip(-4, 4), m))(max(n // 24, 1))),
    "下次费率变动": ("通用", 0, next_fee),
    "同时段往日": ("通用", 0, same_hours),
    "涨跌组合查表": ("通用", 0, lambda p, n: (lambda m: lookup(p, sum(three_way(push(p, m)).shift(j * m) * 3 ** j for j in range(4)), push(p, m).pipe(lambda x: x.sub(pooled(p, x), axis=0)).clip(-4, 4), m))(n // 12)),
    "潜水艇": ("暴涨前", 0, lambda p, n: roll(2 * p.b - p.v, n).sum() / roll(p.v, n).sum() * (1 - push(p, n).abs()).clip(0)),  # 要 成交笔数、主动买入量
    "拆包裹": ("暴涨前", 0, lambda p, n: ratio(p.k, n) - ratio(p.t / p.k.where(p.k > 0), n)),  # 要 成交笔数、主动买入量
    "漏水": ("暴跌", 0, lambda p, n: (roll(p.b, n).sum() / roll(p.v, n).sum() - roll(p.b, n // 4).sum() / roll(p.v, n // 4).sum()) * (push(p, n // 4) > -.25)),  # 要 成交笔数、主动买入量
    "森林演替": ("换挡", 0, lambda p, n: purse(p, [push(p, 8), push(p, 24), push(p, 72), push(p, 168), push(p, 336), roll(p.fr, 24).mean() - 1e-4, ratio(p.t, 168), roll(p.r, 168).skew(), 2 * p.b / p.v - 1, zed(p, 24)], n)),  # 要 成交笔数、主动买入量
    "笔多价静": ("暴涨前", 0, lambda p, n: (lambda x: roll(x * taker(p) * ((x > .5) & (unit(p).abs() < .5)), n).mean())(oddity(np.log1p(p.k)))),
    "量价互领": ("暴涨前", 0, lambda p, n: (roll(p.r.shift(1), n).corr(taker(p)) + roll(taker(p).shift(1), n).corr(p.r)) * np.sign(ahead(p))),
    "大涨前样子": ("暴涨前", 0, prelude),
    "久静忽醒": ("暴涨前", 0, lambda p, n: (lambda x: roll((-x).clip(lower=0), n).mean().shift(4) * roll(x.clip(lower=0), 4).mean())(same_clock(np.log1p(p.k), 14)) * (roll(taker(p), 4).mean() - roll(taker(p), 168).mean()) / roll(taker(p), 168).std()),
    "买卖推价差": ("暴涨前", 0, per_net),
    "多出成交额": ("暴涨前", 1, lambda p, n: roll(beyond(p, np.log(p.t), np.log(p.wide / p.c), np.log(p.k)), n).mean()),
    "净买余量": ("暴涨前", 0, lambda p, n: (lambda x: roll(x, n).mean() / roll(x, n).std())(spare(p, taker(p), max(n, 168)))),
    "推价变钝": ("暴涨中", 0, lambda p, n: (lambda a, b: ((a - b) / (a.abs() + b.abs())).where(push(p, n) > 0, 0).where(sd(p).notna()))(impact(p, n), impact(p, n // 4))),
    "近段推价力": ("暴涨中", 0, lambda p, n: (lambda a, b: (b - a) / (a.abs() + b.abs()) * push(p, n).clip(lower=0))(impact(p, n - n // 3).shift(n // 3), impact(p, n // 3))),
    "笔数超额": ("暴涨中", 0, lambda p, n: (lambda x: (roll(x, n // 4).mean() - roll(x, n).mean()) * push(p, n // 4).clip(lower=0))(beyond(p, np.log(p.k), np.log(p.t)))),
    "低点后净买": ("暴跌", 0, rebuy),
    "净买背离": ("横盘", 0, lambda p, n: roll(spare(p, flow(p), 672), n).sum() / n ** .5 * stillness(p, n)),
    "影线净买": ("插针", 0, lambda p, n: (lambda x, w: roll(x * w, n).sum() / roll(w, n).sum())(spare(p, taker(p), max(n, 168)), ((p.wide - (p.c - p.o).abs()) / p.c / sd(p)) ** 2)),
    "净买两边攒": ("换挡", 0, sided),
    "量价环": ("换挡", 0, lambda p, n: grid(p, (flow(p), p.r), n, lambda f, r: ((f.cumsum(1) - f) * r - (r.cumsum(1) - r) * f).sum(1) / 2 / n) / sd(p)),
    "笔数成串": ("通用", 1, lambda p, n: (lambda x: np.log(roll(roll(x, 8).sum(), n).var() / roll(x, n).var() / 8))(same_clock(np.log1p(p.k), 7))),
    "跟主动方": ("通用", 0, lambda p, n: drift(p, np.sign(taker(p)).shift(1) * p.r, n) * np.sign(taker(p))),
    "水库": ("暴涨前", 0, lambda p, n: np.log(p.i / p.i.shift(n)) * (1 - push(p, n).abs()).clip(0) * (roll(p.fr, n).mean() <= 1.5e-4)),  # 要 持仓额、多空比
    "薄冰": ("暴涨前", 0, lambda p, n: roll(np.log(p.d / p.a), max(n // 8, 1)).mean() - roll(np.log(p.d / p.a), n).mean()),  # 要 盘口深度
    "静电": ("暴涨前", 0, lambda p, n: roll(np.log(p.s / p.c), max(n // 12, 1)).mean() - roll(np.log(p.s / p.c), n).mean()),  # 要 现货
    "火箭燃料": ("暴涨中", 0, lambda p, n: push(p, n).clip(0) * np.log(p.i / p.i.shift(n))),  # 要 持仓额、多空比
    "踩踏": ("暴跌", 0, lambda p, n: pct(roll(p.fr, 24).mean(), 720) * np.log(p.i / p.i.shift(n)).clip(0)),  # 要 持仓额、多空比
    "抽水": ("暴跌", 0, lambda p, n: -ratio(p.d, n, 12)),  # 要 盘口深度
    "船长先走": ("暴跌", 1, lambda p, n: roll(np.log(p.w / p.x), max(n // 8, 1)).mean()),  # 要 持仓额、多空比
    "雪坡": ("暴跌", 1, lambda p, n: np.log(roll(p.i, max(n // 4, 1)).mean() / roll(p.t, n).mean())),  # 要 持仓额、多空比
    "退潮": ("暴跌", 0, lambda p, n: (np.log(p.s / p.s.shift(max(n // 24, 1))) - np.log(p.c / p.c.shift(max(n // 24, 1)))) / sd(p)),  # 要 现货
    "决堤": ("暴跌", 0, lambda p, n: (-np.log(p.i / p.i.shift(max(n // 24, 1))).rolling(max(n // 4, 8)).min() - .03).clip(0) * (np.log(p.i / p.i.shift(max(n // 24, 1))) > -.005)),  # 要 持仓额、多空比
    "伤口愈合": ("暴跌", 0, lambda p, n: np.log(roll(p.d, max(n // 24, 1)).mean() / roll(p.d, n).mean().shift(72)).where(after(p, -1, 1) > 0, 0).where(p.d.notna())),  # 要 盘口深度
    "海市蜃楼": ("插针", 0, lambda p, n: ((p.y / p.l - 1).clip(0).rolling(max(8, n // 12)).max() - (p.h / p.z - 1).clip(0).rolling(max(8, n // 12)).max()) / sd(p)),  # 要 标记价
    "狼和羊": ("通用", 0, lambda p, n: push(p, n // 2).clip(-3, 3) - ((np.log(p.w) - roll(np.log(p.w), n).mean()) / roll(np.log(p.w), n).std()).clip(-3, 3)),  # 要 持仓额、多空比
    "堵车": ("通用", 0, lambda p, n: (lambda x: np.sign(push(p, max(n // 24, 1))) * (pct(x, min(max(4 * n, 336), 1344)) - .8).clip(0))(roll(np.log((p.t / (p.d + p.a)).where(p.t > 0)), max(n // 24, 1)).mean())),  # 要 盘口深度
    "新仓重心": ("暴涨中", 0, lambda p, n: (lambda w: (roll(w * p.o, n).sum() / roll(w, n).sum() - roll(p.o, n).mean()) / roll(p.o, n).std())((p.i / p.o).diff().clip(lower=0))),  # 要 持仓额、多空比。题库 146；持仓额是整点快照，除开盘价才是币数
    "跌后剩仓": ("暴跌", 0, lambda p, n: (lambda d, q: (lambda bad: (q - d.mul((d * q).where(bad & p.pool).sum(axis=1).rolling(672, min_periods=168).sum() / (d ** 2).where(bad & p.pool & q.notna()).sum(axis=1).rolling(672, min_periods=168).sum(), axis=0)).where(bad, 0).where(q.notna() & sd(p).notna()))(d / sd(p) / n ** .5 > 1))(grid(p, lc(p), n, lambda x: x.max(1) - x[:, -1]), grid(p, (lc(p), np.log(p.i / p.o)), n, lambda x, q: q[:, -1] - q[np.arange(len(x)), np.minimum(x.argmax(1) + 1, n - 1)]))),  # 要 持仓额、多空比。题库 154；同等跌幅该减多少，用近四周全池回归
    "资金压不动": ("横盘", 0, lambda p, n: roll(p.fr - 1e-4, n).sum() / np.log(roll(p.h, n).max() / roll(p.l, n).min()) * (1 - push(p, n).abs()).clip(lower=0) * ((p.i / p.o) / (p.i / p.o).shift(n)).clip(upper=1)),  # 要 持仓额、多空比。题库 164
    "散户逆着扛": ("慢涨阴跌", 0, lambda p, n: (lambda a, b: (a * b.abs()).where(a * b < 0, 0).where((a * b).notna()))(push(p, n), np.log(p.x / p.x.shift(n)))),  # 要 持仓额、多空比。题库 173
    "仓位久留": ("慢涨阴跌", 0, lambda p, n: (np.log(roll(p.i, n // 4).mean() / roll(p.t, n // 4).mean()) - np.log(roll(p.i, n).mean() / roll(p.t, n).mean())) * np.sign(p.c - p.c.shift(n))),  # 要 持仓额、多空比。题库 176
    "新仓站队": ("通用", 0, lambda p, n: (lambda d: roll(d * np.sign(p.r.shift(1)), n).sum() / roll(d.abs(), n).sum())(np.log(p.i / p.o).diff())),  # 要 持仓额、多空比。自出：涨的小时加仓、跌的小时减仓，是新钱推的，反过来是平仓推的
    "散户追价": ("通用", 0, lambda p, n: roll(np.log(p.x).diff(), n).corr(p.r.shift(1)) * push(p, n)),  # 要 持仓额、多空比。自出：散户跟着上一小时涨跌加仓，走得越远越像尾声
    "仓位暗流": ("暴涨前", 0, lambda p, n: (lambda d, u: ratio(d, n) - ratio(u, n))(np.log(p.i / p.o).diff().abs(), p.r.abs())),  # 要 持仓额、多空比。自出：仓位翻动比价格波动热得快，有人趁静换仓
    "多出持仓": ("相对强弱", 0, lambda p, n: (lambda y, u: (lambda a, b: a - b.mul((a * b).where(p.pool).sum(axis=1, min_count=8) / (b ** 2).where(p.pool & a.notna()).sum(axis=1, min_count=8), axis=0))(y.sub(y.where(p.pool & u.notna()).mean(axis=1), axis=0), u.sub(u.where(p.pool & y.notna()).mean(axis=1), axis=0)))(np.log((p.i / p.o) / (p.i / p.o).shift(n)), push(p, n))),  # 要 持仓额、多空比。自出：同一刻全池比，扣掉涨跌对应的那份，谁的仓加得多
    "现货带动差": ("慢涨阴跌", 0, lambda p, n: (lambda d: -roll(p.r * np.sign(p.r * d), n).sum() / sd(p) / n ** .5)(np.log(p.c / p.s).ffill(limit=3).diff())),  # 要 现货
    "影线多探": ("插针", 0, lambda p, n: roll(((np.minimum(p.y, np.minimum(p.o, p.c)) / p.l - 1).clip(lower=0) - (p.h / np.maximum(p.z, np.maximum(p.o, p.c)) - 1).clip(lower=0)) * (p.wide > 1.3 * roll(p.wide, 168).mean().shift(1)), n).sum() / sd(p)),  # 要 标记价
    "超常探价": ("插针", 0, lambda p, n: (lambda d: ((np.log(p.y / p.l) + d).clip(lower=0) - (np.log(p.h / p.z) - d).clip(lower=0)).ewm(halflife=max(n // 6, 2)).mean() / sd(p))(roll(np.log(p.c / p.q), 168).mean())),  # 要 标记价
    "高低价偏": ("插针", 0, lambda p, n: (np.log(p.y / p.l) - np.log(p.h / p.z) + 2 * np.log(p.c / p.q)).ewm(halflife=max(n // 6, 2)).mean() / sd(p)),  # 要 标记价
    "谁在定价": ("通用", 0, lambda p, n: (lambda g, m: (lambda s: (lambda a, b: (b - a) / (a + b))((-roll(p.r, m).cov(g.shift(1))).clip(lower=0), roll(s, m).cov(g.shift(1)).clip(lower=0)) * (g - roll(g, n).mean()) / roll(g, n).std())(p.r - g.diff()))(np.log(p.c / p.s).ffill(limit=3), max(n, 168))),  # 要 现货
    "现货先动": ("通用", 0, lambda p, n: (lambda s, m: (roll(s.shift(1), m).corr(p.r) - roll(p.r.shift(1), m).corr(s)) * roll(s, 8).sum() / sd(p))(p.r - np.log(p.c / p.s).ffill(limit=3).diff(), max(n, 72))),  # 要 现货
    "价差赖着": ("换挡", 0, lambda p, n: (lambda g, m: (lambda a: a.sub(pooled(p, a), axis=0))(roll(g, m).corr(g.shift(8))) * (g - roll(g, m).mean()) / roll(g, m).std())(np.log(p.c / p.s).ffill(limit=3), max(n, 72))),  # 要 现货
    "价差抖动": ("暴涨前", 1, lambda p, n: np.log(roll(np.log(p.c / p.s).ffill(limit=3).diff(), n).std() / std(p, n))),  # 要 现货
    "冲过标记": ("暴涨中", 0, lambda p, n: roll(np.log(p.c / p.q), n).cov(p.r) / roll(p.r, n).var() * push(p, max(n // 4, 8))),  # 要 标记价
    "新高不认": ("暴涨中", 0, lambda p, n: (lambda g: (2 * g - sum(getattr(roll(lc(p), n), k)() - getattr(roll(lc(p) - g, n), k)() for k in ("max", "min"))) / sd(p))(np.log(p.c / p.s).ffill(limit=3))),  # 要 现货
    "价差费率错位": ("横盘", 0, lambda p, n: pct(roll(np.log(p.c / p.s).ffill(limit=3), max(n // 6, 8)).mean(), 720) - pct(roll(p.fr, max(n // 6, 8)).mean(), 720)),  # 要 现货
    "全场价差联动": ("轮动", 0, lambda p, n: (lambda g: link(p, max(n, 168)).mul(pooled(p, roll(g, max(n // 12, 2)).mean() - roll(g, n).mean()), axis=0))(np.log(p.c / p.s).ffill(limit=3))),  # 要 现货
    "贴水回正": ("暴跌", 0, lambda p, n: (lambda g, m: ((g - roll(g, m).min()) * after(p, -1) - (roll(g, m).max() - g) * after(p, 1)) / sd(p))(np.log(p.c / p.s).ffill(limit=3), max(n // 4, 8))),  # 要 现货
    "撤单余量": ("暴涨前", 0, lambda p, n: (lambda x, w, m: roll(x, 8).mean() - roll(x, n).mean() - roll(x, m).cov(w) / roll(w, m).var() * (roll(w, 8).mean() - roll(w, n).mean()))(np.log(p.d + p.a), np.log((p.wide / p.c).clip(lower=1e-4)).shift(72), max(n, 168))),  # 要 盘口深度。附录四 156；盘口晚 72 小时到，振幅也退 72 小时才是同一刻
    "挂单回补差": ("通用", 0, lambda p, n: (lambda f: f(np.log(p.d)) - f(np.log(p.a)))(lambda x: (lambda e: -roll(x.diff(), n).cov(e) / roll(e, n).var())((x - roll(x, 24).mean()).shift(1)))),  # 要 盘口深度。附录四 179：偏离均值后下一小时补回几成，买方补得快说明下方有人守
    "大单压盘": ("暴涨前", 0, lambda p, n: (lambda f: f(p.b, p.a) - f(p.v - p.b, p.d))(lambda x, y: np.log(roll(x * p.c, n).max() / roll(y, 8).mean()))),  # 要 盘口深度、主动买入量。附录四 124：最大一小时吃单够吃掉几份对面挂单，买减卖
    "托压小时": ("暴跌", 0, lambda p, n: (lambda f: f(p.d, p.v - p.b) - f(p.a, p.b))(lambda x, y: np.log(roll(x, n).mean() / roll(y * p.c, n).mean()))),  # 要 盘口深度、主动买入量。附录四 150：买单扛得住几小时主动卖，减卖单扛得住几小时主动买
    "急撤差": ("暴跌", 0, lambda p, n: (lambda f: f(np.log(p.d)) - f(np.log(p.a)))(lambda x: x.diff(4).rolling(n, min_periods=n).min() / roll(x.diff(4), n).std())),  # 要 盘口深度。四小时里撤得最狠的一次，买方比卖方狠为负，做市的先躲哪边
    "挂单重心差": ("横盘", 0, lambda p, n: (lambda x: (roll(p.d * x, n).sum() / roll(p.d, n).sum() - roll(p.a * x, n).sum() / roll(p.a, n).sum()) / sd(p) / n ** .5)(lc(p).shift(72) - lc(p).shift(72).rolling(n, min_periods=1).mean())),  # 要 盘口深度。买单堆的价位减卖单堆的价位，买单越堆在高处越是追着挂
    "薄时涨跌": ("暴涨中", 0, lambda p, n: roll(p.r.shift(72), n).corr(np.log(p.d + p.a))),  # 要 盘口深度。涨跌出在盘口厚的时候为正，出在薄的时候为负，薄时推出来的价站不住
    "隐形脆弱": ("暴跌", 1, lambda p, n: roll(beyond(p, np.log((p.wide / p.c).clip(lower=1e-4)).shift(72), np.log(p.d + p.a), np.log(p.t.where(p.t > 0)).shift(72)), n).mean().where(p.d.notna())),  # 要 盘口深度。同样挂单和成交额下振幅比别的币多出多少，挂单是虚的
    "盘口往绩": ("通用", 0, lambda p, n: (lambda x, m: roll(x.shift(24), m).corr(ahead(p, 24)) * x)(oddity(np.log(p.d / p.a)), max(n, 72))),  # 要 盘口深度。这个币过去的盘口失衡和随后一天涨跌同向还是反向，乘现在的失衡
    "大盘托底": ("轮动", 0, lambda p, n: (lambda x: beta(p, max(n, 168)).sub(1).mul(roll(x, max(n // 8, 1)).mean() - roll(x, n).mean(), axis=0))(pooled(p, np.log(p.d / p.a)))),  # 要 盘口深度。全场买单变厚利于弹性大的币，变薄利于弹性小的
    "涨跌缺托": ("慢涨阴跌", 0, lambda p, n: (lambda x, y: (x * y).clip(upper=0) * np.sign(x))(push(p, n).shift(72).clip(-3, 3), (lambda z: roll(z, n // 2).mean() - roll(z, n // 2).mean().shift(n // 2))(np.log(p.d / p.a)) / roll(np.log(p.d / p.a), n).std())),  # 要 盘口深度。价涨而买盘相对变薄为负，价跌而买盘相对变厚为正：涨的没人托，跌的有人接
    "跌时补买": ("暴跌", 0, lambda p, n: (lambda r: (roll(np.log(p.d).diff() * (r < 0), n).sum() - roll(np.log(p.a).diff() * (r > 0), n).sum()) / n ** .5)(p.r.shift(72))),  # 要 盘口深度。跌的小时买单添多少，减涨的小时卖单添多少，添得多是有人接
    "挤空": ("暴涨中", 0, lambda p, n: push(p, n).clip(lower=0) * np.log((p.i / p.o) / (p.i / p.o).shift(n)).clip(lower=0) * (roll(p.fr, n).mean() < 0)),  # 要 持仓额、多空比。价涨、持仓币数涨、近 n 小时平均资金费为负；顺、逆两个方向都考，看接着涨还是掉头
    # 官方宏观，全场一个数，只定做不做、做多做空；「截面」进场一笔不开
    # 一、CFTC 芝商所期货持仓，都是净持仓占未平仓量的份额
    "资管加仓": ("通用", 0, lambda p, n: flat(p, news(p.资, n))),  # 要 CFTC。养老金、基金这类真钱进出慢，一次配置要分几周买完，加了一周往往还接着加
    "对冲基金回补": ("通用", 0, lambda p, n: flat(p, news(p.冲, n))),  # 要 CFTC。对冲基金的净空多半是买现货卖期货吃价差；净空缩小是套利在撤，现货那条腿跟着卖，净空变大是有新钱借道买现货
    "小户偏多": ("暴涨中", 0, lambda p, n: flat(p, news(p.散, n, 2))),  # 要 CFTC。够不上报告线的小户追涨，净多比平时高得多时，后面接手的人少；窗口放长，看的是拥挤不是新动作
    "前四空头集中": ("暴跌", 0, lambda p, n: flat(p, news(p.空 - p.多, n))),  # 要 CFTC。最大四家的净空占比减净多占比；空头挤在几家手里，一家平仓就能推价，多头挤在几家手里则反过来
    "空头家均仓": ("换挡", 0, lambda p, n: flat(p, news(np.log(p.均), n))),  # 要 CFTC。对冲基金空头平均每家多大。家数没变、每家更重，是老套利加到了额度边上，再加不动；每家变轻是先减仓后走人
    "以太受宠": ("轮动", 0, lambda p, n: flat(p, news(p.以 - p.资, n))),  # 要 CFTC。资管在以太坊上的净多份额减比特币上的，机构肯往外圈走，说明愿意冒险，山寨币整体受益；2021 年 4 月才有
    "价仓背离": ("慢涨阴跌", 0, lambda p, n: flat(p, tide(p, n) - tame(news(p.资, n)))),  # 要 CFTC。币价涨了资管没跟着加，涨是杠杆推的；币价跌了资管没减，跌是被动砍仓
    "多空换手": ("换挡", 0, lambda p, n: flat(p, tame(news(p.冲, n)) * tame(news(p.散, n)).abs())),  # 要 CFTC。对冲基金在动、小户也在大动，是仓位换了主人；只有一边动，多半是移仓
    # 二、财政部每日国债收益率
    "实际利率": ("通用", 0, lambda p, n: flat(p, news(p.实, n))),  # 要 国债。币不生息，扣掉通胀的十年利率越高，拿着越亏；大资金按周调仓，利率动完币价还没走完
    "通胀预期": ("通用", 0, lambda p, n: flat(p, news(p.十 - p.实, n))),  # 要 国债。名义减实际。预期升时抗通胀的说法有人买，预期急跌多是需求塌，风险资产一起跌
    "国债曲线变陡": ("换挡", 0, lambda p, n: flat(p, news(p.十 - p.二, n))),  # 要 国债。十年减两年。长端抬是增长和发债的担心，短端落是要降息，两头都会改风险资产的定价
    "加息预期": ("通用", 0, lambda p, n: flat(p, news(p.二 - p.季, n))),  # 要 国债。两年减三个月，约等于市场押未来两年政策利率往哪走，比真的加息早几个月
    "抢短债": ("暴跌", 0, lambda p, n: flat(p, news(p.月 - p.季, n))),  # 要 国债。一个月比三个月跌得多，是有人不计价钱抢最短的现金替代品，缺美元时先出现，之后才轮到卖币
    "利率波动": ("暴涨前", 0, lambda p, n: flat(p, (lambda q: np.log((q.rolling(full_weeks(n) // 2, min_periods=84).mean() + 1e-6) / (q.rolling(2 * full_weeks(n), min_periods=84).mean() + 1e-6)))(single(p.十).diff() ** 2))),  # 要 国债。十年利率近来跳得比平时大，做市和风险平价的钱按波动减仓，不分资产一起减；静下来又加回去
    "利率牵着走": ("通用", 0, lambda p, n: flat(p, rate_beta(p, n) * news(p.实, n))),  # 要 国债。币价有时跟利率走，有时不理。先量近来跟得多紧，再乘利率刚走的方向，不跟的时候自动变小
    # 三、两样合用
    "顺风加仓": ("通用", 0, lambda p, n: flat(p, (lambda a, b: np.sign(a) * (a * b).clip(lower=0) ** .5)(tame(news(p.资, n)), -tame(news(p.实, n))))),  # 要 CFTC、国债。实际利率降、资管也在加，才算真有钱因宏观进来；两边不一致记零
    # 币本位合约，BTC、ETH 合成全场一个数；除了「远期撑腰」，「截面」进场一笔不开
    "币本位占比升": ("暴涨前", 0, lambda p, n: flat(p, lately(duo(p.占), n))),  # 要 币本位占比。拿币当保证金的多是矿工、大户和长期持币的，他们的成交占比先抬，说明老手在动，U 本位的散户还没跟
    "以太占比领先": ("轮动", 0, lambda p, n: flat(p, lately(leg(p.占, "ETH") - leg(p.占, "BTC"), n))),  # 要 币本位占比。大户的活跃从比特币挪到以太坊，是往高弹性的币走，后面轮到山寨；挪回来是避险
    "跌时币本位热": ("暴跌", 0, lambda p, n: flat(p, -duo(p.占).rolling(max(n, 72), min_periods=max(n, 72) // 3).corr(p.m))),  # 要 币本位占比。币本位多单跌时保证金跟着缩水，强平更猛；占比总在跌的小时变大，说明卖压是被迫的，不是看空
    "爆仓味的涨跌": ("暴跌", 0, lambda p, n: flat(p, pooled(p, push(p, max(n // 4, 8))) * (pct(duo(p.占).rolling(8).mean(), 720) - .5).clip(lower=0))),  # 要 币本位占比。同样的涨跌，币本位占比冲到高位时多半是强平推的，推完容易回头；占比平常时是正常买卖，记零
    "两边价差偏离": ("通用", 0, lambda p, n: flat(p, lately(duo(p.价), n))),  # 要 两边价差。一边按美元计价，一边按 USDT 计价，差的主要是 USDT 对美元贵还是便宜：贵是场外钱急着进来，便宜是在撤
    "两边价差抖动": ("暴跌", 0, lambda p, n: flat(p, (lambda d: np.log(d.rolling(max(n // 8, 8)).std() / d.rolling(n, min_periods=n // 3).std()))(duo(p.价).diff()))),  # 要 两边价差。平时两边靠套利贴得很紧，忽然抖得厉害，是套利的人缺钱或不信 USDT，风险在变大
    "以太价差独走": ("轮动", 0, lambda p, n: flat(p, lately(leg(p.价, "ETH") - leg(p.价, "BTC"), n))),  # 要 两边价差。两个币相减，USDT 贵贱就消掉了，剩下的是以太坊在哪一边更挤，反映持币大户和 U 本位资金对山寨的分歧
    "两边费差水平": ("通用", 0, lambda p, n: flat(p, duo(p.费).rolling(n, min_periods=n // 3).mean())),  # 要 两边费差。持币的人比拿 U 的人多付资金费还要做多，是真看好；反过来是持币的在卖出套保
    "两边费差变化": ("通用", 0, lambda p, n: flat(p, lately(duo(p.费), n, 4))),  # 要 两边费差。两类人的急切程度在换位，U 本位忽然比币本位贵，是新来的散户追进来，容易到头
    "费差价差错位": ("换挡", 0, lambda p, n: flat(p, pct(duo(p.费).rolling(max(n // 6, 8)).mean(), 720) - pct(duo(p.价).rolling(max(n // 6, 8)).mean(), 720))),  # 要 两边费差、两边价差。币本位费率已经高了价差没跟，说明溢价被套利的压着，挤的那边撑不久
    "远期价差偏离": ("通用", 0, lambda p, n: flat(p, lately(duo(p.远), n))),  # 要 远期价差。季度合约没有资金费，90 天的价差就是愿意为三个月杠杆付的价，机构和期现套利都在这里，抬头是中期加杠杆
    "远期塌缩不对称": ("暴跌", 0, lambda p, n: flat(p, (lambda d: (d.rolling(max(n // 2, 24)).min() + d.rolling(max(n // 2, 24)).max()) / d.rolling(672, min_periods=224).std())(duo(p.远).diff(8)))),  # 要 远期价差。八小时里缩得最狠的一次比撑得最狠的一次大多少。远期急缩是大杠杆被清，清完抛压就没了
    "期限预期差": ("慢涨阴跌", 0, lambda p, n: flat(p, pct(duo(p.远).rolling(max(n // 6, 8)).mean(), 720) - pct(pooled(p, p.fr).rolling(max(n // 6, 8)).mean(), 720))),  # 要 远期价差。资金费是当下的热度，远期是三个月的预期：当下热而远期不热是一时起哄，当下冷而远期不冷是错杀
    "远期曲线变陡": ("换挡", 0, lambda p, n: flat(p, lately(duo(p.次) - duo(p.远), n))),  # 要 远期价差、次季当季差。远的一段比近的一段贵得更多，是有耐心的钱在买；近的反而贵，是急用杠杆，多在行情尾巴
    "远期撑腰": ("趋势", 0, lambda p, n: (lambda m, d: m.where(np.sign(m).mul(np.sign(d), axis=0) > 0, 0).where(m.notna() & flat(p, d).notna()))(p.r.rolling(n, min_periods=n // 3).sum() / sd(p) / n ** .5, lately(duo(p.远), n))),  # 要 远期价差。远期只当开关：本币涨跌和远期价差同向才跟，反向就记零不做。没有远期资金认账的涨跌走不远
    "远期不认新高": ("暴涨中", 0, lambda p, n: flat(p, pct(p.m.cumsum(), max(n, 72)) - pct(duo(p.远), max(n, 72)))),  # 要 远期价差。全场价在自己近期的高位而远期价差不在，涨是现货空头回补推的，没有人愿意为三个月后加价
    # 链上拥堵，全场一个数；除了「随堵而涨」，「截面」进场一笔不开
    # 一、以太坊区块
    "链上变贵": ("通用", 0, lambda p, n: flat(p, lately_vs(np.log(single(p.基)), n))),  # 要 以太坊区块。基础费由区块满不满自动定，抬升就是抢着上链的人变多；链上先热，钱再从链上流到交易所的山寨币
    "淡时不淡": ("横盘", 0, lambda p, n: flat(p, lately_vs(np.log(single(p.基).rolling(24, min_periods=12).min() / single(p.基).rolling(24, min_periods=12).mean()), n))),  # 要 以太坊区块。一天里最冷清那小时的基础费，比全天平均便宜多少。差得少是全天都有人用，长住的用户多了；差得多是靠几阵抢购撑着
    "抢跑尖峰": ("插针", 0, lambda p, n: flat(p, lately_vs(np.log(single(p.贵) / single(p.基)), n))),  # 要 以太坊区块。一小时里最贵那块比平均贵多少。尖峰来自抢发行、清算和套利，尖峰变密说明有人不计成本在抢，常在行情急转前后
    "堵而不涨": ("慢涨阴跌", 0, lambda p, n: flat(p, evened(lately_vs(np.log(single(p.基)), n)) - tape(p, stretch(n)[0]).clip(-3, 3))),  # 要 以太坊区块。链上用得多而币价没跟，是需求走在价前；币价涨而链上冷清，涨的只是合约里的杠杆
    "涨跌带堵": ("暴跌", 0, lambda p, n: flat(p, evened(lately_vs(np.log(single(p.基)), n)) * tape(p, stretch(n)[0]).clip(-3, 3))),  # 要 以太坊区块。跌的时候链上抢着上，是抵押借款被清算，卖压是被迫的，卖完就没了；涨的时候堵是追买。静悄悄地涨跌是另一回事，符号相反
    "满块增多": ("暴涨前", 0, lambda p, n: flat(p, lately_vs(single(p.满), n))),  # 要 以太坊区块。顶格装满的块占几成。基础费是慢慢加上去的，满块先变多，费后涨，比看价钱早；2021 年 8 月才有
    "美亚费差": ("轮动", 0, lambda p, n: flat(p, (lambda x, h: lately_vs(x.where((h >= 13) & (h < 21)).rolling(24, min_periods=6).mean() - x.where(h < 8).rolling(24, min_periods=6).mean(), n))(np.log(single(p.基)), p.hour))),  # 要 以太坊区块。美国白天的基础费比亚洲白天高多少。差拉大是欧美的钱在进场，山寨币的大行情多由那边带起
    # 二、比特币区块
    "出块变慢": ("暴跌", 0, lambda p, n: flat(p, np.log(pace(single(p.块), max(n, 72)) / 6))),  # 要 比特币区块。难度按每小时六块定，实际出得少就是矿机在关。关机的矿工往往在卖存币，出块快则是新机器在上
    "算力回升": ("换挡", 0, lambda p, n: flat(p, (lambda x: x.rolling(stretch(n)[0], min_periods=24).mean() - (x.rolling(1008, min_periods=72).max() + x.rolling(1008, min_periods=72).min()) / 2)(np.log(pace(single(p.块), 168) * single(p.难))))),  # 要 比特币区块。一周出块数乘难度就是算力，看它在六周高低之间的哪头。从低处升回上半截，说明撑不住的矿工已经卖完走了，抛压少了一截
    "难度上调": ("通用", 0, lambda p, n: flat(p, lately_vs(np.log(single(p.难)), n))),  # 要 比特币区块。两周才调一次，调上去以后同样的机器挖得少，成本高的矿工要多卖币付电费；调下来则喘一口气
    "矿工靠费": ("暴涨中", 0, lambda p, n: flat(p, (lambda f: f(stretch(n)[0]) - f(stretch(n)[1]))(lambda k: np.log(pace(single(p.酬), k) / (pace(single(p.酬), k) + pace(single(p.新), k)))))),  # 要 比特币区块。矿工收入里手续费占几成。占得高时收入好，不必卖存币；又多在行情狂热时冲高，两个方向都有道理
    "插队扎堆": ("插针", 0, lambda p, n: flat(p, (lambda d: lately_vs(np.log(d.rolling(168, min_periods=48).max() / d.rolling(168, min_periods=48).mean()), n))(single(p.酬).diff(24)))),  # 要 比特币区块。一周里手续费最高那天是平均的几倍。集中在一两天，是出了事大家抢着搬币；天天差不多，是平常的使用
    "转账变忙": ("通用", 0, lambda p, n: flat(p, pace_vs(single(p.笔), n) - pace_vs(single(p.块), n))),  # 要 比特币区块。平均一块装几笔，除掉了出块快慢。笔数多是小额的人在用，笔数少是大额归集，看的是用的人变多还是变少
    "区块变空": ("横盘", 0, lambda p, n: flat(p, pace_vs(single(p.重), n) - pace_vs(single(p.块), n))),  # 要 比特币区块。平均一块装满几成。块装不满就是没人排队，手续费再低也没人来，是真冷清，不是费率的事
    # 三、两样合用
    "两链冷热差": ("轮动", 0, lambda p, n: flat(p, evened(lately_vs(np.log(single(p.基)), n)) - evened(pace_vs(single(p.酬), n) - pace_vs(single(p.块), n)))),  # 要 以太坊区块、比特币区块。以太坊热、比特币冷，钱在往外圈的币走；反过来是只搬比特币，避险
    "随堵而涨": ("轮动", 0, lambda p, n: in_step(p, np.log(single(p.基).rolling(24, min_periods=12).mean()), n).mul(evened(lately_vs(np.log(single(p.基)), n)), axis=0)),  # 要 以太坊区块。哪些币平时和以太坊链上热闹同进退，链上正在变热就偏向它们，变冷就反过来；每个币不一样，能排名
    # 上市时间，一个币一个数；四个潮是全场一个数，「截面」进场一笔不开。没有现货的（股票类合约都是）不给信号
    "刚上的合约": ("轮动", 0, lambda p, n: spotted(p, lambda p: newly(p.龄, n / 4))),  # 要 上市时间。新合约头几个月，早期拿到币的人才有地方对冲和卖，注意力也在退；上得久的，筹码早换过手
    "现货早很久": ("轮动", 0, lambda p, n: spotted(p, lambda p: np.sign(ahead_of(p)) * np.log1p(ahead_of(p).abs() / (n / 4)))),  # 要 上市时间。现货早上几年的，持币的人散、定价成熟；合约先上、现货后补的，头一段只有杠杆资金在玩，持币的人还少
    "现货合约齐上": ("暴涨中", 0, lambda p, n: spotted(p, lambda p: newly(ahead_of(p).abs(), n / 24) * newly(p.龄, 90))),  # 要 上市时间。现货和合约前后脚一起上，是热度最高的发行，开头定价最满，后面几个月慢慢还
    "半年关口": ("暴跌", 0, lambda p, n: spotted(p, lambda p: newly(182.5 - born(p) % 182.5, n / 24) - newly(born(p) % 182.5, n / 24))),  # 要 上市时间。团队和早期投资人的锁仓常从上币那天算起，半年、一年解一批。关口前为正，过了为负，看人是不是提前跑、跑完是不是就轻了
    "老币刚能做空": ("暴跌", 0, lambda p, n: spotted(p, lambda p: unaged(p, newly(p.龄, n / 4) * (1 - newly(born(p), n / 4)), newly(p.龄, n / 4)))),  # 要 上市时间。现货早就有、合约刚开的老币，原来看空的人没处下手，合约一开压着的空头意见一次放出来；同样新的合约里，扣掉新这一层，只比币本身老不老
    "别种合约刚开": ("轮动", 0, lambda p, n: spotted(p, lambda p: newly(p.添, n / 4))),  # 要 上市时间。刚多开了 USDC、币本位或交割合约，是交易所认定这币有长期需求，做市和套利的钱会跟进来；也可能正开在最热的时候
    "现货对刚加": ("轮动", 0, lambda p, n: spotted(p, lambda p: newly(p.增, n / 4))),  # 要 上市时间。新加法币或稳定币的现货对，多一批人不用换币就能直接买，买盘要过些天才进完
    "刚撤过对": ("慢涨阴跌", 0, lambda p, n: spotted(p, lambda p: newly(p.撤, n / 4))),  # 要 上市时间。被撤掉交易对，多是因为没人做，关注在往外走，后面还可能接着撤
    "挂牌变宽": ("趋势", 0, lambda p, n: spotted(p, lambda p: hung(p) - hung(p).rolling(n, min_periods=n // 3).mean() + .02 * newly(p.增.clip(upper=p.添), n / 24) - .02 * newly(p.撤, n / 24))),  # 要 上市时间。交易对和合约种类净增还是净减，看交易所在给它加码还是收摊；没有净变时只留很轻的先后
    "比年头挂得宽": ("相对强弱", 0, lambda p, n: spotted(p, lambda p: unaged(p, hung(p), np.log1p(born(p) / (n / 4))))),  # 要 上市时间。上得越久自然挂得越多，扣掉年头还多出来的，才是真有人要；年头长却没挂几个的是被冷落的
    "同龄成堆": ("轮动", 0, lambda p, n: spotted(p, lambda p: cohort(p, n / 4))),  # 要 上市时间。前后脚上的合约抢同一批追新的钱，扎堆的互相分流，落单的不挤
    "合约上新潮": ("换挡", 0, lambda p, n: spotted(p, lambda p: flat(p, surge(p.众, n)))),  # 要 上市时间。交易所在行情热时猛上新合约，上得比平时快，新供给分走存量资金，多在一段热闹的后半截
    "现货上新潮": ("暴涨前", 0, lambda p, n: spotted(p, lambda p: flat(p, surge(p.币, n)))),  # 要 上市时间。新币现货上得快，说明发币的人觉得能卖好价，也把场内的钱抽去接新币
    "撤对潮": ("暴跌", 0, lambda p, n: spotted(p, lambda p: flat(p, surge(p.亡, n)))),  # 要 上市时间。成批撤现货交易对，做市的钱在收，是市场转冷的标记，也常在冷到底的时候
    "潮里的老合约": ("轮动", 0, lambda p, n: spotted(p, lambda p: np.log(p.龄).pipe(lambda x: x.sub(x.where(p.pool).mean(axis=1), axis=0)).mul(surge(p.众, n), axis=0))),  # 要 上市时间。上新快的时候钱从老合约挪去追新，上新一停又挪回来，所以年头这件事的方向跟着上新快慢翻
    "币池变年轻": ("换挡", 0, lambda p, n: spotted(p, lambda p: flat(p, pooled(p, newly(p.龄, 90)).pipe(lambda x: x.rolling(max(n // 4, 24), min_periods=8).mean() - x.rolling(min(3 * n, 1008), min_periods=n // 3).mean())))),  # 要 上市时间。成交最大的二十个里新合约变多，是投机换到新故事上，热钱最多也最容易散
    # 公布日历，全场一个数，「截面」进场一笔不开
    # 一、单看一样，公布前和公布后分开
    "议息前": ("通用", 0, lambda p, n: flat(p, bell((single(p.议) <= n) * 1., single(p.议), gone(single(p.息))))),  # 要 日历。议息前一天股市历来偏涨，敢在公布前拿着的人要多收一份补偿；币和股票是同一批冒险的钱
    "议息后": ("通用", 0, lambda p, n: flat(p, bell((1 - gone(single(p.息)) / n).clip(lower=0), single(p.议), gone(single(p.息))))),  # 要 日历。利率定了，大资金要几天到几周才调完仓，越近越重
    "通胀前": ("暴跌", 0, lambda p, n: flat(p, bell((single(p.通) <= n) * 1., single(p.通), gone(single(p.胀))))),  # 要 日历。通胀是这几年最能砸盘的一个数，公布前有人先减仓躲开，价被压低
    "通胀后": ("通用", 0, lambda p, n: flat(p, bell((1 - gone(single(p.胀)) / n).clip(lower=0), single(p.通), gone(single(p.胀))))),  # 要 日历。躲过去的人买回来，不管数好数坏，不确定没了
    "非农前": ("横盘", 0, lambda p, n: flat(p, bell((single(p.非) <= n) * 1., single(p.非), gone(single(p.农))))),  # 要 日历。非农在月初周五，前几天正好是月初新钱进场，和通胀前不是一回事
    "非农后": ("通用", 0, lambda p, n: flat(p, bell((1 - gone(single(p.农)) / n).clip(lower=0), single(p.非), gone(single(p.农))))),  # 要 日历。公布在周五，后面接着周末，传统市场关门，没消化完的只能在币上接着走
    # 二、三样合起来
    "风险出清": ("换挡", 0, lambda p, n: flat(p, tally(p, n, -1) - tally(p, n, 1))),  # 要 日历。刚过去几件减去快要来几件；都过去了敢加仓，都还没来先收手
    "公布扎堆": ("插针", 0, lambda p, n: flat(p, bell((lambda x: x * x)(tally(p, n, -1) + tally(p, n, 1)), *soonest(p)))),  # 要 日历。前后几件挤在一起，做市的收窄挂单，来回扫止损；平方让挤在一起比分开的更重
    "空档": ("横盘", 0, lambda p, n: flat(p, np.log(soonest(p)[0] / n).clip(-2, 2))),  # 要 日历。离下一件事还远，没有排定的风险，借钱做多的敢加杠杆；快到了反过来
    # 三、几样之间的次序和会期里的位置
    "先数后会": ("换挡", 0, lambda p, n: flat(p, np.tanh((single(p.议) - pd.concat([single(p.通), single(p.非)], axis=1).min(axis=1)) / n))),  # 要 日历。开会前还有数要出，结果没定，市场还能改主意；数都出完只等开会，路已经定了
    "通胀等会": ("慢涨阴跌", 0, lambda p, n: flat(p, np.tanh((gone(single(p.胀)) - gone(single(p.息))) / n))),  # 要 日历。最近的一件是会还是通胀：会在后，联储已经对那个通胀表过态；通胀在后，还没人出来解释
    "隔周潮": ("轮动", 0, lambda p, n: flat(p, np.cos(2 * np.pi * gone(single(p.息)) / 336) * np.exp(-gone(single(p.息)) / (8 * n)))),  # 要 日历。股市的涨多半落在议息后双数的那几周，联储内部两周碰一次头，消息跟着漏出来；越往后越淡
    "静默期": ("暴涨前", 0, lambda p, n: flat(p, bell(single(p.静) - 1 - (single(p.静) - 1).rolling(n, min_periods=1).mean(), single(p.议), gone(single(p.息))))),  # 要 日历。会前十来天到会后一天官员不许说话，没人出来泼冷水也没人安抚；刚进去为正，刚放开为负
    # 四、排定的日子配上币价，日子去掉就不成立
    "临近减仓": ("暴涨中", 0, lambda p, n: flat(p, mtide(p, n) * (1 - soonest(p)[0] / 96).clip(lower=0))),  # 要 日历。公布前四天，之前涨得多的先被兑现，跌得多的先被平空；离得远就不算
    "公布后顺走": ("暴涨中", 0, lambda p, n: flat(p, since_news(p) * np.exp(-soonest(p)[1] / n))),  # 要 日历。从公布前那根算起走了多远；新消息一次吃不完，头几天接着同一个方向，越久越不算
    "老套路": ("通用", 0, lambda p, n: flat(p, habit(p, n))),  # 要 日历。近六周里公布前、公布后、空档各自平均怎么走，现在是哪一种就照哪一种
}


def signal(enter, flip, z, r, mom, cz, sign, whole, rank, low, high, side):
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
    if sign:
        go &= (np.round(whole_mean(cz), 4) if whole else cz) * sign > 0  # 减过全场的信号，全场平均是浮点零头，不当有方向
    return (go * np.where(s > 0, 1, -1)).astype(np.int8), s


# 信号区结束
ENTER = ("截面", "时序", "穿越", "回落", "价背离", "全场")
LEAVE = ("定时", "信号消失", "反向信号", "追踪回撤", "止盈止损")
AXES = {"回看": (24, 72, 168, 336, 672), "持有": (8, 24, 72, 168, 336), "币": ("全部", "前五", "六到二十"), "方向": ("双向", "只多", "只空")}
NAMES, STEP = list(SIG), 8  # 每 8 小时在 0、8、16 点那根收盘后决策，下一根开盘进出，避开资金费整点


def feature(job):
    """一段、一个回看长度的全部信号，写进共享矩阵。"""
    root, part, back = job
    a, b = blocks(len(HOURS))[part]
    grid = np.load(root / "panel.npz")
    frame = lambda k: pd.DataFrame(grid[k][a:b], HOURS[a:b], grid["coins"])
    p = basis({k: frame(k) for k in FEED if k in grid}, frame("rank"))
    out = np.load(root / "signal.npy", mmap_mode="r+")
    with np.errstate(all="ignore"):
        for i, (_, level, make) in enumerate(SIG.values()):
            for j, x in enumerate(standard(make(p, AXES["回看"][back]), level, p.pool)):
                out[i, back, j, :, a // STEP:b // STEP] = x.values[::STEP].T
    if not back:
        np.load(root / "分格.npy", mmap_mode="r+")[:, a // STEP:b // STEP] = cells(p)[::STEP].T


def cells(p):
    """行情分八格，每个币每小时归一格，只用当时已有的数据。先判急的再判缓的：0 暴涨前，1 暴涨中，2 暴跌，3 横盘，4 慢涨阴跌，5 插针，6 轮动，7 换挡。"""
    push = lambda n: roll(p.r, n).sum() / std(p, 336) / n ** .5
    day, week, three = push(24), push(168), push(72).where(p.pool)
    wick = np.maximum(np.minimum(p.o, p.c) - p.l, p.h - np.maximum(p.o, p.c)) / roll(p.wide, 168).mean().shift(1)
    turn = (three.std(axis=1) > 1.2 * three.std(axis=1).rolling(672, min_periods=168).median()) & (three.mean(axis=1).abs() < .75)
    swap = (np.sign(day) != np.sign(week)) & (day.abs() > 1) & (week.abs() > 1) | (std(p, 24) > 1.5 * std(p, 168))
    return np.select([wick.where(wick > 1.5).ffill(limit=7) > 3, (day < -2).rolling(24, min_periods=1).max() > 0, day > 2, swap, std(p, 48) / std(p, 672) < .6,
                      np.repeat(turn.values[:, None], p.r.shape[1], 1), week.abs() > .75], [5, 2, 1, 7, 0, 6, 4], 3)


def plain(code):
    """算指纹前，把 basis 里后来加的字母去掉。那里多一个字母，只影响读它的信号，不读它的一个数都不变；不去掉，接一类新料，尺子、信号矩阵和全部旧成绩就都作废重来。
    读到的新字还没进 basis，就把那个字记进指纹：漏着考过的，补上以后要重考、重算；早就在里面的什么也不加，旧成绩都认得。"""
    has = "".join(re.findall(r'set\("(iwxsqyzda\w*)', code))
    return re.sub(r'(set\("iwxsqyzda)\w+', r"\1", code) + "".join(sorted(set(re.findall(rf"\bp\.([{''.join(KIND.values())}])\b", code)) - set(has)))


def stamp(root):
    """信号矩阵是用哪版公式、哪份数据算的。改了公式或数据就要重算。"""
    return hashlib.sha256(plain(SOURCE.split("# 信号区开始")[1].split("# 信号区结束")[0]).encode() + (root / "panel.npz").read_bytes()).hexdigest()


def prepare(root):
    """在临时目录里算完，再整份换上，签名最后换。重建途中别的进程读到的还是旧的整份，不会把没算到的零当成没信号、记成考过。"""
    with tempfile.TemporaryDirectory(prefix="重算-", dir=root) as new:
        os.link(root / "panel.npz", Path(new, "panel.npz"))
        press(Path(new))
        for part in ("price.npz", "分格.npy", "signal.npy", "signal.txt"):
            Path(new, part).replace(root / part)


def press(root):
    """把小时线压成决策格上的开盘、极值和资金费，止损那一格再回到小时线找触发的那根。"""
    grid = np.load(root / "panel.npz")
    n, c = grid["c"].shape
    np.lib.format.open_memmap(root / "signal.npy", "w+", np.float32, (len(SIG), len(AXES["回看"]), 2, c, n // STEP))
    np.lib.format.open_memmap(root / "分格.npy", "w+", int, (c, n // STEP))
    with cf.ProcessPoolExecutor(WORKERS) as pool:
        list(pool.map(feature, [(root, s, b) for s in range(len(SEG)) for b in range(len(AXES["回看"]))]))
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
    btc = grid["c"][np.arange(0, n, 24), list(grid["coins"]).index("BTCUSDT")]
    past = np.concatenate([np.r_[np.full(30, np.nan), btc[a // 24:b // 24][30:] / btc[a // 24:b // 24][:-30] - 1] for a, b in blocks(n)])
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
    for k in FEED[7:]:
        if k in grid:
            x = pd.DataFrame(grid[k])
            gap = np.concatenate([recent_gap(x.iloc[a:b], pool[a:b])[::STEP] for a, b in blocks(n)])
            for i, name in enumerate(SIG):
                if re.search(rf"\bp\.{k}\b", " ".join(code([name]))):
                    lack[i] |= gap
    np.savez(root / "price.npz", lack=lack, o=o, h=h, l=l, f=f, vol=ret.values[::STEP].T, tick=tick[:, ::STEP], rank=np.nan_to_num(grid["rank"][::STEP].T, nan=99),
             low=block(l, np.minimum), high=block(h, np.maximum), first=first, mood=np.select([past > .1, past < -.1], [1, -1]), coins=grid["coins"])
    (root / "signal.txt").write_text(stamp(root))


def check(root, names):
    """新信号能不能照搬到实盘。实盘那一刻只有最近 WARM 根，拿这一截重算，最后一根要和整段算的一样；用到以后的数据、要更长的历史，都会对不上。"""
    grid, bad = dict(np.load(root / "panel.npz")), False
    def panel(start, end, live=False):
        frame = lambda k: pd.DataFrame(grid[k][start:end], HOURS[start:end], grid["coins"])
        return basis({k: frame(k) for k in FEED}, ranks(frame("v") * frame("c")) if live else frame("rank"))
    seen = []
    for a, b in blocks(len(HOURS))[:2]:  # 第二段也查：盘口深度 2023 年才有。除了隔四千根查一处，还站到每四千根里最大那一跳的前一根，只在大涨大跌才偷看的也跑不掉
        jump = pd.DataFrame(np.log(grid["c"][a:b])).diff().abs().where(grid["rank"][a:b] <= TOP).max(axis=1).fillna(0).values
        ends = [*range(b - 15, a + WARM, -4000), *(x + int(jump[x - a:x - a + 4000].argmax()) for x in range(a + WARM, b - 15, 4000))]
        seen.append((a, panel(a, b), {end: panel(end - WARM, end, True) for end in ends}))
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
def replay(e, s, plans, spin, cell, cells, rank, o, h, l, f, at, paid_at, vol, tick, low, high, first, cost, maker, days, log):
    """逐币逐格走一遍。spin 是每份对照整体错开的格数：同样的信号、同样的名次，换成另一时刻那个名次的币的行情，0 是真题。
    对照的币在那一刻也在池里，所以选币、同涨同跌、笔数和持有期都和真题一样，只有信号和行情对不上。log 非空时记真题逐笔。返回逐日净收益、笔数和毛利净利、每天开几笔。
    plans 每行是一种出场和持有小时，一次扫完。cell 是进场那一刻的行情分格，按格分开记账。
    maker 是挂单每边成本，负数就是吃单。挂在决策后那根的开盘价，一小时内穿过一个最小变动价位才成交，进场没成交就放弃，出场没成交下一根按市价出。"""
    c, n = e.shape
    size, line = (len(spin), len(plans), cells), 0
    out, stat = np.zeros((*size, days)), np.zeros((*size, 3))
    seen, swap = np.zeros((*size, days), np.uint8), np.full((TOP + 1, n), -1)
    for i in range(c):
        for t in range(n):
            if rank[i, t] <= TOP:
                swap[int(rank[i, t]), t] = i
    for i in range(c):
        if not e[i].any():
            continue
        after, stamp = np.full(n + 1, n), n
        for t in range(n - 1, -1, -1):  # 空仓时直接跳到下一次有信号的格
            stamp = after[t] = t if e[i, t] else stamp
        for k, q in np.ndindex(size[:2]):
            leave, hold = plans[q]
            way = entry = best = wide = paid = stop = side = 0.
            begin = d = g = 0
            t = -1
            while t < n - 1:
                t += 1
                if not way:
                    t = after[t]
                    if t == n:
                        break
                j, shut, day = (t + spin[k]) % n, 0., t // 3
                a = j * STEP + 1
                if way:
                    price = at[d, j]
                    move, best = way * (price / entry - 1), max(best, way * price)
                    age, flip = (t - begin) * STEP, not s[i, t] * way > 0
                    if (leave == 0 and age >= hold or leave == 1 and (flip or age >= 2 * hold)
                            or leave == 2 and (e[i, t] == -way or age >= 3 * hold)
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
                        way = 0.
                if not way and e[i, t] and e[i, t] != shut:
                    d = swap[int(rank[i, t]), j] if spin[k] else i
                    if d < 0 or np.isnan(vol[d, j]) or np.isnan(at[d, j]):
                        continue
                    near, side = tick[d, j] * .999, maker if maker >= 0 else cost
                    if maker >= 0 and not (l[d, a] <= at[d, j] - near if e[i, t] > 0 else h[d, a] >= at[d, j] + near):
                        continue
                    way, entry, begin, paid, g = e[i, t], at[d, j], t, 0., cell[i, t]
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
                if not way:
                    continue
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
                    way = 0.
    return out, stat, seen


MIN, SPECS, YEAR = (100, 40), 12, np.array([t.year for t in HOURS[::24]])  # 最少笔数和进场天数，每题参数组数
MODES = {"吃单": -1., "挂单": 2e-4}  # 每边成本，负数用 toll() 的吃单成本
AXIS = {"信号": [n + w for n in NAMES for w in ("顺", "逆")], "进场": ENTER, "出场": LEAVE, "条件": ["无", *(n + w for n in NAMES for w in ("高", "低"))], "条件看": ("本币", "全场"), **AXES}
DATA, CUTS = {}, np.append(np.arange(210, len(YEAR), 14), len(YEAR))  # 滚动挑组合的日子：每 14 天一次，最后一次看全部开发段


def load(root, cost, maker=-1.):
    grid = np.load(root / "price.npz")
    DATA.update({k: grid[k] for k in grid.files}, cell=np.load(root / "分格.npy"), z=np.load(root / "signal.npy", mmap_mode="r"), at=grid["o"][:, 1::STEP].copy(), paid_at=grid["f"][:, ::STEP].copy(), cost=cost, maker=maker)


def play(spec, spin, log=np.zeros((0, 8)), cell=None):
    """跑一个规格。spec 是各轴的档位序号，顺序同 AXIS。返回的和 replay 一样，少出场那一维。"""
    sig, enter, leave, cond, whole, back, hold, coin, side = spec
    z, d = DATA["z"][:, back], DATA
    e, s = signal(enter, 1 - 2 * (sig % 2), *z[sig // 2], z[0, 0], d["z"][(cond - 1) // 2, 2, 0], (cond > 0) * (1 - 2 * ((cond - 1) % 2)), whole, d["rank"], *((1, TOP), (1, 5), (6, TOP))[coin], (0, 1, -1)[side])
    e[:, d["lack"][sig // 2] | (d["lack"][(cond - 1) // 2] if cond else False)] = 0
    return [x[:, 0] for x in fight(e, s, [(leave, AXES["持有"][hold])], spin, cell, d["maker"], log)]


def fight(e, s, plans, spin, cell=None, maker=-1., log=np.zeros((0, 8))):
    """把行情和成本接到撮合上。"""
    cell, cells = (np.zeros(e.shape, int), 1) if cell is None else (cell, 8)
    return replay(e, s, np.array(plans), spin, cell, cells, *(DATA[k] for k in ("rank", "o", "h", "l", "f", "at", "paid_at", "vol", "tick", "low", "high", "first", "cost")), maker, len(YEAR), log)


def tval(x):
    return x.mean(-1) / np.maximum(x.std(-1), 1e-12) * x.shape[-1] ** .5


def past(net, count):
    """站在每个 CUTS 那天，只用那天以前的逐日净收益算的成绩，形状 日子×条数。count 是每天开几笔：那天以前不满 100 笔，或进场不满 40 天，记 -99。"""
    total, power, trades, live = (np.cumsum(x, axis=1, dtype=float)[:, CUTS - 1].T for x in (net, net ** 2, count, count > 0))
    return np.where((trades >= MIN[0]) & (live >= MIN[1]), total / np.sqrt(np.maximum(power - total ** 2 / CUTS[:, None], 1e-12)), -99)


def work(job):
    """一道题的全部参数组，连同每份对照。对照和真题一样各挑自己最好的一组，搜索量相同。"""
    spin, specs = job
    days, stat, seen = (np.stack(x, axis=1)[:, :, 0] for x in zip(*(play(s, spin) for s in specs)))
    enough = (stat[..., 0] >= MIN[0]) & ((seen > 0).sum(-1) >= MIN[1])
    return np.where(enough, tval(days), np.nan), stat[0], days[0].astype(np.float32), past(days[0], seen[0])


def fresh():
    """累计状态，大小只随信号个数变，不随题数涨。seen：0 没出过，1 出过，2 样本不够，换了数据再考。shelf：留着去重用的逐日净收益。past、path、spec：站在每个 CUTS 那天看，真题里最好的四十道，跑满.py 挑组合用。"""
    return dict(batch=0, data="", peak=np.full(K, -99.), seen=np.zeros([len(v) for v in list(AXIS.values())[:5]], np.int8), shelf={},
                past=np.full((len(CUTS), 1), -99.), path=np.zeros((len(CUTS), 1, len(YEAR)), np.float32), spec=np.zeros((len(CUTS), 1, len(AXIS)), np.int16))


def recall(root):
    """读回累计状态。清单末尾加了新信号，旧记录补零。"""
    state, book = fresh(), root / "状态.npz"
    if book.exists():
        old = np.load(book)
        state.update(batch=int(old["batch"]), data=str(old["data"]), **{k: old[k] for k in ("peak", "past", "path", "spec")})
        state["seen"][tuple(map(slice, old["seen"].shape))] = old["seen"]
        files = sorted((root / "库").glob("*.npz"))[:state["batch"]]
        for i in range(0, len(files), 500):  # 五百批一合，批数多了重启也快
            part = [dict(np.load(x)) for x in files[i:i + 500]]
            keep(state, {k: np.concatenate([x[k] for x in part]) for k in part[0]})
    return state


def ruler(root):
    """尺子的摘要：打分用到的函数和常数，加开高低收量、资金费、溢价和名次。只加新料不算变。"""
    grid, tree = np.load(root / "panel.npz"), {x.name: ast.get_source_segment(SOURCE, x) for x in ast.parse(SOURCE).body if isinstance(x, ast.FunctionDef)}
    text = repr((MODES, STOP, TOP, K, MIN)) + "".join(tree[k] for k in ("recent_gap", "basis", "standard", "signal", "press", "replay", "play", "fight", "work", "tval", "past"))
    return hashlib.sha256(plain(text).encode() + b"".join(grid[k].tobytes() for k in (*FEED[:7], "rank", "mark_open"))).hexdigest()[:8]


def shelter(root):
    """这把尺子的结果目录和行情摘要。行情缺新接的料就先重拼，信号矩阵过期就先重算；成本、打分或行情一变就换目录从头跑，旧成绩不混用。"""
    keys = set(np.load(root / "panel.npz").files)
    if set(FEED) - set("".join(KIND[k] for k in "BMLNK")) - keys or ("coins" in keys and "mark_open" not in keys):
        build(root)
    if set(FEED) - keys:
        graft(root)
    if not (root / "signal.txt").exists() or (root / "signal.txt").read_text() != stamp(root):
        prepare(root)
    # 单币实测只升不降，取整前至少升 2 bp 才换档。
    paid = [y for book in Path(__file__).parent.glob("登记.json") for x in json.loads(book.read_text())["真钱"].values() for y in x.get("cost_bp", [])]
    if len(paid) >= 30 and (real := float(np.mean(paid) + 2 * np.std(paid, ddof=1) / len(paid) ** .5)) - toll(root) >= 2:
        pd.DataFrame([[time.strftime("%FT%T"), len(paid), real, round(real)]]).to_csv(root / "换档.csv", mode="a", header=False, index=False)
    cost = toll(root) / 1e4
    home = root / f"每边{cost * 1e4:g}-{ruler(root)}"
    (home / "跑满").mkdir(parents=True, exist_ok=True)
    return cost, home, hashlib.sha256((root / "panel.npz").read_bytes()).hexdigest()[:12]


def desk(home, mode):
    """配对题的结果放哪。挂单另开一格，成绩、线、累计状态都不和吃单混。"""
    return home if mode == "吃单" else home / mode


def keep(state, new):
    """逐日净收益只留过线的，和每个信号顺、逆各最强的一百道，其余按规格随时能重算。返回新来的里留下了哪些。"""
    old = state["shelf"]
    both = {k: np.concatenate([old[k], x]) if old else x for k, x in new.items()}
    order = np.lexsort((-both["score"], both["sig"]))
    first = np.r_[True, np.diff(both["sig"][order]) != 0]
    place = np.arange(len(order)) - np.maximum.accumulate(np.where(first, np.arange(len(order)), 0))
    stay = np.zeros(len(order), bool)
    stay[order] = place < SHELF
    stay |= both["won"]
    state["shelf"] = {k: x[stay] for k, x in both.items()}
    return stay[len(order) - len(new["sig"]):]


def kin():
    """同一时刻币间名次的相关，取一周那一档。绝对值到 0.5 就算相似，不拿来互相配对。"""
    x = np.nan_to_num(np.where(DATA["rank"] <= TOP, DATA["z"][:, 2, 1], np.nan)[..., ::STEP]).reshape(len(NAMES), -1)
    # 名次不变时相关没有定义。同一信号仍不能和自己配对，包括顺逆两个方向。
    with np.errstate(invalid="ignore"):
        return (abs(np.corrcoef(x)) >= .5) | np.eye(len(x), dtype=bool)


def new_material():
    """按公式实际读取的字段找用到新料的信号，保留原编号。"""
    return [n for n in NAMES if re.search(rf"\bp\.[{''.join(KIND.values())}]\b", " ".join(code([n])))]


def pair_pool():
    new = np.isin(NAMES, new_material())
    return ~kin() & (new[:, None] | new[None, :])


def remaining(seen, pool=None):
    """只数能配且没考过的。旧批次里的同源题已经排除了，不能再扣一次。"""
    allowed = (~kin() if pool is None else pool).repeat(2, axis=0).repeat(2, axis=1)
    return int(np.count_nonzero(allowed[:, None, None, :, None] & (seen[..., 1:, :] == 0)))


def plan(state, size, pool=None):
    """出下一批配对题：一个信号当方向，另一个不相似的信号当条件，从没出过的里均匀抽。不带条件的由跑满.py 全考，不在这里出。"""
    allowed = pair_pool() if pool is None else pool
    rng, seen, out = np.random.default_rng(20261222 + state["batch"]), state["seen"] > 0, []
    draw = lambda axes: tuple(int(rng.integers(len(v))) for v in axes)
    for _ in range(size * 100):
        q = draw(list(AXIS.values())[:5])
        if q[3] and not seen[q] and allowed[(q[3] - 1) // 2, q[0] // 2]:
            seen[q], specs = True, set()
            while len(specs) < SPECS:
                specs.add((*q, *draw(AXES.values())))
            out.append(sorted(specs))
        if len(out) == size:
            return out
    sys.exit(print("题快抽完了。同一批信号再拼只会抬高线，请在 SIG 末尾加新信号。"))  # 正常退出，常驻不会空转重启


def distinct(score, days, old=None):
    """去重：和更强的题（本批的，或以前留下的）逐日净收益相关到 0.7，就算那道题的变体。另报和以前留下的都不像的有哪些。"""
    unit = days - days.mean(1, keepdims=True)
    unit /= np.maximum(np.linalg.norm(unit, axis=1, keepdims=True), 1e-12)
    keep, near = [], np.zeros((1, len(days))) if not old else abs(old["unit"] @ unit.T)
    beaten = (near * (old["score"][:, None] >= score)).max(0) >= .7 if old else near[0] > 1
    for i in np.argsort(-score):
        if not beaten[i] and (not keep or abs(unit[keep] @ unit[i]).max() < .7):
            keep.append(i)
    return np.array(keep, int), unit, near.max(0) < .7


def run(root, home, specs, state, cost, lead=0, mode="吃单"):
    """跑一批：真题和 K 份对照同时算，出表，更新累计的线。lead 不为零就是拿一份对照当真题，自查用。"""
    spin = np.roll(np.arange(K + 1), -lead) * (len(YEAR) * 3) // (K + 1)
    with cf.ProcessPoolExecutor(WORKERS, initializer=load, initargs=(root, cost, MODES[mode])) as pool:
        t, stat, days, score = (np.stack(x) for x in zip(*pool.map(work, [(spin, q) for q in specs], chunksize=4)))
    top = np.nan_to_num(np.nanmax(np.where(np.isnan(t), -99, t), axis=2), nan=-99)
    state["peak"] = np.maximum(state["peak"], top[:, 1:].max(0))
    state["batch"] += 1
    best = np.argmax(np.where(np.isnan(t[:, 0]), -99, t[:, 0]), axis=1)
    pick = stat[np.arange(len(specs)), best]
    spec = [q[b] for q, b in zip(specs, best)]
    new = np.argsort(-(score := score.transpose(1, 0, 2).reshape(len(CUTS), -1)), axis=1)[:, :40]
    order = np.argsort(-np.concatenate([state["past"], score := np.take_along_axis(score, new, 1)], axis=1), axis=1)[:, :40]
    for word, x in (("past", score), ("path", days.reshape(-1, len(YEAR))[new]), ("spec", np.array(specs).reshape(-1, len(AXIS))[new])):
        state[word] = np.concatenate([state[word], x], axis=1)[np.arange(len(CUTS))[:, None], order]
    level = state["peak"]
    line = float(level.max())
    real = days[np.arange(len(specs)), best]
    alive = np.flatnonzero((top[:, 0] > 0) & (pick[:, 2] > 0))
    kept, unit, novel = distinct(top[alive, 0], real[alive], state["shelf"])
    novel, unit, kept = int(novel[kept].sum()), unit[kept], alive[kept]
    stay = keep(state, new := dict(unit=unit, score=top[kept, 0], sig=np.array([q[0][0] for q in specs])[kept], won=top[kept, 0] > line))
    (desk(home, mode) / "库").mkdir(exist_ok=True)
    np.savez(desk(home, mode) / "库" / f"{state['batch']:07d}.npz", **{k: x[stay] for k, x in new.items()})
    where = np.select([top[:, 0] == -99, pick[:, 1] <= (cost if mode == "吃单" else MODES[mode]) * 2 * pick[:, 0], pick[:, 2] <= 0, ~np.isin(np.arange(len(specs)), kept), top[:, 0] <= np.median(level), top[:, 0] <= line],
                      ["1 样本不够", "2 毛利盖不过成本", "3 扣完资金费不赚", "4 和更强的题重复", "5 没过线", "5 差一点"], "6 过线")
    for q, word in zip(specs, where):
        state["seen"][q[0][:5]] = 2 if word[0] == "1" else 1
    trades = np.maximum(pick[:, 0], 1)
    table = pd.DataFrame(dict(规格=["_".join(map(str, x)) for x in spec], 题=[title(x) for x in spec], 停在=where, 成绩=top[:, 0],
                              笔数=pick[:, 0].astype(int), 每笔毛利bp=pick[:, 1] / trades * 1e4, 每笔净利bp=pick[:, 2] / trades * 1e4))
    mood = np.load(root / "price.npz")["mood"]
    for word, rows in [*((f"{y}年", YEAR == y) for y in np.unique(YEAR)), ("涨市", mood > 0), ("跌市", mood < 0), ("横盘", mood == 0)]:
        table[word + "净%"] = real[:, rows].sum(1) / TOP * 100  # 分段只用来看，不拿来挑
    order = np.argsort(-top[:, 0])
    return table.iloc[order].reset_index(drop=True).round(3), dict(线=line, 差一点的线=float(np.median(level)), 新题=novel, 对照各份最好=top[:, 1:].max(0).round(2).tolist())


SOURCE = Path(__file__).read_text()
ZONE = SOURCE.split("# 信号区开始")[1].split("\n", 1)[1].split("# 信号区结束")[0]
PARTS = {x.name: ast.get_source_segment(ZONE, x) for x in ast.parse(ZONE).body if isinstance(x, ast.FunctionDef)}
LINES = {ast.literal_eval(k): ast.get_source_segment(ZONE, v) for x in ast.parse(ZONE).body if isinstance(x, ast.Assign) for k, v in zip(x.value.keys, x.value.values)}
STRATEGY = '''"""{title}。由 screen.py {digest} 生成，信号代码与粗筛逐字相同。"""
import concurrent.futures as cf, io, json, re, time, types, zipfile
import numpy as np, pandas as pd, requests
from freqtrade.enums import RunMode
from freqtrade.strategy import IStrategy
{helpers}
SIG = {{{lines}}}
FILES = {files}
SINCE, STOCKS = "{since}", "{stocks}".split()


class {name}(IStrategy):
    timeframe, can_short, stoploss, minimal_roi, max_open_trades = "1h", True, -{stop}, {{}}, -1
    startup_candle_count = {warm}

    def __init__(self, config):
        super().__init__(config)
        self.book, self.extra, self.asked, self.pause, self.lack, self.spot, self.spot_at, self.sure, self.pages = {{}}, {{}}, 0, 0, False, {{}}, 0, {{}}, {{}}
        if config.get("runmode") == RunMode.BACKTEST:
            self.startup_candle_count = 0  # 预热不足处信号本来就是空值，和粗筛同一起点

    def informative_pairs(self):
        return [(p, "1h", k) for p in self.dp.current_whitelist() for k in (("funding_rate", "premiumIndex", "mark") if set("{more}") & set("qyz价") else ("funding_rate", "premiumIndex"))]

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

    def bot_loop_start(self, current_time, **kwargs):
        """原生 K 线不带成交笔数 k、主动买入量 b，也没有持仓额 i、大户持仓多空比 w、全体账户多空比 x，实盘从公开接口和公开归档补，不带密钥。跟着原生收完的最后一根走，一根只取一轮，没收完的不要。
        取不到就空着，那一刻不开新仓，平仓照常；被限流就停到对方给的时间。刚启动要补历史，一分钟最多五十页，免得挤掉全停和平仓的查询。"""
        if not "{more}" or self.config["runmode"] not in (RunMode.LIVE, RunMode.DRY_RUN) or time.time() < self.pause:
            return
        if "s" in "{more}":
            self.pull_spot()
        hour, pairs = 3600000, self.dp.current_whitelist()
        span = {{q: [int(d.date.iloc[i].timestamp() * 1000) for i in (0, -1)] for q, d in zip(pairs, map(self.dp.get_pair_dataframe, pairs)) if len(d)}}
        last = max((x[1] for x in span.values()), default=0)
        if last == self.asked:
            return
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

        def ask(url, read, **params):
            """问一次，读成表。没有这个文件返回空；三次都问不到就报错，外面停下。"""
            for _ in range(3):
                if time.time() > until or time.time() < self.pause:
                    break
                try:
                    got = requests.get(url, timeout=5, params=params)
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
        def gather(tag, want):
            """照 macro_pages、coin_pages 列的页一页页问，返回 名字→原文。截止日过了七天的页不会再变，问到一回就留着；没过的每根重问。
            有一页没问到就返回 None，这一根不给，谁都不开，歇一分钟接着问缺的。"""
            kept = self.pages[tag] = {{name: self.pages[tag][name] for name, *_ in want if name in self.pages.get(tag, {{}})}}
            got = {{}}
            try:
                for name, url, params, end in want:
                    got[name] = kept.get(name) or ask(url, lambda x: macro_read(x.text), **params)
                    if got[name] is None:  # 地址不在了，不能当成没有新数
                        raise TimeoutError(name)
                    if end < pd.Timestamp(last, unit="ms").floor("D") - pd.Timedelta("7D"):
                        kept[name] = got[name]
            except TimeoutError:
                self.asked, self.pause = 0, max(self.pause, time.time() + 60)
                return None
            return got
        def rows(table):
            return {{int(t.timestamp() * 1000): {{k: x for k, x in row.items() if x == x}} for t, row in zip(table.index, table.to_dict("records"))}}
        clock = pd.to_datetime(list(range(last - {warm} * hour, last + hour, hour)), unit="ms")
        def coin_side(pair):
            """币本位合约。问哪几页、怎么对齐、推后多久，都是上面 coin_ 开头的函数，和研究同一份；U 本位那一半用原生手上的。推后一小时，所以只问到 last 以前，那些根早就收定了。"""
            coin = pair.split("/")[0]
            if coin not in ("BTC", "ETH"):
                return None  # 只取这两个币，别的问都不用问，就是没有
            start = last - {warm} * hour
            got = gather("币本位" + coin, coin_pages(coin, *(pd.Timestamp(t, unit="ms") for t in (start - start % (1000 * hour), last))))
            if got is None:
                return old.get(pair, {{}})
            def native(kind, column):
                d = self.dp.get_pair_dataframe(pair, "1h", kind)
                return d.set_index("date")[column].tz_localize(None).reindex(clock) if len(d) else pd.Series(np.nan, clock)
            return rows(coin_table(coin, got, pd.DataFrame(dict(v=native("futures", "volume"), c=native("futures", "close"), q=native("mark", "close"), f=native("funding_rate", "open")))))
        def shared(_):
            """官方宏观。问哪几页、怎么读、推后多久，都是上面 macro_ 开头的函数，和研究同一份，这里只管问。往前多问十五天，头一根才有数。"""
            got = gather("宏观", macro_pages([(clock[0].floor("D") - pd.Timedelta("15D"), clock[-1].floor("D") + pd.Timedelta("1D"))]))
            return rows(macro_table([*got.values()], clock)) if got else old.get(pairs[0], {{}}) if pairs else {{}}
        def blank(_):
            """链上拥堵、上市时间、公布日历先占位：取数函数等开发段考过了再写。一根也不给，用到它的策略谁都不开，平仓照常。"""
            return {{}}
        def spot_age(pair):
            """现货上市那三样也先占位。哪种报价的现货都没有的币（股票类合约都是），就是确实没有，不挡别的币；有现货的还没取，照样谁都不开。"""
            return {{}} if any(self.dp.market(f"{{x}}/{{q}}") for x, _ in aliases(pair.split("/")[0]) for q in ("USDT", "USDC", "FDUSD", "TUSD", "BUSD", "BTC", "ETH", "BNB", "TRY", "EUR")) else None
        for file, work in dict(料=pull, 持仓=dig, 深度=depth, 币本位=coin_side, 宏观=shared, 链上=blank, 上市=blank, 现货上市=spot_age, 日历=blank).items():
            if set(keys := FILES[file]) & set("{more}"):
                old = self.extra.get(file, {{}})
                with cf.ThreadPoolExecutor(8) as pool:  # 宏观全场一个数，只取一次，每个币都填它
                    got = dict(zip(pairs, pool.map(work, pairs))) if file != "宏观" else dict.fromkeys(pairs, work("") or {{}})
                self.sure.update({{(file, q): last for q, x in got.items() if x is None}})
                self.extra[file] = {{q: old.get(q, {{}}) if x is None else x for q, x in got.items()}}
                with open(f"{{self.config['user_data_dir']}}/{{file}}.csv", "a") as note:  # 收线时看到的数，留着和归档逐根核对
                    for q, x in self.extra[file].items():
                        if last in x and last not in old.get(q, {{}}):
                            print(self.dp.market(q)["id"], last, *(x[last].get(k, "") for k in keys), sep=",", file=note)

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
            return [q not in twins or clock[-1] in self.spot.get(twins[q][0], {{}}) if k == "s" else self.sure.get((kind(k), q)) == clock[-1] for q in pairs]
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
        way, s = signal({enter}, {flip}, z, r, {mom}, {cz}, {sign}, {whole}, np.nan_to_num(rank.values[pick].T, nan=99), {low}, {high}, {side})
        vol = p.r.rolling(336, min_periods=168).std().values[pick].T
        way = np.where(np.isnan(vol) | lack[pick], 0, way)
        if "现" in more:  # 「全场」进场是全池一起做，不看单个币有没有信号，没有现货的（股票类合约都是）在这里挡住。粗筛的 signal 一改旧成绩全作废，没动，开发段里差这千分之四的格
            way = np.where(p.现.isna().values[pick].T, 0, way)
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


def name(spec):
    return "S" + "_".join(map(str, spec))


def code(names):
    """这几个信号用得到的信号行和函数，行里写 SIG["别的信号"] 的也跟着抄。策略文件抄它，跑满.py 拿它认公式变没变。"""
    used, todo = set(), {*names, "recent_gap", "basis", "standard", "signal", "aliases"}
    while todo:
        used.add(word := todo.pop())
        todo |= {w for w in re.findall(r"\w+", LINES.get(word) or PARTS[word]) if w in LINES or w in PARTS} - used
    return ", ".join(f"{k!r}: {x}" for k, x in LINES.items() if k in used), "\n\n\n".join(x for k, x in PARTS.items() if k in used)


def write(folder, spec):
    """把一个规格写成自包含的原生策略文件。"""
    sig, enter, leave, cond, whole, back, hold, coin, side = spec
    base, gate = NAMES[sig // 2], NAMES[(cond - 1) // 2]
    words = [base, *["动量"] * (enter == 4), *[gate] * (cond > 0)]
    lines, body = code(words)
    tools = [x for kind, work in (("M", ("macro_pages", "macro_read", "macro_table")), ("B", ("coin_pages", "macro_read", "coin_table"))) if re.search(rf"\bp\.[{KIND[kind]}]\b", lines + body) for x in work]
    lines, body = code([*words, *tools])  # 用到官方宏观、币本位才抄它的取数函数，别的策略文件和旧成绩的指纹都不变
    n = AXES["回看"][back]
    text = STRATEGY.format(
        name=name(spec), title=title(spec), site=SITE, digest=hashlib.sha256(SOURCE.encode()).hexdigest()[:12], helpers="\n\n" + body + "\n\n",
        lines=lines, files=FILES, since=SINCE, stocks=" ".join(STOCKS), stop=STOP, warm=WARM, near=NEAR, top=TOP, sig=base, back=n, enter=enter, flip=1 - 2 * (sig % 2),
        mom=f'score("动量", {n})[0]' if enter == 4 else 0, cz=f'score("{gate}", 168)[0]' if cond else 0,
        sign=(cond > 0) * (1 - 2 * ((cond - 1) % 2)), whole=whole, low=(1, 1, 6)[coin], high=(TOP, 5, TOP)[coin], side=(0, 1, -1)[side],
        leave=leave, hold=AXES["持有"][hold], reason=LEAVE[leave], more="".join(k for k in FEED[7:] if re.search(rf"\bp\.{k}\b", lines + body)))
    (folder / f"{name(spec)}.py").write_text(text)


def title(spec):
    word = [AXIS[k][i] for k, i in zip(AXIS, spec)]
    return f"{word[0]}·{word[1]}·{word[2]}" + (f"·当{word[4]}{word[3]}" if spec[3] else "") + f"，看{word[5]}拿{word[6]}小时，{word[7]}{word[8]}"


def native(root, specs, part):
    """同一批规格用原生回测跑一段，逐笔对账。币安现在的合约清单里没有下架币，这里固定一份市场规格。"""
    from unittest.mock import patch
    from ccxt.async_support import binance
    from freqtrade.data.btanalysis import load_backtest_stats
    from freqtrade.exchange import Binance
    from freqtrade.main import main
    a, b, cost = *blocks(len(HOURS))[part], toll(root) / 1e4
    packed, home = np.load(root / "panel.npz"), root / f"native-{part}"
    grid = {k: packed[k] if k == "coins" else packed[k][a:b] for k in ("coins", *FEED, "mark_open")}
    (home / "futures").mkdir(parents=True, exist_ok=True)
    (home / "strategies").mkdir(exist_ok=True)
    pairs = {c: f"{c[:-4]}/USDT:USDT" for i, c in enumerate(map(str, grid["coins"])) if np.isfinite(grid["c"][:, i]).any()}
    for i, c in enumerate(grid["coins"]):
        for kind, keys in (("futures", "ohlcv"), ("mark", ("mark_open", "z", "y", "q", "v")), ("funding_rate", "fffff"), ("premiumIndex", "ppppp")) if c in pairs else ():
            table = pd.DataFrame({k: grid[x][:, i] for k, x in zip(("open", "high", "low", "close", "volume"), keys)})
            table.insert(0, "date", HOURS[a:b].tz_localize("UTC"))
            table.dropna().reset_index(drop=True).to_feather(home / "futures" / f"{pairs[c].replace('/', '_').replace(':', '_')}-1h-{kind}.feather")
    for k in FEED[7:]:  # 一样料一个文件，时间×币，策略回测时自己读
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
    load(root, cost)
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


def loop(root, times, size, mode="吃单"):
    """连着跑。每批先把题落盘再算，算完记账、更新状态。每道题一行账，压缩后约一百字节；过线的和差一点的另记 好题.csv，每批按最新的线重判。"""
    cost, home, data = shelter(root)
    state = recall(base := desk(home, mode))
    if state["data"] != data:  # 数据换了，样本不够的放回去再考
        state["seen"][state["seen"] == 2], state["data"] = 0, data
    load(root, cost)
    pool = pair_pool()
    for _ in range(times):
        if Path(__file__).read_text() != SOURCE:
            sys.exit("脚本换了，退出，由常驻重启")
        start, folder = time.time(), base / "批" / f"{state['batch'] // 1000:04d}" / f"{state['batch'] + 1:07d}"
        folder.mkdir(parents=True, exist_ok=True)
        specs = plan(state, size, pool)
        np.savez_compressed(folder / "题.npz", np.array(specs, np.int16))
        table, info = run(root, home, specs, state, cost, mode=mode)
        table.to_csv(folder / "表.csv.gz", index=False)
        (folder / "结果.json").write_text(json.dumps(info, ensure_ascii=False, indent=1))
        stop = table["停在"].str[2:].value_counts()
        row = dict(批=state["batch"], 开始=time.strftime("%F %T", time.localtime(start)), 秒=round(time.time() - start), 脚本=hashlib.sha256(SOURCE.encode()).hexdigest()[:12], 数据=data,
                   题数=len(table), 还剩=remaining(state["seen"], pool), 不同的题=info["新题"], 过线=int(stop.get("过线", 0)), 差一点=int(stop.get("差一点", 0)), 样本不够=int(stop.get("样本不够", 0)), 线=round(info["线"], 2),
                   最好=round(float(table["成绩"][0]), 2), **({} if mode == "吃单" else {"成交": mode}))
        path, good = base / "好题.csv", table[table["停在"].str[2:].isin(["过线", "差一点"])].assign(批=state["batch"])
        good = pd.concat([pd.read_csv(path), good]) if path.exists() else good
        good = good[good["成绩"] > info["差一点的线"]]  # 线随题数抬，以前过线的也按现在的线重判
        good["停在"] = np.where(good["成绩"] > info["线"], "6 过线", "5 差一点")
        good.to_csv(path, index=False)
        row["现在过线"] = int((good["成绩"] > info["线"]).sum())
        path = base / "批次.csv"
        pd.DataFrame([row]).to_csv(path, mode="a", header=not path.exists(), index=False)
        np.savez(base / "状态.新.npz", **{k: state[k] for k in state if k != "shelf"})
        (base / "状态.新.npz").replace(base / "状态.npz")
        print(row, *table["题"][table["停在"] == "6 过线"], sep="\n  ", flush=True)


if __name__ == "__main__":
    os.nice(10)
    home, what, rest = Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3:]
    home.mkdir(parents=True, exist_ok=True)
    if what == "data":
        build(home)
        graft(home)
        prepare(home)
    elif what == "loop":
        loop(home, int(rest[0]), int(rest[1]) if len(rest) > 1 else 1500, *rest[2:])
    elif what == "check":
        check(home, rest)
    elif what == "native":
        native(home, [tuple(map(int, x.split("_"))) for x in rest[1:]], int(rest[0]))
    else:
        raise SystemExit(__doc__)
