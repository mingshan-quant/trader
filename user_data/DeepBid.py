"""远价限价买单 #497 共用规则。原始合约名，UTC 分钟开盘时间索引。没有下单或行情接口。"""
from decimal import Decimal
import numpy as np
import pandas as pd


def pool(turnover):
    """调用方先按上月完整目录排除非加密合约。前月 USDT 计价成交额，同额按合约名。"""
    values = {s: Decimal(str(n)) for s, n in turnover.items() if s.isalnum() and s.endswith("USDT") and s != "ETHUSDT"}
    if not all(n.is_finite() and n >= 0 for n in values.values()):
        raise ValueError("前月成交额不全")
    return sorted(values, key=lambda s: (-values[s], s))[:40]


def orders(close):
    """连续区间内所有整点的限价。每根 5 分钟线在收完之后才可用。"""
    idx = close.index
    if (not len(idx) or str(idx.tz) != "UTC" or idx[0] != idx[0].floor("h")
            or not idx.equals(pd.date_range(idx[0], periods=len(idx), freq="min", unit=idx.unit))
            or not np.isfinite(close).all() or not (close > 0).all()):
        raise ValueError("分钟收盘价不连续")
    last = close.iloc[4::5].copy()
    last.index += pd.Timedelta(minutes=1)
    var = np.log(last).diff().pow(2).ewm(halflife=3*288, adjust=True).mean()
    bids = last * (1 - 3*np.sqrt(var*288))
    return bids[(bids > 0) & (bids.index.minute == 0)]


def price(close, at):
    """实盘整点只传本次连续预热以来的分钟收盘价。缺整点前最后一分钟或没有正挂价时返回 None。"""
    at = pd.Timestamp(at).tz_convert("UTC")
    if at != at.floor("h"):
        return None
    prior = close.loc[close.index < at]
    if prior.empty or prior.index[-1] != at - pd.Timedelta(minutes=1):
        return None
    try:
        return orders(prior).get(at)
    except ValueError:
        return None


def stop_price(bid):
    return Decimal(str(bid))*Decimal(".75")


def first_fill(low, volume, bid):
    """一小时内首次有量且穿价千分之一的分钟。向下取可比浮点数，等号算成交。"""
    exact = Decimal(str(bid))*Decimal(".999")
    edge = float(exact)
    if Decimal(str(edge)) > exact:
        edge = np.nextafter(edge, -np.inf)
    hit = (low <= edge) & (volume > 0)
    return int(hit.argmax()) if hit.any() else None
