"""单向逐仓 USDT 线性合约的只读核对。只支持面值 1，不下单或变更锁。"""
from dataclasses import dataclass, replace
from fractions import Fraction
from decimal import Decimal
import re
from .orders import Exposure, decimal_text, symbol_ok
from .nav import number, ref, stamp


@dataclass(frozen=True)
class Stop:
    """从持久登记与本地订单交叉核准，不能从当前交易所列表反填。"""
    order_id: str
    client_id: str
    quantity: str
    trigger: str
    source: str


@dataclass(frozen=True)
class Snapshot:
    """同一合约的一次独立采样。complete 要求持仓及两种订单已读全、止损请求已核准且期间无变更。"""
    at: int
    reference: str
    complete: bool
    margin: dict
    position_mode: dict
    local: tuple[Stop, ...]
    listed: tuple[dict, ...]
    details: tuple[dict, ...]


def _qty(value) -> Fraction:
    if type(value) is float:
        value = format(Decimal(str(value)), "f")
    if type(value) not in (str, int) or not re.fullmatch(r"[0-9]{1,32}(?:[.][0-9]{1,24})?", str(value)):
        raise ValueError
    return number(str(value))


def _matches(order: dict, row: Exposure, link: Stop, pair: str, *, terminal=False) -> bool:
    info = order["info"]
    states = (("CANCELED", "canceled"), ("EXPIRED", "expired"), ("REJECTED", "rejected")) if terminal else (("NEW", "open"),)
    side = "sell" if row.side == "long" else "buy"
    size, price = _qty(link.quantity), _qty(link.trigger)
    return (
        ref(link.order_id) and ref(link.client_id) and size > 0 and price > 0
        and link.source in ("MARK_PRICE", "CONTRACT_PRICE")
        and info["symbol"] == row.symbol and order["symbol"] == pair
        and type(info["algoId"]) in (int, str)
        and str(info["algoId"]) == order["id"] == link.order_id
        and info["clientAlgoId"] == order["clientOrderId"] == link.client_id
        and info["algoType"] == "CONDITIONAL" and info["orderType"] == "STOP_MARKET"
        and (info["algoStatus"], order["status"]) in states and info["positionSide"] == "BOTH"
        and info["side"] == side.upper() and order["side"] == side
        and info["reduceOnly"] is True and order["reduceOnly"] is True
        and info["closePosition"] is False and info["priceProtect"] is False
        and info["workingType"] == link.source and order["type"] == "market"
        and order.get("status_stop") is None
        and (info.get("actualOrderId") is None or str(info["actualOrderId"]) in ("", "0"))
        and (info.get("actualQty") is None or _qty(info["actualQty"]) == 0)
        and (info.get("triggerTime") is None or _qty(info["triggerTime"]) == 0)
        and _qty(order["filled"]) == 0
        and _qty(info["quantity"]) == _qty(order["amount"]) == _qty(order["remaining"]) == size
        and _qty(info["triggerPrice"]) == _qty(order["triggerPrice"]) == _qty(order["stopPrice"]) == price
    )


def check_protection(row: Exposure, snap: Snapshot, *, now: int, max_age: int) -> tuple[Exposure, str]:
    """重算 protective。未核准时保留独立退出证据，不能以此函数决定补单或放行增险。"""
    uncertain = replace(row, protective="0", known=False, local_match=False, protection_known=False)
    try:
        qty = _qty(row.position)
        if not (type(row.position) is str and symbol_ok(row.symbol) and qty >= 0 and row.side in ("long", "short")
                and stamp(row.other_orders)
                and stamp(snap.at) and stamp(now) and stamp(max_age) and 0 <= now - snap.at <= max_age
                and ref(snap.reference) and snap.complete is True
                and all(type(x) is tuple for x in (snap.local, snap.listed, snap.details))):
            return uncertain, "unconfirmed"
        pair = row.symbol[:-4] + "/USDT:USDT"
        mg, mode = snap.margin, snap.position_mode
        if not (mg["symbol"] == pair and mg["info"]["symbol"] == row.symbol
                and mg["marginMode"] == "isolated" and mg["info"]["marginType"] == "ISOLATED"
                and mode["hedged"] is False and mode["info"]["dualSidePosition"] is False):
            return uncertain, "unconfirmed"
        row = replace(row, protection_known=True)
        counts = len(snap.local), len(snap.listed), len(snap.details)
        if counts == (0, 0, 0):
            return replace(row, protective="0"), "absent"
        # 在仓时只核准单张。空仓时能唯一识别的每张遗留单仍须纳入清理。
        if len(set(counts)) != 1 or (qty and len(snap.local) != 1):
            return uncertain, "unconfirmed"
        links = {s.order_id: s for s in snap.local}
        if len(links) != len(snap.local) or len({s.client_id for s in snap.local}) != len(links):
            return uncertain, "unconfirmed"
        for batch in (snap.listed, snap.details):
            if {o["id"] for o in batch} != links.keys():
                return uncertain, "unconfirmed"
            if not all(_matches(x, row, links[x["id"]], pair) for x in batch):
                return uncertain, "unconfirmed"
        if not qty:
            return replace(row, protective="0", other_orders=row.other_orders + len(links)), "residual"
        size = _qty(snap.local[0].quantity)
        if size > qty:
            # 三方核准的只减止损仍按原量追踪。仓量不符不能放行新风险，
            # 也不抹去原单与独立残仓的证据。实际退出量只取剩余持仓。
            return replace(row, protective=decimal_text(size), local_match=False), "excess"
        return replace(row, protective=decimal_text(size)), "covered" if size == qty else "insufficient"
    except (AttributeError, KeyError, IndexError, TypeError, ValueError, ArithmeticError):
        return uncertain, "unconfirmed"
