"""区间进出、换版和实付停开。行情、成交和止损均为本地构造。"""
import json
import runpy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
from freqtrade.enums import RunMode
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.persistence import KeyValueStore, Order, Trade, init_db

BTC, ETH = "BTC/USDT:USDT", "ETH/USDT:USDT"
AT = datetime(2024, 5, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
LONG, SHORT = "RangeLong", "RangeShort"


def strategy(mode=RunMode.DRY_RUN):
    return runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](
        {"runmode": mode, "撤下": {side: {"天": 30, "基点": -1000, "笔": 20} for side in (LONG, SHORT)}})


def daily(close=104):
    d = pd.DataFrame(dict(date=pd.date_range(end=AT, periods=5, freq="D"), open=100.,
                          high=105., low=95., close=100., volume=1.))
    d.loc[0, ["low", "high"]] = [70, 130]  # 第四天不能进入支阻
    d.loc[2, ["low", "high"]] = [90, 110]
    d.loc[3, "close"] = close
    d.loc[4, ["low", "high", "close"]] = [50, 160, 80]  # 当日未收
    return d


def signal(day, pair=ETH, at=AT, previous=93, gap=HOUR, **bar):
    bot = strategy()
    def fetch(asset, frame):
        assert (asset, frame) == (pair, "1d")
        return day
    bot.dp = SimpleNamespace(get_pair_dataframe=fetch)
    rows = pd.DataFrame([dict(date=at-gap, open=99, high=108, low=92, close=previous, volume=1),
                         dict(date=at, open=92, high=97, low=90, close=95, volume=1) | bar])
    meta = {"pair": pair}
    return bot.populate_entry_trend(bot.populate_indicators(rows, meta), meta).iloc[-1]


def test_range_midnight():
    bot = strategy()
    bot.dp = SimpleNamespace(current_whitelist=lambda: [ETH, BTC])
    assert bot.startup_candle_count == 4
    assert set(bot.informative_pairs()) == {(ETH, "1d"), (BTC, "1d")}
    # 前一小时即便在零点才确认，也不能拿刚收完的日线改判。
    d = daily()
    assert signal(d, at=AT-HOUR).enter_long == 0
    for pair in BTC, ETH:
        row = signal(d, pair)
        assert (row.enter_long, row.enter_short, row.enter_tag) == (1, 0, LONG)
        assert (row.range_low, row.range_high) == (90, 110)
        pd.testing.assert_series_equal(row, signal(d.iloc[:-1], pair))
        # 前日收涨、收平、收跌，两边都可以开。只需三个完整日，昨日之前更早的数据不影响判断。
        for close in (104, 100, 96):
            three = daily(close).iloc[1:-1]
            assert signal(three, pair).enter_tag == LONG
            row = signal(three, pair, previous=107, open=108, low=102, high=111, close=105)
            assert (row.enter_long, row.enter_short, row.enter_tag) == (0, 1, SHORT)


@pytest.mark.parametrize("bad", ["old", "gap", "flat", "zero", "duplicate", "short", "missing"])
def test_range_not_ready(bad):
    d = daily()
    if bad == "old": d = d.drop(3)
    if bad == "gap": d = d.drop(2)
    if bad == "flat": d[["low", "high", "close"]] = 100
    if bad == "zero": d.loc[1, "volume"] = 0
    if bad == "duplicate": d = pd.concat([d, d.iloc[[2]]])
    if bad == "short": d = d.iloc[2:]
    if bad == "missing": d = None
    row = signal(d)
    assert not row.enter_long and not row.enter_short


@pytest.mark.parametrize("bar", [dict(low=90.1), dict(high=110), dict(close=90), dict(close=95.01),
                                 dict(open=95), dict(previous=95), dict(volume=0), dict(gap=2*HOUR),
                                 dict(previous=107, open=108, low=90, high=111, close=105)])
def test_range_no_confirmation(bar):
    row = signal(daily(), **bar)
    assert not row.enter_long and not row.enter_short


def trade(pair, tag=LONG, short=False, price=100, amount=.1, key="t"):
    t = Trade(pair=pair, exchange="binance", strategy="BouncePair", enter_tag=tag, is_short=short,
              is_open=True, open_date=AT, open_rate=price, amount=amount, stake_amount=price*amount,
              leverage=1., fee_open=.0005, fee_close=.0005, trading_mode="futures",
              price_precision=.01, precision_mode=4, precision_mode_price=4)
    t.orders.append(Order(ft_order_side=t.entry_side, ft_pair=pair, ft_is_open=False, ft_amount=amount,
                          ft_price=price, order_id=key, status="closed", filled=amount, average=price,
                          cost=amount*price, order_filled_date=AT))
    return t


@pytest.mark.parametrize("tag,short", [(SHORT, True), (LONG, False)])
def test_range_closed_hour_or_time(tag, short):
    bot = strategy(RunMode.BACKTEST)
    t = trade(ETH, tag, short)
    goal = 97 if short else 103
    rows = pd.DataFrame(dict(date=[AT-HOUR, AT, AT+HOUR], close=[goal, 100., goal], volume=1.))
    bot.dp = SimpleNamespace(get_analyzed_dataframe=lambda *_: (rows, None))
    assert bot.custom_exit(ETH, t, AT+2*HOUR-timedelta(seconds=1), goal) is None
    assert bot.custom_exit(ETH, t, AT+2*HOUR, goal) == bot.range_exit(t, AT+2*HOUR, rows) == "range_target"
    rows.loc[2, "volume"] = 0
    assert bot.custom_exit(ETH, t, AT+21*HOUR, 100.) is None
    bot.dp = None
    assert bot.custom_exit(ETH, t, AT+72*HOUR, 100.) == "range_timeout"


@pytest.mark.parametrize("kept", [1487.88, 1492.25])
def test_range_keep_tighter_stop(kept):
    init_db("sqlite://")
    bot = strategy(RunMode.BACKTEST)
    t = trade(ETH, LONG, price=1565.51, amount=.014)
    t.adjust_stop_loss(t.open_rate, -.05, initial=True)
    t.stop_loss = kept
    t.orders.append(Order(ft_order_side="stoploss", ft_pair=ETH, ft_is_open=True, ft_amount=.014,
                          ft_price=t.stop_loss, order_id="protected", status="open", stop_price=t.stop_loss,
                          amount=.014, remaining=.014, order_update_date=AT))
    Trade.session.add(t)
    Trade.commit()
    Trade.session.expire_all()
    t, = Trade.get_open_trades()
    Trade.stoploss_reinitialization(bot.stoploss)
    for price in 1560.82, 1648, 1560.82:
        bot.ft_stoploss_adjust(price, t, AT+HOUR, 0, 0)
    assert (bot.stoploss, t.stop_loss, t.amount) == (-.05, kept, .014)
    # 原生重查交易所条件单。假交易所只有读取和比价，任何撤单、换单都会直接失败。
    bot.config.update(runmode=RunMode.DRY_RUN, use_custom_stoploss=bot.use_custom_stoploss)
    bot.dp = SimpleNamespace(check_delisting=lambda _: None, get_analyzed_dataframe=lambda *_: (pd.DataFrame(), None))
    response = dict(id="protected", status="open", stopPrice=kept, remaining=.014)
    fake = SimpleNamespace(fetch_stoploss_order=Mock(return_value=response),
                           price_to_precision=lambda _, p, **kw: p,
                           stoploss_adjust=lambda p, order, **kw: p > order["stopPrice"])
    native = object.__new__(FreqtradeBot)
    native.strategy, native.exchange, native.config = bot, fake, bot.config
    def update(trade, oid, order, **kw):
        assert kw["stoploss_order"] and order == response
        trade.select_order_by_order_id(oid).order_update_date = AT + HOUR
    native.update_trade_state = update
    assert not native.handle_stoploss_on_exchange(t)
    fake.fetch_stoploss_order.assert_called_once_with("protected", ETH)
    assert bot.custom_exit(ETH, t, AT + HOUR, 1560.82) is None
    assert [(o.order_id, o.stop_price, o.safe_remaining) for o in t.open_sl_orders] == [("protected", kept, .014)]


@pytest.mark.parametrize("tag", ["其他", LONG, SHORT])
def test_range_pair_limit(monkeypatch, tag):
    init_db("sqlite://")
    bot = strategy(RunMode.LIVE)
    Trade.session.add(trade(ETH, tag, tag == SHORT))
    Trade.commit()
    KeyValueStore.store_value("trial." + LONG, int(AT.timestamp()))
    monkeypatch.setattr("time.time", lambda: AT.timestamp()+1)
    KeyValueStore.store_value("trial." + SHORT, int(AT.timestamp())+1)
    for side in (LONG, SHORT):
        assert bot._trial(side, BTC) and not bot._trial(side, ETH)
    monkeypatch.setattr("time.time", lambda: AT.timestamp()+30*86400)
    assert not bot._trial(LONG, BTC) and bot._trial(SHORT, BTC)


@pytest.mark.parametrize("paid,allowed", [([-.9999], True), ([-.6, -.4, 1.], False),
                                         ([.1] * 19, True), ([.1] * 20, False)])
@pytest.mark.parametrize("mode", [RunMode.LIVE, RunMode.BACKTEST])
@pytest.mark.parametrize("tag,other", [(LONG, SHORT), (SHORT, LONG)])
def test_range_stops_across_coins(tmp_path, monkeypatch, mode, paid, allowed, tag, other):
    init_db("sqlite://")
    bot = strategy(mode)
    bot.config["user_data_dir"] = tmp_path
    for side in (tag, other):
        KeyValueStore.store_value("trial." + side, int(AT.timestamp()))
    monkeypatch.setattr("time.time", lambda: AT.timestamp()+86400)
    for i, cash in enumerate(paid):
        t = trade(BTC if i % 2 else ETH, tag, tag == SHORT, key=str(i))
        t.is_open, t.close_profit_abs, t.close_date = False, cash, AT + (i+1)*HOUR
        Trade.session.add(t)
    Trade.commit()
    if mode == RunMode.LIVE:
        for t in Trade.get_trades([]):
            path, receipt = paid_row(tmp_path, t, str(t.close_profit_abs))
            path.write_text(json.dumps(receipt))
    assert bot._trial(tag, BTC) is allowed and bot._trial(other, BTC)


@pytest.mark.parametrize("pair,rate,cost,amount", [(ETH, 1565.51, 20., .014), (BTC, 60000., 100., .002)])
def test_range_full_minimum(pair, rate, cost, amount):
    spec = dict(active=True, contractSize=1, precision=dict(amount=.001),
                limits=dict(amount=dict(min=.001), cost=dict(min=cost)))
    bot = strategy()
    bot.dp = SimpleNamespace(current_whitelist=lambda: [BTC, ETH], market=lambda _: spec,
                             funding_rate=lambda _: {"markPrice": rate})
    for side in ("long", "short"):
        for leverage in (1, 2):
            stake = bot.custom_stake_amount(pair, AT, rate, cost*1.05/.95, 1000., leverage, side, entry_tag=SHORT if side == "short" else LONG)
            assert int(stake/rate*1000)/1000 == (amount if leverage == 1 else 0.)
    assert not bot.position_adjustment_enable


def test_range_no_future_gap_effect():
    # 明天的档案异常不能抹掉今天的决定。
    day = daily()
    repeated = pd.concat([day, day.iloc[[-1]]])
    pd.testing.assert_series_equal(signal(day), signal(repeated))


@pytest.mark.parametrize("short", [False, True])
def test_range_late_partial_stop(short):
    # 半成时已挂保护。余款成交而旧单未能撤下，只收紧一格，交原生换足数量。
    bot = strategy()
    t = trade(ETH, SHORT if short else LONG, short)
    t.adjust_stop_loss(100., bot.stoploss, initial=True)
    old = t.stop_loss
    t.orders.append(Order(ft_order_side="stoploss", ft_pair=ETH, ft_is_open=True, ft_amount=.05,
                          ft_price=old, order_id="partial", status="open", stop_price=old,
                          amount=.05, remaining=.05, order_update_date=AT))
    bot._ft_stop_uses_after_fill = True
    for _ in range(2):
        bot.ft_stoploss_adjust(100., t, AT, 0, 0, after_fill=True)
        assert t.stop_loss == pytest.approx(old + (-.01 if short else .01))


def paid_row(folder, t, net):
    # 与真正写回执的订单摘要对照。订单均为本机合成。
    digest = runpy.run_path("ops/research/流水.py")["order_digest"]
    orders = [dict(order_id=o.order_id, ft_order_side=o.ft_order_side, filled=o.filled) for o in t.orders]
    path = folder / "risk" / f"trial-{t.id}.json"
    path.parent.mkdir(exist_ok=True)
    return path, dict(version=1, trade_id=t.id, pair=t.pair, is_short=t.is_short, enter_tag=t.enter_tag,
                      orders=digest(dict(orders=orders)), net=net, quote="10",
                      checked_ms=int(t.close_date_utc.timestamp()*1000))


@pytest.fixture
def paid_trial(tmp_path, monkeypatch):
    init_db("sqlite://")
    bot = strategy(RunMode.LIVE)
    bot.config["user_data_dir"] = tmp_path
    KeyValueStore.store_value("trial." + LONG, int(AT.timestamp()))
    monkeypatch.setattr("time.time", lambda: AT.timestamp()+86400)
    t = trade(ETH)
    t.is_open, t.close_profit_abs, t.close_date = False, -.99951, AT+HOUR
    t.orders.append(Order(ft_order_side="stoploss", ft_pair=ETH, ft_is_open=False, ft_amount=.1,
                          ft_price=91., order_id="synthetic", status="closed", filled=.1,
                          average=91., cost=9.1, order_filled_date=t.close_date))
    Trade.session.add(t)
    Trade.commit()
    return bot, t, *paid_row(tmp_path, t, "-0.99999999")


@pytest.mark.parametrize("net,quote,allow", [
    ("-1.00000000", "10", False), ("-1.00000001", "10", False),
    ("-0.99999999", "10", True), ("-1.00000000", "10.00000001", True),
])
def test_range_settled_cash(paid_trial, net, quote, allow):
    # 原生只记到 -999.51 基点。末期资金费和入场名义按实付核，恰好到线就停。
    bot, t, path, receipt = paid_trial
    path.write_text(json.dumps(receipt | dict(net=net, quote=quote)))
    assert bot._trial(LONG, BTC) is allow
    t.close_profit_abs = -1.01
    Trade.commit()
    assert bot._trial(LONG, BTC) is allow


@pytest.mark.parametrize("bad", [
    None, "{", {}, {"version": True}, {"trade_id": True}, {"trade_id": 2}, {"pair": BTC},
    {"is_short": 1}, {"is_short": True}, {"enter_tag": "ETHBreak"}, {"orders": "different"},
    {"checked_ms": 0}, {"checked_ms": int(AT.timestamp()*1000)+86400001},
    {"net": -1}, {"net": "NaN"}, {"net": "1/2"}, {"quote": 10}, {"quote": "-10"},
    {"quote": "0"}, {"quote": "1e3"},
])
def test_range_receipt_needed_only_to_enter(paid_trial, bad):
    bot, t, path, receipt = paid_trial
    if bad is not None:
        path.write_text(bad if isinstance(bad, str) else json.dumps(receipt | bad) if bad else "{}")
    assert not bot._trial(LONG, BTC)
    assert bot.range_exit(t, AT+72*HOUR, None) == "range_timeout"
    path.write_text(json.dumps(receipt))
    assert bot._trial(LONG, BTC)
    # 迟来的条件单子笔修正了成交量，旧文件需重新对平。
    t.orders[-1].filled = .09
    Trade.commit()
    assert not bot._trial(LONG, BTC)


def test_range_rechecks_receipt_before_send(paid_trial):
    import fcntl
    bot, _, path, receipt = paid_trial
    opened = trade(BTC)
    opened.adjust_stop_loss(100, bot.stoploss, initial=True)
    bot._unread_stops = {BTC}
    bot.dp = SimpleNamespace(check_delisting=lambda _: None, get_analyzed_dataframe=lambda *_: (pd.DataFrame(), None))
    with (path.parent / ".writer").open("w+b", buffering=0) as guard, (path.parent / "journal.ndjson").open("a+b") as grant:
        fcntl.flock(grant, fcntl.LOCK_EX | fcntl.LOCK_NB)
        guard.write(b"9999999999")
        fcntl.flock(guard, fcntl.LOCK_EX)
        request = (BTC, "long", 100, .1, "market", AT+24*HOUR)
        assert not bot.confirm_trade_entry(*request, entry_tag=LONG)
        path.write_text(json.dumps(receipt))
        assert bot.confirm_trade_entry(*request, entry_tag=LONG)
        path.write_text(json.dumps(receipt | {"net": "-1"}))
        assert not bot._permitted(bot._intent)
        path.unlink()
        Trade.session.add(opened)
        Trade.commit()
        assert bot.custom_exit(BTC, opened, AT+HOUR, 94.) == "uncovered"
        assert bot.custom_exit(BTC, opened, AT+72*HOUR, 100.) == "range_timeout"


@pytest.mark.parametrize("tag,short", [(LONG, False), (SHORT, True), ("ETHBreak", False)])
@pytest.mark.parametrize("reason", ["stoploss_on_exchange", "stop_loss"])
def test_range_reentry_after_stop(tmp_path, monkeypatch, tag, short, reason):
    # 刚止损的这一根即使收回也不能复用。重启后同样按实际成交判，不按补记时间。
    init_db("sqlite://")
    bot = strategy(RunMode.LIVE)
    bot.config["user_data_dir"] = tmp_path
    for side in (LONG, SHORT):
        KeyValueStore.store_value("trial." + side, int(AT.timestamp()))
    t = trade(ETH, tag, short)
    t.is_open, t.close_date, t.exit_reason = False, AT + HOUR + timedelta(seconds=30), reason
    t.close_profit_abs = -.5
    order = Order(ft_order_side="stoploss" if reason == "stoploss_on_exchange" else t.exit_side,
                  ft_pair=ETH, ft_is_open=False, ft_amount=.1, ft_price=95., order_id="stopped",
                  status="closed", filled=.1, average=95., cost=9.5, order_filled_date=AT + HOUR)
    t.orders.append(order)
    Trade.session.add(t)
    Trade.commit()
    path, receipt = paid_row(tmp_path, t, "-0.5")
    path.write_text(json.dumps(receipt))
    tag, other = (SHORT, LONG) if short else (LONG, SHORT)
    monkeypatch.setattr("time.time", lambda: (AT+2*HOUR+timedelta(seconds=1)).timestamp())
    assert bot._trial(tag, ETH)  # 整点成交，完整的一小时可以用。
    order.order_filled_date += timedelta(milliseconds=1)
    Trade.commit()
    assert not bot._trial(tag, ETH)
    assert bot._trial(tag, BTC) and bot._trial(other, ETH)
    # 回测只用模拟成交，遵守同样的取时口径。
    sim = strategy(RunMode.BACKTEST)
    def enter(at):
        return sim.confirm_trade_entry(ETH, "short" if short else "long", 100, .1, "market", at, entry_tag=tag)
    assert not enter(AT+2*HOUR)
    assert enter(AT+3*HOUR)
    monkeypatch.setattr("time.time", lambda: (AT+3*HOUR).timestamp())
    assert bot._trial(tag, ETH)
