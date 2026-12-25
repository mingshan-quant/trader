"""原生缺口：Freqtrade 和交易所存档都没有强平流和本机收到的时刻。Mac 上常驻，断线就退出，由 launchd 拉起。"""
import asyncio, json, sys, time
from pathlib import Path
from decimal import Decimal

ROOT = Path.home() / "Documents/ChatGPT/明山数据"
STREAM = "wss://fstream.binance.com"
BYBIT = "wss://stream.bybit.com/v5/public/linear"
LIST = "https://api.bybit.com/v5/market/instruments-info"
FULL = 18000  # Bybit 一条连接的订阅最多 21,000 字符，留一截给新上的币
OKX = "wss://ws.okx.com/ws/v5/public"
FACE = "https://www.okx.com/api/v5/public/instruments"

def get(url, **query):
    import requests
    answer = requests.get(url, params=query, timeout=15)
    answer.raise_for_status()
    return answer.json()

def topics():
    cursor, names = "", set()
    while True:
        data = get(LIST, category="linear", limit=1000, cursor=cursor)["result"]
        names.update("allLiquidation." + x["symbol"] for x in data["list"]
                     if x["status"] == "Trading" and x["contractType"] == "LinearPerpetual" and x["settleCoin"] == "USDT")
        cursor = data.get("nextPageCursor")
        if not cursor:
            if not names:
                raise ValueError("没有合约")
            return sorted(names)

def faces():
    # OKX 的数量是张数。取每个 USDT 永续一张等于几个币，换成名义金额。
    found = {x["instId"]: Decimal(x["ctVal"]) * Decimal(x["ctMult"]) for x in get(FACE, instType="SWAP")["data"]
             if x["ctType"] == "linear" and x["settleCcy"] == "USDT"}
    if not found:
        raise ValueError("没有合约")
    return found

def put(source, now, *cells):
    path = ROOT / source / time.strftime("%F.csv", time.gmtime(now))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as out:
        out.write(",".join(map(str, (f"{now:.3f}", *cells))) + "\n")

def rows(m, size=None):
    # 成交时刻、币、哪边被平、名义金额、价格。币安卖出是多头被平，Bybit 写的是持仓方向，Buy 才是多头被平，价格是破产价。
    # OKX 写的是平仓方向，sell 是多头被平，价格是破产价。新币的面值还没取到，金额空着，一分钟内补上。
    # 币安这条流混着币本位和交割合约，代码都带下划线，数量是张数，不收。
    if m.get("stream") == "!forceOrder@arr" and "_" not in (o := m["data"]["o"])["s"]:
        yield o["T"] / 1000, o["s"], "多" if o["S"] == "SELL" else "空", Decimal(o["ap"]) * Decimal(o["z"]), o["ap"]
    elif m.get("topic", "").startswith("allLiquidation."):
        for o in m["data"]:
            yield o["T"] / 1000, o["s"], "多" if o["S"] == "Buy" else "空", Decimal(o["v"]) * Decimal(o["p"]), o["p"]
    elif m.get("arg", {}).get("channel") == "liquidation-orders" and m.get("data"):
        for x in m["data"]:
            for o in x["details"] if x["instId"].endswith("-USDT-SWAP") else []:
                face = (size or {}).get(x["instId"])
                yield (int(o["ts"]) / 1000, x["instId"], "多" if o["side"] == "sell" else "空",
                       "" if face is None else Decimal(o["sz"]) * face * Decimal(o["bkPx"]), o["bkPx"])

def subscriptions(known, names):
    fresh = sorted(set(names) - known)
    for i in range(0, len(fresh), 300):
        key, batch = str(len(known)), fresh[i:i + 300]
        known.update(batch)
        yield dict(op="subscribe", req_id=key, args=batch)

def split(names):
    # 排好序往一条连接里装，装满再开下一条。只有最后一条有空，新上的币都归它。
    groups = [[]]
    for name in names:
        if len(json.dumps([*groups[-1], name])) > FULL:
            groups.append([])
        groups[-1].append(name)
    return groups

async def collect(source):
    look, url = dict(bybit=(topics, BYBIT), okx=(faces, OKX)).get(
        source, (None, STREAM + "/market/stream?streams=!forceOrder@arr/btcusdt@markPrice"))
    names = look() if look else []
    groups = split(names) if source == "bybit" else [names]
    # 一条断了，整个进程退出，由 launchd 重起。beats 是每条最近一次有回音的时刻，「在」要每条都有才写。
    beats, alive = [float("-inf")] * len(groups), [0]
    async with asyncio.TaskGroup() as group:
        for i, part in enumerate(groups):
            group.create_task(listen(source, url, part, look if i == len(groups) - 1 else None, set(names) - set(part) if source == "bybit" else set(), i, beats, alive))

async def listen(source, url, names, look, others, i, beats, alive):
    from websockets.asyncio.client import connect
    async with connect(url, ping_interval=20, ping_timeout=20, close_timeout=3) as ws:
        waiting, known = set(), set(others)
        incoming, poll = names if source == "bybit" else None, None
        if source == "okx":
            waiting.add("liquidation-orders")
            await ws.send('{"op":"subscribe","args":[{"channel":"liquidation-orders","instType":"SWAP"}]}')
        beat = ping = refresh = time.monotonic()
        while True:
            now = time.monotonic()
            if now - beat > 45:
                raise TimeoutError("心跳或订阅未确认")
            # 列表请求不阻塞收包，刷新失败保留原订阅，下轮再取。
            if poll and poll.done():
                fresh, poll = ([] if poll.exception() else poll.result()), None
                if source == "okx":
                    names |= dict(fresh)
                else:
                    incoming = fresh
            if incoming:
                if len(json.dumps(sorted({*known, *incoming} - others))) > FULL:
                    raise RuntimeError("最后一条连接装不下新上的币，重起会多开一条")
                for request in subscriptions(known, incoming):
                    waiting.add(request["req_id"])
                    await ws.send(json.dumps(request))
                incoming = None
            if look and not poll and now - refresh >= 60:
                poll = asyncio.create_task(asyncio.to_thread(look))
                refresh = now
            if names and now - ping >= 20:
                await ws.send("ping" if source == "okx" else '{"op":"ping"}')
                ping = now
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=5)
            except asyncio.TimeoutError:
                continue
            ts = time.time()
            m = dict(ret_msg="pong") if raw == "pong" else json.loads(raw)
            if m.get("event") == "error" or m.get("op") == "subscribe" and not m.get("success"):
                raise RuntimeError("订阅被拒")
            if m.get("op") == "subscribe" or m.get("event") == "subscribe":
                waiting.discard(m.get("req_id") or m["arg"]["channel"])
            if not waiting and (m.get("ret_msg") == "pong" or m.get("stream") == "btcusdt@markPrice"):
                beat = beats[i] = now
                if ts - alive[0] >= 25 and now - min(beats) < 25:
                    put(source, ts, "在")
                    alive[0] = ts
            for row in rows(m, names):
                put(source, ts, *row)

if __name__ == "__main__":
    asyncio.run(collect(sys.argv[1]))
