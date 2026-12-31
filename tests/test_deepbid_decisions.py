"""合成分钟、原生报价和终态回执，全部离线。"""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import Mock

import pandas as pd
import pytest
from freqtrade.exchange import Exchange
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.strategy import IStrategy

from user_data import DeepBid
from user_data.deepbid_live import Desk, HOUR, Intent, Result, decision_key, lot, plan, review


AT = pd.Timestamp("2026-03-02 10:00", tz="UTC")
SEC = timedelta(seconds=1)
PAIR = "AAVE/USDT:USDT"
NAME = "AAVEUSDT"
CLOSE = pd.Series([99.9, 100.1]*30, index=pd.date_range(AT-HOUR, periods=60, freq="min"))
MARKET = dict(id=NAME, symbol=PAIR, active=True, linear=True, swap=True, settle="USDT", contractSize=1,
              precision=dict(price=.01,amount=.01), limits=dict(amount=dict(min=.01,max=500),
              price=dict(min=.01,max=10000), cost=dict(min=5,max=None)))


class LocalExchange:
    """直接用 Freqtrade 原生最低金额计算，只提供合成市场表。"""
    _config = {}
    get_min_pair_stake_amount = Exchange.get_min_pair_stake_amount
    _get_stake_amount_limit = Exchange._get_stake_amount_limit
    _get_stake_amount_considering_leverage = Exchange._get_stake_amount_considering_leverage
    _contracts_to_amount = Exchange._contracts_to_amount

    def get_contract_size(self, pair):
        return self.markets[pair]["contractSize"]


def prep(close=CLOSE, market=MARKET, names=(NAME,), remaining=1000):
    markets = {s:dict(market,id=s,symbol=s[:-4]+"/USDT:USDT") for s in names}
    ex = LocalExchange()
    ex.markets = {m["symbol"]:m for m in markets.values()}
    return plan(AT, {s:100-i for i,s in enumerate(names)}, dict.fromkeys(names,close), markets,
                dict.fromkeys(names,(101,'.001',AT,HOUR)), ex.get_min_pair_stake_amount, remaining,
                history={}, positions={}, other=0)


@pytest.fixture
def bid():
    return prep()[0][PAIR]


def test_closed_minute_only(bid):
    raw = D(str(DeepBid.price(CLOSE,AT)))
    assert bid.price <= raw < bid.price + D(".01")
    assert bid.stop - D(".01") < raw_stop(bid) <= bid.stop
    future = pd.concat([CLOSE,pd.Series([1,90000],index=[AT,AT+SEC])])
    assert prep(future)[0][PAIR] == bid
    for hole in (CLOSE[:-1],CLOSE.drop(CLOSE.index[4])):
        assert prep(hole)[:2] == ({},{NAME:"行情、过滤器或成本未核准"})
    with pytest.raises(ValueError):
        plan(AT+SEC,{}, {}, {}, {}, None, 100,history={},positions={},other=0)
    signals = controller(bid).signal(pd.DataFrame({"date":[AT-HOUR,AT]}), bid, AT)
    assert signals.loc[signals.enter_long == 1, "date"].tolist() == [AT-HOUR]
    assert signals.enter_tag.dropna().tolist() == ["DeepBid"]


def raw_stop(bid):
    return bid.price * D(".75")


@pytest.mark.parametrize("step",[.001,.01,.06,.1])
def test_minimum_with_native_reserve(step):
    m = dict(MARKET, precision=dict(amount=step,price=.01))
    b = prep(market=m)[0][PAIR]
    # Freqtrade 的 5% 预留、25% 止损使最低金额约为 7，原生截断后有时仍低于 5。
    native = 5 * (1.05 / .75)
    assert lot(float(b.stake)/float(b.price),b.step) == b.quantity
    assert b.margin >= 5 and b.quantity >= lot(native/float(b.price),b.step)
    smaller = b.quantity - b.step
    assert smaller * b.price < 5 or smaller < lot(native/float(b.price),b.step)


def test_all_ranked_then_cut_suffix(bid):
    names = ["ETHUSDT"] + [f"A{i:02}USDT" for i in range(41)]
    bids, skipped, cost = prep(names=names)
    assert len(bids) == 40 and not skipped
    assert list(bids)[-1] == "A39/USDT:USDT"
    one = bid.margin*D("1.2522") + bid.quantity*101*D(".001")*5
    assert cost == 40*one
    left, skipped, paid = prep(names=names,remaining=7*one)
    assert list(left) == list(bids)[:6] and paid == 6*one and len(skipped) == 34
    assert not prep(market=dict(MARKET, active=False))[0]


class Bids(Desk):
    """原生回调测试只替换持久化，实际 SQLite 另有重启用例。"""
    def __init__(self, bids, history, permit, persist):
        self.bids, self.history, self.permit, self.save = bids, history, permit, persist


def controller(bid, persist=lambda _:True):
    return Bids({bid.pair:bid},{},lambda _:True,persist)


def confirm(c,b,**kw):
    args = dict(pair=b.pair,order_type="limit",amount=float(b.stake)/float(b.price),
                rate=float(b.price), time_in_force="PO",current_time=b.hour, entry_tag="DeepBid",side="long")
    return c.confirm_trade_entry(**(args | kw))


def test_original_price_and_report(bid):
    c = controller(bid)
    price = c.custom_entry_price(PAIR,None,AT,100,"DeepBid","long")
    native = SimpleNamespace(config={})
    clamped = FreqtradeBot.get_valid_price(native,price,100)
    assert clamped != price and not confirm(c,bid,rate=clamped)
    native.config["custom_price_max_distance_ratio"] = 1
    assert FreqtradeBot.get_valid_price(native,price,100) == price
    assert c.custom_stake_amount(PAIR,AT,price,50,7,100,1,"DeepBid","long") == float(bid.stake)
    for kw in (dict(order_type="market"),dict(time_in_force="GTC"),dict(current_time=AT+HOUR),
               dict(side="short"),dict(amount=bid.quantity+bid.step),dict(amount=bid.quantity-bid.step)):
        assert not confirm(c,bid,**kw)
    assert confirm(c,bid) and not confirm(c,bid)


def test_unknown_send_restart_and_cancel(bid):
    saved = {}
    def lost(x):
        saved[x.bid.key] = x
        raise TimeoutError
    c = controller(bid,lost)
    assert not confirm(c,bid) and not confirm(c,bid)
    x, = saved.values()
    assert len(bid.key) <= 36
    later = replace(bid,hour=AT+HOUR)
    restarted = Bids({PAIR:later},saved,lambda _:True, lambda _:True)
    assert not confirm(restarted,later)
    x.receive(bid.key,"CANCELED",0,[])
    assert not confirm(restarted,later)
    assert not x.confirm_flat(".01",0) and x.confirm_flat(0,0)
    assert confirm(restarted,later)


def test_native_timeout_and_partial(bid):
    c = controller(bid)
    assert confirm(c,bid)
    c.history[bid.key].order_id="11"
    c.config = {"unfilledtimeout":{"entry":60}}
    trade = SimpleNamespace(pair=PAIR,entry_side="buy",exit_side="sell",amount=0,open_rate=float(bid.price))
    order = SimpleNamespace(ft_order_side="buy",order_id="11",filled=0,status="open",order_date_utc=AT+10*SEC)
    check = IStrategy.ft_check_timed_out
    assert not check(c,trade,order,AT+HOUR-SEC)
    assert check(c,trade,order,AT+HOUR)
    c.permit = lambda _: False
    assert check(c,trade,order,AT+SEC*20)
    c.permit = lambda _: True
    order.filled = .01
    assert check(c,trade,order,AT+SEC*20)
    # 原生会拒撤不足最低额的小部分。接入前必须核交易所终态，绝不能当成已撤。
    bot = SimpleNamespace(exchange=Mock(),strategy=SimpleNamespace(stoploss=-.25))
    bot.exchange.get_min_pair_stake_amount.return_value = 7
    assert not FreqtradeBot.handle_cancel_enter(bot,trade,{"filled":.01,"status":"open"},order,"partial")
    bot.exchange.cancel_order_with_result.assert_not_called()
    assert not c.history[bid.key].flat


def test_cancel_race_and_first_fill_clock(bid):
    x = Intent(bid)
    p = (21,AT+SEC*40,".01")
    late = (22,AT+SEC*35,".02")
    x.receive(bid.key,"PARTIALLY_FILLED",".01",[p,p])
    x.receive(bid.key,"CANCELED",".03",[p])
    assert not x.confirm_flat(0,".03")
    x.receive(bid.key,"PARTIALLY_FILLED",".01",[late])
    assert x.cumulative == D(".03") and x.first == late[1] and x.terminal
    assert not x.confirm_flat(".01",".02")
    with pytest.raises(ValueError):
        x.receive(bid.key,"CANCELED",".03",[(21,p[1],".02")])
    due = x.first + 4*HOUR
    assert x.protection(due-SEC,".03",True,None,0) == (bid.stop,D(".03"),0,"")
    assert x.protection(due,".03",True,None,".01")[2:] == (D(".02"),"elapsed")
    assert x.protection(due+SEC,".02",True,None,".02")[2] == 0
    assert x.confirm_flat(0,".03")


def test_mark_and_uncovered_and_halt(bid):
    x = Intent(bid)
    assert x.protection(AT,".01",True,bid.stop+D(".01"),0)[2] == 0
    assert x.protection(AT,".01",True,bid.stop,0)[2:] == (D(".01"),"mark")
    assert x.protection(AT+SEC,".02",True,100,0)[2] == D(".02")
    x = Intent(bid)
    assert x.protection(AT,".01",False,None,0)[2] == 0
    assert x.protection(AT+29*SEC,".01",False,None,0)[2] == 0
    assert x.protection(AT+30*SEC,".01",False,None,0)[2:] == (D(".01"),"uncovered")
    assert x.protection(AT,".04",True,None,".01",True)[2:] == (D(".03"),"halt")


def test_sixth_is_still_protected(bid):
    bids, _, _ = prep(names=[f"M{i}USDT" for i in range(7)])
    c = Bids(bids,{},lambda _:True,lambda _:True)
    rows = []
    assert all(confirm(c,b) for b in bids.values())
    for i, b in enumerate(bids.values()):
        x = c.history[b.key]
        x.receive(b.key,"FILLED",b.quantity,[(i,AT,b.quantity)])
        assert x.protection(AT,b.quantity,True,b.stop,0)[2:] == (b.quantity,"mark")
        rows.append(Result(b,AT,10,AT+HOUR,1 if i<5 else -10))
    rates, extra, missed, reasons = review(rows[::-1],{r.bid.key for r in rows},{AT.date():"-.011"},AT+24*HOUR)
    assert extra == {r.bid.key for r in rows[5:]} and not missed
    assert list(rates.values()) == [D(".1")] and reasons == {"账户单日亏过1%"}


def test_daily_notional_and_boundaries(bid):
    rows = []
    for i in range(8):
        hour = AT+i*24*HOUR
        rows.append(Result(replace(bid,hour=hour),hour,10,hour+HOUR,".2"))
    rows += [Result(replace(bid,hour=AT+HOUR),AT+HOUR,5,AT+2*HOUR,".1")]
    # 已确认的委托按客户号去重。回放给原始合约名，实盘用 Freqtrade 币对。
    assert decision_key(NAME,AT) == bid.key
    missing = decision_key("ZECUSDT",AT)
    expected = {r.bid.key for r in rows[:4]} | {missing}
    end = AT+8*24*HOUR
    rates, _, missed, reasons = review(rows,expected,{AT.date():"-.01"},end)
    assert missed == {missing} and len(rates)==8 and set(rates.values())=={D(".02")} and not reasons
    rows[-1] = replace(rows[-1],net=None)
    assert not review(rows,expected,{},end)[-1]
    rows[-1] = replace(rows[-1],net="-.1")
    rates, _, _, reasons = review(rows,expected,{},end)
    assert rates[AT.date()] == D(".1")/15
    assert not review(rows,expected,{},end-12*HOUR)[-1]
    assert reasons == {"日平均低于2%"}


def test_closed_partial_fills_cross_midnight(bid):
    at = AT + 13*HOUR
    def fill(side, ms, volume):
        return dict(time=int(at.timestamp()*1000)+ms,side=side,quoteQty=volume)
    r = Result.settled(replace(bid,hour=at), [
        fill("BUY",500,"2"),fill("BUY",600,"3"),fill("SELL",14400500,"5.14")], ".1")
    rates, _, _, _ = review([r],{r.bid.key},{},at+5*HOUR)
    assert rates == {at.date():D(".02")}


def test_first_receipt_late_and_pending_unknown(bid):
    x = Intent(bid)
    x.receive(bid.key,"PARTIALLY_FILLED",".01",[(1,AT,".01")])
    assert x.protection(AT+31*SEC,".01",False,None,None)[2:] == (0,"uncovered")
    assert x.protection(AT+32*SEC,".01",False,None,0)[2:] == (D(".01"),"uncovered")
    x = Intent(bid)
    x.receive(bid.key,"PARTIALLY_FILLED",".01",[(1,AT,".01")])
    x.protection(AT+SEC,".01",True,100,0)
    assert not x.protection(AT+HOUR,".01",False,100,0)[2]
    assert x.protection(AT+HOUR+30*SEC,".01",False,100,0)[2]


def test_recheck_entry_permission_at_send(bid):
    state = []
    c = controller(bid,lambda _:state.append(bid.key) is None)
    c.permit = lambda _:not state
    assert not confirm(c,bid) and not confirm(c,bid)
    assert state == [bid.key]


def test_strategy_scan():
    # 部署会带上共用模块，策略解析器不得识别出第二个策略。
    from pathlib import Path
    from freqtrade.resolvers import StrategyResolver
    path = Path(__file__).resolve().parents[1]/"user_data/strategies/BouncePair.py"
    assert [c[0].__name__ for c in StrategyResolver._get_valid_object(path,None,enum_failed=True)] == ["BouncePair"]


def adapter():
    """只构造请求，发单通道是替身。"""
    import ccxt

    class Adapter(LocalExchange):
        create_order = Exchange.create_order
        _get_params = Exchange._get_params
        _order_needs_price = Exchange._order_needs_price
        _amount_to_contracts = Exchange._amount_to_contracts
        amount_to_precision = Exchange.amount_to_precision
        price_to_precision = Exchange.price_to_precision
        get_precision_amount = Exchange.get_precision_amount
        get_precision_price = Exchange.get_precision_price
        precisionMode = precision_mode_price = ccxt.TICK_SIZE

    ex = Adapter()
    ex.markets = {PAIR:MARKET}
    ex._config = {"dry_run":False}
    ex._ft_has = {}
    ex._params, ex._api, ex._lev_prep = {}, Mock(), Mock()
    ex.get_max_leverage = lambda *_:1
    ex.get_max_pair_stake_amount = lambda *_:100
    api = ccxt.binanceusdm()
    api.set_markets([dict(MARKET,base="AAVE",quote="USDT",spot=False,type="swap",contract=True,
                          inverse=False,option=False,info={"orderTypes":["LIMIT","MARKET"]})])
    body = {}
    def capture(*args):
        body.update(api.create_order_request(*args))
        raise Captured
    ex._api.create_order.side_effect = capture
    return ex, body


class Captured(Exception):
    pass


def test_native_entry_payload(monkeypatch,bid):
    """FreqtradeBot → 原生报价、钱包、精度 → CCXT 构造请求。拦在签名和发送之前。"""
    from freqtrade.enums import TradingMode
    from freqtrade.wallets import Wallets

    class Desk:
        execute_entry = getattr(FreqtradeBot.execute_entry,"native",FreqtradeBot.execute_entry)
        get_valid_enter_price_and_stake = FreqtradeBot.get_valid_enter_price_and_stake
        get_valid_price = FreqtradeBot.get_valid_price
        trading_mode = TradingMode.FUTURES

    monkeypatch.setattr("freqtrade.freqtradebot.datetime",SimpleNamespace(now=lambda tz:AT))
    desk = Desk()
    desk.config = {"custom_price_max_distance_ratio":1}
    desk.exchange, body = adapter()
    ex = desk.exchange
    desk.wallets = Mock()
    desk.wallets.get_available_stake_amount.return_value = 100
    desk.wallets.validate_stake_amount = Wallets.validate_stake_amount.__get__(desk.wallets)
    saved = {}
    def bind(x):
        saved[x.bid.key] = x
        ex._params["newClientOrderId"] = x.bid.key
        return True
    desk.strategy = controller(bid,bind)
    desk.strategy.order_types = {"entry":"limit"}
    desk.strategy.order_time_in_force = {"entry":"PO"}
    desk.strategy.stoploss = -.25
    with pytest.raises(Captured):
        desk.execute_entry(PAIR,50,100,enter_tag="DeepBid",leverage_=1)
    assert body["newClientOrderId"] == bid.key and bid.key in saved
    assert (body["symbol"],body["side"],body["type"],body["timeInForce"]) == (NAME,"BUY","LIMIT","GTX")
    assert D(body["quantity"]) == bid.quantity and D(body["price"]) == bid.price
    ex._lev_prep.assert_called_once_with(PAIR,1,"buy",accept_fail=False)
    assert not desk.execute_entry(PAIR,50,100,enter_tag="DeepBid",leverage_=1)
    ex._api.create_order.assert_called_once()


def test_cross_hour_budget():
    # 每币 P=100，q=0.6。保证金 60，止损 15.132。只扣旧仓的止损会误放第二单。
    names = [NAME, "BTCUSDT"]
    markets = {s:dict(MARKET,id=s,symbol=s[:-4]+"/USDT:USDT",precision=dict(price=.01,amount=.1),
                      limits=MARKET["limits"] | {"amount":dict(min=.6,max=2)}) for s in names}
    ex = LocalExchange()
    ex.markets = {m["symbol"]:m for m in markets.values()}
    def batch(cap, intent=None, position=0, exited=0, other=0):
        h = {intent.bid.key:intent} if intent else {}
        pos = {k:(position,exited) for k in h}
        return plan(AT,dict(zip(names,(2,1))),dict.fromkeys(names,CLOSE*0+100),markets,
                    dict.fromkeys(names,(101,0,AT,HOUR)),ex.get_min_pair_stake_amount,cap,
                    history=h, positions=pos, other=other)
    bids, _, total = batch(151)
    assert total == D("150.264") and len(bids)==2
    old = replace(bids[PAIR],hour=AT-HOUR)
    assert old.margin == 60 and old.reserve(101,0,AT,HOUR) == D("75.132")
    full = Intent(old)
    full.receive(old.key,"FILLED",".6",[(1,AT-SEC,".6")])
    full.protection(AT,".6",True,101,0)
    for cap in (100,"150.264"):
        offers, _, cost = batch(cap,full,".6")
        assert not offers and cost==D("75.132")
    assert list(batch(151,full,".6")[0]) == ["BTC/USDT:USDT"]
    assert not batch(151,full,".6",other=1)[0]
    assert not batch(200,full,".5")[0]  # 余仓对不上
    assert not batch(200,full,".6",other=None)[0]
    partial = Intent(old)
    assert not batch(100,partial)[0]  # 挂单撤单未确认
    partial.receive(old.key,"PARTIALLY_FILLED",".2",[(2,AT-SEC,".2")])
    partial.protection(AT,".2",True,101,0)
    assert batch(100,partial,".2")[2] == D("75.132")  # 已成 .2 + 仍可成 .4
    assert batch(130,partial,".1",".1")[2] == D("62.61")
    partial.receive(old.key,"CANCELED",".2",[])
    assert batch(101,partial,".2")[2] == D("100.176")  # 25.044 + 75.132


@pytest.mark.parametrize("mark,rejected,reason",[(74,False,"mark"),(75,False,"mark"),(76,True,"rejected")])
def test_immediate_reduce_only_on_stop_failure(bid,mark,rejected,reason):
    b = replace(bid,price=D(100),stop=D(75),quantity=D(1))
    x = Intent(b)
    x.receive(b.key,"FILLED",1,[(5,AT,1)])
    action = x.protection(AT,1,False,mark,0,rejected=rejected)
    assert action[2:] == (1,reason)
    ex, body = adapter()
    with pytest.raises(Captured):
        ex.create_order(pair=PAIR,rate=mark,leverage=1,**action.exit_request())
    assert (body["symbol"],body["side"],body["type"],body["reduceOnly"]) == (NAME,"SELL","MARKET",True)
    assert D(body["quantity"]) == 1 and "price" not in body
    assert x.protection(AT+SEC,1,False,90,".4").exit_request()["amount"] == .6
    assert x.protection(AT+SEC,1,False,90,1).exit_request() is None


def test_unanswered_stop_holds_every_pair_and_uses_first_fill(bid):
    other = replace(bid,pair="BTC/USDT:USDT")
    x = Intent(bid)
    c = controller(other)
    c.history[bid.key] = x
    x.receive(bid.key,"PARTIALLY_FILLED",".01",[(1,AT,".01")])
    assert not confirm(c,other)
    for delay in (5,29):
        assert x.protection(AT+delay*SEC,".01",False,100,0,unanswered="stop-1")[2] == 0
        assert x.query_stop=="stop-1" and not confirm(c,other)
    assert x.protection(AT+30*SEC,".01",False,100,0)[2:] == (D(".01"),"uncovered")
    assert not confirm(c,other)
    x.receive(bid.key,"CANCELED",".01",[])
    assert x.confirm_flat(0,".01") and confirm(c,other)
    x = Intent(bid)
    c = controller(other)
    c.history[bid.key] = x
    x.receive(bid.key,"FILLED",bid.quantity,[(1,AT,bid.quantity)])
    x.protection(AT+SEC,bid.quantity,False,100,0,unanswered="stop-2")
    x.protection(AT+29*SEC,bid.quantity,True,100,0)
    assert not x.query_stop and confirm(c,other)


def test_late_fill_after_partial_cover(bid):
    x = Intent(bid)
    x.receive(bid.key,"PARTIALLY_FILLED",".01",[(1,AT,".01")])
    x.protection(AT+SEC,".01",True,100,0)
    x.receive(bid.key,"CANCELED",".02",[(2,AT+10*SEC,".01")])
    assert x.protection(AT+40*SEC,".02",False,100,0)[2:] == (D(".02"),"uncovered")

def test_miss_ratio_and_daily_loss_are_independent(bid):
    orders = [replace(bid, pair=f"C{i}/USDT:USDT") for i in range(30)]
    expected = {b.key for b in orders}
    rows = [Result(b, AT, 10, AT+HOUR, 1) for b in orders[:24]]
    assert not review(rows, expected, {}, AT+HOUR)[-1]
    assert review(rows[:-1], expected, {AT.date():"-.011"}, AT+HOUR)[-1] == {"漏成超过两成","账户单日亏过1%"}
