"""#497 只用合成分钟线。检验原价、可执行报价、原生回测撮合分列核对。"""
import json
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from freqtrade.enums import RunMode
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.optimize.backtesting import Backtesting, HIGH_IDX, LOW_IDX
from freqtrade.persistence import Trade

from test_beat import lane as lane, step as guard_step
from ops.risk import beat, halt
from user_data.native_bid_bot import nav_pairs
from user_data import DeepBid
from user_data.strategies.BouncePair import BouncePair
from user_data.strategies.NativeBid import HOUR, NativeBid, Review, Terms, quote


class Candidate(NativeBid, BouncePair):
    pass


AT = pd.Timestamp("2040-03-02", tz="UTC")
PAIR = "A00/USDT:USDT"
MIN = pd.Timedelta(minutes=1)
PRIOR = pd.Series(100. + .13 * (np.arange(120) % 2),
                  index=pd.date_range(AT - 2 * HOUR, periods=120, freq="min"))
BID = quote(PRIOR, AT, ".01")


@pytest.fixture
def strategy():
    c = json.loads(Path("user_data/config-production.public.json").read_bytes())
    c.pop("独立决定库", None)  # 模拟用例在临时目录自建或指定决定库。
    c.update(runmode=RunMode.BACKTEST, dry_run=True, custom_price_max_distance_ratio=1,
             stoploss=c["按标签止损"]["DeepBid"])
    c["order_types"]["entry"] = "limit"
    c["order_time_in_force"]["entry"] = "PO"
    c["unfilledtimeout"]["entry"] = 60
    c["撤下"]["DeepBid"] = dict(成交日=8, 日均基点=200, 漏成基点=2000, 日亏基点=100, 漏成起算=30)
    s = Candidate(c)
    assert s.prepare(PAIR, PRIOR, AT, ".01") == BID
    s.review = Review(AT, 0, 0, 0, 0, 0, False)
    return s


def test_signal(strategy):
    s = strategy
    with pytest.raises(ValueError):
        Candidate(dict(s.config, runmode=RunMode.LIVE))
    assert quote(PRIOR.iloc[:-1], AT, ".01") is None
    assert quote(PRIOR, AT + MIN, ".01") is None
    assert quote(pd.concat([PRIOR, pd.Series([1.], index=[AT])]), AT, ".01") == BID
    bars = s.advise_entry(pd.DataFrame({"date": [AT-2*HOUR, AT-HOUR]}), {"pair":PAIR})
    assert list(bars.enter_long) == [0, 1] and bars.enter_tag.iloc[-1] == "DeepBid"
    assert s.custom_entry_price(PAIR, None, AT, 100., "DeepBid", "long") == 93.50
    assert s.custom_entry_price(PAIR, None, AT + HOUR, 100., "DeepBid", "long") is None
    assert FreqtradeBot.get_valid_price(s, 93.50, 100.) == 93.50
    assert BID.limit == Decimal("93.50") and BID.stop == Decimal("70.13")
    assert BID.theoretical == Decimal(str(DeepBid.orders(PRIOR).loc[AT]))
    t = Trade(pair=PAIR, open_rate=93.50, fee_open=.0002, fee_close=.0005, amount=.07,
              leverage=1., is_short=False, price_precision=.01, precision_mode_price=4)
    t.adjust_stop_loss(t.open_rate, s.stoploss, initial=True)
    assert Decimal(str(t.stop_loss)) == BID.stop


@pytest.mark.parametrize("low,volume,raw,rounded,inside", [
    (93.30, 1, 0, 0, True), (93.41, 1, 0, None, True),
    (93.50, 1, None, None, True), (93.30, 0, None, None, True),
    (93.51, 1, None, None, False)])
def test_distinct_fill_models(low, volume, raw, rounded, inside):
    def hit(price):
        return DeepBid.first_fill(np.array([low]), np.array([volume]), price)
    candle = [0.] * 12
    candle[LOW_IDX], candle[HIGH_IDX] = low, 105.
    assert hit(BID.theoretical) == raw
    assert hit(BID.limit) == rounded
    assert Backtesting._get_order_filled(None, float(BID.limit), tuple(candle)) is inside


RULES = Terms(Decimal(".01"), Decimal(".07"), Decimal("105"), Decimal(".02"), 1)


def budget(s, balances, *, pairs=(PAIR,), booked=None, pending=None, finished=None, at=AT, checked=True):
    return s.load_budget(at, *balances, dict.fromkeys(pairs, RULES), booked=booked or {},
                         pending=pending or {}, finished=finished or set(), checked=checked)


def test_confirm(strategy):
    s = strategy
    assert budget(s, (10, 3))
    def accept(rate):
        return s.confirm_trade_entry(PAIR, "limit", .07, rate, "PO", AT, "DeepBid", "long")
    assert not accept(98)
    saved, s.review = s.review, None
    assert not accept(93.50)
    s.review = saved
    assert accept(93.50) and not accept(93.50)


@pytest.mark.parametrize("expected,missed,want", [(29,7,True), (30,6,True), (30,7,False), (35,7,True)])
def test_review(strategy, expected, missed, want):
    s = strategy
    s.review = Review(AT, 8, 1600, expected, missed, -100, False)
    assert s._trial("DeepBid", PAIR, AT) is want
    for change in (dict(stopped=True), dict(day_bp=-101), dict(at=AT-MIN), dict(sum_bp=1599)):
        s.review = Review(AT, 8, 1600, expected, missed, -100, False)._replace(**change)
        assert not s._trial("DeepBid", PAIR, AT)


def test_expiry(strategy):
    s = strategy
    t = SimpleNamespace(pair=PAIR, entry_side="buy", exit_side="sell", enter_tag="DeepBid")
    o = SimpleNamespace(order_date_utc=AT + 7 * pd.Timedelta(seconds=1), ft_order_side="buy",
                        filled=0, status="open")
    s.review = None
    s.bids.clear()
    assert not s.ft_check_timed_out(t, o, AT + 59 * MIN)
    assert s.ft_check_timed_out(t, o, AT + HOUR)
    for attr in ("halted", "gap"):
        setattr(s, attr, True)
        assert s.ft_check_timed_out(t, o, AT + MIN)
        setattr(s, attr, False)
    o.filled = .01
    assert s.ft_check_timed_out(t, o, AT + MIN)
    t.date_entry_fill_utc = AT + 59 * MIN
    s.dp = SimpleNamespace(get_analyzed_dataframe=lambda *a: (None,None))
    assert s.custom_exit(PAIR, t, AT + 298*MIN) is None
    assert s.custom_exit(PAIR, t, AT + 299*MIN) == "elapsed"
    t.enter_tag = "RangeShort"
    assert s.custom_exit(PAIR, t, AT + 299*MIN) is None
    assert s.custom_exit(PAIR, t, AT + 73*HOUR) == "range_timeout"


def test_prepare_and_config(strategy):
    s = strategy
    assert s.prepare(PAIR, PRIOR.iloc[:-1], AT, ".01") is None
    assert not s.bids
    with pytest.raises(ValueError):
        Candidate(dict(s.config, stoploss=-.05))
    with pytest.raises(ValueError):
        Candidate(dict(s.config, unfilledtimeout={"entry": 5, "unit": "minutes"}))


def test_offline_entry(strategy, monkeypatch):
    from unittest.mock import Mock
    from freqtrade.enums import TradingMode
    from freqtrade.wallets import Wallets

    class Captured(Exception):
        pass

    s = strategy
    market = dict(active=True, contractSize=1, precision=dict(amount=.01),
                  limits=dict(cost=dict(min=5.), amount=dict(min=.01)))
    s.dp = SimpleNamespace(current_whitelist=lambda: [PAIR], market=lambda pair: market)
    s.mark_open = {PAIR: pd.Series([100.], index=[AT])}
    bot = object.__new__(FreqtradeBot)
    bot.strategy, bot.config = s, s.config
    bot.trading_mode = TradingMode.FUTURES
    bot.wallets = Mock()
    bot.wallets.validate_stake_amount = Wallets.validate_stake_amount.__get__(bot.wallets)
    bot.wallets.get_available_stake_amount.return_value = 1000.
    bot.exchange = Mock()
    bot.exchange.get_min_pair_stake_amount.return_value = 6.545
    bot.exchange.get_max_pair_stake_amount.return_value = 1000.
    bot.exchange.get_max_leverage.return_value = 1.
    bot.exchange.create_order.side_effect = Captured
    monkeypatch.setattr("freqtrade.freqtradebot.datetime", SimpleNamespace(now=lambda _: AT))

    def submit():
        return bot.execute_entry(PAIR, s.config["stake_amount"], price=100., enter_tag="DeepBid", leverage_=1.)

    assert not submit() and not bot.exchange.create_order.called
    assert budget(s, (10, 3))
    # 6.545 / 93.5 在原生截断后只剩 .06，不能把近似相等当实际发出 .07。
    assert not submit() and not bot.exchange.create_order.called
    bot.exchange.get_min_pair_stake_amount.return_value = 93.5 * .07
    with pytest.raises(Captured):
        submit()
    request = bot.exchange.create_order.call_args.kwargs
    assert (request["side"], request["ordertype"], request["time_in_force"]) == ("buy", "limit", "PO")
    assert request["rate"] == 93.5 and request["amount"] == pytest.approx(.07)
    assert not submit() and bot.exchange.create_order.call_count == 1


def test_partial_receipts(strategy):
    trade = SimpleNamespace(enter_tag="DeepBid", is_short=False, pair=PAIR)
    order = SimpleNamespace(order_id="3", ft_order_side="buy", order_type="limit", price=93.50,
                            filled=.01, amount=.07)
    reply = dict(id="3", symbol=PAIR, side="buy", type="limit", price=93.50,
                 amount=.07, filled=.01, remaining=.06, status="open")

    def step(sent, **changes):
        return strategy.partial_receipt(trade, order, reply | changes, attempted=sent)

    assert step(False) == "withdraw"
    assert step(True) == step(None) == "query"
    assert step(True, status="canceled") == "settle"
    assert step(True, status="closed", filled=.07, remaining=0) == "settle"
    for changes in (dict(id="4"), dict(symbol="B/USDT:USDT"), dict(side="sell"), dict(type="market"),
                    dict(remaining=.05), dict(price=93.), dict(filled=0, remaining=.07), dict(status="closed")):
        assert step(False, **changes) == "query"


def test_resume_partial(strategy):
    store = {}
    trade = SimpleNamespace(enter_tag="DeepBid", is_short=False, pair=PAIR, open_date_utc=AT,
                            date_entry_fill_utc=AT + 11*MIN, amount=.06, get_custom_data=store.get,
                            set_custom_data=store.__setitem__)
    order = SimpleNamespace(order_id="3", ft_order_side="buy", order_type="limit", price=93.50,
                            filled=.04, amount=.07, order_date_utc=AT)
    ack = dict(id="3", symbol=PAIR, side="buy", type="limit", price=93.50,
               amount=.07, filled=.04, remaining=.03, status="open")
    first = dict(id=1, order="3", symbol=PAIR, side="buy", amount=.04, timestamp=int((AT+10*MIN).timestamp()*1000))
    assert strategy.remember_first(trade, order, [first])
    assert strategy.partial_intent(trade, order, ack) == "withdraw"
    restarted = Candidate(strategy.config)
    assert restarted.partial_intent(trade, order, ack) == "query"
    last = dict(first, id=2, amount=.02, timestamp=first["timestamp"] + 60000)
    order.filled = .06
    assert not restarted.remember_first(trade, order, [first, first])
    assert restarted.remember_first(trade, order, [last, first])
    assert restarted.partial_intent(trade, order, dict(ack, filled=.06, remaining=.01, status="canceled")) == "settle"
    assert restarted.range_exit(trade, AT+249*MIN, None) is None
    assert restarted.range_exit(trade, AT+250*MIN, None) == "elapsed"


def test_unknown_remainder(strategy):
    trade = SimpleNamespace(enter_tag="DeepBid", is_short=False, pair=PAIR, get_custom_data=lambda key: None,
                            set_custom_data=lambda key, value: None)
    order = SimpleNamespace(order_id="3", ft_order_side="buy", order_type="limit", price=93.50,
                            filled=.04, amount=.07)
    ack = dict(id="3", symbol=PAIR, side="buy", type="limit", price=93.50,
               amount=.07, filled=.04, remaining=.03, status="open")
    assert strategy.partial_intent(trade, order, ack) == "query"


def test_bind_offline_only(strategy, monkeypatch):
    from user_data.native_bid_bot import BidExecution, OfflineBid

    bot = object.__new__(FreqtradeBot)
    bot.strategy = OfflineBid(strategy.config)
    bot.config = dict(strategy.config, runmode=RunMode.LIVE)
    native = bot.handle_cancel_enter
    with pytest.raises(ValueError):
        BidExecution(bot)
    assert bot.handle_cancel_enter == native
    bot.config = strategy.config
    adapter = BidExecution(bot)
    assert bot.handle_cancel_enter == adapter.partial
    assert type(bot).handle_cancel_enter is native.__func__
    with pytest.raises(ValueError):
        BidExecution(bot)

    bot.strategy.review = strategy.review
    order = SimpleNamespace(ft_order_side="buy", safe_filled=.01)
    trade = SimpleNamespace(pair="B/USDT:USDT", entry_side="buy", open_orders=[order])
    monkeypatch.setattr(Trade, "get_open_trades", lambda: [trade])
    assert not bot.strategy._trial("DeepBid", PAIR, AT)
    trade.open_orders.clear()
    assert bot.strategy._trial("DeepBid", PAIR, AT)
    assert not bot.strategy._trial("DeepBid", trade.pair, AT)


def test_unanswered_cancel(strategy, monkeypatch):
    from unittest.mock import Mock
    from user_data.native_bid_bot import BidExecution

    store = {}
    trade = SimpleNamespace(enter_tag="DeepBid", is_short=False, pair=PAIR, amount=0,
                            get_custom_data=store.get, set_custom_data=store.__setitem__)
    order = SimpleNamespace(order_id="3", ft_order_side="buy", order_type="limit", price=93.50,
                            filled=.01, amount=.07, order_date_utc=AT)
    ack = dict(id="3", symbol=PAIR, side="buy", type="limit", price=93.50,
               amount=.07, filled=.01, remaining=.06, status="open")
    exchange = Mock()
    exchange.fetch_order.side_effect = [ack, TimeoutError(), ack, ack]
    exchange.cancel_order_with_result.side_effect = TimeoutError
    exchange.fetch_positions.return_value = [dict(symbol=PAIR, side="long", contractSize=1, contracts=.01)]
    monkeypatch.setattr(Trade, "commit", lambda: None)
    for i in range(2):
        bot = object.__new__(FreqtradeBot)
        bot.config = strategy.config
        bot.strategy = Candidate(strategy.config)
        bot.strategy.review = strategy.review
        bot.exchange = exchange
        BidExecution(bot)
        assert not bot.handle_cancel_enter(trade, ack, order, "timeout")
        assert bot.strategy.review is None and trade.amount == .01
    assert exchange.cancel_order_with_result.call_count == 1


def test_offline_resolver(strategy, tmp_path):
    from freqtrade.resolvers import StrategyResolver

    config = dict(strategy.config, strategy="OfflineBid", user_data_dir=tmp_path,
                  strategy_path=str(Path("user_data").resolve()), candle_type_def="futures")
    active = StrategyResolver.load_strategy(config)
    assert isinstance(active, NativeBid)
    market = {"precision": {"price": .01}}
    minute = PRIOR.rename("close").rename_axis("date").reset_index()
    marks = pd.DataFrame({"date": [AT], "open": [100.]})
    active.dp = SimpleNamespace(market=lambda pair: market,
                                get_pair_dataframe=lambda pair, tf, kind=None: marks if kind else minute)
    candles = pd.DataFrame({"date": [AT-HOUR], "close": [PRIOR.iloc[-1]], "volume": [1.]})
    signal = active.analyze_ticker(candles, {"pair": PAIR}).iloc[-1]
    assert active.bids[PAIR] == BID and signal.enter_tag == "DeepBid"
    minute = minute.iloc[:-1]
    assert not active.analyze_ticker(candles, {"pair": PAIR}).iloc[-1].enter_long
    assert PAIR not in active.bids


@pytest.mark.parametrize("price,tick,expected", [
    ("101.25", "0.05", "75.95"),
    ("100.25", "0.25", "75.25"),
    ("100.10", "0.1", "75.1"),
    ("100.04", "0.01", "75.03"),
])
def test_native_exchange_ticks(strategy, price, tick, expected):
    # 恒价预热，委托价和止损价分别按交易所价档手算，再复读原生止损。
    close = pd.Series(float(price), index=PRIOR.index)
    bid = strategy.prepare(PAIR, close, AT, tick)
    rate = strategy.custom_entry_price(PAIR, None, AT, 105., "DeepBid", "long")
    assert Decimal(str(rate)) == bid.limit == Decimal(price)
    trade = Trade(pair=PAIR, open_rate=rate, amount=.07, leverage=1., is_short=False, fee_open=.0002, fee_close=.0005,
                  price_precision=float(tick), precision_mode_price=4)
    trade.adjust_stop_loss(rate, strategy.stoploss, initial=True)
    assert Decimal(str(trade.stop_loss)) == bid.stop == Decimal(expected)
    assert strategy.config["order_types"]["stoploss_price_type"] == "mark"


def test_confirm_requires_account_snapshot(strategy):
    assert not strategy.confirm_trade_entry(PAIR, "limit", .07, 93.5, "PO", AT, "DeepBid", "long")


def test_separate_accounts(strategy):
    s = strategy
    cost = RULES.cost(BID.limit, .07)
    assert cost.principal == Fraction("6.545")
    assert cost.loss == Fraction("6.545") * Fraction(".2522") + Fraction(".735")
    assert RULES.cost(BID.limit, .075).principal == Fraction("7.0125")

    def accept(amount=.07):
        return s.confirm_trade_entry(PAIR, "limit", amount, 93.5, "PO", AT, "DeepBid", "long")

    invalid = {("X", AT): cost._replace(loss=float("nan"))}
    assert not budget(s, (100, 100), booked=invalid) and not accept()
    assert budget(s, (100, cost.loss)) and not accept()
    assert budget(s, (cost.principal, 100)) and not accept(.075)
    assert not accept(.08)
    assert budget(s, (100, 100), at=AT-MIN) and not accept()
    assert not budget(s, (100, 100), checked=False) and not accept()
    assert budget(s, (cost.principal, 3)) and accept()


def test_budget_forty(strategy):
    s = strategy
    pairs = [f"A{n:02}/USDT:USDT" for n in range(40)]
    s.bids = dict.fromkeys(pairs, BID)
    cost = RULES.cost(BID.limit, .07)
    first, second = (pairs[0], AT), (pairs[1], AT)
    booked, pending = {first:cost}, {second:cost}

    def accept(pair):
        return s.confirm_trade_entry(pair, "limit", .07, 93.50, "PO", AT, "DeepBid", "long")

    # 已挂一份扣过本金，另一份在途尚未扣。压力两笔都算。
    assert budget(s, (39*cost.principal, 40*cost.loss), pairs=pairs, booked=booked, pending=pending)
    assert [p for p in pairs if accept(p)] == pairs[2:39]
    assert len(s.reserved) == 39 and s.budget[2] == cost.loss
    assert not budget(s, (1000, 1000), pairs=pairs) and not accept(pairs[-1])
    assert not budget(s, (1000, 1000), pairs=pairs, booked=s.reserved, pending=pending)
    # 原号全部确认已挂，重读两次不能重扣，恰好还可挂最后一笔。
    active = s.reserved.copy()
    for _ in range(2):
        assert budget(s, (cost.principal, 41*cost.loss), pairs=pairs, booked=active)
        assert s.budget[1:3] == (cost.principal, 2*cost.loss)
    assert accept(pairs[-1]) and not accept(pairs[-1])
    assert len(s.reserved) == 40 and s.budget[1] == 0
    closed = set(s.reserved)
    assert budget(s, (1000, 1000), pairs=pairs, finished=closed)
    assert not any(accept(p) for p in pairs)
    restarted = Candidate(s.config)
    restarted.review, restarted.bids = s.review, s.bids
    s = restarted
    assert budget(s, (1000, 1000), pairs=pairs, finished=closed)
    assert not any(accept(p) for p in pairs)


def test_unanswered_entry_restart(strategy, tmp_path):
    from user_data.native_bid_bot import OfflineBid
    from unittest.mock import patch

    def restart():
        s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
        bot = object.__new__(FreqtradeBot)
        bot.config, bot.strategy = s.config, s
        bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
        s.ft_bot_start()
        s.review, s.bids = strategy.review, strategy.bids.copy()
        return s

    def send():
        with patch.object(Trade, "get_open_trades", return_value=[]):
            return s.confirm_trade_entry(PAIR, "limit", .07, 93.50, "PO", AT, "DeepBid", "long")

    key = (PAIR, AT)
    s = restart()
    assert budget(s, (10, 3)) and send()
    cost = s.reserved[key]
    s = restart()
    assert s.reserved == {key:cost}
    assert not budget(s, (10, 3)) and not send()
    assert budget(s, (10, 3), pending={key:cost}) and not send()
    assert s.budget[1:3] == (10-cost.principal, 3-cost.loss)
    assert not budget(s, (10, 3), finished={key}, checked=False)
    s = restart()
    assert s.reserved == {key:cost}
    assert budget(s, (10, 3), finished={key}) and not send()
    s = restart()
    assert not s.reserved and budget(s, (10, 3)) and not send()
    assert s.budget[1:3] == (10, 3)
    # 迟到的旧挂单不能把终态占用加回来。
    assert not budget(s, (10, 3), booked={key:cost})
    import sqlite3
    from contextlib import closing
    other = "A01/USDT:USDT"
    s.bids[other] = BID
    assert budget(s, (10, 3), pairs=[other])
    with closing(sqlite3.connect(s.journal)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        with patch.object(Trade, "get_open_trades", return_value=[]):
            assert not s.confirm_trade_entry(other, "limit", .07, 93.50, "PO", AT, "DeepBid", "long")
        assert s.budget is None
        assert s.range_exit(SimpleNamespace(enter_tag="DeepBid", date_entry_fill_utc=AT,
                                           amount=.07), AT + 4*HOUR, None) == "elapsed"


@pytest.mark.parametrize("fault", ["", "review", "budget", "late", "stop", "low", "missing", "unknown", "failed"])
def test_read_each_candidate(strategy, tmp_path, monkeypatch, fault):
    from user_data.native_bid_bot import OfflineBid

    s = OfflineBid(dict(strategy.config, runmode=RunMode.DRY_RUN))
    s.journal = tmp_path / "sim.sqlite"
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(s.journal)) as db:
        db.execute("CREATE TABLE intent (pair TEXT, hour INTEGER, principal TEXT, loss TEXT, PRIMARY KEY(pair,hour))")
    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
    pairs = [f"A{i:02}/USDT:USDT" for i in range(40)]
    s.bids = dict.fromkeys(pairs, BID)
    s.review = strategy.review
    assert budget(s, (1000, 200), pairs=pairs)
    tick = pd.Timedelta(milliseconds=1)
    known = {}
    cost = RULES.cost(BID.limit, .07)

    def observe(pair):
        if fault == "failed":
            raise TimeoutError
        at = AT + tick * pairs.index(pair)
        review = dict(checked=True, tag="DeepBid", at=AT-tick if fault == "review" else at,
                      days=0, sum_bp=0, expected=0, miss=0, day_bp=0, latched=fault == "stop")
        snap = dict(at=AT-tick if fault == "budget" else at, available=1000-len(known)*cost.principal,
                    room=cost.loss if fault == "low" else 200, terms={pair: RULES},
                    booked={} if fault == "missing" else known.copy(), pending={}, finished=set(),
                    checked=fault != "unknown")
        if fault == "late":
            review["at"] = snap["at"] = at + tick
        return review, snap

    s.entry_evidence = observe
    for i, pair in enumerate(pairs):
        ok = s.confirm_trade_entry(pair, "limit", .07, 93.50, "PO", AT+i*tick, "DeepBid", "long")
        assert ok == (not fault or (fault == "missing" and i == 0))
        if not ok:
            break
        known[pair, AT] = cost
    assert s.reserved == known


@pytest.mark.parametrize("case", ["初核拒绝", "送前拒绝", "异单", "可能已送", "重启", "写失败"])
def test_local_preflight(strategy, tmp_path, monkeypatch, case):
    from user_data.native_bid_bot import OfflineBid
    from user_data.strategies.BouncePair import BouncePair

    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])

    def start():
        s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
        bot = object.__new__(FreqtradeBot)
        bot.config, bot.strategy = s.config, s
        bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
        s.ft_bot_start()
        s.review, s.bids = strategy.review, strategy.bids.copy()
        return s

    def ask():
        return s.confirm_trade_entry(PAIR, "limit", .07, 93.50, "PO", AT, "DeepBid", "long")

    s = start()
    gate = SimpleNamespace(config=s.config)
    s.monitor_local_gate(gate)
    assert budget(s, (10, 3)) and ask()
    key = PAIR, AT
    entry = PAIR, "long", AT, "DeepBid"
    if case == "重启":
        s = start()
        s.monitor_local_gate(gate)
    outcome = case != "初核拒绝"
    monkeypatch.setattr(BouncePair, "_permitted", lambda *args, **kwargs: outcome)
    assert gate._permitted(tag="DeepBid", pair=PAIR, at=AT) == (outcome and case != "重启")
    if case == "写失败":
        monkeypatch.setattr(s, "record", lambda *_, **kw: False)
    outcome = case == "可能已送"
    if case == "异单":
        assert not gate._permitted(("X/USDT:USDT", *entry[1:]))
    else:
        assert gate._permitted(entry) == outcome
    outcome = False
    assert not gate._permitted(entry)
    freed = case in ("初核拒绝", "送前拒绝")
    assert (key not in s.reserved) == freed
    s = start()
    assert (key not in s.reserved) == freed and key in s.claimed
    assert budget(s, (10, 3), pending=s.reserved.copy()) and not ask()

    for when in (AT, AT + pd.Timedelta(hours=1)):
        def check():
            return s.resting_orders(tmp_path, {"orders": [], "trades": []}, when, [], [])
        if freed:
            assert check() == ([], {}, set(), ())
        else:
            with pytest.raises(ValueError):
                check()
    if freed:
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(s.journal)) as db, db:
            assert db.execute("SELECT stage FROM bid_unsent").fetchone() == (("first" if case == "初核拒绝" else "final"),)
            db.execute("UPDATE bid_unsent SET digest='mismatch'")
        with pytest.raises(ValueError):
            check()


def paid_history(root, monkeypatch, days=1, native=None):
    """合成交易所按历日给原生订单号。凭据用实际核账程序写，保留核验时刻。"""
    import time
    import test_book
    import test_deepbid_paid
    from ops.research import 流水
    from user_data.native_bid_bot import PaidHistory

    trades, proofs, orders = [], {}, []
    start = test_book.START
    for i in range(days):
        sent = start + i * 86400000
        for module in (test_book, test_deepbid_paid):
            monkeypatch.setattr(module, "START", sent)
        t, api = test_deepbid_paid.delayed()
        if native is not None:
            assert days == 1 and native["pair"] == t["pair"]
            assert native["orders"][0]["order_id"] == t["orders"][0]["order_id"]
            t["trade_id"], t["strategy"] = native["trade_id"], native["strategy"]
        else:
            t["trade_id"] += i
        fills = api.fapiPrivateGetUserTrades.side_effect({})
        for row in fills:
            row["orderId"] = str(int(row["orderId"]) + 10*i)
        for o in t["orders"]:
            o["order_id"] = str(int(o["order_id"]) + 10*i)
        api.fapiPrivateGetUserTrades.side_effect = lambda _, rows=fills: rows
        proof = dict(export_matches=True, trade={k:t[k] for k in 流水.FIELDS}, **流水.statement(t, api))
        流水.write_trial(root, t, proof)
        proofs[t["trade_id"]] = proof
        trades.append(t)
        orders.append(dict(symbol=t["pair"], id=t["orders"][0]["order_id"], price=100, filled=.1,
                           status="canceled", accepted=True, ambiguous=False, rank=1, timestamp=sent, start=sent, end=sent+720000,
                           bars=[(sent+60000*j, "99.9", 1) for j in range(12)]))
    (root/"trades.json").write_text(json.dumps(trades[::-1], default=str))
    now = time.time_ns()//1000000
    base = dict(ms=now-now%86400000, born=start, value="1", sure=True)
    return PaidHistory(root, proofs, orders, [(base, dict(base, ms=now))])


@pytest.mark.parametrize("days", [1, 7, 8])
def test_paid_review_restart(strategy, tmp_path, monkeypatch, days):
    from user_data.native_bid_bot import OfflineBid
    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
    book = paid_history(tmp_path, monkeypatch, days)
    for _ in range(2):
        s = OfflineBid(dict(strategy.config))
        s.load_review(book)
        r = s.review
        assert r.days == r.expected == days and r.missed == 0 and r.sum_bp == -10 * days
        assert s._trial("DeepBid", PAIR, r.at) == (days < 8)


@pytest.mark.parametrize("bad", ["附件缺", "实付缺", "少费用", "净额错", "余额错", "委托错", "漏导出", "漏分钟", "未知"])
def test_paid_review_bad(strategy, tmp_path, monkeypatch, bad):
    from user_data.native_bid_bot import OfflineBid
    book = paid_history(tmp_path, monkeypatch)
    s = OfflineBid(dict(strategy.config))
    s.load_review(book)
    assert s.review is not None
    path = tmp_path/"trial-2.json"
    if bad == "附件缺": path.unlink()
    if bad == "实付缺": book.proofs.clear()
    if bad == "少费用": book.proofs[2]["bills"].pop()
    if bad == "净额错": path.write_text(json.dumps(dict(json.loads(path.read_bytes()), net="1")))
    if bad == "余额错": book.nav[-1][0]["born"] += 1
    if bad == "委托错": book.orders[0]["id"] = "wrong"
    if bad == "漏导出": (tmp_path/"trades.json").write_text("[]")
    if bad == "漏分钟": book.orders[0]["bars"].pop()
    if bad == "未知": book.orders[0]["status"] = "open"
    s.load_review(book)
    assert s.review is None


def test_paid_review_misses_and_intraday(strategy, tmp_path, monkeypatch):
    from user_data.native_bid_bot import OfflineBid
    book = paid_history(tmp_path, monkeypatch)
    order, = book.orders
    for i in range(1, 30):
        # 同一币对，下一整点重新挂出。没有成交的买单没有 trial 附件。
        shift = (i + 4) * 3600000
        book.orders.append(dict(order, id=str(100+i), filled=0, timestamp=order["timestamp"]+shift, start=order["start"]+shift,
                                end=order["end"]+shift, bars=[(t+shift, p, v) for t,p,v in order["bars"]]))
    s = OfflineBid(dict(strategy.config))
    s.load_review(book)
    assert s.review.expected == 30 and s.review.missed == 29 and s.review.stopped
    book.orders.pop()
    s.load_review(book)
    assert s.review.expected == 29 and not s.review.stopped
    base, current = book.nav[-1]
    current["value"] = ".99"
    s.load_review(book)
    assert not s.review.stopped
    current["value"] = ".989"
    s.load_review(book)
    assert s.review.stopped


def sample_days(root, start, now, sequence=3):
    """交收用例的两日合成净值输入。守护实际逐拍发布另由 lane 覆盖。"""
    from hashlib import sha256
    from ops.risk.beat import save
    from ops.risk.nav import encode
    data = dict(state=dict(sequence=sequence, nav=dict(now, peak="1", locked=False, shares="100")))
    tip = sha256(encode(data)).hexdigest()
    (root/"journal.ndjson").write_bytes(encode(dict(data, digest=tip))+b"\n")
    (root/".tip").write_text(tip)
    days = []
    for ms in range(start, now["ms"]+1, 86400000):
        base = dict(now, ms=ms, value="1")
        days.append([base, base])
    if Fraction(now["value"]) < 1:
        days[-1][1] = now
    save(root/".deepbid", dict(tip=tip, balance=dict(daily=dict(days=days, now=now))))
    return tip


def independent_book(path, start):
    import sqlite3
    from contextlib import closing
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("CREATE TABLE trial (ms INTEGER PRIMARY KEY)")
        db.execute("INSERT INTO trial VALUES (?)", (start,))
        db.execute("""CREATE TABLE issued (pair TEXT, hour INTEGER, digest TEXT, client TEXT UNIQUE,
                      PRIMARY KEY(pair,hour))""")


def native_history(strategy, root, monkeypatch, fault="", *, blocked=False):
    """以合成订单原始建单时刻驱动 Freqtrade，再用同一交易所原号重读交收。"""
    from unittest.mock import Mock
    from freqtrade.enums import TradingMode
    from user_data.native_bid_bot import OfflineBid, PaidHistory

    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
    from time import time_ns
    import test_book
    import test_deepbid_paid
    start = (time_ns() // 86400000000000 - 1) * 86400000
    strategy.config["撤下"]["DeepBid"]["试用起点UTC毫秒"] = start
    for module in (test_book, test_deepbid_paid):
        monkeypatch.setattr(module, "START", start + 7200000)
    if "独立决定库" not in strategy.config:
        path = root.with_name(root.name + ".sqlite")
        independent_book(path, start)
        strategy.config["独立决定库"] = str(path)
    sample, _ = test_deepbid_paid.delayed()
    pair, entry = sample["pair"], sample["orders"][0]
    sent = entry["order_timestamp"]
    order = dict(symbol=pair, id=entry["order_id"], price=100, side="buy", type="limit", timestamp=sent,
                 amount=.2, status="open", filled=0, remaining=.2)
    if fault == "无受理时刻": order.pop("timestamp")
    if fault == "回执错价": order["price"] += 1
    s = OfflineBid(dict(strategy.config, user_data_dir=root, runmode=RunMode.DRY_RUN))
    bot = object.__new__(FreqtradeBot)
    bot.config, bot.strategy = s.config, s
    bot.trading_mode = TradingMode.FUTURES
    bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
    bot.exchange = Mock(_config=s.config, _params={}, id="offline", precisionMode=4, precision_mode_price=4)
    submitted = Mock(return_value=order)
    if fault == "迟显" or fault.startswith("同拍"):
        from contextlib import closing
        import sqlite3
        from freqtrade.exchange import Exchange
        from freqtrade.exceptions import InvalidOrderException
        from user_data.strategies.BouncePair import _send

        def receive(ex, **request):
            params = Exchange._get_params(ex, "buy", "limit", 1, False, "PO")
            with closing(sqlite3.connect(s.journal.as_uri()+"?mode=ro", uri=True)) as db:
                stored, = db.execute("SELECT client FROM bid_client WHERE pair=?", (pair,)).fetchone()
            assert params["newClientOrderId"] == stored
            order["clientOrderId"] = stored
            if fault == "迟显":
                raise InvalidOrderException("测试延迟")
            import ccxt
            from freqtrade.exceptions import TemporaryError
            raise TemporaryError("模拟") from ccxt.RequestTimeout()

        def read(client, symbol, params, count):
            assert client == order["clientOrderId"] and symbol == pair and count == 0
            assert params == {"origClientOrderId": client}
            raw = dict(symbol="AAVEUSDT", orderId=int(order["id"]), clientOrderId=client, time=sent,
                       updateTime=sent+10000, status="NEW", type="LIMIT", side="BUY", positionSide="BOTH",
                       timeInForce="GTX", reduceOnly=False, price="100", origQty="0.2", executedQty="0")
            if fault == "同拍缺时":
                raw.pop("time")
                order["timestamp"] = sent+10000
            if fault == "同拍异号":
                raw["clientOrderId"] = "other"
            if fault == "同拍异价":
                raw["price"] = "101"
            if fault == "同拍缺原文":
                return order
            return dict(order, info=raw)

        bot.exchange.receipt_after = 0
        bot.exchange.fetch_order.side_effect = read

        monkeypatch.setattr(_send, "native", receive)
        submitted.side_effect = lambda **kw: _send(bot.exchange, **kw)
    bot.exchange.create_order = submitted
    bot.exchange.get_fee.return_value = .0002
    bot.exchange.get_pair_base_currency.return_value = "AAVE"
    bot.exchange.get_precision_amount.return_value = bot.exchange.get_precision_price.return_value = .01
    bot.exchange.get_contract_size.return_value = 1.
    bot.wallets, bot._notify_enter = Mock(), Mock()
    bot.get_valid_enter_price_and_stake = Mock(return_value=(100., 20., 1.))
    s.ft_bot_start()
    hour = pd.Timestamp(sent, unit="ms", tz="UTC")
    close = pd.Series(100., index=pd.date_range(hour-2*HOUR, periods=120, freq="min"))
    assert s.prepare(pair, close, hour, ".01").limit == 100
    # 按合成历史事件时钟回放，绝不改本机签收时间。决策前无已成交易。
    nav = dict(ms=sent, sure=True, value="1", born=start-6000)
    sample_days(root, start, nav)
    export = root/"trades.json"
    export.write_text("[]")
    s.load_review(PaidHistory(root, {}, [], [(dict(nav, ms=sent-sent%86400000), nav)]))
    term = RULES._replace(minimum=Decimal(".2"))
    assert s.load_budget(hour, 1000, 200, {pair:term}, booked={}, pending={}, finished=set(), checked=True)
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    engine = create_engine("sqlite://")
    Trade.metadata.create_all(engine)
    with monkeypatch.context() as clock, Session(engine) as db:
        clock.setattr("freqtrade.freqtradebot.datetime", SimpleNamespace(now=lambda _: hour.to_pydatetime()))
        clock.setattr(Trade, "session", db, raising=False)
        if fault == "迟显" or fault.startswith("同拍") and fault != "同拍":
            with pytest.raises(InvalidOrderException):
                bot.execute_entry(pair, 20., price=100., enter_tag="DeepBid")
            assert db.query(Trade).count() == 0 and bot.exchange._params == {}
            if blocked:
                submitted.assert_not_called()
            else:
                submitted.assert_called_once()
            return s, order
        assert bot.execute_entry(pair, 20., price=100., enter_tag="DeepBid")
        stored = db.query(Trade).one()
        assert stored.orders[0].order_id == entry["order_id"]
        native = stored.to_json()
    submitted.assert_called_once()
    history = paid_history(root, monkeypatch, native=native)
    for point in history.nav[0]:
        point["born"] = start-6000
    sample_days(root, start, history.nav[-1][1])
    history.orders[0].update(side="buy", type="limit", timestamp=sent, amount=.2)
    return s, history


@pytest.mark.parametrize("change", ["原样", "缺实付", "缺附件", "送前改额"])
def test_paid_review_before_entry(strategy, tmp_path, monkeypatch, change):
    s, history = native_history(strategy, tmp_path, monkeypatch)
    s.load_review(history)
    at = s.review.at
    hour = pd.Timestamp(at).floor("h")
    assert s.prepare(PAIR, PRIOR.set_axis(PRIOR.index + (hour-AT)), hour, ".01")
    completed = set(s.reserved)
    assert budget(s, (1000, 200), at=at, finished=completed)

    def read(pair):
        number, = history.proofs
        if change == "缺实付": history.proofs.clear()
        if change == "缺附件": (tmp_path/f"trial-{number}.json").unlink()
        if change == "送前改额": history.proofs[number]["bills"][0]["income"] = "1"
        return history, dict(at=at, available=1000, room=200, terms={pair:RULES},
                             booked={}, pending={}, finished=set(), checked=True)

    s.entry_evidence = read
    ok = s.confirm_trade_entry(PAIR, "limit", .07, 93.50, "PO", at, "DeepBid", "long")
    assert ok == bool(s.reserved) == (change == "原样")
    if ok:
        row = s.read_quote(s.journal, PAIR, hour)
        assert row is not None and row["close"].index[-1] == hour - MIN


@pytest.mark.parametrize("fault", ["", "库缺", "所缺", "所报成交", "库报成交"])
def test_paid_review_open_order(strategy, tmp_path, monkeypatch, fault):
    from user_data.native_bid_bot import OfflineBid
    book = paid_history(tmp_path, monkeypatch)
    path = tmp_path / "trades.json"
    order = dict(order_id="91", is_open=True, ft_order_side="buy", order_type="limit",
                 filled=.1 if fault == "库报成交" else 0)
    pending = dict(trade_id=3, pair=PAIR, is_open=True, enter_tag="DeepBid", is_short=False, orders=[order])
    if fault != "库缺":
        path.write_text(json.dumps(json.loads(path.read_bytes()) + [pending]))
    if fault != "所缺":
        book.orders.append(dict(symbol=PAIR, id="91", status="open", accepted=True, ambiguous=False,
                                filled=.1 if fault == "所报成交" else 0))
    s = OfflineBid(dict(strategy.config))
    s.load_review(book)
    assert (s.review is not None) == (not fault)
    if s.review:
        assert (s.review.expected, s.review.days, s.review.sum_bp) == (1, 1, -10)


@pytest.mark.parametrize("fault", ["", "无受理时刻", "回执错价", "重读改量", "重读改时", "漏整单", "无受理无成交", "旧报价", "错号"])
def test_paid_acceptance_restart(strategy, tmp_path, monkeypatch, fault):
    import sqlite3
    from contextlib import closing
    from user_data.native_bid_bot import OfflineBid

    initial, history = native_history(strategy, tmp_path, monkeypatch, fault)
    o, = history.orders
    if fault == "重读改量": o["amount"] = .3
    if fault == "重读改时": o["timestamp"] -= 1
    if fault in ("漏整单", "无受理无成交"):
        if fault == "无受理无成交":
            with closing(sqlite3.connect(initial.journal)) as db, db:
                db.execute("DELETE FROM bid_accept")
        history.orders.clear()
        history.proofs.clear()
        (tmp_path/"trades.json").write_text("[]")
    if fault == "旧报价":
        with closing(sqlite3.connect(initial.journal)) as db, db:
            db.execute("UPDATE bid_accept SET digest='0'")
    if fault == "错号": o["id"] = "87"
    s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
    bot = object.__new__(FreqtradeBot)
    bot.config, bot.strategy = s.config, s
    bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
    s.ft_bot_start()
    s.load_review(history)
    assert (s.review is None) == bool(fault)
    if not fault:
        assert (s.review.days, s.review.expected, s.review.missed, s.review.sum_bp) == (1, 1, 0, -10)


def test_native_exit_before_entry(strategy, tmp_path):
    from unittest.mock import Mock
    from user_data.native_bid_bot import OfflineBid

    s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
    bot = object.__new__(FreqtradeBot)
    bot.config, bot.strategy = s.config, s
    bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
    bot.exchange = Mock(_config=s.config)
    before = bot.exchange.create_order
    s.ft_bot_start()
    close = dict(pair=PAIR, ordertype="market", side="sell", amount=.1, reduceOnly=True)
    assert bot.exchange.create_order(**close) is before.return_value
    before.assert_called_once_with(**close)


@pytest.mark.parametrize("case", ["同拍", "读失败再试", "错账再试", "少证", "异账", "异拍", "截止已过", "送前换拍", "送前到期", "触线",
                                  "续拍", "续拍本地号", "续拍独立号", "续拍无许可", "续拍撤下", "续拍过期", "续拍改价", "续拍已交"])
def test_review_and_decision_same_beat(strategy, tmp_path, monkeypatch, case, requested=.07):
    import fcntl
    from datetime import datetime, UTC
    from time import time_ns
    from user_data.native_bid_bot import OfflineBid, PaidHistory

    root = tmp_path / "risk"
    root.mkdir()
    renewal = case.startswith("续拍")
    if renewal:
        at = AT + HOUR - pd.Timedelta(seconds=6) if case == "续拍过期" else AT + MIN
        monkeypatch.setattr("user_data.native_bid_bot.time_ns", lambda: at.value)
        ms = at.value // 1000000
    else:
        ms = time_ns() // 1000000
    strategy.config["撤下"]["DeepBid"]["试用起点UTC毫秒"] = ms-ms%86400000
    (root/"trades.json").write_text("[]")
    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
    path = tmp_path.with_name(tmp_path.name + ".sqlite")
    independent_book(path, ms-ms%86400000)
    strategy.config["独立决定库"] = str(path)
    s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
    bot = object.__new__(FreqtradeBot)
    bot.config, bot.strategy = s.config, s
    bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
    s.ft_bot_start()
    gate = SimpleNamespace(config=dict(s.config, runmode=RunMode.LIVE), _stream=lambda: True,
                           _quotes=0, _trial=s._trial, lock_pair=lambda *a, **k: None)
    s.monitor_local_gate(gate)
    base = dict(ms=ms-ms%86400000, value="1", born=ms-ms%86400000, sure=True)
    sample = dict(base, ms=ms, value=".989" if case == "触线" else "1")
    sequence = 3
    if case == "同拍":
        sample["value"] = ".995"
    tip = sample_days(root, base["ms"], sample)
    until = ms//1000 + (-1 if case == "截止已过" else 12)
    history = PaidHistory(root, {}, [], [(base, dict(sample, value=".99") if case == "异账" else sample)])
    calls = []

    def read(pair):
        calls.append(pair)
        if case == "读失败再试" and len(calls) == 1:
            raise OSError
        record = dict(at=at, available=100, room=20, terms={pair:RULES},
                      booked={}, pending={}, finished=set(), checked=True)
        if case != "少证":
            record["guard"] = (4 if case == "异拍" else sequence, tip, until)
        if case == "错账再试" and len(calls) == 1:
            return history._replace(nav=[(base, dict(sample, value=".95"))]), record
        return history, record

    def ask():
        return s.confirm_trade_entry(PAIR, "limit", requested, 93.50, "PO", at, "DeepBid", "long")

    s.entry_evidence = read
    with (root/".writer").open("wb") as owner, (root/"journal.ndjson").open("rb") as book:
        fcntl.flock(owner, fcntl.LOCK_EX)
        fcntl.flock(book, fcntl.LOCK_EX)
        owner.write(str(until).encode())
        owner.flush()
        if not renewal: at = datetime.now(UTC)
        hour = pd.Timestamp(at).floor("h")
        assert s.prepare(PAIR, PRIOR.set_axis(PRIOR.index+(hour-AT)), hour, ".01")
        if renewal:
            import sqlite3
            from contextlib import closing
            s.execution.observing = True
            assert ask()
            if case == "续拍已交":
                assert gate._permitted(tag="DeepBid", pair=PAIR, at=at)
                assert gate._permitted((PAIR, "long", at, "DeepBid"))
                request = dict(pair=PAIR, side="buy", initial_order=True, reduceOnly=False,
                               ordertype="limit", time_in_force="PO", rate=93.50, amount=requested)
                s.execution.reserve_client(PAIR, hour, at, request)  # 原号已落，无受理回音。
            sequence += 1
            sample = dict(sample, ms=ms+6000, value=".98" if case=="续拍撤下" else "1")
            tip = sample_days(root, base["ms"], sample, sequence)
            if case != "续拍已交":
                assert not gate._permitted(tag="DeepBid", pair=PAIR, at=at)
            if case in ("续拍本地号", "续拍独立号"):
                local = case == "续拍本地号"
                with closing(sqlite3.connect(s.journal if local else path)) as db, db:
                    table = "bid_client" if local else "issued"
                    db.execute(f"INSERT INTO {table}(pair,hour,digest,client) VALUES (?,?,?,?)",
                               (PAIR, int(hour.timestamp()), "old", "seen"))
            if case == "续拍无许可": owner.truncate(0)
            if case == "续拍改价": s.bids[PAIR] = s.bids[PAIR]._replace(tick=Decimal(".1"))
            history = history._replace(nav=[(base, sample)])
            at += pd.Timedelta(seconds=6)
            assert ask() == (case=="续拍")
            if case == "续拍":
                assert s.read_quote(s.journal, PAIR, hour)["decision"] == at
                assert gate._permitted(tag="DeepBid", pair=PAIR, at=at)
                assert gate._permitted((PAIR, "long", at, "DeepBid"))
                assert not ask()
            return
        if case in ("读失败再试", "错账再试"):
            assert not ask() and not s.reserved and s.budget is None
            at = datetime.now(UTC)
        accepted = case in ("同拍", "读失败再试", "错账再试", "送前换拍", "送前到期")
        assert ask() == accepted
        if accepted:
            assert s.review.at < at and ms == round(s.review.at.timestamp()*1000)
            assert gate._permitted(tag="DeepBid", pair=PAIR, at=at)
            if case == "送前换拍": (root/".tip").write_text("0"*64)
            if case == "送前到期": (root/".writer").write_text(str(ms//1000-1))
            assert gate._permitted((PAIR, "long", at, "DeepBid")) == (case in ("同拍", "读失败再试", "错账再试"))
            if case == "同拍":
                import sqlite3
                from hashlib import sha256
                from contextlib import closing
                request = dict(pair=PAIR, side="buy", initial_order=True, reduceOnly=False,
                               ordertype="limit", time_in_force="PO", rate=93.50, amount=requested)
                s.execution.reserve_client(PAIR, hour, at, request)
                # 用回升后的净值覆盖日账。重开委托库仍须能从原点独立重算决定时的日亏。
                sample_days(root, base["ms"], dict(sample, ms=ms+6000, value="1"))
                with closing(sqlite3.connect(s.journal.as_uri()+"?mode=ro", uri=True)) as db:
                    row, = db.execute("""SELECT root,data FROM bid_context JOIN bid_object ON root=hash
                                          WHERE digest=(SELECT digest FROM bid_quote)""").fetchall()
                    assert sha256(row[1]).hexdigest() == row[0]
                    evidence = json.loads(row[1])
                    assert evidence["guard"] == [3,tip,until]
                    assert evidence["decision"] == at.isoformat()
                    assert evidence["checked_ns"] <= evidence["final_ns"] <= time_ns()
                    assert evidence["daily"] == dict(days=[[base,sample]], now=sample)
                    assert evidence["trades"] == evidence["orders"] == []
                    assert evidence["rule"]["试用起点UTC毫秒"] == base["ms"]
                    assert evidence["withdrawn"] is evidence["pending"] is False


@pytest.mark.parametrize("case", ["同拍", "同拍缺时", "同拍异号", "同拍异价", "同拍缺原文"])
def test_same_call_receipt(strategy, tmp_path, monkeypatch, case):
    import sqlite3
    from contextlib import closing
    s, _ = native_history(strategy, tmp_path, monkeypatch, case)
    with closing(sqlite3.connect(s.journal.as_uri()+"?mode=ro", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM bid_accept").fetchone() == (int(case == "同拍"),)
    assert len(s.reserved) == 1
    if case != "同拍":
        assert not s.daily_current()


def test_late_order_reference(strategy, tmp_path, monkeypatch):
    from contextlib import closing
    import sqlite3
    from user_data.native_bid_bot import OfflineBid, PaidHistory
    old, receipt = native_history(strategy, tmp_path, monkeypatch, "迟显")
    key, = old.reserved
    assert key[0] == receipt["symbol"]

    def restart():
        s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
        bot = object.__new__(FreqtradeBot)
        bot.config, bot.strategy = s.config, s
        bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
        s.ft_bot_start()
        assert s.reserved == old.reserved and key in s.claimed
        return s

    s = restart()
    for change in (dict(clientOrderId=""), dict(clientOrderId="unknown"), dict(id=""), dict(symbol=PAIR),
                   dict(timestamp=receipt["timestamp"]-1), dict(timestamp=receipt["timestamp"]+3600000),
                   dict(amount=.1), dict(price=99), dict(side="sell"), dict(status="rejected"), dict(reduceOnly=True)):
        assert s.execution.match_late(dict(receipt, **change)) is None
    assert s.execution.match_late(receipt) == (*key, receipt["id"])
    s = restart()
    assert s.execution.match_late(receipt) == (*key, receipt["id"])
    assert s.execution.match_late(dict(receipt, id="other")) is None
    assert s.execution.match_late(dict(receipt, timestamp=receipt["timestamp"]+1)) is None
    with closing(sqlite3.connect(s.journal.as_uri()+"?mode=ro", uri=True)) as db:
        assert db.execute("SELECT count(*) FROM bid_accept").fetchone() == (0,)
    with pytest.raises(ValueError):
        PaidHistory(tmp_path, {}, [], []).check_acceptance(s.journal)
    assert not budget(s, (1000, 200), at=key[1], finished={key})
    assert restart().reserved == old.reserved


@pytest.mark.parametrize("case", ["回升", "恰到", "缺拍", "旧账", "改起点", "无起点", "送前缺证", "事后补登", "缩短试用"])
def test_daily_stop_before_entry(strategy, lane, monkeypatch, case):
    from user_data.native_bid_bot import OfflineBid, PaidHistory
    guard, ex, _, now = lane
    root, start = guard.root, now[0]*1000
    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
    monkeypatch.setattr("user_data.native_bid_bot.time_ns", lambda: now[0]*10**9)

    def restart():
        s = OfflineBid(dict(strategy.config, user_data_dir=root, runmode=RunMode.DRY_RUN))
        bot = object.__new__(FreqtradeBot)
        bot.config, bot.strategy = s.config, s
        bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
        s.ft_bot_start()
        return s

    rule = strategy.config["撤下"]["DeepBid"]
    if case not in ("无起点", "事后补登"):
        rule["试用起点UTC毫秒"] = start - (86400000 if case == "缩短试用" else 0)
    prior = restart()
    if case == "事后补登":
        assert prior.record({}, {(PAIR, AT)})
    if case in ("事后补登", "缩短试用"):
        rule["试用起点UTC毫秒"] = start
    assert guard_step(guard) == "ready"
    base = json.loads((root/".deepbid-day").read_bytes())["data"]
    initial = (root/".deepbid").read_bytes()
    account = ex.fapiPrivateV2GetAccount.return_value
    account["totalMarginBalance"] = "980" if case == "回升" else "990"
    now[0] += 12 if case == "缺拍" else 6
    guard_step(guard)
    account["totalMarginBalance"] = "1000"
    now[0] += 6
    assert guard_step(guard) == "ready"
    if case == "旧账": (root/".deepbid").write_bytes(initial)
    if case == "改起点": rule["试用起点UTC毫秒"] += 86400000
    s = restart()
    sample = {k:guard.watched[0][k] for k in base}
    (root/"trades.json").write_text("[]")
    s.load_review(PaidHistory(root, {}, [], [(base, sample)]))
    at = pd.Timestamp(sample["ms"], unit="ms", tz="UTC")
    hour = at.floor("h")
    assert s.prepare(PAIR, PRIOR.set_axis(PRIOR.index+(hour-AT)), hour, ".01")
    assert budget(s, (1000, 200), at=at)
    if case == "送前缺证": (root/".deepbid").unlink()
    ok = s.confirm_trade_entry(PAIR, "limit", .07, 93.50, "PO", at, "DeepBid", "long")
    assert ok == (case == "恰到")
    if case in ("恰到", "回升"):
        assert s.review.day_bp == (-100 if case == "恰到" else -200)
        assert s.review.stopped == (case == "回升")


def test_day_retrace_after_restart(lane):
    g,ex,ft,now=lane
    start=now[0]*1000
    assert guard_step(g)=="ready"
    account=ex.fapiPrivateV2GetAccount.return_value
    account["totalMarginBalance"]="980"
    now[0]+=6
    guard_step(g)
    tip=g.tip.read_text()
    account["totalMarginBalance"]="1000"
    now[0]+=6
    g.__exit__()
    with halt.Guard(g.root,ex,ft) as resumed:
        guard_step(resumed)
        pairs=nav_pairs(g.root,g.tip.read_text(),start)
        assert [(a["ms"],b["ms"],b["value"]) for a,b in pairs]==[
            (start,start+6000,"49/50"), (start,start+12000,"1")]
        with pytest.raises(ValueError): nav_pairs(g.root,tip,start)


def test_day_transfer(lane):
    g,ex,_,now=lane
    start=now[0]*1000
    guard_step(g)
    for i,(amt,wallet) in enumerate([("-500","500"),("500","1000")],1):
        now[0]+=6
        ex.fapiPrivateGetIncome.return_value=[dict(asset="USDT",incomeType="TRANSFER",tranId=i,
                                                  time=now[0]*1000-1000,income=amt)]
        ex.fapiPrivateV2GetAccount.return_value.update(totalWalletBalance=wallet,totalMarginBalance=wallet)
        guard_step(g)
        assert all(b["value"]==a["value"]=="1" for a,b in nav_pairs(g.root,g.tip.read_text(),start))


@pytest.mark.parametrize("cause",["跨界采样","缺代","间隔","连续丢拍","摘要","划转待核","起点"])
def test_day_unknown(lane,cause):
    g,ex,_,now=lane
    start=now[0]*1000
    if cause=="跨界采样":
        ex.fapiPublicGetTime.side_effect=[{"serverTime":start-1},{"serverTime":start+1}]
    guard_step(g)
    ex.fapiPublicGetTime.side_effect=lambda: {"serverTime":now[0]*1000}
    if cause=="缺代": (g.root/".deepbid").unlink()
    if cause=="连续丢拍":
        for _ in range(2):
            now[0]+=6
            g.step()
    if cause=="摘要": (g.root/".deepbid").write_text("{}")
    if cause=="划转待核":
        ex.fapiPrivateGetIncome.return_value=[dict(asset="USDT",incomeType="INTERNAL_TRANSFER",
                                                   tranId=1,time=start+5000,income="-500")]
        ex.fapiPrivateV2GetAccount.return_value.update(totalWalletBalance="500",totalMarginBalance="500")
    now[0]+=12 if cause=="间隔" else 6
    for _ in range(2):
        guard_step(g)
        with pytest.raises(ValueError):
            nav_pairs(g.root,g.tip.read_text(),start-86400000 if cause=="起点" else start)
        now[0]+=6


def test_day_boundaries(lane):
    g,_,_,now=lane
    start=now[0]*1000
    guard_step(g)
    now[0]+=86400-6
    guard_step(g)
    now[0]+=6
    guard_step(g)
    tip=g.tip.read_text()
    with pytest.raises(ValueError): nav_pairs(g.root,tip,start)
    assert nav_pairs(g.root,tip,start+86400000)[0][0]["ms"]==now[0]*1000


def test_day_full_span(tmp_path,monkeypatch):
    # 用真实时距串接两天的交接记录，中途不替换净值时刻。
    start=86400000
    before=dict(ms=start-6000,born=start-6000,sure=True,locked=False,value="1",peak="1",shares="10")
    prior=None
    with monkeypatch.context() as m:
        m.setattr(beat,"_last",lambda *_: {"balance":{"daily":prior}})
        for i in range(14402):
            ms=start+6000*i
            now=dict(before,ms=ms,value="49/50" if i==1 else "99/100" if i==14401 else "1")
            prior=beat._day(tmp_path,dict(parent=str(i),observed=ms),now,before)
            before=now
    row=halt.entry(before,14402,"x")
    tip=row["digest"]
    (tmp_path/".tip").write_text(tip)
    (tmp_path/"journal.ndjson").write_text(json.dumps(row)+"\n")
    beat.save(tmp_path/".deepbid",dict(tip=tip,balance={"daily":prior}))
    assert [b["value"] for a,b in nav_pairs(tmp_path,tip,start)]==["49/50","99/100"]
    assert [b["value"] for a,b in nav_pairs(tmp_path,tip,start+86400000)]==["99/100"]


@pytest.mark.parametrize("case", ["全成","部分","撤余","极小","未成","缺时","异号","同号两单","缺逐笔","仓量","旧拍","原委托不符","已有保护","缺证","异时","手续费","重号"])
def test_native_start_snapshot(strategy,tmp_path,monkeypatch,case):
    from freqtrade.persistence.custom_data import _CustomData
    import sqlite3
    from contextlib import closing
    from unittest.mock import Mock
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from freqtrade.enums import TradingMode
    from user_data.native_bid_bot import OfflineBid, PaidHistory

    old,reply=native_history(strategy,tmp_path,monkeypatch,"迟显")
    pair,oid,stamp=reply["symbol"],reply["id"],reply["timestamp"]
    now=stamp+6000
    monkeypatch.setattr("user_data.native_bid_bot.time_ns",lambda: now*1000000)
    q={"部分":.1,"撤余":.1,"极小":.01,"未成":0}.get(case,.2)
    status={"部分":"PARTIALLY_FILLED","撤余":"CANCELED","极小":"CANCELED","未成":"NEW"}.get(case,"FILLED")
    raw=dict(symbol="AAVEUSDT",orderId=int(oid),clientOrderId=reply["clientOrderId"],time=stamp,updateTime=stamp+4000,
             status=status,side="BUY",type="LIMIT",positionSide="BOTH",timeInForce="GTX",reduceOnly=False,
             price="100",origQty=".2",executedQty=str(q),avgPrice="100" if q else "0",cumQuote=str(q*100))
    reply.update(info=raw,status={"FILLED":"closed","CANCELED":"canceled"}.get(status,"open"),filled=q,
                 average=100 if q else None,cost=q*100,remaining=round(.2-q,2),reduceOnly=False)
    fill=dict(id=1,symbol=raw["symbol"],orderId=int(oid),side="BUY",positionSide="BOTH",time=stamp+3000,
              qty=str(q),quoteQty=raw["cumQuote"],price="100",commission=str(q*.02),commissionAsset="USDT")
    pos=dict(symbol=raw["symbol"],positionAmt=str(q),positionSide="BOTH",entryPrice="100")
    sample=dict(ms=now,market=dict(symbol=pair,contractSize=1,maker=.0002,precision=dict(amount=.01,price=.01)),
                orders=[reply],positions=[pos] if q else [],fills=[fill] if q else [],
                open=[reply] if reply["status"]=="open" else [],stops=[])
    if case=="缺时": raw.pop("time")
    if case=="异号": raw["clientOrderId"]="different"
    if case=="同号两单": sample["orders"].append(reply)
    if case=="缺逐笔": sample["fills"]=[]
    if case=="仓量": pos["positionAmt"]=".15"
    if case=="旧拍": sample["ms"]-=12000
    if case=="原委托不符": reply["price"]=101.
    if case=="已有保护": sample["stops"]=[{}]
    if case=="异时": fill["time"]=stamp-1
    if case=="手续费": fill["commission"]="NaN"
    if case=="重号":
        with closing(sqlite3.connect(old.journal)) as db,db:
            db.execute("INSERT INTO bid_client VALUES (?,?,?,?,?,?)",(pair,1,"a","other",oid,1))
    expected=case in ("全成","部分","撤余","极小","未成")
    engine=create_engine("sqlite://")
    Trade.metadata.create_all(engine)
    for _ in range(2):
        s=OfflineBid(dict(old.config))
        bot=object.__new__(FreqtradeBot)
        bot.config,bot.strategy,bot.trading_mode=s.config,s,TradingMode.FUTURES
        bot.dataprovider=s.dp=SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
        ex=bot.exchange=Mock(_config=s.config,id="offline",precisionMode=4,precision_mode_price=4)
        send=ex.create_order
        if case!="缺证":ex.bid_recovery={pair:sample}
        with Session(engine) as db:
            monkeypatch.setattr(Trade,"session",db,raising=False)
            s.ft_bot_start()
            assert len(db.query(Trade).all())==int(expected)
            if expected:
                t=db.query(Trade).one()
                assert [o.order_id for o in t.orders]==[oid] and t.stop_loss==75 and t.enter_tag=="DeepBid"
                assert t.orders[0].filled==q and t.orders[0].status==reply["status"]
                assert {k.cd_key:k.cd_value for k in db.query(_CustomData).filter_by(ft_trade_id=t.id)}.get("bid_first_ms")== (str(stamp+3000) if q else None)
        send.assert_not_called()
        assert s.reserved==old.reserved and s.review is None
        with pytest.raises(ValueError):PaidHistory(tmp_path,{},[],[]).check_acceptance(s.journal)
        with closing(sqlite3.connect(s.journal)) as db:
            assert db.execute("SELECT count(*) FROM bid_accept").fetchone()==(0,)
    engine.dispose()


@pytest.mark.parametrize("case,want", [(0, True), (1, False), (2, False), (3, True), (4, True), (5, False),
                                      (6, True), (7, False)])
def test_review_cycle(strategy, tmp_path, monkeypatch, case, want):
    from user_data.native_bid_bot import OfflineBid, PaidHistory

    root = tmp_path / "risk"
    root.mkdir()
    start = AT.value // 1000000
    ms = start + 86400000 + 6000
    monkeypatch.setattr("user_data.native_bid_bot.time_ns", lambda: ms * 1000000)
    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
    rule = strategy.config["撤下"]["DeepBid"]
    rule["试用起点UTC毫秒"] = start

    def restart():
        s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
        bot = object.__new__(FreqtradeBot)
        bot.config, bot.strategy = s.config, s
        bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
        s.ft_bot_start()
        return s

    t = SimpleNamespace(pair=PAIR, entry_side="buy", exit_side="sell", enter_tag="DeepBid")
    at = pd.Timestamp(ms, unit="ms", tz="UTC")
    o = SimpleNamespace(order_date_utc=at - pd.Timedelta(seconds=5), ft_order_side="buy", filled=0, status="open")
    nav = dict(ms=ms, born=start-6000, sure=True, value=".989" if case in (0, 3, 6) else ".99")
    sample_days(root, start, nav)
    held = dict(enter_tag="DeepBid", pair="A01/USDT:USDT", trade_id=1, is_short=False, is_open=True,
                open_timestamp=start+86300000, orders=[dict(is_open=False, ft_order_side="buy", filled=1)])
    (root / "trades.json").write_text(json.dumps([held]))
    s = restart()
    if case == 2:
        (root / ".deepbid").unlink()
    if case in (0, 1, 2):
        s.load_review(PaidHistory(root, {}, [], [(nav, nav)]))
        assert not s._trial("DeepBid", PAIR, at)
    elif case == 3:
        s.bot_loop_start(at)
    elif case in (6, 7):
        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(s.journal)) as db:
            db.execute("BEGIN IMMEDIATE" if case == 6 else "BEGIN EXCLUSIVE")
            s.bot_loop_start(at)
            assert s.ft_check_timed_out(t, o, at) is want
            assert s.range_exit(SimpleNamespace(date_entry_fill_utc=at, enter_tag="DeepBid", amount=.07),
                                at + 4*HOUR, None) == "elapsed"
        s.bot_loop_start(at)
    else:
        s = OfflineBid(strategy.config)
        book = paid_history(tmp_path, monkeypatch, 8 if case == 4 else 7)
        s.load_review(book)
    assert s.ft_check_timed_out(t, o, at) is want
    s.load_review(None)
    assert s.ft_check_timed_out(t, o, at) is want
    if case in (3, 6):
        s = restart()
        s.review = Review(at, 0, 0, 0, 0, 0, False)
        assert not s._trial("DeepBid", PAIR, at)
        assert s.ft_check_timed_out(t, o, at)
    t.amount, t.date_entry_fill_utc = .07, at
    assert s.range_exit(t, at + 4*HOUR, None) == "elapsed"

@pytest.mark.parametrize("case", ["重读", "缺件", "异期", "占用", "缺起点", "未指定"])
def test_independent_decision(strategy, tmp_path, monkeypatch, case):
    from contextlib import closing
    import sqlite3
    path = tmp_path / "proof.sqlite"
    strategy.config["独立决定库"] = str(path)
    start = AT.value // 1000000
    monkeypatch.setattr("time.time_ns", lambda: (start + 86400000 + 6000)*1000000)
    monkeypatch.setattr("user_data.native_bid_bot.time_ns", lambda: (start + 86400000 + 6000)*1000000)
    if case == "未指定":
        strategy.config["独立决定库"] = None
    if case not in ("未指定", "缺件"):
        independent_book(path, start)
    if case == "重读":
        first = tmp_path / "first"
        first.mkdir()
        with monkeypatch.context() as m:
            native_history(strategy, first, m, "迟显")
    again = tmp_path / "again"
    again.mkdir()
    with closing(sqlite3.connect(path if path.exists() else ":memory:")) as db:
        if case == "异期":
            db.execute("UPDATE trial SET ms = ms-86400000")
        if case == "缺起点":
            db.execute("DELETE FROM trial")
        db.commit()
        if case == "占用":
            db.execute("BEGIN IMMEDIATE")
        native_history(strategy, again, monkeypatch, "迟显", blocked=True)
    if case in ("缺件", "未指定"):
        assert not path.exists()


@pytest.mark.parametrize("case", ["同序", "异序", "异号", "替换", "异型", "重号", "单边回退", "本地回退", "占用"])
def test_same_decisions(tmp_path, monkeypatch, case):
    from contextlib import closing
    import sqlite3
    from user_data.native_bid_bot import BidExecution

    path = tmp_path / "proof.sqlite"
    journal = tmp_path / "local" / "orders.sqlite"
    journal.parent.mkdir()
    independent_book(path, 1)
    row = dict(decision=AT, hour=7, digest="d", limit="100", requested=".2")
    s = SimpleNamespace(config={"独立决定库": path}, journal=journal, _start_ms=1,
                        read_quote=lambda *_: row)
    execution = object.__new__(BidExecution)
    execution.bot = SimpleNamespace(strategy=s)
    request = dict(initial_order=True, reduceOnly=False, time_in_force="PO", pair=PAIR,
                   side="buy", ordertype="limit", rate=100, amount=.2)
    connect = sqlite3.connect
    queries = []
    def trace(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(queries.append)
        return db
    monkeypatch.setattr(sqlite3, "connect", trace)
    with closing(connect(journal)) as db:
        db.execute("CREATE TABLE bid_client(pair TEXT,hour INTEGER,digest TEXT,client TEXT UNIQUE,PRIMARY KEY(pair,hour))")
        db.execute("CREATE TABLE bid_unsent(pair TEXT,hour INTEGER,digest TEXT,stage TEXT,PRIMARY KEY(pair,hour))")
        db.execute("INSERT INTO bid_unsent VALUES (?,9,'d','final')", (PAIR,))
        db.execute("ATTACH DATABASE ? AS remote", (str(path),))
        rows = [(PAIR, i, "q", str(i)) for i in range(6)]
        db.executemany("INSERT INTO bid_client VALUES (?,?,?,?)", rows)
        db.executemany("INSERT INTO remote.issued VALUES (?,?,?,?)", rows[::-1] if case == "异序" else rows)
        db.commit()
        client, _ = execution.reserve_client(PAIR, AT, AT, request)
        if case in ("同序", "异序"):
            if case == "同序":
                # 双表同步追加时，逐行比对不应每次重建整表临时索引。
                plans = [line[-1] for sql in queries if sql.startswith("SELECT")
                         for line in db.execute("EXPLAIN QUERY PLAN " + sql)]
                assert plans and not any("TEMP B-TREE" in line for line in plans)
            return
        rows.append((PAIR, 7, "d", client))
        row["hour"] = 9
        with pytest.raises(ValueError):
            execution.reserve_client(PAIR, AT, AT, request)
        row["hour"] = 8
        if case == "替换":
            other = tmp_path / "other.sqlite"
            independent_book(other, 1)
            with closing(connect(other)) as alt, alt:
                alt.executemany("INSERT INTO issued VALUES (?,?,?,?)", rows)
                alt.execute("UPDATE issued SET digest='x' WHERE hour=2")
            db.execute("DETACH DATABASE remote")
            other.replace(path)
        elif case == "异号":
            db.execute("UPDATE remote.issued SET client='x' WHERE hour=3")
        elif case == "异型":
            db.execute("ALTER TABLE remote.issued RENAME TO old")
            db.execute("CREATE TABLE remote.issued AS SELECT pair,CAST(hour AS TEXT) AS hour,digest,client FROM remote.old")
        elif case == "重号":
            db.execute("ALTER TABLE remote.issued RENAME TO old")
            db.execute("CREATE TABLE remote.issued AS SELECT rowid,* FROM remote.old WHERE hour!=5")
            db.execute("INSERT INTO remote.issued SELECT rowid,* FROM remote.old WHERE hour=2")
        elif case == "单边回退":
            db.execute("DELETE FROM remote.issued WHERE hour=5")
        elif case == "本地回退":
            db.execute("DELETE FROM bid_client WHERE hour=5")
        db.commit()
        if case == "占用":
            db.execute("BEGIN IMMEDIATE")
        with pytest.raises((ValueError, sqlite3.OperationalError)):
            execution.reserve_client(PAIR, AT, AT, request)
        assert not db.execute("SELECT 1 FROM bid_client WHERE hour=8").fetchone()


@pytest.mark.parametrize("case", ["原生撤回", "已撤", "缺时刻", "错号", "错客户", "错价", "错量", "矛盾", "锁库"])
def test_empty_receipt(strategy, tmp_path, monkeypatch, case):
    import sqlite3
    from contextlib import closing
    from unittest.mock import Mock

    s, _ = native_history(strategy, tmp_path, monkeypatch, "同拍")
    bot = s.execution.bot
    with closing(sqlite3.connect(s.journal, timeout=0)) as db:
        pair, hour, oid, client, stamp = db.execute(
            "SELECT pair,hour,oid,client,stamp FROM bid_client JOIN bid_accept USING(pair,hour,oid,stamp)").fetchone()
        assert db.execute("SELECT * FROM bid_receipt").fetchall() == [(pair,hour,oid,client,"100","0.2")]
        sent = dict(symbol=pair, id=oid, clientOrderId=client, timestamp=stamp, price=100, amount=.2,
                    status="open", type="limit", side="buy", filled=0, remaining=.2)
        info = dict(orderId=int(oid), clientOrderId=client, symbol="AAVEUSDT", price="100", origQty=".2",
                    time=stamp, updateTime=stamp+12345, status="CANCELED", type="LIMIT", side="BUY",
                    positionSide="BOTH", timeInForce="GTX", reduceOnly=False, executedQty="0")
        reply = dict(sent, status="canceled", info=info)
        if case == "缺时刻": info.pop("updateTime")
        if case == "错号": reply["id"] = "other"
        if case == "错客户": info["clientOrderId"] = "other"
        if case == "错价": reply["price"] = 101
        if case == "错量": info["origQty"] = ".19"
        if case == "锁库": db.execute("BEGIN IMMEDIATE")
        trade = SimpleNamespace(pair=pair, enter_tag="DeepBid", entry_side="buy", amount=.2,
                                orders=[], nr_of_successful_entries=0, delete=Mock())
        order = SimpleNamespace(order_id=oid, ft_cancel_reason=None)
        bot._notify_enter_cancel = Mock()
        bot.exchange.cancel_order_with_result = Mock(return_value=reply)
        assert bot.handle_cancel_enter(trade, reply if case=="已撤" else sent, order, "timeout")
        trade.delete.assert_called_once()
        assert bot.exchange.cancel_order_with_result.call_count == (case != "已撤")
        if case == "矛盾":
            info["updateTime"] += 1
            assert bot.handle_cancel_enter(trade, reply, order, "timeout")
        rows = db.execute("SELECT * FROM bid_empty").fetchall()
        if case in ("错号", "错客户", "错价", "错量", "锁库"):
            assert not rows
        else:
            status = "conflict" if case == "矛盾" else "canceled"
            ended = None if case in ("缺时刻", "矛盾") else stamp+12345
            assert rows == [(pair, hour, oid, status, ended)]
        assert (pair, pd.Timestamp(hour, unit="s", tz="UTC")) in s.claimed


def test_past_order_inputs(strategy, tmp_path, monkeypatch):
    history = paid_history(tmp_path, monkeypatch)
    order, = history.orders
    order.update(timestamp=order["start"], amount=.2, type="limit", side="buy", extra="sentinel")
    facts = dict(orders=[], trades=[])
    review = history.review(strategy.config["撤下"]["DeepBid"], facts)
    assert review == history.review(strategy.config["撤下"]["DeepBid"])
    assert "sentinel" not in json.dumps(facts)
    trade, = facts["trades"]
    assert trade["trial"] == json.loads((tmp_path / f"trial-{trade['trade_id']}.json").read_bytes())
    assert trade["orders"][0]["order_id"] == facts["orders"][0]["id"]
    assert facts["orders"][0]["bars"] == [[t, low, str(v)] for t, low, v in order["bars"]]
    assert facts["orders"][0]["rank"] == order["rank"]


def test_exit_only_replay(strategy):
    from user_data.native_bid_bot import ExitOnlyBid

    s = ExitOnlyBid(dict(strategy.config, runmode=RunMode.BACKTEST, dry_run=True))
    s.bids[PAIR] = BID
    signal = s.populate_entry_trend(pd.DataFrame({"date": [AT-HOUR]}), {"pair": PAIR}).iloc[0]
    assert not (signal.enter_long or signal.enter_short or signal.enter_tag)
    assert not s.confirm_trade_entry(PAIR, "limit", .07, float(BID.limit), "PO", AT, "DeepBid", "long")
    with pytest.raises(ValueError):
        ExitOnlyBid(dict(strategy.config, runmode=RunMode.LIVE, dry_run=True))


def test_exit_only_bid(strategy):
    from unittest.mock import Mock
    from freqtrade.exceptions import DDosProtection, TemporaryError
    from user_data.native_bid_bot import BidExecution, ExitOnlyBid

    c = dict(strategy.config, runmode=RunMode.DRY_RUN)
    with pytest.raises(ValueError):
        ExitOnlyBid(dict(c, dry_run=False, runmode=RunMode.LIVE))
    bot = object.__new__(FreqtradeBot)
    bot.config = c
    bot.strategy = s = ExitOnlyBid(c)
    bot.exchange = Mock(_config=c)
    BidExecution(bot)
    s.review = strategy.review
    s.bids[PAIR] = BID
    signal = s.populate_entry_trend(pd.DataFrame({"date": [AT-HOUR]}), {"pair": PAIR}).iloc[0]
    assert not (signal.enter_long or signal.enter_short or signal.enter_tag)
    assert not s.confirm_trade_entry(PAIR, "limit", .07, float(BID.limit), "PO", AT, "DeepBid", "long")
    trade = SimpleNamespace(enter_tag="DeepBid", entry_side="buy", pair=PAIR, amount=.07, delete=Mock())
    order = SimpleNamespace(order_id="3", order_date_utc=AT, filled=0, ft_cancel_reason=None)
    assert not strategy.check_entry_timeout(PAIR, trade, order, AT)
    assert s.check_entry_timeout(PAIR, trade, order, AT)
    ack = dict(status="open", filled=0)
    cancel = bot.exchange.cancel_order_with_result
    for error in (TimeoutError, TemporaryError, DDosProtection):
        cancel.side_effect = error
        if error is DDosProtection:
            with pytest.raises(error):
                bot.handle_cancel_enter(trade, ack, order, "timeout")
        else:
            assert not bot.handle_cancel_enter(trade, ack, order, "timeout")
        assert bot.exchange.cancel_order_with_result is cancel
        trade.delete.assert_not_called()


@pytest.mark.parametrize("change", ["复读", "更新", "替换"])
def test_paid_quote_readback(strategy, tmp_path, monkeypatch, change):
    import sqlite3
    from contextlib import closing
    from unittest.mock import Mock

    s, history = native_history(strategy, tmp_path, monkeypatch)
    path = s.journal
    history.check_acceptance(path)
    if change == "复读":
        spy = Mock(wraps=DeepBid.price)
        monkeypatch.setattr(DeepBid, "price", spy)
        history.check_acceptance(path)
        spy.assert_not_called()
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE bid_quote SET data = ?", (b"{}",))
        s.load_review(history)
        assert s.review is None
        return

    class Rows(list):
        def __iter__(self):
            yield from super().__iter__()
            if change == "替换":
                path.rename(path.with_suffix(".old"))
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE next_book (id INTEGER)")

    with pytest.raises(ValueError):
        history._replace(orders=Rows(history.orders)).check_acceptance(path)


def test_offline_restart_prices(strategy, monkeypatch):
    from unittest.mock import Mock
    from user_data.native_bid_bot import OfflineBid, BidExecution

    bot = object.__new__(FreqtradeBot)
    bot.config = dict(strategy.config, runmode=RunMode.DRY_RUN)
    bot.strategy = OfflineBid(bot.config)
    bot.wallets = bot.exchange = bot.rpc = bot.pairlists = bot.protections = Mock()
    bot.startup_backpopulate_precision = Mock()
    bot.update_all_liquidation_prices = bot.update_funding_fees = Mock()
    trades = []
    for tag, short, pct in [("RangeLong", False, -.05), ("RangeShort", True, -.05),
                            ("DeepBid", False, -.25), ("RangeLong", False, -.04)]:
        t = Trade(pair=PAIR, enter_tag=tag, open_rate=100., amount=.07, fee_open=0., leverage=1., is_short=short,
                  price_precision=.01, precision_mode_price=4)
        t.adjust_stop_loss(t.open_rate, pct, initial=True)
        trades.append(t)
    monkeypatch.setattr(Trade, "get_open_trades", lambda: trades)
    monkeypatch.setattr("freqtrade.freqtradebot.migrate_live_content", Mock())
    monkeypatch.setattr("freqtrade.freqtradebot.set_startup_time", Mock())
    observed = []
    bot.startup_update_open_orders = lambda: observed.append([t.stop_loss for t in trades])
    BidExecution(bot)
    bot.startup()
    assert observed == [[95., 105., 75., 96.]]
    bot.config["按标签止损"] = dict(bot.config["按标签止损"], RangeShort=-.03)
    bot.startup()
    assert observed[-1] == [95., 103., 75., 96.]


@pytest.mark.parametrize("change", ["原号", "异号", "缺记录", "到期", "回滚", "变动", "本机", "无回执", "缺逐笔",
                                    "续核", "传输", "拒绝", "限速", "少一份", "前后不同", "补回", "不一致",
                                    "旧账", "缺步长", "换步长", "坏摘要"])
@pytest.mark.parametrize("requested", [.07, 7.000000000000001 / 93.50])
def test_offline_lookup_after_restart(strategy, tmp_path, monkeypatch, change, requested):
    import sqlite3
    from contextlib import closing
    from unittest.mock import Mock
    from user_data.native_bid_bot import OfflineBid

    # 旧库未记数量步长，只能核实原量恰等。新库即便整档也必须核对留存的步长。
    encode = json.dumps
    def pack(row, *args, **kwargs):
        if isinstance(row, dict) and "amount_step" in row:
            row = dict(row)
            if change == "旧账":
                del row["amount_step"]
            elif change == "缺步长":
                row["amount_step"] = None
        return encode(row, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(json, "dumps", pack)
        test_review_and_decision_same_beat(strategy, tmp_path, monkeypatch, "同拍", requested)
    journal = tmp_path / "deepbid-sim.sqlite3"
    with closing(sqlite3.connect(journal)) as db, db:
        (client, data), = db.execute("SELECT client,data FROM bid_client JOIN bid_quote USING(pair,hour,digest)")
        if change == "坏摘要":
            db.execute("UPDATE bid_quote SET data=?", (data+b" ",))
        if change == "缺记录":
            db.execute("DELETE FROM bid_context")
    stamp = pd.Timestamp(json.loads(data)["decision"]).value // 1000000
    raw = dict(symbol="A00USDT", orderId=71, clientOrderId=client, time=stamp, updateTime=stamp,
               status="PARTIALLY_FILLED", type="LIMIT", side="BUY", positionSide="BOTH", timeInForce="GTX",
               reduceOnly=False, origQty=".07", executedQty=".04", price="93.50", avgPrice="93.50", cumQuote="3.74")
    order = dict(id="71", symbol=PAIR, side="buy", type="limit", status="open", clientOrderId=client,
                 amount=.07, price=93.50, average=93.50, filled=.04, remaining=.03, timestamp=stamp,
                 reduceOnly=False, info=raw)
    source = Mock()
    api = source._api
    api.market.return_value = dict(id="A00USDT", symbol=PAIR, contractSize=1, maker=.0002,
                                   precision=dict(price=.01, amount=.001 if change=="换步长" else .01))
    api.fapiPrivateGetOpenOrders.return_value = [raw]
    api.parse_order.return_value = order
    api.fapiPrivateGetOpenAlgoOrders.return_value = api.fapiPrivateGetUserTrades.return_value = []
    api.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="A00USDT", positionAmt=".04",
                                                        entryPrice="93.50", positionSide="BOTH")]
    if change == "回滚":
        with closing(sqlite3.connect(journal)) as db, db:
            db.execute("CREATE TRIGGER fail BEFORE INSERT ON bid_empty BEGIN SELECT RAISE(ABORT,'busy'); END")
    source.fetch_order.side_effect = lambda oid, *a, **kw: dict(order, id="72") if change=="异号" and oid=="71" else order
    from ccxt import RequestTimeout
    from freqtrade.exceptions import DDosProtection, InvalidOrderException, TemporaryError

    def cancel(*args, **kwargs):
        if change == "传输":
            raise TemporaryError from RequestTimeout()
        raise {"拒绝": InvalidOrderException, "限速": DDosProtection}.get(change, TimeoutError)

    source.cancel_order.side_effect = cancel
    if change == "无回执":
        source.fetch_order.side_effect = InvalidOrderException
    later = change in ("续核", "传输", "拒绝", "限速", "少一份", "前后不同", "补回", "不一致")
    if later:
        monkeypatch.setattr("user_data.native_bid_bot.time_ns", lambda: (stamp + 12000 * restart) * 1000000)
    for restart in range(3 if later else 2):
        if restart == 1 and change in ("补回", "不一致"):
            order["cost"] = 3.74
            api.fapiPrivateGetUserTrades.return_value = [
                dict(id=37, time=stamp, symbol=raw["symbol"], orderId=71 if change=="补回" else 72,
                     commission=".001", quoteQty="3.74", side="BUY", positionSide="BOTH",
                     price="93.50", qty=".04", commissionAsset="USDT")]
        if restart == 1 and change == "少一份":
            with closing(sqlite3.connect(strategy.config["独立决定库"])) as db, db:
                db.execute("DELETE FROM issued")
        if restart == 1 and change == "前后不同":
            raw["time"] = order["timestamp"] = stamp + 1
            raw["updateTime"] = stamp + 1
        if change in ("到期", "本机", "回滚") or change == "变动" and restart:
            raw.update(status="EXPIRED", executedQty="0", cumQuote="0", avgPrice="0")
            order.update(status="expired", filled=0, cost=0, remaining=.07, average=None)
            api.fapiPrivateGetOpenOrders.return_value = api.fapiPrivateV3GetPositionRisk.return_value = []
        bot = object.__new__(FreqtradeBot)
        bot.config = dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN)
        bot.strategy = OfflineBid(bot.config)
        bot.dataprovider = bot.strategy.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
        bot.exchange = SimpleNamespace(id="synthetic", _api=api, fetch_order=source.fetch_order,
                                       cancel_order=source.cancel_order)
        if change not in ("本机", "无回执", "缺逐笔"):
            bot.exchange.bid_recovery = {PAIR:source}
        bot.strategy.ft_bot_start()
        assert bot.strategy.review is None
        assert bot.strategy._pending == (change not in ("到期", "本机"))
    with closing(sqlite3.connect(journal)) as db:
        if change in ("到期", "本机"):
            assert source.fetch_order.call_count == 3
            assert db.execute("SELECT oid,status,ended FROM bid_empty").fetchall() == [("71", "expired", stamp)]
            (saved,), = db.execute("""SELECT raw FROM bid_query JOIN bid_accept USING(pair,hour,oid)
                JOIN bid_receipt USING(pair,hour,oid) JOIN bid_client USING(pair,hour,oid,client,stamp,digest)""")
            assert json.loads(saved)["orders"] == [order]
        else:
            assert db.execute("SELECT * FROM bid_accept").fetchall() == []
            assert db.execute("SELECT * FROM bid_receipt").fetchall() == []
    if change in ("续核", "传输", "补回"):
        from unittest.mock import call
        assert source.cancel_order.call_args_list == [
            call("71", PAIR, {"orderId":"71","origClientOrderId":client}, count=0)] * 2
    elif change in ("原号", "变动") or later or (change=="旧账" and requested==.07):
        source.cancel_order.assert_called_once_with("71", PAIR, {"orderId":"71","origClientOrderId":client}, count=0)
    else:
        source.cancel_order.assert_not_called()


def test_offline_hourly_refresh(strategy, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from threading import Event, get_ident
    from freqtrade.data.dataprovider import DataProvider
    from freqtrade.enums import CandleType
    from user_data import native_bid_bot as bid

    now = [AT]
    started, release = Event(), Event()
    owner = get_ident()
    calls = []
    monkeypatch.setattr(bid, "time_ns", lambda: now[0].value)
    index = pd.date_range(AT-2*HOUR, periods=240, freq="min")
    market = pd.DataFrame({"close": np.tile(PRIOR.values, 2), "open": 100.}, index=index)

    @contextmanager
    def candles(hour):
        assert get_ident() != owner
        calls.append(hour)
        started.set()
        release.wait(3)
        point = pd.Timestamp(hour, unit="ms", tz="UTC")
        prefix = market.loc[market.index < point-MIN].copy()

        def read(pair, frame, since, kind, until_ms):
            assert until_ms == hour and kind in (CandleType.FUTURES, CandleType.MARK)
            assert since == hour - (60000 if frame == "1m" else 3600000)
            out = pd.DataFrame({"date": [pd.Timestamp(since, unit="ms", tz="UTC")],
                                "open": [100.], "close": [market.close[point-MIN]]})
            return out.head(0) if kind == CandleType.MARK and point == AT+2*HOUR else out

        yield SimpleNamespace(get_historic_ohlcv=read), {PAIR: (index[0], prefix)}

    def sync(*args):
        raise AssertionError("synchronous market read")

    s = bid.OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
    bot = object.__new__(FreqtradeBot)
    bot.config, bot.strategy = s.config, s
    bot.exchange = SimpleNamespace(refresh_latest_ohlcv=sync)
    monkeypatch.setattr(bid, "public_history", lambda hour, cache, token: candles(hour))
    rpc = SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot))
    bot.dataprovider = s.dp = DataProvider(s.config, bot.exchange, rpc=rpc)
    s.ft_bot_start()

    def refresh():
        s.dp.refresh([(PAIR, "1h", CandleType.FUTURES)], [])
        return s.dp.get_pair_dataframe(PAIR, "1m")

    assert refresh().empty and started.wait(2) and not release.is_set()
    now[0] += HOUR
    assert refresh().empty and len(calls) == 1
    release.set()
    s._windows.task.join(3)
    assert refresh().empty
    s._windows.task.join(3)
    close = refresh().set_index("date").close
    assert quote(close, now[0], ".01") == quote(market.close, now[0], ".01")
    assert len(refresh()) == 180 and len(calls) == 2
    now[0] += HOUR
    assert refresh().empty
    s._windows.task.join(3)
    assert refresh().empty and len(calls) == 3
    assert len(s.dp.get_pair_dataframe(PAIR, "1h")) == 1


@pytest.mark.parametrize("case", ["同拍", "跨日", "前日已停", "撤下", "缺明细", "数量", "旧拍", "不符", "缺止损"])
def test_review_open_position(strategy, tmp_path, monkeypatch, case):
    from user_data.native_bid_bot import OfflineBid

    history = paid_history(tmp_path, monkeypatch, 8 if case == "前日已停" else 1)
    start = AT.value // 1000000
    stamp = start + 60000
    base = start + (86400000 if case in ("跨日", "前日已停") else 0)
    ms = base + 3600000
    monkeypatch.setattr("user_data.native_bid_bot.time_ns", lambda: ms*1000000)
    nav = dict(born=0, sure=True, value="1", ms=base)
    history = history._replace(nav=[(nav, dict(nav, ms=ms, value=".989" if case == "撤下" else "1"))])
    buy = dict(ft_order_side="buy", order_id="101", order_type="limit", filled=.04, amount=.07,
               is_open=False, status="canceled", price=100, order_filled_timestamp=stamp)
    stop = dict(ft_order_side="stoploss", order_id="102", order_type="stop_market", filled=0, amount=.04,
                is_open=True, status="open", price=75, order_filled_timestamp=None)
    trade = dict(trade_id=100, pair=PAIR, is_open=True, is_short=False, enter_tag="DeepBid", amount=.04,
                 open_rate=100, stop_loss_abs=75, orders=[buy, stop])
    path = tmp_path/"trades.json"
    path.write_text(json.dumps(json.loads(path.read_bytes()) + [trade]))
    pos = dict(symbol="A00USDT", positionAmt=".04", isolated=True, entryPrice="100", markPrice="101")
    algo = dict(symbol="A00USDT", algoId="102", algoStatus="NEW", orderType="STOP_MARKET", side="SELL",
                workingType="MARK_PRICE", triggerPrice="75", quantity=".04", reduceOnly=True)
    fill = dict(symbol="A00USDT", id=1, orderId=101, side="BUY", qty=".04", time=stamp,
                price="100", commissionAsset="USDT", commission=".001", quoteQty="4")
    history.orders.append(dict(symbol=PAIR, id="101", rank=2, amount=.07, price=100, filled=.04,
                               accepted=True, ambiguous=False, timestamp=stamp, start=stamp, end=stamp+2001,
                               terminal=stamp+2000, bars=[(stamp, "99.8", "1")], status="canceled",
                               boundaries=[[stamp, [[PAIR, 1, stamp+1, "99.8", "1"]]]]))
    history.proofs[100] = dict(ms=ms-int(case == "旧拍"), stop=algo, position=pos,
                               fills=[] if case == "缺明细" else [fill])
    if case == "不符": fill["orderId"] = 103
    if case == "数量": pos["positionAmt"] = ".05"
    if case == "缺止损": algo["quantity"] = ".03"
    bot = OfflineBid(dict(strategy.config))
    bot.load_review(history)
    if case in ("同拍", "前日已停", "撤下"):
        days = 8 if case == "前日已停" else 1
        r = bot.review
        assert (r.days, r.sum_bp, r.expected, r.missed) == (days, -10*days, days+1, 0)
        assert r.stopped == (case != "同拍")
        assert not (tmp_path/"trial-100.json").exists()
    else:
        assert bot.review is None


@pytest.mark.parametrize("case", ["整点余量不足", "整点旧规则", "首张", "送前旧标记", "送前旧规则", "送前结算", "晚收", "缺收件", "收件倒序", "前单", "缺空仓", "缺可用", "过拍", "无上限", "错金额", "旧预算", "单号", "换费", "换账", "换库",
                                  "续错问", "续原文错", "续错边", "续错类", "续越拍", "续过期", "续撤平", "续同拍", "续同刻", "续守护已成", "续拍余不足",
                                  "续单", "续余不足", "续无回音", "续单号冲突", "续撤回", "续未导出", "续换拍", "续换拍已成", "续换拍缺单",
                                  "续本地已成", "续缺原号", "续换单", "续换费率",
                                  "首档", "前档", "后档", "仅标记足额", "续档",
                                  "续旧单", "续旧漏成", "续旧行情", "续旧缺分", "续旧缺撤", "续旧错号", "续旧错库", "续旧冲突", "续旧缺受理"])
def test_read_first_decision(strategy, tmp_path, monkeypatch, case):
    import fcntl
    import sqlite3
    from contextlib import closing
    from user_data.native_bid_bot import OfflineBid

    now = AT + pd.Timedelta(seconds=2)
    start = AT.value // 1000000
    root = tmp_path / "risk"
    root.mkdir()
    monkeypatch.setattr("user_data.native_bid_bot.time_ns", lambda: now.value)
    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
    outside = tmp_path.with_name(tmp_path.name+".sqlite")
    independent_book(outside, start)
    if case == "单号":
        with closing(sqlite3.connect(outside)) as db, db:
            db.execute("INSERT INTO issued VALUES ('A',1,'b','c')")
    strategy.config["撤下"]["DeepBid"]["试用起点UTC毫秒"] = start
    s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN, 独立决定库=str(outside)))
    bot = object.__new__(FreqtradeBot)
    bot.config, bot.strategy = s.config, s
    bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
    s.ft_bot_start()
    s.execution.usage.request_limit = (start - 3600000 if case=="整点旧规则" else start,
                                       2000 if case=="整点余量不足" else 2400)
    bot.exchange = SimpleNamespace(get_min_pair_stake_amount=lambda pair, price, *args: price*.07)
    s.dp.current_whitelist = lambda: [PAIR, "A01/USDT:USDT"]
    coarse = {"首档", "前档", "后档", "仅标记足额"}
    def market(pair):
        step = .05 if case in coarse or case=="续档" and pair!=PAIR else .01
        return dict(active=True, contractSize=1, precision=dict(amount=step, price=.01),
                    limits=dict(cost=dict(min=5), amount=dict(min=step)))
    s.dp.market = market
    gate = SimpleNamespace(config=s.config)
    s.monitor_local_gate(gate)
    s.execution.observing = True
    tip = sample_days(root, start, dict(ms=start, born=start, sure=True, value="1"))
    raw = beat._last(root, tip)
    until = start//1000 + 12
    raw.update(until=until, observed=start, positions=[], trades=[], orders=[], stops=[])
    raw["balance"].update(totalWalletBalance="100", totalMarginBalance="100", multiAssetsMargin=False,
                          availableBalance="1" if case=="旧预算" else "100", positions=[])
    if case == "缺空仓":
        del raw["positions"]
    if case == "缺可用":
        del raw["balance"]["availableBalance"]
    if case == "前单":
        raw["orders"].append(dict(symbol="A01USDT"))
    beat.save(root/".deepbid", raw)
    (root/"trades.json").write_text("[]")
    clock = [start-9000 if case=="送前旧规则" else start, start, start, start]
    if case=="晚收":
        clock[-1] += 1
    if case=="收件倒序":
        clock[1] -= 1
    beat.save(tmp_path/".deepbid-rates", dict(tip=tip, ms=start-int(case=="过拍"), timing=None if case=="缺收件" else clock,
        fundingInfo=[] if case=="无上限" else [dict(symbol="A00USDT", adjustedFundingRateCap=".02", fundingIntervalHours=1)],
        premiumIndex=[dict(symbol="A00USDT", markPrice="98" if case in ("首档","前档","后档") else "105",
                           time=start-9000 if case=="送前旧标记" else start,
                           nextFundingTime=start+(3000 if case=="送前结算" else 3500000))]))
    s.bids = strategy.bids.copy()
    s.review = strategy.review
    assert budget(s, (100, 20))
    with (root/".writer").open("wb") as owner, (root/"journal.ndjson").open("rb") as book:
        fcntl.flock(owner, fcntl.LOCK_EX)
        fcntl.flock(book, fcntl.LOCK_EX)
        owner.write(str(until).encode())
        owner.flush()
        # 0.05 档在 98 和 93.50 都不够 5。原生回调按 0.125 预算，实际截为 0.10。
        qty = {"首档":.125, "前档":.05, "后档":.15, "仅标记足额":.05, "错金额":.08}.get(case,.07)
        ok = s.confirm_trade_entry(PAIR, "limit", qty, 93.50, "PO", now, "DeepBid", "long")
        assert ok is (case in ("首张", "换费", "换账", "换库", "首档") or case.startswith("送前") or case.startswith("续"))
        if case.startswith("送前"):
            now = AT + pd.Timedelta(milliseconds=2999)
            assert s._checked.current()
            now += pd.Timedelta(milliseconds=1)
            assert not s._checked.current()
        if case.startswith("续"):
            s._facts["final_ns"] = now.value
            client, row = s.execution.reserve_client(PAIR, AT, now,
                dict(pair=PAIR, side="buy", ordertype="limit", rate=93.50, amount=.07,
                     initial_order=True, reduceOnly=False, time_in_force="PO"))
            ack = dict(id="3", clientOrderId=client, side="buy", type="limit", status="open", symbol=PAIR,
                       amount=.07, price=93.50, timestamp=start+2100, filled=0, remaining=.07)
            s.execution.identify(row, ack, client, late=False)
            if case.startswith("续旧"):
                now = AT + HOUR + 7*pd.Timedelta(seconds=1)
                ms = start + 3606000
                tip = sample_days(root, start, dict(ms=ms, born=start, sure=True, value="1"), 4)
                raw.update(observed=ms, tip=tip, until=until+3600)
                raw["balance"]["daily"] = beat._last(root, tip)["balance"]["daily"]
                beat.save(root/".deepbid", raw)
                owner.seek(0)
                owner.write(str(until+3600).encode())
                owner.flush()
                rates = json.loads((tmp_path/".deepbid-rates").read_bytes())["data"]
                rates.update(tip=tip, ms=ms, timing=[ms]*4)
                rates["premiumIndex"][0].update(time=ms, nextFundingTime=start+7200000)
                beat.save(tmp_path/".deepbid-rates", rates)
                with closing(sqlite3.connect(s.journal)) as db, db:
                    if case!="续旧缺撤":
                        db.execute("INSERT INTO bid_empty VALUES (?,?,?,?,?)",
                                   (PAIR,start//1000,"4" if case=="续旧错号" else "3",
                                    "conflict" if case=="续旧冲突" else "canceled",start+3600000))
                    if case=="续旧缺受理":
                        db.execute("DELETE FROM bid_accept")
                if case=="续旧错库":
                    with closing(sqlite3.connect(outside)) as db, db:
                        db.execute("UPDATE issued SET client='different'")
                frame = pd.DataFrame(dict(date=pd.date_range(AT, periods=60, freq="min"), low=100., volume=1.))
                frame.loc[0, "low"] = 90.  # 受理前已开始的分钟不计。
                if case=="续旧漏成":
                    frame.loc[59, "low"] = 93.4065
                if case=="续旧缺分":
                    frame = frame.drop(33)
                s._windows = SimpleNamespace(hour=start+(0 if case=="续旧行情" else 3600000),
                                              ohlcv=lambda pair, tf: frame)
                s.execution.usage.request_limit = start+3600000, 2400
                s.bids[PAIR] = s.bids[PAIR]._replace(hour=AT+HOUR)
                ok = s.confirm_trade_entry(PAIR, "limit", .07, 93.50, "PO", now, "DeepBid", "long")
                assert ok is (case in ("续旧单", "续旧漏成"))
                assert (PAIR, AT) in s.claimed and ((PAIR, AT) not in s.reserved) == ok
                if ok:
                    assert s.review.expected == s.review.missed == int(case=="续旧漏成")
                    assert (PAIR, AT+HOUR) in s.reserved
                return
            now = AT + pd.Timedelta(seconds=3)
            later = case not in ("续同拍", "续余不足")
            if later:
                now = AT + pd.Timedelta(seconds=7)
                sample = dict(ms=start+6000, born=start, sure=True, value="1")
                tip = sample_days(root, start, sample, 4)
                raw.update(observed=start+6000, tip=tip)
                raw["balance"]["daily"] = beat._last(root, tip)["balance"]["daily"]
            order = dict(is_open=True, order_id="3", status="open", ft_order_side="buy", order_type="limit",
                         amount=.07, safe_price=93.50, filled=.01 if case=="续本地已成" else 0)
            trade = dict(pair=PAIR, trade_id=1, is_open=True, is_short=False, enter_tag="DeepBid", orders=[order])
            (root/"trades.json").write_text(json.dumps([trade]))
            monkeypatch.setattr(Trade, "get_open_trades", lambda: [SimpleNamespace(pair=PAIR, id=1,
                                entry_side="buy", open_orders=[SimpleNamespace(ft_order_side="buy", safe_filled=0)])])
            if later and case!="续换拍缺单":
                raw.update(trades=[trade], orders=[dict(symbol="A00USDT", orderId=3, status="NEW", side="BUY", type="LIMIT",
                           reduceOnly=False, price="93.50", origQty=".07", executedQty="0")])
                raw["balance"]["availableBalance"] = "20" if case=="续档" else "10"
                if case=="续同刻":
                    raw["observed"] = ack["timestamp"]
                if case=="续守护已成":
                    raw["orders"][0].update(status="PARTIALLY_FILLED", executedQty=".04")
            if case=="续拍余不足":
                raw["balance"]["availableBalance"] = "3.455"  # 10 扣掉前单的 6.545
            if case=="续余不足":
                raw["balance"]["availableBalance"] = "10"
            beat.save(root/".deepbid", raw)
            ms = raw["balance"]["daily"]["now"]["ms"]
            beat.save(tmp_path/".deepbid-rates", dict(tip=tip, ms=ms, timing=[ms]*4,
                fundingInfo=[dict(symbol="A01USDT", adjustedFundingRateCap=".02", fundingIntervalHours=1)],
                premiumIndex=[dict(symbol="A01USDT", markPrice="98" if case=="续档" else "105", time=ms, nextFundingTime=start+3600000)]))
            if case=="续单号冲突": ack["clientOrderId"] = "different"
            if case=="续撤回": ack["status"] = "canceled"
            if case=="续换拍已成": ack.update(filled=.01, remaining=.06)
            # 只靠原生轮询查单。即使有上一轮的文件，缺了本轮查询仍不能续挂。
            from freqtrade.exceptions import ExchangeError
            trade_obj, = Trade.get_open_trades()
            trade_obj.open_orders[0].order_id = "9" if case=="续错问" else "3"
            monkeypatch.setattr(Trade, "get_open_trades", lambda: [trade_obj])
            if case == "续未导出":
                (root/"trades.json").write_text("[]")
                trade_obj.to_json = lambda: dict(trade, orders=[order.copy()])
            if case in ("续单", "续原文错"):
                ack["info"] = dict(time=ack["timestamp"], orderId=3 if case=="续单" else 4,
                                   clientOrderId=client, symbol="A00USDT", type="LIMIT", side="BUY",
                                   positionSide="BOTH", timeInForce="GTX", reduceOnly=False,
                                   price="93.50", origQty=".07", executedQty="0", status="NEW")
            if case=="续错边": ack["side"] = "sell"
            if case=="续错类": ack["type"] = "market"
            calls, canceled = [], []
            def fetch(oid, pair):
                calls.append((oid, pair))
                if case=="续无回音":
                    raise ExchangeError("未读到")
                if case=="续越拍":
                    (root/".tip").write_text(tip)
                return dict(ack)
            bot.exchange.fetch_order = fetch
            bot.exchange._config = s.config
            bot.update_trade_state = lambda *a: False
            bot.replace_order = lambda *a: None
            bot.handle_cancel_order = lambda *a: canceled.append(a[0]["id"])
            s.ft_check_timed_out = lambda *a: case=="续撤平"
            if case=="续越拍":
                (root/".tip").write_text("f"*64)
            if case=="续撤平":
                ack.pop("clientOrderId")
            if case=="续缺原号":
                beat.save(root/".deepbid-orders", dict(tip=tip, observed=now.value//1000000, orders=[ack]))
            else:
                bot.manage_open_orders()
                assert calls == [(trade_obj.open_orders[0].order_id, PAIR)]
                assert canceled == (["3"] if case=="续撤平" else [])
                if case=="续过期":
                    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
                    bot.manage_open_orders()
                    monkeypatch.setattr(Trade, "get_open_trades", lambda: [trade_obj])
            next_pair = "A01/USDT:USDT"
            s.bids[next_pair] = s.bids[PAIR]
            ok = s.confirm_trade_entry(next_pair, "limit", .125 if case=="续档" else .07, 93.50, "PO", now, "DeepBid", "long")
            assert ok is (case in ("续单", "续未导出", "续换拍", "续换单", "续换费率", "续档"))
            assert s.reserved[PAIR, AT].principal == Fraction("6.545")
            if case == "续未导出":
                assert (root/"trades.json").read_text() == "[]"
                assert s._checked.current()
                order["order_id"] = "4"
                assert not s._checked.current()
            if case=="续换单":
                bot.manage_open_orders()
                assert not s._checked.current()
            if case=="续换费率":
                (tmp_path/".deepbid-rates").unlink()
                assert not s._checked.current()
        if case == "换费":
            rates = tmp_path/".deepbid-rates"
            assert s._checked.current()
            (root/rates.name).write_bytes(rates.read_bytes())
            changed = json.loads(rates.read_bytes())["data"]
            changed["premiumIndex"][0]["markPrice"] = "104"
            beat.save(rates, changed)
            assert not s._checked.current()
        elif case.startswith("换"):
            (root / {"换账": ".deepbid", "换库": "trades.json"}[case]).unlink()
            assert not s._checked.current()
    t = SimpleNamespace(enter_tag="DeepBid", date_entry_fill_utc=AT)
    assert s.range_exit(t, AT+4*HOUR, None) == "elapsed"


@pytest.mark.parametrize("case", ["连续", "缺根", "重叠不同", "前缀齐", "齐", "待核", "上小时"])
def test_offline_window_history(case, tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from unittest.mock import Mock
    from contextlib import contextmanager
    from queue import SimpleQueue
    from freqtrade.enums import CandleType
    from user_data.native_bid_bot import BidWindows
    end = AT + HOUR
    monkeypatch.setattr("user_data.native_bid_bot.time_ns", lambda:end.value)
    api = Mock()
    api.fapiPublicGetFundingInfo.side_effect = TimeoutError
    root = tmp_path/"risk"
    root.mkdir()
    with closing(sqlite3.connect(tmp_path/"deepbid-sim.sqlite3")) as db, db:
        db.execute("CREATE TABLE bid_accept(pair TEXT,hour INTEGER)")
        if case in ("齐", "上小时"):
            db.execute("INSERT INTO bid_accept VALUES (?,?)", (PAIR, int((end if case=="齐" else AT).timestamp())))
    grid = pd.date_range(AT-HOUR, periods=120, freq="min")
    market = pd.DataFrame(dict(close=100., open=100., low=93., volume=.2), index=grid)
    prefix = market.iloc[:-1].copy()
    if case != "前缀齐":
        prefix = prefix[["close", "open"]]
    seen = []

    @contextmanager
    def candles(hour):
        def read(pair, frame, since, kind, until_ms):
            start = pd.Timestamp(since, unit="ms", tz="UTC")
            z = market.loc[start:].rename_axis("date").reset_index()
            if frame == "1h":
                return z.head(1)
            if kind == CandleType.FUTURES:
                seen.append(start)
                if case=="重叠不同":
                    z.loc[5, "close"] = 99
                if case=="缺根":
                    z = z.drop(7)
            return z
        yield SimpleNamespace(_api=api, get_historic_ohlcv=read), {PAIR: (grid[0], prefix)}

    ready = SimpleQueue()
    BidWindows.collect(candles, end.value//1000000, [PAIR], ready, {(PAIR, AT), (PAIR, end)}, root, 60)
    assert api.fapiPublicGetFundingInfo.call_count == int(case not in ("齐", "缺根", "重叠不同"))
    _, frames = ready.get_nowait()
    assert seen == [end-MIN if case=="前缀齐" else AT]
    key = PAIR, "1m", CandleType.FUTURES
    if case in ("连续", "前缀齐", "齐", "待核", "上小时"):
        assert frames[key].set_index("date").loc[AT:, ["low","volume"]].equals(market.loc[AT:, ["low","volume"]])
    else:
        assert key not in frames and (PAIR, "1h", CandleType.FUTURES) in frames


@pytest.mark.parametrize("case", ["正常", "缺规则", "标记超时", "慢回执"])
def test_rate_batch(tmp_path, monkeypatch, case):
    from user_data import native_bid_bot as bid

    root = tmp_path / "risk"
    root.mkdir()
    hour = AT.value//1000000
    clock = [hour]
    calls = []
    def observe(ms):
        (root/".tip").write_text(str(ms))
        beat.save(root/".deepbid", dict(tip=str(ms), balance=dict(daily=dict(now=dict(ms=ms)))))
    def sleep(dt):
        clock[0] += int(dt*1000)
        if clock[0]-hour in (2000,4000):
            observe(clock[0])
    def fees():
        calls.append("fees")
        if case=="缺规则":
            raise TimeoutError
        clock[0] += 400
        return [dict(symbol="A00USDT", adjustedFundingRateCap="0.02", fundingIntervalHours=1)]
    def marks():
        calls.append("marks")
        if case=="标记超时":
            raise TimeoutError
        clock[0] += 12000 if case=="慢回执" else 600
        return [dict(symbol="A00USDT", time=clock[0], markPrice="100.", nextFundingTime=hour+3600000)]
    api = SimpleNamespace(fapiPublicGetFundingInfo=fees, fapiPublicGetPremiumIndex=marks)
    monkeypatch.setattr(bid, "time_ns", lambda: clock[0]*1000000)
    monkeypatch.setattr(bid, "sleep", sleep)
    observe(hour)
    path = tmp_path/".deepbid-rates"
    if case in ("缺规则", "标记超时"):
        with pytest.raises(TimeoutError):
            bid.BidWindows.rates(api, root, hour, 6)
    else:
        bid.BidWindows.rates(api, root, hour, 6)
    assert not (root/".deepbid-rates").exists()
    assert calls == (["fees"] if case=="缺规则" else ["fees","marks"])
    if case=="正常":
        data = bid.rate_packet(path.read_bytes())
        assert data["timing"] == [hour, hour+400, hour+400, hour+1000]
        assert data["ms"] == hour+2000 and data["tip"] == str(hour+2000)
        assert (root/".tip").read_text() == str(hour+4000)
    else:
        assert not path.exists()


@pytest.mark.parametrize("case", ["分钟", "标记", "小时", "限流", "原生", "未知"])
def test_offline_window_batch(case):
    from ccxt import RequestTimeout, RateLimitExceeded
    from contextlib import contextmanager
    from queue import SimpleQueue
    from freqtrade.enums import CandleType
    from freqtrade.exceptions import DDosProtection, TemporaryError
    from user_data.native_bid_bot import BidWindows

    pairs = ["A", "B", "C", "D"]
    grid = pd.date_range(AT-HOUR, AT+HOUR, freq="min", inclusive="left")
    calls = []

    @contextmanager
    def source(hour):
        end = pd.Timestamp(hour, unit="ms", tz="UTC")
        def read(pair, frame, since, kind, until_ms):
            calls.append((pair, frame))
            if end == AT and pair == "C":
                if case == "小时" and frame == "1h":
                    raise TemporaryError from RequestTimeout()
                if frame == "1m" and kind == CandleType.FUTURES:
                    if case == "分钟":
                        raise TimeoutError
                    if case == "限流":
                        raise DDosProtection
                    if case == "原生":
                        raise TemporaryError from RateLimitExceeded()
                    if case == "未知":
                        raise TemporaryError
                if case == "标记" and kind == CandleType.MARK:
                    raise TemporaryError from RequestTimeout()
            return pd.DataFrame(dict(date=[end-(MIN if frame == "1m" else HOUR)], open=100., close=100.))
        prefix = pd.DataFrame(dict(open=100., close=100.), index=grid[grid < end-MIN])
        yield SimpleNamespace(get_historic_ohlcv=read), {p: (grid[0], prefix) for p in pairs}

    ready = SimpleQueue()
    for at in (AT, AT+HOUR):
        calls.clear()
        hour = at.value//1000000
        BidWindows.collect(source, hour, pairs, ready, set())
        stamp, frames = ready.get_nowait()
        assert stamp == hour and ready.empty()
        halted = at == AT and case in ("限流", "原生", "未知")
        assert (("D", "1m") in calls) != halted
        assert calls[:4] == [(p, "1h") for p in pairs]
        hours = "ABD" if at == AT and case == "小时" else "ABCD"
        minutes = "ABCD" if at != AT else "" if halted else "ABD"
        assert {p for p, tf, _ in frames if tf == "1h"} == set(hours)
        assert {(p, k) for p, tf, k in frames if tf == "1m"} == {
            (p, k) for p in minutes for k in (CandleType.FUTURES, CandleType.MARK)}
        for (_, tf, _), frame in frames.items():
            assert frame.date.iloc[-1] == at-(HOUR if tf == "1h" else MIN)


def test_offline_hour_clock(strategy, tmp_path, monkeypatch):
    from contextlib import contextmanager
    from threading import Event
    from freqtrade.enums import CandleType
    from user_data import native_bid_bot as bid

    monkeypatch.setattr(bid, "time_ns", lambda: AT.value)
    started, release = Event(), Event()
    base = pd.DataFrame(dict(date=[AT-HOUR], close=[105.], volume=[10.]))
    grid = pd.date_range(AT-HOUR, AT, freq="min", inclusive="left")
    prefix = pd.DataFrame(dict(open=100., close=100.), index=grid[:-1])

    @contextmanager
    def source(hour):
        def read(pair, frame, since, kind, until_ms):
            if frame == "1h":
                return base
            started.set()
            release.wait(3)
            return pd.DataFrame(dict(date=[AT-MIN], close=[100.], open=[100.]))
        yield SimpleNamespace(get_historic_ohlcv=read), {PAIR: (grid[0], prefix)}

    s = bid.OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
    w = s._windows = bid.BidWindows(source, set(), None, None)
    pairs = [(PAIR, "1h", CandleType.FUTURES)]
    trade = SimpleNamespace(enter_tag="RangeLong", date_entry_fill_utc=AT-2*HOUR,
                            is_short=False, open_rate=100., pair=PAIR)
    w.refresh(pairs)
    try:
        assert started.wait(2)
        w.refresh(pairs)
        assert w.ohlcv(PAIR, "1h").empty and w.ohlcv(PAIR, "1m").empty
        assert s.range_exit(trade, AT, None) == "range_target"
        assert s.range_exit(trade, AT+HOUR, None) is None
    finally:
        release.set()
        w.task.join(3)
    w.refresh(pairs)
    assert w.ohlcv(PAIR, "1h").equals(base) and len(w.ohlcv(PAIR, "1m")) == 60


@pytest.mark.parametrize("error", ["RateLimitExceeded", "DDoSProtection", "PermissionDenied", "RequestTimeout"])
def test_offline_reader_scope(error):
    import asyncio
    import ccxt
    from contextlib import contextmanager
    from queue import SimpleQueue
    from freqtrade.enums import CandleType
    from freqtrade.exchange.common import retrier_async
    from freqtrade.exceptions import TemporaryError
    from user_data.native_bid_bot import BidWindows

    def path(n):
        return f"https://example.invalid/fapi/v1/{'klines' if n % 2 == 0 else 'markPriceKlines'}?p={n}"

    class Client:
        def __init__(self):
            self.calls = []

        async def fetch(self, url, page):
            self.calls.append(page)
            if page == 0:
                raise getattr(ccxt, error)()

    class Reader:
        name = "Binance"

        @retrier_async
        async def page(self, n):
            try:
                await self._api_async.fetch(path(n), n)
            except ccxt.BaseError as e:
                raise TemporaryError from e

        def get_historic_ohlcv(self, pair, frame, since, kind, until_ms):
            if frame == "1h":
                return pd.DataFrame(dict(date=[AT-HOUR]))
            async def batch():
                results = await asyncio.gather(*(self.page(i) for i in range(4)), return_exceptions=True)
                await self._api_async.fetch("https://example.invalid/fapi/v1/time", 4)
                raise results[0]
            asyncio.run(batch())

    api, other = Client(), Client()
    reader = Reader()
    reader._api_async = api

    @contextmanager
    def source(hour):
        grid = pd.date_range(AT-HOUR, AT, freq="min", inclusive="left")
        yield reader, {PAIR: (grid[0], pd.DataFrame(index=grid[:0]))}

    ready = SimpleQueue()
    BidWindows.collect(source, AT.value//1000000, [PAIR], ready, set())
    assert set(ready.get_nowait()[1]) == {(PAIR, "1h", CandleType.FUTURES)}
    assert api.calls[-1] == 4
    assert api.calls[:-1] == ([0]*5+[1,2,3] if error == "RequestTimeout" else [0])
    assert "fetch" not in vars(api)
    asyncio.run(api.fetch(path(5), 5))
    asyncio.run(other.fetch(path(6), 6))
    assert api.calls[-1] == 5 and other.calls == [6]


def test_offline_public_history(monkeypatch, tmp_path):
    import sys
    from unittest.mock import Mock
    from user_data.native_bid_bot import public_history
    from freqtrade.enums import CandleType

    cache = tmp_path/"public-minutes"
    born = AT - 30*HOUR
    hour = AT.value//1000000
    names = [f"A{i:02}USDT" for i in range(40)]
    stamp = "2040-02"
    board = {stamp: [names, [[n, stamp, "已核", str(born), str(AT-25*HOUR), "1", "1h"] for n in names],
                     dict.fromkeys(names, str(born))]}
    read = Mock(return_value=board)
    monkeypatch.setitem(sys.modules, "user_data.bid_months", SimpleNamespace(published_months=read))
    info = dict(status="TRADING", onboardDate=(born+MIN).value//1000000, symbol=names[0])
    reader = Mock(markets={PAIR: dict(info=info)})
    make = Mock(return_value=reader)
    monkeypatch.setattr("freqtrade.exchange.binance.Binance", make)
    hourly = pd.DataFrame(dict(date=[AT-HOUR], open=[100.], high=[101.], low=[99.], close=[100.], volume=[1.]))
    get = Mock(return_value=hourly)
    with public_history(hour, cache, "run") as (_, history):
        start, prefix = history[PAIR]
        assert start == born+HOUR and prefix.empty
        read.assert_called_once_with(hour, tmp_path, "run")
        client = make.call_args.args[0]
        assert client["dry_run"] and not client["exchange"]["enable_ws"]
        assert client["exchange"]["_ft_has_params"]["ohlcv_candle_limit_per_timeframe"]["1h"] == 2
        assert history.closed(PAIR, get).equals(hourly)
        get.assert_called_once_with(PAIR, "1h", hour-3600000, CandleType.FUTURES, until_ms=hour)
        history.flush_hours()
        grid = pd.date_range(start, AT, freq="min", inclusive="left")
        rows = pd.DataFrame(dict(date=grid, close=100., low=99., volume=1., open=101.))
        history.save(PAIR, {(PAIR, "1m", k): rows for k in (CandleType.FUTURES, CandleType.MARK)})
        read.return_value = {}
        with pytest.raises(ValueError):
            history[PAIR]
        read.return_value = board
    reader.close.assert_called_once()
    with public_history(hour, cache, "run") as (_, history):
        assert history.closed(PAIR, get).equals(hourly) and get.call_count == 1
        assert history[PAIR][1].equals(rows.set_index("date").iloc[:-1])
        next(cache.glob("*.json")).write_bytes(b"{}")
        with pytest.raises(KeyError):
            history[PAIR]
    read.return_value = {}
    next((tmp_path/"closed-hour").glob("*.json")).write_bytes(b"{}")
    with public_history(hour, cache, "new") as (_, history):
        assert history.closed(PAIR, get).equals(hourly) and get.call_count == 2
        with pytest.raises(ValueError):
            history[PAIR]
        read.assert_called_with(hour, tmp_path, "new")


def test_offline_read_window(tmp_path, monkeypatch):
    from user_data import native_bid_bot as bot
    root = tmp_path / "risk"
    root.mkdir()
    start = AT.value//1000000
    now = [start-1000]
    monkeypatch.setattr(bot, "time_ns", lambda: now[0]*1000000)
    limits = [dict(rateLimitType="REQUEST_WEIGHT", interval="MINUTE", intervalNum=1, limit=2400)]
    weight = bot.ReadWindow(root)
    weight.limits(limits)
    def update(offset, used):
        now[0] = start+offset
        stamp = now[0]//1000*1000
        (root/".tip").write_text("x")
        beat.save(root/".deepbid", dict(tip="x", observed=now[0]-100, until=stamp//1000+5, orders=[],
                                       balance=dict(meter=[stamp, {"x-mbx-used-weight-1m":used}])))
    update(-500, 100)
    assert not weight.take(2)
    update(43100,732)
    assert weight.take(26)
    restart = bot.ReadWindow(root)
    assert not restart.take(2)
    restart.limits(limits)
    assert not restart.take(439)
    update(51100,854)
    assert not restart.take(439)
    assert restart.take(2)
    update(52100,5)
    assert not restart.take(2)
    now[0] += 9000
    assert not restart.take(2)
    update(103100, 1170)
    assert not restart.take(26)
    update(163100, 1170)
    assert restart.take(26)


def test_offline_reader_budget(tmp_path):
    import asyncio
    from unittest.mock import AsyncMock, Mock
    from user_data.native_bid_bot import BidWindows

    client = SimpleNamespace(fetch=AsyncMock())
    reader = SimpleNamespace(_api_async=client, read_debit=Mock(return_value=False))
    with BidWindows.pages(reader):
        base = "https://example.invalid/fapi/v1/klines"
        asyncio.run(client.fetch(base+"?limit=2&interval=1h"))
        with pytest.raises(ValueError):
            asyncio.run(client.fetch(base+"?limit=499&interval=1m"))
    assert client.fetch.await_count == 1
    reader.read_debit.assert_called_once_with(2, 10)


@pytest.mark.parametrize("mode", ["续读", "首轮", "拒绝", "缺证", "旧拍"])
def test_offline_reader_rounds(tmp_path, monkeypatch, mode):
    from contextlib import contextmanager
    from queue import SimpleQueue
    from freqtrade.enums import CandleType
    from user_data import native_bid_bot as bot

    hour = AT.value//1000000
    now, events = [hour], []
    monkeypatch.setattr(bot, "time_ns", lambda: now[0]*1000000)
    pairs = (PAIR, "B/USDT:USDT")
    def observe():
        ms = now[0]
        (tmp_path/".tip").write_text("x")
        beat.save(tmp_path/".deepbid", dict(tip="x", observed=ms, balance=dict(daily=dict(now=dict(ms=ms)))))
    def sleep(dt):
        now[0] += int(dt*1000)
        if now[0]%6000 == 0 and mode!="旧拍":
            observe()
    monkeypatch.setattr(bot, "sleep", sleep)
    observe()
    def debit(cost, reserve=0):
        debit.deferred = None
        if now[0] < hour+6000 and (cost or mode=="首轮" or events[-1][1]=="1m"):
            if mode!="缺证":
                debit.deferred = hour
            return False
        return True
    def fees():
        events.append(("fee", now[0]-hour))
        if mode=="拒绝":
            raise bot.BidWindows.Refused
        return []
    api = SimpleNamespace(read_debit=debit, fapiPublicGetFundingInfo=fees, fapiPublicGetPremiumIndex=lambda:[])
    grid = pd.date_range(AT-HOUR, periods=60, freq="min")
    frame = pd.DataFrame(dict(close=100., open=100., low=95., volume=.2), index=grid)
    @contextmanager
    def source(_):
        def read(pair, tf, since, kind, until_ms):
            events.append((pair, tf))
            rows = frame.head(1) if tf=="1h" else frame.copy()
            if tf=="1m" and now[0]>hour:
                rows.loc[AT] = [42., 42., 42., 1.]
            return rows.rename_axis("date").reset_index()
        yield SimpleNamespace(_api=api, read_debit=debit, get_historic_ohlcv=read), {p:(grid[0],frame.iloc[:0]) for p in pairs}
    q, exits = SimpleQueue(), {}
    bot.BidWindows.collect(source, hour, pairs, q, (), tmp_path, 15, exits)
    assert set(exits)==set(pairs)
    assert events[:2]==[(p,"1h") for p in pairs]
    first = q.get_nowait()[1]
    if mode in ("缺证", "旧拍"):
        assert events==[(p,"1h") for p in pairs]+[(PAIR,"1m")]*2
        return
    assert (pairs[1], "1h", CandleType.FUTURES) not in first
    if mode=="首轮":
        assert not first and len(q.get_nowait()[1])==3
    frames = q.get_nowait()[1]
    assert len(frames)==6 and q.empty()
    assert all((v.date < AT).all() for v in frames.values())
    expected = [(p,"1m") for p in pairs for _ in range(2)]
    expected.insert(2 if mode=="首轮" else 4, ("fee",6000))
    if mode!="拒绝":
        expected.append(("fee",12000))
    assert events[2:]==expected


def test_local_cycle(strategy, tmp_path, monkeypatch):
    from user_data.native_bid_bot import OfflineBid

    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
    s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
    bot = object.__new__(FreqtradeBot)
    bot.config, bot.strategy = s.config, s
    bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
    s.ft_bot_start()
    s.bot_loop_start(AT)
    assert s._gate is s and not s._permitted()


def test_local_collect(tmp_path, monkeypatch):
    import test_book
    from test_deepbid_paid import delayed

    trade, api = delayed()
    monkeypatch.setattr(test_book, "exported", lambda t: t)
    end = dict(orderId=7, status="CANCELED", executedQty=".1")
    api.fapiPrivateGetOrder.return_value = end
    proof = test_book.receipt(monkeypatch, tmp_path, trade, api)
    saved = json.loads((tmp_path / "trial-2.paid").read_bytes())
    assert saved == dict(proof=proof, terminal=end)
    api.fapiPrivateGetOrder.assert_called_once_with(dict(symbol="AAVEUSDT", orderId=7))


def test_local_closed(strategy, tmp_path, monkeypatch):
    from user_data.native_bid_bot import OfflineBid

    s = OfflineBid(dict(strategy.config, user_data_dir=tmp_path, runmode=RunMode.DRY_RUN))
    bot = object.__new__(FreqtradeBot)
    bot.config, bot.strategy = s.config, s
    bot.dataprovider = s.dp = SimpleNamespace(_DataProvider__rpc=SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=bot)))
    monkeypatch.setattr(Trade, "get_open_trades", lambda: [])
    s.ft_bot_start()
    row = dict(trade_id=8, pair=PAIR, enter_tag="RangeLong", is_open=False, orders=[dict(is_open=False)])
    old = SimpleNamespace(id=8, pair=PAIR, enter_tag="RangeLong", is_open=False, close_date=AT, has_open_orders=False)
    monkeypatch.setattr(Trade, "get_trades", lambda _: [old])
    args = tmp_path, dict(orders=[], trades=[]), AT, [row], []
    assert s.paid_orders(*args) == ({}, [], {}, set(), ())
    old.has_open_orders = True
    with pytest.raises(ValueError):
        s.paid_orders(*args)


def test_same_minute_first_fill(strategy, tmp_path, monkeypatch):
    import test_book
    import test_deepbid_paid

    delayed = test_deepbid_paid.delayed
    monkeypatch.setattr(test_deepbid_paid, "delayed", lambda: delayed(18000))
    history = paid_history(tmp_path, monkeypatch)
    order, = history.orders
    stamp = test_book.START + 10000
    order.update(start=stamp, timestamp=stamp, end=test_book.START+120000,
                 bars=[(test_book.START+60000, "104", 1)])
    rule = strategy.config["撤下"]["DeepBid"]
    result = history.review(rule)
    assert result.days == 1 and result.expected == result.missed == 0
    order["bars"].clear()
    with pytest.raises(ValueError):
        history.review(rule)


def test_cold_pages_across_hours():
    from contextlib import contextmanager
    from queue import SimpleQueue
    from freqtrade.enums import CandleType as C
    from user_data.native_bid_bot import BidWindows

    index = pd.date_range(AT-16*HOUR, AT+HOUR, freq="min", inclusive="left")
    data = pd.DataFrame(dict(open=101., close=100., low=98., volume=1.), index=index)
    starts = []
    class History:
        prefix = data.iloc[:0]
        def __getitem__(self, pair):
            return index[0], self.prefix
        def save(self, pair, group):
            left = group[pair, "1m", C.FUTURES].set_index("date")
            self.prefix = left.join(group[pair, "1m", C.MARK].set_index("date"))
    history = History()
    def debit(cost, reserve):
        debit.deferred = 0 if reserve > 14 else None
        return reserve <= 14
    @contextmanager
    def source(hour):
        def read(pair, tf, since, kind, until_ms):
            start = pd.Timestamp(since, unit="ms", tz="UTC")
            if tf == "1m":
                starts.append(start)
            return data.loc[start:].head(1 if tf == "1h" else 499).rename_axis("date").reset_index()
        yield SimpleNamespace(get_historic_ohlcv=read, read_debit=debit), history
    for at, length in [(AT, 498), (AT+HOUR, 996), (AT+HOUR, 1020)]:
        ready, exits = SimpleQueue(), {}
        BidWindows.collect(source, at.value//1000000, [PAIR], ready, (), exits=exits)
        assert PAIR in exits and len(history.prefix) == length
        assert bool(ready.get_nowait()[1]) == (length == len(data))
    assert starts == [index[i] for i in (0, 498, 996) for _ in range(2)]
    assert history.prefix[data.columns].equals(data)
