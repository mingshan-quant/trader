"""同一币按发单当时的权益、步长和请求时刻核算，全部使用离线数据。"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
from freqtrade.persistence import KeyValueStore

from ops.risk.notional import quantity
from user_data.lead_callbacks import LeadCallbacks
from user_data.lead_signal import quote

PAIR = "BTC/USDT:USDT"
NOW = datetime(2027, 1, 2, 6, 10, tzinfo=UTC)


class NativeSignal:
    def get_entry_signal(self, pair, timeframe, df):
        return int(df.enter_long.iloc[-1]), int(df.enter_short.iloc[-1])


class Entry(LeadCallbacks, NativeSignal):
    pass


@pytest.fixture
def strategy(tmp_path):
    s = Entry()
    s.init_lead()
    s.config = {"user_data_dir": tmp_path, "按权益定金额": True, "max_open_trades": 20, "dry_run": True}
    s._stream = lambda: True
    s.wallets = None
    s.dp = Mock()
    s.dp.market.return_value = dict(precision=dict(amount=.001, price=.01), contractSize=1.,
        limits=dict(cost=dict(min=5., max=None), amount=dict(min=.001, max=None),
                    price=dict(min=.001, max=1e6)), info=dict(filters=[]))
    s.dp.current_whitelist.return_value = [PAIR]
    s.dp.get_analyzed_dataframe.return_value = pd.DataFrame([dict(
        date=NOW-timedelta(minutes=1), mean=100., change=-.01, sigma=.04, close=100.)]), NOW
    (tmp_path/"risk").mkdir()
    equity(s, "10000.00")
    return s


def equity(strategy, value):
    root = strategy.config["user_data_dir"] / "risk"
    (root/".guard-entry.json").write_text(json.dumps(
        dict(last=NOW.timestamp(), equity=value, blocked=False)))


def stake(strategy, price, **changes):
    params = dict(pair=PAIR, current_rate=price, current_time=NOW,
                  min_stake=1., max_stake=5000., leverage=10)
    return strategy.custom_stake_amount(**(params | changes))


@pytest.mark.parametrize("price,step", [(88000., .001), (1499.13, .001), (18.27, .01), (.003061, 1.)])
def test_native_roundtrip(strategy, price, step):
    market = strategy.dp.market(PAIR)
    market["precision"]["amount"] = step
    for value in ("10000.0", "6307.481"):
        equity(strategy, value)
        margin = stake(strategy, price)
        qty = strategy.sizing(market, price, margin/price*10)["amount"]
        assert qty == float(quantity(value, price, step, 20))
        assert margin == pytest.approx(qty*price/10)


def test_limits_and_unusable_equity(strategy):
    market = strategy.dp.market(PAIR)
    market["limits"]["amount"]["max"] = 3.1
    assert stake(strategy, 100.) == pytest.approx(31.)
    market["limits"]["cost"]["max"] = 201.09
    assert stake(strategy, 100.) == pytest.approx(20.10)
    assert stake(strategy, 100., max_stake=17.5) == pytest.approx(17.5)
    strategy.config["带单名义上限"] = {PAIR:"110.49"}
    assert stake(strategy, 100.) == pytest.approx(11.04)
    assert stake(strategy, 100., min_stake=22.) == 0
    assert stake(strategy, 100., leverage=5) == 0
    for value in (None, "-2", "nan", "0"):
        equity(strategy, value)
        assert stake(strategy, 100.) == 0
    strategy.config.pop("按权益定金额")
    assert stake(strategy, 100.) == 1


@pytest.mark.parametrize("short", [False, True])
def test_confirmed_amount_replay(strategy, short):
    if short:
        strategy.dp.get_analyzed_dataframe.return_value[0]["change"] = .01
    side, price = ("short",112.) if short else ("long",88.)
    margin = stake(strategy, price)
    raw = margin / price * 10
    assert strategy.confirm_trade_entry(PAIR, side, price, raw, "limit", NOW)
    assert not strategy.requests
    amount = strategy.quotes[PAIR]["amount"]
    order = SimpleNamespace(ft_order_side="entry", safe_amount=amount, ft_price=price, order_id="1")
    strategy.accepted(SimpleNamespace(pair=PAIR, trade_direction=side, orders=[order], entry_side="entry", id=4))
    row = json.loads((strategy.config["user_data_dir"]/"lead_orders.jsonl").read_text())
    assert row["sizing"]["equity"] == "10000.00" and row["sizing"]["n"] == 20
    assert Decimal(str(row["amount"])) == quantity(price=row["price"], step=row["step"], **row["sizing"])
    assert not strategy.confirm_trade_entry(PAIR, side, price, raw+1, "limit", NOW)


@pytest.mark.parametrize("side", [1, -1])
def test_hysteresis_and_first_quote(side):
    old = (side, 88. if side == 1 else 112.)
    assert quote(100., .04, side*.0099, old, .01) == old
    assert quote(100., .04, side*.01, old, .01)[0] == -side
    assert quote(100., .04, side*.0099, None, .01)[0] == -side


def test_reprice_clock_and_exit_priority(strategy):
    order = SimpleNamespace(safe_filled=0, order_date_utc=NOW)
    def adjust(seconds, entry=True):
        return strategy.adjust_order_price(PAIR, order, "long", 88., entry, NOW+timedelta(seconds=seconds))
    equity(strategy, "12000")
    assert adjust(200) == 88.
    frame = strategy.dp.get_analyzed_dataframe.return_value[0]
    frame["mean"] = 107.
    assert adjust(179) == 88.
    assert adjust(180) is None
    frame["change"] = .012
    assert adjust(25) is None
    assert adjust(25, False) == 88.
    strategy.requests = [NOW] * 20
    order.safe_filled = .005
    assert adjust(1) is None


def test_per_symbol_fixed_window_persists(strategy, monkeypatch):
    data = {}
    monkeypatch.setattr(KeyValueStore, "get_value", data.get)
    monkeypatch.setattr(KeyValueStore, "store_value", data.__setitem__)
    strategy.config["dry_run"] = False
    for i in range(8):
        assert strategy.pair_slot(PAIR, NOW+timedelta(seconds=70*i), consume=True)
    strategy.init_lead()
    last = NOW+timedelta(seconds=599)
    assert not strategy.pair_slot(PAIR, last)
    assert not strategy.pair_slot(PAIR, last, consume=True)
    assert strategy.pair_slot("ETH/USDT:USDT", last, consume=True)
    assert strategy.pair_slot(PAIR, NOW+timedelta(minutes=10), consume=True)


def test_reissue_reuses_prior_side(strategy):
    strategy._stream = lambda: False
    order = SimpleNamespace(order_date_utc=NOW, safe_filled=0)
    frame = strategy.dp.get_analyzed_dataframe.return_value[0]
    frame["change"], frame["mean"] = .003, 110.
    frame["enter_long"], frame["enter_short"] = 0, 1
    assert strategy.adjust_order_price(PAIR, order, "long", 88., True, NOW+timedelta(minutes=3)) is None
    assert strategy.get_entry_signal(PAIR, "1m", frame) == (1,0)
    assert strategy.decision(PAIR)[1:] == (1,96.8)
    frame["change"] = .012
    assert strategy.get_entry_signal(PAIR, "1m", frame) == (0,1)
    assert strategy.decision(PAIR)[1:] == (-1,123.2)


def test_first_window_includes_previous_orders_only_once(strategy, monkeypatch):
    data = {}
    monkeypatch.setattr(KeyValueStore, "get_value", data.get)
    monkeypatch.setattr(KeyValueStore, "store_value", data.__setitem__)
    strategy.config["dry_run"] = False
    other = "ETH/USDT:USDT"
    earlier = NOW - timedelta(seconds=1)
    orders = [dict(pair=PAIR, time=NOW.isoformat(), order_id=i) for i in range(6)]
    orders += [orders[0], dict(pair=other, time=NOW.isoformat(), order_id=6),
               dict(pair=PAIR, time=earlier.isoformat(), order_id=7)]
    path = strategy.config["user_data_dir"]/"lead_orders.jsonl"
    path.write_text("".join(json.dumps(row) + "\n" for row in orders))
    assert strategy.pair_slot(PAIR, NOW, consume=True)
    strategy.init_lead()
    assert strategy.pair_slot(PAIR, NOW, consume=True)
    assert not strategy.pair_slot(PAIR, NOW, consume=True)
    assert strategy.pair_slot(other, NOW, consume=True)


def test_requests_record_only_live_writes(strategy, monkeypatch, tmp_path):
    from user_data.strategies.LeadLimit import LeadLimit
    data = {}
    monkeypatch.setattr(KeyValueStore, "get_value", data.get)
    monkeypatch.setattr(KeyValueStore, "store_value", data.__setitem__)
    path = tmp_path / "lead_requests.jsonl"
    assert LeadLimit._entry_slot(strategy, PAIR)
    assert not path.exists()
    strategy.init_lead()
    strategy.config.update(dry_run=False, runmode="live")
    assert strategy.request_slot(datetime.now(UTC)) and not path.exists()
    start = datetime.now(UTC)
    assert LeadLimit._entry_slot(strategy, PAIR)
    for method in ("GET", "DELETE", "PUT", "POST"):
        LeadLimit._count_request(strategy, SimpleNamespace(method=method, url="/algoOrder?orderId=999"))
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    assert [row["count_10s"] for row in rows] == [1, 2, 3, 4]
    assert rows[0].pop("entry_pair") == PAIR
    assert all(set(row) == {"time", "count_10s"} for row in rows)
    assert all(start <= datetime.fromisoformat(row["time"]) <= datetime.now(UTC) for row in rows)


def test_requests_resume_after_rotation(strategy, tmp_path):
    strategy.config.update(dry_run=False, runmode="live")
    path = tmp_path / "lead_requests.jsonl"
    at = datetime(2027, 1, 3, tzinfo=UTC)
    for _ in range(14):
        strategy.request_slot(at-timedelta(seconds=1), consume=True)
    path.rename(tmp_path/"lead_requests.2027-01-02.jsonl")
    for _ in range(2):
        strategy.request_slot(at, consume=True)
    strategy.init_lead()
    assert not strategy.request_slot(at+timedelta(seconds=8))
    strategy.request_slot(at+timedelta(seconds=8), consume=True)
    assert json.loads(path.read_text().splitlines()[-1])["count_10s"] == 17
    assert strategy.request_slot(at+timedelta(seconds=9))
    assert len(strategy.requests) == 3


def test_requests_log_failure_does_not_block_exits(strategy, tmp_path, caplog):
    strategy.config.update(dry_run=False, runmode="live")
    (tmp_path / "lead_requests.jsonl").mkdir()
    for _ in range(20):
        strategy.request_slot(NOW, consume=True)
    assert len(strategy.requests) == 20 and "请求记录" in caplog.text


@pytest.mark.parametrize("side,price,mean,change", [("long",88.,107.,-.01),("short",112.,93.,.01)])
def test_unchanged_order_needs_no_fresh_quote(strategy, side, price, mean, change):
    strategy.wallets = Mock()
    strategy.dp.get_analyzed_dataframe.return_value[0].loc[0, ["mean","change"]] = [mean, change]
    bid = 91.99 if side == "long" else 108.
    strategy.dp.orderbook.return_value = {"bids": [[bid, 1.]], "asks": [[bid+.01, 1.]]}
    order = SimpleNamespace(safe_filled=0, order_date_utc=NOW)
    assert strategy.adjust_order_price(PAIR, order, side, price, True, NOW+timedelta(seconds=45)) == price
    strategy.dp.orderbook.assert_not_called()
    order.safe_filled = .01
    assert strategy.adjust_order_price(PAIR, order, side, price, True, NOW+timedelta(seconds=45)) is None
