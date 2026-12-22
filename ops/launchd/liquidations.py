"""原生缺口：交易所归档不含本机接收时刻。Mac 公共强平流。按本机收到消息的 UTC 日追加，连接退出交给 launchd。"""
import asyncio, fcntl, json, os, sys, time
from pathlib import Path

def topics():
    import requests
    cursor, names = "", set()
    while True:
        r = requests.get("https://api.bybit.com/v5/market/instruments-info",
                         params=dict(category="linear", limit=1000, cursor=cursor), timeout=15)
        r.raise_for_status()
        data = r.json()
        if data["retCode"]:
            raise RuntimeError(data["retCode"])
        names.update("allLiquidation." + x["symbol"] for x in data["result"]["list"]
                     if x["status"] == "Trading" and x["contractType"] == "LinearPerpetual" and x["settleCoin"] == "USDT")
        cursor = data["result"].get("nextPageCursor")
        if not cursor:
            if not names:
                raise ValueError("没有合约")
            return sorted(names)

def append(folder, ts, message):
    path = folder / time.strftime("%F.jsonl", time.gmtime(ts))
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with path.open("a", encoding="utf-8") as out:
            out.write(json.dumps([ts, message], separators=(",", ":")) + "\n")
    finally:
        os.close(fd)

async def collect(source):
    from websockets.asyncio.client import connect
    folder = Path.home() / "Documents/ChatGPT/明山数据" / source
    folder.mkdir(parents=True, exist_ok=True)
    by = source == "bybit"
    names = topics() if by else []
    url = ("wss://stream.bybit.com/v5/public/linear" if by else
           "wss://fstream.binance.com/market/stream?streams=!forceOrder@arr/btcusdt@markPrice")
    async with connect(url, ping_interval=20, ping_timeout=20, close_timeout=3) as ws:
        waiting = {str(i) for i in range(0, len(names), 300)}
        for i in range(0, len(names), 300):
            await ws.send(json.dumps(dict(op="subscribe", req_id=str(i), args=names[i:i+300])))
        start = beat = ping = time.monotonic()
        while True:
            now = time.monotonic()
            if now - beat > 45 or (waiting and now - start > 45):
                raise TimeoutError("心跳或订阅未确认")
            if by and now - ping >= 20:
                await ws.send('{"op":"ping"}')
                ping = now
            try:
                row = json.loads(await asyncio.wait_for(ws.recv(), timeout=5))
            except asyncio.TimeoutError:
                continue
            ts = time.time()
            row.pop("conn_id", None)
            if row.get("op") == "subscribe":
                if not row.get("success"):
                    raise RuntimeError("订阅被拒")
                waiting.remove(row["req_id"])
                row["subscribed"] = len(names) if not waiting else None
            if row.get("ret_msg") == "pong" or row.get("stream") == "btcusdt@markPrice":
                beat = time.monotonic()
            append(folder, ts, row)

if __name__ == "__main__":
    asyncio.run(collect(sys.argv[1]))
