"""单次只读。调用方提供唯一 Freqtrade 已绑定、已加载市场的同步 CCXT 客户端。"""
from dataclasses import dataclass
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
    ordinary: tuple[dict, ...]
    conditional: tuple[dict, ...]
    invalid: frozenset[str] = frozenset()

    def evidence(self, *, targets, reference, coherent=False):
        """调用方须独立核实目标归属、事件与本地一致性。缺证时不能据缺行认零。"""
        return V3Positions(self.raw_positions, self.start_ns // 1_000_000_000, reference,
                           targets, True, True, True, coherent is True and not self.invalid)


def _rows(batch):
    # 三个整户端点均无分页参数，返回顶层数组。失败对象或未知分页封装不作空数组。
    if type(batch) is not list or any(
            type(row) is not dict or not symbol_ok(row.get("symbol"))
            or {"code", "nextPage", "nextCursor", "hasMore"} & row.keys() for row in batch):
        raise ValueError("全户读回结构不符")
    return tuple(batch)


def collect(client, *, clock=time_ns) -> Current:
    """上游先预留整户查询权重。客户端异常由既有平台处置分支接收，本函数不重试。"""
    start = clock()
    raw = _rows(client.fapiPrivateV3GetPositionRisk({}))
    ordinary = _rows(client.fapiPrivateGetOpenOrders({}))
    conditional = _rows(client.fapiPrivateGetOpenAlgoOrders({}))
    end = clock()
    if not stamp(start) or not stamp(end) or end < start:
        raise ValueError("读取期间时钟无效")
    # 已收到整批响应后才做本地解析。单个可定位的异常不吞掉其他合约，缺证批次不可认零。
    invalid = set()

    def parse(rows, field):
        for row in rows:
            try:
                if field not in row:
                    raise ValueError
                if field == "positionAmt":
                    if _qty(row["entryPrice"]) > 0:
                        yield client.parse_position_risk(row)
                else:
                    yield client.parse_order(row)
            except (KeyError, ValueError, TypeError, AttributeError, IndexError, ArithmeticError):
                invalid.add(row["symbol"])

    return Current(start, end, raw, tuple(parse(raw, "positionAmt")),
                   tuple(parse(ordinary, "orderId")), tuple(parse(conditional, "algoId")), frozenset(invalid))
