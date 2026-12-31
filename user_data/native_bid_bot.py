"""DeepBid 离线候选。模拟时自动绑定到现有 FreqtradeBot 实例，不创建交易进程或交易所连接。"""
import json
import sqlite3
from contextlib import closing, contextmanager
from copy import copy
from datetime import datetime, UTC
from decimal import Decimal
from hashlib import sha256
from os.path import samestat
from pathlib import Path
from fractions import Fraction
from functools import lru_cache
from time import time_ns, sleep
from typing import NamedTuple
from types import SimpleNamespace

from queue import SimpleQueue
from threading import Thread

import pandas as pd
from freqtrade.enums import CandleType, RunMode
from freqtrade.exceptions import DDosProtection, ExchangeError, InvalidOrderException, TemporaryError
from freqtrade.persistence import Trade

from user_data.strategies.BouncePair import BouncePair
from user_data.strategies.NativeBid import HOUR, Exposure, NativeBid, Review, Terms, bid_hit, bid_misses


def nav_pairs(root, tip, start, capture=None):
    """只读。tip 来自同拍主账，start 是事前固定的 UTC 零点毫秒。缺代不可从新日界续旧试用。"""
    from ops.risk.beat import DAY, POINT, _last, pick
    from ops.risk.nav import snapshot
    try:
        data = _last(root, tip)
        daily = data["balance"]["daily"]
        _, book, digest, _ = snapshot(root / "journal.ndjson")
        nav = book["nav"]
        if (type(start) is not int or start % DAY or not daily or nav["locked"]
                or daily["now"] != pick(nav, POINT) or digest != tip or (root / ".tip").read_text() != tip
                or any((root / name).exists() for name in ("halt", "continuity", ".line"))):
            raise ValueError
        count = (nav["ms"] - start) // DAY + 1
        if not 0 < count <= len(daily["days"]): raise ValueError
        days = daily["days"][-count:]
        for i, (base, low) in enumerate(days):
            day = start + i * DAY
            if (not day <= base["ms"] < day + 12000 or not base["ms"] <= low["ms"] < day + DAY
                    or not 0 < Fraction(low["value"]) <= Fraction(base["value"])
                    or any(row["born"] != nav["born"] or row["sure"] is not True for row in (base, low))):
                raise ValueError
        now = daily["now"]
        if low["ms"] > now["ms"] or Fraction(low["value"]) > Fraction(now["value"]): raise ValueError
        if capture is not None:
            capture["daily"] = dict(days=[[pick(x, POINT) for x in pair] for pair in days], now=pick(now, POINT))
        worst = min(days, key=lambda pair: Fraction(pair[1]["value"]) / Fraction(pair[0]["value"]))
        return ([worst] if worst[1]["ms"] < now["ms"] else []) + [(base, now)]
    except (OSError, KeyError, TypeError, IndexError, ArithmeticError) as e:
        raise ValueError from e


@lru_cache(maxsize=2048)
def quote_terms(data, digest, pair, when):
    # 键含报价原文，只复用纯计算的不可变结果。每次仍从库中读原文并核摘要。
    row = NativeBid.decode_quote(data, digest, pair, datetime.fromtimestamp(when, UTC))
    if not row:
        raise ValueError
    return row["decision"].value // 1000000, Decimal(row["limit"]), Decimal(row["minimum"])


def holding(trade, proof, ms):
    """只认同拍在仓、逐笔和足额止损。保留首成时间，不推算出场和净额。"""
    def number(v):
        return Fraction(str(v))

    buy, = [o for o in trade["orders"] if o["ft_order_side"] == "buy"]
    stop, = [o for o in trade["orders"] if o["ft_order_side"] == "stoploss"]
    position, algo, fills = proof["position"], proof["stop"], proof["fills"]
    symbol = trade["pair"].replace("/USDT:USDT", "USDT")
    qty, price = number(trade["amount"]), number(trade["open_rate"])
    if (type(proof["ms"]) is not int or proof["ms"] != ms or len(trade["orders"]) != 2
            or position["symbol"] != symbol or position["isolated"] is not True
            or not 0 < qty == number(position["positionAmt"]) == number(buy["filled"])
            or not 0 < price == number(position["entryPrice"]) <= number(buy["price"])
            or buy["is_open"] is not False or buy["order_type"] != "limit"
            or not (buy["status"] == "closed" and qty == number(buy["amount"])
                    or buy["status"] == "canceled" and qty < number(buy["amount"]))
            or stop["is_open"] is not True or stop["status"] != "open" or stop["order_type"] != "stop_market"
            or stop["order_id"] != str(algo["algoId"]) or number(stop["filled"]) or number(stop["amount"]) != qty
            or not number(stop["price"]) == number(trade["stop_loss_abs"]) == number(algo["triggerPrice"])
            or algo["symbol"] != symbol or algo["algoStatus"] != "NEW" or algo["side"] != "SELL"
            or algo["orderType"] != "STOP_MARKET" or algo["workingType"] != "MARK_PRICE"
            or algo["reduceOnly"] is not True or number(algo["quantity"]) != qty
            or not price*3/4 <= number(algo["triggerPrice"]) < number(position["markPrice"])):
        raise ValueError
    if (not fills or len({str(f["id"]) for f in fills}) != len(fills)
            or any(not str(f["id"]).isdigit() for f in fills)
            or any(f["symbol"] != symbol or str(f["orderId"]) != buy["order_id"] or f["side"] != "BUY"
                   or type(f["time"]) is not int or f["commissionAsset"] != "USDT"
                   or not 0 <= number(f["commission"]) < number(f["quoteQty"]) or not number(f["qty"]) > 0
                   or not 0 < number(f["price"]) <= number(buy["price"])
                   or number(f["qty"])*number(f["price"]) != number(f["quoteQty"]) for f in fills)
            or sum(number(f["qty"]) for f in fills) != qty or sum(number(f["quoteQty"]) for f in fills) != price*qty
            or max(f["time"] for f in fills) != buy["order_filled_timestamp"]):
        raise ValueError
    first = min(f["time"] for f in fills)
    return buy, (first, None, None, qty*price, qty)


def new_pending(rows, snap):
    """导出间隔内新增的未成单。只补交易库和守护同拍同号的零成，已导出的行不替换。"""
    exported = {t["trade_id"] for t in rows}
    missing = {t["trade_id"] for t in snap["trades"]} - exported
    if not missing:
        return ()
    result = []
    for trade in Trade.get_open_trades():
        if trade.id not in missing:
            continue
        t = trade.to_json()
        o, = t["orders"]
        if (t["is_open"] is not True or t["enter_tag"] != "DeepBid" or t["is_short"] is not False
                or o["order_type"] != "limit" or o["ft_order_side"] != "buy" or o["is_open"] is not True
                or o["status"] != "open" or Fraction(str(o["filled"]))):
            raise ValueError
        result.append({k: t[k] for k in ("trade_id", "pair", "enter_tag", "is_open", "is_short", "orders")})
    if {t["trade_id"] for t in result} != missing:
        raise ValueError
    return tuple(sorted(result, key=lambda t: t["trade_id"]))


class PaidHistory(NamedTuple):
    """离线只读快照。逐笔交收、整段有效的终态委托和历拍日初与当前单位净值由同一读源核齐。"""
    root: Path
    proofs: dict
    orders: list
    nav: list
    pending: tuple = ()

    def check_acceptance(self, journal):
        """按币和原号读回当时受理。不按相似价格猜，也不拿交易库补写受理时刻。"""
        original = journal.stat()
        with closing(sqlite3.connect(journal.resolve().as_uri()+"?mode=ro", uri=True, timeout=0)) as db:
            version = db.execute("PRAGMA data_version").fetchone()
            if db.execute("""SELECT 1 FROM intent LEFT JOIN bid_accept USING(pair,hour)
                             WHERE principal IS NOT NULL AND oid IS NULL LIMIT 1""").fetchone():
                raise ValueError
            bound = {(pair, oid):(stamp, hour, digest) for pair, oid, stamp, hour, digest in
                     db.execute("SELECT pair,oid,stamp,hour,digest FROM bid_accept")}
            for o in self.orders:
                pair = o["symbol"]
                stamp, when, digest = bound.pop((pair, o["id"]))
                row = db.execute("""SELECT data,digest FROM bid_quote JOIN intent USING(pair,hour)
                                    WHERE pair=? AND hour=?""", (pair, when)).fetchone()
                if not row or row[1] != digest or sha256(row[0]).hexdigest() != digest:
                    raise ValueError
                decision, price, minimum = quote_terms(row[0], digest, pair, when)
                if (decision > stamp or not when * 1000 <= stamp < (when + 3600) * 1000
                        or o["timestamp"] != stamp or o["side"] != "buy" or o["type"] != "limit"
                        or Decimal(str(o["price"])) != price or Decimal(str(o["amount"])) != minimum
                        or not 0 <= Decimal(str(o["filled"])) <= minimum
                        or o["status"] != "open" and o["start"] < stamp):
                    raise ValueError
            # 逐笔短读不占用写锁。核对期间发生提交或换库，下一拍重新取证。
            if bound or version != db.execute("PRAGMA data_version").fetchone() or not samestat(original, journal.stat()):
                raise ValueError

    def settled(self, ms, capture=None, held=None):
        from ops.research import 流水
        from ops.risk.nav import encode

        trades = json.loads((self.root / "trades.json").read_bytes())
        trades.extend(self.pending)
        rows, ids, live = {}, set(), set()
        for t in trades:
            if t["enter_tag"] != "DeepBid":
                continue
            n = t["trade_id"]
            if type(n) is not int or n <= 0 or n in ids or t["is_short"] is not False:
                raise ValueError
            ids.add(n)
            if capture is not None:
                item = dict(trade_id=n, pair=t["pair"], enter_tag=t["enter_tag"], is_short=False, is_open=t["is_open"],
                            orders=[{k: o[k] for k in ("order_id", "ft_order_side", "filled", "order_type", "is_open")}
                                    for o in t["orders"]])
                capture["trades"].append(item)
            if t["is_open"] is True:
                if held is not None and n in self.proofs:
                    proof = self.proofs[n]
                    buy, row = holding(t, proof, ms)
                    key = t["pair"], buy["order_id"]
                    if key in held or key in rows or key in live:
                        raise ValueError
                    held[key] = buy, row
                    if capture is not None:
                        item.update(holding=proof, amount=t["amount"], open_rate=t["open_rate"],
                                    stop_loss_abs=t["stop_loss_abs"])
                        for local, raw in zip(item["orders"], t["orders"]):
                            local.update({k: raw[k] for k in ("amount", "price", "status", "order_filled_timestamp")})
                    continue
                # 原生导出同时含未成交挂单。只剔除与交易所同号、两边都报零成交的活单。
                o, = t["orders"]
                key = t["pair"], o["order_id"]
                if (o["is_open"] is not True or o["ft_order_side"] != "buy" or o["order_type"] != "limit"
                        or Fraction(str(o["filled"])) or key in live or n in self.proofs):
                    raise ValueError
                live.add(key)
                continue
            proof = self.proofs[n]
            net = 流水.matched(t, proof)[0]
            fills = proof["fills"]
            quote = sum(Decimal(f["quoteQty"]) for f in fills if f["side"] == "BUY")
            first, end = fills[0]["time"], fills[-1]["time"]
            receipt = json.loads((self.root / f"trial-{n}.json").read_bytes())
            checked = receipt["checked_ms"]
            expected = dict(version=1, trade_id=n, pair=t["pair"], is_short=False, enter_tag="DeepBid",
                            orders=proof["order_digest"], net=format(net.normalize(), "f"),
                            quote=format(quote.normalize(), "f"), first_ms=first, end_ms=end,
                            bid_fills=proof["bid_fills"], checked_ms=checked)
            if (type(checked) is not int or not max(end, t["close_timestamp"]) <= checked <= ms
                    or encode(receipt) != encode(expected) or quote <= 0):
                raise ValueError
            if capture is not None:
                item.update(close_timestamp=t["close_timestamp"], trial=receipt)
            buy, = [o for o in t["orders"] if o["ft_order_side"] == "buy" and o["filled"]]
            key = t["pair"], buy["order_id"]
            if key in rows:
                raise ValueError
            rows[key] = first, end, Fraction(net), Fraction(quote), Fraction(str(buy["filled"]))
        if not self.proofs.keys() <= ids:
            raise ValueError
        return rows, live

    def daily_loss(self):
        day = 86400000
        lowest, ms = Fraction(0), -1
        for base, now in self.nav:
            if (not ms < now["ms"] or not base["ms"] <= now["ms"] or base["ms"] % day >= 12000
                    or base["ms"] // day != now["ms"] // day or base["born"] != now["born"]
                    or base["sure"] is not True or now["sure"] is not True or Fraction(base["value"]) <= 0):
                raise ValueError
            ms = now["ms"]
            lowest = min(lowest, (Fraction(now["value"]) / Fraction(base["value"]) - 1) * 10000)
        if type(ms) is not int or ms < 0 or ms > time_ns() // 1000000:
            raise ValueError
        return lowest, ms

    def review(self, rule, capture=None):
        day = 86400000
        lowest, ms = self.daily_loss()
        held = {}
        paid, live = self.settled(ms, capture, held)
        if len({p for p, _ in held.keys() | live}) != len(held) + len(live) or held.keys() & paid.keys():
            raise ValueError
        seen, events, hits = set(), [], {}
        for o in self.orders:
            key = o["symbol"], o["id"]
            if (key in seen or not key[1] or o["ambiguous"] is not False
                    or o["accepted"] is not True):
                raise ValueError
            seen.add(key)
            if capture is not None:
                item = {k: o[k] for k in ("symbol", "id", "side", "type", "status", "filled", "amount", "price",
                                           "timestamp", "accepted", "ambiguous")}
                capture["orders"].append(item)
            if o["status"] == "open" and not Fraction(str(o["filled"])):
                live.remove(key)
                continue
            start, end = o["start"], o["end"]
            qty, price = Fraction(str(o["filled"])), Fraction(str(o["price"]))
            if (o["status"] not in ("closed", "expired", "canceled")
                    or not 0 < start < end <= ms or qty < 0 or price <= 0):
                raise ValueError
            if capture is not None:
                item.update(start=start, end=end, bars=[[ms, str(low), str(vol)] for ms, low, vol in o["bars"]])
                if "boundaries" in o:
                    item["boundaries"] = o["boundaries"]
                if qty:
                    item["rank"] = o["rank"]
                    if "terminal" in o:
                        item["terminal"] = o["terminal"]
            if qty:
                if key in held:
                    buy, row = held.pop(key)
                    if (buy["status"] != o["status"] or Fraction(str(buy["amount"])) != Fraction(str(o["amount"]))
                            or Fraction(str(buy["price"])) != price or not buy["order_filled_timestamp"] < end):
                        raise ValueError
                    first, out, net, quote, actual = row
                else:
                    first, out, net, quote, actual = paid.pop(key)
                if qty != actual or not start <= first < end or quote > price * qty:
                    raise ValueError
                events.append((first, o["rank"], key, out, net, quote))
            hits.setdefault(o.get("terminal", end - bool(qty)), []).append((bid_hit(o, ms), not qty))
        if live or paid or held:
            raise ValueError
        # 按交易所首成重排。第六仓以后照算同时持有数，只剔除其成交日贡献。
        daily, active = {}, []
        # 未平的入场日不能先拿其余几笔判净额；更早已结的撤下和已核的漏成仍生效。
        cutoff = min([ms // day] + [e[0] // day for e in events if e[3] is None])
        for first, _, key, out, net, quote in sorted(events):
            active = [x for x in active if x > first]
            active.append(ms+1 if out is None else out)
            d = first // day
            if len(active) <= 5 and d < cutoff:
                a, b = daily.get(d, (0, 0))
                daily[d] = a + net, b + quote
        stopped = lowest < -rule["日亏基点"]
        total = miss = count = 0
        for i, (a, b) in enumerate(daily.values(), 1):
            total += 10000 * a / b
            stopped |= i >= rule["成交日"] and total < i * rule["日均基点"]
        count, miss, certain, possible = bid_misses(hits, rule["漏成基点"], rule["漏成起算"])
        stopped |= certain
        if not stopped and possible:
            raise ValueError
        if not stopped and cutoff < ms // day:
            raise ValueError
        at = datetime.fromtimestamp(ms/1000, UTC)
        return Review(at, len(daily), total, count, miss, lowest, stopped)


@lru_cache(maxsize=1)
def rate_packet(raw):
    from ops.risk.nav import encode
    packet = json.loads(raw)
    data = packet["data"]
    if sha256(encode(data)).hexdigest() != packet["digest"]:
        raise ValueError
    sent, fee, mark, received = data["timing"]
    if (not all(type(t) is int for t in data["timing"]) or not sent <= fee <= mark <= received <= data["ms"]
            or not all(isinstance(data[k], list) for k in ("fundingInfo", "premiumIndex"))):
        raise ValueError
    return data


class CheckedBeat(NamedTuple):
    pair: str
    decision: datetime
    checked_ns: int
    review: Review
    root: Path
    sample: dict
    guard: tuple
    sources: tuple = ()
    pending: tuple = ()

    def current(self):
        """许可沿用同拍的原截止时间。读账和决策均不得把旧净值改记为新值。"""
        from ops.risk.nav import snapshot
        from ops.risk.beat import _last
        import fcntl

        try:
            seq, digest, until = self.guard
            if self.sources and self.sources[:3] != (_last(self.root, digest), (self.root.parent / ".deepbid-rates").read_bytes(),
                                                  (self.root / "trades.json").read_bytes()):
                return False
            if self.pending and self.pending != new_pending(json.loads(self.sources[2]), self.sources[0]):
                return False
            if self.sources:
                data = rate_packet(self.sources[1])
                symbol = self.pair.replace("/USDT:USDT", "USDT")
                index, = [i for i in data["premiumIndex"] if i["symbol"] == symbol]
                expires = min(data["timing"][0]+12000, index["time"]+12000, index["nextFundingTime"])
            if len(self.sources) == 5 and any(path.read_bytes() != raw for path, raw in self.sources[4]):
                return False
            if len(self.sources) >= 4 and self.sources[3] is not None:
                execution, packet = self.sources[3]
                if execution.polled is not packet:
                    return False
            _, book, tip, _ = snapshot(self.root / "journal.ndjson")
            nav = book["nav"]
            if (type(seq) is not int or type(until) is not int or self.decision.tzinfo is None
                    or seq != book["sequence"] or digest != tip or tip != (self.root / ".tip").read_text()
                    or self.review.at != datetime.fromtimestamp(nav["ms"] / 1000, UTC)
                    or nav["locked"] or any((self.root / name).exists() for name in ("halt", "continuity", ".line"))
                    or any(nav[k] != self.sample[k] for k in ("value", "ms", "born", "sure"))):
                return False
            with (self.root / ".writer").open("rb") as owner:
                try:
                    fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    at = self.decision.astimezone(UTC)
                    decision_ns = int(at.timestamp()) * 10**9 + at.microsecond * 1000
                    now = time_ns()
                    return (int(owner.read()) == until and (not self.sources or now < expires*1000000)
                            and self.review.at.date() == at.date()
                            and nav["ms"] * 1000000 <= decision_ns <= self.checked_ns <= now < until * 10**9)
        except Exception:
            pass
        return False


class LocalUsage:
    """同进程的模拟查单、挂单。无锁旁记，缺失只影响独立行情读取。"""

    def __init__(self):
        self.since = time_ns()//1000000
        self.events = ()
        self.pending = 0
        self.tip = None

    def observe(self, call, opening=False):
        def invoke(*args, **kwargs):
            if opening and kwargs.get("reduceOnly") is not False:
                return call(*args, **kwargs)
            self.pending += 1
            before, tip, receipt = time_ns()//1000000, self.tip, None
            try:
                receipt = call(*args, **kwargs)
                return receipt
            finally:
                try:
                    now = time_ns()//1000000
                    key = None
                    if opening:
                        if not receipt or not receipt.get("id") or not receipt.get("symbol"):
                            raise ValueError
                        key = receipt["symbol"].replace("/USDT:USDT", "USDT"), str(receipt["id"])
                    self.events = tuple(e for e in self.events if e[1] >= now-12000)+((before,now,tip,key),)
                except Exception:
                    self.since = time_ns()//1000000
                finally:
                    self.pending -= 1
        return invoke

    def delta(self, proof, stamp, now):
        if self.since >= stamp or self.pending:
            raise ValueError
        orders = {(o["symbol"], str(o["orderId"])) for o in proof["orders"]}
        added, calls = set(), 0
        for start, end, tip, key in self.events:
            if not start <= end <= now:
                raise ValueError
            if end < stamp:
                continue
            if key is not None:
                added.add(key)
            elif start >= stamp+1000 or tip == proof["tip"]:
                calls += 1
            else:
                # 头只有秒，同秒且不能证明查单晚于交付，不重扣，等新拍。
                raise ValueError
        return calls, len(added-orders)


class ReadWindow:
    local = None
    """只管独立公开客户端的预热，守护、小时退出和核号不取这把锁。"""

    def __init__(self, root):
        self.root = root
        self.limit = None
        self.ready = False
        path = root.parent / "public-read.sqlite"
        self.uri = path.absolute().as_uri()+"?mode=rw"
        try:
            with closing(sqlite3.connect(path, timeout=0)) as db, db:
                db.execute("CREATE TABLE IF NOT EXISTS reads(id INTEGER PRIMARY KEY, began, stamp, used, paid, prior)")
                # 新账不知启动前支出，本分钟不发预热。
                db.execute("INSERT OR IGNORE INTO reads VALUES(1,?,0,0,0,0)", (time_ns()//60000000000,))
            self.ready = True
        except sqlite3.Error:
            pass

    def limits(self, rows):
        self.limit = None
        try:
            cap, = [r["limit"] for r in rows if r["rateLimitType"] == "REQUEST_WEIGHT"
                    and r["interval"] == "MINUTE" and r["intervalNum"] == 1]
            if type(cap) is int and cap > 0:
                self.limit = cap
        except (KeyError, TypeError, ValueError):
            pass

    @staticmethod
    def exit_room(limit, pairs, seconds, planned, late=0, elapsed=60000, previous=()):
        # 最末轮内的查单可跨左界。Worker 对齐新小时还会再压缩一轮，撤单另算。
        if not (type(limit) is int and type(seconds) in (float, int) and seconds > 0 and pairs > 0):
            return False
        interval = min(5000, int(seconds*1000))
        if interval <= 0:
            return False
        reads = (60000 + interval - 1)//interval + 2
        # 完整留一拍、交收和两次重启。下个整点另读规则、校时与小时退出线，
        # 前后各一批分钟、标记、费率。不能用预留抵已预计的读取。
        fixed = 10*122 + (122+30+2*43) + (pairs+3) + 2*14
        cap = limit*3//4
        if fixed + (reads+1)*planned + late*6 > cap:
            return False
        # 首分钟还有上小时的查询和撤单。随后每六秒至多再支出一批公开预热。
        # 每段取尚未退出窗口的旧单查询上界，另计本小时新单的提交和核号。
        if elapsed < 60000 and previous:
            for left in range(elapsed//6000*6000, 60000, 6000):
                old = (60000-left+interval-1)//interval+3
                new = (left+6000+interval-1)//interval+2+6
                if (fixed + left//6000*14 + old*len(previous) + 6*sum(previous)
                        + new*planned > cap):
                    return False
        return True

    @staticmethod
    def warm_room(minute, elapsed, cost, carry):
        # 只扣增险用的分钟、费率及标记。退出小时线从不走 take。
        if minute % 60 == 59:
            return cost <= 14
        return minute % 60 != 0 or not carry or cost <= 14*(1+elapsed//6000)

    def take(self, cost, reserve=0):
        self.retry = None
        from ops.risk.beat import _last
        if not self.ready or self.limit is None:
            return False
        try:
            with closing(sqlite3.connect(self.uri, uri=True, timeout=0)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                began, previous, used, paid, prior = db.execute(
                    "SELECT began,stamp,used,paid,prior FROM reads WHERE id=1").fetchone()
                tip = (self.root/".tip").read_text()
                proof = _last(self.root, tip)
                stamp, counts = proof["balance"]["meter"]
                actual = counts["x-mbx-used-weight-1m"]
                observed, until = proof["observed"], proof["until"]
                now = time_ns()//1000000
                minute, elapsed = divmod(now, 60000)
                if (not all(type(x) is int and x >= 0 for x in (began, previous, used, paid, prior, actual,
                                                                     stamp, observed, until, cost, reserve))
                        or stamp%1000 or stamp < previous or not stamp <= now < until*1000
                        or now-stamp >= 12000 or not stamp-12000 <= observed <= min(now, stamp+999)
                        or not began < minute == stamp//60000 == observed//60000
                        or not isinstance(proof["orders"], list)
                        or tip != (self.root/".tip").read_text() or proof != _last(self.root,tip)):
                    return False
                if previous//60000 != minute:
                    prior = paid if previous//60000 == minute-1 else 0
                    used = paid = 0
                if actual < used:
                    return False
                # 剩余守护按每6秒122点、另留一拍和交收30点。逐号每5秒一次。
                # 两次启动各留规则和时间3点及40个小时。已扣分页不因新拍回执而释放。
                local = self.local
                events = local.events if local else ()
                extra, added = local.delta(proof, stamp, now) if local else (0, 0)
                # 费率和标记将供下一拍新挂一单，也预留它至分钟末的逐号核对。
                if local and not reserve and cost in (0, 1, 10):
                    added += 1
                left = 60000-elapsed
                future = (1+(left+5999)//6000)*122 + (len(proof["orders"])+added)*((left+4999)//5000) + 30 + 2*43
                cap = self.limit*3//4
                paced = min(cap, self.limit*(60000+3*elapsed)//240000)
                if local and not self.warm_room(minute, elapsed, paid+cost+reserve, getattr(local, "carry", False)):
                    return False
                allow = actual+extra+prior+paid+cost+reserve <= min(paced, cap-future)
                if local and (local.pending or local.events is not events or local.since >= stamp):
                    return False
                db.execute("UPDATE reads SET stamp=?,used=?,paid=?,prior=? WHERE id=1",
                           (stamp, actual, paid+(cost if allow else 0), prior))
                # 仅本地未扣费。下一次六秒边界若能覆盖，留给后台重新核验一次。
                edge = now + 6000-elapsed%6000
                if (not allow and cost == 10 and not reserve and local
                        and edge < min(stamp+6000, until*1000, (minute+1)*60000)
                        and actual+extra+prior+paid+cost <= min(paced, cap-future+122)):
                    retry = (edge, tip)
                else:
                    retry = None
            self.retry = retry
            return allow
        except (OSError, ValueError, KeyError, TypeError, sqlite3.Error):
            return False


@contextmanager
def public_history(hour, cache, token):
    from freqtrade.exchange.binance import Binance
    from ops.risk.nav import encode, replace_file

    reader = Binance(dict(dry_run=True, trading_mode="futures", margin_mode="isolated", runmode=RunMode.DRY_RUN,
                          exchange=dict(name="binance", only_from_ccxt=True, enable_ws=False,
                                        _ft_has_params={"ohlcv_candle_limit_per_timeframe": {"1h": 2}})),
                     validate=False, load_leverage_tiers=False)
    try:
        window = limits = None
        api = reader._api_async
        original = getattr(api, "fapiPublicGetExchangeInfo", None)
        async def rules(*args, **kwargs):
            nonlocal limits
            result = await original(*args, **kwargs)
            limits = result.get("rateLimits") if isinstance(result, dict) else None
            return result
        if original is not None:
            api.fapiPublicGetExchangeInfo = rules
        try:
            reader.reload_markets(True, load_leverage_tiers=False)
        finally:
            if original is not None:
                api.fapiPublicGetExchangeInfo = original
        from user_data import DeepBid

        snapshot = None

        def current():
            nonlocal snapshot
            if not token:
                return False
            try:
                from user_data.bid_months import published_months
                verified = published_months(hour, cache.parent, token)
            except (ImportError, OSError, ValueError):
                return False
            if snapshot is None:
                snapshot = verified
            return bool(snapshot) and snapshot == verified

        def debit(cost, reserve=0):
            nonlocal window
            debit.deferred = debit.retry = None
            if not hour <= time_ns()//1000000 < hour+3600000 or not current():
                return False
            if window is None:
                window = ReadWindow(cache.parent/"risk")
                window.limits(limits)
                window.local = getattr(reader, "local_usage", None)
                if window.local is not None:
                    window.local.request_limit = (hour, window.limit)
            if window.take(cost, reserve):
                return True
            if window.ready and window.limit:
                debit.deferred = time_ns()//1000000
                debit.retry = getattr(window, "retry", None)
            return False

        reader.read_debit = reader._api.read_debit = debit

        @lru_cache(None)
        def board(first):
            month = first.strftime("%Y-%m")
            names, rows, starts = snapshot[month]
            if not isinstance(starts, dict) or set(names) != set(starts) or len(set(names)) != len(names):
                raise ValueError
            amounts, spans = {}, {}
            for name, stamp, state, begin, end, total, source in rows:
                if stamp != month or state != "已核" or name in amounts or source != "1h":
                    raise ValueError
                amounts[name] = total
                spans[name] = (begin, end, starts[name])
            selected = DeepBid.pool(amounts)
            if set(names) != set(amounts) or len(selected) != 40:
                raise ValueError
            return {name:spans[name] for name in selected}

        @lru_cache(None)
        def start(pair):
            # 只认已结束自然月的历史全目录，向前核至上次落榜或上市。
            info = reader.markets[pair]["info"]
            born = pd.Timestamp(info["onboardDate"], unit="ms", tz="UTC")
            now = pd.Timestamp(hour, unit="ms", tz="UTC").normalize().replace(day=1)
            if info["status"] != "TRADING" or not pair.endswith("/USDT:USDT") or not born.ceil("h") < now:
                raise ValueError
            name = pair.removesuffix("/USDT:USDT")+"USDT"
            if info["symbol"] != name:
                raise ValueError
            first = now-pd.offsets.MonthBegin()
            stamped = None
            while True:
                span = board(first).get(name)
                if span is None:
                    if stamped is None:
                        raise ValueError
                    break
                lo, hi, warm = map(pd.Timestamp, span)
                if (lo != max(first, born.floor("h")) or hi != first+pd.offsets.MonthBegin()-HOUR
                        or warm != warm.floor("h") or warm < born.floor("h") or warm > lo):
                    raise ValueError
                # 月度原件可能包含上市第一根不足小时的小时线，分钟预热从下一整点起。
                origin = max(warm, born.ceil("h"))
                if stamped is not None and stamped != origin:
                    raise ValueError
                stamped = origin
                begin = max(first, born.ceil("h"))
                if born >= first:
                    break
                first -= pd.offsets.MonthBegin()
            if stamped != begin:
                raise ValueError
            return begin

        def filename(pair):
            return cache / (sha256(pair.encode()).hexdigest()+".json")

        pending = {}

        def flush():
            for path, body in pending.items():
                try:
                    replace_file(path, body)
                except Exception:
                    continue

        def hourly(pair, get):
            import math, os, stat
            then = hour - 3600000
            stamp = pd.Timestamp(then, unit="ms", tz="UTC")
            columns = ["open", "high", "low", "close", "volume"]
            store = cache.parent / "closed-hour"
            path = store / (sha256(pair.encode()).hexdigest()+".json")
            def valid(values):
                o, h, l, c, v = values
                return (all(type(x) is float and math.isfinite(x) for x in values)
                        and 0 < l <= min(o, c) <= max(o, c) <= h and v >= 0)
            def identity():
                info = reader.markets[pair]["info"]
                if info["status"] != "TRADING" or int(info["onboardDate"]) > then:
                    raise ValueError
                return ["binance-usdm/klines/1h/v1", pair, info["symbol"], int(info["onboardDate"]), then, hour]
            def private(s):
                return s.st_uid == os.getuid() and not s.st_mode & 0o077
            try:
                store.mkdir(mode=0o700, exist_ok=True)
                st = store.lstat()
                if not stat.S_ISDIR(st.st_mode) or not private(st):
                    raise ValueError
                key = identity()
            except Exception:
                return get(pair, "1h", then, CandleType.FUTURES, until_ms=hour)
            try:
                fd = os.open(path, os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW)
                with os.fdopen(fd, "rb") as file:
                    st = os.fstat(fd)
                    if not stat.S_ISREG(st.st_mode) or not private(st) or st.st_nlink != 1 or st.st_size > 4096:
                        raise ValueError
                    record, digest = json.loads(file.read(4097))
                source, values = record
                if (source == key and valid(values) and sha256(encode(record)).hexdigest() == digest):
                    return pd.DataFrame([[stamp, *values]], columns=["date", *columns])
            except Exception:
                pass
            base = get(pair, "1h", then, CandleType.FUTURES, until_ms=hour)
            try:
                if list(base.date) == [stamp] and list(base.columns) == ["date", *columns]:
                    values = base[columns].values.tolist()[0]
                    if valid(values):
                        record = [key, values]
                        pending[path] = encode([record, sha256(encode(record)).hexdigest()])
            except Exception:
                pass
            return base

        class History:
            closed = staticmethod(hourly)
            flush_hours = staticmethod(flush)
            confirmed = staticmethod(current)

            def __getitem__(self, pair):
                if not current():
                    raise ValueError
                born = start(pair)
                path = filename(pair)
                cols = ["close", "low", "volume", "open"]
                idx = pd.date_range(born, pd.Timestamp(hour, unit="ms", tz="UTC"), freq="min", inclusive="left")
                data = []
                if path.is_file():
                    body = json.loads(path.read_bytes())
                    record = body["record"]
                    if (body["digest"] != sha256(encode(record)).hexdigest() or record["pair"] != pair
                            or record["first"] != born.isoformat() or len(record["rows"]) > len(idx)):
                        raise ValueError
                    data = record["rows"][:len(idx)-1]
                return born, pd.DataFrame(data, columns=cols, index=idx[:len(data)], dtype=float)

            def save(self, pair, group):
                a = group[pair, "1m", CandleType.FUTURES].set_index("date")
                b = group[pair, "1m", CandleType.MARK].set_index("date")
                rows = a[["close","low","volume"]].join(b["open"])
                if rows.isna().any().any() or not (rows.low.gt(0) & rows.volume.ge(0)).all():
                    raise ValueError
                record = dict(pair=pair, first=start(pair).isoformat(), rows=rows.values.tolist())
                cache.mkdir(exist_ok=True)
                replace_file(filename(pair), encode(dict(record=record,digest=sha256(encode(record)).hexdigest())))

        yield reader, History()
    finally:
        reader.close()


class BidWindows:
    """离线专用。独立历史客户端在取数线程内开关，主循环不等它。"""

    def __init__(self, source, claimed, root, seconds):
        self.root, self.seconds = root, seconds
        self.claimed = claimed
        self.source, self.hour, self.task = source, None, None
        self.frames = {}
        self.ready = SimpleQueue()

    @staticmethod
    def newer(root, paused):
        # 只用新拍唤醒，实际取数仍逐次核月榜、同分钟用量和预扣。
        from ops.risk.beat import _last
        try:
            observed = _last(root, (root/".tip").read_text())["observed"]
            return type(observed) is int and paused < observed <= time_ns()//1000000
        except (OSError, LookupError, ValueError):
            return False

    @staticmethod
    def rates(api, root, hour, seconds, pairs=(), claimed=(), prepare=None):
        """复用独立行情客户端。批次只交给实收后的第一拍，费率失败不影响已交出的退出行情。"""
        from ops.risk.beat import _last, save

        until = hour + min(seconds or 3600, 3600)*1000
        def clock():
            return time_ns()//1000000

        end = datetime.fromtimestamp(hour//1000, UTC)
        paused = None
        while hour <= clock() < until:
            if paused is not None and not BidWindows.newer(root, paused):
                sleep(.2)
                continue
            paused = None
            if prepare is not None:
                ready, waiting = prepare()
                if not ready:
                    if waiting is None:
                        return
                    paused = waiting
                    continue
            # 占用可能尚未发送。只在本小时全名单都已受理时停取，不影响下一小时或退出行情。
            if pairs and all((p, end) in claimed for p in pairs):
                try:
                    path = (root.parent/"deepbid-sim.sqlite3").resolve(strict=True)
                    with closing(sqlite3.connect(path.as_uri()+"?mode=ro", uri=True, timeout=0)) as db:
                        if set(pairs) <= {p for p, in db.execute("SELECT pair FROM bid_accept WHERE hour=?", (hour//1000,))}:
                            return
                except (OSError, sqlite3.Error):
                    pass
            sent = clock()
            if not hour <= sent < until:
                return
            debit = getattr(api, "read_debit", None)
            if debit is not None and not debit(10):
                paused = getattr(debit, "deferred", None)
                if type(paused) is not int:
                    return
                retry = getattr(debit, "retry", None)
                if not retry or retry[0] >= until:
                    continue
                edge, tip = retry
                while sent <= clock() < edge and not BidWindows.newer(root, paused):
                    sleep(min(.2, max(0, edge-clock())/1000))
                sent = clock()
                if not edge <= sent < until or (root/".tip").read_text() != tip or not debit(10):
                    continue
                paused = None
            fees = api.fapiPublicGetFundingInfo()
            fee = clock()
            if not sent <= fee < min(sent+12000, until):
                return
            mark = clock()
            if debit is not None and not debit(0):
                paused = getattr(debit, "deferred", None)
                if type(paused) is not int:
                    return
                continue
            indices = api.fapiPublicGetPremiumIndex()
            received = clock()
            if not fee <= mark <= received < min(sent+12000, until):
                return
            # 若下一拍还没覆盖实收时间就等，拍号与时刻只写一次。
            bound = False
            while received <= (now := clock()) < min(sent+12000, until):
                if not bound:
                    try:
                        tip = (root/".tip").read_text()
                        daily = _last(root, tip)["balance"]["daily"]
                        if daily is None:
                            break
                        ms = daily["now"]["ms"]
                    except (OSError, LookupError, ValueError):
                        ms = None
                    if ms is not None and received <= ms <= now:
                        save(root.parent/".deepbid-rates", dict(tip=tip, ms=ms, timing=[sent,fee,mark,received],
                                                        fundingInfo=fees, premiumIndex=indices))
                        bound = True
                if bound and now >= sent+6000:
                    break
                sleep(.2)

    class Refused(Exception):
        pass

    @staticmethod
    @contextmanager
    def pages(reader):
        # 原生分页已并发排队，重试也会再次进入限速队列。只管本次取数的独立客户端。
        import ccxt
        from urllib.parse import parse_qs, urlsplit

        api = getattr(reader, "_api_async", None)
        if api is None:
            yield
            return
        send = api.fetch
        inherited = "fetch" not in vars(api)
        refused = False

        async def fetch(url, *args, **kwargs):
            nonlocal refused
            if urlsplit(url).path not in ("/fapi/v1/klines", "/fapi/v1/markPriceKlines"):
                return await send(url, *args, **kwargs)
            if refused:
                raise BidWindows.Refused
            debit = getattr(reader, "read_debit", None)
            if debit is not None:
                query = parse_qs(urlsplit(url).query)
                if query.get("interval") != ["1h"] and (query.get("limit") != ["499"] or not debit(2, 10)):
                    raise ValueError
            try:
                return await send(url, *args, **kwargs)
            except (ccxt.DDoSProtection, ccxt.RateLimitExceeded, ccxt.ExchangeNotAvailable, ccxt.ExchangeError):
                refused = True
                raise BidWindows.Refused from None

        api.fetch = fetch
        try:
            yield
        finally:
            if inherited:
                del api.fetch
            else:
                api.fetch = send

    @staticmethod
    def collect(source, hour, pairs, ready, claimed, root=None, seconds=None, exits=None):
        from ccxt import RequestTimeout
        from itertools import product

        frames = {}
        end = pd.Timestamp(hour, unit="ms", tz="UTC")
        prior = tuple(claimed)
        try:
            # source 交付已核的逐币原起点与连续前缀。原生实时缓存会自行补平缺根。
            pending = {}
            def pull(jobs):
                previous = set(pending)
                pending.clear()
                get = reader.get_historic_ohlcv
                # 所有币的退出先读，分钟补页和月榜核实不得占住后面的退出。
                debit = getattr(reader, "read_debit", None)
                next_round = None
                for timeframe, pair in jobs:
                    if next_round is not None and (pair, "1h", CandleType.FUTURES) in frames:
                        pending[pair] = next_round
                        continue
                    try:
                        key = pair, "1h", CandleType.FUTURES
                        if timeframe == "1h":
                            base = (history.closed(pair, get) if hasattr(history, "closed") else
                                    get(pair, "1h", hour-3600000, CandleType.FUTURES, until_ms=hour))
                            if list(base.date) == [end-HOUR]:
                                frames[key] = base.copy()
                                if exits is not None:
                                    exits[pair] = frames[key]
                            continue
                        if key not in frames:
                            continue
                        if debit is not None and not debit(0, 14):
                            continue
                        start, prefix = history[pair]
                        if start != start.floor("h") or not start < end:
                            continue
                        index = pd.date_range(start, end, freq="min", inclusive="left")
                        n = len(prefix)
                        if n >= len(index) or not prefix.index.equals(index[:n]):
                            continue
                        until = hour
                        if debit is not None:
                            remaining = len(index)-n
                            pages = (remaining+498)//499
                            # 只给可续读缓存缩短批次。两种分钟线仍逐页预留，退出与费率优先。
                            resumable = hasattr(history, "save") and {"low", "volume"} <= set(prefix)
                            if resumable:
                                # 实测每页约100毫秒。双路各25页约5秒，给六秒守护留一秒。
                                pages = min(25, pages)
                            while pages and not debit(0, 4*pages+10):
                                if not resumable or type(getattr(debit, "deferred", None)) is not int:
                                    pages = 0
                                    break
                                pages //= 2
                            if not pages:
                                continue
                            # Freqtrade 每批丢弃末根，最后一页至多留498根。
                            if resumable and remaining >= pages*499:
                                until = int(index[n+pages*499-1].timestamp()*1000)
                                index = index[:n+pages*499-1]
                        group = {}
                        for kind, field in ((CandleType.FUTURES, "close"), (CandleType.MARK, "open")):
                            # 原有分钟请求覆盖已挂期间，读到的重叠部分先和已有收盘价核对。
                            offset = n
                            if kind == CandleType.FUTURES and not {"low", "volume"} <= set(prefix):
                                first = min((t for p, t in prior if p == pair), default=end)
                                offset = min(n, index.searchsorted(first))
                            tail = get(pair, "1m", int(index[offset].timestamp()*1000), kind, until_ms=until).set_index("date")
                            # 原生按页取整，续读可能附带整点后的新根。只用原目标区间，仍逐根核齐。
                            tail = tail.loc[tail.index < pd.Timestamp(until, unit="ms", tz="UTC")]
                            if (not tail.index.equals(index[offset:])
                                    or not tail[field].iloc[:n-offset].eq(prefix[field].iloc[offset:]).all()):
                                break
                            frame = pd.concat([prefix.iloc[:offset], tail])
                            values = frame[field]
                            if values.isna().any() or not (values.gt(0) & values.lt(float("inf"))).all():
                                break
                            fields = [field]
                            if kind == CandleType.FUTURES and {"low", "volume"} <= set(frame):
                                fields += ["low", "volume"]
                            group[pair, "1m", kind] = frame[fields].rename_axis("date").reset_index()
                        else:
                            if hasattr(history, "save"):
                                history.save(pair, group)
                            if until != hour:
                                next_round = pending[pair] = time_ns()//1000000
                                continue
                            frames.update(group)
                            # 每批费率能供一拍。先把已齐的一币交给原生，别让后续分页抢走这一拍。
                            if root and debit is not None:
                                next_round = time_ns()//1000000
                    except (TemporaryError, BidWindows.Refused) as exc:
                        # 原生会把限流和超时都包装为 TemporaryError。只在能确认超时时继续。
                        if not isinstance(exc, DDosProtection) and isinstance(exc.__cause__, (TimeoutError, RequestTimeout)):
                            continue
                        ready.put((hour, {k: v for k, v in frames.items() if k[1] == "1h"}))
                        raise
                    except (LookupError, ValueError, TypeError, ArithmeticError, OSError):
                        continue
                    finally:
                        paused = getattr(debit, "deferred", None)
                        if (timeframe == "1m" and type(paused) is int and key in frames
                                and (pair, "1m", CandleType.FUTURES) not in frames):
                            pending[pair] = paused
                if hasattr(history, "confirmed") and not history.confirmed():
                    ready.put((hour, {k: v for k, v in frames.items() if k[1] == "1h"}))
                    raise ValueError
                # 原生只分析一次。待补币的小时线先供退出，补齐后再交分析。
                if not previous or previous != pending.keys():
                    ready.put((hour, {k: v for k, v in frames.items() if k[0] not in pending}))

            def prepare():
                if pending and BidWindows.newer(root, max(pending.values())):
                    pull(product(("1m",), tuple(pending)))
                if getattr(reader, "read_debit", None) is not None:
                    # 日损缺拍时只续公开分钟。下一拍仍先走原预扣，不取无法绑定的费率。
                    from ops.risk.beat import _last
                    try:
                        packet = _last(root, (root/".tip").read_text())
                        if packet["balance"]["daily"] is None:
                            return False, packet["observed"]
                        check = getattr(reader, "check_refusal", None)
                        if check is not None:
                            check(packet, reader.read_debit)
                    except (OSError, LookupError, ValueError):
                        return False, time_ns()//1000000
                return any(k[1] == "1m" for k in frames), max(pending.values(), default=None)

            with source(hour) as (reader, history), BidWindows.pages(reader):
                pull(product(("1h", "1m"), pairs))
                if hasattr(history, "flush_hours"):
                    try:
                        Thread(target=history.flush_hours, daemon=True).start()
                    except RuntimeError:
                        pass
                if root and (pending or any(k[1] == "1m" for k in frames)):
                    BidWindows.rates(reader._api, root, hour, seconds, pairs, claimed, prepare)
        except Exception:
            return

    def refresh(self, pairlist, helping_pairs=None):
        hour = time_ns() // 3600000000000 * 3600000
        if self.hour != hour:
            self.frames = {}
        if not self.ready.empty():
            stamp, frames = self.ready.get_nowait()
            if stamp == hour:
                self.frames = frames
        if self.task and self.task.is_alive():
            return
        if self.hour is None or hour > self.hour:
            self.hour = hour
            self.exits = {}
            try:
                pairs = tuple(dict.fromkeys(p for p, _, _ in pairlist))
                self.task = Thread(target=self.collect, args=(self.source, hour, pairs, self.ready, self.claimed,
                                                                       self.root, self.seconds, self.exits), daemon=True)
                self.task.start()
            except Exception:
                self.frames = {}

    def ohlcv(self, pair, timeframe=None, copy=True, candle_type=""):
        frame = self.frames.get((pair, timeframe, candle_type or CandleType.FUTURES))
        return pd.DataFrame() if frame is None else frame.copy()


class OfflineBid(NativeBid, BouncePair):
    """原生加载时只接受合成试验的配置。"""

    simulation_modes = (RunMode.BACKTEST, RunMode.DRY_RUN)

    def ft_bot_start(self, **kwargs):
        super().ft_bot_start(**kwargs)
        if self.config["runmode"] != RunMode.DRY_RUN:
            return
        # Freqtrade 2026.11没有公开的部分成交事件或 bot 引用。只认这次启动的同一个实例。
        bot = self.dp._DataProvider__rpc._rpc._freqtrade
        if bot.strategy is not self or bot.dataprovider is not self.dp:
            raise ValueError("当前实例无法核对")
        self.execution = BidExecution(bot)
        cache = Path(self.config["user_data_dir"])/"public-minutes"

        try:
            from user_data.bid_months import begin_months
            token = begin_months(cache.parent)
        except (ImportError, OSError, ValueError):
            token = None

        usage = self.execution.usage = LocalUsage()
        exchange = getattr(bot, "exchange", None)
        if callable(getattr(exchange, "fetch_order", None)) and callable(getattr(exchange, "create_order", None)):
            exchange.fetch_order = usage.observe(exchange.fetch_order)
            exchange.create_order = usage.observe(exchange.create_order, opening=True)
        else:
            usage.pending = 1

        @contextmanager
        def source(hour):
            with public_history(hour, cache, token) as (reader, history):
                usage.carry = any(int(dt.timestamp()) == hour//1000-3600 for _, dt in self.claimed)
                reader.local_usage = usage
                reader.check_refusal = self.execution.check_refusal
                yield reader, history

        self._windows = BidWindows(source, self.claimed, cache.parent/"risk", self.ignore_buying_expired_candle_after)
        self.dp.refresh, self.dp.ohlcv = self._windows.refresh, self._windows.ohlcv
        self._crossed = {}
        self.journal = self._start_ms = None
        self._pending = True
        try:
            # 发单前交易库还没有 Trade。同库记占用会和保护退出争写锁，模拟单独记。
            path = Path(self.config["user_data_dir"]) / "deepbid-sim.sqlite3"
            with closing(sqlite3.connect(path, timeout=0)) as db, db:
                db.execute("""CREATE TABLE IF NOT EXISTS intent (
                    pair TEXT, hour INTEGER, principal TEXT, loss TEXT, PRIMARY KEY(pair, hour))""")
                db.execute("""CREATE TABLE IF NOT EXISTS bid_unsent (
                    pair TEXT,hour INTEGER,digest TEXT,stage TEXT,PRIMARY KEY(pair,hour))""")
                db.execute("""CREATE TABLE IF NOT EXISTS bid_accept (
                    pair TEXT, oid TEXT, stamp INTEGER, hour INTEGER, digest TEXT,
                    PRIMARY KEY(pair,oid), UNIQUE(pair,hour))""")
                db.execute("""CREATE TABLE IF NOT EXISTS bid_client (
                    pair TEXT, hour INTEGER, digest TEXT, client TEXT UNIQUE, oid TEXT, stamp INTEGER,
                    PRIMARY KEY(pair,hour), UNIQUE(pair,oid))""")
                db.execute("""CREATE TABLE IF NOT EXISTS bid_receipt (
                    pair TEXT,hour INTEGER,oid TEXT,client TEXT,price TEXT,amount TEXT,PRIMARY KEY(pair,hour))""")
                db.execute("""CREATE TABLE IF NOT EXISTS bid_empty (
                    pair TEXT,hour INTEGER,oid TEXT,status TEXT,ended INTEGER,PRIMARY KEY(pair,hour))""")
                db.execute("""CREATE TABLE IF NOT EXISTS bid_refusal (
                    pair TEXT,hour INTEGER,seq INTEGER,data BLOB,hash TEXT,PRIMARY KEY(pair,hour,seq))""")
                db.execute("CREATE TABLE IF NOT EXISTS bid_object (hash TEXT PRIMARY KEY,data BLOB)")
                db.execute("""CREATE TABLE IF NOT EXISTS bid_context (
                    pair TEXT,hour INTEGER,digest TEXT,root TEXT,PRIMARY KEY(pair,hour))""")
                db.execute("CREATE TABLE IF NOT EXISTS bid_stop (id INTEGER PRIMARY KEY)")
                if db.execute("SELECT 1 FROM bid_stop").fetchone():
                    self.withdrawn = True
                active, seen = {}, set()
                for pair, hour, cash, loss in db.execute("SELECT * FROM intent"):
                    key = pair, datetime.fromtimestamp(hour, UTC)
                    seen.add(key)
                    if cash is not None or loss is not None:
                        active[key] = Exposure(Fraction(cash), Fraction(loss))
                # 事前给定 UTC 日界。原库已有决定时，不许由剩下的行情反推起点。
                db.execute("CREATE TABLE IF NOT EXISTS bid_start (id INTEGER PRIMARY KEY, ms INTEGER NOT NULL)")
                start = self.config["撤下"].get("DeepBid", {}).get("试用起点UTC毫秒")
                if type(start) is int and start >= 0 and start % 86400000 == 0:
                    db.execute("""INSERT OR IGNORE INTO bid_start SELECT 1,?
                                  WHERE NOT EXISTS (SELECT 1 FROM intent)""", (start,))
                    if db.execute("SELECT ms FROM bid_start WHERE id=1").fetchone() == (start,):
                        self._start_ms = start
                unresolved = """SELECT pair,hour,c.digest,c.client,c.oid,c.stamp FROM intent
                                LEFT JOIN bid_client c USING(pair,hour) LEFT JOIN bid_accept a USING(pair,hour)
                                WHERE principal IS NOT NULL AND a.oid IS NULL"""
                pending = db.execute(unresolved).fetchall()
            self.claimed.update(seen)
            self.reserved, self.journal = active, path
            self._pending = bool(pending)
            for pair in {r[0] for r in pending}:
                try:
                    key, = [r[1:] for r in pending if r[0] == pair]
                    from freqtrade.exchange.binance import Binance
                    source = bot.exchange
                    if not isinstance(source, Binance):
                        source = getattr(source, "bid_recovery", {}).get(pair, source)
                    self.execution.recover(pair, key, source)
                except Exception:
                    continue  # 本币仍未核销，不挡其他仓的保护。
            if pending:
                with self.execution.decision_db() as db:
                    self._pending = db.execute(unresolved).fetchone() is not None
        except Exception:
            self.budget = None  # 启动和保护照常，缺账不接新单。

    def record(self, active, finished, *, unsent=False):
        if self.journal is None:
            return False
        try:
            with closing(sqlite3.connect(self.journal, timeout=0)) as db, db:
                for pair, when in (active.keys() | finished) - self.claimed:
                    cost = active.get((pair, when))
                    cash, loss = (str(cost.principal), str(cost.loss)) if cost else (None, None)
                    db.execute("INSERT INTO intent VALUES (?,?,?,?)", (pair, int(when.timestamp()), cash, loss))
                for pair, when in self.reserved.keys() & finished:
                    if unsent:
                        # 只在本次本地许可明确拒绝时，同事务留下未交传输的证据。没有回音不走这里。
                        if db.execute("""INSERT INTO bid_unsent
                                SELECT pair,hour,digest,? FROM bid_quote JOIN intent USING(pair,hour)
                                WHERE pair=? AND hour=? AND principal IS NOT NULL AND loss IS NOT NULL
                                AND NOT EXISTS (SELECT 1 FROM bid_client c WHERE c.pair=intent.pair AND c.hour=intent.hour)""",
                                (unsent, pair, int(when.timestamp()))).rowcount != 1:
                            raise ValueError
                    if not unsent and db.execute("""SELECT 1 FROM bid_client c LEFT JOIN bid_accept a
                            USING(pair,hour) WHERE c.pair=? AND c.hour=? AND a.oid IS NULL""",
                            (pair, int(when.timestamp()))).fetchone():
                        raise ValueError
                    updated = db.execute("UPDATE intent SET principal=NULL, loss=NULL WHERE pair=? AND hour=?",
                                         (pair, int(when.timestamp())))
                    if updated.rowcount != 1:
                        raise ValueError
            return True
        except Exception:
            # 写入结果不明，不再用本进程的旧账，重启读回后再核。
            self.budget = self.journal = None
            return False

    _daily = None
    _start_ms = None

    def daily_pairs(self, root, tip, capture=None):
        start = self.config["撤下"]["DeepBid"]["试用起点UTC毫秒"]
        if type(start) is not int or start != self._start_ms:
            raise ValueError
        with closing(sqlite3.connect(self.journal.resolve().as_uri()+"?mode=ro", uri=True, timeout=0)) as db:
            if db.execute("SELECT ms FROM bid_start WHERE id=1").fetchone() != (start,):
                raise ValueError
        return nav_pairs(root, tip, start, capture)

    def daily_current(self):
        try:
            root, tip, pairs, review = self._daily
            return self.review is review and self.daily_pairs(root, tip) == pairs
        except Exception:
            return False

    _save_stop = False

    def remember_stop(self):
        self.withdrawn = True
        if self.config["runmode"] == RunMode.DRY_RUN and self.journal is not None:
            try:
                with closing(sqlite3.connect(self.journal, timeout=0)) as db, db:
                    db.execute("INSERT OR IGNORE INTO bid_stop VALUES (1)")
            except sqlite3.Error:
                self._save_stop = True  # 下轮再记，撤余单和退出不等写库。
            else:
                self._save_stop = False

    def check_day(self, root, tip, capture=None):
        pairs = self.daily_pairs(root, tip, capture)
        lowest, _ = PaidHistory(root, {}, [], pairs).daily_loss()
        if not self.withdrawn and lowest < -self.config["撤下"]["DeepBid"]["日亏基点"]:
            self.remember_stop()
        return pairs

    def bot_loop_start(self, current_time, **kwargs):
        if getattr(self, "execution", None) is not None:
            self.execution.polled = None
            if (self.config["runmode"] == RunMode.DRY_RUN and self.entry_evidence is None
                    and self._gate is None):
                self.monitor_local_gate(self)
        super().bot_loop_start(current_time, **kwargs)
        if self._save_stop:
            self.remember_stop()
        if self.config["runmode"] == RunMode.DRY_RUN and not self.withdrawn:
            # 已挂但没有新信号时也要看日损，不等跨日持仓结清。
            try:
                root = Path(self.config["user_data_dir"]) / "risk"
                self.check_day(root, (root / ".tip").read_text())
            except (LookupError, TypeError, ValueError, ArithmeticError, OSError, AttributeError, sqlite3.Error):
                pass

    def load_review(self, evidence, capture=None):
        """读取本拍已核交收与撤下汇总。旧许可不沿用。"""
        self.review = self._daily = None
        try:
            if isinstance(evidence, PaidHistory):
                if self.config["runmode"] == RunMode.DRY_RUN:
                    root = evidence.root
                    base = Path(self.config["user_data_dir"])
                    if root != base / "risk" and (self._gate is not None or root != base):
                        return
                    tip = (root / ".tip").read_text()
                    pairs = self.check_day(root, tip, capture)
                    evidence.check_acceptance(self.journal)
                    if pairs[-1][1] != evidence.nav[-1][1]:
                        return
                    self.review = evidence._replace(nav=pairs).review(self.config["撤下"]["DeepBid"], capture)
                    self._daily = root, tip, pairs, self.review
                else:
                    if evidence.daily_loss()[0] < -self.config["撤下"]["DeepBid"]["日亏基点"]:
                        self.remember_stop()
                    self.review = evidence.review(self.config["撤下"]["DeepBid"])
                if self.review.stopped and not self.withdrawn:
                    self.remember_stop()
                return
            e = evidence
            if e["tag"] == "DeepBid" and e["checked"] is True:
                self.review = Review(e["at"], e["days"], Fraction(e["sum_bp"]), e["expected"],
                                     e["miss"], Fraction(e["day_bp"]), e["latched"])
        except (LookupError, TypeError, ValueError, ArithmeticError, OSError, AttributeError, sqlite3.Error):
            return

    entry_evidence = None
    _checking = None
    _checked = None
    _gate = None
    _facts = None

    def save_context(self, db, row):
        """只在送前同拍复核后封存。报价、客户号和证据同一事务，重复旧单只存一次。"""
        from ops.risk.nav import encode
        beat, facts = self._checked, self._facts
        if (not facts or not facts.get("final_ns") or beat.pair != row["pair"]
                or beat.decision != row["decision"] or self.withdrawn or self._pending):
            raise ValueError
        objects = {}

        def store(item):
            data = encode(item)
            digest = sha256(data).hexdigest()
            objects[digest] = data
            return digest

        root = store(dict(version=1, pair=beat.pair, hour=row["hour"], digest=row["digest"],
                          decision=beat.decision.isoformat(), checked_ns=beat.checked_ns, final_ns=facts["final_ns"],
                          guard=beat.guard, rule=facts["rule"], withdrawn=self.withdrawn, pending=self._pending,
                          daily=facts["daily"], trades=list(map(store, facts["trades"])), orders=list(map(store, facts["orders"]))))
        db.executemany("INSERT OR IGNORE INTO bid_object VALUES (?,?)", objects.items())
        db.execute("INSERT INTO bid_context VALUES (?,?,?,?)", (beat.pair, row["hour"], row["digest"], root))

    def monitor_local_gate(self, gate):
        """只接演练送出前的两次本地许可，不按异常类型或回执猜有没有发出。"""
        if (self.config["runmode"] != RunMode.DRY_RUN or self.config["dry_run"] is not True
                or gate.config.get("dry_run") is not True or self._gate is not None):
            raise ValueError("只允许一次离线接入")

        def check(entry=None, tag=None, pair=None, at=None):
            current, self._checking = self._checking, None
            if current is None:
                return False
            key, stamp, final = current
            if final:
                if entry != (key[0], "long", stamp, "DeepBid"):
                    return False
            elif entry is not None or (pair, tag, at) != (key[0], "DeepBid", stamp):
                return False
            ok = ((gate is not self or self._trial("DeepBid", key[0], stamp))
                  and BouncePair._permitted(gate, entry, tag, pair, at))
            if ok is True and self._daily is not None and not self.daily_current():
                ok = False
            if ok is True and self._checked is not None and not self._checked.current():
                ok = False
            if ok is True and final and self._facts is not None:
                self._facts["final_ns"] = time_ns()
            if ok is True and not final:
                self._checking = key, stamp, True
            elif ok is False:
                # 本次调用还没把控制权交给传输。只核销当前占用，决定仍然留在 claimed。
                self.budget = None
                if self.record({}, {key}, unsent="final" if final else "first"):
                    self.reserved.pop(key, None)
                    # 只有原生初核尚未交给传输且恰好换拍，才留本进程的未发证据。重启不猜。
                    beat = self._checked
                    if not final and beat and self.execution.observing and self.execution.confirmed == (*key, stamp):
                        try:
                            if (beat.root/".tip").read_text() != beat.guard[1]:
                                self._crossed[pair] = self.bids[pair], beat
                        except OSError:
                            pass
            return ok is True

        self._gate = gate
        gate._permitted = check

    def retire_unsent(self, pair, amount):
        bid, before = self._crossed[pair]
        now, key = self._checked, (pair, bid.hour)
        if (not self.execution.observing or not now or self.bids[pair] != bid
                or now.guard[0] <= before.guard[0] or now.sample["born"] != before.sample["born"]
                or now.sample["ms"] <= before.sample["ms"] or not before.decision < now.decision < bid.hour + HOUR
                or key in self.reserved or not self._trial("DeepBid", pair, now.decision)):
            return
        row = self.read_quote(self.journal, *key)
        if (not row or row["decision"] != before.decision or Decimal(row["requested"]) != Decimal(str(amount))):
            return
        with self.execution.decision_db() as db:
            k = pair, row["hour"]
            if any(db.execute(f"SELECT 1 FROM {table} WHERE pair=? AND hour=?", k).fetchone()
                   for table in ("bid_client", "bid_accept", "remote.issued")):
                return
            if (db.execute("DELETE FROM bid_unsent WHERE pair=? AND hour=? AND digest=? AND stage='first'",
                           (*k,row["digest"])).rowcount != 1
                    or db.execute("DELETE FROM intent WHERE pair=? AND hour=? AND principal IS NULL AND loss IS NULL", k).rowcount != 1
                    or db.execute("DELETE FROM bid_quote WHERE pair=? AND hour=? AND digest=?", (*k, row["digest"])).rowcount != 1):
                raise ValueError
        del self._crossed[pair]
        self.claimed.remove(key)

    def paid_orders(self, root, snap, at, trades, issued):
        """沿交易库逐号取原件。缺交收、缺部分成交撤余终态或先后无从核对时，不续挂。"""
        closed, files, proofs, times = {}, [], {}, set()
        for trade in trades:
            if trade["is_open"] is not False or trade["enter_tag"] != "DeepBid":
                continue
            n = trade["trade_id"]
            if type(n) is not int or n <= 0 or n in proofs:
                raise ValueError
            for suffix in ("json", "paid"):
                path = root / f"trial-{n}.{suffix}"
                files.append((path, path.read_bytes()))
            row = json.loads(files[-1][1])
            proof = proofs[n] = row["proof"]
            first = proof["fills"][0]["time"]
            buy, = [o for o in trade["orders"] if o["ft_order_side"] == "buy" and o["filled"]]
            key = trade["pair"], buy["order_id"]
            if key in closed or first in times:
                raise ValueError
            times.add(first)
            closed[key] = buy, row["terminal"], first
        legacy = {t["trade_id"]: (t["pair"], t["enter_tag"]) for t in trades
                  if t["is_open"] is False and t["enter_tag"] in ("RangeLong", "RangeShort", "RangeRevert", "ETHBreak")
                  and t["orders"] and all(o["is_open"] is False for o in t["orders"])}
        if legacy:
            old = Trade.get_trades([Trade.id.in_(legacy.keys())])
            if {t.id: (t.pair, t.enter_tag) for t in old if t.is_open is False and t.close_date and not t.has_open_orders} != legacy:
                raise ValueError
        active = [t for t in trades if t["trade_id"] not in proofs and t["trade_id"] not in legacy]
        if len(active) + len(proofs) + len(legacy) != len(trades):
            raise ValueError
        orders, booked, finished, extra = self.resting_orders(root, snap, at, active, issued, closed)
        if closed:
            raise ValueError
        if files:
            extra = (extra or (None,)) + (tuple(files),)
        return proofs, orders, booked, finished, extra

    def resting_orders(self, root, snap, at, trades, issued, closed=None):
        """旧单按原号核撤单与挂期分钟。每个在途原号全额保留，换拍未对平不续挂。"""
        from ops.risk.nav import encode

        hour = int(at.timestamp()) // 3600 * 3600
        with closing(sqlite3.connect(self.journal.resolve().as_uri()+"?mode=ro", uri=True, timeout=0)) as db:
            unsent = set()
            for pair, when, digest, stage in db.execute("SELECT * FROM bid_unsent"):
                key = pair, datetime.fromtimestamp(when, UTC)
                row = db.execute("""SELECT data FROM bid_quote q JOIN intent USING(pair,hour)
                        WHERE pair=? AND hour=? AND digest=? AND principal IS NULL AND loss IS NULL""",
                        (pair, when, digest)).fetchone()
                if (not row or sha256(row[0]).hexdigest() != digest or stage not in ("first", "final")
                        or key in self.reserved or key not in self.claimed or key in unsent
                        or any(db.execute(f"SELECT 1 FROM {table} WHERE pair=? AND hour=?", (pair, when)).fetchone()
                               for table in ("bid_client", "bid_accept", "bid_receipt", "bid_context"))):
                    raise ValueError
                unsent.add(key)
            if {(p, datetime.fromtimestamp(h, UTC)) for p,h,_,_ in issued} != self.claimed - unsent:
                raise ValueError
            rows = db.execute("""SELECT pair,hour,digest,client,oid,stamp,price,amount,principal,loss
                                 FROM bid_client JOIN bid_receipt USING(pair,hour,client,oid)
                                 JOIN bid_accept USING(pair,hour,oid,stamp,digest)
                                 JOIN intent USING(pair,hour)""").fetchall()
            rejected = set()
            for pair, when in db.execute("SELECT DISTINCT pair,hour FROM bid_refusal"):
                proof, ident = BidExecution.refusal(db, pair, when)
                if len(proof) != 3 or (pair, datetime.fromtimestamp(when, UTC)) in self.reserved:
                    raise ValueError
                rejected.add(ident)
            empty = {(p,h):(oid,status,end) for p,h,oid,status,end in db.execute("SELECT * FROM bid_empty")}
        if len(rows)+len(rejected) != len(issued) or {r[:4] for r in rows} | rejected != set(issued):
            raise ValueError
        orders, booked, finished, receipts, frames = [], {}, set(), {}, {}
        for rank, (pair, when, digest, client, oid, stamp, price, amount, cash, loss) in enumerate(sorted(rows, key=lambda row: row[5])):
            key = pair, datetime.fromtimestamp(when, UTC)
            if key not in self.claimed:
                raise ValueError
            paid = closed.pop((pair, oid), None) if closed else None
            filled = 0
            if paid:
                buy, raw, first = paid
                status, end = buy["status"], raw["updateTime"]
                filled = buy["filled"]
                if (raw["symbol"] != pair.split("/")[0]+"USDT" or str(raw["orderId"]) != oid
                        or raw["clientOrderId"] != client or raw["time"] != stamp or raw["side"] != "BUY"
                        or raw["type"] != "LIMIT" or raw["reduceOnly"] is not False or raw["timeInForce"] != "GTX"
                        or raw["positionSide"] != "BOTH" or raw["status"] not in ("CANCELED", "EXPIRED", "FILLED")
                        or {"CANCELED":"canceled","EXPIRED":"expired","FILLED":"closed"}[raw["status"]] != status
                        or not Decimal(raw["price"]) == Decimal(price) == Decimal(str(buy["price"]))
                        or not Decimal(raw["origQty"]) == Decimal(amount) == Decimal(str(buy["amount"]))
                        or not 0 < Decimal(raw["executedQty"]) == Decimal(str(filled)) <= Decimal(amount)
                        or type(end) is not int or not first <= buy["order_filled_timestamp"] <= end
                        or end > (when+3600)*1000 or buy["is_open"] is not False):
                    raise ValueError
                end = min(end+1, (when+3600)*1000)
                ref = oid
            elif (pair, when) not in empty:
                if pair in receipts:
                    raise ValueError
                receipts[pair] = when, client, oid, stamp, price, amount, cash, loss
                continue
            # 交易库会删除未成单。按双库原号和撤单终态重建挂期，仍交由同一套撤下核算。
            if not paid:
                ref, status, end = empty.pop((pair, when))
            bar = stamp//60000*60000
            start = stamp
            if (ref != oid or (not paid and status not in ("canceled", "expired")) or not oid.isdigit()
                    or not start < end <= hour*1000 or when >= hour):
                raise ValueError
            if bar < end and pair not in frames:
                if self._windows.hour != hour*1000:
                    raise ValueError
                frames[pair] = self._windows.ohlcv(pair, "1m").set_index("date")
            bars = []
            if bar < end:
                data = frames[pair].loc[pd.to_datetime(range(bar, end, 60000), unit="ms", utc=True), ["low", "volume"]]
                bars = [(t.value//1000000, low, vol) for t, low, vol in data.itertuples()]
            orders.append(dict(symbol=pair, id=oid, side="buy", type="limit", status=status, filled=filled, rank=rank,
                               amount=amount, price=price, timestamp=stamp, accepted=True, ambiguous=False,
                               start=start, end=end, bars=bars, terminal=raw["updateTime"] if paid else end))
            finished.add(key)
        # 原号已受理后也可能成交。让原生先处理，等守护再次实读全部挂单。
        if empty or not len(snap["orders"]) == len(snap["trades"]) == len(trades) == len(receipts):
            raise ValueError
        if not receipts:
            if snap["orders"] != [] or snap["trades"] != [] or Trade.get_open_trades():
                raise ValueError
            return orders, booked, finished, ()
        raw = self.execution.polled
        record = json.loads(raw)
        data = record["data"]
        if (sha256(encode(data)).hexdigest() != record["digest"] or data["tip"] != snap["tip"]
                or not snap["balance"]["daily"]["now"]["ms"] <= data["started"] <= data["observed"] <= at.timestamp()*1000):
            raise ValueError
        local = {t["pair"]: t for t in trades}
        active = Trade.get_open_trades()
        if (len(active) != len(local) or len(local) != len(trades) or len(data["orders"]) != len(trades)
                or {t.pair: t.id for t in active} != {p: t["trade_id"] for p, t in local.items()}):
            raise ValueError
        known = {o["symbol"]: o for o in snap["orders"]}
        others = {t["pair"]: t for t in snap["trades"]}
        if len(known) != len(snap["orders"]) or len(others) != len(snap["trades"]):
            raise ValueError
        for r in data["orders"]:
            pair = r["symbol"]
            when, client, oid, stamp, price, amount, cash, loss = receipts.pop(pair)
            key = pair, datetime.fromtimestamp(when, UTC)
            cost = self.reserved[key]
            t = local[pair]
            o, = t["orders"]
            if (when != hour or not oid.isdigit() or stamp > data["started"] or r["clientOrderId"] != client or r["id"] != oid
                    or r["side"] != "buy" or r["type"] != "limit"
                    or r["timestamp"] != stamp or r["status"] != "open" or Fraction(str(r["filled"]))
                    or Fraction(str(r["remaining"])) != Fraction(amount) or r.get("reduceOnly", False) is not False
                    or t["enter_tag"] != "DeepBid" or t["is_open"] is not True or t["is_short"] is not False
                    or o["order_id"] != oid or o["status"] != "open" or o["is_open"] is not True
                    or not Fraction(amount) == Fraction(str(o["amount"])) == Fraction(str(r["amount"]))
                    or not Fraction(price) == Fraction(str(o["safe_price"])) == Fraction(str(r["price"]))
                    or cost != Exposure(Fraction(cash), Fraction(loss)) or cost.principal < Fraction(amount)*Fraction(price)):
                raise ValueError
            symbol = pair.replace("/USDT:USDT", "USDT")
            if stamp >= snap["observed"]:
                raise ValueError
            v = known.pop(symbol)
            previous = others.pop(pair)
            old, = previous["orders"]
            if (previous["trade_id"] != t["trade_id"] or old["order_id"] != oid or old["is_open"] is not True
                    or old["ft_order_side"] != "buy" or Fraction(str(old["filled"]))
                    or str(v["orderId"]) != oid or v["status"] != "NEW" or v["type"] != "LIMIT"
                    or v["side"] != "BUY" or v["reduceOnly"] is not False or Fraction(v["executedQty"])
                    or Fraction(v["price"]) != Fraction(price) or Fraction(v["origQty"]) != Fraction(amount)):
                raise ValueError
            booked[key] = cost
            orders.append(dict(r, accepted=True, ambiguous=False))
        if receipts or known or others:
            raise ValueError
        return orders, booked, finished, ((self.execution, raw),)

    def entry_snapshot(self, pair, at):
        """只读同拍模拟快照。此前有决定时须按原号核全，不拿空持仓当作无历史。"""
        from ops.risk.beat import _last
        from ops.risk.nav import snapshot
        from freqtrade.exchange import amount_to_contract_precision
        import ccxt

        root = Path(self.config["user_data_dir"]) / "risk"
        _, book, tip, _ = snapshot(root / "journal.ndjson")
        nav = book["nav"]
        snap = _last(root, tip)
        trades = (root / "trades.json").read_bytes()
        balance = snap["balance"]
        ms = nav["ms"]
        if (any(snap[key] != [] for key in ("stops", "positions"))
                or balance["multiAssetsMargin"] is not False or not isinstance(balance["positions"], list)
                or any(Fraction(p["positionAmt"]) for p in balance["positions"])
                or not ms-12000 < snap["observed"] <= ms or nav["sure"] is not True
                or not isinstance(json.loads(trades), list)):
            raise ValueError
        witness = Path(self.config["独立决定库"]).resolve(strict=True)
        with closing(sqlite3.connect(witness.as_uri()+"?mode=ro", uri=True, timeout=0)) as db:
            if (witness.is_relative_to(self.journal.parent.resolve()) or self._start_ms is None
                    or db.execute("SELECT ms FROM trial").fetchall() != [(self._start_ms,)]):
                raise ValueError
            issued = db.execute("SELECT pair,hour,digest,client FROM issued").fetchall()
        rows = json.loads(trades)
        pending = new_pending(rows, snap)
        proofs, orders, booked, finished, extra = self.paid_orders(root, snap, at, rows + list(pending), issued)
        from freqtrade.constants import PROCESS_THROTTLE_SECS
        hour, limit = self.execution.usage.request_limit
        seconds = self.config.get("internals", {}).get("process_throttle_secs", PROCESS_THROTTLE_SECS)
        elapsed = int(at.timestamp()*1000)-hour
        late = 1+sum(o["timestamp"] >= hour+3540000 for o in orders) if elapsed >= 3540000 else 0
        previous = [o["timestamp"] >= hour-60000 for o in orders if hour-3600000 <= o["timestamp"] < hour]
        if (self.config.get("timeframe") != "1h" or not 0 <= elapsed < 3600000
                or not ReadWindow.exit_room(limit, len(self.dp.current_whitelist()), seconds,
                                            max(len(booked), len(snap["orders"]))+1, late, elapsed, previous)):
            raise ValueError
        if pair in {p for p, _ in booked}:
            raise ValueError
        equity, free = map(Fraction, (balance["totalMarginBalance"], balance["availableBalance"]))
        shares = Fraction(nav["shares"])
        if not 0 < free <= equity == Fraction(balance["totalWalletBalance"]) == shares * Fraction(nav["value"]):
            raise ValueError

        # 行情线程按实收时间绑定的整批公开原件，确认回调不发请求。
        rates = (root.parent / ".deepbid-rates").read_bytes()
        data = rate_packet(rates)
        if data["tip"] != tip or data["ms"] != ms or at.timestamp()*1000 >= data["timing"][0]+12000:
            raise ValueError
        symbol = pair.replace("/USDT:USDT", "USDT")
        rate, = [r for r in data["fundingInfo"] if r["symbol"] == symbol]
        index, = [r for r in data["premiumIndex"] if r["symbol"] == symbol]
        cap, hours = Decimal(rate["adjustedFundingRateCap"]), rate["fundingIntervalHours"]
        mark = Decimal(index["markPrice"])
        if (not 0 < cap < 1 or type(hours) is not int or hours not in (1, 2, 4, 8)
                or not at.timestamp()*1000-12000 < index["time"] <= data["timing"][-1] <= ms
                or not ms <= at.timestamp()*1000 < index["nextFundingTime"]
                or index["nextFundingTime"] > index["time"] + hours*3600000):
            raise ValueError
        bid, market = self.bids[pair], self.dp.market(pair)
        step = market["precision"]["amount"]
        stake = self.execution.bot.exchange.get_min_pair_stake_amount(pair, float(bid.limit), self.stoploss, 1)
        # 原生最低额直接截断可能少一档。复用策略的金额回调，只读这拍的规则和标记，不重取行情。
        view = copy(self)
        view.dp = SimpleNamespace(current_whitelist=self.dp.current_whitelist, market=lambda _: market,
                                  funding_rate=lambda _: index)
        stake = view.custom_stake_amount(pair, at, float(bid.limit), stake, float(free), 1, "long")
        qty = Decimal(str(amount_to_contract_precision(stake/float(bid.limit), step, ccxt.TICK_SIZE, 1)))
        if (market["active"] is not True or market["contractSize"] != 1 or Decimal(str(market["precision"]["price"])) != bid.tick
                or qty < Decimal(str(market["limits"]["amount"]["min"]))
                or min(mark, bid.limit)*qty < Decimal(str(market["limits"]["cost"]["min"]))):
            raise ValueError
        terms = Terms(Decimal(str(step)), qty, mark, cap, hours)
        day = balance["daily"]
        free = min(free, equity - sum(v.principal for v in booked.values()))
        history = PaidHistory(root, proofs, orders, [(day["days"][-1][0], day["now"])], pending)
        return history, dict(guard=(book["sequence"], tip, snap["until"]), sources=(snap, rates, trades) + extra,
                             at=at, available=free,
                             room=equity-shares*Fraction(nav["peak"])*4/5, terms={pair: terms},
                             booked=booked, pending={}, finished=finished, checked=True)

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force,
                            current_time, entry_tag, side, **kwargs):
        self._checking = self._checked = self._facts = None
        if self.withdrawn or getattr(self, "_pending", False): return False
        try:
            local = self.entry_evidence is None and self._gate is not None and getattr(self.execution, "observing", False)
            if local or self.entry_evidence is not None:
                if (self.config["runmode"] != RunMode.DRY_RUN or self.halted or self.gap
                        or self.review is not None and not self.review.permits(self.review.at, self.config["撤下"]["DeepBid"])):
                    return False
                # 某次读失败只拒本单。下一次仍向读源取全户原件，不沿用旧预算。
                recovering = self.review is None or self.budget is None
                self.review = self.budget = None
                evidence, source = self.entry_snapshot(pair, current_time) if local else self.entry_evidence(pair)
                budget = dict(source)
                guard = budget.pop("guard", None)
                if (recovering or self._gate is not None) and not isinstance(evidence, PaidHistory):
                    return False
                if guard is None and isinstance(evidence, PaidHistory) and any("position" in p for p in evidence.proofs.values()):
                    return False
                if guard is not None:
                    names = ("试用起点UTC毫秒", "成交日", "日均基点", "漏成基点", "日亏基点", "漏成起算")
                    rule = self.config["撤下"]["DeepBid"]
                    self._facts = dict(orders=[], trades=[], rule={k: rule[k] for k in names if k in rule})
                self.load_review(evidence, self._facts)
                review, self.review = self.review, None
                if review is None or budget["at"] != current_time:
                    return False
                if guard is not None:
                    root = Path(self.config["user_data_dir"]) / "risk"
                    if (self._gate is None or not isinstance(evidence, PaidHistory)
                            or evidence.root.resolve() != root.resolve()):
                        return False
                    for t in self._facts["trades"]:
                        if "holding" in t:
                            buy, = [v for v in t["orders"] if v["ft_order_side"] == "buy"]
                            order, = [v for v in self._facts["orders"]
                                      if (v["symbol"], v["id"]) == (t["pair"], buy["order_id"])]
                            key = t["pair"], datetime.fromtimestamp(order["timestamp"]//3600000*3600, UTC)
                            if pair == key[0] or key not in self.reserved or budget["booked"].get(key) != self.reserved[key]:
                                return False
                    self._checked = CheckedBeat(pair, current_time, time_ns(), review, root,
                                                dict(evidence.nav[-1][1]), tuple(guard), budget.pop("sources", ()), evidence.pending)
                    if not self._checked.current():
                        return False
                elif review.at != current_time:
                    return False
                self.review = review
                if not self.load_budget(**budget):
                    return False
                if pair in getattr(self, "_crossed", {}):
                    self.retire_unsent(pair, amount)
            accepted = super().confirm_trade_entry(pair, order_type, amount, rate, time_in_force,
                                                   current_time, entry_tag, side, **kwargs)
            if accepted and getattr(getattr(self, "execution", None), "observing", False):
                self.execution.confirmed = pair, self.bids[pair].hour, current_time
            if accepted and self._gate is not None:
                self._checking = (pair, self.bids[pair].hour), current_time, False
                if self._gate is self:
                    return BouncePair.confirm_trade_entry(self, pair, side, rate, amount, order_type,
                                                          current_time, entry_tag=entry_tag)
            return accepted
        except Exception:
            return False

    def informative_pairs(self):
        if self.config["runmode"] == RunMode.DRY_RUN:
            return []  # 模拟分钟只走独立历史，不能用实时缓存填平缺口。
        return [item for pair in self.dp.current_whitelist()
                for item in ((pair, "1m"), (pair, "1m", "mark"))]

    def range_exit(self, trade, current_time, bars):
        # 只给退出读。提前送入原生分析会让同一小时补齐的分钟线不再被分析。
        decision = super().range_exit(trade, current_time, bars)
        if decision is None and trade.enter_tag in ("RangeLong", "RangeShort"):
            fresh = getattr(getattr(self, "_windows", None), "exits", {}).get(trade.pair)
            if fresh is not None and {"close", "volume"} <= set(fresh):
                return super().range_exit(trade, current_time, fresh)
        return decision

    def populate_indicators(self, dataframe, metadata):
        pair = metadata["pair"]
        self.bids.pop(pair, None)
        self.mark_open = getattr(self, "mark_open", {})
        self.mark_open.pop(pair, None)
        try:
            close = self.dp.get_pair_dataframe(pair, "1m").set_index("date").close
            marks = self.dp.get_pair_dataframe(pair, "1m", "mark").set_index("date").open
            tick = self.dp.market(pair)["precision"]["price"]
            hour = dataframe.date.iloc[-1] + HOUR
            self.prepare(pair, close, hour, tick)
            self.mark_open[pair] = marks
        except (AttributeError, ValueError, KeyError, TypeError, ArithmeticError, ExchangeError):
            self.review = None
        return dataframe

    def _trial(self, tag, pair=None, at=None):
        if tag == "DeepBid" and (self._daily is not None or self._checked is not None
                                 or getattr(getattr(self, "execution", None), "observing", False)):
            if not self.daily_current():
                return False
        if tag == "DeepBid" and (ref := self._checked) is not None:
            if ((pair, at) != (ref.pair, ref.decision) or self.review is not ref.review or not ref.current()):
                return False
            # 撤下仍按原始账户采样时刻计算。上面另核决策、复读和守护许可。
            at = ref.review.at
        if not super()._trial(tag, pair, at):
            return False
        if tag == "DeepBid":
            for trade in Trade.get_open_trades():
                if trade.pair == pair:
                    return False
                if any(o.ft_order_side == trade.entry_side and o.safe_filled > 0 for o in trade.open_orders):
                    return False
        return True


class ExitOnlyBid(OfflineBid):
    """只供离线回退。让原生撤掉旧入场单，沿用原持仓的止损和退出。"""

    simulation_modes = (RunMode.DRY_RUN, RunMode.BACKTEST)

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"] = dataframe["enter_short"] = 0
        dataframe["enter_tag"] = None
        return dataframe

    def confirm_trade_entry(self, *args, **kwargs):
        return False

    def check_entry_timeout(self, pair, trade, order, current_time, **kwargs):
        return trade.enter_tag == "DeepBid" or super().check_entry_timeout(pair, trade, order, current_time, **kwargs)


class BidExecution:
    """Freqtrade 没有部分成交事件回调。只在隔离测试给当前实例补撤余和已挂保护换量。"""

    def __init__(self, bot):
        if (bot.config.get("runmode") not in (RunMode.BACKTEST, RunMode.DRY_RUN) or bot.config.get("dry_run") is not True
                or not isinstance(bot.strategy, NativeBid) or bot.config["runmode"] not in bot.strategy.simulation_modes
                or isinstance(bot.handle_cancel_enter.__self__, BidExecution)):
            raise ValueError("只绑定一次离线候选")
        self.bot = bot
        self.native_cancel = bot.handle_cancel_enter
        self.native_fill = bot._update_trade_after_fill
        self.native_stop = bot.cancel_stoploss_on_exchange
        self.resizing = None
        bot.handle_cancel_enter = self.partial
        bot._update_trade_after_fill = self.after_fill
        bot.cancel_stoploss_on_exchange = self.stop

        if bot.config["runmode"] == RunMode.DRY_RUN:
            self.polled = None
            self.manage = bot.manage_open_orders
            bot.manage_open_orders = self.poll

            # 2026.11 在补精度与刷新委托之间按全局比例重置。只在当前实例保留各仓原保护。
            precision, refresh = bot.startup_backpopulate_precision, bot.startup_update_open_orders
            levels = []

            def remember():
                precision()
                levels.clear()
                for t in Trade.get_open_trades():
                    levels.append((t, t.stop_loss, t.stop_loss_pct, t.initial_stop_loss, t.initial_stop_loss_pct))

            def restore():
                for t, price, pct, initial, ratio in levels:
                    if price and ratio is not None:
                        t.stop_loss, t.stop_loss_pct = price, pct
                        t.initial_stop_loss, t.initial_stop_loss_pct = initial, ratio
                    distance = bot.config["按标签止损"].get(t.enter_tag, bot.config["守护止损"])
                    t.adjust_stop_loss(t.open_rate, distance)
                levels.clear()
                return refresh()

            bot.startup_backpopulate_precision = remember
            bot.startup_update_open_orders = restore

        # 仅观察本次原生 execute_entry 调用内的模拟交易所原始回执。退出仍原路直通。
        exchange = getattr(bot, "exchange", None)
        if (bot.config["runmode"] == RunMode.DRY_RUN and exchange is not None
                and getattr(exchange, "_config", {}).get("dry_run") is True):
            native_entry, native_order = bot.execute_entry, exchange.create_order
            self.observing, self.confirmed = False, None

            def enter(*args, **kwargs):
                self.observing, self.confirmed = True, None
                try:
                    return native_entry(*args, **kwargs)
                finally:
                    self.observing, self.confirmed = False, None

            def observe(*args, **request):
                strategy = bot.strategy
                if (self.observing and request.get("reduceOnly") is False
                        and getattr(strategy, "_gate", None) is strategy):
                    import fcntl, os
                    gate = os.open(Path(strategy.config["user_data_dir"]) / "risk", os.O_RDONLY)
                    try:
                        try:
                            fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        except BlockingIOError as exc:
                            raise InvalidOrderException("模拟开仓许可正在变更") from exc
                        intent, strategy._intent = strategy._intent, None
                        if not self.confirmed or not intent or not strategy._permitted(intent):
                            raise InvalidOrderException("模拟入场许可失效")
                        return send(*args, **request)
                    finally:
                        os.close(gate)
                return send(*args, **request)

            def send(*args, **request):
                if not self.observing or request.get("reduceOnly") is not False:
                    return native_order(*args, **request)
                confirmed, self.confirmed = self.confirmed, None
                if confirmed is None:
                    return native_order(*args, **request)
                params = getattr(exchange, "_params", {})
                try:
                    if "newClientOrderId" in params or not bot.strategy.daily_current():
                        raise ValueError
                    client, row = self.reserve_client(*confirmed, request)
                    exchange._params = dict(params, newClientOrderId=client)
                except Exception as exc:
                    bot.strategy.review = None
                    raise InvalidOrderException("未核实模拟委托") from exc
                # _send 在异常时按客户号查回。只记录这次模拟调用的查询，不接管重试。
                query, queried = getattr(exchange, "fetch_order", None), False

                def read(*args, **kwargs):
                    nonlocal queried
                    queried = True
                    return query(*args, **kwargs)

                try:
                    if query is not None:
                        exchange.fetch_order = read
                    # 独立决定库落盘可能跨过当前许可；保留客户号，不重发。
                    if (getattr(bot.strategy, "_gate", None) is bot.strategy
                            and not bot.strategy._checked.current()):
                        raise InvalidOrderException("模拟开仓许可已过期")
                    with self.refusal_trace(row, client, "POST"):
                        receipt = native_order(*args, **request)
                except Exception:
                    bot.strategy.review = None
                    raise
                finally:
                    if query is not None:
                        exchange.fetch_order = query
                    exchange._params = params
                try:
                    if queried or receipt.get("info"):
                        self.check_query(row, receipt, client)
                    if receipt.get("clientOrderId", client) != client:
                        raise ValueError
                    self.identify(row, receipt, client, late=False)
                except Exception as exc:
                    bot.strategy.review = None
                    if queried:
                        raise InvalidOrderException("模拟查询未核实") from exc
                return receipt

            bot.execute_entry, exchange.create_order = enter, observe

    def poll(self):
        """只旁读原生本轮逐号查单，不从上轮、受理或守护挂单补齐。"""
        self.polled = None
        exchange = self.bot.exchange
        try:
            from ops.risk.nav import encode
            root = Path(self.bot.config["user_data_dir"]) / "risk"
            tip = (root / ".tip").read_text()
            fetch = exchange.fetch_order
            started = time_ns() // 1000000
        except Exception:
            return self.manage()
        orders = []

        def read(*args, **kwargs):
            try:
                row = fetch(*args, **kwargs)
            except Exception:
                orders.append(None)
                raise
            try:
                if args != (row["id"], row["symbol"]) or kwargs:
                    raise ValueError
                if row.get("info"):
                    self.check_query(dict(pair=row["symbol"], limit=str(row["price"]), minimum=str(row["amount"])),
                                     row, row["clientOrderId"])
                fields = "symbol id clientOrderId timestamp side type status price amount filled remaining"
                orders.append({k: row[k] for k in fields.split()} | {"reduceOnly": row.get("reduceOnly", False)})
            except Exception:
                orders.append(None)
            return row

        exchange.fetch_order = read
        usage = getattr(self, "usage", None)
        if usage:
            usage.tip = tip
        try:
            result = self.manage()
        finally:
            if usage:
                usage.tip = None
            exchange.fetch_order = fetch
        try:
            if orders and None not in orders and (root / ".tip").read_text() == tip:
                data = dict(tip=tip, started=started, observed=time_ns() // 1000000, orders=orders)
                self.polled = encode(dict(data=data, digest=sha256(encode(data)).hexdigest()))
        except Exception:
            pass
        return result

    @staticmethod
    def check_query(row, receipt, client, *, recovery=False):
        """只认普通单的原始受理时刻。CCXT 缺 time 时可能用 updateTime。"""
        raw = receipt["info"]
        quantity = Decimal(raw["origQty"])
        filled = Decimal(raw["executedQty"])
        if (type(raw["time"]) is not int or not raw["time"] == receipt["timestamp"] <= time_ns() // 1000000
                or type(raw["orderId"]) is not int or raw["orderId"] <= 0 or str(raw["orderId"]) != receipt["id"]
                or raw["clientOrderId"] != client or receipt["clientOrderId"] != client
                or raw["symbol"] != row["pair"].replace("/USDT:USDT", "USDT")
                or raw["type"] != "LIMIT" or raw["side"] != "BUY" or raw["positionSide"] != "BOTH"
                or raw["timeInForce"] != "GTX" or raw["reduceOnly"] is not False
                or Decimal(raw["price"]) != Decimal(row["limit"]) or quantity != Decimal(row["minimum"])
                or not 0 <= filled <= quantity or filled != Decimal(str(receipt["filled"]))
                or quantity-filled != Decimal(str(receipt["remaining"]))):
            raise ValueError
        if (recovery and not filled and receipt["status"] in ("expired", "canceled")
                and raw["status"] == receipt["status"].upper()):
            return
        if recovery and raw["status"] == "CANCELED" and receipt["status"] == "canceled" and 0 < filled < quantity:
            return
        status = "NEW" if not filled else "FILLED" if filled == quantity else "PARTIALLY_FILLED"
        if raw["status"] != status or receipt["status"] != ("closed" if status == "FILLED" else "open"):
            raise ValueError

    @staticmethod
    def read_order(exchange, pair, client):
        """干跑的 fetch_order 只读模拟缓存。沿用当前实例的 CCXT 只读查询，不切换模式。"""
        api = exchange._api
        start = api.fetch_time({"type": "swap"})
        market = api.market(pair)
        symbol = market["id"]
        params = {"symbol": symbol}
        fee = api.fetch_trading_fee(pair)
        filters = {x["filterType"]: x for x in market["info"]["filters"]}
        if (market["active"] is not True or not market["linear"] or not market["swap"]
                or fee["info"]["symbol"] != symbol or fee["maker"] is None
                or Decimal(filters["LOT_SIZE"]["stepSize"]) != Decimal(str(market["precision"]["amount"]))
                or Decimal(filters["PRICE_FILTER"]["tickSize"]) != Decimal(str(market["precision"]["price"]))):
            raise ValueError
        def fetch():
            return api.fetch_order(client, pair, {"origClientOrderId": client})
        order = fetch()
        active = api.fapiPrivateGetOpenOrders(params)
        stops = api.fapiPrivateGetOpenAlgoOrders(params)
        positions = api.fapiPrivateV3GetPositionRisk(params)
        fills = api.fapiPrivateGetUserTrades(dict(params, orderId=order["info"]["orderId"], limit=1000))
        if (not all(type(x) is list for x in (active, stops, positions, fills)) or len(fills) >= 1000
                or any(x["symbol"] != symbol for x in active)
                or fetch() != order or api.fetch_order(order["id"], pair) != order):
            raise ValueError
        end = api.fetch_time({"type": "swap"})
        if (type(start) is not int or type(end) is not int or not start <= end <= time_ns() // 1000000 < start+12000
                or any(x["updateTime"] > end for x in positions)):
            raise ValueError
        return dict(ms=end, market=dict(market, maker=fee["maker"]), orders=[order], stops=stops,
                    open=[api.parse_order(x, market) for x in active], positions=positions, fills=fills)

    @staticmethod
    def query(source, pair, client):
        """隔离模拟的原生接口。按客户号与交易所原号分别读，变动留待下一次核对。"""
        api = source._api
        market = api.market(pair)
        q = {"symbol": market["id"]}
        start = time_ns() // 1000000
        receipt = source.fetch_order(client, pair, {"origClientOrderId": client}, count=0)
        opened = [api.parse_order(o, market) for o in api.fapiPrivateGetOpenOrders(q)]
        stops = api.fapiPrivateGetOpenAlgoOrders(q)
        positions = api.fapiPrivateV3GetPositionRisk(q)
        fills = api.fapiPrivateGetUserTrades(dict(q, orderId=int(receipt["id"])))
        if (source.fetch_order(client, pair, {"origClientOrderId": client}, count=0) != receipt
                or source.fetch_order(receipt["id"], pair, count=0) != receipt):
            raise ValueError
        return dict(ms=start, market=market, orders=[receipt], open=opened, stops=stops,
                    positions=positions, fills=fills)

    @contextmanager
    def original(self, row, client, receipt, *, cancel=False):
        """只接当时两库共同签发的原单。同一事务复核签发与查询。"""
        pair, hour, digest = row["pair"], row["hour"], row["digest"]
        oid, stamp = receipt["id"], receipt["timestamp"]
        if any(t.pair == pair for t in Trade.get_open_trades()):
            raise ValueError
        with self.decision_db() as db:
            (root, data, quote), = db.execute("""SELECT root,o.data,q.data FROM bid_context
                JOIN bid_object o ON root=o.hash JOIN bid_quote q USING(pair,hour,digest)
                JOIN bid_client USING(pair,hour,digest) JOIN intent USING(pair,hour)
                WHERE pair=? AND hour=? AND digest=? AND client=? AND principal IS NOT NULL
                AND ((oid IS NULL AND stamp IS NULL) OR (oid=? AND stamp=?))""",
                (pair, hour, digest, client, oid, stamp))
            snap = json.loads(data)
            if (sha256(data).hexdigest() != root or sha256(quote).hexdigest() != digest
                    or (snap["pair"], snap["hour"], snap["digest"]) != (pair, hour, digest)
                    or db.execute("SELECT 1 FROM bid_accept WHERE pair=? AND (oid=? OR hour=?)",
                                  (pair, oid, hour)).fetchone()):
                raise ValueError
            # 只有部分成交才会发撤余。后来的结果不能倒减已成，也不能把撤余在途当终态。
            db.execute("""CREATE TABLE IF NOT EXISTS bid_cancel (
                pair TEXT, hour INTEGER, oid TEXT, client TEXT UNIQUE, filled TEXT, PRIMARY KEY(pair,hour))""")
            if "filled" not in {x[1] for x in db.execute("PRAGMA table_info(bid_cancel)")}:
                db.execute("ALTER TABLE bid_cancel ADD COLUMN filled TEXT")
            prior = db.execute("SELECT oid,client,filled FROM bid_cancel WHERE pair=? AND hour=?", (pair, hour)).fetchone()
            if prior and (prior[:2] != (oid, client) or not prior[2]
                          or (receipt["status"] == "open" and not cancel)
                          or Decimal(prior[2]) > Decimal(receipt["info"]["executedQty"])):
                raise ValueError
            db.execute("UPDATE bid_client SET oid=?,stamp=? WHERE pair=? AND hour=?", (oid, stamp, pair, hour))
            yield db

    def queried(self, row, client, sample, entry=None):
        """受理时刻只取原单。把来源和实收一起保存，不能冒充首次发单的回执。"""
        receipt, = sample["orders"]
        pair, hour, digest = row["pair"], row["hour"], row["digest"]
        oid, stamp, raw = receipt["id"], receipt["timestamp"], receipt["info"]
        with self.original(row, client, receipt) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS bid_query (
                pair TEXT,hour INTEGER,oid TEXT,observed INTEGER,raw TEXT,PRIMARY KEY(pair,hour))""")
            db.execute("INSERT INTO bid_query VALUES(?,?,?,?,?)",
                       (pair, hour, oid, sample["ms"], json.dumps(sample, default=str, allow_nan=False)))
            db.execute("INSERT INTO bid_accept VALUES(?,?,?,?,?)", (pair, oid, stamp, hour, digest))
            db.execute("INSERT INTO bid_receipt VALUES(?,?,?,?,?,?)",
                       (pair, hour, oid, client, raw["price"], raw["origQty"]))
            if entry is None:
                db.execute("INSERT INTO bid_empty VALUES(?,?,?,?,?)",
                           (pair, hour, oid, receipt["status"], raw["updateTime"]))
            elif not self.store(*entry):
                raise ValueError

    def recover(self, pair, key, sample, *, reread=False):
        """只查模拟交易所的原号。离线快照不用于撤单。"""
        from freqtrade.persistence import Order
        from freqtrade.persistence.custom_data import _CustomData
        from freqtrade.util import dt_from_ts
        bot, s = self.bot, self.bot.strategy
        hour, digest, client, oid, stamp = key
        row = s.read_quote(s.journal, pair, datetime.fromtimestamp(hour, UTC))
        source = None if isinstance(sample, dict) else sample
        if source is not None:
            if (bot.config["runmode"] != RunMode.DRY_RUN or bot.config["dry_run"] is not True
                    or not client):
                return
            from freqtrade.exchange.binance import Binance
            if isinstance(bot.exchange, Binance):
                if source is not bot.exchange or source._config.get("dry_run") is not True:
                    return
                sample = self.read_order(source, pair, client)
            elif bot.exchange.id == "synthetic":
                with self.refusal_trace(row, client, "GET"):
                    sample = self.query(source, pair, client)
            else:
                return
        observed = sample["ms"]
        if (not row or row["digest"] != digest or not isinstance(client, str) or not client
                or type(observed) is not int
                or not 0 <= time_ns()//1000000 - observed < 12000 or sample["stops"] != []):
            return
        receipt, = sample["orders"]
        self.check_query(row, receipt, client, recovery=True)
        raw, market = receipt["info"], sample["market"]
        qty, price, filled = map(Decimal, (raw["origQty"], raw["price"], raw["executedQty"]))
        tick = market["precision"]
        # 老格式只认原量恰好相等。有步长字段必须与发单时同档，不能拿新规则补算旧账。
        sent = Decimal(row["requested"])
        if "amount_step" in row:
            if not row["amount_step"] or Decimal(row["amount_step"]) != Decimal(str(tick["amount"])):
                return
            sent = Terms.sent_amount(float(sent), Decimal(row["amount_step"]))
        if ((oid, stamp) not in ((None, None), (receipt["id"], receipt["timestamp"]))
                or not row["decision"].value//1000000 <= raw["time"] < (hour+3600)*1000
                or type(raw["updateTime"]) is not int or not raw["time"] <= raw["updateTime"] <= observed
                or market["symbol"] != pair or market["contractSize"] != 1
                or not 0 <= market["maker"] < 1 or not tick["amount"] > 0
                or Decimal(str(tick["price"])) != Decimal(row["tick"]) or qty % Decimal(str(tick["amount"]))
                or receipt["symbol"] != pair or receipt["type"] != "limit" or receipt["side"] != "buy"
                or receipt["reduceOnly"] is not False or Decimal(str(receipt["price"])) != price
                or Decimal(str(receipt["amount"])) != qty or qty != sent
                or sample["open"] != ([receipt] if receipt["status"]=="open" else [])):
            return
        fills = sample["fills"]
        if filled:
            pos, = sample["positions"]
            if (pos["symbol"] != raw["symbol"] or pos["positionSide"] != "BOTH"
                    or Decimal(pos["positionAmt"]) != filled or Decimal(pos["entryPrice"]) != price
                    or Decimal(raw["avgPrice"]) != price or Decimal(str(receipt["average"])) != price):
                return
        elif sample["positions"] != [] or fills != []:
            return
        partial = source is not None and 0 < filled < qty and receipt["status"] == "open"
        missing = partial and fills == []
        # 只接可逐笔核清的单一成交价。不用更新时刻替代受理或首笔成交。
        if (not isinstance(fills, list) or len({x["id"] for x in fills}) != len(fills)
                or any(type(x["id"]) is not int or x["id"] < 0 or type(x["time"]) is not int
                       or x["symbol"] != raw["symbol"] or x["orderId"] != raw["orderId"]
                       or not 0 <= Decimal(x["commission"]) < Decimal(x["quoteQty"])
                       or x["side"] != "BUY" or x["positionSide"] != "BOTH"
                       or not raw["time"] <= x["time"] <= raw["updateTime"]
                       or Decimal(x["price"]) != price or not Decimal(x["qty"]) > 0
                       or price*Decimal(x["qty"]) != Decimal(x["quoteQty"])
                       or x["commissionAsset"] != "USDT" for x in fills)
                or (not missing and sum(Decimal(x["qty"]) for x in fills) != filled)
                or price*filled != Decimal(raw["cumQuote"])
                or (not missing and price*filled != Decimal(str(receipt["cost"])))):
            return
        with closing(sqlite3.connect(s.journal.resolve().as_uri()+"?mode=ro", uri=True, timeout=0)) as db:
            if db.execute("""SELECT 1 FROM bid_accept WHERE pair=? AND oid=?
                             UNION ALL SELECT 1 FROM bid_client WHERE pair=? AND oid=? AND hour!=?""",
                          (pair, receipt["id"], pair, receipt["id"], hour)).fetchone():
                return
            retry = partial and oid and db.execute("""SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='bid_cancel'""").fetchone() and db.execute(
                "SELECT 1 FROM bid_cancel WHERE pair=? AND hour=?", (pair, hour)).fetchone()
        if missing or retry:
            number = receipt["id"]
            from ccxt import RequestTimeout
            identity = pair, hour, number, client
            if reread or source is bot.exchange:  # 本机原生接口只读，不能代替专用撤余通道。
                return
            with self.original(row, client, receipt, cancel=True) as db:
                db.execute("""CREATE TABLE IF NOT EXISTS bid_timeout (
                    pair TEXT,hour INTEGER,oid TEXT,client TEXT,stamp INTEGER,digest TEXT,ms INTEGER,
                    PRIMARY KEY(pair,hour))""")
                first = db.execute("INSERT INTO bid_cancel VALUES(?,?,?,?,?) ON CONFLICT(pair,hour) DO NOTHING",
                                   (*identity, str(filled))).rowcount
                if first and (retry or db.execute(
                        "SELECT 1 FROM bid_timeout WHERE pair=? AND hour=?", (pair, hour)).fetchone()):
                    raise ValueError
                if not first:
                    # 只有传输超时且旧查询已过期，才凭新的两库和原单核对再撤一次。
                    if (oid is None or db.execute("""DELETE FROM bid_timeout
                            WHERE pair=? AND hour=? AND oid=? AND client=? AND stamp=? AND digest=?
                            AND ms<=?""", (*identity, stamp, digest, observed-12000)).rowcount != 1):
                        return
                    db.execute("UPDATE bid_cancel SET filled=? WHERE pair=? AND hour=?", (str(filled), pair, hour))
            try:
                source.cancel_order(number, pair, {"origClientOrderId": client, "orderId": number}, count=0)
            except DDosProtection:
                raise
            except (TimeoutError, TemporaryError, InvalidOrderException) as exc:
                if first and (isinstance(exc, TimeoutError) or
                              type(exc) is TemporaryError and isinstance(exc.__cause__, RequestTimeout)):
                    with self.decision_db() as db:
                        db.execute("INSERT INTO bid_timeout VALUES(?,?,?,?,?,?,?)",
                                   (*identity, receipt["timestamp"], digest, time_ns()//1000000))
            # 再查原号，途中又成也只按补齐的逐笔接管。
            self.recover(pair, (hour, digest, client, number, receipt["timestamp"]), source, reread=True)
            return
        if not filled and receipt["status"] != "open":
            if source is not None:
                self.queried(row, client, sample)
            return
        receipt = dict(receipt)
        meta = dict(recovered_client=client, recovered_quote=digest)
        if fills:
            meta["bid_first_ms"] = min(x["time"] for x in fills)
            receipt["lastTradeTimestamp"] = max(x["time"] for x in fills)
        order = Order.parse_from_ccxt_object(receipt, pair, "buy")
        order.ft_order_tag = "DeepBid"
        fee = market["maker"]
        trade = Trade(pair=pair, base_currency=pair.split("/")[0], stake_currency="USDT",
                      stake_amount=float(price*qty), amount=0, is_open=True, amount_requested=float(qty),
                      fee_open=fee, fee_close=fee, open_rate=float(price), open_rate_requested=float(price),
                      open_date=dt_from_ts(raw["time"]), exchange=bot.exchange.id,
                      strategy=s.get_strategy_name(), enter_tag="DeepBid", timeframe=60,
                      leverage=1, is_short=False, trading_mode=bot.trading_mode, funding_fees=0,
                      amount_precision=tick["amount"], price_precision=tick["price"],
                      precision_mode=bot.exchange.precisionMode, precision_mode_price=bot.exchange.precision_mode_price,
                      contract_size=1)
        trade.adjust_stop_loss(trade.open_rate, s.stoploss, initial=True)
        trade.orders.append(order)
        trade.recalc_trade_from_orders()
        if fills and not order.ft_is_open:
            cost = sum(Decimal(x["commission"]) for x in fills)
            trade.update_fee(float(cost), "USDT", float(cost/(price*filled)), "buy")
        # 原生 set_custom_data 另开会话提交。首成时刻与原单须在同一事务，不能重启后只恢复一半。
        for name, value in meta.items():
            trade.custom_data.append(_CustomData(cd_key=name, cd_type=type(value).__name__,
                                                 cd_value=str(value), created_at=dt_from_ts(observed)))
        if source is None:
            self.store(trade, order)
        else:
            self.queried(row, client, sample, (trade, order))

    @staticmethod
    def store(trade, order):
        from sqlalchemy.orm import Session
        from freqtrade.persistence import Order
        engine = Trade.session.get_bind()
        if engine.dialect.name != "sqlite": return
        with engine.connect() as conn:
            wait = conn.exec_driver_sql("PRAGMA busy_timeout").scalar_one()
            try:
                conn.exec_driver_sql("PRAGMA busy_timeout=0")
                conn.exec_driver_sql("BEGIN IMMEDIATE")
                with Session(conn) as db:
                    if (db.query(Trade).filter_by(pair=trade.pair, is_open=True).first()
                            or db.query(Order).filter_by(ft_pair=trade.pair, order_id=order.order_id).first()):
                        return
                    db.add(trade)
                    db.flush()
                    conn.commit()
                    return True
            finally:
                conn.rollback()
                conn.exec_driver_sql(f"PRAGMA busy_timeout={wait}")

    @contextmanager
    def decision_db(self):
        strategy = self.bot.strategy
        # 交易库和委托库可一起回退到首发前。只接事前开立、独立于这两库恢复的单账户决定库。
        # 守护只看得到当拍订单；没有查到原单不能当作从未发送。两边有缺口就不再发。
        witness = Path(strategy.config["独立决定库"]).resolve(strict=True)
        if witness.is_relative_to(strategy.journal.parent.resolve()) or strategy._start_ms is None:
            raise ValueError
        with closing(sqlite3.connect(strategy.journal.resolve().as_uri()+"?mode=rw", uri=True, timeout=0)) as db, db:
            db.execute("ATTACH DATABASE ? AS remote", (witness.as_uri()+"?mode=rw",))
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT ms FROM remote.trial").fetchall() != [(strategy._start_ms,)]:
                raise ValueError
            # 同步追加时按唯一行号配对，四列逐行相同且覆盖两表才算对齐。
            # 恢复后行号可能重排，仍按原集合双向核实。两种都只读本次事务。
            # 导入时若 rowid 成了普通列，它不再保证唯一，不能用来配对。
            for table in ("main.table_xinfo(bid_client)", "remote.table_xinfo(issued)"):
                if any(col[1].lower() == "rowid" for col in db.execute("PRAGMA " + table)):
                    raise ValueError
            # 一元 + 去掉 SQLite 列亲和性，保持 EXCEPT 区分文本和数值的口径。
            matched, left, right = db.execute("""SELECT count(*),
                (SELECT count(*) FROM bid_client), (SELECT count(*) FROM remote.issued)
                FROM bid_client AS a JOIN remote.issued AS b ON a.rowid=b.rowid
                WHERE (+a.pair,+a.hour,+a.digest,+a.client) IS (+b.pair,+b.hour,+b.digest,+b.client)""").fetchone()
            if not matched == left == right:
                local = "SELECT pair,hour,digest,client FROM bid_client"
                prior = "SELECT pair,hour,digest,client FROM remote.issued"
                if (db.execute(f"{local} EXCEPT {prior} LIMIT 1").fetchone()
                        or db.execute(f"{prior} EXCEPT {local} LIMIT 1").fetchone()):
                    raise ValueError
            yield db

    @staticmethod
    def refusal(db, pair, hour):
        """双库签发不删。只承认当次只挂拒绝和之后两次独立原号未受理回查。"""
        data, digest, client, cash, loss = db.execute("""SELECT q.data,c.digest,c.client,principal,loss
            FROM bid_client c JOIN bid_quote q USING(pair,hour,digest) JOIN intent USING(pair,hour)
            WHERE pair=? AND hour=? AND oid IS NULL AND stamp IS NULL""", (pair,hour)).fetchone()
        if sha256(data).hexdigest()!=digest or any(db.execute(
                f"SELECT 1 FROM {t} WHERE pair=? AND hour=?", (pair,hour)).fetchone()
                for t in ("bid_unsent","bid_accept","bid_empty","bid_receipt")):
            raise ValueError
        row = NativeBid.decode_quote(data, digest, pair, datetime.fromtimestamp(hour, UTC))
        previous = int(row["decision"].timestamp()*1000) - 1
        events = []
        for seq, raw, check in db.execute("SELECT seq,data,hash FROM bid_refusal WHERE pair=? AND hour=? ORDER BY seq",(pair,hour)):
            if seq != len(events) or seq > 2 or sha256(raw).hexdigest() != check:
                raise ValueError
            stamp, status, code, bind, response_hash = json.loads(raw)
            if (type(stamp) is not int or not previous < stamp <= time_ns()//1000000
                    or type(status) is not int or status != 400 or type(code) is not int
                    or code != (-2013 if seq else -5022)
                    or bind != BidExecution.refusal_key(row, client, code)
                    or len(response_hash)!=64 or bytes.fromhex(response_hash).hex()!=response_hash):
                raise ValueError
            previous = stamp
            events.append(stamp)
        if (cash is None) != (len(events)==3) or (loss is None) != (len(events)==3):
            raise ValueError
        return events, (pair,hour,digest,client)

    @staticmethod
    def refusal_key(row, client, code):
        fields = [row["digest"], row["pair"], client, row["limit"], row["requested"], code]
        return sha256(json.dumps(fields).encode()).hexdigest()

    @staticmethod
    def failure_code(error, row, client, method):
        """仅同次异常链。请求和响应只在这里核对，返回错误码及响应摘要。"""
        import ccxt
        import requests
        from urllib.parse import parse_qs, urlsplit
        from freqtrade.exceptions import RetryableOrderError
        post = method == "POST"
        cause = error.__cause__
        if (type(error) is not (InvalidOrderException if post else RetryableOrderError)
                or type(cause) is not (ccxt.OrderNotFillable if post else ccxt.OrderNotFound)
                or not isinstance(cause.__context__, requests.HTTPError)):
            raise ValueError
        http = cause.__context__
        reply = http.response
        request = http.request
        if (reply is None or reply.status_code != 400 or reply.history or request is None
                or request is not reply.request or request.method != method or request.url != reply.url):
            raise ValueError
        endpoint = urlsplit(request.url)
        if (endpoint.scheme != "https" or endpoint.netloc != "fapi.binance.com"
                or endpoint.path != "/fapi/v1/order" or endpoint.fragment
                or (endpoint.query if post else request.body)):
            raise ValueError
        def unique(fields):
            if len(dict(fields)) != len(fields):
                raise ValueError
            return dict(fields)
        payload = json.loads(reply.content,object_pairs_hook=unique)
        if (set(payload) != {"code","msg"} or type(payload["code"]) is not int
                or payload["code"] != (-5022 if post else -2013) or type(payload["msg"]) is not str):
            raise ValueError
        body = request.body if post else endpoint.query
        params = parse_qs(body.decode() if isinstance(body,bytes) else body,keep_blank_values=True,strict_parsing=True)
        if any(len(values)!=1 for values in params.values()):
            raise ValueError
        fields = {k:v[0] for k,v in params.items() if k not in ("signature","timestamp","recvWindow")}
        if fields.pop("symbol") != row["pair"].replace("/USDT:USDT","USDT"):
            raise ValueError
        if post:
            if (fields.pop("newClientOrderId") != client or fields.pop("type") != "LIMIT"
                    or fields.pop("side") != "BUY" or fields.pop("timeInForce") != "GTX"
                    or Decimal(fields.pop("price")) != Decimal(row["limit"])
                    or Decimal(fields.pop("quantity")) != Decimal(row["requested"])
                    or set(fields)-{"newOrderRespType"}):
                raise ValueError
        elif fields != {"origClientOrderId":client}:
            raise ValueError
        return payload["code"], sha256(reply.content).hexdigest()

    def check_refusal(self, packet, debit):
        """退出行情优先。查号用上次同一适配器和已经核过的预算。"""
        due = getattr(self, "refusal_due", None)
        if not due:
            return
        try:
            row, client, last, adapter = due
            if (self.bot.config["runmode"] != RunMode.DRY_RUN or self.bot.config["dry_run"] is not True
                    or self.bot.exchange.offline_adapter is not adapter or packet["observed"] <= last
                    or not debit(1)):
                return
            self.refusal_due = None
            with self.refusal_trace(row, client, "GET"):
                adapter.fetch_order(client, row["pair"], {"origClientOrderId":client}, count=0)
        except Exception:
            return

    @contextmanager
    def refusal_trace(self, row, client, method):
        from freqtrade.exchange.binance import Binance
        bot, s = self.bot, self.bot.strategy
        adapter = getattr(bot.exchange, "offline_adapter", None)
        if (type(adapter) is not Binance or not row or bot.config["runmode"] != RunMode.DRY_RUN
                or bot.config["dry_run"] is not True):
            yield
            return
        pair, hour = row["pair"], row["hour"]
        seq = 0
        if method=="GET":
            with self.decision_db() as db:
                proof, key = self.refusal(db,pair,hour)
                seq = len(proof)
                if seq not in (1,2) or s.journal is None or key[-1]!=client:
                    raise ValueError
                db.execute("INSERT INTO bid_refusal VALUES (?,?,?,NULL,NULL)",(pair,hour,seq))
        try:
            yield
        except Exception as exc:
            try:
                if adapter is not bot.exchange.offline_adapter:
                    raise ValueError
                code, evidence = self.failure_code(exc,row,client,method)
                bind = self.refusal_key(row,client,code)
                raw = json.dumps([time_ns()//1000000,400,code,bind,evidence]).encode()
                with self.decision_db() as db:
                    if seq:
                        if db.execute("""UPDATE bid_refusal SET data=?,hash=?
                                  WHERE pair=? AND hour=? AND seq=? AND data IS NULL AND hash IS NULL""",
                                  (raw,sha256(raw).hexdigest(),pair,hour,seq)).rowcount!=1:
                            raise ValueError
                    else:
                        db.execute("INSERT INTO bid_refusal VALUES (?,?,?,?,?)",
                                   (pair,hour,seq,raw,sha256(raw).hexdigest()))
                    if seq==2:
                        db.execute("UPDATE intent SET principal=NULL,loss=NULL WHERE pair=? AND hour=?",(pair,hour))
                    events, ident = self.refusal(db, pair, hour)
                    if ident[-1]!=client or len(events)!=seq+1:
                        raise ValueError
                    pending = db.execute("""SELECT 1 FROM intent LEFT JOIN bid_accept USING(pair,hour)
                        WHERE principal IS NOT NULL AND oid IS NULL LIMIT 1""").fetchone()
                if seq < 2:
                    self.refusal_due = row, client, events[-1], adapter
                else:
                    s.reserved.pop((pair,datetime.fromtimestamp(hour,UTC)),None)
                    if not pending:
                        s._pending = False
            except Exception:
                pass
            raise

    def reserve_client(self, pair, hour, at, request):
        """用 _send 支持的客户单号。提交本地记录后，才进入这一次原生模拟调用。"""
        from uuid import uuid4
        strategy = self.bot.strategy
        row = strategy.read_quote(strategy.journal, pair, hour)
        if (not row or row["decision"] != at or request["initial_order"] is not True
                or request["reduceOnly"] is not False or request["time_in_force"] != "PO"
                or request["pair"] != pair or request["side"] != "buy" or request["ordertype"] != "limit"
                or Decimal(str(request["rate"])) != Decimal(row["limit"])
                or Decimal(str(request["amount"])) != Decimal(row["requested"])):
            raise ValueError
        client = uuid4().hex
        with self.decision_db() as db:
            if db.execute("SELECT 1 FROM bid_unsent WHERE pair=? AND hour=?", (pair, row["hour"])).fetchone():
                raise ValueError
            if getattr(strategy, "_checked", None) is not None:
                strategy.save_context(db, row)
            key = pair, row["hour"], row["digest"], client
            db.execute("INSERT INTO remote.issued(pair,hour,digest,client) VALUES (?,?,?,?)", key)
            db.execute("INSERT INTO bid_client(pair,hour,digest,client) VALUES (?,?,?,?)", key)
        return client, row

    def identify(self, row, receipt, client, *, late):
        pair, when, digest = row["pair"], row["hour"], row["digest"]
        stamp, oid = receipt["timestamp"], receipt["id"]
        if (type(stamp) is not int or not row["decision"].value // 1000000 <= stamp < (when+3600)*1000
                or not isinstance(oid, str) or not oid or receipt["status"] not in ("open", "closed")
                or receipt["symbol"] != pair or receipt["side"] != "buy" or receipt["type"] != "limit"
                or receipt.get("reduceOnly", False) is not False
                or Decimal(row["limit"]) != Decimal(str(receipt["price"]))
                or Decimal(str(receipt["amount"])) != Decimal(row["minimum"])):
            raise ValueError
        with closing(sqlite3.connect(self.bot.strategy.journal, timeout=0)) as db, db:
            if db.execute("""UPDATE bid_client SET oid=?,stamp=? WHERE pair=? AND hour=? AND digest=?
                          AND client=? AND (oid IS NULL OR (oid=? AND stamp=?))
                          AND EXISTS (SELECT 1 FROM intent WHERE pair=? AND hour=? AND principal IS NOT NULL)
                          AND NOT EXISTS (SELECT 1 FROM bid_accept WHERE pair=? AND oid=? AND hour!=?)""",
                          (oid, stamp, pair, when, digest, client, oid, stamp,
                           pair, when, pair, oid, when)).rowcount != 1:
                raise ValueError
            if not late:
                db.execute("INSERT INTO bid_accept VALUES (?,?,?,?,?)", (pair, oid, stamp, when, digest))
                # 保留实收价量。旧回执没有客户号，不拿拟发值倒填。
                if receipt.get("clientOrderId") == client:
                    db.execute("INSERT INTO bid_receipt VALUES (?,?,?,?,?,?)",
                               (pair, when, oid, client, str(receipt["price"]), str(receipt["amount"])))

    def match_late(self, receipt):
        """迟来的原始回执只核归属。不补交易或正式受理，不释放占用。"""
        strategy = self.bot.strategy
        try:
            client = receipt["clientOrderId"]
            if not isinstance(client, str) or not client or receipt["timestamp"] > time_ns() // 1000000:
                return None
            with closing(sqlite3.connect(strategy.journal.resolve().as_uri()+"?mode=ro", uri=True, timeout=0)) as db:
                pair, when, digest = db.execute("""SELECT pair,hour,digest FROM bid_client
                    JOIN intent USING(pair,hour) WHERE client=? AND principal IS NOT NULL""", (client,)).fetchone()
            hour = datetime.fromtimestamp(when, UTC)
            row = strategy.read_quote(strategy.journal, pair, hour)
            if not row or row["digest"] != digest:
                return None
            self.identify(row, receipt, client, late=True)
            return pair, hour, receipt["id"]
        except (sqlite3.Error, LookupError, TypeError, ValueError, ArithmeticError, OSError, AttributeError):
            return None

    def empty(self, pair, oid, reply):
        """原生会删掉零成交的交易。只认撤回原件，不能拿本机看到的时间补撤单时间。"""
        try:
            status = reply["status"]
            if (status not in ("canceled", "expired") or reply["symbol"] != pair or reply["id"] != oid
                    or reply["type"] != "limit" or reply["side"] != "buy" or reply.get("reduceOnly", False) is not False
                    or Decimal(str(reply["filled"])) != 0):
                return
            with closing(sqlite3.connect(self.bot.strategy.journal.resolve().as_uri()+"?mode=rw", uri=True,
                                         timeout=0)) as db, db:
                hour, stamp, client, price, amount = db.execute("""SELECT hour,stamp,client,price,amount
                    FROM bid_receipt JOIN bid_client USING(pair,hour,oid,client)
                    JOIN bid_accept USING(pair,hour,oid,stamp,digest) WHERE pair=? AND oid=?""", (pair, oid)).fetchone()
                if (reply["clientOrderId"] != client or Decimal(str(reply["price"])) != Decimal(price)
                        or not Decimal(str(reply["remaining"])) == Decimal(str(reply["amount"])) == Decimal(amount)):
                    return
                raw = reply.get("info") or {}
                ended = raw.get("updateTime")
                if ended is not None and (type(ended) is not int or not stamp <= ended <= time_ns() // 1000000):
                    return
                # CCXT 缺原始 time 时会用 updateTime 作 timestamp，不当作新受理。
                if reply["timestamp"] != stamp and not ("time" not in raw and reply["timestamp"] == ended):
                    return
                if raw and (raw.get("time", stamp) != stamp or str(raw["orderId"]) != oid
                            or raw["symbol"] != pair.replace("/USDT:USDT", "USDT") or raw["clientOrderId"] != client
                            or raw["type"] != "LIMIT" or raw["side"] != "BUY" or raw["status"] != status.upper()
                            or raw["positionSide"] != "BOTH" or raw["timeInForce"] != "GTX" or raw["reduceOnly"] is not False
                            or Decimal(raw["price"]) != Decimal(price) or Decimal(raw["origQty"]) != Decimal(amount)
                            or Decimal(raw["executedQty"]) != 0):
                    return
                db.execute("""INSERT INTO bid_empty VALUES (?,?,?,?,?) ON CONFLICT(pair,hour) DO UPDATE
                    SET status='conflict',ended=NULL WHERE oid!=excluded.oid OR status!=excluded.status
                    OR ended IS NOT excluded.ended""", (pair, hour, oid, status, ended))
        except (sqlite3.Error, LookupError, TypeError, ValueError, ArithmeticError, OSError, AttributeError):
            return  # 缺凭据只影响回放，不拦退出。

    def partial(self, trade, order, order_obj, reason, replacing=False):
        if trade.enter_tag == "DeepBid" and not order.get("filled") and self.bot.config["runmode"] == RunMode.DRY_RUN:
            pair, oid = trade.pair, order_obj.order_id
            exchange = self.bot.exchange
            cancel = exchange.cancel_order_with_result
            reply = order

            def observed(*args, **kwargs):
                nonlocal reply
                try:
                    reply = cancel(*args, **kwargs)
                except DDosProtection:
                    raise
                except (TemporaryError, TimeoutError):
                    if not isinstance(self.bot.strategy, ExitOnlyBid) or order.get("status") != "open":
                        raise
                    # 仍按本拍读到的未结委托处理，下一轮复读，不认作已撤，不阻断其他仓退出。
                    return order
                return reply

            exchange.cancel_order_with_result = observed
            try:
                removed = self.native_cancel(trade, order, order_obj, reason, replacing)
            finally:
                exchange.cancel_order_with_result = cancel
            if removed:
                self.empty(pair, oid, reply)
            return removed
        if trade.enter_tag != "DeepBid" or not order.get("filled") or order.get("status") != "open":
            return self.native_cancel(trade, order, order_obj, reason, replacing)
        exchange, strategy = self.bot.exchange, self.bot.strategy
        oid = order_obj.order_id
        try:
            before = exchange.fetch_order(oid, trade.pair)
            if not isinstance(before, dict):
                raise ExchangeError("未核到委托")
            if not strategy.remember_first(trade, order_obj, before.get("trades", ())):
                strategy.review = None
            if strategy.partial_intent(trade, order_obj, before) == "withdraw":
                try:
                    exchange.cancel_order_with_result(oid, trade.pair, order_obj.amount)
                except (ExchangeError, TimeoutError):
                    pass
            after = exchange.fetch_order(oid, trade.pair)
        except (ExchangeError, TimeoutError):
            after = order  # 仍用本轮已核回报检查持仓，不当作撤成。
        if strategy.partial_receipt(trade, order_obj, after, attempted=True) == "settle":
            return self.native_cancel(trade, after, order_obj, reason, replacing)

        # 原生汇总不含未终结的部分成交。按交易所实仓和已读成交量认回，保留原号。
        strategy.review = None
        try:
            pos, = exchange.fetch_positions([trade.pair])
            if (pos["symbol"] == trade.pair and pos["side"] == "long" and pos["contractSize"] == 1
                    and after["symbol"] == trade.pair and after["id"] == oid and after["side"] == "buy"
                    and after["type"] == "limit" and 0 < Decimal(str(after["filled"])) <= Decimal(str(order_obj.amount))
                    and Decimal(str(pos["contracts"])) == Decimal(str(after["filled"])) > 0):
                trade.amount = float(pos["contracts"])
                Trade.commit()
        except (ExchangeError, TimeoutError, ValueError, KeyError, TypeError, ArithmeticError):
            pass  # 本仓继续复读，不阻止其他仓退出。
        return False

    def after_fill(self, trade, order, send_msg):
        if (order.ft_order_side == trade.entry_side and not order.ft_is_open
                and trade.enter_tag == "DeepBid" and trade.open_sl_orders):
            self.resizing = trade
        try:
            return self.native_fill(trade, order, send_msg)
        finally:
            self.resizing = None

    def stop(self, trade, allow_nonblocking=False):
        if trade is not self.resizing or not trade.is_open or allow_nonblocking:
            return self.native_stop(trade, allow_nonblocking)
        old = list(trade.open_sl_orders)
        if any(o.safe_remaining >= trade.amount for o in old):
            return trade
        if not self.bot.create_stoploss_order(trade, trade.stoploss_or_liquidation):
            return trade
        exchange = self.bot.exchange
        try:
            new, = [o for o in trade.open_sl_orders if o not in old]
            ack = exchange.fetch_stoploss_order(new.order_id, trade.pair)
            if (ack["id"] == new.order_id and ack["symbol"] == trade.pair
                    and ack["status"] == "open" and ack["side"] == "sell"
                    and ack["workingType"] == "MARK_PRICE" and ack["reduceOnly"] is True
                    and ack["remaining"] >= trade.amount and ack["stopPrice"] >= trade.stop_loss):
                for prior in old:
                    row = exchange.cancel_stoploss_order_with_result(prior.order_id, trade.pair, prior.amount)
                    prior.update_from_ccxt_object(row)
            else:
                self.bot.strategy.review = None
        except (ExchangeError, TimeoutError, ValueError, KeyError, TypeError):
            self.bot.strategy.review = None
        return trade
