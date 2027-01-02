"""强平位提前挂单。时间戳是开盘时刻，线收完才决策。只算报价，不接账户。"""
import math
from decimal import Decimal, ROUND_CEILING

import numpy as np
import pandas as pd

LEVERAGE = 10


def features(close, five=None):
    """输入 1m 收盘序列和可选 5m 收盘序列。输出每行供下一分钟开盘挂单。"""
    minute = pd.Timedelta(minutes=1)
    for series, span in ((close, 1), (five, 5)):
        if series is None:
            continue
        idx = series.index
        if (idx.tz is None or not idx.equals(idx.floor(f"{span}min"))
                or not (idx[1:] - idx[:-1] == span * minute).all()
                or not np.isfinite(series).all() or (series <= 0).any()):
            raise ValueError("收盘时间轴或价格不完整")
    if five is None:
        five = close[close.index.minute % 5 == 4].copy()
        five.index -= 4 * minute
    squared = np.log(five).diff().pow(2)
    sigma = np.sqrt(288 * squared.ewm(halflife=864, min_periods=864, adjust=True).mean())
    # 例如 10:00 的 5m 线，10:05 收完，最早用于 11:05 的挂单。
    sigma.index += 65 * minute
    lagged = sigma.reindex(close.index + minute, method="ffill", tolerance=4 * minute)
    return pd.DataFrame({"mean": close.rolling(60).mean(), "sigma": lagged.to_numpy(),
                         "change": close / close.shift(15) - 1}, index=close.index)


def _price(value, tick, up):
    if not tick:
        return float(value)
    units = value / tick
    if abs(units - round(units)) <= 2 * math.ulp(units):
        units = round(units)
    return float(Decimal(str(tick)) * (math.ceil(units) if up else math.floor(units)))


def quote(mean, sigma, change, previous=None, tick=0.0):
    """方向为多 1、空 -1，无报价为 0。上一单传 (方向, 价格)。"""
    if not (mean > 0 and sigma > 0 and math.isfinite(mean + sigma + change)):
        return 0, 0.
    if previous and abs(change) < .25 * sigma:
        side = previous[0]
    elif change == 0:
        return 0, 0.
    else:
        side = 1 if change < 0 else -1
    price = _price(mean - side * 3 * sigma * mean, tick, side < 0)
    if price <= 0:
        return 0, 0.
    if previous and previous[0] == side:
        delta = price - previous[1]
        if (abs(delta) <= previous[1] * .01
                or (abs(change) >= 1.5 * sigma and side * delta < 0)):
            return tuple(previous)
    return side, price


def minimum(price, step, min_qty, min_notional):
    """最低可发量必须同时满足数量和名义金额下限。"""
    p, step, qty, value = map(lambda x: Decimal(str(x)), (price, step, min_qty, min_notional))
    return float((max(qty, value / p) / step).to_integral_value(rounding=ROUND_CEILING) * step)


def liquidation_price(side, entry, maintenance):
    """逐仓首档、维持金额扣减为零，按 Freqtrade 的 Binance 公式。"""
    if side not in (1, -1) or not 0 < maintenance < 1 / LEVERAGE or entry <= 0:
        raise ValueError("逐仓首档参数不适用")
    return entry * (1 - side / LEVERAGE) / (1 - side * maintenance)


def exits(side, entry, sigma, liquidation, tick=0.0):
    """止盈限价向外取整，标记价止损向内取整，留强平距离的 5%。"""
    distance = (entry - liquidation) * side
    if side not in (1, -1) or not (distance > 0 and entry > 0 and sigma > 0):
        raise ValueError("退出条件缺失")
    width = min(entry * min(3 * sigma, .25 if side == 1 else .20), .95 * distance)
    target = _price(entry + side * 1.5 * sigma * entry, tick, side > 0)
    stop = _price(entry - side * width, tick, side > 0)
    if not (target > 0 and stop > 0 and (entry - stop) * side > 0):
        raise ValueError("价格精度无法放入退出单")
    return target, stop
