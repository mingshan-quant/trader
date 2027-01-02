"""只造行情，开发检验和策略共用相同挂单规则。"""
import numpy as np
import pandas as pd
import pytest

from user_data import lead_signal as rules


def test_lag():
    ix = pd.date_range("2026-03-01", periods=4600, freq="min", tz="UTC")
    close = pd.Series(np.exp(np.sin(np.arange(len(ix)) / 80) * .014), index=ix)
    full = rules.features(close)
    assert full.sigma.iloc[:4384].isna().all()
    cutoff = 4402
    v = np.log(close.iloc[4:cutoff - 60:5]).diff().dropna().to_numpy()
    assert full.sigma.iloc[cutoff-1] == pytest.approx(np.sqrt(288 * np.average(
        v*v, weights=.5**(np.arange(len(v))[::-1]/864))))
    assert full["mean"].iloc[cutoff-1] == pytest.approx(close.iloc[cutoff-60:cutoff].mean())
    assert full.change.iloc[cutoff-1] == pytest.approx(close.iloc[cutoff-1]/close.iloc[cutoff-16]-1)
    five = close.iloc[4::5].copy()
    five.index -= pd.Timedelta(minutes=4)
    live = rules.features(close.iloc[cutoff-61:cutoff], five)
    pd.testing.assert_series_equal(full.iloc[cutoff-1], live.iloc[-1])
    close.iloc[cutoff-60:] *= 3
    assert rules.features(close).sigma.iloc[cutoff-1] == pytest.approx(full.sigma.iloc[cutoff-1])


def test_limits():
    assert rules.quote(100, .04, -.03) == (1, 88)
    assert rules.quote(100, .04, .03) == (-1, 112)
    assert rules.quote(100, .04, 0) == (0, 0)
    assert rules.quote(100, .04, 0, (1, 84)) == (1, 84)
    assert rules.quote(100, .04, -.06, (1, 95)) == (1, 95)
    assert rules.quote(100, .04, -.06, (1, 83)) == (1, 88)
    assert rules.quote(100, .04, .06, (-1, 104)) == (-1, 104)
    assert rules.quote(100, .04, .01, (1, 110)) == (-1, 112)
    assert rules.quote(100, .04, .01, (-1, 111)) == (-1, 111)
    assert rules.quote(100, .04, -.01, tick=3) == (1, 87)
    assert rules.quote(100, .04, .01, tick=3) == (-1, 114)


@pytest.mark.parametrize("side", (1, -1))
def test_liquidation(side):
    price = rules.liquidation_price(side, 100, .005)
    assert 10 + side * (price - 100) == pytest.approx(.005 * price)
    target, stop = rules.exits(side, 100, .04, price, .01)
    assert target == pytest.approx(100 + side*6)
    assert (stop-price)*side >= .05*abs(100-price) - 1e-12
    assert abs(stop-price) <= .05*abs(100-price)+.01
    _, close = rules.exits(side, 100, .01, price, .01)
    assert close == pytest.approx(100 - side*3)
    assert rules.minimum(1670, .001, .001, 5) == .003
    assert rules.minimum(1666, .001, .001, 5) == .004
