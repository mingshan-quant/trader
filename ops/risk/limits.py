"""仅供增险预判。按 2026-08-31 版币安 USDⓈ-M 规则，规则版本及实时状态需独立核准。
https://www.binance.com/en/support/faq/detail/4f462ebe6ff445d4a170be7d9e897272
"""
from dataclasses import dataclass
from fractions import Fraction
from math import ceil

from .nav import number, ref, stamp
from .orders import symbol_ok


@dataclass(frozen=True)
class Counts:
    # UTC 固定十分钟窗内成功下达的全部订单，含只减仓，不含拒单。
    total: int
    quantity: str
    executed: str       # 只计同窗下达且在本窗成交的基础资产数量
    resting: int        # GTC、RPI、GTX、GTD
    invalid: int        # 不满五秒撤销，含可能成为无效撤单的未决项
    immediate: int      # IOC、FOK
    expired: int        # 含仍可能过期的未决项
    dust: int
    bans_24h: int       # 按合约滚动计算


@dataclass(frozen=True)
class Order:
    symbol: str
    side: str
    tif: str
    quantity: str
    price: str          # 交易所判定名义价值所用价格的已证实下界


@dataclass(frozen=True)
class Cycle:
    vip: int
    as_of: int
    valid_until: int
    verified: bool      # 已核准适用规则、账户、完整计数、限制状态、所有限频窗口和预留
    source: str
    keep: str           # 登记的余量比例，必须严格介于 0 和 1
    counts: dict[str, Counts]
    dust_limits: dict[str, str]   # 当时读回的各合约小额阈值，无默认值
    working: frozenset[tuple[str, str]]
    positions: frozenset[str]
    restricted: frozenset[str]
    account_clear: bool
    rate_windows: tuple[tuple[int, int], ...]  # 各适用下单频率窗口的已用量、限额


@dataclass(frozen=True)
class Preview:
    allowed: bool
    reason: str
    n: int
    metrics: dict[str, dict[str, tuple[int, Fraction, Fraction]]]


def _need(ok):
    if not ok:
        raise ValueError("量化证据不完整或不一致")


def _side(pair):
    symbol, side = pair
    return symbol_ok(symbol) and side in ("long", "short", "both")


def preview(cycle: Cycle, proposed: tuple[Order, ...], now: int) -> Preview:
    """proposed 必须包含本轮每笔拟增险和尚未入账的全部预留。拒绝时只跳过增险。"""
    try:
        return _project(cycle, proposed, now)
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
        return Preview(False, "缺少可信规则、计数或实时证据", 0, {})


def _project(c, proposed, now):
    _need(c.verified is True and ref(c.source) and c.account_clear is True
          and stamp(c.vip) and c.vip <= 8 and stamp(now) and stamp(c.as_of)
          and stamp(c.valid_until) and c.as_of <= now <= c.valid_until
          and now // 600 == c.as_of // 600 and type(proposed) is tuple and proposed)
    fraction = 1 - number(c.keep)
    _need(0 < fraction < 1 and c.rate_windows)
    _need(all(_side(x) for x in c.working) and all(map(symbol_ok, c.positions | c.restricted)))
    active = set(c.working)
    for order in proposed:
        pair = order.symbol, order.side
        _need(_side(pair) and order.tif in ("GTC", "RPI", "GTX", "GTD", "IOC", "FOK", "MARKET"))
        if order.symbol in c.restricted:
            return Preview(False, "合约受限", 0, {})
        active.add(pair)  # 即使是市价或即时单，也不预支终结结果
    n = max(1, len(active))
    symbols = c.positions | {s for s, _ in active}
    if len(symbols) >= 50 * fraction or len(c.restricted) >= 10 * fraction:
        return Preview(False, "账户合约数或受限合约数余量不足", n, {})
    _need(symbols <= c.counts.keys())
    for used, cap in c.rate_windows:
        _need(stamp(used) and stamp(cap) and cap > 0)
        if used + len(proposed) >= cap * fraction:
            return Preview(False, "下单频率余量不足", n, {})

    scale = Fraction(5, 6) ** (n - 1) if c.vip <= 3 else Fraction(1)
    metrics, denied = {}, []
    for symbol, item in c.counts.items():
        _need(symbol_ok(symbol))
        count, resting, immediate = item.total, item.resting, item.immediate
        invalid, expired, dust = item.invalid, item.expired, item.dust
        qty, filled = number(item.quantity), number(item.executed)
        _need(all(map(stamp, (count, resting, immediate, invalid, expired, dust, item.bans_24h)))
              and 0 <= filled <= qty and bool(count) == bool(qty)
              and resting + immediate <= count and invalid <= resting
              and expired <= immediate and dust <= count)
        if item.bans_24h >= 10 * fraction:
            denied.append(f"{symbol} BC")
        if count:
            _need(number(c.dust_limits[symbol]) > 0)
        for order in proposed:
            if order.symbol != symbol:
                continue
            size, price, limit = map(number, (order.quantity, order.price, c.dust_limits[symbol]))
            _need(min(size, price, limit) > 0)
            count += 1
            qty += size  # 最坏情况一律不计新增成交
            dust += int(size * price < limit)
            if order.tif in ("GTC", "RPI", "GTX", "GTD"):
                resting += 1
                invalid += 1
            elif order.tif in ("IOC", "FOK"):
                immediate += 1
                expired += 1
        metrics[symbol] = {}
        for key, denominator, ratio, base, ban in (
            ("UFR", count, 1 - filled / qty if qty else Fraction(), 10000, 99),
            ("ICR", resting, Fraction(invalid, resting or 1), 5000, 99),
            ("IFER", immediate, Fraction(expired, immediate or 1), 5000, 99),
            ("DR", count, Fraction(dust, count or 1), 10000, 90),
        ):
            threshold = base * scale
            metrics[symbol][key] = (denominator, ratio, threshold)
            worst = ratio
            if key == "DR":
                # 非小额单可能尚未获受理，不能提前把它们全部算作分母。
                smallest = max(item.total + dust - item.dust, ceil(threshold * fraction))
                worst = Fraction(dust, smallest)
            if denominator >= threshold * fraction and worst >= Fraction(ban, 100) * fraction:
                denied.append(f"{symbol} {key}")
    return Preview(not denied, "、".join(denied) or "预判在余量内", n, metrics)
