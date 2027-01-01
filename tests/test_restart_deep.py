"""主程序与守护都重启时，不能把已确认的本仓止损误当成别的策略。"""
import json

import pytest
from test_halt import TAGS, fixture as fixture, guard_position, register
from ops.risk.halt import Guard


def record(g, result):
    g.share(result)
    g.publisher.join(2)
    assert not g.publisher.is_alive()


@pytest.mark.parametrize("case", ["同仓", "二次重启", "最后一读恢复", "止损换号", "止损放宽", "未足额", "非标记价",
                                  "触发方向错", "仓量变", "均价变", "仓已换", "未登记", "无凭据",
                                  "凭据损坏", "已换账", "失联又恢复", "回执冲突", "没有止损"])
@pytest.mark.parametrize("tag", TAGS)
def test_double_restart(fixture, monkeypatch, tag, case):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    register(monkeypatch, 合成=-.25)
    row, stop = guard_position(ex, ft)
    row["updateTime"] = 99000
    order = ft.status.return_value[0]["orders"][0]
    order["ft_order_side"] = "stoploss"
    if case != "未登记": ft.status.return_value[0]["enter_tag"] = tag
    stop["triggerPrice"] = "95" if case == "未登记" else "75"
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        record(g, "ready")
    file = root / ".guard-beat"
    if case == "止损换号": stop["algoId"] = 8
    if case == "止损放宽": stop["triggerPrice"] = "74.99"
    if case == "未足额": stop["quantity"] = "0.99"
    if case == "非标记价": stop["workingType"] = "CONTRACT_PRICE"
    if case == "触发方向错": row["markPrice"] = "74"
    if case == "仓量变": row["positionAmt"] = "0.9"
    if case == "均价变": row["entryPrice"] = "99"
    if case == "仓已换": row["updateTime"] += 1
    if case == "未登记": stop["triggerPrice"] = "75"
    if case == "无凭据": file.unlink()
    if case == "凭据损坏":
        data = json.loads(file.read_bytes())
        data["digest"] = "0"*64
        file.write_text(json.dumps(data))
    if case == "回执冲突": ex.fapiPrivateGetOpenAlgoOrders.return_value.append(dict(stop, quantity="0.2"))
    if case == "没有止损": ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    if case == "最后一读恢复": ex.fapiPrivateGetOpenAlgoOrders.side_effect = [[]] * 6 + [[stop], [stop]]
    if case == "已换账":
        now[0] += 6
        with Guard(root, ex, ft) as g: assert g.step() == "ready"
    ft.status.side_effect = TimeoutError
    if case == "二次重启":
        now[0] += 6
        with Guard(root, ex, ft) as g:
            assert g.step() == "hold"
            record(g,"hold")
    with Guard(root, ex, ft) as g:
        for t in range(7):
            now[0] += 6
            if case == "失联又恢复" and t == 1:
                ft.status.side_effect = None
                ft.status.return_value[0]["enter_tag"] = "RangeLong"
            assert g.step() == "hold" and not (root / ".writer").read_bytes()
            if t < 5: ex.fapiPrivatePostOrder.assert_not_called()
    if case in ("同仓", "二次重启", "最后一读恢复"):
        ex.fapiPrivatePostOrder.assert_not_called()
        ex.fapiPrivateDeleteAlgoOrder.assert_not_called()
    else:
        ex.fapiPrivatePostOrder.assert_called_once_with(g.close_only("ETHUSDT", row["positionAmt"]))


@pytest.mark.parametrize("case", ["合格", "宽一档", "标签不唯一", "未确认止损号", "缺时间", "原有两张剩一张", "仓位换代", "保护换号"])
@pytest.mark.parametrize("tag", [*TAGS, "RangeLong", "RangeShort"])
def test_preserve_confirmed_price_only(fixture, monkeypatch, case, tag):
    from ccxt import TICK_SIZE
    from freqtrade.persistence import Trade

    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    register(monkeypatch, 合成=-.25)
    short = tag == "RangeShort"
    row, stop = guard_position(ex, ft, short)
    row.update(entryPrice="2499.996" if short else "2500.004", markPrice="2500", updateTime=99000)
    trade = Trade(amount=1, fee_open=0, is_short=short, price_precision=.01,
                  precision_mode_price=TICK_SIZE, leverage=1, open_rate=2500)
    trade.adjust_stop_loss(2500, -.25 if tag in TAGS else -.05)
    stop["triggerPrice"] = str(trade.stop_loss)
    local = ft.status.return_value[0]
    local.update(enter_tag=tag, open_rate=2500, price_precision=.01,
                 precision_mode=TICK_SIZE, stop_loss_abs=trade.stop_loss)
    local["orders"][0]["ft_order_side"] = "stoploss"
    if case == "标签不唯一": ft.status.return_value.append(dict(local, trade_id=2, enter_tag="RangeLong"))
    if case == "未确认止损号": local["orders"][0]["ft_order_side"] = "buy"
    if case == "缺时间": row.pop("updateTime")
    if case == "原有两张剩一张":
        local["orders"].append(dict(local["orders"][0], order_id="10"))
        ex.fapiPrivateGetOpenAlgoOrders.return_value.append(dict(stop, algoId=10))
    with Guard(root, ex, ft) as g:
        record(g, g.step())
    if case == "宽一档": stop["triggerPrice"] = str(trade.stop_loss + (.01 if short else -.01))
    if case == "仓位换代": row["updateTime"] += 1
    if case == "保护换号": stop["algoId"] = 8
    if case == "原有两张剩一张": ex.fapiPrivateGetOpenAlgoOrders.return_value.pop(0)
    ft.show_config.side_effect = ft.status.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        for _ in range(6):
            now[0] += 6
            assert g.step() == "hold" and not (root / ".writer").read_bytes()
        if case in ("合格", "原有两张剩一张"):
            ex.fapiPrivatePostOrder.assert_not_called()
            g.lock()
            now[0] += 6
            assert g.step() == "halt"
            ex.fapiPrivatePostOrder.assert_called_once_with(g.close_only("ETHUSDT", row["positionAmt"]))
            ex.fapiPrivateGetOpenOrders.return_value = [dict(g.close_only("ETHUSDT", row["positionAmt"]),
                    orderId=8, reduceOnly=True, status="NEW", origQty="1", executedQty="0")]
            now[0] += 180
            assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_called_once_with(g.close_only("ETHUSDT", row["positionAmt"]))
