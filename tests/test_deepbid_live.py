"""Freqtrade 原生超时和交易库，交易所只提供合成回执。"""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
from freqtrade.persistence import Trade, init_db
from freqtrade.strategy import IStrategy

from user_data.deepbid_live import Bid, Desk, HOUR


AT = datetime(2026, 12, 30, tzinfo=timezone.utc)
SEC = timedelta(seconds=1)
B = Bid("AAVE/USDT:USDT", AT, 1, D(100), D(75), D(".01"), D(".07"), D(7))
NEXT = replace(B, hour=AT + HOUR)
OPEN = dict(id="7", clientOrderId=B.key, symbol=B.pair, side="buy", type="limit",
            amount=".07", price="100", filled="0", status="open")


@pytest.fixture
def desk(tmp_path):
    init_db(f"sqlite:///{tmp_path}/trades.sqlite")
    yield Desk(Mock(return_value=True))
    Trade.session.remove()


def test_claim_survives_restart_and_lost_reply(desk):
    bars = pd.DataFrame({"date": [AT-HOUR, AT]})
    assert desk.signal(bars, B, AT).enter_long.tolist() == [1, 0]
    assert desk.claim(B, AT) == B.key and desk.claim(B, AT) is None
    ex = Mock()
    ex.fetch_order.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        desk.refresh(ex, B.key, NEXT.hour)
    ex.cancel_order_with_result.assert_not_called()
    Trade.session.remove()
    again = Desk(desk.permit)
    assert again.claim(B, AT) is None and again.claim(NEXT, NEXT.hour) is None
    assert not again.confirm_flat(B.key, 0, 0)
    assert again.claim(replace(B, pair="BTC/USDT:USDT"), AT)
    assert not again.signal(bars, B, AT).enter_long.any()


@pytest.mark.parametrize("why", ["整点", "撤销许可", "部分成交"])
def test_cancel_rechecks_original_order(desk, why):
    assert desk.claim(B, AT + 9*SEC)
    ex = Mock()
    ex.fetch_order.return_value = OPEN
    desk.refresh(ex, B.key, NEXT.hour - SEC)
    ex.cancel_order_with_result.assert_not_called()
    desk.config = {"unfilledtimeout": {"entry": 60}}
    trade = SimpleNamespace(pair=B.pair, entry_side="buy", exit_side="sell")
    order = SimpleNamespace(ft_order_side="buy", status="open", order_date_utc=AT + 9*SEC, order_id="7", filled=0)
    assert not IStrategy.ft_check_timed_out(desk, trade, order, NEXT.hour - SEC)
    now = NEXT.hour if why == "整点" else AT + 20*SEC
    if why == "撤销许可":
        desk.permit.side_effect = TimeoutError
    if why == "部分成交":
        order.filled = .01
    assert IStrategy.ft_check_timed_out(desk, trade, order, now)
    # 撤单时成交，不能把原生合成的零成交当终态。
    ex.cancel_order_with_result.return_value = dict(OPEN, status="canceled")
    ex.fetch_order.side_effect = [dict(OPEN, filled=order.filled), dict(OPEN, status="canceled", filled=".02")]
    x = desk.refresh(ex, B.key, now)
    ex.cancel_order_with_result.assert_called_once_with("7", B.pair, .07)
    ex.fetch_order.assert_called_with(B.key, B.pair, {"origClientOrderId": B.key}, count=0)
    assert x.cumulative == D(".02") and x.terminal
    Trade.session.remove()
    d = Desk(Mock(return_value=True))
    assert not d.confirm_flat(B.key, ".01", ".01") and not d.confirm_flat(B.key, 0, ".01")
    assert not d.claim(NEXT, NEXT.hour)
    assert d.confirm_flat(B.key, 0, ".02") and d.claim(NEXT, NEXT.hour) == NEXT.key


@pytest.mark.parametrize("bad", [dict(clientOrderId="wrong"), dict(id="8"), dict(filled="-.01"), dict(status="closed")])
def test_conflicting_reply_keeps_reservation(desk, bad):
    assert desk.claim(B, AT)
    ex = Mock()
    ex.fetch_order.side_effect = [OPEN, OPEN | bad]
    desk.refresh(ex, B.key, AT)
    with pytest.raises(ValueError):
        desk.refresh(ex, B.key, NEXT.hour)
    assert not desk.claim(NEXT, NEXT.hour)
    ex.cancel_order_with_result.assert_not_called()


def test_cancel_has_no_reply_then_late_fill(desk):
    assert desk.claim(B, AT)
    ex = Mock()
    ex.fetch_order.side_effect = [dict(OPEN, filled=".01"), dict(OPEN, status="closed", filled=".07")]
    ex.cancel_order_with_result.side_effect = TimeoutError
    with pytest.raises(TimeoutError):
        desk.refresh(ex, B.key, AT + SEC)
    Trade.session.remove()
    d = Desk(desk.permit)
    assert d.history[B.key].cumulative == D(".01")
    assert d.refresh(ex, B.key, NEXT.hour).cumulative == B.quantity
    ex.cancel_order_with_result.assert_called_once()
    assert not d.claim(NEXT, NEXT.hour)


def test_refusal_and_clock_do_not_create_decisions(desk):
    desk.permit.side_effect = TimeoutError
    assert not desk.claim(B, AT)
    desk.permit.side_effect = None
    late = replace(B, hour=AT + 30*SEC)
    assert not desk.claim(late, late.hour) and not desk.history


@pytest.mark.parametrize("count,miss,stop", [(1, 1, False), (29, 29, False), (30, 6, False), (30, 7, True)])
def test_review_boundary(count, miss, stop):
    from user_data.deepbid_live import Result, review

    bids = [replace(B, pair=f"C{i}/USDT:USDT") for i in range(count)]
    expected = [b.key for b in bids]
    # 同一委托多次读回只算一次。首张部分成，也属于已成。
    rows = [Result(b, AT+SEC, D(1) if i == 0 else b.margin) for i, b in enumerate(bids[miss:])]
    _, _, missed, reasons = review(rows, expected*2, {}, AT+HOUR)
    assert len(missed) == miss
    assert reasons == ({"漏成超过两成"} if stop else set())


def test_resting_order_receipt(desk, tmp_path):
    from user_data.deepbid_review import Audit

    start = int(AT.timestamp()*1000)
    ex = Mock()
    assert desk.claim(B, AT)
    ex.fetch_order.return_value = dict(OPEN, status="canceled", info=dict(
        orderId=7, clientOrderId=B.key, status="CANCELED", time=start+1000, updateTime=start+180000))
    desk.refresh(ex, B.key, AT+180*SEC)
    Trade.session.remove()
    record = Desk(desk.permit).history
    path = tmp_path/"audit"
    Audit.initialize(path, AT)
    class Feed:
        def nav(self, _):
            return 100, 100
        def prices(self, _):
            raise AssertionError("未挂出的决定不进入统计")
        def minute(self, name, begin, end):
            assert name == "AAVEUSDT" and AT < begin < end <= AT+180*SEC
            return pd.DataFrame(dict(low=99.90, volume=1.), index=pd.date_range(begin,end,freq="min",inclusive="left"))
    audit = Audit(path, AT, Feed(), None)
    assert not audit.stop_new(AT+HOUR, record)
    assert audit.report[2] == {B.key}


def received(desk, i, qty, delay=0, sent=1):
    b = replace(B, pair=f"C{i%40}/USDT:USDT", hour=AT+(i//40)*HOUR)
    assert desk.claim(b, b.hour)
    at = b.hour+65*SEC
    end = at+delay*SEC if qty else b.hour+HOUR
    status = "FILLED" if qty == b.quantity else "CANCELED"
    ex = Mock()
    info = dict(orderId=i+1, clientOrderId=b.key, status=status,
                time=round((b.hour+sent*SEC).timestamp()*1000), updateTime=round(end.timestamp()*1000))
    ex.fetch_order.return_value = dict(OPEN, symbol=b.pair, id=str(i+1), clientOrderId=b.key, info=info,
                                      status="closed" if status=="FILLED" else "canceled", filled=str(qty))
    x = desk.refresh(ex, b.key, end)
    if qty:
        x.receive(b.key, status, qty, [(i+1, at, qty)])
    assert x.confirm_flat(0, qty)
    desk.save(x)
    return x


@pytest.mark.parametrize("n,missing,stop", [(30,6,False), (30,7,True), (200,30,False)])
def test_review_receipts(desk, tmp_path, n, missing, stop):
    from user_data.deepbid_review import Audit, Result, replay
    from test_deepbid_review import Feed

    f = Feed(40)
    for i in range(n):
        qty = 0 if i%40 < (missing if n==30 else 6) else B.quantity
        x = received(desk, i, qty)
        f.events[f.names[i%40], x.bid.hour + 60*SEC] = (99.9,1,90)
    Trade.session.remove()
    history = Desk(desk.permit).history
    now = AT+24*HOUR
    path = tmp_path/"audit"
    Audit.initialize(path, AT)
    def settled(x):
        return Result(x.bid, x.first, x.bid.margin, x.first+30*SEC, D(".2"))
    a = Audit(path, AT, f, settled)
    decision = a.stop_new(now, history)
    assert (len(replay(f, history, now, {})), len(a.report[2]), decision) == (n, missing, stop)
    assert Audit(path, AT, f, settled).stop_new(now, history) is stop


@pytest.mark.parametrize("delay,sent,low,hit", [
    (3,1,99.9,True), (30,1,99.9,True), (3,62,99.9,False), (3,1,100.,False)])
def test_partial_receipt_minute(desk, delay, sent, low, hit):
    from test_deepbid_review import Feed
    from user_data.deepbid_review import replay

    x = received(desk, 0, D(".01"), delay, sent)
    f = Feed(1)
    f.events["C0USDT", AT+60*SEC] = (low,1,90)
    assert bool(replay(f, desk.history, AT+HOUR, {})) is hit
    assert x.terminal and x.cumulative == D(".01")


def test_partial_terminal_recheck(desk):
    from test_deepbid_review import Feed
    from user_data.deepbid_review import replay

    x = received(desk, 0, D(".01"), 3)
    f = Feed(1)
    f.events["C0USDT", AT+60*SEC] = (99.9,1,90)
    checked = {x.bid.key:[x.order_id,*x.resting,"100","0.01",False]}
    with pytest.raises(ValueError):
        replay(f, desk.history, AT+119*SEC, checked)
    assert replay(f, desk.history, AT+120*SEC, checked) == {x.bid.key:x.resting[1]}
    # 余单在下一分钟才撤。没有成交的末分钟不纳入。
    y = received(desk, 1, D(".01"), 60)
    f.events["C1USDT", AT+120*SEC] = (99.9,1,90)
    assert y.bid.key not in replay(f, desk.history, AT+HOUR, checked)
