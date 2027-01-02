"""独立检验共用的归档、市场排名、已登记策略模板与前视检查。"""
import ast, collections, dis, functools, hashlib, io, json, re, sys, time, types, unicodedata, zipfile
import http.client, urllib.error, urllib.parse, urllib.request
from pathlib import Path
from xml.etree import ElementTree
import numpy as np, pandas as pd
LEGACY = (("2020-01-01", "2022-08-25"), ("2023-01-06", "2025-06-28"), ("2026-03-01", "2026-12-31"))
SITE = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision"
STOP, TOP, WARM = .25, 20, 2494


def calendar(sample):
    global SAMPLE, DEV, HOURS, SEG
    SAMPLE = sample
    DEV = (tuple(sample["开发区间"]),) if sample else LEGACY
    HOURS = pd.DatetimeIndex(np.concatenate([pd.date_range(a, b, freq="h", inclusive="left") for a, b in DEV]))
    SEG = np.searchsorted(HOURS, [pd.Timestamp(a) for a, _ in DEV])


calendar(None)
FEED = "ohlcvfp"  # 行情，一个字母一张 时间×币 的表：开高低收量、资金费、溢价
KIND, KEYS, TEXT = "", "", ""  # 接着哪一类料、它的字、料文件原文。由 wear 换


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


def prices(root):
    """只核区间标记，旧版未标日期的面板不能当成扩展后的行情。"""
    grid = np.load(root / "panel.npz")
    if json.loads(str(grid.get("sample", "null"))) != (SAMPLE or list(map(list, DEV))):
        grid.close()
        raise ValueError("行情与事前区间不符，请按登记区间另建目录")
    return grid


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


# 信号区开始：已登记的策略模板按原样取用信号函数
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
NAMES = list(SIG)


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


AXIS = {"进场": ENTER, "出场": LEAVE, **AXES}  # 一个规格是 信号名加顺或逆，再接这几样的档位序号，写出来像 水库顺_1_0_2_3_0_0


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
    """载入已登记的数据源。旧记录列明谁付钱、为何还付，可用推断。
    普通题按日历天算识别率，独立事件日至少 40 天。限价单的登记条件见开考.py。
    """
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
    """这几个信号用得到的信号行和函数，行里写 SIG["别的信号"] 的也跟着抄。用于复现已登记策略。"""
    helpers = (hourly_rank, recent_gap, basis, standard, signal)
    used, todo = set(), set(names) | {fn.__name__ for fn in helpers}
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




if __name__ == "__main__":
    # 只检查已登记面板的前视，不发起开发检验。
    if len(sys.argv) < 3:
        raise SystemExit("用法：screen.py 面板目录 数据源文件 [信号...]")
    wear(sys.argv[2])
    if hasattr(OWN, "题"):
        question()
    check(Path(sys.argv[1]), sys.argv[3:])
