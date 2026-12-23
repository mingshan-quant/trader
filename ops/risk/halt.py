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

def cause(step, since):
    # 只写步骤名和秒数，报错原文、合约和金额都不写。单调时钟只用来计时，判断照旧看 time.time()。
    return f"{step} {time.monotonic() - since:.1f}秒"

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
        if not (self.halted or nav["sure"]): self.why = "钱在途"  # 净值算出来了，划转或交收还没对平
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
        # why 记这一拍最先没过的那一步，只进日志，不参与判断。到线全停、净值断档算取净值没过，撤旧许可出错算写许可。
        self.why, begin = "写许可", time.monotonic()
        try:
            self.halted |= (self.root / "halt").exists()
            gate = os.open(self.root, os.O_RDONLY)
            try:
                if not self.halted: fcntl.flock(gate, fcntl.LOCK_EX)
                self.writer.truncate(0)
            finally: os.close(gate)
            self.why, begin = "取净值", time.monotonic()
            valid = not self.halted and self.update(init)
        except Exception:
            valid = False
        self.why = cause(self.why, begin)
        if init:
            if not valid: raise ValueError("未建立新账")
            return "initialized"
        if self.halted:
            try:
                if self.clear(): return "flat"
            except Exception: pass
            self.event("unresolved", "全停撤平未确认，继续重试")
            return "halt"
        check, held = time.monotonic(), False
        try:
            if (held := self.covered()) and valid and time.time() <= self.until:
                self.writer.write(str(self.until).encode())
                self.writer.flush()
                self.reported.clear()
                return "ready"
        except Exception: pass
        # 许可只管取净值后的两拍，所以写许可从取净值算起。11 秒以上是整拍太慢、净值过期，短的是写不进去。
        if valid: self.why = cause("写许可", begin) if held else cause("对持仓", check)
        return "hold"

def export(root, client):
    # 原生交易记录每分钟落一份，由 Mac mini 备份取走。净额、手续费、资金费和标签都在里面。
    while True:
        try: put(root / "trades.json", encode(client.trades(limit=99999, order_by_id=False)["trades"] + client.status()))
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
        Thread(target=export, args=(guard.root, FtRestClient(*endpoint)), daemon=True).start()
        last = None
        while True:
            result = guard.step()
            if result != last:
                # 停发时先写原因再写状态，最后一行始终是状态。重启前可能正发着，所以第一拍就停的也写。
                if result != "ready" and last in (None, "ready"): print(guard.why)
                print(result, flush=True)
                last = result
            time.sleep(guard.interval)

if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("全停服务异常，请检查本机配置、状态和运行权限") from None
