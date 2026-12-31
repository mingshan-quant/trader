"""#497 合成受限、穿价、止损、成交与实付。无实盘、归档或检验数据。"""
from datetime import UTC, datetime
from decimal import Decimal as D
import sqlite3

import pandas as pd
import pytest

from user_data import DeepBid
from test_recheck import recheck
from ops.research import 流水
from ops.research.流水 import FIELDS, bid_fills, order_digest
from user_data.deepbid_live import Bid, HOUR, Intent, Result, decision_key, review
from user_data.deepbid_review import Audit, MIN, Settled, actual, replay


START = datetime(2040, 2, 1, tzinfo=UTC)
DAY = 24*HOUR


class Feed:
    current = 100

    def __init__(self, n=6, close=100):
        self.names = [f"C{i}USDT" for i in range(n)]
        self.close, self.events = close, {}

    def prices(self, h):
        close = pd.Series(float(self.close), index=pd.date_range(h-HOUR, periods=60, freq="min"))
        return {s:100-i for i, s in enumerate(self.names)}, dict.fromkeys(self.names, close)

    def minute(self, s, h, until):
        x = pd.DataFrame(dict(low=150., volume=1., mark_low=150.),
                         index=pd.date_range(h, until, freq="min", inclusive="left"))
        for (coin, t), row in self.events.items():
            if coin == s and h <= t < until:
                x.loc[t] = row
        return x

    def nav(self, now):
        return 100, self.current


def fill(i, t=START, *, flat=True, partial=False, last=2):
    b = Bid(f"C{i}/USDT:USDT", t, i, D(100), D(75), D(".01"), D(1), D(100))
    x = Intent(b)
    x.trade_id, x.order_id = i + 1, str(5000+i)
    q = D(".40") if partial else D(1)
    parts = [(1, t+MIN, D(".25")), (2, t+last*MIN, q-D(".25"))]
    x.receive(b.key, "CANCELED" if partial else "FILLED", q, parts[::-1])
    x.receive(b.key, "CANCELED" if partial else "FILLED", q, parts)
    if flat:
        assert x.confirm_flat(0, q)
    return x


def settled(x):
    return Result(x.bid, x.first, x.cumulative*100, x.first + 4*HOUR, x.cumulative*2)


def test_five_then_cancel_until_next_hour():
    # 五仓与同刻排序属于开发回放，撤下另按已受理原号核。
    queue = []
    for hour in (0,1,4):
        for rank in range(6):
            out = 0 if (hour,rank)==(0,4) else hour+4
            queue.append((hour,hour,rank,rank,dict(hour=hour,rank=rank,out=out)))
    trades = list(recheck.bid_clear(queue[::-1]))
    assert [t["rank"] for t in trades if t["hour"]==0] == list(range(5))
    assert [t["rank"] for t in trades if t["hour"]==1] == [4]
    assert [t["rank"] for t in trades if t["hour"]==4] == list(range(4))


def test_mark_exact_first_volume_and_offboard():
    import numpy as np
    assert DeepBid.stop_price(".29") == D(".2175")
    assert DeepBid.first_fill(np.array([.28971,.28971]),np.array([0,1]),.29) == 1
    assert DeepBid.first_fill(np.array([.2897101]),np.array([1]),.29) is None
    # C 先成交。次小时不在名单，但仍占一仓，直至退出。
    queue = [(0,1,0,"A",dict(out=1,name="A")), (0,0,2,"C",dict(out=61,name="C"))]
    queue.extend((60,60,i,i,dict(out=120,name=i)) for i in range(5))
    assert [t["name"] for t in recheck.bid_clear(queue)] == ["C","A",0,1,2,3]


def accepted(i, missed=False, end=3):
    x = fill(i, partial=i==0, last=end)
    start = int(START.timestamp()*1000)
    if missed:
        x = Intent(x.bid, order_id=x.order_id)
        x.receive(x.bid.key, "CANCELED", 0, [])
        terminal = start+60000*end
    else:
        terminal = max(round(t.timestamp()*1000) for t,_ in x.fills.values())
    x.resting = [start+1, terminal]
    return x


@pytest.mark.parametrize("n,missing,stop", [(29, 7, False), (30, 6, False), (30, 7, True)])
def test_actual_orders_only(tmp_path,n,missing,stop):
    path, f = tmp_path/"audit", Feed(40)
    Audit.initialize(path, START)
    for name in f.names:
        f.events[name, START+2*MIN] = (99.9, 1, 90)
    orders = [accepted(i, i>=n-missing, 3 if i>=n-missing else 2) for i in range(n)]
    history = {x.bid.key:x for x in reversed(orders)}
    audit = Audit(path, START, f, settled)
    assert audit.stop_new(START+DAY, history) is stop
    assert audit.report[2] == {x.bid.key for x in orders[-missing:]}
    assert Audit(path, START, f, settled).stop_new(START+DAY, history) is stop


def test_terminal_sequence_and_restart(tmp_path):
    # 第30张终态触线。后来5张也成，最终7/35，不能撤销更早的停止。
    path, f = tmp_path/"audit", Feed(35)
    Audit.initialize(path, START)
    for name in f.names:
        f.events[name, START+2*MIN] = (99.9, 1, 90)
    orders = [accepted(i, i<7, 3 if i<30 else 4) for i in range(35)]
    history = {x.bid.key:x for x in reversed(orders)}
    assert Audit(path, START, f, settled).stop_new(START+DAY, history)
    assert Audit(path, START, None, None).stop_new(START+DAY, {})


def test_full_board_missing_partial_and_sixth(tmp_path):
    path, f = tmp_path/"audit", Feed(7)
    Audit.initialize(path, START)
    history = {x.bid.key:x for x in [fill(i, partial=i==5) for i in range(6)][::-1]}
    for s in f.names[2:]:
        f.events[s, START] = (99.9, 1, 90)
    a = Audit(path, START, f, settled)
    assert not a.stop_new(START+DAY, history)
    rates, extra, missed, reasons = a.report
    assert rates == {START.date(): D(".02")} and extra == {decision_key("C5USDT", START)}
    assert not missed and not reasons
    # 上榜但没有挂出的 C6 不计，重启也不能改成已挂。
    f.events["C6USDT", START+DAY] = (99,1,90)
    b = Audit(path, START, f, settled)
    assert not b.stop_new(START+DAY+HOUR, history)
    assert not b.report[-1] and not b.report[2]


def test_receipt_cross_date_actual_quote_funding_and_costs(tmp_path, monkeypatch):
    x = fill(1, START+20*HOUR, partial=True)
    t, u = x.first, x.first+4*HOUR
    ms = lambda at: int(at.timestamp()*1000)
    a, b = ms(t), ms(u)
    orders = [dict(order_id=k, ft_order_side=side, filled=".4") for k,side in ((x.order_id,"buy"),("91","sell"))]
    orders[0].update(order_type="limit", is_open=False, order_timestamp=ms(x.bid.hour))
    trade = dict(trade_id=x.trade_id, pair=x.bid.pair, enter_tag="DeepBid", is_short=False, is_open=False,
                 strategy="Synthetic", amount=".40", open_timestamp=a, close_timestamp=b, orders=orders,
                 open_rate=99, close_rate=102, exit_reason="elapsed", stop_loss_abs=75,
                 funding_fees="-.02", close_profit_abs="1.13")
    def part(when, side, price, q, fee, pnl="0"):
        return dict(time=when, side=side, price=price, qty=q, quoteQty=str(D(price)*D(q)), realizedPnl=pnl,
                    commission=fee, commissionAsset="USDT")
    fills = [part(a,"BUY","99",".25",".01"), part(a+60000,"BUY","99",".15",".01"),
             part(b,"SELL","102",".4",".03","1.2")]
    bills = [dict(time=when, incomeType=kind, income=v, asset="USDT") for when, kind, v in (
        (a,"COMMISSION","-.01"),(a+60000,"COMMISSION","-.01"),(b,"COMMISSION","-.03"),
        (b,"REALIZED_PNL","1.20"),(ms(START+DAY),"FUNDING_FEE","-.02"))]
    proof = dict(trade={k:trade[k] for k in FIELDS}, order_digest=order_digest(trade), orders_matched=2,
                 export_matches=True, bid_fills=bid_fills(fills,x.order_id), fills=fills, bills=bills, funding_times=[ms(START+i*HOUR) for i in (16,24,32)],
                 bases={str(ms(START+i*HOUR)):100 for i in (20,24)})
    monkeypatch.setattr(流水, "time_ns", lambda: b*1_000_000)
    流水.write_trial(tmp_path, trade, proof)
    read = Settled(tmp_path, lambda: u, lambda _: trade)
    r = read(x)
    assert (r.entry,r.net,r.first,r.end) == (D("39.6"),D("1.13"),t,u)
    assert review([r],[],{},u)[0] == {START.date():D("1.13")/D("39.6")}
    with pytest.raises(ValueError):
        流水.write_trial(tmp_path, trade, dict(proof,bills=bills[:-1]))
    x.order_id = "91"
    with pytest.raises(ValueError):
        read(x)


def test_eight_entry_days_equal_weight_one_open_not_counted():
    history = {x.bid.key:x for x in [fill(i,START+DAY*i, partial=i==0) for i in range(8)]}
    now = START+8*DAY
    def result(x):
        # 首日小额零收益，其余七日合计 16%，等权恰好 2%。
        return Result(x.bid,x.first,100*x.cumulative,x.first+4*HOUR,[0,4,2,2,2,2,2,2][x.bid.rank])
    rows = actual(history,START,now,result)
    assert len(review(rows,[],{},now)[0]) == 8 and not review(rows,[],{},now)[-1]
    rows[0] = Result(rows[0].bid,rows[0].first,40,rows[0].end,"-.01")
    assert review(rows,[],{},now)[-1] == {"日平均低于2%"}
    x = fill(8, START+7*DAY+23*HOUR, flat=False)
    assert len(review(rows+actual({x.bid.key:x},START,now,result),[],{},now)[0]) == 7


def test_account_day_before_market_and_sticky(tmp_path):
    path, f = tmp_path/"audit", Feed()
    Audit.initialize(path, START)
    f.current = "99"
    a = Audit(path, START, f, settled)
    assert not a.stop_new(START, {})
    f.current = "98.99999"
    assert a.stop_new(START+MIN, {})
    assert a.report[-1] == {"账户单日亏过1%"}
    f.current = "110"
    assert Audit(path, START, f, settled).stop_new(START+DAY, {})
    with pytest.raises(sqlite3.Error):
        Audit.initialize(path, START)
    with pytest.raises(sqlite3.Error):
        Audit(tmp_path/"gone", START, f, settled).stop_new(START+DAY, {})


def test_unknown_receipt_not_final_missing_or_clean(tmp_path):
    path, f = tmp_path/"audit", Feed(1)
    Audit.initialize(path, START)
    f.events[f.names[0], START] = (99.9, 1, 90)
    x = Intent(fill(0).bid)
    a = Audit(path, START, f, settled)
    with pytest.raises(ValueError):
        a.stop_new(START+HOUR, {x.bid.key:x})
    x.receive(x.bid.key, "CANCELED", "0", [])
    assert not a.stop_new(START+HOUR, {x.bid.key:x})
    assert not a.report[2] and not a.report[-1]


def test_raw_price_and_nonterminal_never_become_a_zero_fill(tmp_path):
    path, f = tmp_path/"audit", Feed(1, 100.009)
    Audit.initialize(path, START)
    f.events[f.names[0], START] = (99.905,1,90)  # 原价穿，取整到 100 的实盘价不穿。
    x = fill(0, flat=False, partial=True)
    a = Audit(path, START, f, settled)
    assert not a.stop_new(START+HOUR, {x.bid.key:x}) and not a.report[2]
    with pytest.raises(KeyError):
        Audit(path, START, f, settled).stop_new(START+HOUR, {})
    assert not Audit(path, START, f, settled).stop_new(START+HOUR, {x.bid.key:x})
    bars = f.minute(f.names[0],START,START+HOUR)
    low, volume = bars.low.to_numpy(), bars.volume.to_numpy()
    assert DeepBid.first_fill(low,volume,f.close) == 0
    assert DeepBid.first_fill(low,volume,x.bid.price) is None
    assert not replay(f, {x.bid.key:x}, START+HOUR, {})


def test_eighth_day_stop_survives_restart(tmp_path):
    path, f = tmp_path/"audit", Feed(1)
    Audit.initialize(path, START)
    history = {x.bid.key:x for x in [fill(0,START+i*DAY) for i in range(8)]}
    def less(x):
        return Result(x.bid, x.first, 100, x.first+4*HOUR, "1.99999")
    a = Audit(path, START, f, less)
    assert not a.stop_new(START+8*DAY-MIN, history) and len(a.report[0]) == 7
    assert a.stop_new(START+8*DAY, history) and len(a.report[0]) == 8
    b = Audit(path, START, f, settled)
    assert b.stop_new(START+8*DAY, history) and b.reasons == {"日平均低于2%"}


@pytest.mark.parametrize("held,target,minute,count", [
    (1,0,0,1), (5,5,0,1), (1,0,1,0), (5,5,1,0), (4,5,1,1),
])
def test_hour_mark_releases_before_freezing_roster(held, target, minute, count):
    # 原题 bid_clear 在整点先释放，再冻结禁挂币。小时内满五已撤，不能事后再补。
    queue = [(-60,-60,i,i,dict(out=minute if i==0 else 120)) for i in range(held)]
    queue.append((0,2,target,target,dict(out=242)))
    assert len(list(recheck.bid_clear(queue))) == held+count


@pytest.mark.parametrize("first_four,last,stop", [("1.5","4",False), ("2.1","1",True)])
def test_late_exit_must_not_decide_sixth(tmp_path, first_four, last, stop):
    # 旧仓前日 20:01 成、00:01 平。已挂五单在卖清后成，第五单能改变日均结论。
    path, today = tmp_path/"audit", START+8*DAY
    Audit.initialize(path, START)
    old = fill(5,today-4*HOUR,flat=False)
    history = {x.bid.key:x for x in [fill(0,START+i*DAY) for i in range(7)]
               + [old] + [fill(i,today) for i in range(5)]}
    def read(x):
        net = (first_four if x.bid.rank<4 else last) if x.bid.hour==today else "2"
        return Result(x.bid,x.first,100,x.first+4*HOUR,D(net))
    now = today+DAY+HOUR
    a = Audit(path,START,Feed(1),read)
    assert a.stop_new(now,history) and not a.reasons and len(a.report[0])==7
    assert old.confirm_flat(0,1)
    b = Audit(path,START,Feed(1),read)
    assert b.stop_new(now,history) is stop
    assert len(b.report[0])==9 and not b.report[1]
    assert b.reasons == ({"日平均低于2%"} if stop else set())


@pytest.mark.parametrize("minute,low,volume,hit", [
    (0,99,1,False), (1,99.9,1,True), (1,99.90001,1,False), (1,99,0,False), (3,99,1,False)])
def test_executed_price_and_order_window(minute,low,volume,hit):
    f,x = Feed(1),accepted(0,True)
    f.events[f.names[0],START+minute*MIN] = (low,volume,100)
    assert bool(replay(f,{x.bid.key:x},START+HOUR,{})) is hit


def test_previous_audit_keeps_stop_but_not_theoretical_orders(tmp_path):
    import json
    from contextlib import closing

    path = tmp_path/"audit"
    Audit.initialize(path, START)
    stamp = int(START.timestamp())
    old = [stamp, {}, [decision_key(f"C{i}USDT",START) for i in range(40)], {}, []]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE audit SET state=?", (json.dumps(old),))
    a = Audit(path, START, Feed(), None)
    assert not a.stop_new(START+HOUR, {}) and not a.report[2]
    old[-1] = ["漏成超过两成"]
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE audit SET state=?", (json.dumps(old),))
    assert Audit(path,START,None,None).stop_new(START+HOUR, {})


@pytest.mark.parametrize("fault", ["缺号", "缺时刻", "终态未核", "原号冲突", "时刻回退"])
def test_terminal_readback(fault):
    f, x = Feed(1), accepted(0, True)
    f.events[f.names[0], START+MIN] = (99.9, 1, 90)
    old = {}
    history = {x.bid.key:x}
    assert replay(f, history, START+HOUR, old)
    if fault=="缺号":
        x.order_id = None
    elif fault=="缺时刻":
        x.resting = None
    elif fault=="终态未核":
        x.terminal = False
    elif fault=="原号冲突":
        x.order_id = "77"
    else:
        x.resting[1] -= 1
    with pytest.raises(ValueError):
        replay(f, history, START+HOUR, old)
