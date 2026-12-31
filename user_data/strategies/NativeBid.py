"""#497 单标签离线回调。只在测试中与 BouncePair 组合，不是可启用的生产策略。"""
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timedelta
from hashlib import sha256
from time import time_ns
from decimal import Decimal, ROUND_CEILING
from fractions import Fraction
from typing import NamedTuple

import ccxt
import pandas as pd
from freqtrade.exchange import amount_to_contract_precision
from freqtrade.enums import RunMode

from user_data import DeepBid


HOUR = timedelta(hours=1)


@dataclass(frozen=True)
class Warmup:
    start: pd.Timestamp
    dtype: str
    closes: tuple = field(repr=False)
    prepared_ns: int = field(default_factory=time_ns, compare=False)


class Bid(NamedTuple):
    hour: pd.Timestamp
    theoretical: Decimal
    limit: Decimal
    stop: Decimal
    tick: Decimal
    prior: Warmup


def quote(close, hour, tick):
    """保留登记原价。提交价向下取整，标记价止损向上取整。"""
    hour = pd.Timestamp(hour).tz_convert("UTC")
    prior = close.loc[close.index < hour].copy()
    raw = DeepBid.price(prior, hour)
    step = Decimal(str(tick))
    if raw is None or not step.is_finite() or step <= 0:
        return None
    theoretical = Decimal(str(raw))
    limit = theoretical // step * step
    stop = (DeepBid.stop_price(limit) / step).to_integral_value(rounding=ROUND_CEILING) * step
    if 0 < stop < limit:
        return Bid(hour, theoretical, limit, stop, step, Warmup(prior.index[0], str(prior.dtype), tuple(prior.tolist())))


class Exposure(NamedTuple):
    principal: Fraction
    loss: Fraction


class Terms(NamedTuple):
    step: Decimal
    minimum: Decimal  # 本拍 Freqtrade 和交易所共同允许的最小数量
    mark: Decimal
    cap: Decimal
    hours: int

    @staticmethod
    def sent_amount(amount, step):
        return Decimal(str(amount_to_contract_precision(amount, float(step), ccxt.TICK_SIZE, 1)))

    def cost(self, price, amount):
        if (type(self.hours) is not int or self.hours < 1
                or not all(v.is_finite() and v > 0 for v in (price, self.step, self.minimum, self.mark, self.cap))):
            raise ValueError
        if self.sent_amount(amount, self.step) != self.minimum:
            raise ValueError
        nominal = Fraction(price) * Fraction(self.minimum)
        fee = (Fraction(max(price, self.mark)) * Fraction(self.minimum)
               * Fraction(self.cap) * (1 + 4 // self.hours))
        # 25% 止损外留 22 基点，按最坏五个整点算资金费，不预支止损取整节省额。
        return Exposure(max(nominal, Fraction(str(amount)) * Fraction(price)),
                        nominal * Fraction(2522, 10000) + fee)


class Review(NamedTuple):
    at: pd.Timestamp
    days: int
    sum_bp: Fraction  # 已核成交日净额除以当日入场额，换算成基点后逐日相加
    expected: int  # 只计已挂、有效期内有量且穿价千一、先后与终态都能核实的订单
    missed: int
    day_bp: Fraction  # 整户含浮亏，已剔除划转
    stopped: bool

    def permits(self, now, rule):
        return (self.at == now and self.stopped is False
                and all(type(n) is int for n in (self.days, self.missed, self.expected))
                and self.days >= 0 and 0 <= self.missed <= self.expected
                and self.day_bp >= -rule["日亏基点"]
                and (self.days < rule["成交日"] or self.sum_bp >= self.days * rule["日均基点"])
                and (self.expected < 30 or self.missed * 10000 <= self.expected * rule["漏成基点"]))


def bid_hit(o, ms):
    """回执同毫秒不猜先后。边界逐笔缺失时，只认全在挂期内的分钟。"""
    start, end = o["timestamp"], o["end"]
    price = Fraction(str(o["price"]))
    bar = start//60000*60000
    # 已成交单原来把末毫秒包含进交收区间，漏成按交易所终态毫秒另核。
    paid = bool(Fraction(str(o["filled"])))
    if paid and "terminal" not in o and end % 3600000 == 0:
        raise ValueError  # 旧件的交收截止被整点截断，不能还原定案时刻。
    stop = o.get("terminal", end - paid)
    if not (type(start) is type(end) is type(stop) is int and 0 < start <= stop <= end <= ms
            and end-stop <= paid and start <= o["start"] < end):
        raise ValueError
    uncertain = False
    if len(o["bars"]) != len(range(bar, end, 60000)):
        # 旧封存件有的从下一分钟开始，没有覆盖首分钟。
        bar = (start+59999)//60000*60000
        if o["start"] not in (bar, start) or len(o["bars"]) != len(range(bar, end, 60000)):
            raise ValueError
        uncertain = True
    hit = False
    details = {at: fills for at, fills in o.get("boundaries", [])}
    if len(details) != len(o.get("boundaries", [])):
        raise ValueError
    for i, (at, low, volume) in enumerate(o["bars"]):
        low, volume = Fraction(str(low)), Fraction(str(volume))
        if at != bar + 60000*i or at+60000 > ms or low <= 0 or volume < 0:
            raise ValueError
        if volume and 1000*low <= 999*price:
            if start < at and at+60000 <= stop:
                hit = True
            elif at not in details:
                uncertain = True
            else:
                # 明细必须为该币完整一分钟，和原有分钟的量、最低价对上。
                last, previous, total, minimum = at, None, 0, None
                for symbol, number, timestamp, px, qty in details.pop(at):
                    px, qty = Fraction(str(px)), Fraction(str(qty))
                    if (symbol != o["symbol"] or type(number) is not int or number < 0
                            or previous is not None and number <= previous or type(timestamp) is not int
                            or not last <= timestamp < at+60000 or min(px, qty) <= 0):
                        raise ValueError
                    # 缺号不能证明挂期里未穿；同币同分钟的实收成交仍可作正向见证。
                    uncertain |= previous is not None and number != previous+1
                    last, previous, total = timestamp, number, total+qty
                    minimum = px if minimum is None else min(px,minimum)
                    if px*1000 <= price*999:
                        hit |= start < timestamp < stop
                        uncertain |= timestamp in (start, stop)
                if total != volume or minimum != low:
                    raise ValueError
    if details:
        raise ValueError
    return True if hit else None if uncertain else False


def bid_misses(hits, limit, minimum=30):
    """同刻终态合并。可疑未成全算、已成只补至起算线，为漏成率上界。"""
    if minimum != 30:
        raise ValueError
    count = miss = paid = empty = 0
    possible = False
    # 求能否一直不停时，可疑漏成全不算最有利。未满30保留每种分母，
    # 满30后同一漏成数下分母越大越有利。已经触发的路径不能再复活。
    safe = {0}
    for end in sorted(hits):
        for hit, missed in hits[end]:
            if hit is None:
                empty += missed
                paid += not missed
                if not missed:
                    safe |= {n+1 for n in safe}
                    safe = {n for n in safe if n < 30 or n == max(safe)}
            elif hit:
                count += 1
                miss += missed
                safe = {n+1 for n in safe}
        safe = {n for n in safe if n < 30 or miss*10000 <= n*limit}
        possible |= (count+paid+empty >= 30
                     and (miss+empty)*10000 > max(30, count+empty)*limit)
    return count, miss, not safe, possible


class NativeBid:
    simulation_modes = (RunMode.BACKTEST,)
    stoploss = -.25
    can_short = False

    def __init__(self, config):
        if config.get("runmode") not in self.simulation_modes or config.get("dry_run") is not True:
            raise ValueError("只供离线模拟")
        orders = config["order_types"]
        if not (config["stoploss"] == config["按标签止损"]["DeepBid"] == self.stoploss
                and orders["entry"] == "limit" and config["order_time_in_force"]["entry"] == "PO"
                and orders["stoploss_on_exchange"] is True and orders["stoploss_price_type"] == "mark"
                and orders["exit"] == orders["stoploss"] == "market"
                and config["unfilledtimeout"]["entry"] == 60 and config["unfilledtimeout"]["unit"] == "minutes"
                and config["custom_price_max_distance_ratio"] == 1):
            raise ValueError("离线配置不符")
        super().__init__(config)
        self.order_types = orders
        self.order_time_in_force = config["order_time_in_force"]
        self.bids = {}
        self.claimed = set()
        self.budget = None
        self.reserved = {}
        self.review = None
        self.halted = self.gap = self.withdrawn = False

    def prepare(self, pair, close, hour, tick):
        self.bids.pop(pair, None)
        bid = quote(close, hour, tick)
        if bid is not None:
            self.bids[pair] = bid
        return bid

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"] = dataframe["enter_short"] = 0
        dataframe["enter_tag"] = None
        if bid := self.bids.get(metadata["pair"]):
            rows = dataframe["date"] + HOUR == bid.hour
            dataframe.loc[rows, "enter_long"] = 1
            dataframe.loc[rows, "enter_tag"] = "DeepBid"
        return dataframe

    def custom_entry_price(self, pair, trade, current_time, proposed_rate, entry_tag, side, **kwargs):
        bid = self.bids.get(pair)
        if (trade is None and entry_tag == "DeepBid" and side == "long" and bid
                and bid.hour <= current_time < bid.hour + HOUR):
            return float(bid.limit)

    def _trial(self, tag, pair=None, at=None):
        if tag != "DeepBid":
            return super()._trial(tag, pair, at)
        return (self.review is not None and self.review.permits(at, self.config["撤下"][tag])
                and not self.halted and not self.gap and not self.withdrawn)

    def load_budget(self, at, available, room, terms, *, booked, pending, finished, checked):
        """按币、整点核本拍。可用余额已扣持仓和已挂保证金，在途尚未扣。"""
        self.budget = None
        try:
            if checked is not True or booked.keys() & pending.keys() or finished & (booked.keys() | pending.keys()):
                return False
            active = booked | pending
            if (active.keys() & (self.claimed - self.reserved.keys())
                    or self.reserved.keys() - active.keys() - finished
                    or any(active[k] != self.reserved[k] for k in self.reserved.keys() & active.keys())):
                return False
            if any(not isinstance(v, Exposure) or any(not isinstance(x, Fraction) or x <= 0 for x in v)
                   for v in active.values()):
                return False
            free = Fraction(str(available)) - sum(v.principal for v in pending.values())
            left = Fraction(str(room)) - sum(v.loss for v in active.values())
            if self.config["runmode"] == RunMode.DRY_RUN and not self.record(active, finished):
                return False
            self.claimed.update(finished, active)
            self.reserved = active
            self.budget = (at, free, left, dict(terms))
            return True
        except (ValueError, TypeError, ArithmeticError, AttributeError, KeyError):
            return False

    def reserve_quote(self, pair, bid, at, amount, minimum, cost, *, step=None):
        # 同一事务先存决定和原始收盘价。没有交易所回执，不能据此认定已挂或成交。
        try:
            when = int(bid.hour.timestamp())
            prior = bid.prior
            row = dict(pair=pair, hour=when, decision=at.isoformat(), prepared_ns=prior.prepared_ns,
                       start=prior.start.isoformat(), tick=str(bid.tick), dtype=prior.dtype,
                       closes=prior.closes, theoretical=str(bid.theoretical),
                       limit=str(bid.limit), stop=str(bid.stop), requested=str(amount), minimum=str(minimum),
                       amount_step=str(step) if step is not None else None)
            data = json.dumps(row, separators=(",", ":"), allow_nan=False).encode()
            with closing(sqlite3.connect(self.journal, timeout=0)) as db, db:
                db.execute("INSERT INTO intent VALUES (?,?,?,?)", (pair, when, str(cost.principal), str(cost.loss)))
                db.execute("""CREATE TABLE IF NOT EXISTS bid_quote (
                    pair TEXT, hour INTEGER, data BLOB, digest TEXT, PRIMARY KEY(pair, hour))""")
                db.execute("INSERT INTO bid_quote VALUES (?,?,?,?)", (pair, when, data, sha256(data).hexdigest()))
            return True
        except Exception:
            self.budget = self.journal = None  # 提交结果不明，重启核原账，不补写历史。
            return False

    @staticmethod
    def read_quote(journal, pair, hour):
        """按占用原键只读。连续分钟索引由整点和根数确定，不能用成交价倒推预热。"""
        try:
            hour = pd.Timestamp(hour).tz_convert("UTC")
            when = int(hour.timestamp())
            with closing(sqlite3.connect(journal.resolve().as_uri()+"?mode=ro", uri=True, timeout=0)) as db:
                data, digest = db.execute("""SELECT data,digest FROM bid_quote JOIN intent USING(pair,hour)
                                             WHERE pair=? AND hour=?""", (pair, when)).fetchone()
            if sha256(data).hexdigest() == digest:
                return NativeBid.decode_quote(data, digest, pair, hour)
        except (sqlite3.Error, OSError, ArithmeticError, KeyError, ValueError, TypeError, AttributeError, IndexError):
            return None

    @staticmethod
    def decode_quote(data, digest, pair, hour):
        when = int(hour.timestamp())
        row = json.loads(data)
        at = pd.Timestamp(row["decision"])
        if row["pair"] != pair or row["hour"] != when or not hour <= at < hour+HOUR:
            return None
        values = row.pop("closes")
        idx = pd.date_range(start=row["start"], periods=len(values), freq="min")
        if idx[-1] + pd.Timedelta("1min") != hour:
            return None
        close = pd.Series(values, index=idx, dtype=row.pop("dtype"))
        bid = quote(close, hour, row["tick"])
        if bid and all(Decimal(row[k]) == getattr(bid, k) for k in ("theoretical", "limit", "stop")):
            return dict(row, decision=at, close=close, digest=digest)

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force,
                            current_time, entry_tag, side, **kwargs):
        # 原生可能回退到现价或钳位。发前必须和整点核出的可提交价相同。
        try:
            bid = self.bids[pair]
            key = pair, bid.hour
            if (entry_tag != "DeepBid" or side != "long" or order_type != "limit" or time_in_force != "PO"
                    or not bid.hour <= current_time < bid.hour + HOUR or Decimal(str(rate)) != bid.limit
                    or not 0 < amount < float("inf") or key in self.claimed or not self._trial(entry_tag, pair, current_time)):
                return False
            at, free, left, terms = self.budget
            if at != current_time or not isinstance(terms[pair], Terms) or any(symbol == pair for symbol, _ in self.reserved):
                return False
            cost = terms[pair].cost(bid.limit, amount)
            if cost.principal > free or cost.loss >= left:
                return False
            if self.config["runmode"] == RunMode.DRY_RUN and not self.reserve_quote(
                    pair, bid, current_time, amount, terms[pair].minimum, cost, step=terms[pair].step):
                return False
            self.budget = (at, free - cost.principal, left - cost.loss, terms)
            self.reserved[key] = cost
            self.claimed.add(key)
            return True
        except Exception:
            return False

    @staticmethod
    def partial_receipt(trade, order, receipt, *, attempted):
        """原生处理部分成交后按原号复查。只返回下一步，不发委托。"""
        try:
            if (trade.enter_tag != "DeepBid" or trade.is_short is not False
                    or not order.order_id or order.order_id != receipt["id"]
                    or trade.pair != receipt["symbol"] or order.ft_order_side != receipt["side"]
                    or receipt["side"] != "buy" or order.order_type != receipt["type"]
                    or receipt["type"] != "limit"
                    or not 0 < Decimal(str(order.price)) == Decimal(str(receipt["price"]))):
                return "query"
            qty, filled, left = (Decimal(str(receipt[k])) for k in ("amount", "filled", "remaining"))
            if (qty != Decimal(str(order.amount)) or left < 0 or filled + left != qty
                    or not 0 < Decimal(str(order.filled)) <= filled <= qty):
                return "query"
            if receipt["status"] in ("canceled", "expired") or (receipt["status"] == "closed" and not left):
                return "settle"
            if receipt["status"] == "open" and left and attempted is False:
                return "withdraw"
        except (KeyError, TypeError, ArithmeticError, AttributeError):
            pass
        return "query"

    def partial_intent(self, trade, order, receipt):
        """单笔进场，发撤余请求前持久化。回报不明或重启只按原号查。"""
        try:
            saved = trade.get_custom_data("bid_withdraw")
            action = self.partial_receipt(trade, order, receipt, attempted=saved is not None)
            if saved is not None and saved != order.order_id:
                return "query"
            if action == "withdraw":
                trade.set_custom_data("bid_withdraw", order.order_id)
                if trade.get_custom_data("bid_withdraw") != order.order_id:
                    return "query"
            return action
        except Exception:
            return "query"  # 本机未核清时不重复请求，仍需核当前保护量

    @staticmethod
    def remember_first(trade, order, fills):
        """首笔已核买入成交才启动持有时钟。撤余确认时间和末成时间不能延长持有。"""
        try:
            quantities = {}
            for fill in fills:
                key, when = fill["id"], fill["timestamp"]
                qty = Decimal(str(fill["amount"]))
                if (not key or key in quantities or fill["order"] != order.order_id
                        or fill["symbol"] != trade.pair or fill["side"] != "buy"
                        or not qty.is_finite() or qty <= 0 or type(when) is not int
                        or when < int(order.order_date_utc.timestamp() * 1000)):
                    return False
                quantities[key] = (when, qty)
            if not quantities or sum(q for _, q in quantities.values()) != Decimal(str(order.filled)):
                return False
            first = min(t for t, _ in quantities.values())
            old = trade.get_custom_data("bid_first_ms")
            if old is not None:
                return first == old
            trade.set_custom_data("bid_first_ms", first)
            return trade.get_custom_data("bid_first_ms") == first
        except Exception:
            return False

    def check_entry_timeout(self, pair, trade, order, current_time, **kwargs):
        if trade.enter_tag != "DeepBid":
            return super().check_entry_timeout(pair, trade, order, current_time, **kwargs)
        # 不随下一小时的新报价延长旧单，不把瞬间缺少增险许可当作撤单信号。
        end = pd.Timestamp(order.order_date_utc).tz_convert("UTC").floor("h") + HOUR
        return bool(order.filled or self.halted or self.gap or current_time >= end
                    or self.withdrawn or self.review is not None and self.review.stopped is True)

    @classmethod
    def range_exit(cls, trade, current_time, bars):
        if trade.enter_tag != "DeepBid":
            return super().range_exit(trade, current_time, bars)
        first = trade.date_entry_fill_utc
        try:
            saved = trade.get_custom_data("bid_first_ms")
            if type(saved) is int:
                seen = pd.Timestamp(saved, unit="ms", tz="UTC")
                if trade.open_date_utc <= seen and (first is None or seen < first):
                    first = seen
        except Exception:
            pass  # 读取附加记录失败时仍判原生时钟
        if first is None and trade.amount > 0:
            first = trade.open_date_utc
        if first is not None and current_time >= first + 4 * HOUR:
            return "elapsed"
