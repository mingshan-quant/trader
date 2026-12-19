"""单向、面值一的逐仓只读投影。输入只含同批数据，不查询交易所或读写状态。"""
from dataclasses import dataclass, replace
from fractions import Fraction
from typing import TYPE_CHECKING

from ops.risk.nav import number, ref, stamp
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
    quantity: str | None
    orders: tuple["Order", ...]
    protection: Snapshot | None
    known: bool
    quote: bool
    manageable: bool
    protection_failed: bool
    closed_pending: bool = False  # FT 已平，原入场委托还待逐笔核销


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
    if not fresh or not isinstance(local, dict):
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
    if not local:
        # 首次等信号时没有本地行。只认对应同一已核整户快照的四个空序列，
        # 不生成虚构合约。已登记槽位和撤平待办仍由 Guard 独立核对。
        empty = (full and v3 is not None and not v3.targets
                 and all(type(part) in (tuple, list) and not part
                         for part in (raw_positions, positions, ordinary, conditional)))
        return Readback((), at, reference, empty, empty, empty and running, stopping is not False)
    stop_list_known = isinstance(conditional, (tuple, list))
    for n, batch in enumerate((raw_positions, positions, ordinary, conditional)):
        if not isinstance(batch, (tuple, list)):
            full = False
            continue
        for item in batch:
            try:
                key = (item if not n else item["info"])["symbol"]
                _require(not n or item["symbol"] == key[:-4] + "/USDT:USDT")
                if key not in groups and symbol_ok(key):
                    # 已明确属于另一合约。仍不能整户结清，不丢弃本合约明示的保护。
                    full = False
                    continue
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
                # V3 整户缺行仍须本机零仓、无普通单和完整快照。独立条件单
                # 仅在下方逐号核准为遗留只减止损时保留此行，未清前不报平。
                _require(v3 is not None and full and not native and not orders
                         and source.side in ("long", "short") and source.known is True
                         and (not _qty(source.quantity) if source.quantity is not None else
                              source.closed_pending is True and len(source.orders) == 1
                              and source.orders[0].kind == "entry")
                         and type(source.protection_failed) is bool)
                # 整户读回和本地是否同步分开核对。未同步挂单由 _saved 比对。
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
            _require(stop_list_known and snap is not None and snap.at == at and snap.reference == reference
                     and type(snap.listed) is tuple
                     and sorted(stops, key=lambda x: x["id"]) == sorted(snap.listed, key=lambda x: x["id"])
                     and type(source.protection_failed) is bool)
            same = source.quantity is not None and qty == _qty(source.quantity) and side == source.side and same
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


def execution_id(saved, condition):
    """只在原始条件单与本机止损相符时读取实际执行号。"""
    a, pair = condition["info"], saved.ft_pair
    target = a["actualOrderId"]
    _require(saved.ft_order_side == "stoploss" and ref(saved.ft_order_tag)
             and str(a["algoId"]) == condition["id"] == saved.order_id
             and a["clientAlgoId"] == condition["clientOrderId"] == saved.ft_order_tag
             and a["algoType"] == "CONDITIONAL" and a["orderType"] == "STOP_MARKET"
             and a["algoStatus"] in ("TRIGGERED", "FINISHED") and condition["status"] == "closed"
             and a["workingType"] == "MARK_PRICE" and a["closePosition"] is False
             and a["priceProtect"] is False and a["positionSide"] == "BOTH"
             and a["symbol"] == pair.split("/")[0] + "USDT" and condition["symbol"] == pair
             and a["side"] == saved.side.upper() and condition["side"] == saved.side == saved.trade.exit_side
             and a["reduceOnly"] is True and condition["reduceOnly"] is True
             and _qty(a["triggerPrice"]) == _qty(condition["stopPrice"]) == _qty(saved.stop_price) > 0
             and _qty(a["quantity"]) == _qty(condition["amount"]) == _qty(saved.amount) > 0
             and type(target) in (int, str) and str(target).isdecimal() and int(target) > 0
             and stamp(a["triggerTime"]) and 0 < a["createTime"] <= a["triggerTime"])
    return str(target)


def check_execution(condition, report):
    """FT 沿用条件单号，将实际号保存在 id_stop。仅按交易所明确关联判定。"""
    a, x = condition["info"], report["info"]
    amount, filled = _qty(a["quantity"]), _qty(report["filled"])
    _require(str(a["actualOrderId"]) == report["id_stop"] == str(x["orderId"])
             and report["id"] == condition["id"] and report["status_stop"] == "triggered"
             and report["type"] == "stoploss" and x["type"] == "MARKET"
             and x["positionSide"] == "BOTH" and x["reduceOnly"] is True and report["reduceOnly"] is True
             and report["symbol"] == condition["symbol"] and a["symbol"] == x["symbol"]
             and report["side"] == condition["side"] and a["side"] == x["side"]
             and a["triggerTime"] <= x["time"] == report["timestamp"]
             and _qty(report["stopPrice"]) == _qty(a["triggerPrice"])
             and amount == _qty(x["origQty"]) == _qty(report["amount"])
             and _qty(x["executedQty"]) == filled <= amount
             and (filled == amount) == (x["status"] == "FILLED") == (report["status"] == "closed")
             and (a["algoStatus"] != "FINISHED" or a.get("actualQty") is None
                  or _qty(a["actualQty"]) == filled))


def closed_fills(saved, report, fills, *, symbol, side, reducing, start, at, seen,
                 allow_open_entry=False):
    """同批普通单终态、FT 原单及逐笔成交相互核对。返回数量、实际 USDT 费用。"""
    x = report["info"]
    pair = symbol[:-4] + "/USDT:USDT"
    stop = saved.ft_order_side == "stoploss"
    oid = report["id_stop"] if stop else saved.order_id
    _require(report["id"] == saved.order_id and (not stop or reducing and report["status_stop"] == "triggered"))
    if allow_open_entry is True and not reducing and not stop and x["status"] == "PARTIALLY_FILLED":
        state = "open"
    else:
        state = {"FILLED": "closed", "CANCELED": "canceled", "EXPIRED": "expired",
                 "EXPIRED_IN_MATCH": "expired"}[x["status"]]
    amount, filled = _qty(x["origQty"]), _qty(x["executedQty"])
    _require(ref(oid) and type(x["orderId"]) in (int, str) and str(x["orderId"]) == oid
             and x["symbol"] == symbol and report["symbol"] == saved.ft_pair == pair
             and x["positionSide"] == "BOTH" and x["reduceOnly"] is reducing and report["reduceOnly"] is reducing
             and ref(x["clientOrderId"]) and x["clientOrderId"] == report["clientOrderId"]
             and x["side"] == side.upper() and report["side"] == saved.side == side
             and (stop or saved.ft_order_side == side)
             and x["type"] == ("MARKET" if stop else report["type"].upper()) and report["type"] == saved.order_type
             and state == report["status"] == saved.status and saved.ft_is_open is (state == "open")
             and 0 < filled <= amount and (filled == amount) == (state == "closed")
             and amount == _qty(report["amount"]) == _qty(saved.amount)
             and filled == _qty(report["filled"]) == _qty(saved.filled)
             and amount - filled == _qty(report["remaining"]) == _qty(saved.remaining)
             and _qty(x["avgPrice"]) == _qty(report["average"]) == _qty(saved.average)
             and stamp(x["time"]) and x["time"] == report["timestamp"]
             and stamp(x["updateTime"]) and start * 1000 <= x["time"] <= x["updateTime"] < (at + 1) * 1000)
    size = cost = fee = Fraction()
    for f in fills:
        raw = f["info"]
        price, qty, charge = _qty(raw["price"]), _qty(raw["qty"]), number(raw["commission"])
        _require(type(raw["id"]) in (int, str) and type(raw["orderId"]) in (int, str)
                 and ref(f["id"]) and str(raw["id"]) == f["id"] and f["id"] not in seen
                 and str(raw["orderId"]) == f["order"] == oid and raw["symbol"] == symbol
                 and raw["positionSide"] == "BOTH" and f["symbol"] == pair
                 and raw["side"] == side.upper() and f["side"] == side
                 and stamp(raw["time"]) and x["time"] <= raw["time"] == f["timestamp"] <= x["updateTime"]
                 and price == _qty(f["price"]) > 0 and qty == _qty(f["amount"]) > 0
                 and _qty(raw["quoteQty"]) == _qty(f["cost"]) == price * qty
                 and raw["commissionAsset"] == f["fee"]["currency"] == "USDT"
                 and charge == number(str(f["fee"]["cost"])))
        seen[f["id"]] = (f["timestamp"], -qty if reducing else qty)
        size += qty
        cost += price * qty
        fee += charge
    _require(size == filled and cost == _qty(x["cumQuote"]) == _qty(report["cost"]) == _qty(saved.cost))
    return size, fee
