"""单向、面值一的逐仓只读投影。输入只含同批数据，不查询交易所或读写状态。"""
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import TYPE_CHECKING

from ops.risk.nav import ref, stamp
from ops.risk.orders import Exposure, Readback, decimal_text, symbol_ok
from ops.risk.protection import Snapshot, _qty, check_protection

if TYPE_CHECKING:
    from ops.release.book import Order


@dataclass(frozen=True)
class V3Positions:
    """上游核准的 GET /fapi/v3/positionRisk 原始整户读回。targets 只含已证实属于本账户的目标。"""
    rows: tuple[dict, ...] | list[dict]
    at: int
    reference: str
    targets: frozenset[str]
    success: bool
    unfiltered: bool
    all_pages: bool
    coherent: bool


@dataclass(frozen=True)
class Local:
    """本地持仓和普通挂单投影。零仓方向来自已登记的合约方向，止损另由持久登记核准。"""
    side: str
    quantity: str
    orders: tuple["Order", ...]
    protection: Snapshot
    known: bool
    quote: bool
    manageable: bool
    protection_failed: bool


_INVALID = (KeyError, AttributeError, ValueError, TypeError, ArithmeticError)


def _require(ok):
    if not ok:
        raise ValueError("读回不完整")


def _position(raw, rows, side):
    # 原生 fetch_positions 过滤掉 entryPrice 为零的记录。空列表不能证明仓量为零。
    _require(len(raw) == 1 and raw[0]["positionSide"] == "BOTH")
    text = raw[0]["positionAmt"]
    _require(type(text) is str and side in ("long", "short"))
    amount = _qty(text.removeprefix("-"))
    if not amount:
        _require(not rows and _qty(raw[0]["entryPrice"]) == 0)
        return side, amount
    direction = "short" if text.startswith("-") else "long"
    _require(len(rows) == 1 and rows[0]["info"] == raw[0])
    p = rows[0]
    _require(p["side"] == direction and _qty(p["contracts"]) == amount and p["hedged"] is False
             and _qty(p["contractSize"]) == 1 and p["marginMode"] == "isolated"
             and raw[0].get("marginType", "isolated") == "isolated" and _qty(raw[0]["entryPrice"]) > 0)
    return direction, amount


def _ordinary(exchange):
    # 逐号比较部分成交，不能只比总量。只减仓普通单不算止损。
    actual = {}
    increase, other = Fraction(0), 0
    for o in exchange:
        x, key, ro = o["info"], o["id"], o["reduceOnly"]
        total, fill = _qty(x["origQty"]), _qty(x["executedQty"])
        side = o["side"]
        _require(ref(key) and key not in actual and type(x["orderId"]) in (int, str)
                 and str(x["orderId"]) == key
                 and ref(o["clientOrderId"]) and x["clientOrderId"] == o["clientOrderId"]
                 and x["positionSide"] == "BOTH" and o["status"] == "open"
                 and o["type"] in ("limit", "market") and x["type"] == o["type"].upper()
                 and x["status"] == ("PARTIALLY_FILLED" if fill else "NEW")
                 and type(ro) is bool and x["reduceOnly"] is ro
                 and side in ("buy", "sell") and x["side"] == side.upper()
                 and total == _qty(o["amount"]) and fill == _qty(o["filled"])
                 and total - fill == _qty(o["remaining"]) > 0)
        actual[key] = (side, ro, total, fill)
        if ro:
            other += 1
        else:
            increase += total - fill
    return decimal_text(increase), other, actual


def _saved(symbol, source):
    saved = {}
    _require(type(source.orders) is tuple)
    for o in source.orders:
        _require(o.symbol == symbol and ref(o.order) and o.order not in saved
                 and o.kind in ("entry", "exit") and o.reduce_only is (o.kind == "exit")
                 and o.side in ("buy", "sell") and _qty(o.original) > _qty(o.filled)
                 and (o.side == "buy") == ((source.side == "long") != o.reduce_only))
        saved[o.order] = (o.side, o.reduce_only, _qty(o.original), _qty(o.filled))
    return saved


def project(*, raw_positions, positions, ordinary, conditional, local: dict[str, Local],
            at, reference, complete, running, stopping, now, max_age) -> Readback:
    """complete 须由上游证明整户与本地读全、无跨批变更。local 含已归零及在途合约。"""
    fresh = (stamp(at) and stamp(now) and stamp(max_age) and 0 <= now - at <= max_age
             and ref(reference))
    if not fresh or not isinstance(local, dict) or not local:
        return Readback((), at, reference, False, False, False)
    groups = {k: ([], [], [], []) for k in local if symbol_ok(k)}
    full = (complete is True and len(groups) == len(local)
            and type(stopping) is bool and type(running) is bool)
    v3 = raw_positions if isinstance(raw_positions, V3Positions) else None
    if v3 is not None:
        if (v3.success is not True or v3.coherent is not True or not stamp(v3.at)
                or v3.at != at or v3.reference != reference):
            return Readback((), at, reference, False, False, False)
        full = (full and v3.unfiltered is True and v3.all_pages is True
                and type(v3.targets) is frozenset and groups.keys() <= v3.targets)
        raw_positions = v3.rows
    stop_list_known = isinstance(conditional, (tuple, list))
    for n, batch in enumerate((raw_positions, positions, ordinary, conditional)):
        if not isinstance(batch, (tuple, list)):
            full = False
            continue
        for item in batch:
            try:
                key = (item if not n else item["info"])["symbol"]
                _require(not n or item["symbol"] == key[:-4] + "/USDT:USDT")
                groups[key][n].append(item)
            except _INVALID:
                full = False
                if n == 3:
                    stop_list_known = False
    result, omitted = [], set()
    for key, (raw, native, orders, stops) in groups.items():
        source = local[key]
        try:
            _require(isinstance(source, Local))
            if raw:
                side, qty = _position(raw, native, source.side)
            else:
                # V3 整户仅列有仓或有挂单的合约。known 取自独立请求核对，不依赖入场槽位。
                _require(v3 is not None and full and not native and not orders and not stops
                         and source.side in ("long", "short") and source.known is True
                         and not _qty(source.quantity) and source.orders == ()
                         and type(source.protection_failed) is bool)
                side, qty = source.side, Fraction(0)
                omitted.add(key)
        except _INVALID:
            full = False
            continue
        row = Exposure(key, side, decimal_text(qty), "0", "0", 0, False, False,
                       source.quote is True, source.manageable is True and side == source.side,
                       protection_failed=source.protection_failed is True,
                       protection_known=False)
        try:
            _require(isinstance(ordinary, (tuple, list)))
            inc, other, actual = _ordinary(orders)
            row = replace(row, increasing=inc, other_orders=other)
            same = actual == _saved(key, source)
            snap = source.protection
            _require(stop_list_known and snap.at == at and snap.reference == reference
                     and type(snap.listed) is tuple
                     and sorted(stops, key=lambda x: x["id"]) == sorted(snap.listed, key=lambda x: x["id"])
                     and type(source.protection_failed) is bool)
            same = qty == _qty(source.quantity) and side == source.side and same
            row = replace(row, known=source.known is True, local_match=same)
            row, state = check_protection(row, replace(snap, listed=tuple(stops)), now=now, max_age=max_age)
            if state == "unconfirmed":
                full = False
            elif not qty:
                # 已核准零仓的遗留保护仍须清理，不沿用持仓时的恢复失败。
                row = replace(row, protection_failed=False)
            elif source.protection_failed:
                # 最新保护已核准时不能把矛盾的失败信息当作新的退出依据。
                # 未核准及异常路径则仍保留上游独立确认的恢复失败。
                if state not in ("absent", "insufficient"):
                    full = False
                    row = replace(row, known=False, local_match=False, protection_failed=False)
        except _INVALID:
            full = False
            row = replace(row, known=False, local_match=False, protection_known=False, protective="0")
        result.append(row)
    if omitted and not full:
        result = [row for row in result if row.symbol not in omitted]
    return Readback(tuple(result), at, reference, full, full, running is True, stopping is not False)
