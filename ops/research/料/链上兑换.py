"""链上兑换，全场共用一个数：以太坊上 Uniswap 两代、Sushi、Curve 几个写死的池子里，每小时拿稳定币买走、卖掉多少个 ETH，满 100 个的大单和不到 1 个的小单各多少，拿 ETH 换进、换出多少 WBTC，三币池里抛掉、换进多少 USDT，从段头累加，只看两头的差。"""
from screen import np, pd, flat, single
字 = "买卖吞吐抢逃散抛收放弃要稳"


# 只看这些写死的池子。每个：地址、哪种（二代、三代、Curve）、ETH 是第几种币（0 不是 ETH 配稳定币）、两种币各几位小数。
POOLS = {
    "0xb4e16d0168e52d35cacd2c6185b44281ec28c9dc": (2, 2, 6, 18), "0x0d4a11d5eeaac28ec3f61d100daf4d40471f1852": (2, 1, 18, 6), "0xa478c2975ab1ea89e8196811f51a7b7ade33eb11": (2, 2, 18, 18), "0xbb2b8038a1640196fbe3e38816f3e67cba72d940": (2, 0, 8, 18),
    "0x397ff1542f962076d0bfe58ea045ffa2d347aca0": (2, 2, 6, 18), "0x06da0fd433c1a5d7a4faa01111c044910a184553": (2, 1, 18, 6), "0xc3d03e4f041fd4cd388c549ee2a29a9e5075882f": (2, 2, 18, 18), "0xceff51756c56ceffca006cd410b03ffc46dd3a58": (2, 0, 8, 18),
    "0x88e6a0c2ddd26feeb64f039a2c41296fcb3f5640": (3, 2, 6, 18), "0x8ad599c3a0ff1de082011efddc58f1908eb6e6d8": (3, 2, 6, 18), "0x4e68ccd3e89f51c3074ca5072bbac773960dfa36": (3, 1, 18, 6), "0x11b815efb8f581194ae79006d24e0d814b7697f6": (3, 1, 18, 6),
    "0x60594a405d53811d3bc4766596efd80fd545a270": (3, 2, 18, 18), "0xc2e9f25be6257c210d7adf0d4cd6e3e881ba25f8": (3, 2, 18, 18), "0xcbcdf9626bc03e24f779434178a73a0b4bad62ed": (3, 0, 8, 18), "0x4585fe77225b41b697c938b018e2ac67ac5a20c0": (3, 0, 8, 18),
    "0xbebc44782c7db0a1a60cb6fe97d0b483032ff1c7": (0, 0, 0, 0)}
SWAPS = {"0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822": 2, "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67": 3, "0x8b3e96f2b889fa771c53c981b40daf005f63f637f1869f707052d15a3dd97140": 0}
XATU, AWS = "https://data.ethpandaops.io/xatu/mainnet/databases/default/canonical_execution_logs/1000/", "https://aws-public-blockchain.s3.us-east-2.amazonaws.com/"
NODE = "https://ethereum-rpc.publicnode.com"  # 实盘用。条款许可程序和生产使用，不用密钥


def parts(web, lines, url, names):
    """只取大表里要的几列，切成小段用 lines 并着下，一个行组一个行组地给。没有这个文件，什么都不给。"""
    import tempfile, time
    import pyarrow.parquet as pq
    def pull(a, b):
        for wait in (1, 2, 4, 8, 16, 32, 0):
            try:
                r = web().get(url, headers={"Range": f"bytes={a}-{b}" if a >= 0 else f"bytes={a}"}, timeout=120)
                if r.status_code == 404:
                    return None, 0
                if r.status_code == 206:
                    if a >= 0 and len(r.content) != b - a + 1:
                        raise OSError("只来了半截")
                    return r.content, int(r.headers["Content-Range"].split("/")[1])
                r.raise_for_status()
            except OSError:  # requests 的错都是它的一种
                if not wait:
                    raise
            time.sleep(wait)
        raise TimeoutError(url)
    tail, size = pull(-65536, 0)
    if tail is None:
        return
    foot = int.from_bytes(tail[-8:-4], "little") + 8
    if foot > len(tail):
        tail, _ = pull(-foot, 0)
    file = tempfile.TemporaryFile()  # 只写取来的几段，别处空着；要的列整段都取了，读不到空处
    def lay(at, body):
        file.seek(at)
        file.write(body)
    lay(size - len(tail), tail)
    meta = pq.read_metadata(file)
    for g in range(meta.num_row_groups):
        spans = sorted((min(x for x in (c.data_page_offset, c.dictionary_page_offset) if x), c.total_compressed_size)
                       for c in map(meta.row_group(g).column, range(meta.num_columns)) if c.path_in_schema.split(".")[0] in names)
        cut = [(x, min(x + 524288, a + n) - 1) for a, n in spans for x in range(a, a + n, 524288)]
        for (a, _), piece in zip(cut, lines.map(lambda c: pull(*c)[0], cut)):
            lay(a, piece)
        file.flush()
        file.seek(0)
        yield pq.ParquetFile(file, metadata=meta, pre_buffer=False).read_row_group(g, columns=names)


def swaps(table, topic):
    """一批日志里，这些池子的换币：块、ETH 进池几个（负的是被买走）、WBTC 进池几个、抛的和换进的 USDT、三币池换了多少。另给这批里出现过的块。"""
    import pyarrow as pa, pyarrow.compute as pc
    text = lambda c: pc.utf8_lower((c.dictionary_decode() if pa.types.is_dictionary(c.type) else c).cast(pa.string()))
    who, what = text(table["address"].combine_chunks()), text(topic)
    block = table["block_number"].combine_chunks().cast(pa.int64())
    at = pc.indices_nonzero(pc.fill_null(pc.and_(pc.is_in(who, pa.array(list(POOLS))), pc.is_in(what, pa.array(list(SWAPS)))), False))
    rows = []
    for b, a, t, h in zip(block.take(at).to_pylist(), who.take(at).to_pylist(), what.take(at).to_pylist(), text(table["data"].combine_chunks().take(at)).to_pylist()):
        kind, side, *digit = POOLS[a]
        if SWAPS[t] != kind:
            continue
        if kind == 0 and (not h or len(h) < 2 + 4 * 64):
            raise ValueError("三币池兑换日志的实收量不完整")
        x, y, z, w = (int(h[2 + 64 * k:66 + 64 * k] or "0", 16) for k in range(4))
        if kind == 0:  # x、y 是卖出的币和数量，z、w 是买到的币和数量：0 DAI，1 USDC，2 USDT
            m = y / 10 ** (18, 6, 6)[x]
            rows.append((b, 0., 0., m * (x == 2), w / 10 ** 6 if z == 2 else 0., m))
            continue
        pay = [(x - z) / 10 ** digit[0], (y - w) / 10 ** digit[1]] if kind == 2 else [(v - (1 << 256) * (v >> 255)) / 10 ** d for v, d in zip((x, y), digit)]
        rows.append((b, pay[side - 1] if side else 0., 0. if side else pay[0], 0., 0., 0.))
    return pd.DataFrame(rows, columns=["块", "以太", "比特", "弃", "要", "稳"]), pc.unique(block).to_numpy()


def 取数(hours, coins, get, folder):
    """旧档 对齐-兑.feather 的「要」是付出额，推不出实收量。只从逐笔日志补这一列，旧档不改。
    把新版按原段在空目录取回的「要」连同 date 另存为 对齐-兑-要2.feather。
    补档缺「要」或缺小时，离线只空缺的格，有 get 就按原段重算「要」，免得拼接不同起点的累计量。"""
    if (book := folder / "对齐-兑.feather").exists():
        saved = pd.read_feather(book, columns=["date", *字.replace("要", "")]).set_index("date").reindex(hours.rename("date"))
        received = pd.Series(dtype=float)
        if (fixed := folder / "对齐-兑-要2.feather").exists():
            received = pd.read_feather(fixed).set_index("date").get("要", received)
        if get is not None and not hours.isin(received.index).all():
            received = swap_history(hours, get, only_usdt=True).get("要", received)
        saved["要"] = received
        return dict(saved[list(字)])
    return swap_history(hours, get)


def swap_history(hours, get, only_usdt=False):
    """Xatu 的日志每包 1000 块，CC BY 4.0，要署名；它漏了的天，整天换成 AWS 公共链数据的。
    一小时的数，等这小时过完再过一小时才用。从段头累加再加 1，信号只看两头的差。跨在段边上的包里有段外的块，整包不取，头尾各空几小时。"""
    import concurrent.futures as cf, re, threading
    import requests
    own = threading.local()
    def web():
        if not hasattr(own, "web"):
            own.web = requests.Session()
        return own.web
    def days(what, day):
        page = get(AWS, **{"list-type": 2, "prefix": f"v1.0/eth/{what}/date={day}/"}).decode()
        return [AWS + x for x in re.findall("<Key>([^<]+)</Key>", page)]
    def head(day):
        return pd.concat([t.to_pandas() for url in days("blocks", day) for t in parts(web, lines, url, ["number", "timestamp", "gas_used"])])
    def pack(n):
        got = [swaps(t, t["topic0"].combine_chunks()) for t in parts(web, lines, f"{XATU}{n}.parquet", ["address", "topic0", "block_number", "data"])]
        return pd.concat([x for x, _ in got] or [pd.DataFrame()]), np.concatenate([x for _, x in got] or [[]])
    def whole(day):
        import pyarrow.compute as pc
        got = []
        for url in days("logs", day):
            for t in parts(web, lines, url, ["address", "topics", "block_number", "data"]):
                t = t.filter(pc.greater(pc.list_value_length(t["topics"]), 0))
                got.append(swaps(t, pc.list_element(t["topics"].combine_chunks(), 0))[0])
        return pd.concat(got)
    with cf.ThreadPoolExecutor(16) as pool, cf.ThreadPoolExecutor(40) as lines:
        block = pd.concat(pool.map(head, sorted({f"{t:%Y-%m-%d}" for t in hours}))).drop_duplicates("number").sort_values("number")
        block["时"] = pd.to_datetime(block.timestamp, utc=True).dt.tz_localize(None).dt.floor("h")
        block = block[block.时.isin(hours)]
        low, high = int(block.number.min()), int(block.number.max())
        if len(block) != high - low + 1:
            raise ValueError("区块表缺块")
        packs = [n for n in range(low // 1000 * 1000, high + 1, 1000) if low <= n and n + 999 <= high]
        if not packs:
            if only_usdt:
                return {}  # 没有整包能重算，沿用补档里已有的小时，缺的留空
            raise ValueError("段内没有完整的千块日志包")
        got = list(pool.map(pack, packs))
        # 用了油却一条日志都没有的块，连着四块以上才算漏，零星一块是真的只有普通转账。一天漏满一百块，整天换掉。
        inside = block[block.number.between(packs[0], packs[-1] + 999)]
        bare = (inside.gas_used > 0) & ~inside.number.isin(np.concatenate([x for _, x in got]))
        run = bare.groupby((bare != bare.shift()).cumsum()).transform("sum")
        lost = (bare & (run >= 4)).groupby(inside.时.dt.floor("D")).sum()
        swap = [f"{t:%Y-%m-%d}" for t in lost.index[lost >= 100]]
        rows = pd.concat([x for x, _ in got] + [pd.DataFrame(columns=["块", "以太", "比特", "弃", "要", "稳"])])
        day = pd.Series(block.时.dt.strftime("%Y-%m-%d").values, block.number)
        rows = pd.concat([rows[~rows.块.map(day).isin(swap)], *map(whole, swap)])
    if len(rows) == 0:
        raise ValueError("一笔都没取到")
    rows["时"] = rows.块.astype(int).map(pd.Series(block.时.values, block.number))
    if only_usdt:
        hour = rows[["要"]].astype(float).groupby(rows.时).sum().reindex(hours).fillna(0)
    else:
        hour = swap_sum(rows, hours)
    span = inside.groupby("时").number.agg(["min", "max", "size"]).reindex(hours)
    full = (span["size"] == block.groupby("时").size().reindex(hours)).values | pd.Series(hours.strftime("%Y-%m-%d")).isin(swap).values
    total = 1 + hour.cumsum()
    if hours[0].year == 2020:
        total = total.where(hour.cumsum() > 0)  # 那年五月池子才开，以前空着，不当零
    total[~full] = np.nan
    return dict(total.shift(1))


def swap_ask(web, url, body=None, **more):
    """问一次。没有这个文件给 None；对方说不行，就报要歇几秒，没说就歇一小时。"""
    got = web.get(url, timeout=(10, 20), **more) if body is None else web.post(url, json=body, timeout=(10, 20))
    if got.status_code in (403, 418, 429, 451):
        wait = got.headers.get("Retry-After", "")
        raise PermissionError(int(wait) if wait.isdigit() else 3600)
    if got.status_code == 404:
        return None
    got.raise_for_status()
    return got


def swap_read(web, url, names):
    """归档大表里只取要的几列，一条线慢慢下，五万行五万行地给。整张摊开要几百兆内存，丞相上会挤掉实盘。下多久就歇多久，网留一半给下单。"""
    import tempfile, time
    import pyarrow as pa, pyarrow.parquet as pq
    def pull(a, b):
        for wait in (1, 4, 16, 0):  # 大段常卡在半路，所以切成小段，一段卡了只重问这一段
            start = time.time()
            try:
                got = swap_ask(web, url, headers={"Range": f"bytes={a}-{b}" if a >= 0 else f"bytes={a}"})
                if got is None:
                    raise FileNotFoundError("归档还没出")
                if got.status_code != 206 or a >= 0 and len(got.content) != b - a + 1:
                    raise OSError("只来了半截")
                time.sleep(time.time() - start)
                return got.content, int(got.headers["Content-Range"].split("/")[1])
            except (PermissionError, FileNotFoundError):
                raise
            except OSError:  # requests 的错都是它的一种
                if not wait:
                    raise
                time.sleep(wait)
    tail, size = pull(-65536, "")
    if (foot := int.from_bytes(tail[-8:-4], "little") + 8) > len(tail):
        tail, _ = pull(-foot, "")
    with tempfile.TemporaryFile() as file:  # 只写取来的几段，别处空着
        file.seek(size - len(tail))
        file.write(tail)
        meta = pq.read_metadata(file)
        for g in range(meta.num_row_groups):
            for c in map(meta.row_group(g).column, range(meta.num_columns)):
                if c.path_in_schema.split(".")[0] in names:
                    a = min(x for x in (c.data_page_offset, c.dictionary_page_offset) if x)
                    file.seek(a)
                    for x in range(a, a + c.total_compressed_size, 1 << 19):
                        file.write(pull(x, min(x + (1 << 19), a + c.total_compressed_size) - 1)[0])
            file.flush()
            file.seek(0)
            for part in pq.ParquetFile(file, metadata=meta, pre_buffer=False, buffer_size=1 << 20).iter_batches(50000, [g], names):
                yield pa.Table.from_batches([part])


def swap_sum(rows, hours):
    """逐笔加成每小时，和「取数」同一个算法。"""
    eth, size = rows.以太, rows.以太.abs()
    each = {"买": size * (eth < 0), "卖": size * (eth > 0), "吞": size * ((eth < 0) & (size >= 100)), "吐": size * ((eth > 0) & (size >= 100)), "抢": eth < 0, "逃": eth > 0,
            "散": (eth < 0) & (size < 1), "抛": (eth > 0) & (size < 1), "收": rows.比特.abs() * (rows.比特 < 0), "放": rows.比特.abs() * (rows.比特 > 0), "弃": rows.弃, "要": rows.要, "稳": rows.稳}
    return pd.DataFrame(each).astype(float).groupby(rows.时).sum().reindex(hours).fillna(0)


def swap_day(web, day, packs):
    """从归档取一整天，算法和「取数」一样，漏了的天也一样换成另一家。packs 留着下好的包，断了接着下。"""
    import re
    import pyarrow.compute as pc
    def days(what):
        page = swap_ask(web, AWS, params={"list-type": 2, "prefix": f"v1.0/eth/{what}/date={day:%Y-%m-%d}/"}).text
        if not (found := re.findall("<Key>([^<]+)</Key>", page)):
            raise FileNotFoundError("归档还没出")
        return [AWS + x for x in found]
    block = pd.concat([t.to_pandas() for url in days("blocks") for t in swap_read(web, url, ["number", "timestamp", "gas_used"])]).drop_duplicates("number").sort_values("number")
    at = pd.to_datetime(block.timestamp, utc=True).dt.tz_localize(None)
    block["时"], (low, high) = at.dt.floor("h"), (int(block.number.min()), int(block.number.max()))
    if len(block) != high - low + 1 or at.min() - day > pd.Timedelta("10min") or day + pd.Timedelta("1D") - at.max() > pd.Timedelta("10min"):
        raise ValueError("区块表缺块")
    need = range(low // 1000 * 1000, high + 1, 1000)
    for n in need:
        if n not in packs:
            got = [swaps(t, t["topic0"].combine_chunks()) for t in swap_read(web, f"{XATU}{n}.parquet", ["address", "topic0", "block_number", "data"])]
            packs[n] = pd.concat([x for x, _ in got] or [pd.DataFrame()]), np.concatenate([x for _, x in got] or [[]])
    rows = pd.concat([packs[n][0] for n in need])
    bare = (block.gas_used > 0) & ~block.number.isin(np.concatenate([packs[n][1] for n in need]))
    run = bare.groupby((bare != bare.shift()).cumsum()).transform("sum")
    if (bare & (run >= 4)).sum() >= 100:
        rows = []
        for url in days("logs"):
            for t in swap_read(web, url, ["address", "topics", "block_number", "data"]):
                t = t.filter(pc.greater(pc.list_value_length(t["topics"]), 0))
                rows.append(swaps(t, pc.list_element(t["topics"].combine_chunks(), 0))[0])
        rows = pd.concat(rows)
    if len(rows) == 0:
        raise ValueError("一笔都没取到")
    rows = rows[rows.块.between(low, high)]
    rows["时"] = rows.块.astype(int).map(pd.Series(block.时.values, block.number))
    for n in [n for n in packs if n + 999 <= high]:
        del packs[n]
    return swap_sum(rows, pd.date_range(day, periods=24, freq="h")).assign(末=block.groupby("时").number.max())


def swap_node(web, since, hour, top):
    """从公开节点取 since 这块往后七百块，给出从 hour 起收完了的几小时。只问最终确认了的块。同样的话问两遍，两遍不一样、块没到、十分钟没有一笔，都当没取到。"""
    import pyarrow as pa
    till, pools = min(since + 699, top), list(POOLS)  # 节点一次最多给查十个地址
    body = [dict(jsonrpc="2.0", id=i, method="eth_getLogs", params=[dict(address=a, fromBlock=hex(since), toBlock=hex(till), topics=[list(SWAPS)])]) for i, a in enumerate((pools[:10], pools[10:]))]
    def ask():
        got = sorted(swap_ask(web, NODE, body + [dict(jsonrpc="2.0", id=2, method="eth_getBlockByNumber", params=[hex(till), False])]).json(), key=lambda x: x["id"])
        return got[0]["result"] + got[1]["result"], got[2]["result"]["hash"], int(got[2]["result"]["timestamp"], 16)
    logs, _, end = once = ask()
    if once != ask():
        raise ValueError("节点两遍答得不一样")
    number = [int(x["blockNumber"], 16) for x in logs]
    if max(np.diff(np.unique([since, *number, till])), default=0) > 50:
        raise ValueError("节点断块")
    rows, _ = swaps(pa.table({"address": [x["address"] for x in logs], "block_number": number, "data": [x["data"] for x in logs]}), pa.array([x["topics"][0] for x in logs]))
    rows["时"] = pd.to_datetime(rows.块.map({n: int(x["blockTimestamp"], 16) for n, x in zip(number, logs)}), unit="s").dt.floor("h")
    done = pd.date_range(hour, pd.Timestamp(end, unit="s").floor("h"), freq="h", inclusive="left")
    return swap_sum(rows, done).assign(末=rows.groupby("时").块.max().reindex(done))  # 一小时都没收完时是空表，不对齐就会把没收完的那小时带进来


def swap_old(book):
    """旧小时账只有整段都没买过 USDT 才知道实收为零。否则从新小时起累计，别把旧付出额算进去。"""
    return book if "要" in book and book.要.eq(0).all() else book.assign(要=np.nan)


def swap_tend(kept):
    """后台那条线：把 kept["从"] 到 kept["到"] 每小时的数补齐就收工。先看公开节点够不够得着，够不着的整天从归档取。没人再问，三小时后自己停。"""
    import os, time
    import requests
    web, packs, path, hour = requests.Session(), {}, kept.get("存"), pd.Timedelta("1h")
    if path:
        path = f"{path}.v2"
    if "账" not in kept:
        try:
            if path and not os.path.exists(path):
                kept["账"] = swap_old(pd.read_feather(kept["存"]).set_index("date"))
            else:
                kept["账"] = pd.read_feather(path).set_index("date")
        except Exception:  # 头一回，或者存坏了，从头补
            kept["账"] = pd.DataFrame(columns=[*字, "末"], index=pd.DatetimeIndex([], name="date"), dtype=float)
    while time.time() < kept["到"].timestamp() + 3 * 3600:
        book = kept["账"]
        lack = pd.date_range(kept["从"], kept["到"], freq="h").difference(book.index)
        if not len(lack):
            return
        wait = lack[0].timestamp() + 3600 + 960 - time.time()  # 过完一小时，最快也要十几分钟才最终确认
        if wait <= 0:
            try:
                top, before = int(swap_ask(web, NODE, dict(jsonrpc="2.0", id=1, method="eth_getBlockByNumber", params=["finalized", False])).json()["result"]["number"], 16), lack[0] - hour
                near = before in book.index and top - book.末[before] <= 9500  # 再往回，节点要密钥
                new = swap_node(web, int(book.末[before]), lack[0], top) if near else swap_day(web, lack[0].floor("D"), packs)
                book = pd.concat([book[~book.index.isin(new.index)], new]).sort_index().rename_axis("date")
                kept["账"], kept["错"] = book[book.index >= kept["从"]], "在补"
                wait = 0 if len(new) else 60
                if path and len(new):
                    kept["账"].reset_index().to_feather(f"{path}.new")
                    os.replace(f"{path}.new", path)
            except PermissionError as e:
                wait, kept["错"] = e.args[0], f"对方不让问，歇 {e.args[0]} 秒"
            except Exception as e:  # 出什么错都只是没有数，歇一分钟再来
                wait, kept["错"] = 60, f"{type(e).__name__} {e}"
        time.sleep(min(wait, 3600))


def 实盘(hours, coins, get, kept):
    """只读后台补好的数，自己不等网，不拖住下单和止损。差一小时都算没有，报错，外面就不开仓。
    hours 给多长就补多长，头一根总是空的。送检的三道都看 24，要最近 802 根。头一回从归档补，一天约一百兆；以后每小时的数过完约二十分钟就取好，等下一根用。
    kept["存"] 仍给原路径，旧账只读，新账另存到原路径加 .v2，重启优先读新账。不给就只留在内存。"""
    import threading
    if kept.get("要版本") != 2:
        if "账" in kept:
            kept["账"] = swap_old(kept["账"])
        kept["要版本"] = 2
    kept["从"], kept["到"] = hours[0], hours[-1]
    if not kept.get("线") or not kept["线"].is_alive():
        kept["线"] = threading.Thread(target=swap_tend, args=(kept,), daemon=True)
        kept["线"].start()
    book = kept.get("账")
    lack = len(hours) - 1 if book is None else len(hours[:-1].difference(book.index))
    if lack:
        raise LookupError(f"还差 {lack} 小时，{kept.get('错', '在补')}")
    hourly = book.loc[hours[:-1], list(字)]
    gaps = hourly.index[hourly.要.isna()]
    if len(gaps):  # 旧账前后都补过时，实收量只能从最后一个缺口之后累计
        hourly.loc[:gaps[-1], "要"] = np.nan
    return dict((1 + hourly.cumsum()).reindex(hours).shift(1))


def swap_legs(n):
    """回看换成一近一远两段小时数，近的约一半再加一天，都凑成整天；远的是四倍，最长六周，再长实盘启动那一截不够。"""
    near = 24 * (n // 48 + 1)
    return near, min(4 * near, 1008)


def swap_got(x, n):
    """累加的数，近 n 小时平均每小时几笔。段头不够 n 小时，满三天就先用有的。"""
    age = pd.Series(np.arange(len(x)), x.index).where(x.notna())
    back = (age - age.min()).clip(upper=n)
    start = x.shift(n).mask(back < n, x.dropna().iloc[:1].sum())  # 只在段头缩窗，段内缺起点就留空
    return ((x - start) / back).where(back >= min(n, 72))


def swap_fast(x, n):
    """每小时几笔，近的一段比远的一段，取对数。上下各垫远段的两成，没有事的时候不会除零。"""
    near, far = swap_legs(n)
    base = swap_got(x, far)
    return np.log((swap_got(x, near) + .2 * base + .02) / (1.2 * base + .02))


def swap_part(a, b, n):
    """a 是 b 的几成，近的一段比远的一段，取对数。远段的两成垫在上下，笔数少的时候不乱跳。"""
    near, far = swap_legs(n)
    x, y = swap_got(a, near), swap_got(b, near)
    if a.first_valid_index() == b.first_valid_index():
        u, v = swap_got(a, far), swap_got(b, far)
    else:  # 旧账迁移后「弃」比「弃 + 要」更早有数，等两边都有完整远窗再比较
        u, v = a.diff(far) / far, b.diff(far) / far
    return np.log((x + .2 * u + .02) / (y + .2 * v + .02)) - np.log((u + .02) / (v + .02))


def swap_side(a, b, n):
    """两头比，a 那头占几成，近的一段比远的一段，取对数。"""
    a, b = single(a), single(b)
    return swap_part(a, a + b, n)


def swap_diff(x, n):
    """近的一段均值减远的一段均值。"""
    near, far = swap_legs(n)
    return x.rolling(near, min_periods=24).mean() - x.rolling(far, min_periods=72).mean()


def swap_peak(x, wide, span):
    """每 wide 小时的数，span 小时里最多那次是平均的几倍，取对数。"""
    d = x.diff(wide)
    return np.log((d.rolling(span, min_periods=48).max() + 1) / (d.rolling(span, min_periods=48).mean() + 1))


def swap_even(x):
    """按自己近四周的幅度归一，封在正负三之内，两样东西才好相加相乘。"""
    return (x / (x ** 2).rolling(672, min_periods=48).mean() ** .5).clip(-3, 3)


def swap_tide(p, n):
    """全场近 n 小时涨跌，按自己近四周的波动归一，封在正负三之内。"""
    return (p.m.rolling(n, min_periods=24).sum() / p.m.rolling(672, min_periods=48).std() / n ** .5).clip(-3, 3)


def swap_both(a, b):
    """两样同方向就是两样的和，方向相反就压到接近零，越对着干压得越狠。"""
    return (a + b) * ((a + b).abs() / (a.abs() + b.abs() + 1e-9)) ** 3


def swap_twin(p, n):
    """每个币一天的涨跌，和链上当天净买多少同进退到什么程度，减掉全池平均，再乘链上现在是净买还是净卖。每个币不一样。"""
    flow = np.log((single(p.买).diff(24) + 20) / (single(p.卖).diff(24) + 20))
    near = p.r.rolling(24, min_periods=24).sum().rolling(max(n, 168), min_periods=96).corr(flow)
    return near.sub(near.where(p.pool).mean(axis=1), axis=0).mul(swap_even(swap_side(p.买, p.卖, n)), axis=0)


SIG = {
    "链上净买": ("通用", 0, lambda p, n: flat(p, swap_side(p.买, p.卖, n))),  # 要 链上兑换。链上拿稳定币买 ETH 的占几成，比前几周多多少。这里的人自己拿着币，不用交易所，买卖都是真换，不带杠杆
    "大单往哪边": ("慢涨阴跌", 0, lambda p, n: flat(p, swap_side(p.吞, p.吐, n))),  # 要 链上兑换。一笔满 100 个 ETH 的，买的占几成。这么大的单在链上滑点贵，肯出手是急着要或急着走
    "小单往哪边": ("暴涨中", 0, lambda p, n: flat(p, swap_side(p.散, p.抛, n))),  # 要 链上兑换。不到 1 个 ETH 的，买的占几成，按笔数。小散一起往里买，多在行情后半段
    "大小打架": ("换挡", 0, lambda p, n: flat(p, swap_even(swap_side(p.吞, p.吐, n)) - swap_even(swap_side(p.散, p.抛, n)))),  # 要 链上兑换。大单买得多少，减小单买得多少。大的在收、小的在卖，和反过来，是两种转折
    "大单变多": ("插针", 0, lambda p, n: flat(p, swap_part(single(p.吞) + single(p.吐), single(p.买) + single(p.卖), n))),  # 要 链上兑换。换掉的 ETH 里，大单占几成，不管买卖。大单扎堆多在急转前后
    "链上换币忙": ("通用", 0, lambda p, n: flat(p, swap_fast(single(p.抢) + single(p.逃), n))),  # 要 链上兑换。链上换 ETH 的笔数，比前几周多了多少，不看往哪边
    "买盘拐弯": ("换挡", 0, lambda p, n: flat(p, (lambda x: x - x.shift(swap_legs(n)[0]))(swap_side(p.买, p.卖, n)))),  # 要 链上兑换。链上净买的拐弯。从越卖越凶变成卖不动了的那个拐点，比已经变成净买更早
    "跌了有人接": ("暴跌", 0, lambda p, n: flat(p, swap_both(-swap_tide(p, swap_legs(n)[0]), swap_even(swap_side(p.买, p.卖, n))))),  # 要 链上兑换。币价跌、链上反而净买，或币价涨、链上反而净卖，才算。有人拿真钱在接，或在往外发
    "没动先买": ("暴涨前", 0, lambda p, n: flat(p, swap_even(swap_side(p.买, p.卖, n)) * (1 - swap_tide(p, swap_legs(n)[0]).abs()).clip(lower=0))),  # 要 链上兑换。链上净买的时候价还没怎么动才算，越没动算得越重。买的人先到，价还没跟
    "以太换比特": ("轮动", 0, lambda p, n: flat(p, swap_side(p.收, p.放, n))),  # 要 链上兑换。拿 ETH 换 WBTC 的占几成。往比特币躲是怕了，反过来是敢冒险，钱往外圈的币走
    "比特那头忙": ("轮动", 0, lambda p, n: flat(p, swap_part(single(p.收) + single(p.放), single(p.买) + single(p.卖), n))),  # 要 链上兑换。ETH 和 WBTC 互换的，比 ETH 和稳定币互换的多多少。币圈里头换来换去多，是在挑币，不是在进出
    "泰达被抛": ("暴跌", 0, lambda p, n: flat(p, swap_side(p.弃, p.要, n))),  # 要 链上兑换。三币池里抛 USDT 的占几成。大家抢着把 USDT 换成别的美元，是怕出事，常在崩的时候；抛完了就缓过来
    "美元抢换": ("插针", 0, lambda p, n: flat(p, swap_fast(single(p.稳), n))),  # 要 链上兑换。三币池换掉多少，比前几周多多少。平时没人动它，一下子忙起来是有人急着换美元
    "扎堆卖": ("暴跌", 0, lambda p, n: flat(p, swap_diff(swap_peak(single(p.卖), 6, 168), n))),  # 要 链上兑换。一周里卖 ETH 最挤的六小时是平均的几倍。挤在一阵是被逼着卖，卖完就没了；天天差不多是慢慢出
    "美国白天买": ("慢涨阴跌", 0, lambda p, n: flat(p, swap_diff((lambda d: (d.where((p.hour >= 15) & (p.hour < 23), 0).where(d.notna()).rolling(24, min_periods=24).sum() + 2) / (d.rolling(24, min_periods=24).sum() + 6))(single(p.买).diff()), n))),  # 要 链上兑换。买走的 ETH 几成落在美国白天。数据晚一小时，钟点跟着挪了一格。占得多是美国的钱在进
    "跟链上买盘走的币": ("轮动", 0, lambda p, n: swap_twin(p, n)),  # 要 链上兑换。哪些币平时和链上净买同进退，链上正在净买就偏向它们，正在净卖就反过来；每个币不一样，能排名
}
