"""离线限价买单。逐笔首成、末成、Freqtrade 建单和确认时刻各不相同。"""
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from freqtrade.persistence import Order
from freqtrade.rpc.api_server.api_schemas import OrderSchema

from ops.research import 流水
from ops.research.整圈 import jst, settle
from test_book import START, HOUR, exchange, sold


def delayed(wait=600_000):
    first, last = START + wait, START + wait + 80_000
    end = first + 4*HOUR
    # 真实原生订单序列化和 API 字段，撤余确认的时刻晚于首成。
    order = Order(ft_pair="AAVE/USDT:USDT", order_id="7", order_type="limit", ft_order_side="buy",
                  status="canceled", ft_is_open=False, filled=.1, amount=.2, price=100,
                  order_date=datetime.fromtimestamp(START/1000, UTC),
                  order_filled_date=datetime.fromtimestamp(last/1000, UTC))
    trade = sold("-.01", "DeepBid") | dict(is_short=False, close_timestamp=end, open_fill_timestamp=last,
        orders=[OrderSchema(**order.to_json("buy")).model_dump(),
                dict(order_id="8", order_type="market", ft_order_side="sell", is_open=False, filled=.1)])
    api = exchange(duration=end-START)
    a,b = api.fapiPrivateGetUserTrades.side_effect({})
    a.update(time=first, side="BUY", qty=".04", quoteQty="4", commission=".002")
    b.update(side="SELL")
    c = dict(a, id="9", time=last, qty=".06", quoteQty="6", commission=".003")
    api.fapiPrivateGetUserTrades.side_effect = lambda _: [c, b, a]
    api.fapiPrivateGetIncome.side_effect = lambda _: [
        dict(tranId=x["id"], time=x["time"], symbol=x["symbol"], asset="USDT",
             incomeType="COMMISSION", income="-"+x["commission"]) for x in (a,c,b)]
    return trade, api


@pytest.mark.parametrize("wait", [60_000,61_000,600_000,3_599_000])
def test_deepbid_first_exchange_fill(wait):
    trade, api = delayed(wait)
    proof = dict(export_matches=True, trade={k:trade[k] for k in 流水.FIELDS}, **流水.statement(trade,api))
    row, _ = settle(trade, proof)
    assert row["入场JST"] == jst(START+wait) and row["退出JST"] == jst(START+wait+4*HOUR)
    assert Decimal(str(row["净额"])) == Decimal("-.01")
    assert all("orderId" not in x and "id" not in x for x in proof["fills"])


@pytest.mark.parametrize("bad", ["改号", "改首成", "改分笔量", "改委托量", "错方向", "错标签", "市价", "委托晚于成交", "已撤未核",
                                 "缺摘要", "缺委托", "漏实付", "退出迟报"])
def test_deepbid_late_requires_same_order_and_payment(bad):
    trade, api = delayed()
    proof = dict(export_matches=True, trade={k:trade[k] for k in 流水.FIELDS}, **流水.statement(trade,api))
    order = trade["orders"][0]
    if bad == "改号":
        order["order_id"] = "700"
        proof["order_digest"] = 流水.order_digest(trade)
    elif bad == "改首成":
        proof["fills"][0]["time"] += 1
        proof["bills"][0]["time"] += 1
    elif bad == "改分笔量":
        for part in proof["fills"][:2]:
            part.update(qty=".05", quoteQty="5")
    elif bad == "改委托量":
        order["filled"] = .11
        proof["order_digest"] = 流水.order_digest(trade)
    elif bad == "错方向":
        trade["is_short"] = proof["trade"]["is_short"] = True
    elif bad == "错标签":
        trade["enter_tag"] = proof["trade"]["enter_tag"] = "RangeLong"
    elif bad == "市价":
        order["order_type"] = "market"
    elif bad == "委托晚于成交":
        order["order_timestamp"] = START + 601_000
    elif bad == "已撤未核":
        order["is_open"] = True
    elif bad == "缺摘要":
        proof.pop("bid_fills", None)
    elif bad == "缺委托":
        trade.pop("orders")
    elif bad == "漏实付":
        proof["bills"].pop()
    elif bad == "退出迟报":
        trade["close_timestamp"] += 60_001
        proof["trade"]["close_timestamp"] = trade["close_timestamp"]
    with pytest.raises(ValueError):
        settle(trade, proof)


@pytest.mark.parametrize("missing", ["bid_fills", "order_digest"])
def test_deepbid_immediate_still_needs_order_proof(missing):
    trade, api = delayed(1000)
    proof = dict(export_matches=True, trade={k:trade[k] for k in 流水.FIELDS}, **流水.statement(trade, api))
    proof.pop(missing, None)
    with pytest.raises(ValueError):
        settle(trade, proof)


@pytest.mark.parametrize("tag", ["RangeLong", "ETHBreak", None])
def test_existing_tags_keep_original_entry_time_check(tag):
    for wait in (60_000, 60_001):
        trade, api = delayed(wait)
        trade["enter_tag"] = tag
        proof = dict(export_matches=True, trade={k:trade[k] for k in 流水.FIELDS}, **流水.statement(trade, api))
        assert "bid_fills" not in proof
        if wait == 60_000:
            assert settle(trade, proof)[0]["入场JST"] == jst(START+wait)
        else:
            with pytest.raises(ValueError, match="成交时段不符"):
                settle(trade, proof)
