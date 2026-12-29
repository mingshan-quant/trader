"""#497 只核撤下。回放和实盘共用；没有下单、账户或行情请求。"""
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

from user_data import DeepBid
from user_data.deepbid_live import HOUR, Result, dec, decision_key, review, utc

MIN = timedelta(minutes=1)


def replay(feed, hour, prior):
    """Feed.minute 已核分钟连续、量价和 MARK。prior 含原止损和到期秒，掉榜也照看。"""
    until, live, hits, expected = hour + HOUR, {}, [], []

    def hold(coin, trigger, end, marks):
        out = next((t for t, value in marks.items() if dec(value) <= trigger), end)
        live[coin] = out, str(trigger)

    for coin, (expiry, trigger) in prior.items():
        end = datetime.fromtimestamp(expiry, UTC)
        if end > hour:
            hold(coin, dec(trigger), end, feed.minute(coin, hour, min(until, end)).mark_low)
    # 只供已走完的小时核应成。bid_clear 在冻结禁挂币和判满五前先释放整点退出。
    live = {s: row for s, row in live.items() if row[0] > hour}
    if len(live) < 5:
        turnover, closes = feed.prices(hour)
        names = DeepBid.pool(turnover)
        if not names:
            raise ValueError("缺全榜")
        for rank, coin in enumerate(names):
            if coin in live:
                continue
            close = closes[coin]
            if close.index[-1] != hour - MIN:
                raise ValueError("缺整点前收盘")
            price = DeepBid.orders(close).get(hour)
            if price is None:
                continue
            x = feed.minute(coin, hour, until)
            i = DeepBid.first_fill(x.low.to_numpy(float), x.volume.to_numpy(float), price)
            if i is not None:
                hits.append((x.index[i], rank, coin, DeepBid.stop_price(price), x.mark_low.iloc[i:]))
    # 小时内一旦满五，余单已撤。未满才按穿价时刻释放前仓。
    for at, _, coin, trigger, marks in sorted(hits, key=lambda h: h[:3]):
        if len(live) == 5:
            break
        live = {s: row for s, row in live.items() if row[0] > at}
        hold(coin, trigger, at + 4*HOUR, marks)
        expected.append(decision_key(coin, hour))
    return expected, {s: [int(t.timestamp()), p] for s, (t, p) in live.items() if t > until}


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
        initial = [int(start.timestamp()), {}, [], {}, []]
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
            cursor, live, expected, seen, reasons = json.loads(raw)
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
                seen = {k: str(x.cumulative) for k, x in history.items() if x.cumulative or not x.terminal}
                self.report = review(rows, expected, days, now)
                while not self.report[-1] and hour + HOUR <= now:
                    keys, live = replay(self.feed, hour, live)
                    expected.extend(keys)
                    hour += HOUR
                    cursor = int(hour.timestamp())
                    if keys:
                        self.report = review(rows, expected, days, now)
            self.reasons = self.report[-1]
            state = json.dumps([cursor, live, expected, seen, sorted(self.reasons)])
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
