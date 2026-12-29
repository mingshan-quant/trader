"""#497 合成受限、穿价、止损、成交与实付。无实盘、归档或检验数据。"""
from datetime import UTC, datetime
from decimal import Decimal as D
import sqlite3

import pandas as pd
import pytest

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


def fill(i, t=START, *, flat=True, partial=False):
    b = Bid(f"C{i}/USDT:USDT", t, i, D(100), D(75), D(".01"), D(1), D(100))
    x = Intent(b)
    x.trade_id, x.order_id = i + 1, str(5000+i)
    q = D(".40") if partial else D(1)
    parts = [(1, t+MIN, D(".25")), (2, t+2*MIN, q-D(".25"))]
    x.receive(b.key, "CANCELED" if partial else "FILLED", q, parts[::-1])
    x.receive(b.key, "CANCELED" if partial else "FILLED", q, parts)
    if flat:
        assert x.confirm_flat(0, q)
    return x


def settled(x):
    return Result(x.bid, x.first, x.cumulative*100, x.first + 4*HOUR, x.cumulative*2)


def test_five_then_cancel_until_next_hour():
    f = Feed()
    for i, s in enumerate(f.names):
        f.events[s, START] = (99.9, 1, 75 if i == 4 else 90)
    got, active = replay(f, START, {})
    assert got == [decision_key(s, START) for s in f.names[:5]]
    assert set(active) == set(f.names[:4])
    for s in f.names:
        f.events[s, START+HOUR] = (99.9, 1, 90)
    got, active = replay(f, START+HOUR, active)
    assert got == [decision_key(f.names[4], START+HOUR)] and len(active) == 5
    # 正好到期先释放。只剩最后那仓在场。
    for s in f.names:
        f.events[s, START+4*HOUR] = (99.9, 1, 90)
    assert replay(f, START+4*HOUR, active)[0] == [decision_key(s, START+4*HOUR) for s in f.names[:4]]


def test_mark_exact_first_volume_and_offboard():
    f = Feed(3, .29)
    a,b,c = f.names
    f.events[a, START] = (.28971, 0, .2175)
    f.events[a, START+MIN] = (.28971, 1, .2175)
    f.events[b, START] = (.2897101, 1, .2)
    f.events[c, START] = (.2, 1, .28)
    got, active = replay(f, START, {})
    assert got == [decision_key(c, START), decision_key(a, START)] and set(active) == {c}
    f.names.remove(c)
    f.events[c, START+HOUR] = (.3, 1, .2175)
    assert replay(f, START+HOUR, active) == ([], {})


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
    assert missed == {decision_key("C6USDT", START)} and not reasons
    # 该挂没挂也进入全榜重放，第二笔漏成超过两成，重启保持。
    f.events["C6USDT", START+DAY] = (99,1,90)
    b = Audit(path, START, f, settled)
    assert b.stop_new(START+DAY+HOUR, history)
    assert b.report[-1] == {"漏成超过两成"} and len(b.report[2]) == 2
    assert Audit(path, START, None, None).stop_new(START+DAY+HOUR, {})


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
    assert a.stop_new(START+HOUR, {x.bid.key:x})
    assert a.report[-1] == {"漏成超过两成"}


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
    assert replay(f, START, {})[0] == [x.bid.key]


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
    feed = Feed()
    prior = {s: [int((START+2*HOUR).timestamp()), "75"] for s in feed.names[:held]}
    feed.events[feed.names[0], START+minute*MIN] = (100,1,75)
    feed.events[feed.names[target], START+2*MIN] = (99.9,1,100)
    got, _ = replay(feed, START, prior)
    assert got == [decision_key(feed.names[target], START)] * count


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
