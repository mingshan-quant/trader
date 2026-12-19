"""单次只读。调用方提供唯一 Freqtrade 已绑定、已加载市场的同步 CCXT 客户端。"""
from dataclasses import dataclass, replace
import re
from time import time_ns

from ops.risk.nav import stamp
from ops.risk.orders import symbol_ok
from ops.risk.protection import _qty
from .readback import V3Positions


@dataclass(frozen=True, repr=False)
class Current:
    """三次独立 GET 的本地时间区间。时间接近或内容相等不能单独证明跨查询一致。"""
    start_ns: int
    end_ns: int
    raw_positions: tuple[dict, ...]
    positions: tuple[dict, ...]
    ordinary: tuple[dict, ...] | None
    conditional: tuple[dict, ...] | None
    invalid: frozenset[str] = frozenset()
    symbol: str | None = None

    @property
    def orders_read(self):
        return self.ordinary is not None and self.conditional is not None

    def for_symbol(self, key):
        """保留未读列表，取出已知归属的明示仓供独立减险。"""
        if self.symbol is not None or not symbol_ok(key):
            raise ValueError("单约归属未核准")

        def subset(rows):
            return None if rows is None else tuple(o for o in rows if o["info"]["symbol"] == key)

        return replace(self, symbol=key, raw_positions=tuple(r for r in self.raw_positions if r["symbol"] == key),
                       positions=subset(self.positions), ordinary=subset(self.ordinary), conditional=subset(self.conditional))

    def evidence(self, *, targets, reference, coherent=False):
        """调用方须独立核实目标归属、事件与本地一致性。缺证时不能据缺行认零。"""
        return V3Positions(self.raw_positions, self.start_ns // 1_000_000_000, reference,
                           targets, True, self.symbol is None, True,
                           self.symbol is None and coherent is True and self.orders_read and not self.invalid)


def _rows(batch, field):
    # 三个整户端点均无分页参数，返回顶层数组。失败对象或未知分页封装不作空数组。
    if type(batch) is not list:
        raise ValueError("全户读回结构不符")
    for row in batch:
        if type(row) is not dict or {"code", "nextPage", "nextCursor", "hasMore"} & row.keys():
            raise ValueError("全户读回结构不符")
        key = row.get("symbol")
        if symbol_ok(key):
            continue
        # 仅隔离可归属到另一报价币的明确行。未知范围、错误和分页仍整批拒绝。
        if (type(key) is not str or not re.fullmatch(r"[A-Z0-9]{1,22}USDC", key)
                or field not in row or {"retryAfter", "error", "page", "cursor", "total"} & row.keys()
                or "status" in row and row["status"] not in ("NEW", "PARTIALLY_FILLED")):
            raise ValueError("全户读回结构不符")
    return tuple(batch)


def collect(client, *, clock=time_ns, order_fault=None, symbol=None) -> Current | None:
    """上游先预留整户查询权重。客户端异常由既有平台处置分支接收，本函数不重试。"""
    params = {"maxRetriesOnFailure": 0}
    if symbol is not None:
        if not symbol_ok(symbol):
            raise ValueError("单约范围不明")
        params["symbol"] = symbol

    def rows(method, field):
        batch = _rows(method(params.copy()), field)
        if symbol is not None and any(r["symbol"] != symbol for r in batch):
            raise ValueError("单约范围不符")
        return batch

    start = clock()
    raw = rows(client.fapiPrivateV3GetPositionRisk, "positionAmt")
    ordinary = conditional = None
    try:
        ordinary = rows(client.fapiPrivateGetOpenOrders, "orderId")
        conditional = rows(client.fapiPrivateGetOpenAlgoOrders, "algoId")
    except Exception as exc:
        # 停止后续请求。保留已核实的明示仓量供减险，缺失列表不能充当空列表。
        if order_fault is None:
            raise
        try:
            if order_fault(exc) is not True:
                return None
        except Exception:
            return None  # 同一受限事件只登记一次，未获回执不继续读取。
    end = clock()
    if not stamp(start) or not stamp(end) or end < start:
        raise ValueError("读取期间时钟无效")
    # 已收到整批响应后才做本地解析。单个可定位的异常不吞掉其他合约，缺证批次不可认零。
    invalid = set()

    def parse(rows, field):
        for row in rows:
            try:
                # 其他报价币仅作整批不完整的证据，不解析、不映射到 USDT。
                if not symbol_ok(row["symbol"]) or field not in row:
                    raise ValueError
                if field == "positionAmt":
                    if _qty(row["entryPrice"]) > 0:
                        yield client.parse_position_risk(row)
                else:
                    yield client.parse_order(row)
            except (KeyError, ValueError, TypeError, AttributeError, IndexError, ArithmeticError):
                invalid.add(row["symbol"])

    return Current(start, end, raw, tuple(parse(raw, "positionAmt")),
                   tuple(parse(ordinary, "orderId")) if ordinary is not None else None,
                   tuple(parse(conditional, "algoId")) if conditional is not None else None, frozenset(invalid), symbol)
