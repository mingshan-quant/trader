"""一分钟扫单开发检验。Freqtrade 的 K 线回测无法复现穿价、同分线标记强平优先和资金费时点。

按币传入连续 UTC 分钟行情和事前排定的可挂掩码，标记和费率由 load(window) 按成交窗口提供。
日内留仓只计在进场日，次日平仓不重记。收益统一用成交名义金额作分母。
"""
from typing import NamedTuple

import numpy as np
import pandas as pd
from scipy.stats import ttest_1samp

from ops.risk import notional
from user_data import lead_signal as rules

# 本机离线核算与复核程序使用的接口。
__all__ = ["Trade", "settle", "simulate", "stats"]


class Trade(NamedTuple):
    symbol: str
    side: int
    opened: pd.Timestamp
    closed: pd.Timestamp
    entry: float
    exit: float
    quantity: float
    reason: str
    funding: float
    net: float


def _through(side, price, low, high):
    # 入场买单与平空买单均需向下穿价千分之一，卖单方向相反。
    return low * 1000 <= price * 999 if side == 1 else high * 1000 >= price * 1001


def settle(symbol, side, entry, quantity, sigma, maintenance, tick, bars, marks):
    """从入场分钟算 240 分钟，至多用到第 241 根的开盘。无分钟内路径时先记损失。"""
    if (len(bars) != 241 or not marks.index.equals(bars.index)
            or not np.isfinite(marks[["low","high","open","rate"]].to_numpy()).all()
            or not ((marks.low > 0) & (marks.low <= marks.open) & (marks.open <= marks.high)).all()):
        raise ValueError("成交窗口标记价或实付资金费未对齐")
    liquidation = rules.liquidation_price(side, entry, maintenance)
    target, stop = rules.exits(side, entry, sigma, liquidation, tick)
    for i, (ml, mh, lo, hi, volume) in enumerate(zip(marks.low, marks.high, bars.low, bars.high, bars.volume)):
        mark = ml if side == 1 else mh
        if i == 240:
            mark = marks.open.iloc[i]
        if side * (mark - liquidation) <= 0:
            # 一分钟内无法证明止损先成交，按逐仓保证金全损并单列。
            reason, price = "liquidation", entry * (1 - side / rules.LEVERAGE)
            break
        if i == 240:
            reason, price = "timeout", bars.open.iloc[i]
            break
        if side * (mark - stop) <= 0:
            reason, price = "stop", min(lo, stop) if side == 1 else max(hi, stop)
            break
        if i and volume >= quantity and _through(-side, target, lo, hi):
            reason, price = "target", target
            break
    # 入场当分钟已结算，出场分钟仍计费。费率为正时空方收入。
    funding = side * quantity * float(marks.open.iloc[1:i+1] @ marks.rate.iloc[1:i+1])
    exit_cost = .0002 if reason == "target" else .0020
    net = quantity * (side * (price - entry) - .0002 * entry - exit_cost * price) - funding
    return Trade(symbol, side, bars.index[0], bars.index[i], entry, price, quantity, reason, funding, net)


def simulate(symbol, bars, market, eligible, load, equity, n=20):
    """按分钟模拟单币。eligible 只限制新开，离榜后仍跟完已成交单。
    equity 为固定权益或逐分钟决策时已知的权益序列。maxNotional 为交易所、带单与可用保证金折算上限中的最低值。
    不从分钟线猜测跨币的秒级请求顺序、交易所拒单或受理延迟。
    """
    if market["initialLeverage"] < rules.LEVERAGE or len(eligible) != len(bars):
        raise ValueError("逐仓倍数或月份名单有误")
    if (str(bars.index.tz) != "UTC" or not np.isfinite(bars.to_numpy()).all()
            or not ((bars.low > 0) & (bars.volume >= 0) & (bars.low <= bars.open)
                    & (bars.low <= bars.close) & (bars.high >= bars.close) & (bars.high >= bars.open)).all()):
        raise ValueError("分钟行情有误")
    feature = rules.features(bars.close).shift(1).to_numpy()
    values = bars[["low","high","volume","close"]].to_numpy()
    tick = market["tickSize"]
    order, free, sent = None, 1, 0
    bucket, used = None, 0
    for i in range(1, len(bars) - 240):
        if i < free:
            continue
        if not eligible[i]:
            order = None
            continue
        mean, sigma, change = feature[i]
        side, price = rules.quote(float(mean), float(sigma), float(change), order, tick)
        if not side:
            order = None
            continue
        if (side, price) != order:
            now = int(bars.index[i].timestamp()) // 600
            if now != bucket:
                bucket, used = now, 0
            # 同向改价等三分钟。换边先撤旧单，满八张时等下一段才新挂。
            hold = order and order[0] == side and (i - sent < 3 or used >= 8)
            close = values[i-1, 3]
            if side * (price - close) >= 0 or hold and side * (order[1] - close) >= 0:
                order = None
                continue
            if hold:
                side, price = order
            else:
                order = None
                if used >= 8:
                    continue
                current = equity.at[bars.index[i]] if isinstance(equity, pd.Series) else equity
                quantity = float(notional.quantity(
                    current, price, market["stepSize"], n, min_qty=market["minQty"], min_notional=market["minNotional"],
                    max_qty=market.get("maxQty"), max_notional=market.get("maxNotional")))
                if not quantity:
                    continue
                sent, order = i, (side, price)
                used += 1
        low, high, volume, _ = values[i]
        if volume < quantity or not _through(side, price, low, high):
            continue
        window = bars.iloc[i:i+241]
        trade = settle(symbol, side, price, quantity, float(sigma), market["maintMarginRatio"],
                       tick, window, load(window))
        yield trade
        free, order = bars.index.get_loc(trade.closed) + 1, None


def stats(trades):
    """同一成交日合并名义金额后再计日收益。p 值检验的是有成交各日的平均净收益。"""
    days = {}
    for t in trades:
        row = days.setdefault(t.opened.tz_convert("UTC").date(), [0., 0.])
        row[0] += t.net
        row[1] += t.entry * t.quantity
    returns = sorted(net / notional for net, notional in days.values())
    daily = sum(returns) / len(days) if days else None
    trimmed = sum(returns[:-5])
    p = (float(ttest_1samp(returns, 0., alternative="greater").pvalue)
         if days and returns[0] != returns[-1] else None)
    return dict(笔数=len(trades), 成交日=len(days), 日均=daily, 单侧p=p, 去最好五天=trimmed,
                强平次数=sum(t.reason == "liquidation" for t in trades),
                每笔净基点=(sum(t.net / (t.entry * t.quantity) for t in trades) * 1e4 / len(trades)
                         if trades else None),
                通过=len(days) >= 20 and daily > 0 and p is not None and p <= .0125 and trimmed > 0)
