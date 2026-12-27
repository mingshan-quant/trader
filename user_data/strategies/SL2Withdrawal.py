"""独立检验 二层提现：待执行增减顺·全场·反向信号，看72拿72小时，全部双向；双周占满周逆·全场·信号消失，看672拿24小时，六到二十双向；门户执行成功逆·价背离·定时，看168拿72小时，全部双向。由 screen.py dfd31d3db871 生成，信号代码与粗筛逐字相同。"""
import concurrent.futures as cf, io, json, re, time, types, zipfile
import numpy as np, pandas as pd, requests
from freqtrade.enums import RunMode
import ccxt
from decimal import Decimal
from freqtrade.exchange import amount_to_contract_precision
from freqtrade.strategy import IStrategy


def roll(x, n):
    return x.rolling(n, min_periods=n)


def recent_gap(x, pool):
    return (pool & x.isna() & x.notna().shift().rolling(72, min_periods=1).max().eq(1)).any(axis=1).values


def basis(g, rank):
    g = g.copy()
    day = rank.index.floor("D")
    for k in g.keys() - set("ohlcvfp"):
        v = g[k].where(g[k] > 0)
        # 只看此前完整的在池日。首次有料前和全市场缺失日不进分母，后来缺失不能抹去早先信号。
        has = v.notna().groupby(day).any()
        want = has.cummax() & (rank <= 20).groupby(day).first()
        missing = (~has).where(want).where(has.any(axis=1), axis=0).rolling(30,min_periods=1).mean().shift()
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


from collections import OrderedDict


import json


import re


字 = "证终兑旧排积久转"


门户对 = ["0xbeb5fc579115071764c7423a4f12edde41f106ed", "0x49048044d57e1c92a77f79988d21fa8faf74e97e"]


主题对 = ["0x67a6208cfcc0801d50f6cbe764733f4fddf66ac0b04442061a8a8c0cb6b63f62",
       "0xdb5c7652857aa163daadd670e116628fb42e869d8ac4251ef8971d9e5727df1b"]


分段 = (("2023-01-01", "2024-04-01", 16308190, 19557288),
      ("2024-04-01", "2024-08-12", 19557289, 20508813),
      ("2024-08-13", "2024-11-01", 20515981, 21089068),
      ("2024-11-01", "2026-12-01", 21089069, 26531541),
      ("2026-12-26 23:00:00", None, 26717656, None))


节点 = "https://eth-mainnet.g.alchemy.com/public"


def 所在段(hours):
    for a, b, lo, hi in 分段:
        if pd.Timestamp(a) <= hours[-1] and (b is None or hours[-1] < pd.Timestamp(b)):
            return a, b, lo, hi
    raise ValueError("未登记本段公开取数的起点与块范围，不能用滚动首根充作队列起点")


def 事件表(rows):
    events = []
    for x in rows:
        t, data, who = x["topics"], x["data"], x["address"].lower()
        if x.get("removed") or who not in 门户对 or not all(re.fullmatch("0x[a-f0-9]{64}", v) for v in (*t, x["blockHash"], x["transactionHash"])):
            raise ValueError("失效事件或来源不符")
        if len(t) == 4 and t[0] == 主题对[0] and data == "0x" and all(a.startswith("0x" + "0" * 24) for a in t[2:]):
            status = -1
        elif len(t) == 2 and t[0] == 主题对[1] and re.fullmatch("0x0{63}[01]", data):
            status = int(data, 16)
        else:
            raise ValueError("证明或终结载荷格式不符")
        events.append([int(x.get("blockTimestamp") or x["timeStamp"], 16), int(x["blockNumber"], 16), int(x["logIndex"], 16),
                       who, t[1], status, x["blockHash"], x["transactionHash"]])
    frame = pd.DataFrame(events, columns=["秒", "块", "序", "门户", "提款", "状态", "区块哈希", "交易"]).sort_values(["块", "序"], ignore_index=True)
    if frame.duplicated(["块", "序"]).any() or not frame.秒.is_monotonic_increasing or frame[["块", "区块哈希"]].drop_duplicates().块.duplicated().any():
        raise ValueError("重复、分叉或时间倒序")
    return frame


def 读批(get, calls):
    body = [dict(jsonrpc="2.0", id=i, method=name, params=params) for i, (name, params) in enumerate(calls)]
    reply = sorted(json.loads(get(节点, body=body)), key=lambda x: x["id"])
    if [x["id"] for x in reply] != list(range(len(body))) or any(x.get("result") is None or "error" in x for x in reply):
        raise ValueError("公开节点返回不全")
    return [x["result"] for x in reply]


def 公开日志(get, lo, hi, kept):
    # 通过逐笔核对后才推进块号，回包有错下一轮仍从原块取。
    same = kept.get("起块") == lo and kept["下块"] <= hi + 1
    rows = kept["日志"].copy() if same else []
    for start in range(kept["下块"] if same else lo, hi + 1, 1000):
        end = min(start + 999, hi)
        spans = [(i, min(i + 99, end)) for i in range(start, end + 1, 100)]
        pages = 读批(get, [("eth_getLogs", [dict(address=门户对, topics=[主题对], fromBlock=hex(a), toBlock=hex(b))]) for a, b in spans])
        for (a, b), page in zip(spans, pages):
            if not isinstance(page, list) or len(page) >= 10000 or any(not a <= int(x["blockNumber"], 16) <= b or x.get("removed") is not False for x in page):
                raise ValueError("超范围或响应截断")
        rows.extend(x for page in pages for x in page)
    events = 事件表(rows)
    kept.update(起块=lo, 下块=hi + 1, 日志=rows)
    return events


def 逐时(hours, events):
    """一段连续开发小时，返回原始笔数。段前的队列未知，每段从头记。"""
    起点 = hours[0].value // 10**9
    终点 = hours[-1].value // 10**9
    rows = events.loc[(events["秒"] >= 起点) & (events["秒"] < 终点)]
    rows = rows.sort_values(["块", "序"])
    if rows.duplicated(["块", "序"]).any() or not rows["秒"].is_monotonic_increasing:
        raise ValueError("日志位置重复或区块时间倒退")
    日志 = rows[["秒", "门户", "提款", "状态"]].itertuples(index=False, name=None)
    事件 = next(日志, None)
    新队, 周队, 双周队 = 队列 = (OrderedDict(), OrderedDict(), OrderedDict())
    终结 = set()
    统计 = []
    for h in hours:
        截止 = h.value // 10**9
        证 = 终 = 兑 = 旧 = 老单出队 = 0
        while 事件 is not None and 事件[0] < 截止:
            秒, 门户, 提款, 状态 = 事件
            事件 = next(日志, None)
            标识 = (门户, 提款)
            if 标识 in 终结:
                continue
            if 状态 == -1:
                if not any(标识 in 队 for 队 in 队列):
                    新队[标识] = 秒
                    证 += 1
                continue
            if 状态 not in (0, 1):
                raise ValueError("未知终局状态")
            终结.add(标识)
            终 += 状态  # 含段前已证明的成功执行。无段内证明的不能冲减存量。
            for 队 in 队列:
                if 标识 in 队:
                    首证 = 队.pop(标识)
                    兑 += 状态
                    if 秒 - 首证 >= 14 * 86400:
                        老单出队 += 1
                        旧 += 状态
                    break

        # 按首次证明时间分桶。终局发生在桶龄跨界的同一小时也按实际秒数记。
        for 原, 目标, 天 in ((新队, 周队, 7), (周队, 双周队, 14)):
            while 原 and next(iter(原.values())) < 截止 - 天 * 86400:
                标识, 首证 = 原.popitem(last=False)
                目标[标识] = 首证
        久 = len(双周队)
        积 = 久 + len(周队)
        统计.append((证, 终, 兑, 旧, 老单出队, 积 + len(新队), 积, 久))

    表 = pd.DataFrame(统计, index=hours, columns=list("证终兑旧出排积久"), dtype=float)
    表.iloc[0] = np.nan
    流量 = list("证终兑旧出")
    表[流量] = 表[流量].rolling(24).sum()
    表.loc[hours < hours[0] + pd.Timedelta(days=7), "积"] = np.nan
    表.loc[hours < hours[0] + pd.Timedelta(days=14), "久"] = np.nan
    表.loc[hours < hours[0] + pd.Timedelta(days=15), "旧"] = np.nan
    # 过去一天跨入双周桶 = 存量净变 + 此桶出队。失败也出队，只在成功时才记兑付。
    表["转"] = 表["久"].diff(24) + 表["出"]
    return 表[list(字)]


def 生成(hours, a, events):
    full = pd.date_range(a, hours[-1], freq="h")
    table = 逐时(full, events).reindex(hours)
    return {k: table[k] + 1 for k in 字}


def 末块(get, cutoff, first, stop):
    """只向节点查块钟，找严格早于 H 的末块。每次向 H 走约一半，再二分；不取 H 之后的事件。"""
    def 时钟(n):
        block, = 读批(get, [("eth_getBlockByNumber", [hex(n), False])])
        if int(block["number"], 16) != n:
            raise ValueError("区块号不符")
        return int(block["timestamp"], 16)
    prev = first - 1
    n = first
    while True:
        tick = 时钟(n)
        if tick >= cutoff:
            break
        if n == stop:
            raise ValueError("本段已核块钟不足")
        prev, n = n, n + max(1, (cutoff - tick) // 24)  # 每槽12秒，按半程跳步，只用于减少查钟次数
        if stop is not None:
            n = min(stop, n)
    while prev + 1 < n:
        mid = (prev + n) // 2
        if 时钟(mid) < cutoff:
            prev = mid
        else:
            n = mid
    return prev


def 实盘(hours, coins, get, kept):
    a, b, lo, hi = 所在段(hours)
    end = hours[-1].value // 10**9
    chain, tip = 读批(get, [("eth_chainId", []), ("eth_getBlockByNumber", ["finalized", False])])
    if chain != "0x1" or int(tip["timestamp"], 16) < end:
        return None
    tip = int(tip["number"], 16)
    hi = min(hi, tip) if hi is not None else tip
    first = kept["下块"] if kept.get("起块") == lo and end >= kept.get("截止", end) else lo
    last = 末块(get, end, first, hi)
    events = 公开日志(get, lo, last, kept)
    kept["截止"] = end
    return 生成(hours, a, events)


def 门户均量(x, n):
    return roll(single(x) - 1, n).mean()


def 门户占比(x, y, n):
    return 门户均量(x, n) / 门户均量(y, n).replace(0, np.nan)


SIG = {'动量': ("趋势", 0, lambda p, n: drift(p, p.r, n)), '门户执行成功': ("兑付", 1, lambda p, n: flat(p, np.log1p(门户均量(p.终, n)))), '待执行增减': ("积压", 0, lambda p, n: flat(p, np.log(single(p.排)).diff(n))), '双周占满周': ("积压", 1, lambda p, n: flat(p, 门户占比(p.久, p.积, n)))}
料类 = "二层提现"
FILES = {'二层提现': '证终兑旧排积久转'}
SINCE, STOCKS = "2025-12-11", "AAOI AAPL ABBV ACN ADBE AGPU AKAM ALAB AMAT AMC AMD AMDL AMGN AMZN ANDD ANET ANT ANTHROPIC ANUU APLD APP ARM ARTY ASE ASML ASTS AVGO AXTI BABA BAC BBX BE BITO BMNR BNC BOT BRKB BSP BWET BX BYD BZ CAT CBRS CCJ CEG CIEN CL COHR COIN COPPER COST CRCL CRDO CRM CRML CRWD CRWV CSCO CSOPSAMSUNG2L CSOPSKHYNIX2L CVNA CXMT CYPH DAMD DDOG DELL DIS DJT DKNG DRAM EBAY EIDO EQT ETN EWJ EWT EWY EWZ EWZS FLEX FLNC FOXCONN FRHC FTNT FWDI GDX GEV GIGADEV GLW GME GOOGL GPRO GS GTLB HANMI HD HIMS HK0625 HK0700 HK0992 HK1810 HK1888 HOOD HPE HUT HYUNDAI IBIT IBKR IBM IGV INTC INTW IONQ IREN IVV IWM JD JNJ JPM KLAC KO KODEX200 KORU KSTR KUAISHOU LGELECTRONICS LITE LLY LRCX LYTE MARA MCD MDB MDT MEDIATEK MEITUAN MELI META MINIMAX MOONSHOT MP MRK MRNA MRVL MSFT MSTR MSTU MU MUU MVLL NATGAS NAVER NBIS NET NFLX NIO NKE NOK NOW NU NVD NVDA NVDL NVO OKLO ONDS OPENAI ORCL OURA OXY PANW PATH PAYP PDD PENG PFE PLTR POPMART PYPL QCOM QNTX QQQ RAM RBLX RDDT RDW RIVN RKLB RUM SAMSUNG SAMSUNGEM SECZ SHAZ SHOP SKDD SKHY SKHYNIX SKUU SMCI SMH SMR SNDK SNOW SNPS SNXX SOFI SONY SOXL SOXS SOXX SPCX SPY SQQQ STM STRC STXX TBT TEAM TEM TENCENT TER TMF TQQQ TSLA TSLL TSM TSMC TTWO TWST TXN TZA UBER UNH UNITREE URNM USAR USDBRL USDEX UVXY V VKTX VRT VST WDC WEN WMT XAG XAU XBI XIAOMI XLE XOM XPD XPT ZCSH ZHIPU ZHONGJI ZM ZS".split()

RULES = {'待执行增减': ('反向信号', 2, 72), '双周占满周': ('信号消失', 1, 24), '门户执行成功': ('定时', 0, 72)}  # 每道的出场：叫法、第几种、小时


class SL2Withdrawal(IStrategy):
    timeframe, can_short, stoploss, minimal_roi, max_open_trades = "1h", True, -0.25, {}, -1
    startup_candle_count = 2494

    def __init__(self, config):
        super().__init__(config)
        self.book, self.extra, self.asked, self.pause, self.lack, self.sure, self.kept = {}, {}, 0, 0, False, {}, {}
        self.ends = {}
        if config.get("runmode") == RunMode.BACKTEST:
            self.startup_candle_count = 0  # 预热不足处信号本来就是空值，和粗筛同一起点

    def informative_pairs(self):
        return [(p, "1h", k) for p in self.dp.current_whitelist() for k in ("funding_rate", "premiumIndex")]

    def invalidate_board(self):
        self.book.clear()
        self.process_only_new_candles = False  # 横截面变了，原生只在这一轮重算各币已分析过的同一根

    def bot_loop_start(self, current_time, **kwargs):
        """跟着原生收完的最后一根取新料。取不到就暂停进场，平仓照常。被限流就停到对方给的时间。"""
        if not "终排积久" or self.config["runmode"] not in (RunMode.LIVE, RunMode.DRY_RUN):
            return
        self.process_only_new_candles = self.config.get("process_only_new_candles", super().process_only_new_candles)
        if time.time() < self.pause:
            return
        hour, pairs = 3600000, self.dp.current_whitelist()
        previous, self.ends = self.ends, {q: int(d.date.iloc[-1].timestamp() * 1000) for q, d in zip(pairs, map(self.dp.get_pair_dataframe, pairs)) if len(d)}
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
            return self.fresh.get(pair, old.get(pair, {}))

        keys, old = FILES[料类], self.extra.get(料类, {})
        clock, self.fresh = pd.DatetimeIndex(pd.to_datetime(list(range(last - 2494 * hour, last + hour, hour)), unit="ms")), {}
        coins = {q: q.split(":")[0].replace("/", "") for q in pairs}
        try:
            got = 实盘(clock, [*coins.values()], lambda url, body=None, **params: ask(url, lambda x: x.content, body, **params), self.kept)
            if got is None:
                raise TimeoutError("还没有数")
            got = {k: x.reindex(clock) for k, x in got.items()}
            for q, coin in coins.items():
                has = {k: x if x.ndim == 1 else x[coin] for k, x in got.items() if x.ndim == 1 or coin in x}
                self.fresh[q] = {t: {k: v for k, v in zip(has, row) if v == v} for t, *row in zip(range(last - 2494 * hour, last + hour, hour), *has.values())}
                self.sure.update({(k, q): last for k in keys if k not in has})
        except Exception as e:  # 料出什么错都只是不开新仓，不能带倒主循环
            print(f"{料类} 没取到：{type(e).__name__} {e}")
            self.asked, self.pause, self.fresh = 0, max(self.pause, time.time() + 60), {}
        self.extra[料类] = {q: own(q) for q in pairs}
        with open(f"{self.config['user_data_dir']}/{料类}.csv", "a") as note:  # 收线时看到的数，留着和归档逐根核对
            for q, x in self.extra[料类].items():
                if last in x and last not in old.get(q, {}):
                    print(self.dp.market(q)["id"], last, *(x[last].get(k, "") for k in keys), sep=",", file=note)
        if retry and self.asked:
            self.invalidate_board()

    def board(self, last):
        if last in self.book:
            return self.book[last]
        pairs = sorted(self.dp.current_whitelist())
        def table(kind, column):
            got = {p: self.dp.get_pair_dataframe(p, "1h", kind) for p in pairs}
            return pd.DataFrame({p: d.set_index("date")[column] for p, d in got.items() if len(d)}).reindex(columns=pairs)
        bars = {k[0]: table("futures", k) for k in ("open", "high", "low", "close", "volume")}
        index = bars["c"].index
        turn = bars["v"] * bars["c"]
        for q in pairs:  # 币池只收普通永续。实盘看交易所给的合约类型，回测的行情里没有，看名单
            kind = ((self.dp.market(q) or {}).get("info") or {}).get("contractType")
            if kind != "PERPETUAL" and (kind or q.split("/")[0] in STOCKS):
                turn.loc[index >= SINCE, q] = np.nan
        turn = turn.groupby(index.floor("D"))
        rank = turn.sum(min_count=1).rolling(30, min_periods=1).sum().shift(1).where(turn.count() > 0).rank(axis=1, ascending=False)
        rank = rank.reindex(index.floor("D")).set_axis(index)
        live, clock = self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN), [int(t.timestamp() * 1000) for t in index]
        def extra(k):
            """新料：回测读 native 写好的文件，实盘读 bot_loop_start 取来的。"""
            if not live:
                return pd.read_feather(f"{self.config['datadir']}/{k}.feather").set_index("date").reindex(index=index, columns=pairs)
            data = self.extra.get(料类, {})
            return pd.DataFrame({q: [data.get(q, {}).get(t, {}).get(k, np.nan) for t in clock] for q in pairs}, index)
        def none(k):
            return [self.sure.get((k, q)) == clock[-1] for q in pairs]
        more = {k: extra(k) for k in "终排积久"}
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
        place, vol = np.nan_to_num(rank.values[pick].T, nan=99), p.r.rolling(336, min_periods=168).std().values[pick].T
        made = {
            "待执行增减": signal(5, 1, *score("待执行增减", 72), 0, place, 1, 20, 0),
            "双周占满周": signal(5, -1, *score("双周占满周", 672), 0, place, 6, 20, 0),
            "门户执行成功": signal(4, -1, *score("门户执行成功", 168), score("动量", 168)[0], place, 1, 20, 0),
        }
        made = {k: (np.where(np.isnan(vol) | lack[pick], 0, way), s) for k, (way, s) in made.items()}
        self.book = {last: {q: pd.DataFrame({"date": index[pick], "vol": vol[i], **{f"way{k}": way[i] for k, (way, _) in made.items()}, **{f"score{k}": x[i] for k, (_, x) in made.items()}}) for i, q in enumerate(pairs)}}
        return self.book[last]

    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)
    def custom_stake_amount(self, pair, current_time, current_rate, min_stake, max_stake,
                            leverage, side, **kwargs):
        try:
            if pair not in self.config["发单名单"] or leverage != 1 or not (0 < min_stake <= max_stake):
                return 0.0
            market = self.dp.market(pair)
            step = market["precision"]["amount"]
            lot = amount_to_contract_precision(min_stake / current_rate, step, ccxt.TICK_SIZE, 1)
            mark = (self.dp.funding_rate(pair)["markPrice"] if self._stream()
                    else self.mark_open[pair].at[current_time])
            # 原生最低金额截断到手数后，仍可能低于市价单按标记价计的最低名义。
            if not market["active"] or market["contractSize"] != 1 or lot < market["limits"]["amount"]["min"]:
                return 0.0
            mark = Decimal(str(mark))
            least = Decimal(str(market["limits"]["cost"]["min"]))
            if pair in ("BTC/USDT:USDT", "BNB/USDT:USDT") and mark.is_finite() and mark * Decimal(str(lot)) < least:
                # ETH 这样的一个步长值好几美元，截断后常不够最低名义，多要一个步长。多给半个步长的钱，免得原生再截断时又少一个。
                step = Decimal(str(step))
                lot = Decimal(str(lot)) + step
                # 补步只修正最小仓，过了名义和余额检查还要按分步算 ETHBreak 头仓。
                min_stake = float((lot + step / 2) * Decimal(str(current_rate)))
                if not (mark * lot >= least and min_stake <= max_stake): return 0.0
            elif not mark.is_finite() or mark * Decimal(str(lot)) < least:
                return 0.0
            return min_stake
        except Exception:
            return 0.0
    def populate_indicators(self, df, metadata):
        if not self._stream() and metadata["pair"] in self.config["发单名单"]:
            mark = self.dp.get_pair_dataframe(metadata["pair"], "1m", "mark")
            self.mark_open = getattr(self, "mark_open", {})
            self.mark_open[metadata["pair"]] = mark.set_index("date").open
        last = 0 if self.config["runmode"] == RunMode.BACKTEST else df.date.iloc[-1]
        return df.merge(self.board(last)[metadata["pair"]], "left", "date")

    def populate_entry_trend(self, df, metadata):
        df["enter_long"], df["enter_short"], df["enter_tag"] = 0, 0, None  # 池里有一个币的料没取到，名次就不准，这一刻谁都不开。后写的盖住先写的，所以倒着写
        df.loc[(df["way门户执行成功"] == 1) & (not self.lack), ["enter_long", "enter_short", "enter_tag"]] = [1, 0, "二层提现.门户执行成功"]
        df.loc[(df["way门户执行成功"] == -1) & (not self.lack), ["enter_long", "enter_short", "enter_tag"]] = [0, 1, "二层提现.门户执行成功"]
        df.loc[(df["way双周占满周"] == 1) & (not self.lack), ["enter_long", "enter_short", "enter_tag"]] = [1, 0, "二层提现.双周占满周"]
        df.loc[(df["way双周占满周"] == -1) & (not self.lack), ["enter_long", "enter_short", "enter_tag"]] = [0, 1, "二层提现.双周占满周"]
        df.loc[(df["way待执行增减"] == 1) & (not self.lack), ["enter_long", "enter_short", "enter_tag"]] = [1, 0, "二层提现.待执行增减"]
        df.loc[(df["way待执行增减"] == -1) & (not self.lack), ["enter_long", "enter_short", "enter_tag"]] = [0, 1, "二层提现.待执行增减"]
        return df

    def populate_exit_trend(self, df, metadata):
        return df

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        df, _ = self.dp.get_analyzed_dataframe(pair, "1h")
        k, row, way = trade.enter_tag.split(".")[1], df.iloc[-1], -1 if trade.is_short else 1
        word, leave, hold = RULES[k]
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
        flip = not row[f"score{k}"] * way > 0
        go = word if (leave == 0 and age >= hold or leave == 1 and (flip or age >= 2 * hold)
                or leave == 2 and (row[f"way{k}"] == -way or age >= 3 * hold)
                or leave == 3 and (best - price >= wide * entry or age >= 3 * hold)
                or leave == 4 and (move >= 1.5 * wide or move <= -.75 * wide or age >= 2 * hold)) else None
        trade.set_custom_data("at", str(row.date))
        trade.set_custom_data("go", go)
        return go
