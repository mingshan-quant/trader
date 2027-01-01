"""交接只用合成仓位，直接核对守护本拍落盘的交接记录。"""
import json

import pytest
from test_beat import LEGACY, lane as lane, step


@pytest.mark.parametrize("why", ["未核", "余额读不到", "超额退单", "部分成交"])
@pytest.mark.parametrize("tag", ["RangeLong", "DeepBid"] if LEGACY else ["RangeLong"])
def test_defend_even_if_no_entry(lane, why, tag):
    g, ex, ft, _ = lane
    buy = dict(symbol="A00USDT", side="BUY", orderId=17, type="LIMIT", timeInForce="GTX",
               reduceOnly=False, status="PARTIALLY_FILLED", price="100", origQty=".1", executedQty=".02")
    sell = dict(symbol="A00USDT", type="MARKET", side="SELL", orderId=31, reduceOnly=True,
                status="NEW", origQty=".01", executedQty=".02" if why == "超额退单" else "0")
    ft.status.return_value = [dict(pair="A00/USDT:USDT", amount=".02", trade_id=1, is_short=False,
                                   leverage=1, enter_tag=tag, orders=[dict(order_id="17", is_open=True)])]
    ex.fapiPrivateGetOpenOrders.return_value = [buy, sell]
    held = dict(symbol="A00USDT", positionAmt=".02", positionSide="BOTH", markPrice="100")
    ex.fapiPrivateV3GetPositionRisk.return_value = [held]
    balance = ex.fapiPrivateV2GetAccount
    balance.return_value["positions"] = [dict(symbol="A00USDT", positionAmt=".02", isolated=True)]
    if why == "未核": (g.root/"continuity").touch()
    if why == "余额读不到": balance.side_effect = TimeoutError
    assert step(g) == "hold"
    data = json.loads((g.root/".deepbid").read_text())["data"]
    assert not data["until"] and not data["stops"]
    assert data["positions"] == [held]
    assert data["orders"] == [buy, sell]
    assert data["trades"] == ft.status.return_value


def test_missing_day_keeps_current_snapshot(lane, monkeypatch):
    from ops.risk import beat
    g, _, _, _ = lane
    put = beat.replace_file
    def write(path, data):
        if path.name == ".deepbid-day": raise OSError
        put(path, data)
    monkeypatch.setattr(beat, "replace_file", write)
    assert step(g) == "ready"
    assert not (g.root/".deepbid-day").exists()
    assert json.loads((g.root/".deepbid").read_text())["data"]["tip"] == g.tip.read_text()
