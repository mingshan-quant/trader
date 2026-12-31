"""远价限价买单。原生交易库按整点锁定客户号，已成和可成余量都要保留预算。"""
from dataclasses import asdict, dataclass, field
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_CEILING
from hashlib import sha256
from itertools import groupby
from typing import NamedTuple

import ccxt
from freqtrade.persistence import Trade
from user_data import DeepBid
from freqtrade.exchange import amount_to_contract_precision


HOUR = timedelta(hours=1)


def dec(x):
    v = Decimal(str(x))
    if not v.is_finite():
        raise ValueError("缺数")
    return v


def up(x, step):
    return (x / step).to_integral_value(rounding=ROUND_CEILING) * step


def utc(t):
    if t.utcoffset() is None:
        raise ValueError("缺时区")
    return t.astimezone(timezone.utc)


def lot(amount, step):
    return dec(amount_to_contract_precision(float(amount), float(step), ccxt.TICK_SIZE, 1))


def decision_key(pair, hour):
    """同币、同挂单小时只对应一个决定。单号本身不证明已挂。"""
    symbol = pair.replace("/USDT:USDT", "USDT")
    return "DB-" + utc(hour).strftime("%Y%m%d%H") + "-" + sha256(symbol.encode()).hexdigest()[:20]


@dataclass(frozen=True)
class Bid:
    pair: str
    hour: datetime
    rank: int
    price: Decimal
    stop: Decimal
    step: Decimal
    quantity: Decimal
    stake: Decimal

    @property
    def key(self):
        # 本地持久化与交易所原号查单共用。一次决定只有一个号。
        return decision_key(self.pair, self.hour)

    @property
    def margin(self):
        return self.price * self.quantity

    def reserve(self, mark, cap, next_time, interval, *, quantity=None, until=None):
        """一倍保证金加止损、22 基点成本和最迟成交后四小时内的资金费估算。"""
        mark, cap, next_time = dec(mark), dec(cap), utc(next_time)
        if mark <= self.stop or cap < 0 or next_time < self.hour or interval < HOUR:
            raise ValueError("资金费资料不齐")
        periods = 0
        horizon = until or self.hour + 5 * HOUR
        while next_time < horizon:
            periods += 1
            next_time += interval
        q = self.quantity if quantity is None else quantity
        return q * (self.price * Decimal("1.2522") + max(mark, self.price) * cap * periods)


def quote(hour, rank, close, market, minimum):
    """minimum 为 Exchange.get_min_pair_stake_amount。只接受按币计量的线性 USDT 永续。"""

    if (market["active"] is not True or not market["linear"] or not market["swap"]
            or market["settle"] != "USDT" or market["contractSize"] != 1):
        raise ValueError("合约不适用")
    pair, limits = market["symbol"], market["limits"]
    tick, step = (dec(market["precision"][k]) for k in ("price", "amount"))
    raw = DeepBid.price(close, hour)
    if raw is None or min(step, tick) <= 0:
        raise ValueError("挂价或精度不明")
    price = dec(raw) // tick * tick
    stop = up(DeepBid.stop_price(price), tick)
    if not 0 < stop < price:
        raise ValueError("止损价档不适用")
    native = dec(minimum(pair, float(price), -.25, 1))
    qty = max(lot(float(native) / float(price), step), up(dec(limits["amount"]["min"]), step),
              up(dec(limits["cost"]["min"]) / price, step))
    if native <= 0 or qty <= 0 or lot(qty, step) != qty:
        raise ValueError("不能核准最小量")
    for name, value in (("price", stop), ("price", price), ("amount", qty), ("cost", qty * price)):
        bound = limits[name]
        if value < dec(bound["min"]) or bound["max"] is not None and value > dec(bound["max"]):
            raise ValueError("超合约过滤器")
    stake = max(native, qty * price)
    if lot(float(stake) / float(price), step) != qty:
        stake = (qty + step / 2) * price
    if stake < native or lot(float(stake) / float(price), step) != qty:
        raise ValueError("原生数量有差")
    return Bid(pair, hour, rank, price, stop, step, qty, stake)


def committed(hour, history, positions, funding, other):
    """按客户单号核占用。positions 每笔传实际余仓和已平量，other 为其他策略风险与额外滑点。"""
    cost, occupied = dec(other), set()
    if cost < 0 or set(positions) != {k for k, x in history.items() if not x.flat}:
        raise ValueError("既有占用未核平")
    for key, (held, exited) in positions.items():
        x = history[key]
        b = x.bid
        held, exited = dec(held), dec(exited)
        if (key != b.key or x.blocked or b.pair in occupied or min(held, exited) < 0
                or held + exited != x.cumulative or x.cumulative != sum(q for _, q in x.fills.values())):
            raise ValueError("成交或保护未核平")
        occupied.add(b.pair)
        # 撤单未确认仍计可成余量。已挂的止损单不再占一份买单预算。
        qty = held + (0 if x.terminal else b.quantity - x.cumulative)
        if qty:
            rates = funding[b.pair.replace("/USDT:USDT", "USDT")]
            if utc(rates[2]) < hour:
                raise ValueError("资金费过期")
            until = (x.first or max(hour, b.hour + HOUR)) + 4 * HOUR
            cost += b.reserve(*rates, quantity=qty, until=until)
    return cost, occupied


def plan(hour, turnover, closes, markets, funding, minimum, remaining, *, history, positions, other):
    """只传已核上月加密合约榜和连续预热。remaining 是离账户全停线的原始余量。
    返回可挂、跳过、已有和拟挂的合计风险占用。
    从榜首累计，第一笔碰线就截去整个榜尾。受限或资料缺失的币不换别的币补。
    """

    hour, remaining = utc(hour), dec(remaining)
    if hour.minute or hour.second or hour.microsecond:
        raise ValueError("只算 UTC 整点")
    bids, skipped = {}, {}
    names = DeepBid.pool(turnover)
    try:
        cost, occupied = committed(hour, history, positions, funding, other)
    except (LookupError, ValueError, ArithmeticError, TypeError, AttributeError):
        return {}, dict.fromkeys(names, "已有风险未核平"), None
    for rank, name in enumerate(names):
        try:
            market = markets[name]
            if market["id"] != name or market["symbol"] != name[:-4] + "/USDT:USDT":
                raise ValueError("币名不符")
            if market["symbol"] in occupied:
                skipped[name] = "已有持仓或在途委托"
                continue
            bid = quote(hour, rank, closes[name], market, minimum)
            required = bid.reserve(*funding[name])
        except (LookupError, ValueError, ArithmeticError, TypeError, AttributeError):
            skipped[name] = "行情、过滤器或成本未核准"
            continue
        if cost + required >= remaining:
            skipped.update(dict.fromkeys(names[rank:], "全成预算不足"))
            break
        cost += required
        bids[bid.pair] = bid
    return bids, skipped, cost


class Protection(NamedTuple):
    stop: Decimal
    position: Decimal
    reduce: Decimal
    reason: str

    def exit_request(self):
        """供 Freqtrade 的退出通道处理。只读回可平余量，不自行发单。"""
        if self.reduce:
            return dict(side="sell", ordertype="market", amount=float(self.reduce), reduceOnly=True)


@dataclass
class Intent:
    """一张限价买单的累计快照。没回音时按 bid.key 查，不重发。"""
    bid: Bid
    fills: dict = field(default_factory=dict)
    cumulative: Decimal = Decimal(0)
    terminal: bool = False
    flat: bool = False
    uncovered: datetime | None = None
    last_covered: datetime | None = None
    blocked: bool = False
    query_stop: str | None = None
    reason: str = ""
    order_id: str | None = None
    trade_id: int | None = None
    claimed: bool = False
    sent: bool = False
    issue_tip: str | None = None
    resting: list | None = None

    @property
    def first(self):
        return min((t for t, _ in self.fills.values()), default=None)

    def receive(self, key, status, cumulative, fills):
        """调用方按客户单号与交易所订单号核对后传入 (成交号, 交易所时刻, 数量)。"""
        if key != self.bid.key or status not in {"NEW","PARTIALLY_FILLED","FILLED","CANCELED","EXPIRED","REJECTED"}:
            raise ValueError("委托未核准")
        qty = dec(cumulative)
        known = self.fills.copy()
        for ident, at, amount in fills:
            row = utc(at), dec(amount)
            if ident is None or not str(ident) or row[1] <= 0 or row[0] < self.bid.hour or known.setdefault(str(ident), row) != row:
                raise ValueError("成交冲突")
        total = sum(q for _, q in known.values())
        if (not 0 <= qty <= self.bid.quantity or total > self.bid.quantity
                or status == "FILLED" and qty != self.bid.quantity):
            raise ValueError("成交量不符")
        self.fills = known
        if max(total, qty) > self.cumulative:
            self.resting = None
            self.flat = self.terminal = False
            self.blocked = True
        self.cumulative = max(total, qty, self.cumulative)
        if qty == self.cumulative and status not in {"NEW", "PARTIALLY_FILLED"}:
            self.terminal = True

    def confirm_flat(self, position, exited):
        """撤单回执不能证明无仓。交易所、库与成交都核平后才释放此币。"""
        self.flat = (self.terminal and dec(position) == 0 and dec(exited) == self.cumulative
                     == sum(q for _, q in self.fills.values()))
        if self.flat:
            self.blocked = False
            self.query_stop = None
        return self.flat

    def protection(self, now, position, covered, mark, pending, halted=False, *, rejected=False, unanswered=None):
        """返回标记价止损触发价、应保护量、尚需只减仓市价卖出的量及原因。
        pending 是查清后的在途只减仓量，未知传 None。止损没回音时传原号，
        按 query_stop 追查，不重复挂。保护未确定期间，所有币停止新入场。
        """
        now, position = utc(now), dec(position)
        if halted:
            self.reason = "halt"
        elif position > 0:
            if covered is True:
                self.uncovered, self.last_covered, self.query_stop = None, now, None
            else:
                # 首成或撤余期间的新成交迟报，都不能重新送三十秒。
                fills = (t for t, _ in self.fills.values() if self.last_covered is None or t > self.last_covered)
                self.uncovered = min(self.uncovered or now, min(fills, default=now))
            if unanswered and covered is not True:
                self.query_stop = self.query_stop or unanswered
            if rejected:
                self.reason, self.query_stop = "rejected", None
            elif self.first and now >= self.first + 4 * HOUR:
                self.reason = "elapsed"
            elif self.uncovered and now - self.uncovered >= timedelta(seconds=30):
                self.reason = "uncovered"
            elif not self.reason and mark is not None and 0 < dec(mark) <= self.bid.stop:
                self.reason = "mark"
        self.blocked = bool(position and (covered is not True or self.reason))
        left = max(0, position - dec(pending)) if self.reason and pending is not None and dec(pending) >= 0 else 0
        return Protection(self.bid.stop, position, left, self.reason)


@dataclass(frozen=True)
class Result:
    """每个已成客户单号只有一行。entry 为实付入场名义，net 为核完手续费、资金费和成交价的净额。"""
    bid: Bid
    first: datetime
    entry: Decimal
    end: datetime | None = None
    net: Decimal | None = None

    @classmethod
    def settled(cls, bid, fills, net):
        """只接实盘核账已核过的整笔成交和净额。部分成交都算入场，不加退出额。"""
        def when(row):
            return datetime.fromtimestamp(int(row["time"]) / 1000, timezone.utc)
        return cls(bid, when(fills[0]), sum(dec(r["quoteQty"]) for r in fills if r["side"] == "BUY"),
                   when(fills[-1]), dec(net))


def review(results, expected, account_days, now):
    """按已核首成重排，避免回执迟到改错第六仓。expected 只含实挂期间穿价且终态已核的客户单号。
    account_days 用全账户日收益率，含第六仓、浮盈亏，已剔除出入金。撤下只作用于新单。
    """
    groups = expected if isinstance(expected, dict) else dict.fromkeys(expected, 0)
    now = utc(now)
    active, extra, daily, pending, filled = [], set(), {}, set(), set()
    cutoff = now.date()
    for r in sorted(results, key=lambda t: (utc(t.first), t.bid.rank, t.bid.pair)):
        k = r.bid.key
        if (k in filled or dec(r.entry) <= 0 or not r.bid.hour <= r.first <= now
                or r.end is not None and not r.first <= r.end <= now):
            raise ValueError("成交记录不符")
        filled.add(k)
        active = [t for t in active if t is None or t > r.first]
        if len(active) >= 5:
            extra.add(k)
        active.append(r.end)
        d = utc(r.first).date()
        # 卖清时刻未核实，之后的仓可能被多算成第六仓。只判此前已核完的日均。
        if r.end is None:
            cutoff = min(cutoff, d)
        if k in extra:
            continue
        if r.end is None or r.net is None:
            pending.add(d)
        else:
            net, volume = daily.get(d, (0, 0))
            daily[d] = net + dec(r.net), volume + dec(r.entry)
    rates = {d: n / v for d, (n, v) in daily.items() if d < cutoff and d not in pending}
    missed = groups.keys() - filled
    reasons = set()
    if len(rates) >= 8 and sum(rates.values()) < Decimal(".02") * len(rates):
        reasons.add("日平均低于2%")
    # 同刻定案合并。回执倒序到达时不能用之后的成交抹掉早先的撤下。
    count = missing = 0
    for _, keys in groupby(sorted(groups, key=groups.get), key=groups.get):
        for key in keys:
            count += 1
            missing += key in missed
        if count >= 30 and 5 * missing > count:
            reasons.add("漏成超过两成")
            break
    if any(dec(x) < Decimal("-.01") for x in account_days.values()):
        reasons.add("账户单日亏过1%")
    return rates, extra, missed, reasons


class Desk:
    """与 Freqtrade 共用交易库。同一币同一整点只准登记一次，查不到回音就保留原号。"""
    def __init__(self, permit):
        from sqlalchemy import text
        self.permit, self.history, self.bids = permit, {}, {}
        self.cancel_attempts = set()
        Trade.session.execute(text("CREATE TABLE IF NOT EXISTS deepbid (decision TEXT PRIMARY KEY, snapshot TEXT NOT NULL)"))
        Trade.commit()
        for key, raw in Trade.session.execute(text("SELECT decision,snapshot FROM deepbid")):
            row = json.loads(raw)
            b = row.pop("bid")
            b["hour"] = utc(datetime.fromisoformat(b["hour"]))
            for name in ("price", "stop", "quantity", "stake", "step"):
                b[name] = dec(b[name])
            row["cumulative"] = dec(row["cumulative"])
            for name in ("uncovered", "last_covered"):
                if row.get(name):
                    row[name] = utc(datetime.fromisoformat(row[name]))
            row["fills"] = {i:(utc(datetime.fromisoformat(t)), dec(q)) for i, (t,q) in row.get("fills",{}).items()}
            # 旧快照没有发出标记时按可能已发送处理，只查原号。
            row.setdefault("sent", True)
            x = Intent(Bid(**b), **row)
            x.claimed = True
            if key != x.bid.key:
                raise ValueError("委托号不符")
            self.history[key] = x

    def save(self, x):
        from sqlalchemy import text
        def encode(value):
            if isinstance(value, datetime):
                return utc(value).isoformat()
            if isinstance(value, Decimal):
                return str(value)
            raise TypeError("委托格式不符")
        # 只允许第一次登记。已有记录不可用另一个未提交决定覆盖。
        raw = json.dumps(asdict(x), default=encode, separators=(",",":"))
        sql = ("INSERT INTO deepbid VALUES (:key,:raw)" if not x.claimed
               else "UPDATE deepbid SET snapshot=:raw WHERE decision=:key")
        result = Trade.session.execute(text(sql), dict(key=x.bid.key,raw=raw))
        if result.rowcount != 1:
            raise ValueError("委托未落盘")
        Trade.commit()
        x.claimed = True
        self.history[x.bid.key] = x
        return True

    def available(self, b, now):
        hour = utc(b.hour)
        return (hour == hour.replace(minute=0, second=0, microsecond=0)
                and b.quantity > 0 and b.price > b.stop > 0 and b.hour <= utc(now) < b.hour + HOUR and b.key not in self.history and
                not any(x.blocked or x.bid.pair == b.pair and not x.flat for x in self.history.values()))

    def signal(self, bars, b, now):
        # 只标刚收完的小时线，不能等下一根收完后回填。
        bars["enter_long"] = bars["enter_short"] = 0
        bars["enter_tag"] = None
        if b and self.available(b, now):
            rows = bars["date"] + HOUR == b.hour
            bars.loc[rows, "enter_long"] = 1
            bars.loc[rows, "enter_tag"] = "DeepBid"
        return bars

    def claim(self, b, now):
        """发前落盘。发单层仍须在原生许可处再核，一旦尝试发送不得再领同一号。"""
        if self.available(b, now) and self._permitted(b):
            x = self.history[b.key] = Intent(b)
            if self.save(x) is True and self._permitted(b):
                return b.key

    def _permitted(self, b):
        try:
            return self.permit(b) is True
        except Exception:
            return False

    def _due(self, x, now):
        return x.cumulative > 0 or not x.bid.hour <= utc(now) < x.bid.hour + HOUR or not self._permitted(x.bid)

    def check_entry_timeout(self, pair, trade, order, current_time, **kwargs):
        """供原生 ft_check_timed_out 调用。晚几秒挂单，仍在下一整点撤。"""
        try:
            x, = (x for x in self.history.values() if x.bid.pair == pair and not x.flat)
            return (x.terminal or x.order_id != str(order.order_id) or dec(order.filled) > 0
                    or self._due(x, current_time))
        except Exception:
            return True

    def candidate(self, pair, now):
        if (b := self.bids.get(pair)) and self.available(b, now):
            return b

    def custom_entry_price(self, pair, trade, current_time, proposed_rate, entry_tag, side, **kwargs):
        b = self.candidate(pair, current_time)
        return float(b.price) if b and trade is None and side == "long" and entry_tag == "DeepBid" else None

    def custom_stake_amount(self, pair, current_time, current_rate, proposed_stake, min_stake,
                            max_stake, leverage, entry_tag, side, **kwargs):
        try:
            b = self.candidate(pair, current_time)
            if (b and entry_tag == "DeepBid" and side == "long" and leverage == 1 and dec(current_rate) == b.price
                    and dec(min_stake) <= b.stake <= dec(max_stake)):
                return float(b.stake)
        except Exception:
            pass
        return 0.

    def confirm_trade_entry(self, pair, order_type, amount, rate, time_in_force, current_time, entry_tag, side, **kwargs):
        # Freqtrade 的异常默认放行。价格被原生钳位、金额被抬高、回执不明，一律拒绝。
        try:
            b = self.candidate(pair, current_time)
            if (not b or order_type != "limit" or time_in_force != "PO" or side != "long" or entry_tag != "DeepBid"
                    or dec(rate) != b.price or lot(amount, b.step) != b.quantity):
                return False
            return self.claim(b, current_time) == b.key
        except Exception:
            return False

    def _read(self, exchange, x):
        b = x.bid
        order = exchange.fetch_order(b.key, b.pair, {"origClientOrderId": b.key}, count=0)
        oid, filled = str(order["id"]), dec(order["filled"])
        if (not order["id"] or x.order_id not in (None, oid) or order["clientOrderId"] != b.key
                or order["symbol"] != b.pair or order["side"] != "buy" or order["type"] != "limit"
                or dec(order["price"]) != b.price or dec(order["amount"]) != b.quantity
                or not x.cumulative <= filled <= b.quantity or order["status"] == "closed" and filled != b.quantity):
            raise ValueError("订单回执不符")
        status = {"open":"NEW", "closed":"FILLED", "expired":"EXPIRED", "canceled":"CANCELED",
                  "rejected":"REJECTED"}.get(order["status"])
        if not status:
            raise ValueError("订单状态不明")
        if x.order_id != oid or x.cumulative != filled or x.terminal != (status != "NEW"):
            x.order_id = oid
            x.receive(b.key, status, filled, [])
            # 查原号所得交易所建单、终态毫秒。缺时刻不拿本地轮询或整点补。
            raw = order.get("info")
            if x.terminal and status != "REJECTED" and isinstance(raw, dict):
                left, right = raw.get("time"), raw.get("updateTime")
                if (type(left) is type(right) is int and str(raw.get("orderId")) == oid
                        and raw.get("clientOrderId") == b.key and raw.get("status") == status):
                    x.resting = [left, right]
            self.save(x)
        return order

    def refresh(self, exchange, key, now, *, receipt=None, permitted=None):
        """只经 Freqtrade 查单、撤余。撤回值可能是原生合成的零成交，须按原号复查。"""
        x = self.history[key]
        if not x.terminal or receipt and (x.cumulative and x.trade_id is None or
                                         x.cumulative != sum(q for _, q in x.fills.values())):
            row = self._read(exchange, x)
            if receipt:
                receipt(row)
            if not x.terminal and (self._due(x, now) or permitted and not permitted()):
                self.cancel_attempts.add((x.bid.pair, x.order_id))
                exchange.cancel_order_with_result(x.order_id, x.bid.pair, float(x.bid.quantity))
                row = self._read(exchange, x)
                if receipt:
                    receipt(row)
        return x

    def confirm_flat(self, key, position, exited):
        """position 是该币实仓，exited 是逐笔核过的实际平仓量。无法核对时不释放。"""
        x = self.history[key]
        if x.terminal and dec(position) == 0 and dec(exited) == x.cumulative:
            x.flat, x.blocked = True, False
            self.save(x)
        return x.flat
