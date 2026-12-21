"""同机永久全停。交易所只读，撤平只经本机唯一 Freqtrade。"""
import argparse
import fcntl
import json
import os
import time
from fractions import Fraction as F
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .nav import sample


def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def put(path, data):
    tmp = path.with_name(uuid4().hex)
    with tmp.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)
    fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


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
        self.halted = False
        self.reported = None
        self.missing = set()
        self.last = None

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
        if self.reported == kind:
            return
        uid = uuid4().hex
        data = encode(dict(id=uid, ts=int(time.time()), kind=kind, reason=reason,
                           side="", quantity="", symbol=""))
        if kind in ("halt", "continuity"):
            marker = self.root / kind
            if marker.exists():
                self.reported = kind
                return
            put(marker, data)
        put(self.root / "events" / (uid + ".json"), data)
        self.reported = kind

    def restore(self):
        try:
            row = json.loads(self.journal.read_bytes())
            digest = row.pop("digest")
            if digest != sha256(encode(row)).hexdigest():
                raise ValueError
            state = row["state"]
            self.halted |= state["nav"]["locked"]
            if self.tip.read_text() not in (digest, row["prev"] or None) or self.last not in (None, digest):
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
        return nav["at"] <= time.time() <= self.until

    def clear(self):
        try:
            self.ft.stopbuy()
        except Exception:
            pass
        exit_each(self.ft, self.ft.status())
        return (venue(self.ex) == ([], [], {}) and self.ft.show_config()["state"] == "paused"
                and self.ft.status() == [])

    def covered(self):
        orders, stops, amounts = venue(self.ex)
        trades = self.ft.status()
        if not isinstance(trades, list):
            return False
        # 先让原生主循环补止损。下一采样仍不足的由该进程退出。
        missing = {s for s, q in amounts.items() if not any(protects(o, s, q) for o in stops)}
        exit_each(self.ft, [t for t in trades if symbol(t) in missing & self.missing])
        self.missing = missing
        local = {symbol(t): F(str(t["amount"])) * (-1 if t["is_short"] else 1) for t in trades}
        active = {(symbol(t), o["order_id"]) for t in trades for o in t["orders"] if o["is_open"]}
        if amounts.keys() - local.keys() or (orders or stops) and not trades:
            self.event("unresolved", "交易所持仓或委托未能由交易库接管，请核实")
            return False
        return (not orders and not missing and len(stops) == len(amounts) == len(trades)
                and active == {(o["symbol"], str(o["algoId"])) for o in stops}
                and local == amounts and self.ft.show_config()["state"] == "running")

    def step(self, init=False):
        try:
            self.halted |= (self.root / "halt").exists()
            self.writer.truncate(0)
            valid = not self.halted and self.update(init)
        except Exception:
            valid = False
        if init:
            if not valid:
                raise ValueError("未建立新账")
            return "initialized"
        if self.halted:
            try:
                if self.clear():
                    return "flat"
            except Exception:
                pass
            self.event("unresolved", "全停撤平未确认，继续重试")
            return "halt"
        try:
            if self.covered() and valid and time.time() <= self.until:
                self.writer.write(str(self.until).encode())
                self.writer.flush()
                self.reported = None
                return "ready"
        except Exception:
            pass
        if self.reported not in ("unresolved", "continuity"):
            self.event("hold", "权益、委托、持仓或止损待核，不新增风险")
        return "hold"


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
    client = FtRestClient(os.getenv("FT_URL", "http://127.0.0.1:8080"), api["username"], api["password"])
    with Guard(os.getenv("RISK_DIR", "/freqtrade/user_data/risk"), venue_api, client) as guard:
        if args.init:
            print(guard.step(init=True))
            return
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
