"""以太坊 L1 的 OP 与 Base 提款，观察段首可见的证明，按门户与提款哈希配对。
每根 H 只纳入区块秒严格小于 H 的事件，在 H+1 收盘使用。段首固定，滚动短窗不重置存量。
列出两段开发期、两段独立检验和一段前向观测。未登记起点的区间、尚未最终确认的小时均不提供数据。
"""
from collections import OrderedDict
import json
import re
from screen import flat, np, pd, roll, single


字 = "证终兑旧排积久转"
门户对 = ["0xbeb5fc579115071764c7423a4f12edde41f106ed", "0x49048044d57e1c92a77f79988d21fa8faf74e97e"]
主题对 = ["0x67a6208cfcc0801d50f6cbe764733f4fddf66ac0b04442061a8a8c0cb6b63f62",
       "0xdb5c7652857aa163daadd670e116628fb42e869d8ac4251ef8971d9e5727df1b"]
# 新段登记 UTC 段首、右开段末、段首第一块、块上界。未知段末和上界可空，不能按滚动首根重置。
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


def 取数(hours, coins, get, folder):
    if pd.Timestamp("2020-01-01") <= hours[0] <= hours[-1] < pd.Timestamp("2022-09-01"):
        return {k: pd.Series(np.nan, index=hours) for k in 字}
    import requests, time
    from email.utils import parsedate_to_datetime

    def post(url, body):
        # 仅历史批量取数。HTTP 200 里也可能只有一部分调用收到了 429。
        for delay in (60, 120, 240, 0):
            reply = session.post(url, json=body, timeout=15, allow_redirects=False)
            rows = reply.json() if reply.status_code == 200 else []
            errors = [r["error"]["code"] for r in (rows if isinstance(rows, list) else [rows]) if "error" in r]
            if not errors and reply.status_code == 200: return reply.content
            if not all(type(c) is int for c in errors): raise ValueError("无效的 RPC 错误码")
            if not delay or reply.status_code != 429 and set(errors) != {429}:
                span = body[0]["params"][0].get("fromBlock") if body[0]["method"] == "eth_getLogs" else ""
                raise ValueError(f"{body[0]['method']} {span} HTTP {reply.status_code} RPC {errors}")
            after = reply.headers.get("Retry-After", "0").strip()
            time.sleep(max(delay, int(after) if after.isdigit() else parsedate_to_datetime(after).timestamp() - time.time()))

    with requests.Session() as session:
        return 实盘(hours, coins, post, {})


def 门户均量(x, n):
    return roll(single(x) - 1, n).mean()


def 门户占比(x, y, n):
    return 门户均量(x, n) / 门户均量(y, n).replace(0, np.nan)


def 老单消化(p, n):
    # 每个滚动日能处理的老单包括日初积压和日内跨入双周桶的提款。
    可处理 = 门户均量(p.久, n).shift(24) + 门户均量(p.转, n)
    return 门户均量(p.旧, n) / 可处理.replace(0, np.nan)


SIG = {
    "门户首证": ("证明", 1, lambda p, n: flat(p, np.log1p(门户均量(p.证, n)))),
    "首证增速": ("证明", 0, lambda p, n: flat(p, np.log1p(门户均量(p.证, n // 2)).diff(n // 2))),
    "门户执行成功": ("兑付", 1, lambda p, n: flat(p, np.log1p(门户均量(p.终, n)))),
    "段内证明兑付": ("兑付", 1, lambda p, n: flat(p, np.log1p(门户均量(p.兑, n)))),
    "首证兑付缺口": ("兑付", 1, lambda p, n: flat(p, np.log1p(门户均量(p.证, n)) - np.log1p(门户均量(p.兑, n)))),
    "待执行增减": ("积压", 0, lambda p, n: flat(p, np.log(single(p.排)).diff(n))),
    "满周积压": ("积压", 1, lambda p, n: flat(p, np.log1p(门户均量(p.积, n)))),
    "满周占待执行": ("积压", 1, lambda p, n: flat(p, 门户占比(p.积, p.排, n))),
    "双周积压": ("积压", 1, lambda p, n: flat(p, np.log1p(门户均量(p.久, n)))),
    "双周占满周": ("积压", 1, lambda p, n: flat(p, 门户占比(p.久, p.积, n))),
    "新满双周笔数": ("老单", 1, lambda p, n: flat(p, np.log1p(门户均量(p.转, n)))),
    "老单成功兑付": ("老单", 1, lambda p, n: flat(p, np.log1p(门户均量(p.旧, n)))),
    "老单兑付占比": ("老单", 1, lambda p, n: flat(p, 门户占比(p.旧, p.兑, n))),
    "满周存量变化": ("老单", 0, lambda p, n: flat(p, np.log(single(p.积)).diff(n))),
    "新满双周兑付缺口": ("老单", 1, lambda p, n: flat(p, np.log1p(门户均量(p.转, n)) - np.log1p(门户均量(p.旧, n)))),
    "老单消化率": ("老单", 1, lambda p, n: flat(p, 老单消化(p, n))),
}
