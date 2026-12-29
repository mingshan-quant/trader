"""#497 只造合成行情。整点以前一分钟收盘，未来价格不得改变已经挂出的单。"""
from decimal import Decimal

import numpy as np
import pandas as pd
import pytest

from user_data import DeepBid


def test_bid_price_uses_only_closed_minutes():
    t = pd.date_range("2024-04-02", periods=300, freq="min", tz="UTC")
    close = pd.Series(100., t)
    close.iloc[59] = 101.
    w = np.exp2(-np.arange(11)/864)
    expected = 101 * (1 - 3*np.log(1.01)*np.sqrt(288/sum(w)))
    assert DeepBid.price(close, t[60]) == pytest.approx(expected)
    close.iloc[60:] *= 3
    assert DeepBid.orders(close).at[t[60]] == pytest.approx(expected)
    assert DeepBid.price(close.iloc[:60], t[60]) == pytest.approx(expected)
    assert DeepBid.price(close, t[61]) is None
    assert DeepBid.price(close.iloc[:59], t[60]) is None
    assert DeepBid.price(close.drop(t[4]), t[60]) is None
    with pytest.raises(ValueError, match="连续"):
        DeepBid.orders(close.iloc[1:])


def test_bid_pool_order_and_stop():
    amounts = {f"A{i}USDT":i for i in range(42)}
    amounts.update(ETHUSDT=2000, BTCUSDC=1000, B41USDT=41)
    pool = DeepBid.pool(amounts)
    assert len(pool) == 40 and pool[:3] == ["A41USDT","B41USDT","A40USDT"] and pool[-1]=="A3USDT"
    assert DeepBid.stop_price(1.1)==Decimal(".825")
    with pytest.raises(ValueError):
        DeepBid.pool({"BTCUSDT": np.nan})


@pytest.mark.parametrize("bid,edge", [(100.,99.9),(1.1,1.0989),(.000003,.000002997)])
def test_bid_first_fill(bid, edge):
    lows = np.array([0., np.nextafter(edge,np.inf), edge, edge/2])
    assert DeepBid.first_fill(lows, np.array([0,1,2,1]), bid)==2
    assert DeepBid.first_fill(lows[:2], np.array([0,1]), bid) is None
