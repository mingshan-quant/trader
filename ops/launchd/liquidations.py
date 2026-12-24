"""原生缺口：Freqtrade 和交易所存档都没有强平流、买一卖一和本机收到的时刻。Mac 上常驻，断线就退出，由 launchd 拉起。"""
import asyncio, json, sys, time
from pathlib import Path
from decimal import Decimal

ROOT = Path.home() / "Documents/ChatGPT/明山数据"
STREAM = "wss://fstream.binance.com"
REST = "https://fapi.binance.com/fapi/v1/ticker/24hr"
BYBIT = "wss://stream.bybit.com/v5/public/linear"
LIST = "https://api.bybit.com/v5/market/instruments-info"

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

def put(source, now, *cells):
    path = ROOT / source / time.strftime("%F.csv", time.gmtime(now))
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as out:
        out.write(",".join(map(str, (f"{now:.3f}", *cells))) + "\n")

def rows(m):
    # 成交时刻、币、哪边被平、名义金额、价格。币安卖出是多头被平，Bybit 写的是持仓方向，Buy 才是多头被平，价格是破产价。
    # 币安这条流混着币本位和交割合约，代码都带下划线，数量是张数，不收。
    if m.get("stream") == "!forceOrder@arr" and "_" not in (o := m["data"]["o"])["s"]:
        yield o["T"] / 1000, o["s"], "多" if o["S"] == "SELL" else "空", Decimal(o["ap"]) * Decimal(o["z"]), o["ap"]
    elif m.get("topic", "").startswith("allLiquidation."):
        for o in m["data"]:
            yield o["T"] / 1000, o["s"], "多" if o["S"] == "Buy" else "空", Decimal(o["v"]) * Decimal(o["p"]), o["p"]

def subscriptions(known, names):
    fresh = sorted(set(names) - known)
    for i in range(0, len(fresh), 300):
        key, batch = str(len(known)), fresh[i:i + 300]
        known.update(batch)
        yield dict(op="subscribe", req_id=key, args=batch)

async def collect(source):
    from websockets.asyncio.client import connect
    names = topics() if source == "bybit" else []
    url = BYBIT if names else STREAM + "/market/stream?streams=!forceOrder@arr/btcusdt@markPrice"
    async with connect(url, ping_interval=20, ping_timeout=20, close_timeout=3) as ws:
        waiting, known = set(), set()
        incoming, poll = names, None
        beat = ping = refresh = time.monotonic()
        alive = 0
        while True:
            now = time.monotonic()
            if now - beat > 45:
                raise TimeoutError("心跳或订阅未确认")
            # 列表请求不阻塞收包，刷新失败保留原订阅，下轮再取。
            if poll and poll.done():
                incoming, poll = ([] if poll.exception() else poll.result()), None
            if incoming:
                for request in subscriptions(known, incoming):
                    waiting.add(request["req_id"])
                    await ws.send(json.dumps(request))
                incoming = None
            if names and not poll and now - refresh >= 60:
                poll = asyncio.create_task(asyncio.to_thread(topics))
                refresh = now
            if names and now - ping >= 20:
                await ws.send('{"op":"ping"}')
                ping = now
            try:
                m = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
            except asyncio.TimeoutError:
                continue
            ts = time.time()
            if m.get("op") == "subscribe":
                if not m.get("success"):
                    raise RuntimeError("订阅被拒")
                waiting.discard(m["req_id"])
            if not waiting and (m.get("ret_msg") == "pong" or m.get("stream") == "btcusdt@markPrice"):
                beat = now
                if ts - alive >= 25:
                    put(source, ts, "在")
                    alive = ts
            for row in rows(m):
                put(source, ts, *row)

async def book(minutes=10, top=20):
    # 只在整点前十秒连上，录到整点后十分钟：进出场的单都在这一段发。每秒留最后一条买一卖一。
    from websockets.asyncio.client import connect
    while True:
        await asyncio.sleep(max(0, 3590 - time.time() % 3600))
        end = (time.time() // 3600 + 1) * 3600 + minutes * 60
        coins = sorted((x for x in get(REST) if x["symbol"].endswith("USDT")), key=lambda x: -float(x["quoteVolume"]))[:top]
        last, second = {}, 0
        async with connect(STREAM + "/public/stream?streams=" + "/".join(x["symbol"].lower() + "@bookTicker" for x in coins), close_timeout=3) as ws:
            while (now := time.time()) < end:
                d = json.loads(await asyncio.wait_for(ws.recv(), timeout=45))["data"]
                if int(now) != second:
                    for row in last.values():
                        put("盘口", now, *row)
                    last, second = {}, int(now)
                last[d["s"]] = d["T"] / 1000, d["s"], d["b"], d["B"], d["a"], d["A"]

if __name__ == "__main__":
    asyncio.run(book() if sys.argv[1] == "盘口" else collect(sys.argv[1]))
