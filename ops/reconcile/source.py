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

    def evidence(self, *, targets, reference, coherent=False):
        """调用方须独立核实目标归属、事件与本地一致性。缺证时不能据缺行认零。"""
        return V3Positions(self.raw_positions, self.start_ns // 1_000_000_000, reference,
                           targets, True, True, True, coherent is True)


def _rows(batch, field):
    # 三个整户端点均无分页参数，返回顶层数组。失败对象或未知分页封装不作空数组。
    if type(batch) is not list or any(
            type(row) is not dict or not symbol_ok(row.get("symbol")) or field not in row
            or {"code", "nextPage", "nextCursor", "hasMore"} & row.keys() for row in batch):
        raise ValueError("全户读回结构不符")
    return tuple(batch)


def collect(client, *, clock=time_ns) -> Current:
    """上游先预留整户查询权重。客户端异常由既有平台处置分支接收，本函数不重试。"""
    start = clock()
    raw = _rows(client.fapiPrivateV3GetPositionRisk({}), "positionAmt")
    ordinary = _rows(client.fapiPrivateGetOpenOrders({}), "orderId")
    conditional = _rows(client.fapiPrivateGetOpenAlgoOrders({}), "algoId")
    end = clock()
    if not stamp(start) or not stamp(end) or end < start:
        raise ValueError("读取期间时钟无效")
    # 同一原始响应解析两种持仓视图，避免再发一次 fetch_positions。
    positions = tuple(client.parse_position_risk(p) for p in raw if _qty(p["entryPrice"]) > 0)
    return Current(start, end, raw, positions,
                   tuple(client.parse_order(o) for o in ordinary),
                   tuple(client.parse_order(o) for o in conditional))
