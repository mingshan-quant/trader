"""最小仓、首笔证据及撤平读回的纯判定函数。无任何下单或网络接口。"""
from dataclasses import dataclass
from decimal import Decimal, localcontext
from fractions import Fraction
from math import ceil
import re

from .nav import number, ref, stamp


def symbol_ok(value: str) -> bool:
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Z0-9]{1,22}USDT", value))


def decimal_text(value: Fraction) -> str:
    """数量由十进制步长乘整数得到，必有有限十进制表示。"""
    with localcontext() as ctx:
        ctx.prec = len(str(abs(value.numerator))) + len(str(value.denominator)) * 4
        return format(Decimal(value.numerator) / Decimal(value.denominator), "f")


@dataclass(frozen=True)
class Minimum:
    symbol: str
    kind: str               # market 使用标记价，limit 使用委托价
    step: str
    min_qty: str
    max_qty: str
    min_notional: str
    freqtrade_min_qty: str  # 同配置、同标的、同方向及订单类型的拟发数量下界
    mark_price: str
    limit_price: str
    at: int
    rule_ref: str

    def quantity(self, now: int, max_age: int) -> str:
        if (not symbol_ok(self.symbol) or not ref(self.rule_ref)
                or not stamp(self.at) or not stamp(now) or not stamp(max_age)
                or not 0 <= now - self.at <= max_age):
            raise ValueError("合约或报价依据无效")
        if self.kind == "market":
            price = number(self.mark_price)
        elif self.kind == "limit":
            price = number(self.limit_price)
        else:
            raise ValueError("未知委托类型")
        step, low, high, notional, ft = map(number, (
            self.step, self.min_qty, self.max_qty, self.min_notional, self.freqtrade_min_qty))
        if min(step, price, low, high, ft) <= 0 or notional < 0:
            raise ValueError("无效的数量或价格")
        minimum = ceil(max(low, ft, notional / price) / step) * step
        if minimum > high:
            raise ValueError("交易所上限内无合格数量")
        return decimal_text(minimum)


@dataclass(frozen=True)
class Checks:
    natural_signal: bool
    isolated: bool
    one_way: bool
    single_asset: bool
    single_writer: bool
    limits_ok: bool          # 已按当时交易所口径核算所有量化指标并留余量
    symbol_flat: bool
    orders_clear: bool
    stops_ok: bool
    engine_running: bool
    candidate_ready: bool
    model_ok_if_required: bool

    def passed(self) -> bool:
        return all(flag is True for flag in vars(self).values())


@dataclass(frozen=True)
class Receipt:
    request_id: str
    order_id: str
    symbol: str
    original: str
    filled: str
    position: str          # 当前绝对数量
    side: str
    isolated: bool
    fee: str | None
    stop_ref: str | None
    held_equity: str | None
    terminal: bool
    orders_clear: bool
    reconciled: bool
    exchange_ref: str
    at: int
    repair_ref: str = ""


@dataclass(frozen=True)
class Exposure:
    """从交易所逐合约读回的当前绝对数量，保护单不得算入增险委托。"""
    symbol: str
    side: str
    position: str
    increasing: str        # 存活的普通和条件增险委托的剩余量合计
    protective: str        # 已核实覆盖该仓的只减仓止损量
    other_orders: int      # 其余普通及条件委托
    known: bool            # 已查清该合约之前所有结果不明的请求
    local_match: bool
    quote: bool
    manageable: bool       # 唯一交易进程是否能接管
    protection_failed: bool = False
    protection_known: bool = True  # 止损本身是否已查清，独立于其他委托的终态

    def quantities(self):
        if (not symbol_ok(self.symbol) or self.side not in ("long", "short")
                or not stamp(self.other_orders)):
            raise ValueError("合约回读不可信")
        amounts = tuple(map(number, (self.position, self.increasing, self.protective)))
        if min(amounts) < 0:
            raise ValueError("数量为负")
        return amounts


@dataclass(frozen=True)
class Readback:
    exposures: tuple[Exposure, ...]
    at: int
    exchange_ref: str
    complete: bool    # 全账户持仓、普通/条件单均读全，含已归零的待办合约
    local_match: bool
    running: bool
    stopping: bool = False


@dataclass(frozen=True)
class Resolution:
    flat: bool
    pending: tuple[str, ...]
    tasks: tuple[tuple[str, str], ...]  # 仅隔离演练的本机待办，始终等待下一次读回


def reconcile(view: Readback, *, halted: bool, forced: set[str], expected: set[str],
              now: int, max_age: int, expired: frozenset[str] = frozenset()) -> Resolution:
    """每次独立重算。任一合约失联或无法撤平不妨碍其他合约处理。"""
    if (not stamp(now) or not stamp(view.at) or not stamp(max_age)
            or not 0 <= now - view.at <= max_age or not ref(view.exchange_ref)):
        return Resolution(False, ("未确认",), ())
    pending, tasks, seen = set(), [], set()
    if view.complete is not True or view.local_match is not True:
        pending.add("未确认")
    for row in view.exposures:
        try:
            qty, increase, protected = row.quantities()
        except (ValueError, AttributeError):
            pending.add("未确认")
            continue
        pair = row.symbol
        if pair in seen:
            pending.add("未确认")
            continue
        seen.add(pair)
        if (qty or increase or protected or row.other_orders or row.known is not True
                or row.local_match is not True or row.protection_known is not True):
            pending.add(pair)
        if view.running is not True or row.manageable is not True:
            continue
        if qty > protected and row.protection_known is True and row.protection_failed is not True:
            tasks.append((pair, "restore_protection"))
        exit_now = halted or pair in forced or (qty > protected and row.protection_failed is True)
        if increase and (exit_now or pair in expired or view.stopping is True):
            tasks.append((pair, "cancel_increasing"))
        if not exit_now:
            continue
        if qty and row.quote is True:
            tasks.append((pair, "reduce_only_exit"))
        if not qty and not increase and row.known is True and (protected or row.other_orders):
            tasks.append((pair, "clear_residual_orders"))
    pending |= (expected | forced) - seen
    return Resolution(not pending, tuple(sorted(pending)), tuple(tasks))
