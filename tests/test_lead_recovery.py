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


@pytest.mark.parametrize("index", range(4))
def test_entry_result(protected, monkeypatch, index):
    bot, _, _, _ = protected
    bot.strategy.bot_loop_start(datetime.now(UTC))
    submit = bot.exchange.create_order.__func__
    cause = (ccxt.OrderNotFillable('{"code":-5022}'), ccxt.InsufficientFunds('{"code":-2019}'),
             ccxt.InvalidOrder('{"code":-4164}'), ccxt.InvalidOrder("entry permission expired"))[index]

    def reply(*args, **kw):
        raise InvalidOrderException() from cause

    with monkeypatch.context() as m:
        m.setattr(submit, "native", reply)
        bot.process()
    assert not K.get_value(KEY)
    bot.process()
    assert len(Trade.get_open_trades()) == 1


def test_entry_readback(protected, monkeypatch):
    from time import time_ns
    bot, frame, _, _ = protected
    ex = bot.exchange
    bot.strategy.bot_loop_start(datetime.now(UTC))
    submit = ex.create_order.__func__
    client, looked, listed = [], [], []
    stamp = time_ns()
    monkeypatch.setattr("time.time_ns", lambda: stamp)
    monkeypatch.setattr("time.sleep", lambda _: None)

    def send(exchange, **kw):
        client.append(exchange._params["newClientOrderId"])
        raise TemporaryError() from ccxt.RequestTimeout()

    def read(oid, pair, params, **kw):
        looked.append((pair, params["origClientOrderId"]))
        raise InvalidOrderException() from ccxt.OrderNotFound()

    def active(pair):
        listed.append(pair)
        return []

    monkeypatch.setattr(ex._api, "fetch_open_orders", active)
    monkeypatch.setattr(ex, "fetch_order", read)
    monkeypatch.setattr(submit, "native", send)
    bot.process()
    Trade.session.remove()
    bot.process()
    assert K.get_value(KEY) and not listed
    assert len(client) == 1 and looked and set(looked) == {(PAIR, client[0])}
    stamp += (ex._api.options["recvWindow"] + 1001) * 1_000_000
    frame["enter_long"] = 0
    with monkeypatch.context() as m:
        m.setattr(ex._api, "fetch_open_orders", lambda _: (_ for _ in ()).throw(ccxt.RequestTimeout()))
        bot.process()
        assert K.get_value(KEY)
    bot.process()
    assert listed == [PAIR] and not K.get_value(KEY)
    assert len(client) == 1


def test_entry_open_readback(protected, monkeypatch):
    bot, frame, price, _ = protected
    ex = bot.exchange
    bot.strategy.bot_loop_start(datetime.now(UTC))
    submit = ex.create_order.__func__
    native, sent = submit.native, []

    def send(exchange, **kw):
        row = native(exchange, **kw)
        sent.append(dict(row, clientOrderId=exchange._params["newClientOrderId"]))
        raise TemporaryError()

    native_read, queries = ex.fetch_order, []

    def read(oid, pair, params=None, **kw):
        if not (params or {}).get("origClientOrderId"):
            return native_read(oid, pair, params, **kw)
        assert params["origClientOrderId"] == row["clientOrderId"]
        if not ready:
            raise InvalidOrderException() from ccxt.OrderNotFound()
        return dict(row, status="closed", filled=row["amount"], remaining=0., average=88., cost=row["amount"]*88.)

    with monkeypatch.context() as m:
        m.setattr(submit, "native", send)
        bot.process()
    row, = sent
    frame["enter_long"] = 0
    price[0] = 89.
    ready = False
    with monkeypatch.context() as m:
        m.setattr(ex, "fetch_order", read)
        def active(pair):
            queries.append(pair)
            return [{"clientOrderId": row["clientOrderId"], "id": row["id"]}]

        m.setattr(ex._api, "fetch_open_orders", active)
        bot.process()
        import time
        stamp = time.time_ns() + 120_000_000_000
        m.setattr(time, "time_ns", lambda: stamp)
        bot.process()
        assert queries == [PAIR] and K.get_value(KEY)
        m.setattr(ex._api, "fetch_open_orders", lambda _: [])
        bot.process()
        assert K.get_value(KEY)
        ready = True
        bot.process()
    t, = Trade.get_open_trades()
    stop, = t.open_sl_orders
    assert not K.get_value(KEY) and t.amount == stop.safe_remaining == row["amount"]
