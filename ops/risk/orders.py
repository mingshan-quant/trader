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
class RuleControl:
    """只来自结果揭示前冻结的三路对照登记。名称和事后登记不能替代原件。"""
    baseline_version: str
    registered_before_results: bool
    worth_sampling: bool
    end_condition: str
    ended: bool  # 已得结论或结束条件已到。每次入场按现状取值。

    def active(self, version: str) -> bool:
        return (self.registered_before_results is True and self.worth_sampling is True
                and ref(self.end_condition) and self.ended is False
                and type(self.baseline_version) is str and self.baseline_version == version)


@dataclass(frozen=True)
class FirstEntry:
    """仅判未晋级候选的最小仓。输入由原核验方提供，版本绑定原登记、代码与有效配置。

    每项传已核验通过的版本，未通过或缺回执传 None。同版原生核实包括预登记参数。
    第 2 项只收独立样本按实际执行口径核清的净额，不确定的成本不能填零。
    """
    version: str
    account: str | None
    native: str | None
    independent_net: tuple[str, str] | None
    unbiased: str | None
    loaded_minimum: str | None
    halt_rehearsal: str | None
    protection: str | None
    control: RuleControl | None = None

    def passed(self) -> bool:
        required = (self.account, self.native, self.unbiased, self.loaded_minimum,
                    self.halt_rehearsal, self.protection)
        if not ref(self.version) or any(type(k) is not str or k != self.version for k in required):
            return False
        if self.control is not None:
            return type(self.control) is RuleControl and self.control.active(self.version)
        net = self.independent_net
        if type(net) is not tuple or len(net) != 2 or type(net[0]) is not str or net[0] != self.version:
            return False
        try:
            return number(net[1]) > 0
        except ValueError:
            return False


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
    candidate: FirstEntry
    model_ok_if_required: bool

    def passed(self) -> bool:
        return (type(self.candidate) is FirstEntry and self.candidate.passed()
                and all(flag is True for name, flag in vars(self).items() if name != "candidate"))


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
class ActiveEntry:
    """当前槽位的持久快照。filled 是已读回的累计量，不能当作本次新增成交。"""
    request_id: str
    order_id: str | None
    rules: Minimum
    side: str
    quantity: str
    filled: str
    receipt_complete: bool

    def consistent_limit_report(self, order: dict, result: Receipt) -> bool:
        """核对单向 USDT 线性普通限价单原文和规范化回报。超量及换号交回原收据路径。"""
        try:
            raw = order["info"]
            rule = self.rules
            side = "buy" if self.side == "long" else "sell"
            amount, filled = number(result.original), number(result.filled)
            state = raw["status"]
            status = {"NEW": "open", "PARTIALLY_FILLED": "open", "FILLED": "closed",
                      "CANCELED": "canceled", "EXPIRED": "expired",
                      "EXPIRED_IN_MATCH": "expired", "REJECTED": "rejected"}[state]
            if (not 0 <= filled <= amount or amount <= 0
                    or state in ("NEW", "REJECTED") and filled != 0
                    or state == "PARTIALLY_FILLED" and not 0 < filled < amount
                    or state == "FILLED" and filled != amount):
                return False
            return (
                rule.kind == "limit" and rule.symbol == result.symbol == raw["symbol"]
                and order["symbol"] == rule.symbol[:-4] + "/USDT:USDT"
                and self.request_id == result.request_id == raw["clientOrderId"] == order["clientOrderId"]
                and type(raw["orderId"]) in (int, str)
                and str(raw["orderId"]) == order["id"] == result.order_id
                and raw["type"] == "LIMIT" and order["type"] == "limit"
                and raw["positionSide"] == "BOTH" and self.side == result.side
                and raw["side"] == side.upper() and order["side"] == side
                and raw["reduceOnly"] is False and order["reduceOnly"] is False
                and number(raw["price"]) == number(str(order["price"])) == number(rule.limit_price)
                and number(raw["origQty"]) == number(str(order["amount"])) == amount
                and number(raw["executedQty"]) == number(str(order["filled"])) == filled
                and number(str(order["remaining"])) == amount - filled
                and order["status"] == status and result.terminal is (status != "open"))
        except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
            return False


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
              now: int, max_age: int, expired: frozenset[str] = frozenset(),
              can_protect: bool = True, overdue: frozenset[str] = frozenset()) -> Resolution:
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
        # 全停或强制撤平已有独立退出义务，仍可在退出期间恢复保护。
        urgent = halted or pair in forced
        failed = row.protection_failed is True or (row.protection_known is True and
                                                    (not can_protect or pair in overdue and not urgent))
        # 没有退出报价时仍可按原入场依据挂保护。逾期撤销剩余增险单照常。
        if (qty > protected and row.protection_known is True and can_protect
                and row.protection_failed is not True and (not failed or row.quote is not True)):
            tasks.append((pair, "restore_protection"))
        exit_now = urgent or (qty > protected and failed)
        if increase and (exit_now or not can_protect or pair in expired or view.stopping is True):
            tasks.append((pair, "cancel_increasing"))
        if exit_now and qty and row.quote is True:
            tasks.append((pair, "reduce_only_exit"))
        if not qty and not increase and row.known is True and (protected or row.other_orders):
            tasks.append((pair, "clear_residual_orders"))
    pending |= (expected | forced) - seen
    return Resolution(not pending, tuple(sorted(pending)), tuple(tasks))
