"""只用合成行情、只读假回执和原生 Freqtrade 的最低金额计算。"""
from datetime import timedelta
from decimal import Decimal as D
from types import SimpleNamespace

import pandas as pd
import pytest
from freqtrade.exchange import Exchange

from user_data.deepbid_feed import Account, Market, Feed, month_board
from user_data.deepbid_live import Intent

AT = pd.Timestamp("2030-04-01",tz="UTC")
MS = int(AT.timestamp()*1000)
S = "A00USDT"
PAIR = "A00/USDT:USDT"
SYMS = [f"A{i:02}USDT" for i in range(41)]
SEC = timedelta(seconds=1)


class Native:
    _config = {}
    get_min_pair_stake_amount = Exchange.get_min_pair_stake_amount
    _get_stake_amount_limit = Exchange._get_stake_amount_limit
    _get_stake_amount_considering_leverage = Exchange._get_stake_amount_considering_leverage
    _contracts_to_amount = Exchange._contracts_to_amount

    def get_contract_size(self,pair):
        return 1


@pytest.fixture
def env():
    # 3 月 31 日 22:00 UTC 新上市。最后一小时有记录，整点后数据不可进入信号。
    names = SYMS+["ETHUSDT"]
    rows = [[s,"2030-03","已核","","",1000 if s=="ETHUSDT" else 100-i,""] for i,s in enumerate(names)]
    warm = dict.fromkeys(names,AT-timedelta(hours=2))
    reported = SimpleNamespace(now=AT,allowed=True,miss=None,mark="101",due=MS+3600000,cap=".001")
    def book(month):
        assert month=="2030-03"
        return names,rows,warm
    def bars(name,kind,a,b):
        starts = list(pd.date_range(a,b,freq="min",inclusive="left").as_unit("ms").asi8)
        if reported.miss==name:
            starts.pop(2)
        low = "98" if kind=="klines" else "88"
        return [[t,100,101,low,100+(i%2)*.01,1,t+59999] for i,t in enumerate(starts)]
    def rates():
        return (AT,[dict(symbol=s,adjustedFundingRateCap=reported.cap,fundingIntervalHours=4) for s in names],
                [dict(symbol=s,time=MS,nextFundingTime=reported.due,markPrice=reported.mark) for s in names])
    market = Market(book,bars,rates,lambda:reported.now)
    balance = dict(positions=[],availableBalance="1000",totalMarginBalance="1000",
                   totalWalletBalance="1000",multiAssetsMargin=False)
    nav = dict(locked=False,sure=True,shares="1000",wallet="1000",ms=MS,value="1",peak="1",held={})
    account = Account(AT,balance,[],[],[],[],{},dict.fromkeys(SYMS,True),nav,dict(nav),{},False)
    ex = Native()
    ex.markets = {}
    for s in SYMS:
        pair = s[:-4]+"/USDT:USDT"
        ex.markets[pair] = dict(id=s,symbol=pair,active=True,linear=True,swap=True,settle="USDT",contractSize=1,
                                precision=dict(price=.01,amount=.01),limits=dict(amount=dict(min=.01,max=999),
                                price=dict(min=.01,max=10000),cost=dict(min=5,max=None)))
    reported.account = account
    reported.feed = Feed(market,lambda:reported.account,lambda:reported.allowed,ex,ex.markets)
    return reported


def test_board_and_market(env):
    f = env.feed
    turnover, closes, funding = f.hour(AT)
    assert list(closes)==SYMS[:40] and turnover["ETHUSDT"]==1000
    assert closes[S].index[-1]==AT-60*SEC and len(closes[S])==120
    assert funding[S]==(101,D(".001"),AT+3600*SEC,14400*SEC)
    bars = f.minute("DROPUSDT",AT-2*60*SEC,AT)
    assert bars.to_numpy().tolist()==[[98.,1.,88.],[98.,1.,88.]]
    with pytest.raises(ValueError):
        f.minute(S,AT,AT+60*SEC)
    with pytest.raises(ValueError):
        f.prices(AT+3600*SEC)
    names,rows,_ = f.market.book("2030-03")
    for wrong in (rows[:-1],rows+[rows[0]],rows[:4]):
        with pytest.raises(ValueError):
            month_board("2030-03",names,wrong)


def test_missing_minute_and_restricted(env):
    env.miss = S
    env.account.limits[SYMS[1]] = False
    env.feed.pairs = frozenset([PAIR,"A01/USDT:USDT","A02/USDT:USDT"])
    bids,skips,_ = env.feed.plan(AT,{})
    assert list(bids)==["A02/USDT:USDT"] and len(skips)==39
    with pytest.raises(ValueError):
        env.feed.minute(S,AT-3*60*SEC,AT)


def test_budget_projection_and_permit(env):
    f = env.feed
    bids,skipped,cost = f.plan(AT,{})
    first = bids[PAIR]
    rates = f.hour(AT)[2][S]
    need = first.reserve(*rates)
    assert 1<len(bids)<40 and len(bids)+len(skipped)==40
    assert cost==sum(b.reserve(*rates) for b in bids.values())
    assert cost<200<=cost+need and f.permit(AT,first,{})
    env.account.balance["availableBalance"]=str(need)
    assert not f.permit(AT,first,{})  # 等于余量也不放
    env.account.balance["availableBalance"]="1000"
    env.account.nav["peak"]="1.249"
    assert not f.permit(AT,first,{})
    env.account.nav["peak"]="1"
    env.allowed=False
    assert not f.plan(AT,{})[0] and not f.permit(AT,first,{})


@pytest.mark.parametrize("why",["缺费率","时钟","已交收","缺许可","锁","断档","转出未核","逐仓","库外单","未知仓位","名单过期"])
def test_unknown_is_not_entry_permission(env,why):
    f = env.feed
    b = f.plan(AT,{})[0][PAIR]
    a = env.account
    if why=="缺费率": env.cap=None
    if why=="时钟": env.now=AT+13*SEC
    if why=="已交收": env.due=MS
    if why=="缺许可": env.allowed=False
    if why=="锁": a.nav["locked"]=True
    if why=="断档": a.nav["sure"]=False
    if why=="转出未核": a.balance["totalWalletBalance"]="900"
    if why=="逐仓": a.balance["multiAssetsMargin"]=True
    if why=="库外单": a.orders.append(dict(symbol="DOGEUSDT"))
    if why=="未知仓位": a.positions.append(dict(symbol=S,positionAmt=".01"))
    if why=="名单过期": f.pairs=frozenset()
    assert not f.permit(env.now,b,{})


def pending(env):
    f,a = env.feed,env.account
    b = f.plan(AT,{})[0][PAIR]
    x = Intent(b)
    a.orders.append(dict(symbol=S,side="BUY",orderId=17,clientOrderId=b.key,type="LIMIT",timeInForce="GTX",
                         reduceOnly=False,status="NEW",price=str(b.price),origQty=str(b.quantity),executedQty="0"))
    a.exited[b.key]="0"
    a.trades.append(dict(pair=PAIR,amount=b.quantity,is_short=False,leverage=1,enter_tag="DeepBid",
                         orders=[dict(order_id="17",is_open=True)]))
    return b,x


def test_pending_not_charged_twice(env):
    f,a = env.feed,env.account
    b,x = pending(env)
    h = {b.key:x}
    assert f.permit(AT,b,h)
    assert PAIR not in f.plan(AT,h)[0]
    a.orders[0]["clientOrderId"]="another"
    assert not f.permit(AT,b,h) and not f.plan(AT,h)[0]


def test_partial_and_protection_independent(env):
    f,a = env.feed,env.account
    b,x = pending(env)
    x.receive(b.key,"PARTIALLY_FILLED",".02",[("a",AT,".02")])
    a.orders[0].update(status="PARTIALLY_FILLED",executedQty=".02")
    a.trades[0]["amount"]=".02"
    a.balance["positions"]=[dict(symbol=S,isolated=True,positionAmt=".02")]
    a.positions.append(dict(symbol=S,positionSide="BOTH",positionAmt=".02",markPrice="101"))
    a.nav["held"][S]=".02"
    a.stops.append(dict(symbol=S,algoId=19,side="SELL",orderType="STOP_MARKET",workingType="MARK_PRICE",
                        reduceOnly=True,algoStatus="NEW",triggerPrice=str(b.stop),quantity=".02"))
    a.trades[0]["orders"].append(dict(order_id="19",is_open=True))
    state = f.state(AT,x)
    assert state["matched"] and state["covered"] and state["position"]==D(".02")
    x.protection(AT,D(".02"),True,101,0)
    bids,_,cost = f.plan(AT,{b.key:x})
    assert PAIR not in bids and bids
    rates = f.hour(AT)[2][S]
    assert cost==b.reserve(*rates)+sum(other.reserve(*rates) for other in bids.values())
    assert not f.permit(AT,b,{b.key:x})
    a.stops[0]["triggerPrice"]=str(b.stop-D(".01"))
    assert not f.state(AT,x)["covered"] and not f.plan(AT,{b.key:x})[0]
    a.orders.append(dict(symbol=S,type="MARKET",side="SELL",orderId=31,reduceOnly=True,status="NEW",
                         origQty=".015",executedQty=".005"))
    a.orders.append(dict(symbol="DOGEUSDT"))
    env.allowed=False
    a.nav.clear()
    assert f.state(AT,x)["pending"]==D(".01")
    assert f.state(AT,x)["mark"]==101


def test_nav_requires_utc_base(env):
    assert env.feed.nav(AT)==(1,1)
    env.account.day["ms"]=MS-1
    with pytest.raises(ValueError):
        env.feed.nav(AT)


def test_quota_quantitative_lock_and_slot():
    from user_data.deepbid_feed import permissions
    item = dict(isLocked=False,value="0.1",triggerValue="0.5")
    rules = {"indicators":{S:[item]}}
    for requests,order,slots in ((False,True,(1,1)),(True,False,(1,1)),(True,True,(0,1)),(True,True,(1,0))):
        assert not permissions(rules,[S],requests,order,{S:slots},{S:True})
    def checked():
        return permissions(rules,[S,"missing"],True,True,{S:(1,1)},{S:True})
    assert checked()=={S:True}
    rules["indicators"]["ACCOUNT"]=[dict(item,isLocked=True)]
    assert not checked()
    del rules["indicators"]["ACCOUNT"]
    item["value"]="0.5"
    assert not checked()


def test_guard_raw_inputs_do_not_block_exit(tmp_path,env):
    a = env.account
    incoming = {k:v for k,v in vars(a).items() if k!="nav"}
    def snapshot(path):
        assert path==tmp_path/"journal.ndjson"
        return None,{"nav":a.nav},"expected",None
    def read():
        return Account.guard(tmp_path,snapshot,**incoming)
    (tmp_path/".tip").write_text("expected")
    assert read().budget(AT,{})[-2:]==(200,1000)
    b,x = pending(env)
    (tmp_path/"continuity").touch()
    env.account=read()
    assert not env.feed.permit(AT,b,{b.key:x})
    (tmp_path/"halt").touch()
    env.account=read()
    assert env.feed.state(AT,x)["halted"]


def test_plan_expired_while_reading_inputs(env):
    def now():
        return AT+13*SEC
    env.feed.market.clock = now
    assert not env.feed.plan(AT,{})[0]


def test_changed_market_rejects_resting_order(env):
    f = env.feed
    b,x = pending(env)
    assert f.permit(AT,b,{b.key:x})
    f.exchange.markets[PAIR]["active"]=False
    assert not f.permit(AT,b,{b.key:x})


def test_known_foreign_position_charges_budget(env):
    a,f = env.account,env.feed
    foreign = "OTHERUSDT"
    a.positions.append(dict(symbol=foreign,positionSide="BOTH",positionAmt=".02",markPrice="100"))
    a.balance["positions"]=[dict(symbol=foreign,isolated=True,positionAmt=".02")]
    a.nav["held"][foreign]=".02"
    a.stops.append(dict(symbol=foreign))
    assert not f.plan(AT,{})[0]
    a.other[foreign]="199"
    assert not f.plan(AT,{})[0]


def test_last_stop_slots_follow_eligible_rank_across_symbols(env):
    # 两个榜外币各占 99 张。榜首受限，最后两席按原榜顺序给能挂的币。
    a,f = env.account,env.feed
    a.limits[S] = False
    for name in ("OUTUSDT","ETHUSDT"):
        a.positions.append(dict(symbol=name,positionSide="BOTH",positionAmt="1"))
        a.balance["positions"].append(dict(symbol=name,isolated=True,positionAmt="1"))
        a.nav["held"][name] = "1"
        a.other[name] = "1"
        a.stops.extend(dict(symbol=name,algoId=i) for i in range(99))
    bids = f.plan(AT,{})[0]
    assert list(bids)==["A01/USDT:USDT","A02/USDT:USDT"]
    first,second = bids.values()
    a.stops.append(dict(symbol="OUTUSDT",algoId=99))
    assert f.permit(AT,first,{}) and not f.permit(AT,second,{})
    a.stops.append(dict(symbol="ETHUSDT",algoId=99))
    assert not f.plan(AT,{})[0] and not f.permit(AT,first,{})


def test_symbol_filter_uses_account_stop_slots(env):
    from user_data.deepbid_feed import available
    bid = env.feed.plan(AT,{})[0][PAIR]
    lot = dict(minQty=".01",maxQty="100",stepSize=".01")
    rule = dict(symbol=S,status="TRADING",contractType="PERPETUAL",marginAsset="USDT",quoteAsset="USDT",
                timeInForce=["GTX"],orderTypes=["LIMIT","MARKET","STOP_MARKET"],filters=[
        dict(filterType="LOT_SIZE",**lot),dict(filterType="MARKET_LOT_SIZE",**lot),
        dict(filterType="PRICE_FILTER",minPrice=".01",maxPrice="10000",tickSize=".01"),
        dict(filterType="PERCENT_PRICE",multiplierUp="1.03"),dict(filterType="MIN_NOTIONAL",notional="5"),
        dict(filterType="MAX_NUM_ORDERS",limit=200)])
    state = dict(orders=[],stops=[dict(symbol="OUTUSDT",algoId=i) for i in range(199)])
    assert available(rule,bid,D(101),state)==(199,1)
    state["stops"].append(dict(symbol="ETHUSDT",algoId=1))
    assert available(rule,bid,D(101),state)==(199,0)
