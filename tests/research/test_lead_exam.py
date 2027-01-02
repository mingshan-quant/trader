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

from ops.research import lead_exam as exam


def candles(n=4500):
    ix = pd.date_range("2026-03-01", periods=n, freq="min", tz="UTC")
    return pd.DataFrame({"open": 100., "high": 100.1, "low": 99., "close": 100., "volume": 100.}, index=ix)


def marks(bars):
    return pd.DataFrame({"open": 100., "high": 100.1, "low": 99., "rate": 0.}, index=bars.index)


def test_causality_and_price_through(monkeypatch):
    bars = candles(500)
    bars.iloc[1:4, bars.columns.get_loc("low")] = [95., 94.91, 94.905]
    bars.iloc[3, bars.columns.get_loc("high")] = 110.
    bars.iloc[4, bars.columns.get_loc("high")] = 110.
    def fake(close):
        return pd.DataFrame({"mean": 100., "sigma": 1/60, "change": -.01}, index=close.index)
    monkeypatch.setattr(rules, "features", fake)
    market = dict(tickSize=.01, stepSize=.01, minQty=.01, minNotional=5, maintMarginRatio=.005, initialLeverage=10)
    trades = list(exam.simulate("AUSDT", bars, market, np.ones(len(bars), bool), marks))
    assert len(trades) == 1
    one, = trades
    assert one.opened == bars.index[3] and one.closed == bars.index[4]
    assert one.entry == 95 and one.exit == 97.38 and one.reason == "target"
    assert one.quantity == .06 and one.net == pytest.approx(.06 * (2.38 - (95 + 97.38)*.0002))


@pytest.mark.parametrize("side", [1,-1])
def test_liquidation_and_stop_priority(side):
    x = candles(241)
    m = marks(x)
    x.loc[x.index[1], ["high", "low"]] = [111., 89.]
    m.loc[x.index[1], ["high","low"]] = [108.,92.]
    t = exam.settle("AUSDT", side, 100, 2., .02, .005, .01, x, m)
    assert t.reason == "stop" and t.exit == 100-11*side
    assert t.net == pytest.approx(-22 - 200*.0002 - t.exit*2*.002)
    m.loc[x.index[1],["high","low"]] = [112.,88.]
    t = exam.settle("AUSDT", side, 100, 2., .02, .005, .01, x, m)
    assert t.reason == "liquidation" and t.net <= -20


def test_funding_and_deadline():
    x = candles(241)
    m = marks(x)
    m.loc[x.index[[0,2,240]], "rate"] = [.02,.0001,.0002]
    results = [exam.settle("BTCUSDT", side, 100, 2., .03, .005, .01, x, m) for side in (1,-1)]
    assert [t.funding for t in results] == pytest.approx([.06,-.06])
    assert [t.net for t in results] == pytest.approx([-.50,-.38])
    assert all(t.reason == "timeout" and t.closed == x.index[-1] for t in results)
    with pytest.raises(ValueError):
        exam.settle("BTCUSDT", 1, 100, 2., .03, .005, .01, x, m.iloc[:-1])


def test_stats():
    trades = []
    for i in range(20):
        stamp = pd.Timestamp("2026-03-01", tz="UTC") + pd.Timedelta(days=i)
        trades += [exam.Trade("X", 1, stamp, stamp, 100., 101., 1., "target", 0., .5+i/100),
                   exam.Trade("Y", -1, stamp, stamp, 100., 99., 2., "target", 0., 1.)]
    result = exam.stats(trades)
    assert result["成交日"] == 20 and result["笔数"] == 40 and result["通过"]
    assert result["去最好五天"] == pytest.approx(sum((1.50+i/100)/300 for i in range(15)))
    assert result["单侧p"] < .0125
    assert not exam.stats(trades[2:])["通过"]
    assert not exam.stats([])["通过"]
