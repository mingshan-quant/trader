"""原生缺口：全账户单位净值永久锁及撤平读回。导出线程只读交易记录，不发委托。"""
import argparse, fcntl, json, os, time
from threading import Thread
from fractions import Fraction as F
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .nav import sample, snapshot, replace_file as put, encode

def venue(ex):
    orders = ex.fapiPrivateGetOpenOrders()
    stops = ex.fapiPrivateGetOpenAlgoOrders()
    positions = ex.fapiPrivateV3GetPositionRisk()
    if not all(isinstance(v, list) for v in (orders, stops, positions)):
        raise ValueError
    amounts = {p["symbol"]: F(p["positionAmt"]) for p in positions if F(p["positionAmt"])}
    return orders, stops, amounts

def protects(order, symbol, amount):
    return (order.get("symbol") == symbol and order.get("algoStatus") == "NEW"
            and order.get("orderType") == "STOP_MARKET" and order.get("workingType") == "MARK_PRICE"
            and order.get("side") == ("SELL" if amount > 0 else "BUY")
            and F(order["triggerPrice"]) > 0 and (order.get("closePosition") is True
            or order.get("reduceOnly") is True and F(order["quantity"]) >= abs(amount)))

def exit_each(client, trades):
    for trade in trades:
        try:
            client.forceexit(str(trade["trade_id"]), ordertype="market")
        except Exception:
            continue  # 原生 forceexit all 遇一笔异常会中断后面的合约

def symbol(trade):
    return trade["pair"].split(":")[0].replace("/", "")

class Guard:
    interval = 6

    def __init__(self, directory, exchange, client):
        self.root, self.ex, self.ft = Path(directory), exchange, client
        self.journal, self.tip = self.root / "journal.ndjson", self.root / ".tip"
        self.halted, self.reported, self.last = False, set(), None

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.writer = (self.root / ".writer").open("a+b")
        try:
            fcntl.flock(self.writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.writer.truncate(0)
            (self.root / "events").mkdir(exist_ok=True)
            return self
        except BaseException:
            self.writer.close()
            raise

    def __exit__(self, *args):
        self.writer.close()

    def event(self, kind, reason):
        if kind in self.reported: return
        uid = uuid4().hex
        data = encode(dict(id=uid, ts=int(time.time()), kind=kind, reason=reason,
                           side="", quantity="", symbol=""))
        if kind in ("halt", "continuity"):
            marker = self.root / kind
            if marker.exists():
                self.reported.add(kind)
                return
            put(marker, data)
        put(self.root / "events" / (uid + ".json"), data)
        self.reported.add(kind)

    def restore(self):
        try:
            _, state, digest, prev = snapshot(self.journal)
            self.halted |= state["nav"]["locked"]
            if self.tip.read_text() not in (digest, prev or None) or self.last not in (None, digest):
                raise ValueError
            return state["nav"], state["sequence"], digest
        except Exception:
            self.event("continuity", "净值记录无法证明连续，请明山处理")
            raise

    def update(self, init):
        if init:
            if self.journal.exists() or self.tip.exists() or any((self.root / "events").iterdir()):
                raise ValueError
            old, seq, digest = None, 0, ""
        else:
            old, seq, digest = self.restore()
        if self.halted or (self.root / "continuity").exists():
            return False
        nav = sample(self.ex, old)
        self.halted |= nav["locked"]
        if self.halted:
            self.event("halt", "单位净值回撤达到触发线，全停")
        row = dict(state=dict(sequence=seq + 1, nav=nav), ts=int(time.time()), prev=digest)
        self.last = row["digest"] = sha256(encode(row)).hexdigest()
        put(self.journal, encode(row) + b"\n")
        put(self.tip, self.last.encode())
        self.until = nav["at"] + self.interval * 2
        return nav["at"] <= time.time() <= self.until and nav["sure"]

    def clear(self):
        try: self.ft.stopbuy()
        except Exception: pass
        exit_each(self.ft, self.ft.status())
        return (venue(self.ex) == ([], [], {}) and self.ft.show_config()["state"] == "paused"
                and self.ft.status() == [])

    def covered(self):
        orders, stops, amounts = venue(self.ex)
        trades = self.ft.status()
        if not isinstance(trades, list): return False
        missing = {s for s, q in amounts.items() if not any(protects(o, s, q) for o in stops)}
        local = {symbol(t): F(str(t["amount"])) * (-1 if t["is_short"] else 1) for t in trades}
        active = {(symbol(t), o["order_id"]) for t in trades for o in t["orders"] if o["is_open"]}
        remote = {(o["symbol"], str(o["orderId"])) for o in orders} | {(o["symbol"], str(o["algoId"])) for o in stops}
        if amounts.keys() - local.keys() or remote - active:
            self.event("unresolved", "交易所持仓或委托未能由交易库接管，请核实")
            return False
        return (not orders and not missing and len(stops) == len(amounts) == len(trades)
                and active == remote
                and local == amounts and self.ft.show_config()["state"] == "running")

    def step(self, init=False):
        try:
            self.halted |= (self.root / "halt").exists()
            gate = os.open(self.root, os.O_RDONLY)
            try:
                if not self.halted: fcntl.flock(gate, fcntl.LOCK_EX)
                self.writer.truncate(0)
            finally: os.close(gate)
            valid = not self.halted and self.update(init)
        except Exception:
            valid = False
        if init:
            if not valid: raise ValueError("未建立新账")
            return "initialized"
        if self.halted:
            try:
                if self.clear(): return "flat"
            except Exception: pass
            self.event("unresolved", "全停撤平未确认，继续重试")
            return "halt"
        try:
            if self.covered() and valid and time.time() <= self.until:
                self.writer.write(str(self.until).encode())
                self.writer.flush()
                self.reported.clear()
                return "ready"
        except Exception: pass
        return "hold"

def funding_check(ex, t):
    # 交易库只留合计。原样附上实际结算时刻和同一合约的流水，供入场时核齐，不另算盈亏。
    args = dict(symbol=symbol(t), startTime=t["open_timestamp"]-15000, endTime=t["close_timestamp"]+15000, limit=1000)
    # 只核持仓覆盖。用开仓前两次交收和出仓后首次交收夹住，最近一期尚未到就读预告。
    start, end = args["startTime"], args["endTime"]
    times = sorted(int(r["fundingTime"]) for r in ex.fapiPublicGetFundingRate(
        dict(symbol=args["symbol"], startTime=start-86400000, limit=1000)) if r["symbol"] == args["symbol"])
    if not 2 <= len(times) < 1000 or times[1] >= start:
        return
    if times[-1] <= end:
        live = ex.fapiPublicGetPremiumIndex(dict(symbol=args["symbol"]))
        if live["symbol"] != args["symbol"] or not end < int(live["time"]) < int(live["nextFundingTime"]):
            return
        times.append(int(live["nextFundingTime"]))
    if any(r//1000 - q//1000 != q//1000 - p//1000 or q <= p
           for p, q, r in zip(times, times[1:], times[2:]) if q <= end and r >= start):
        return
    times = [i for i in times if start <= i <= end]
    rows = ex.fapiPrivateGetIncome(dict(args, incomeType="FUNDING_FEE"))
    if (len(rows) == len(times) == len({r["tranId"] for r in rows}) < 1000
            and all(r["symbol"] == args["symbol"] and r["asset"] == "USDT" and r["incomeType"] == "FUNDING_FEE" for r in rows)):
        return times, sorted((int(r["time"]), r["income"]) for r in rows)


def export(root, client, ex):
    confirmed = {}
    while True:
        try:
            trades = client.trades(limit=99999, order_by_id=False)["trades"]
            for t in trades:
                if t["is_open"]: continue
                key = (t["trade_id"], t["pair"], t["open_timestamp"], t["close_timestamp"])
                try:
                    if key not in confirmed and (rows := funding_check(ex, t)):
                        confirmed[key] = rows
                    t["funding_check"] = confirmed.get(key)
                except Exception: pass  # 一笔流水没齐不能挡住导出和全停
            put(root / "trades.json", encode(trades + client.status()))
        except Exception: pass
        time.sleep(60)

def main():
    import ccxt
    from freqtrade_client.ft_rest_client import FtRestClient
    parser = argparse.ArgumentParser()
    parser.add_argument("--init", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    cfg = json.loads(Path(os.getenv("FT_PRIVATE_CONFIG", "/run/secrets/ft.json")).read_bytes())
    ex, api = cfg["exchange"], cfg["api_server"]
    venue_api = ccxt.binanceusdm(dict(apiKey=ex["key"], secret=ex["secret"]))
    endpoint = os.getenv("FT_URL", "http://127.0.0.1:8080"), api["username"], api["password"]
    with Guard(os.getenv("RISK_DIR", "/freqtrade/user_data/risk"), venue_api, FtRestClient(*endpoint)) as guard:
        if args.init:
            print(guard.step(init=True))
            return
        Thread(target=export, args=(guard.root, FtRestClient(*endpoint), ccxt.binanceusdm(dict(apiKey=ex["key"], secret=ex["secret"]))), daemon=True).start()
        last = None
        while True:
            result = guard.step()
            if result != last:
                print(result, flush=True)
                last = result
            time.sleep(guard.interval)

if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("全停服务异常，请检查本机配置、状态和运行权限") from None
