"""#497 只核撤下。回放和实盘共用；没有下单、账户或行情请求。"""
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from user_data import DeepBid
from user_data.deepbid_live import HOUR, Result, dec, review, utc

MIN = timedelta(minutes=1)


def replay(feed, history, now, checked):
    """按原号终态分组。零成只核完整在挂分钟，实成另核末笔所在分钟。"""
    expected = {}
    for key, x in history.items():
        if not x.terminal or not x.order_id or not x.resting:
            if key in checked:
                raise ValueError("委托原件回退")
            continue
        start, end = x.resting
        hour = int(x.bid.hour.timestamp()) * 1000
        if (not hour <= start < hour+3600000 or not start <= end <= now.timestamp()*1000
                or any(not start <= round(t.timestamp()*1000) <= end for t,_ in x.fills.values())):
            raise ValueError("挂期不符")
        proof = [x.order_id, start, end, str(x.bid.price), str(x.cumulative)]
        prior = checked.get(key)
        last = None
        if x.cumulative:
            # 旧缓存不含末笔时刻，重读分钟。末笔同分钟的低点不能说明逐笔先后。
            last = max(round(t.timestamp()*1000) for t,_ in x.fills.values())
            proof.append(last)
        if prior is not None and prior[:-1] not in (proof, proof[:5]):
            raise ValueError("终态不符")
        if prior is None or prior[:-1] != proof:
            begin = datetime.fromtimestamp((start//60000+1)*60, UTC)
            until = datetime.fromtimestamp(end//60000*60, UTC)
            if last is not None and last//60000 == end//60000 and begin <= until:
                until += MIN
                if until > now:
                    raise ValueError("成交分钟未闭合")
            hit = False
            if begin < until:
                bars = feed.minute(x.bid.pair.replace("/USDT:USDT", "USDT"), begin, until)
                hit = DeepBid.first_fill(bars.low.to_numpy(float), bars.volume.to_numpy(float), x.bid.price) is not None
            checked[key] = proof + [hit]
        if checked[key][-1]:
            expected[key] = end
    return expected


def receipt(intent, trade, proof, matched):
    """matched 是实付凭证生成侧的 ops.research.流水.matched。原订单号不出机。"""
    orders = [o for o in trade["orders"] if o["ft_order_side"] == "buy" and dec(o["filled"])]
    fills = proof["fills"]
    first = Counter((round(t.timestamp()*1000), q) for t, q in intent.fills.values())
    bought = Counter((int(r["time"]), dec(r["qty"])) for r in fills if r["side"] == "BUY")
    if (trade["enter_tag"] != "DeepBid" or trade["is_short"] is not False or trade["pair"] != intent.bid.pair
            or trade["trade_id"] != intent.trade_id or len(orders) != 1 or intent.order_id is None
            or str(orders[0]["order_id"]) != str(intent.order_id) or bought != first):
        raise ValueError("实付凭证与原单不符")
    return Result.settled(intent.bid, fills, matched(trade, proof)[0])


def actual(history, start, now, settled):
    rows = []
    for key, x in history.items():
        if (key != x.bid.key or not start <= x.bid.hour <= now
                or sum(q for t, q in x.fills.values() if t <= now) != x.cumulative
                or not x.cumulative and not x.terminal and x.bid.hour + HOUR <= now):
            raise ValueError("委托或成交未核全")
        if not x.cumulative:
            continue
        # 缺平仓实付仍能核漏成。临时名义绝不进日收益分母。
        row = Result(x.bid, x.first, x.cumulative * x.bid.price)
        if x.flat:
            try:
                row = settled(x)
            except FileNotFoundError:
                pass
            else:
                if row.bid != x.bid or row.first != x.first or row.end is None or row.net is None:
                    raise ValueError("缺结清凭证")
        rows.append(row)
    return rows


class Audit:
    """单写者。初始化一次，重启沿用同一文件和起始整点。异常由调用方停新撤余。"""
    @staticmethod
    def initialize(path, start):
        start = utc(start)
        if start.minute or start.second or start.microsecond:
            raise ValueError("从首个挂单整点起核")
        initial = [int(start.timestamp()), {}, {}, []]
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE audit (start INTEGER PRIMARY KEY, state TEXT NOT NULL)")
            db.execute("INSERT INTO audit VALUES (?,?)", (initial[0], json.dumps(initial)))

    def __init__(self, path, start, feed, settled):
        self.path, self.start, self.feed, self.settled = Path(path), utc(start), feed, settled
        self.report, self.reasons = None, set()

    def stop_new(self, now, history):
        now = utc(now)
        with closing(sqlite3.connect(self.path.resolve().as_uri()+"?mode=rw", uri=True, timeout=0)) as db, db:
            stamp = self.start.timestamp()
            raw, = db.execute("SELECT state FROM audit WHERE start=?", (stamp,)).fetchone()
            state = json.loads(raw)
            if len(state) == 5:
                # 旧账按理论名单计算，保留已有撤下及核对过的成交，重新核实挂单。
                cursor, _, _, seen, reasons = state
                checked = {}
            else:
                cursor, checked, seen, reasons = state
            if reasons:
                self.reasons = set(reasons)
                return True
            base, value = map(dec, self.feed.nav(now))
            if base <= 0:
                raise ValueError("日初单位净值不可核")
            days = {now.date(): value / base - 1}
            # 当拍账户触线先落锁，不因同拍行情、委托或实付未齐漏记。
            hold = False
            self.report = review([], (), days, now)
            if not self.report[-1]:
                hour = datetime.fromtimestamp(cursor, UTC)
                if hour > now or any(history[k].cumulative < dec(q) for k, q in seen.items()):
                    raise ValueError("撤下核账时钟或成交回退")
                rows = actual(history, self.start, now, self.settled)
                # 已卖清或持满四小时仍缺交收，只暂时禁开，不把待核写成永久撤下。
                hold = any(r.end is None and (history[r.bid.key].flat or now >= r.first + 4*HOUR) for r in rows)
                expected = replay(self.feed, history, now, checked)
                seen = {k: str(x.cumulative) for k, x in history.items() if k in checked or x.cumulative or not x.terminal}
                self.report = review(rows, expected, days, now)
                cursor = int(now.timestamp()) // 3600 * 3600
            self.reasons = self.report[-1]
            state = json.dumps([cursor, checked, seen, sorted(self.reasons)])
            if raw != state:
                db.execute("UPDATE audit SET state=? WHERE start=?", (state, stamp))
            return hold or bool(self.reasons)


def trial(intent, trade, record, now):
    """读取同笔已核平的 trial-交易号.json。原始交易编号与成交号都不写出。"""
    orders = sorted((o["order_id"], o["ft_order_side"], str(dec(o["filled"]).normalize()))
                    for o in trade["orders"] if o["filled"])
    buys = [(str(k), q) for k, side, q in orders if side == "buy"]
    fills = sorted((str(intent.order_id), round(t.timestamp()*1000), str(q.normalize()))
                   for t, q in intent.fills.values())
    if (not intent.terminal or not fills or intent.order_id is None or trade["is_open"] is not False
            or sum(dec(q) for _, side, q in orders if side in ("sell", "stoploss")) != intent.cumulative
            or sum(q for _, q in intent.fills.values()) != intent.cumulative
            or not trade["trade_id"] == record["trade_id"] == intent.trade_id
            or not trade["enter_tag"] == record["enter_tag"] == "DeepBid"
            or not trade["pair"] == record["pair"] == intent.bid.pair
            or trade["is_short"] is not False or record["is_short"] is not False
            or buys != [(str(intent.order_id), str(intent.cumulative.normalize()))]
            or record["orders"] != sha256(json.dumps(orders).encode()).hexdigest()
            or record["bid_fills"] != sha256(json.dumps(fills).encode()).hexdigest()
            or not all(type(record[k]) is int for k in ("version","trade_id","first_ms","end_ms","checked_ms"))
            or record["version"] != 1 or record["first_ms"] != fills[0][1]
            or abs(trade["close_timestamp"] - record["end_ms"]) > 60000
            or not fills[-1][1] <= record["end_ms"] <= record["checked_ms"] <= utc(now).timestamp()*1000
            or record["checked_ms"] < trade["close_timestamp"] or dec(record["quote"]) <= 0):
        raise ValueError("实付撤下凭证不匹配")
    return Result(intent.bid, intent.first, dec(record["quote"]),
                  datetime.fromtimestamp(record["end_ms"]/1000, UTC), dec(record["net"]))


class Settled:
    """与 Frame 和 Audit 共用。lookup 按交易号读取 Freqtrade 的完整交易导出。"""
    def __init__(self, root, clock, lookup):
        self.root, self.clock, self.lookup = Path(root), clock, lookup

    def __call__(self, intent):
        number = intent.trade_id
        if type(number) is not int or number <= 0:
            raise ValueError("缺交易编号")
        trade = self.lookup(number)
        record = json.loads((self.root / f"trial-{number}.json").read_bytes())
        return trial(intent, trade, record, self.clock())

    def exited(self, intent):
        # 只能证实一整笔已卖清。交易所持仓读回由 Frame 另核，不能靠凭证自行释放仓位。
        self(intent)
        return intent.cumulative
