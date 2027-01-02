"""只用合成行情，原生回调和 FreqAI 在本机跑，不连接交易账户。"""
import json
import threading
import runpy
from freqtrade.persistence import Trade, Order, KeyValueStore, init_db
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest
from freqtrade.enums import RunMode
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.resolvers import StrategyResolver
from user_data.lead_callbacks import LeadCallbacks

PAIR = "BTC/USDT:USDT"
NOW = datetime(2027, 1, 2, 12, tzinfo=UTC)


@pytest.fixture
def bot(tmp_path):
    cfg = json.loads(Path("tests/lead_paper.json").read_bytes())
    assert cfg["dry_run"] and cfg["dry_run_wallet"] == 3000 and not cfg["exchange"].get("key")
    cfg.update(runmode=RunMode.DRY_RUN, strategy_path="user_data/strategies",
               user_data_dir=tmp_path, candle_type_def="futures")
    st = StrategyResolver.load_strategy(cfg)
    st.dp = Mock()
    st.dp.current_whitelist.return_value = [PAIR]
    st.dp.market.return_value = {
        "precision": {"price": .01, "amount": 1.}, "contractSize": 1.,
        "limits": {"cost": {"min": 5.}, "amount": {"min": 1.}, "price": {"min": .01, "max": 200.}},
        "info": {"filters": [{"filterType": "PERCENT_PRICE", "multiplierUp": "1.15", "multiplierDown": ".85"}]}}
    st.dp.get_pair_dataframe.return_value = pd.DataFrame([{"date": NOW - timedelta(minutes=1), "close": 100.}])
    st.bot_start()
    return st


def bars(n=1000, minutes=1):
    rng = np.random.default_rng(230)
    close = 100 * np.exp(rng.normal(0, .001, n).cumsum())
    idx = pd.date_range(end=NOW, periods=n + 1, freq=f"{minutes}min")[:-1]
    return pd.DataFrame(dict(date=idx, open=close, close=close,
                             high=close * 1.001, low=close * .999, volume=1.))


def book(st, change=-.01, sigma=.04, mean=100):
    score = {"&-first": -0.9, "&-rebound": .02, "&-distance": .12}
    df = pd.DataFrame([{"date": NOW - timedelta(minutes=1), "mean": mean, "sigma": sigma,
                        "change": change, "do_predict": 1, **score}])
    st.dp.get_analyzed_dataframe.return_value = df, NOW


def test_never_pull_quote_toward_spot(bot):
    book(bot)
    limit = bot.custom_entry_price(pair=PAIR, side="long", proposed_rate=100, current_time=NOW)
    assert limit == 88
    assert FreqtradeBot.get_valid_price(SimpleNamespace(config={}), limit, 100) == 98
    assert FreqtradeBot.get_valid_price(bot, limit, 100) == limit
    book(bot, change=.01)
    assert bot.custom_entry_price(pair=PAIR, side="short", proposed_rate=100, current_time=NOW)==112


def test_every_minute_and_only_closed_bars(bot):
    assert bot.timeframe == "1m"
    five = bars(1000, 5)
    bot.dp.get_pair_dataframe.return_value = five
    bot.freqai = Mock()
    bot.freqai.start.side_effect = lambda df, *_: df
    bot.freqai.dd = SimpleNamespace(history_lock=threading.Lock(), historic_data={})
    data = bars()
    first = bot.populate_indicators(data.copy(), {"pair": PAIR})
    five.loc[five.index[-12:], "close"] *= 1.5
    again = bot.populate_indicators(data.copy(), {"pair": PAIR})
    assert np.isfinite(first.sigma.iloc[-1]) and first.sigma.iloc[-1] == again.sigma.iloc[-1]
    assert first["mean"].iloc[-1] == pytest.approx(data.close.tail(60).mean())
    records = (bot.config["user_data_dir"] / "lead_quotes.jsonl").read_text().splitlines()
    assert len(records) == 1
    record = json.loads(records[0])
    assert record["decision"] == data.date.iloc[-1].isoformat() and record["pair"] == PAIR
    assert record["sigma"] == first.sigma.iloc[-1] and record["score"] is None
    assert record["score_reason"]


def test_passive_time_in_force(bot):
    assert bot.order_types["entry"] == bot.order_types["exit"] == "limit"
    assert bot.order_time_in_force == {"entry": "PO", "exit": "GTC"}
    assert bot.config["unfilledtimeout"].get("entry") is None
    assert bot.order_types["stoploss_on_exchange"]
    assert bot.order_types["stoploss_price_type"] == "mark"
    assert bot.order_types["emergency_exit"] == "market"
    assert bot.config["unfilledtimeout"]["exit_timeout_count"] == 1


@pytest.mark.parametrize("short,liquidation,target,stop", [
    (False, 92., 106., 92.4), (True, 108., 94., 107.6)])
def test_stop_is_price_distance_not_margin(bot, short, liquidation, target, stop):
    book(bot)
    trade = Mock(enter_tag="LeadLimit", is_short=short, open_rate=100, leverage=10, liquidation_price=liquidation,
                 has_open_orders=False, date_entry_fill_utc=NOW, entry_side="sell" if short else "buy",
                 amount=.1, open_sl_orders=[SimpleNamespace(safe_remaining=.1)])
    trade.get_custom_data.return_value = .04
    assert bot.config["liquidation_buffer"] == 0  # 共同模块已留出 5%
    assert bot.levels(PAIR, trade)[1] == pytest.approx(stop)
    assert LeadCallbacks.custom_exit(bot, PAIR, trade, NOW, 100, 0)
    assert bot.custom_exit_price(pair=PAIR, trade=trade, current_time=NOW, proposed_rate=100) == target
    assert not bot.check_exit_timeout(PAIR, trade, None, NOW + timedelta(minutes=239))
    assert bot.check_exit_timeout(PAIR, trade, None, NOW + timedelta(hours=4))
    trade.has_open_orders = True
    assert not LeadCallbacks.custom_exit(bot, PAIR, trade, NOW, 100, 0)


def test_leverage_and_minimum_native_stake(bot):
    assert bot.leverage(pair=PAIR, max_leverage=25) == 10
    stake = dict(pair=PAIR, min_stake=8., max_stake=3000.)
    assert LeadCallbacks.custom_stake_amount(bot, **stake, leverage=10) == 8.
    assert LeadCallbacks.custom_stake_amount(bot, **stake, leverage=5) == 0


def test_single_side_stagger_and_requote(bot):
    df = pd.DataFrame(dict(change=[-.01, .01, 0], sigma=[.04] * 3, mean=[100] * 3))
    signal = bot.populate_entry_trend(df, {"pair": PAIR})
    assert signal.enter_long.tolist() == [1, 0, 0]
    assert signal.enter_short.tolist() == [0, 1, 0]
    order = SimpleNamespace(safe_filled=0)
    def adjust():
        return bot.adjust_order_price(pair=PAIR, order=order, current_time=NOW, side="long",
                                      current_order_rate=88., is_entry=True)
    book(bot, mean=100.5)
    assert adjust() == 88
    book(bot, change=-.07, mean=90)
    assert adjust() == 88
    book(bot, change=.01)
    assert adjust() is None
    book(bot, change=-.01, mean=90)
    assert adjust() is None
    bot.dp.current_whitelist.return_value = [str(i) for i in range(40)]
    assert 0 < sum(bot.due(str(i), NOW) for i in range(40)) < 20
    assert sum(bot.due(str(i), NOW + timedelta(seconds=59)) for i in range(40)) == 40


def test_no_imaginary_prediction(bot):
    book(bot)
    assert LeadCallbacks.confirm_trade_entry(bot, pair=PAIR, side="long", amount=1, rate=88,
                                   current_time=NOW, order_type="limit")
    frame, _ = bot.dp.get_analyzed_dataframe.return_value
    frame.loc[0, "do_predict"] = 0
    assert LeadCallbacks.confirm_trade_entry(bot, pair=PAIR, side="long", amount=1, rate=88,
                                   current_time=NOW, order_type="limit")
    entries = [json.loads(s) for s in (bot.config["user_data_dir"] / "lead_scores.jsonl").read_text().splitlines()]
    assert entries[0]["score"]["first"] == -.9 and entries[1]["score"] is None


def test_real_freqai_training_and_unmatured_targets(bot):
    from freqtrade.configuration.config_validation import validate_config_schema
    from freqtrade.resolvers.freqaimodel_resolver import FreqaiModelResolver
    from freqtrade.freqai.data_kitchen import FreqaiDataKitchen
    data = bars(7500)
    data.loc[data.index[6100], "high"] *= 2
    data.loc[data.index[6050], "low"] *= .4
    result = bot.set_freqai_targets(data.copy(), {"pair": PAIR})
    labels = result[["&-first", "&-distance", "&-rebound"]]
    assert labels.tail(240).isna().all().all()
    assert labels.loc[6000, "&-first"] == -1
    cfg = bot.config
    cfg.update(datadir=cfg["user_data_dir"], config_files=[str(Path("tests/lead_paper.json").resolve())])
    cfg["exchange"]["pair_whitelist"] = [PAIR]
    validate_config_schema(cfg)
    model = FreqaiModelResolver.load_freqaimodel(cfg)
    model.live = True
    dk = FreqaiDataKitchen(cfg, live=True, pair=PAIR)
    start = int(NOW.timestamp())
    dk.set_paths(PAIR, start)
    dk.set_new_model_names(PAIR, start)
    prepared = dk.use_strategy_to_populate_indicators(
        bot, pair=PAIR, base_dataframes={"1m": data, "5m": bars(1500, 5)})
    dk.find_features(prepared)
    dk.find_labels(prepared)
    assert len(dk.training_features_list) == 10 and len(dk.label_list) == 3
    model.model = model.train(prepared.iloc[5000:-300], PAIR, dk)
    scores, mask = model.predict(prepared.tail(16), dk)
    assert scores.shape == (16, 3) and np.isfinite(scores.to_numpy()).all() and mask.sum() == 16


@pytest.mark.parametrize("short,liq,stop", [(False, 92., 92.4), (True, 108., 107.6)])
def test_native_after_fill_keeps_mark_stop_while_taking_profit(bot, short, liq, stop):
    from ccxt import TICK_SIZE
    from freqtrade.exchange.binance import Binance
    from freqtrade.persistence import Trade

    book(bot)
    trade = Trade(pair=PAIR, exchange="binance", enter_tag="LeadLimit", open_rate=100., amount=1., stake_amount=10.,
                  leverage=10., is_short=short, open_date=NOW, liquidation_price=liq,
                  price_precision=.01, precision_mode_price=TICK_SIZE, fee_open=.0002)
    trade.set_custom_data = Mock()
    trade.get_custom_data = Mock(return_value=None)
    order = SimpleNamespace(ft_order_side=trade.entry_side, safe_filled=1., order_filled_utc=NOW)
    bot.order_filled(PAIR, trade, order, NOW)
    trade.set_custom_data.assert_called_once_with("sigma", .04)
    trade.get_custom_data.return_value = .04
    trade.adjust_stop_loss(100, bot.stoploss, initial=True)
    bot.ft_stoploss_adjust(100., trade, NOW, 0., 0, after_fill=True)
    assert trade.stop_loss == pytest.approx(stop)
    assert Binance._ft_has_futures["stoploss_blocks_assets"] is False
    manager = SimpleNamespace(exchange=SimpleNamespace(get_option=Binance._ft_has_futures.get))
    assert FreqtradeBot.cancel_stoploss_on_exchange(manager, trade, allow_nonblocking=True) is trade


def test_sigma_includes_freqai_history_without_double_counting(bot):
    from user_data.lead_signal import features

    full = bars(4800, 5)
    full.loc[3100, "close"] *= 1.5
    data = bars()
    bot.dp.get_pair_dataframe.return_value = full.tail(1000)
    bot.freqai = Mock()
    bot.freqai.start.side_effect = lambda df, *_: df
    bot.freqai.dd.historic_data = {PAIR: {"5m": full.iloc[:-5]}}
    bot.freqai.dd.history_lock = threading.Lock()
    result = bot.populate_indicators(data.copy(), {"pair": PAIR})
    expected = features(data.set_index("date").close, full.set_index("date").close)
    np.testing.assert_allclose(result.sigma, expected.sigma, equal_nan=True)


@pytest.mark.parametrize("mask,value", [(0, 0.), (2, 0.), (1, np.nan), (1, None), (1, 0.)])
def test_prediction_missing_is_explained_and_never_blocks_entry(bot, mask, value):
    book(bot)
    frame, _ = bot.dp.get_analyzed_dataframe.return_value
    frame["do_predict"] = mask
    if value is None:
        del frame["&-first"]
    else:
        frame["&-first"] = value
    assert LeadCallbacks.confirm_trade_entry(bot, pair=PAIR, side="long", amount=1, rate=88,
                                   current_time=NOW, order_type="limit")
    row = json.loads((bot.config["user_data_dir"] / "lead_scores.jsonl").read_text())
    if mask == 1 and value == 0.:
        assert row["score"]["first"] == 0 and not row.get("score_reason")
    else:
        assert row["score"] is None and row["score_reason"]


@pytest.mark.parametrize("price,step,min_qty,min_cost,quantity", [
    (42910.4, .001, .001, 50., .002), (3.42, .01, .01, 5., 2.19),
    (2.5, 1., 1., 5., 3.), (90., .001, .1, 5., .1)])
def test_native_minimum_and_difference_recorded(bot, price, step, min_qty, min_cost, quantity):
    from ccxt import TICK_SIZE
    from freqtrade.enums import TradingMode
    from freqtrade.exchange.binance import Binance
    from user_data.lead_signal import minimum

    exchange = object.__new__(Binance)
    exchange._exchange_ws = None
    exchange._config = bot.config
    exchange.trading_mode = TradingMode.FUTURES
    exchange.precisionMode = TICK_SIZE
    market = bot.dp.market.return_value
    market["precision"]["amount"] = step
    market["limits"]["amount"]["min"] = min_qty
    market["limits"]["cost"]["min"] = min_cost
    exchange._markets = {PAIR: market}
    native = exchange.get_min_pair_stake_amount(PAIR, price, bot.stoploss, 10, for_entry=True)
    stake = LeadCallbacks.custom_stake_amount(bot, pair=PAIR, current_rate=price, leverage=10, min_stake=native,
                                   max_stake=3000.)
    assert stake == native and bot.stoploss == -1
    raw = stake / price * 10
    assert exchange.amount_to_contract_precision(PAIR, raw) == quantity
    size = bot.sizing(market, price, raw)
    assert size["amount"] == quantity and size["exchange_minimum"] == minimum(price, step, min_qty, min_cost)
    assert size["difference"] == pytest.approx(quantity - size["exchange_minimum"])


def test_native_clamp_and_binance_filters_are_distinct(bot):
    book(bot, change=.01, sigma=(9.3263 / 3.5 - 1) / 3, mean=3.5)
    market = bot.dp.market.return_value
    market["precision"]["price"] = .00001
    market["limits"]["price"]["min"] = .00001
    bot.dp.get_pair_dataframe.return_value["close"] = 3.48
    rate = FreqtradeBot.get_valid_price(bot, 9.3263, 3.48317)
    assert rate == pytest.approx(6.96634)
    def confirm(price):
        return LeadCallbacks.confirm_trade_entry(bot, pair=PAIR, side="short", amount=1, rate=price,
                                       current_time=NOW, order_type="limit")
    assert not confirm(rate)
    row = json.loads((bot.config["user_data_dir"] / "lead_skips.jsonl").read_text())
    assert row["reason"] == "custom_price_max_distance_ratio"
    assert row["price"] == 9.3263 and row["native_price"] == rate
    assert row["limits"]["max"] == 200. and row["limits"]["mark"] == 3.48
    assert confirm(9.3263)  # 卖出限价只受 PERCENT_PRICE 下限约束
    market["limits"]["price"]["max"] = 9.
    assert not confirm(9.3263)
    market["limits"]["price"]["max"] = 200.
    bot.dp.get_pair_dataframe.return_value["close"] = 12.
    assert not confirm(9.3263)


def test_mark_required_for_percent_filter_and_buy_price_ceiling(bot):
    book(bot)
    assert (PAIR, "1m", "mark") in bot.informative_pairs()
    mark = bot.dp.get_pair_dataframe.return_value
    def confirm():
        return LeadCallbacks.confirm_trade_entry(bot, pair=PAIR, side="long", amount=1, rate=88,
                                       current_time=NOW, order_type="limit")
    mark["date"] -= timedelta(minutes=1)
    assert not confirm()
    mark["date"] += timedelta(minutes=1)
    mark["close"] = 70.
    assert not confirm()  # 70 × 1.15 < 88
    mark["close"] = 110.
    assert confirm()  # 低于 110 × 0.85 的买单仍可挂


def test_entry_partial_gets_immediate_attention(bot):
    from freqtrade.persistence import Trade, Order

    trade = Trade(pair=PAIR, exchange="binance", amount=0., open_rate=100., leverage=10,
                  fee_open=.0002, is_short=False, open_date=NOW, is_open=True)
    order = Order(ft_order_side="buy", ft_pair=PAIR, order_id="1", ft_is_open=True, filled=.01,
                  amount=.08, remaining=.07, status="open", order_date=NOW)
    trade.orders.append(order)
    manager = Mock(strategy=bot)
    manager.exchange.get_min_pair_stake_amount.return_value = 7.5
    FreqtradeBot.handle_cancel_enter(manager, trade, dict(status="open", filled=.01), order, "timeout")
    FreqtradeBot.handle_stoploss_on_exchange(manager, trade)
    # 2026.12 未结的部分成交还没记入总额，且原生不撤低于最低金额的余单。
    assert not trade.has_open_position
    manager.exchange.cancel_order_with_result.assert_not_called()
    manager.create_stoploss_order.assert_not_called()
    assert bot.check_entry_timeout(PAIR, trade, order, NOW)


def test_no_exit_target_without_stop(bot):
    trade = Mock(is_short=False, open_rate=100., liquidation_price=92., has_open_orders=False, open_sl_orders=[],
                 date_entry_fill_utc=NOW, stoploss_or_liquidation=92.4, amount=.1)
    trade.get_custom_data.return_value = .04
    assert LeadCallbacks.custom_exit(bot, PAIR, trade, NOW, 100., 0.) != "target"


def test_missing_sigma_cannot_target_near_market(bot):
    trade = Mock(is_short=False, open_rate=100., liquidation_price=92., has_open_orders=False,
                 date_entry_fill_utc=NOW, stoploss_or_liquidation=92.4, amount=.1)
    trade.get_custom_data.return_value = None
    assert LeadCallbacks.custom_exit(bot, PAIR, trade, NOW, 100., 0.) != "target"


@pytest.fixture
def protected(tmp_path, monkeypatch):
    """原生撮合和交易库用临时目录，测试不读外部账户、行情或许可。"""
    import fcntl
    import ccxt
    from ccxt.async_support import binance
    from freqtrade.configuration import Configuration
    from freqtrade.exchange import Exchange
    from freqtrade.enums import State
    from freqtrade.persistence import Trade, PairLocks, init_db

    market = dict(id="BTCUSDT", symbol=PAIR, base="BTC", quote="USDT", settle="USDT", type="swap",
                  spot=False, swap=True, contract=True, linear=True, active=True, contractSize=1.,
                  taker=.0005, maker=.0002, precision=dict(amount=.001, price=.01),
                  limits=dict(amount=dict(min=.001, max=9000), cost=dict(min=20, max=None),
                              price=dict(min=.01, max=500000), leverage=dict(min=1, max=100)),
                  info=dict(orderTypes=["LIMIT", "MARKET", "STOP_MARKET"], filters=[]))
    async def markets(*_, **__):
        return [market]
    price = [100.]
    monkeypatch.setattr(binance, "fetch_markets", markets)
    monkeypatch.setattr(ccxt.binance, "fetch_time", lambda _: int(datetime.now(UTC).timestamp() * 1000))
    monkeypatch.setattr(Exchange, "fetch_l2_order_book", lambda *_, **__:
                        dict(bids=[[price[0], 1e6]], asks=[[price[0], 1e6]]))
    monkeypatch.setattr(Exchange, "fetch_ticker", lambda *_, **__:
                        dict(symbol=PAIR, bid=price[0], ask=price[0], last=price[0]))
    monkeypatch.setattr(Exchange, "get_funding_fees", lambda *_, **__: 0.)
    monkeypatch.setattr(Exchange, "fetch_funding_rate", lambda *_, **kw: dict(markPrice=price[0]))
    monkeypatch.setattr(Exchange, "get_max_leverage", lambda *_, **__: 25.)
    monkeypatch.setattr(Exchange, "get_maintenance_ratio_and_amt", lambda *_, **__: (.004, 0.))
    monkeypatch.setattr(Exchange, "_lev_prep", lambda *_, **__: None)
    cfg = json.loads(Path("tests/lead_paper.json").read_bytes())
    cfg.update(strategy="LeadLimit", db_url="sqlite://", 独立模拟=False,
               逐笔止损={"LeadLimit": {"杠杆": 10, "强平预留": .05}})
    cfg["freqai"]["enabled"] = False
    cfg["exchange"].update(enable_ws=False, pair_whitelist=[PAIR])
    path = tmp_path / "paper.json"
    path.write_text(json.dumps(cfg))
    init_db("sqlite://")
    PairLocks.use_db = Trade.use_db = True
    opts = dict(config=[str(path)], user_data_dir=str(tmp_path), strategy_path="user_data/strategies")
    risk = tmp_path / "risk"
    risk.mkdir()
    with (risk / ".writer").open("w+b", 0) as owner, (risk / "journal.ndjson").open("w+b") as grant:
        fcntl.flock(owner, fcntl.LOCK_EX)
        fcntl.flock(grant, fcntl.LOCK_EX)
        owner.write(b"9999999999")
        bot = FreqtradeBot(Configuration(opts, RunMode.DRY_RUN).get_config())
        bot.state = State.RUNNING
        bot.dataprovider.refresh = bot.strategy.analyze = lambda *_, **__: None
        frame = pd.DataFrame([dict(date=pd.Timestamp.now(UTC).floor("min") - timedelta(minutes=1),
                                   mean=100., sigma=.04, change=-.01, volume=1., close=100.,
                                   enter_long=1, enter_short=0, exit_long=0, exit_short=0, enter_tag="LeadLimit")])
        bot.dataprovider.get_analyzed_dataframe = lambda *_: (frame, None)
        try:
            yield bot, frame, price, risk
        finally:
            bot.cleanup()


@pytest.mark.parametrize("case", range(18))
def test_lead_native_reconciliation(protected, monkeypatch, case):
    import time
    from ops.risk.beat import publish

    bot, _, _, risk = protected
    bot.process()
    trade, = Trade.get_open_trades()
    entry, = trade.open_orders
    row = dict(bot.exchange._dry_run_open_orders[entry.order_id], status="canceled", filled=0.)
    # 使用原生的启动查单、交易库和回执格式，交易所始终是本机模拟器。
    bot.config = dict(bot.config, runmode=RunMode.LIVE, dry_run=False)
    assert bot.exchange._config["dry_run"]
    monkeypatch.setattr(bot.exchange, "fetch_order_or_stoploss_order", Mock(return_value=row))
    bot.startup_update_open_orders()
    Trade.session.remove()
    trade, = Trade.get_open_trades()
    entry, = trade.orders
    assert trade.amount == entry.filled == 0 and not entry.ft_is_open and entry.status == "canceled"
    assert trade.to_json()["orders"] == []
    orders, stops, positions, account = [], [], [], []
    if case == 2: orders.append(dict(symbol="ETHUSDT"))
    if case == 3: orders.append(dict(symbol="BTCUSDT"))
    if case == 4: stops.append(dict(symbol="BTCUSDT"))
    if case == 5: positions.append(dict(symbol="BTCUSDT", positionAmt="0.1"))
    if case == 6: account.append(dict(symbol="BTCUSDT", positionAmt="-0.1"))
    if case == 7: trade.enter_tag = "other"
    if case == 8: entry.filled = .01
    if case == 9: entry.ft_order_side = trade.exit_side
    if case == 10: entry.status = "open"
    if case == 11: bot.config["dry_run"] = True
    if case == 12: trade.amount = .1
    Trade.commit()
    observed = int(time.time() * 1000) - (60000 if case == 13 else 0)
    if case != 14:
        publish(risk, dict(observed=observed, tags={"LeadLimit"}, balance=dict(positions=account),
                           venue=(orders, stops, positions, [trade.to_json()])), 0)
    if case == 15:
        entry.ft_is_open = True
        Trade.commit()
        bot.config["exchange"] = dict(bot.config["exchange"], skip_open_order_update=True)
    if case == 16: KeyValueStore.store_value("pending.entry." + PAIR, "pending")
    history = Mock(return_value=[row])
    if case == 17:
        from freqtrade.exceptions import TemporaryError
        history.side_effect = TemporaryError("稍后再查")
    monkeypatch.setattr(bot.exchange, "fetch_orders", history)
    for name in ("create_order", "cancel_order", "create_stoploss"):
        monkeypatch.setattr(bot.exchange, name, Mock())
    if case in (0, 15, 16): bot.startup()
    else:
        bot.manage_open_orders()
        bot.manage_open_orders()
    Trade.session.remove()
    if (bool(Trade.get_open_trades()) != (case >= 3) or history.call_count != int(case < 3 or case == 17)
            or bot.exchange.create_order.called or bot.exchange.cancel_order.called or bot.exchange.create_stoploss.called):
        pytest.fail("委托核对未通过", pytrace=False)


def test_candidate_guard_entry_mark_stop_and_limit_exit(protected):
    from freqtrade.persistence import Trade
    bot, frame, price, risk = protected
    assert bot.strategy.timeframe == "1m" and bot.strategy.stoploss == -1
    assert bot.strategy.leverage(PAIR, 100) == 10
    assert bot.strategy.replay_quote(100, .04, -.01, None, .01) == (1, 88.)
    (risk / "halt").touch()
    bot.process()
    assert not Trade.get_open_trades()
    (risk / "halt").unlink()
    bot.process()
    trade, = Trade.get_open_trades()
    order, = trade.open_orders
    assert order.safe_price == 88. and trade.leverage == 10 and not trade.has_open_position
    record = json.loads((risk.parent / "lead_orders.jsonl").read_text())
    assert record["trade_id"] == trade.id and record["order_id"] == order.order_id
    assert record["amount"] == order.safe_amount
    frame["enter_long"] = 0
    price[0] = 87.99
    bot.process()
    assert trade.get_custom_data("sigma") == .04
    stop, = trade.open_sl_orders
    target, = trade.open_orders
    assert stop.safe_remaining == target.safe_remaining == trade.amount
    assert target.safe_price == pytest.approx(93.28)
    assert stop.stop_price > trade.liquidation_price
    bot.process()
    assert trade.open_sl_orders == [stop] and trade.open_orders == [target]


@pytest.mark.parametrize("uncertain", [False, True])
def test_candidate_partial_below_minimum(protected, monkeypatch, uncertain):
    from freqtrade.persistence import Trade
    bot, frame, price, risk = protected
    bot.process()
    trade, = Trade.get_open_trades()
    entry, = trade.open_orders
    row = bot.exchange._dry_run_open_orders[entry.order_id]
    row.update(filled=.01, remaining=entry.safe_amount - .01, average=88., cost=.88)
    # 原生模拟撮合把撤回时的累计成交直接置零。在边界只注入交易所的真实回执形状。
    def cancel(order_id, pair, amount):
        assert order_id == entry.order_id and pair == PAIR
        return {} if uncertain else dict(row, status="canceled")
    monkeypatch.setattr(bot.exchange, "cancel_order_with_result", cancel)
    price[0] = 90.
    frame["enter_long"] = 0
    bot.process()
    assert trade.amount == .01
    stop, = trade.open_sl_orders
    assert stop.safe_remaining == .01 and stop.stop_price > trade.liquidation_price
    if uncertain:
        assert trade.open_orders == [entry]
    else:
        assert not entry.ft_is_open
        target, = trade.open_orders
        assert target.safe_remaining == .01 and target.ft_order_side == "sell"


def test_candidate_short_restart_and_timeout(protected):
    from freqtrade.persistence import Trade
    bot, frame, price, risk = protected
    frame["enter_short"], frame["enter_long"], frame["change"] = 1, 0, .01
    bot.process()
    trade, = Trade.get_open_trades()
    assert trade.is_short and trade.open_orders[0].safe_price == 112.
    frame["enter_short"] = 0
    price[0] = 112.01
    bot.process()
    stop, = trade.open_sl_orders
    target, = trade.open_orders
    ids = stop.order_id, target.order_id
    assert stop.stop_price < trade.liquidation_price
    assert target.safe_price == 105.28 and target.ft_order_side == "buy"
    Trade.commit()
    Trade.session.remove()
    bot.exchange._dry_run_open_orders.clear()
    trade, = Trade.get_open_trades()
    frame["sigma"] = .09
    bot.process()
    assert trade.get_custom_data("sigma") == .04
    assert (trade.open_sl_orders[0].order_id, trade.open_orders[0].order_id) == ids
    entry, = trade.select_filled_orders(trade.entry_side)
    entry.order_filled_date = datetime.now(UTC) - timedelta(hours=4, seconds=1)
    Trade.commit()
    bot.process()
    assert not Trade.get_open_trades()
    assert len(trade.select_filled_orders(trade.exit_side)) == 1


def test_candidate_lost_target_reply_is_adopted_once(protected, monkeypatch):
    from freqtrade.exceptions import TemporaryError
    from freqtrade.persistence import KeyValueStore, Trade
    bot, frame, price, _ = protected
    bot.process()
    trade, = Trade.get_open_trades()
    original = bot.exchange.create_order
    history = []
    def lose_reply(**kw):
        assert kw["reduceOnly"] and kw["ordertype"] == "limit"
        row = original(**kw)
        history.append(dict(row, reduceOnly=True, clientOrderId=bot.exchange._params["newClientOrderId"]))
        raise TemporaryError("模拟回执晚到")
    monkeypatch.setattr(bot.exchange, "create_order", lose_reply)
    monkeypatch.setattr(bot.exchange, "fetch_orders", lambda *a, **kw: history)
    frame["enter_long"] = 0
    price[0] = 87.99
    bot.process()
    key = f"pending.exit.{trade.id}"
    assert KeyValueStore.get_value(key) and trade.has_open_sl_orders
    bot.process()
    bot.process()
    assert not KeyValueStore.get_value(key)
    assert len(history) == 1 and trade.open_orders[0].order_id == history[0]["id"]
    assert trade.open_sl_orders[0].safe_remaining == trade.amount


def test_candidate_partial_target_at_expiry(protected, monkeypatch):
    from freqtrade.persistence import Trade
    bot, frame, price, _ = protected
    bot.process()
    frame["enter_long"] = 0
    price[0] = 87.99
    bot.process()
    trade, = Trade.get_open_trades()
    entry, = trade.select_filled_orders(trade.entry_side)
    entry.order_filled_date = datetime.now(UTC) - timedelta(hours=4, seconds=2)
    Trade.commit()
    target, = trade.open_orders
    row = bot.exchange._dry_run_open_orders[target.order_id]
    filled = round(target.safe_amount - .01, 3)
    row.update(filled=filled, remaining=.01, average=target.safe_price, cost=filled * target.safe_price)
    original = bot.exchange.cancel_order_with_result
    def cancel(oid, pair, amount):
        return dict(row, status="canceled") if oid == target.order_id else original(oid, pair, amount)
    monkeypatch.setattr(bot.exchange, "cancel_order_with_result", cancel)
    bot.process()
    assert not Trade.get_open_trades()
    assert [o.safe_filled for o in trade.select_filled_orders(trade.exit_side)] == [filled, .01]


def test_candidate_never_exceeds_native_stake(protected):
    bot, *_ = protected
    strategy = bot.strategy
    stake = strategy.custom_stake_amount(PAIR, NOW, 88., 3., 3000., 10., "long")
    assert stake == 3.
    assert not strategy.confirm_trade_entry(PAIR, "long", 88., stake / 88. * 100, "limit", NOW,
                                             entry_tag="LeadLimit")
    assert strategy._intent is None


def test_quote_budget_per_ten_seconds(bot):
    book(bot)
    def allow(seconds):
        return LeadCallbacks.confirm_trade_entry(bot, pair=PAIR, side="long", amount=1, rate=88,
                                       current_time=NOW + timedelta(seconds=seconds), order_type="limit")
    assert sum(allow(i) for i in range(10)) == 8
    assert allow(10)


def test_standalone_paper_never_bypasses_live_permit(bot):
    bot.config["独立模拟"] = True
    assert bot._permitted(tag="LeadLimit")
    bot.config["runmode"] = RunMode.LIVE
    bot.config["dry_run"] = False
    assert not bot._permitted(tag="LeadLimit")


def test_request_slots_leave_room_for_stop_and_exit(bot):
    book(bot)
    for _ in range(16):
        bot.request_slot(NOW, consume=True)
    assert not bot.due(PAIR, NOW)
    bot.request_slot(NOW, consume=True)
    assert len(bot.requests) == 17
    assert bot.due(PAIR, NOW + timedelta(seconds=10))


BTC, ETH = "BTC/USDT:USDT", "ETH/USDT:USDT"
AT = datetime(2024, 5, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
TRIAL, OTHER = "LeadLimit", "其他策略"


def strategy(mode=RunMode.DRY_RUN):
    return runpy.run_path("user_data/strategies/LeadLimit.py")["LeadLimit"](
        {"runmode": mode, "撤下": {side: {"天": 30, "基点": -1000, "笔": 20} for side in (TRIAL, OTHER)}})


def trade(pair, tag=TRIAL, short=False, price=100, amount=.1, key="t"):
    t = Trade(pair=pair, exchange="binance", strategy="LeadLimit", enter_tag=tag, is_short=short,
              is_open=True, open_date=AT, open_rate=price, amount=amount, stake_amount=price*amount,
              leverage=1., fee_open=.0005, fee_close=.0005, trading_mode="futures",
              price_precision=.01, precision_mode=4, precision_mode_price=4)
    t.orders.append(Order(ft_order_side=t.entry_side, ft_pair=pair, ft_is_open=False, ft_amount=amount,
                          ft_price=price, order_id=key, status="closed", filled=amount, average=price,
                          cost=amount*price, order_filled_date=AT))
    return t


@pytest.mark.parametrize("tag", ["其他", TRIAL, OTHER])
def test_lead_pair_limit(monkeypatch, tag):
    init_db("sqlite://")
    bot = strategy(RunMode.LIVE)
    Trade.session.add(trade(ETH, tag, tag == OTHER))
    Trade.commit()
    KeyValueStore.store_value("trial." + TRIAL, int(AT.timestamp()))
    monkeypatch.setattr("time.time", lambda: AT.timestamp()+1)
    KeyValueStore.store_value("trial." + OTHER, int(AT.timestamp())+1)
    for side in (TRIAL, OTHER):
        assert bot._trial(side, BTC) and not bot._trial(side, ETH)
    monkeypatch.setattr("time.time", lambda: AT.timestamp()+30*86400)
    assert not bot._trial(TRIAL, BTC) and bot._trial(OTHER, BTC)


@pytest.mark.parametrize("paid,allowed", [([-.9999], True), ([-.6, -.4, 1.], False),
                                         ([.1] * 19, True), ([.1] * 20, False)])
@pytest.mark.parametrize("mode", [RunMode.LIVE, RunMode.BACKTEST])
@pytest.mark.parametrize("tag,other", [(TRIAL, OTHER), (OTHER, TRIAL)])
def test_lead_stops_across_coins(tmp_path, monkeypatch, mode, paid, allowed, tag, other):
    init_db("sqlite://")
    bot = strategy(mode)
    bot.config["user_data_dir"] = tmp_path
    for side in (tag, other):
        KeyValueStore.store_value("trial." + side, int(AT.timestamp()))
    monkeypatch.setattr("time.time", lambda: AT.timestamp()+86400)
    for i, cash in enumerate(paid):
        t = trade(BTC if i % 2 else ETH, tag, tag == OTHER, key=str(i))
        t.is_open, t.close_profit_abs, t.close_date = False, cash, AT + (i+1)*HOUR
        Trade.session.add(t)
    Trade.commit()
    if mode == RunMode.LIVE:
        for t in Trade.get_trades([]):
            path, receipt = paid_row(tmp_path, t, str(t.close_profit_abs))
            path.write_text(json.dumps(receipt))
    assert bot._trial(tag, BTC) is allowed and bot._trial(other, BTC)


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
    KeyValueStore.store_value("trial." + TRIAL, int(AT.timestamp()))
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
def test_lead_settled_cash(paid_trial, net, quote, allow):
    # 原生只记到 -999.51 基点。末期资金费和入场名义按实付核，恰好到线就停。
    bot, t, path, receipt = paid_trial
    path.write_text(json.dumps(receipt | dict(net=net, quote=quote)))
    assert bot._trial(TRIAL, BTC) is allow
    t.close_profit_abs = -1.01
    Trade.commit()
    assert bot._trial(TRIAL, BTC) is allow


@pytest.mark.parametrize("bad", [
    None, "{", {}, {"version": True}, {"trade_id": True}, {"trade_id": 2}, {"pair": BTC},
    {"is_short": 1}, {"is_short": True}, {"enter_tag": "其它策略"}, {"orders": "different"},
    {"checked_ms": 0}, {"checked_ms": int(AT.timestamp()*1000)+86400001},
    {"net": -1}, {"net": "NaN"}, {"net": "1/2"}, {"quote": 10}, {"quote": "-10"},
    {"quote": "0"}, {"quote": "1e3"},
])
def test_lead_receipt_needed_only_to_enter(paid_trial, bad):
    bot, t, path, receipt = paid_trial
    if bad is not None:
        path.write_text(bad if isinstance(bad, str) else json.dumps(receipt | bad) if bad else "{}")
    assert not bot._trial(TRIAL, BTC)
    assert bot.check_exit_timeout(ETH, t, None, AT+4*HOUR)
    path.write_text(json.dumps(receipt))
    assert bot._trial(TRIAL, BTC)
    # 迟来的条件单子笔修正了成交量，旧文件需重新对平。
    t.orders[-1].filled = .09
    Trade.commit()
    assert not bot._trial(TRIAL, BTC)


def test_lead_rechecks_receipt_before_send(paid_trial):
    import fcntl
    bot, _, path, receipt = paid_trial
    opened = trade(BTC)
    opened.adjust_stop_loss(100, -.05, initial=True)
    bot._unread_stops = {BTC}
    bot.dp = SimpleNamespace(current_whitelist=lambda: [ETH], check_delisting=lambda _: None, get_analyzed_dataframe=lambda *_: (pd.DataFrame(), None))
    with (path.parent / ".writer").open("w+b", buffering=0) as guard, (path.parent / "journal.ndjson").open("a+b") as grant:
        fcntl.flock(grant, fcntl.LOCK_EX | fcntl.LOCK_NB)
        guard.write(b"9999999999")
        fcntl.flock(guard, fcntl.LOCK_EX)
        from test_step import opening
        bot.dp.current_whitelist = lambda: [ETH]
        assert not opening(bot, AT+24*HOUR)
        path.write_text(json.dumps(receipt))
        assert opening(bot, AT+24*HOUR)
        path.write_text(json.dumps(receipt | {"net": "-1"}))
        assert not bot._permitted(bot._intent)
        path.unlink()
        Trade.session.add(opened)
        Trade.commit()
        assert bot.custom_exit(BTC, opened, AT+HOUR, 94.) == "uncovered"
        assert bot.custom_exit(BTC, opened, AT+4*HOUR, 100.) == "expiry"

@pytest.mark.parametrize("trigger", ["stop", "target", "retry"])
def test_last_order_cancelled_at_close(protected, monkeypatch, trigger):
    from freqtrade.exceptions import TemporaryError
    bot, frame, price, _ = protected
    bot.process()
    frame["enter_long"] = 0
    price[0] = 87.99
    bot.process()
    trade, = Trade.get_open_trades()
    target, = trade.open_orders
    stop, = trade.open_sl_orders
    price[0] = target.ft_price + .1 if trigger == "target" else stop.stop_price - .1
    with monkeypatch.context() as m:
        if trigger == "retry":
            m.setattr(bot.exchange, "cancel_order", Mock(side_effect=TemporaryError("没回音")))
        bot.process()
    assert not Trade.get_open_trades()
    if trigger == "retry":
        assert trade.open_orders == [target]
        Trade.commit()
        Trade.session.remove()
        bot.strategy.ft_bot_start.__func__.__globals__["_closed_times"](bot.exchange)
        trade, = Trade.get_trades().all()
    assert not trade.open_orders and not trade.open_sl_orders
    assert trade.exit_reason == ("target" if trigger == "target" else "stoploss_on_exchange")
    assert len([o for o in trade.orders if o.ft_order_side != trade.entry_side and o.safe_filled]) == 1


@pytest.mark.parametrize("short", [False, True])
def test_immediate_match_after_acceptance(protected, short, monkeypatch):
    bot, frame, price, _ = protected
    if short:
        frame["enter_short"], frame["enter_long"], frame["change"] = 1, 0, .01
    # 确认价格在簿内侧以后，下一笔成交马上扫到我方报价。
    send = bot.exchange.create_dry_run_order
    def match(*args, **kwargs):
        price[0] = 112.01 if short else 87.99
        return send(*args, **kwargs)
    monkeypatch.setattr(bot.exchange, "create_dry_run_order", match)
    bot.process()
    trade, = Trade.get_open_trades()
    assert trade.has_open_position
    stop, = trade.open_sl_orders
    target, = trade.open_orders
    assert target.safe_price == (105.28 if short else 93.28)
    assert target.ft_order_side == trade.exit_side
    assert stop.safe_remaining == target.safe_remaining == trade.amount


@pytest.mark.parametrize("case", ["expired", "hold", "gap", "trial", "renew", "paper"])
def test_pending_entry_lifecycle(protected, monkeypatch, case):
    # 只替换策略看到的时钟和运行方式，撮合、钱包、交易库全程为原生模拟。
    import time
    bot, _, price, risk = protected
    writer = risk / ".writer"
    start = int(time.time())
    now = start
    monkeypatch.setattr(time, "time", lambda: now)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now, tz)

    monkeypatch.setattr("freqtrade.freqtradebot.datetime", Clock)
    monkeypatch.setitem(bot.strategy.bot_start.__globals__, "datetime", Clock)
    if case == "paper":
        bot.strategy.config = dict(bot.strategy.config, 独立模拟=True)
    else:
        bot.strategy.config = dict(bot.strategy.config, runmode=RunMode.LIVE, dry_run=False)
    assert bot.exchange._config["dry_run"] and bot.config["dry_run"]
    writer.write_text(str(start + 12))
    days = bot.strategy.config["撤下"]["LeadLimit"]["天"]
    KeyValueStore.store_value("trial.LeadLimit", start - days * 86400 + 1 if case == "trial" else start)
    bot.process()
    trade, = Trade.get_open_trades()
    entry, = trade.open_orders
    assert entry.safe_price == 88. and not entry.safe_filled
    now += 1
    if case in ("hold", "renew", "paper"):
        writer.write_text("")
    if case == "gap":
        (risk / "continuity").touch()
    bot.process()
    if case in ("expired", "hold", "renew", "paper"):
        assert trade.open_orders == [entry]
        if case == "renew":
            writer.write_text(str(now + 12))
            now += 1
        else:
            now = start + 15
        bot.process()
    if case in ("renew", "paper"):
        assert trade.open_orders == [entry] and Trade.get_open_trades() == [trade]
        return
    price[0] = 87.99
    bot.process()
    assert not Trade.get_open_trades()
    assert bot.exchange._dry_run_open_orders[entry.order_id]["status"] == "canceled"


@pytest.mark.parametrize("case,age,cancel", [
    ("busy", 6, 0), ("slow", 15, 0), ("transfer", 59, 0), ("expired", 60, 37),
    ("halt", 1, 37), ("blocked", 1, 37), ("trial", 1, 37), ("gap", 1, 37),
])
def test_resting_orders_and_current_permit(protected, monkeypatch, case, age, cancel):
    import time
    bot, frame, _, risk = protected
    st = bot.strategy
    st.config = dict(st.config, runmode=RunMode.LIVE, dry_run=False)
    assert bot.exchange._config["dry_run"]
    now = int(time.time())
    monkeypatch.setattr(time, "time", lambda: now)
    start = now - (st.config["撤下"][TRIAL]["天"] * 86400 if case == "trial" else 1)
    KeyValueStore.store_value("trial." + TRIAL, start)
    (risk / ".guard-entry.json").write_text(json.dumps({"last": now - age, "blocked": case == "blocked"}))
    if case == "halt": (risk / "halt").touch()
    if case == "gap": (risk / "continuity").touch()
    if not cancel or case == "expired":
        (risk / ".writer").write_text("" if case != "slow" else str(now - 3))
    if case == "slow": st._quotes = now + 1
    at = datetime.fromtimestamp(now, UTC)
    pairs = [f"A{i}/USDT:USDT" for i in range(37)]
    trade, order = SimpleNamespace(enter_tag=TRIAL), SimpleNamespace(safe_filled=0)
    assert sum(st.check_entry_timeout(pair, trade, order, at) for pair in pairs) == cancel
    assert not st._permitted(tag=TRIAL, pair=PAIR, at=at)
    assert st.check_entry_timeout(PAIR, trade, SimpleNamespace(safe_filled=.1), at)


@pytest.mark.parametrize("short,rate,amount", [(False, 88., 5.785), (True, 112., 4.546)])
def test_live_size_through_native_orders(protected, short, rate, amount):
    bot, frame, price, risk = protected
    if short:
        frame["enter_short"], frame["enter_long"], frame["change"] = 1, 0, .01
    st = bot.strategy
    st.config = dict(st.config, 按权益定金额=True, max_open_trades=20, 带单名义上限={PAIR: 900})
    def equity(value):
        entry = dict(last=datetime.now(UTC).timestamp(), blocked=False, equity=str(value))
        (risk / ".guard-entry.json").write_text(json.dumps(entry))
    equity(10000)
    bot.process()
    trade, = Trade.get_open_trades()
    order, = trade.open_orders
    assert order.safe_price == rate and order.safe_amount == amount
    assert len(st.requests) == 1 and st.pair_counts[PAIR] % 10 == 1
    equity(9800)
    bot.process()
    assert trade.open_orders == [order]
    frame["enter_long"] = frame["enter_short"] = 0
    price[0] = rate + (.01 if short else -.01)
    bot.process()
    stop, = trade.open_sl_orders
    target, = trade.open_orders
    assert target.safe_remaining == stop.safe_remaining == amount


def test_amount_at_actual_send(protected, monkeypatch):
    bot, _, _, risk = protected
    st = bot.strategy
    st.config = dict(st.config, 按权益定金额=True)
    intent = PAIR, "long", datetime.now(UTC), TRIAL
    st.quotes[PAIR] = {"sizing": {"equity": "10000.00"}}
    monkeypatch.setattr(st, "lock_pair", Mock())
    assert not st._permitted(intent)
    for equity, valid in (("9900", False), ("10000", True)):
        state = dict(last=intent[2].timestamp(), blocked=False, equity=equity)
        (risk / ".guard-entry.json").write_text(json.dumps(state))
        assert st._permitted(intent) is valid
        assert st._permitted(tag=TRIAL, resting=True)


def test_order_request_meter(bot, monkeypatch):
    from requests import Request
    from ccxt import InvalidOrder
    risk = bot.config["user_data_dir"] / "risk"
    risk.mkdir()
    bot.config["runmode"] = RunMode.LIVE
    submitted = Mock()
    session = SimpleNamespace(send=submitted)
    def submit(method, path):
        return session.send(Request(method, "https://example.test/fapi/v1/" + path).prepare())
    api = SimpleNamespace(session=session, fapiPrivatePostOrder=lambda _: submit("POST", "order"))
    bot.dp._exchange = SimpleNamespace(_api=api)
    bot._permitted = Mock(return_value=True)
    monkeypatch.setattr(bot, "pair_slot", Mock(return_value=True), raising=False)
    bot.bot_start()
    def enter():
        bot._intent = (PAIR, "long", NOW, TRIAL)
        api.fapiPrivatePostOrder({})
    for method, path in [("GET", "order"), ("GET", "algoOrder"), ("POST", "leverage")]:
        submit(method, path)
    assert not bot.requests
    enter()
    submitted.side_effect = [TimeoutError(), None]
    with pytest.raises(TimeoutError): submit("DELETE", "order")
    submit("DELETE", "order")
    submitted.side_effect = None
    submit("PUT", "order")
    assert len(bot.requests) == 4
    for _ in range(12): submit("DELETE", "order")
    with pytest.raises(InvalidOrder): enter()
    bot.pair_slot.assert_called_once()
    for _ in range(2):
        submit("POST", "algoOrder")
        api.fapiPrivatePostOrder({"reduceOnly": True})
    assert len(bot.requests) == 20 and submitted.call_count == 23
    with pytest.raises(InvalidOrder): enter()


def test_pending_exit_lifecycle(protected):
    bot, frame, price, risk = protected
    bot.process()
    frame["enter_long"] = 0
    price[0] = 87.99
    bot.process()
    trade, = Trade.get_open_trades()
    target, = trade.open_orders
    stop, = trade.open_sl_orders
    (risk / "continuity").touch()
    (risk / ".writer").write_text("")
    bot.process()
    assert trade.open_orders == [target] and trade.open_sl_orders == [stop]
    price[0] = target.safe_price + .01
    bot.process()
    assert not Trade.get_open_trades() and trade.exit_reason == "target"

def test_post_only_request(protected):
    bot, _, _, _ = protected
    ex, tif = bot.exchange, bot.strategy.order_time_in_force
    live = json.loads(Path("user_data/config-production.public.json").read_bytes())
    assert tif == live["order_time_in_force"]
    params = ex._get_params("buy", "limit", 10, False, tif["entry"])
    request = ex._api.create_order_request(PAIR, "limit", "buy", 1., 88., params)
    assert request["timeInForce"] == "GTX" and tif == {"entry": "PO", "exit": "GTC"}


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("source", ["book", "candle"])
def test_passive_limits(protected, short, source):
    bot, frame, price, risk = protected
    if short:
        frame["enter_short"], frame["enter_long"], frame["change"] = 1, 0, .01
    price[0] = 112. if short else 88.
    if source == "candle":
        frame["close"] = price[0]
        price[0] = 100.
    bot.process()
    assert not Trade.get_open_trades()
    skip = json.loads((risk.parent / "lead_skips.jsonl").read_text())
    assert skip["pair"] == PAIR and skip["reason"]


@pytest.mark.parametrize("short,mark,stop", [
    (False, 96., None), (False, 98., 97.), (True, 104., None), (True, 102., 103.), (False, None, 97.)])
def test_entry_stop_price(protected, short, mark, stop, monkeypatch):
    from freqtrade.enums import ExitType
    bot, _, price, _ = protected
    bot.strategy.bot_loop_start(NOW)
    t = Trade(pair=PAIR, exchange="binance", enter_tag="LeadLimit", open_rate=100., amount=1.,
              stake_amount=10., leverage=10., is_short=short, open_date=NOW,
              liquidation_price=108. if short else 92., is_open=True,
              price_precision=.01, precision_mode_price=4, fee_open=.0002)
    t.adjust_stop_loss(100., -1., initial=True)
    Trade.session.add(t)
    Trade.commit()
    t.set_custom_data("sigma", .01)
    if mark is None:
        from freqtrade.exchange.common import retrier
        from freqtrade.exceptions import TemporaryError
        api = bot.exchange._api
        calls, original = [], api.timeout

        @retrier
        def funding_rate(pair):
            calls.append(api.timeout)
            raise TemporaryError()

        monkeypatch.setattr(bot.exchange, "fetch_funding_rate", funding_rate)
    else:
        price[0] = mark
    exit_order = Mock()
    monkeypatch.setattr(bot, "execute_trade_exit", exit_order)
    bot.create_stoploss_order(t, t.stoploss_or_liquidation)
    if mark is None:
        assert len(calls) == 1 and 0 < calls[0] <= 1000 and api.timeout == original
    if stop:
        sl, = t.open_sl_orders
        assert sl.stop_price == t.stop_loss == stop
        assert sl.safe_remaining == t.amount
        exit_order.assert_not_called()
    else:
        assert not t.open_sl_orders
        assert exit_order.call_args.args[2].exit_type == ExitType.EMERGENCY_EXIT


@pytest.mark.parametrize("minute,second,expired", [(34, 20, False), (35, 0, False), (36, 0, False), (36, 1, True)])
def test_entry_event_age(bot, minute, second, expired):
    row = SimpleNamespace(date=NOW.replace(minute=32), close=100.)
    bot.dp.get_analyzed_dataframe.return_value = pd.DataFrame([vars(row)]), NOW
    bot.dp.orderbook.return_value = {"asks": [[100., 1.]]}
    trade, order = SimpleNamespace(enter_tag="LeadLimit"), SimpleNamespace(safe_filled=0)
    at = NOW.replace(minute=minute, second=second)
    assert bot.check_entry_timeout(PAIR, trade, order, at) is expired
    assert bot.passive(PAIR, 1, 99., row, at) is not expired
    assert bot.dp.orderbook.call_count == int(not expired)
    if expired:
        assert bot.skipped[PAIR][1] == "行情超过180秒"


def test_fresh_minute_for_entry(protected):
    bot, frame, _, risk = protected
    bot.process()
    assert len(Trade.get_open_trades()) == 1
    frame["date"] -= timedelta(minutes=2)
    bot.process()
    assert not Trade.get_open_trades()
    assert json.loads((risk.parent / "lead_skips.jsonl").read_text().splitlines()[-1])["pair"] == PAIR
    frame["date"] += timedelta(minutes=2)
    frame["mean"] = 98.
    bot.process()
    trade, = Trade.get_open_trades()
    assert trade.open_orders[0].ft_price == 86.24


def test_clean_features(bot):
    five = bars(1000, 5)
    bot.freqai = Mock()
    bot.freqai.start.side_effect = lambda df, *_: df
    bot.freqai.dd = SimpleNamespace(history_lock=threading.Lock(), historic_data={})
    bot.dp.get_pair_dataframe.return_value = pd.concat([five, five.tail(2)], ignore_index=True)
    new = bot.populate_indicators(bars(), {"pair": PAIR})
    assert new.sigma.iloc[-1] > 0
    bot.dp.get_pair_dataframe.return_value = five.drop(index=907)
    bad = bot.populate_indicators(bars(), {"pair": PAIR})
    assert not bot.populate_entry_trend(bad, {"pair": PAIR})[["enter_long", "enter_short"]].iloc[-1].any()
    bot.dp.get_pair_dataframe.return_value = five
    assert bot.populate_indicators(bars(), {"pair": PAIR}).sigma.iloc[-1] == new.sigma.iloc[-1]


@pytest.mark.parametrize("problem", ["price", "record", "confirm"])
def test_entry_skip_record(bot, monkeypatch, problem):
    book(bot)
    bot._permitted = lambda **kw: True
    bot.sizing_intent = PAIR, "long", 88., 1.
    if problem == "price":
        bot.dp.market.return_value["limits"]["price"]["max"] = None
    if problem == "record":
        (bot.config["user_data_dir"] / "lead_scores.jsonl").mkdir()
    if problem == "confirm":
        monkeypatch.setattr(bot, "decision", Mock(side_effect=RuntimeError("private text")))
    assert not bot.confirm_trade_entry(PAIR, "long", 88., 1., "limit", NOW, entry_tag="LeadLimit")
    skip = json.loads((bot.config["user_data_dir"] / "lead_skips.jsonl").read_text())
    assert skip["pair"] == PAIR and skip["reason"] and "private text" not in str(skip)

@pytest.mark.parametrize("short", [False, True])
def test_native_price_exit(protected, monkeypatch, short):
    bot, frame, price, _ = protected
    frame["sigma"] = .01
    if short:
        frame["enter_short"], frame["enter_long"], frame["change"] = 1, 0, .01
    bot.process()
    frame[["enter_long", "enter_short"]] = 0
    price[0] = 107. if short else 93.
    submit = bot.exchange.create_order.__func__
    native, calls = submit.native, []
    def capture(ex, **kw):
        calls.append(kw)
        return native(ex, **kw)
    monkeypatch.setattr(submit, "native", capture)
    bot.process()
    req, = calls
    assert req["ordertype"] == "market" and req["reduceOnly"]
    assert req["side"] == ("buy" if short else "sell")
    assert not Trade.get_open_trades()


def test_requote_uses_current_minute(protected):
    bot, frame, price, risk = protected
    bot.process()
    t, = Trade.get_open_trades()
    entry, = t.open_orders
    frame["mean"], frame["close"] = 110., 96.8
    now = frame["date"].iloc[0] + timedelta(minutes=1)
    entry.order_date = now - timedelta(minutes=4)
    assert bot.strategy.adjust_order_price(PAIR, entry, "long", entry.safe_price, True, now) == entry.safe_price
    assert json.loads((risk.parent / "lead_skips.jsonl").read_text())["pair"] == PAIR
    assert entry.ft_is_open
    bot.process()
    assert not [o for t in Trade.get_open_trades() for o in t.open_orders if o.ft_price == 96.8]

def test_deferred_entry_skips_wallet_refresh(protected, monkeypatch):
    bot, _, _, _ = protected
    stake = Mock(wraps=bot.wallets.get_trade_stake_amount)
    monkeypatch.setattr(bot.wallets, "get_trade_stake_amount", stake)
    monkeypatch.setattr(bot.strategy, "due", lambda *_: False)
    bot.process()
    stake.assert_not_called()
    assert not Trade.get_open_trades()
    monkeypatch.setattr(bot.strategy, "due", lambda *_: True)
    bot.process()
    assert stake.call_count == 1 and len(Trade.get_open_trades()) == 1


def test_entry_wallet_refresh(protected, monkeypatch):
    bot, _, _, risk = protected
    refresh = Mock(wraps=bot.wallets.update)
    monkeypatch.setattr(bot.wallets, "update", refresh)
    monkeypatch.setattr(bot, "execute_entry", Mock(return_value=False))
    monkeypatch.setattr(bot.strategy, "lock_pair", Mock())
    (risk / "halt").touch()
    assert not bot.create_trade(PAIR)
    refresh.assert_not_called()
    (risk / "halt").unlink()
    key = "pending.entry." + PAIR
    KeyValueStore.store_value(key, "pending")
    assert not bot.create_trade(PAIR)
    refresh.assert_not_called()
    KeyValueStore.delete_value(key)
    bot.create_trade(PAIR)
    refresh.assert_called_once()
    bot.execute_entry.assert_called_once()
    bot.strategy.lock_pair.assert_not_called()


@pytest.mark.parametrize("short", [False, True])
def test_entry_mark_cache(protected, monkeypatch, short):
    bot, frame, _, risk = protected
    if short:
        frame["enter_long"], frame["enter_short"], frame["change"] = 0, 1, .01
    dp = bot.dataprovider
    rule = dict(filterType="PERCENT_PRICE", multiplierUp="1.15", multiplierDown=".85")
    monkeypatch.setitem(dp.market(PAIR)["info"], "filters", [rule])
    mark = frame[["date", "close"]].copy()
    old = mark.assign(date=mark.date - timedelta(minutes=1))
    cached = Mock(return_value=old)
    monkeypatch.setattr(dp, "get_pair_dataframe", cached)
    wallet = Mock(wraps=bot.wallets.update)
    book = Mock(wraps=bot.exchange.fetch_l2_order_book)
    monkeypatch.setattr(bot.wallets, "update", wallet)
    monkeypatch.setattr(bot.exchange, "fetch_l2_order_book", book)
    for _ in range(3):
        bot.process()
    assert (wallet.call_count, book.call_count) == (0, 0)
    record = json.loads((risk.parent / "lead_skips.jsonl").read_text().splitlines()[0])
    assert record["reason"] == "同分钟标记价缺失" and record["limits"]["mark"] is None
    assert record["decision"] == frame.date.iloc[-1].isoformat() and record["price"] == (112. if short else 88.)
    cached.side_effect = [mark, old]
    bot.process()
    assert wallet.call_count == 1 and not Trade.get_open_trades()
    cached.side_effect, cached.return_value = None, mark
    bot.process()
    trade, = Trade.get_open_trades()
    order, = trade.open_orders
    cached.return_value = old
    bot.process()
    assert trade.open_orders == [order]


def weight_at(root, at, used):
    root.mkdir(exist_ok=True)
    meter = [int(at.timestamp() * 1000), {"x-mbx-used-weight-1m": used}]
    (root / ".guard-beat").write_text(json.dumps({"data": {"balance": {"meter": meter}}}))


def test_exchange_minute_entry(protected, monkeypatch):
    from email.utils import format_datetime
    bot, _, _, risk = protected
    api = bot.exchange._api
    monkeypatch.setattr(api, "last_request_url", "https://fapi.binance.com/fapi/v1/order")
    wallet = Mock(wraps=bot.wallets.update)
    monkeypatch.setattr(bot.wallets, "update", wallet)
    at = NOW + timedelta(seconds=44)
    weight_at(risk, at, 2387)
    bot.process()
    wallet.assert_not_called()
    weight_at(risk, at + timedelta(seconds=16), 100)
    api.last_response_headers = {"Date": format_datetime(at + timedelta(seconds=18)), "X-MBX-USED-WEIGHT-1M": "2240"}
    bot.process()
    wallet.assert_not_called()
    api.last_response_headers = {"Date": format_datetime(at + timedelta(seconds=76)), "X-MBX-USED-WEIGHT-1M": "110"}
    bot.process()
    trade, = Trade.get_open_trades()
    weight_at(risk, at + timedelta(seconds=77), 2387)
    bot.process()
    assert trade.open_orders
    (risk / "halt").touch()
    bot.process()
    assert not Trade.get_open_trades()


def test_requote_with_reserved_capacity(protected):
    bot, frame, price, risk = protected
    at = datetime.now(UTC)
    weight_at(risk, at, 2387)
    frame["mean"] = 104.
    def adjust(filled=0):
        return bot.strategy.adjust_order_price(PAIR, SimpleNamespace(safe_filled=filled), "long", 88., True, at)
    assert adjust() == 88.
    assert adjust(.1) is None
    frame["change"] = .01
    assert adjust() is None
    frame["change"] = -.01
    frame["mean"] = 96.
    price[0] = 87.
    assert adjust() == 88.
    price[0] = 100.
    frame["date"] -= timedelta(minutes=2)
    assert adjust() == 88.
    frame["date"] += timedelta(minutes=2)
    weight_at(risk, at + timedelta(minutes=1), 100)
    assert adjust() is None


def test_shared_request_weight(bot):
    pairs = [str(i) for i in range(4)]
    bot.dp.current_whitelist.return_value = pairs
    book(bot)
    root = bot.config["user_data_dir"] / "risk"
    at = NOW + timedelta(seconds=59)
    def count():
        return sum(LeadCallbacks.confirm_trade_entry(bot, pair=p, side="long", amount=1, rate=88.,
                                                     order_type="limit", current_time=at) for p in pairs)
    weight_at(root, at, 2110)
    assert count() == 1
    at += timedelta(minutes=1)
    weight_at(root, at, 10)
    assert count() == 4
