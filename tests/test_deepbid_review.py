"""离线核对回放规则与跨日交收。"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
import json

import pytest

from user_data import DeepBid
from test_recheck import recheck
from ops.research import 流水
from ops.research.流水 import FIELDS, bid_fills, order_digest


START = datetime(2040, 2, 1, tzinfo=UTC)
HOUR = timedelta(hours=1)
DAY = 24*HOUR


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


def test_receipt_cross_date_actual_quote_funding_and_costs(tmp_path, monkeypatch):
    hour = START+20*HOUR
    t = hour+timedelta(minutes=1)
    u = t+4*HOUR
    ms = lambda at: int(at.timestamp()*1000)
    a, b = ms(t), ms(u)
    orders = [dict(order_id=k, ft_order_side=side, filled=".4") for k,side in (("5001","buy"),("91","sell"))]
    orders[0].update(order_type="limit", is_open=False, order_timestamp=ms(hour))
    trade = dict(trade_id=2, pair="C1/USDT:USDT", enter_tag="DeepBid", is_short=False, is_open=False,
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
                 export_matches=True, bid_fills=bid_fills(fills,"5001"), fills=fills, bills=bills, funding_times=[ms(START+i*HOUR) for i in (16,24,32)],
                 bases={str(ms(START+i*HOUR)):100 for i in (20,24)})
    monkeypatch.setattr(流水, "time_ns", lambda: b*1_000_000)
    流水.write_trial(tmp_path, trade, proof)
    path = tmp_path/"trial-2.json"
    record = json.loads(path.read_bytes())
    assert (D(record["quote"]), D(record["net"]), record["first_ms"], record["end_ms"]) == (D("39.6"), D("1.13"), a, b)
    with pytest.raises(ValueError):
        流水.write_trial(tmp_path, trade, dict(proof,bills=bills[:-1]))
    orders[0]["order_id"] = "90"
    with pytest.raises(ValueError):
        流水.write_trial(tmp_path, trade, dict(proof, order_digest=order_digest(trade)))
    assert json.loads(path.read_bytes()) == record


def test_price_precision_changes_fill():
    import numpy as np
    low, volume = np.array([99.905]), np.array([1])
    assert DeepBid.first_fill(low, volume, 100.009) == 0
    assert DeepBid.first_fill(low, volume, 100) is None


@pytest.mark.parametrize("held,target,minute,count", [
    (1,0,0,1), (5,5,0,1), (1,0,1,0), (5,5,1,0), (4,5,1,1),
])
def test_hour_mark_releases_before_freezing_roster(held, target, minute, count):
    # 原题 bid_clear 在整点先释放，再冻结禁挂币。小时内满五已撤，不能事后再补。
    queue = [(-60,-60,i,i,dict(out=minute if i==0 else 120)) for i in range(held)]
    queue.append((0,2,target,target,dict(out=242)))
    assert len(list(recheck.bid_clear(queue))) == held+count
