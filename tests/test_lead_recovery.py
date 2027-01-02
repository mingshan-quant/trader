"""合成行情、临时交易库，逐笔核对入场和撤回。"""
import json
from datetime import UTC, datetime

import ccxt
import pytest
from freqtrade.exceptions import InvalidOrderException, TemporaryError
from freqtrade.persistence import KeyValueStore as K, Trade
from test_lead_limit import PAIR, protected as native_bot

protected = native_bot


KEY = f"pending.entry.{PAIR}"


def test_entry_receipt_after_restart(protected, monkeypatch):
    bot, frame, _, _ = protected
    ex = bot.exchange
    assert ex._config["dry_run"]
    bot.strategy.bot_loop_start(datetime.now(UTC))
    submit = ex.create_order.__func__
    native, sends, reads, result = submit.native, [], [], {}

    def send(exchange, **kw):
        client = exchange._params["newClientOrderId"]
        sends.append((client, K.get_value(KEY)))
        row = native(exchange, **kw)
        result.update(row, clientOrderId=client, status="expired")
        raise TemporaryError("offline") from ccxt.RequestTimeout()

    def read(order_id, pair, params=None, **kw):
        reads.append((pair, (params or {}).get("origClientOrderId")))
        if not ready:
            raise TemporaryError("offline")
        return dict(result)

    ready = False
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr(submit, "native", send)
    monkeypatch.setattr(ex, "fetch_order", read)
    bot.process()
    Trade.session.remove()
    bot.strategy.quotes.clear()
    reads.clear()
    bot.process()
    assert len(sends) == 1
    client, raw = sends[0]
    saved = json.loads(raw)
    assert saved["client"] == client and saved["pair"] == PAIR and saved["side"] == "buy"
    assert saved["price"] == result["price"] and saved["amount"] == result["amount"]
    assert saved["decision"] == frame.date.iloc[-1].isoformat()
    assert reads and all(row == (PAIR, client) for row in reads)
    assert K.get_value(KEY)
    ready = True
    frame["enter_long"] = 0
    bot.process()
    assert not K.get_value(KEY) and not Trade.get_open_trades() and len(sends) == 1


@pytest.mark.parametrize("reply", ["open", "empty", "unknown", "native"])
def test_entry_receipt_on_cancel(protected, monkeypatch, reply):
    bot, frame, _, _ = protected
    bot.process()
    trade, = Trade.get_open_trades()
    entry, = trade.open_orders
    ex = bot.exchange
    row = ex._dry_run_open_orders[entry.order_id]
    frame["enter_long"] = 0
    def missing(*args, **kw):
        raise InvalidOrderException("offline")

    with monkeypatch.context() as m:
        m.setattr(ex, "fetch_order", missing)
        if reply == "native":
            m.setattr(ex, "cancel_order", missing)
        else:
            m.setattr(ex, "cancel_order_with_result", lambda *_: {} if reply == "empty" else dict(row, status=reply))
        bot.handle_replace_order(dict(row), entry, trade, None, True, "timeout")
    Trade.commit()
    Trade.session.remove()
    trade, = Trade.get_open_trades()
    assert [o.order_id for o in trade.open_orders] == [row["id"]]
    assert K.get_value(KEY)
    client = json.loads(K.get_value(KEY))["client"]
    requested = []

    def read(oid, pair, params=None, **kw):
        requested.append((params or {}).get("origClientOrderId"))
        return dict(row, status="canceled", clientOrderId=client)

    monkeypatch.setattr(ex, "fetch_order", read)
    bot.process()
    assert client and client in requested
    assert not Trade.get_open_trades() and not K.get_value(KEY)


def test_entry_receipt_quantity(protected, monkeypatch):
    bot, _, _, _ = protected
    bot.process()
    trade, = Trade.get_open_trades()
    entry, = trade.open_orders
    row = bot.exchange._dry_run_open_orders[entry.order_id]
    receipt = dict(row, status="canceled", filled=.01, remaining=entry.safe_amount - .01,
                   average=88., cost=.88)
    monkeypatch.setattr(bot.exchange, "cancel_order_with_result", lambda *_: receipt)
    bot.handle_cancel_order(dict(row), entry, trade, "timeout")
    assert trade.is_open and trade.amount == .01 and not entry.ft_is_open
    stop, = trade.open_sl_orders
    assert stop.safe_remaining == trade.amount and stop.stop_price > trade.liquidation_price

@pytest.mark.parametrize("status,quantity", [("open", 0.), ("closed", None), ("canceled", .01)])
def test_restored_entry_amount(protected, monkeypatch, status, quantity):
    bot, frame, price, _ = protected
    ex = bot.exchange
    bot.strategy.bot_loop_start(datetime.now(UTC))
    submit = ex.create_order.__func__
    send, sent = submit.native, []

    def missing(exchange, **kw):
        row = send(exchange, **kw)
        sent.append(dict(row, clientOrderId=exchange._params["newClientOrderId"]))
        raise TemporaryError("pending")

    with monkeypatch.context() as m:
        m.setattr(submit, "native", missing)
        bot.process()
    Trade.session.remove()
    assert not Trade.get_open_trades() and K.get_value(KEY)
    row, = sent
    frame["enter_long"] = 0
    qty = row["amount"] if quantity is None else quantity
    row.update(status=status, filled=qty, remaining=row["amount"]-qty, average=88., cost=qty*88.)
    native = ex.fetch_order
    def fetch(oid, pair, params=None, **kw):
        if (params or {}).get("origClientOrderId") == row["clientOrderId"]:
            return dict(row)
        return native(oid, pair, params, **kw)

    monkeypatch.setattr(ex, "fetch_order", fetch)
    price[0] = 89.
    bot.process()
    t, = Trade.get_open_trades()
    assert t.amount == qty
    assert [o.order_id for o in t.orders if o.ft_order_side == t.entry_side] == [row["id"]]
    if qty:
        stop, = t.open_sl_orders
        assert stop.safe_remaining == qty
        assert not K.get_value(KEY)
    else:
        assert t.open_orders[0].order_id == row["id"]
