"""原生缺口：Freqtrade 的测试不覆盖本仓结算。数据全部合成：交易所已撤止损，Freqtrade 仍记未结、零成交。"""
from unittest.mock import Mock
import pytest
from ops.risk.settle import reconcile

S = "AAVEUSDT"
# 相对毫秒，负值在场景起点之前。第 1 分钟开空，第 2 分钟交收资金费，第 3 分钟平仓。交收时刻比账户流水晚 3 毫秒。
TRADE = dict(
    pair="AAVE/USDT:USDT", is_open=False, is_short=True, open_timestamp=60000, close_timestamp=180000,
    orders=[dict(order_id=i, ft_order_side=side, ft_is_entry=side == "sell", filled=q, is_open=side == "stoploss")
            for i, side, q in (("1", "sell", 0.1), ("9", "stoploss", 0.0), ("2", "buy", 0.1))])


def venue():
    ex = Mock()
    ex.fapiPrivateGetAlgoOrder.return_value = dict(algoId="9", symbol=S, algoStatus="CANCELED", actualOrderId="")
    ex.fapiPrivateGetUserTrades.return_value = [
        dict(symbol=S, id=i, orderId=i, side=side, time=ms, price=price, qty="0.1", quoteQty=quote,
             commission=fee, commissionAsset="USDT", realizedPnl=pnl)
        for i, side, ms, price, quote, fee, pnl in (
            ("1", "SELL", "61000", "100", "10", "0.004", "0"), ("2", "BUY", "181000", "90", "9", "0.0036", "1"))]
    bars = ex.fapiPublicGetKlines.return_value = [
        ["60000", "", "101", "99", "", "", "119999"], ["120000", "", "101", "89", "", "", "179999"],
        ["180000", "", "94", "89", "", "", "239999"]]
    ex.fapiPublicGetKlines.side_effect = lambda q: [b for b in bars if b[0] == str(q["startTime"])]
    ex.fapiPublicGetFundingRate.return_value = [dict(symbol=S, fundingTime=ms) for ms in ("-120000", "0", "120003")]
    ex.fapiPublicGetPremiumIndex.return_value = dict(symbol=S, time="182000", nextFundingTime="240000")
    ex.fapiPrivateGetIncome.return_value = [
        dict(symbol=S, asset="USDT", incomeType="FUNDING_FEE", tranId="7", time="120000", income="-0.002")]
    return ex


def test_cancelled_stop_left_open_settles():
    got = reconcile(venue(), TRADE)
    # 净额 = 1 毛利 - 0.0076 实付 - 0.002 资金费。对照按 99 卖、94 买、双边万五，再减同一笔资金费。
    want = dict(net=0.9904, entry_quote=10, funding=-0.002, minute_proxy=0.48835)
    assert {k: float(got[k]) for k in want} == want


@pytest.mark.parametrize("api,spoil", [
    ("fapiPrivateGetAlgoOrder", lambda r: r.update(algoStatus="NEW")),  # 撤单未确认
    ("fapiPrivateGetAlgoOrder", lambda r: r.update(algoStatus="FINISHED", actualOrderId="3")),  # 止损其实已触发
    ("fapiPublicGetKlines", lambda r: r[2].insert(6, "9" * 13)),  # 平仓那分钟未收盘
    ("fapiPrivateGetUserTrades", lambda r: r.append(r[0])),  # 成交重复
    ("fapiPrivateGetIncome", lambda r: r.append(r[0])),  # 资金费重复
    ("fapiPrivateGetUserTrades", lambda r: r.pop()),  # 缺平仓成交
    ("fapiPrivateGetIncome", lambda r: r.pop()),  # 缺资金费
    ("fapiPublicGetFundingRate", lambda r: r.pop()),  # 缺交收时点
    ("fapiPublicGetFundingRate", lambda r: r[2].update(fundingTime="142000")),  # 与流水差 22 秒，不是同一次交收
    ("fapiPrivateGetUserTrades", lambda r: r[0].update(time="120001")),  # 只差 3 毫秒，但流水在开仓前、交收在开仓后
    ("fapiPrivateGetUserTrades", lambda r: r[1].update(time="120001")),  # 只差 3 毫秒，但流水在平仓前、交收在平仓后
])
def test_unproven_never_counts(api, spoil):
    ex = venue()
    spoil(getattr(ex, api).return_value)
    assert reconcile(ex, TRADE) is None
