"""换版时逐仓、逐单核验。所有数值均为交易所精度的十进制字符串。"""

from dataclasses import dataclass
from fractions import Fraction
import math
import re


class CoverageUnconfirmed(ValueError):
    """仅凭换版账面投影无法核准止损覆盖。"""


def _number(text):
    if not isinstance(text, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", text):
        raise ValueError("数量或价格无效")
    return Fraction(text)


@dataclass(frozen=True)
class Position:
    trade: str
    symbol: str
    side: str
    amount: str
    stop_price: str
    isolated: bool


@dataclass(frozen=True)
class Order:
    order: str
    trade: str
    symbol: str
    side: str
    kind: str
    original: str
    filled: str
    reduce_only: bool
    trigger: str | None = None


@dataclass(frozen=True)
class Book:
    positions: tuple[Position, ...]
    orders: tuple[Order, ...]
    complete: bool
    at: float

    def index(self, now, max_age, *, exit_restart=False):
        if (self.complete is not True or not math.isfinite(self.at)
                or not 0 <= now - self.at <= max_age):
            raise ValueError("需完整、有效的持仓、普通委托和条件单")
        trades = {p.trade: p for p in self.positions}
        orders = {(o.symbol, o.order): o for o in self.orders}
        if (len(trades) != len(self.positions) or len(orders) != len(self.orders)
                or len({p.symbol for p in self.positions}) != len(trades)):
            raise ValueError("重复标识或非单向持仓")
        cover = {}
        for p in self.positions:
            if (not p.trade or not p.symbol or p.side not in {"long", "short"}
                    or p.isolated is not True or min(_number(p.amount), _number(p.stop_price)) <= 0):
                raise ValueError("持仓信息不完整")
        for o in self.orders:
            filled = _number(o.filled)
            remaining = _number(o.original) - filled
            if (not o.order or not o.trade or not o.symbol or remaining <= 0
                    or o.side not in {"buy", "sell"} or o.kind not in {"entry", "exit", "stop"}
                    or o.reduce_only is not (o.kind != "entry")):
                raise ValueError("委托信息不完整")
            if o.trigger is not None and _number(o.trigger) <= 0:
                raise ValueError("触发价无效")
            p = trades.get(o.trade)
            if p is None:
                if o.kind != "entry" or filled > 0:
                    raise ValueError("委托对应的持仓未查清")
                continue
            entry_side = "buy" if p.side == "long" else "sell"
            if o.symbol != p.symbol or (o.side == entry_side) != (o.kind == "entry"):
                raise ValueError("委托方向或合约不符")
            if o.kind == "stop":
                if _number(o.trigger) != _number(p.stop_price):
                    raise ValueError("实际止损价不符")
                # 与当前独立保护核对范围一致。投影不能证明多张单可共同执行。
                if not exit_restart and (p.trade in cover or filled or remaining > _number(p.amount)):
                    raise CoverageUnconfirmed("须重新核实止损覆盖")
                cover[p.trade] = remaining
        if not exit_restart and any(cover.get(t, 0) < _number(p.amount) for t, p in trades.items()):
            raise CoverageUnconfirmed("剩余仓位保护不足")
        return trades, orders


def compare(local, exchange, now, max_age, *, exit_restart=False):
    """零进程时可先核对账面以恢复退出。启动后的接管核验始终检查保护。"""
    if not (math.isfinite(now) and math.isfinite(max_age) and max_age > 0):
        raise ValueError("须提供有效采样时限")
    # 先核对账面。新版丢仓或丢单仍要回退，不能被任一侧的保护不足掩盖。
    positions, orders = exchange.index(now, max_age, exit_restart=True)
    if local.index(now, max_age, exit_restart=True) != (positions, orders):
        raise ValueError("交易所和本地记录不一致")
    if not exit_restart:
        exchange.index(now, max_age)
    return positions
