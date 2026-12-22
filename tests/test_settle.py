"""原生缺口：Freqtrade 的测试不覆盖本仓结算。数据全部合成：交易所已撤止损，Freqtrade 仍记未结、零成交。"""
from unittest.mock import Mock
import pytest
from ops.risk.settle import reconcile

S, H = "AAVEUSDT", 3600000
# 每 8 小时交收一次，交收时刻比账户流水晚 3 毫秒。8 点及以前归上一仓，本仓 8 点过 40 秒开空，16 点过 50 秒平仓，只算 16 点。
TRADE = dict(
    pair="AAVE/USDT:USDT", is_open=False, is_short=True, open_timestamp=8 * H + 40000, close_timestamp=16 * H + 50000,
    orders=[dict(order_id=i, ft_order_side=side, ft_is_entry=side == "sell", filled=q, is_open=side == "stoploss")
            for i, side, q in (("1", "sell", 0.1), ("9", "stoploss", 0.0), ("2", "buy", 0.1))])


@pytest.fixture(params=[16, 24])
def venue(request):
    # 历史已公布到 16 点或 24 点，当前时间在其后 90 秒，下次交收再过 8 小时。
    ex = Mock()
    ex.fapiPrivateGetAlgoOrder.return_value = dict(algoId="9", symbol=S, algoStatus="CANCELED", actualOrderId="")
    ex.fapiPrivateGetUserTrades.return_value = [
        dict(symbol=S, id=i, orderId=i, side=side, time=str(ms), price=price, qty="0.1", quoteQty=quote,
             commission=fee, commissionAsset="USDT", realizedPnl=pnl)
        for i, side, ms, price, quote, fee, pnl in (
            ("1", "SELL", 8 * H + 40000, "100", "10", "0.004", "0"),
            ("2", "BUY", 16 * H + 50000, "98", "9.8", "0.0039", "0.2"))]
    bars = ex.fapiPublicGetKlines.return_value = [
        [str(h * H), "", high, low, "", "", str(h * H + 59999)] for h, high, low in ((8, "101", "99"), (16, "100", "97"))]
    flows = ex.fapiPrivateGetIncome.return_value = [
        dict(symbol=S, asset="USDT", incomeType="FUNDING_FEE", tranId=str(h), time=str(h * H), income=fee)
        for h, fee in ((0, "-0.001"), (8, "-0.003"), (16, "-0.002"))]
    # 和交易所一样按查询时段筛选，留了余量就会带出上一仓那笔。
    ex.fapiPublicGetKlines.side_effect, ex.fapiPrivateGetIncome.side_effect = (
        lambda q: [b for b in bars if b[0] == str(q["startTime"])],
        lambda q: [r for r in flows if q["startTime"] <= int(r["time"]) <= q["endTime"]])
    ex.fapiPublicGetFundingRate.return_value = [
        dict(symbol=S, fundingTime=str(h * H + 3)) for h in (0, 8, 16, 24) if h <= request.param]
    ex.fapiPublicGetPremiumIndex.return_value = dict(
        symbol=S, time=str(request.param * H + 90000), nextFundingTime=str((request.param + 8) * H))
    return ex


def test_cancelled_stop_left_open_settles(venue):
    # 净额 = 0.2 毛利 - 0.0079 实付 - 0.002 资金费，上一仓的 0.003 不算。对照按 99 卖、100 买、双边万五，再减同一笔资金费。
    want = dict(net=0.1901, entry_quote=10, funding=-0.002, minute_proxy=-0.11195)
    assert {k: float(v) for k, v in reconcile(venue, TRADE).items() if k in want} == want


# 历史和流水里下标 2 都是 16 点那次。
@pytest.mark.parametrize("apis,spoil", [
    ("fapiPrivateGetAlgoOrder", lambda r: r.update(algoStatus="NEW")),  # 撤单未确认
    ("fapiPrivateGetAlgoOrder", lambda r: r.update(algoStatus="FINISHED", actualOrderId="3")),  # 止损其实已触发
    ("fapiPublicGetKlines", lambda r: r[1].insert(6, "9" * 13)),  # 平仓那分钟未收盘
    ("fapiPrivateGetUserTrades", lambda r: r.append(r[0])),  # 成交重复
    ("fapiPrivateGetIncome", lambda r: r.append(r[2])),  # 资金费重复
    ("fapiPrivateGetUserTrades", lambda r: r.pop()),  # 缺平仓成交
    ("fapiPrivateGetIncome", lambda r: r.pop(2)),  # 缺资金费
    ("fapiPublicGetFundingRate", lambda r: r.pop(0)),  # 开仓前只有一个时点，无法核定周期
    ("fapiPublicGetFundingRate", lambda r: r.pop(2)),  # 缺交收时点
    ("fapiPublicGetFundingRate fapiPrivateGetIncome", lambda r: r.pop(2)),  # 两处都缺 16 点，24 点公布前后都不能当成零
    ("fapiPublicGetFundingRate", lambda r: r[2].update(fundingTime=str(16 * H + 22000))),  # 与流水差 22 秒，不是同一次交收
    ("fapiPrivateGetUserTrades", lambda r: r[0].update(time=str(16 * H + 1))),  # 只差 3 毫秒，但流水在开仓前、交收在开仓后
    ("fapiPrivateGetUserTrades", lambda r: r[1].update(time=str(16 * H + 1))),  # 只差 3 毫秒，但流水在平仓前、交收在平仓后
])
def test_unproven_never_counts(venue, apis, spoil):
    for api in apis.split():
        spoil(getattr(venue, api).return_value)
    assert reconcile(venue, TRADE) is None


@pytest.mark.parametrize("offsets", [(17, 0, 14), (0, 0, 21)])
def test_public_clock(venue, offsets):
    # 同一交收周期，公开时间含毫秒尾差，模拟账户流水在整点。按实付入账。
    for r, h, lag in zip(venue.fapiPublicGetFundingRate.return_value, (0, 8, 16), offsets):
        r["fundingTime"] = str(h * H + lag)
    test_cancelled_stop_left_open_settles(venue)
