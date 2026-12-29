"""逐分钟任务、原生导出、成交和账单都用合成副本。"""
from datetime import UTC, datetime
from decimal import Decimal as D
import json
from unittest.mock import Mock

import pytest

from ops import board, settle
from test_book import START, HOUR
from test_deepbid_paid import delayed
import test_trial_paid
from user_data.deepbid_live import Bid, Intent
from user_data.deepbid_review import Audit, Settled, trial
from test_deepbid_review import Feed
from ops.research import 流水, 整圈


trade_fetch = test_trial_paid.fetch


def when(ms):
    return datetime.fromtimestamp(ms/1000, UTC)


@pytest.fixture
def paid(trade_fetch, tmp_path):
    trade, api = delayed()
    proof = trade_fetch(trade, api)
    record = json.loads((tmp_path/"trial-2.json").read_bytes())
    x = Intent(Bid(trade["pair"], when(START), 0, D("100"), D(75), D(".01"), D(".2"), D(20)))
    x.order_id, x.trade_id = "7", 2
    x.receive(x.bid.key,"CANCELED",".1",[(r["id"],when(r["time"]),r["qty"])
              for r in api.fapiPrivateGetUserTrades({}) if r["side"] == "BUY"])
    assert x.confirm_flat(0,".1")
    return x, trade, proof, record


def test_deepbid_trial_in_minute_job(paid, tmp_path, monkeypatch):
    x, trade, proof, record = paid
    folder = tmp_path/"策略库/真钱"
    folder.mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps(dict(root=str(tmp_path))))
    (folder/"trades.json").write_text(json.dumps([trade]))
    get = Mock(return_value=proof)
    monkeypatch.setattr(board, "fetch_receipt", get)
    assert not settle.main([], tmp_path) and not settle.main([], tmp_path)
    get.assert_called_once_with(tmp_path,2)
    assert proof["trial_version"] == 1 and record["bid_fills"] == proof["bid_fills"]
    assert record["first_ms"] == START+600000 and record["end_ms"] == START+600000+4*HOUR
    r = trial(x, trade, record, datetime.now(UTC))
    assert (r.first,r.end,r.entry,r.net) == (x.first,when(record["end_ms"]),D(10),D("-.01"))


@pytest.mark.parametrize("bad", ["错号","量变","首成","订单摘要","终态","倒时钟","缺净额","改标签"])
def test_deepbid_trial_readback_rejects_wrong_order(paid, bad):
    x, trade, proof, record = paid
    if bad == "错号": x.order_id = "70"
    if bad == "量变": x.fills["7"] = (x.first,D(".03"))
    if bad == "首成": record["first_ms"] = START
    if bad == "订单摘要": trade["orders"][-1]["order_id"] = "81"
    if bad == "终态": x.terminal = False
    if bad == "倒时钟": record["checked_ms"] = record["end_ms"] - 1
    if bad == "缺净额": record["net"] = "NaN"
    if bad == "改标签": record["enter_tag"] = "RangeLong"
    with pytest.raises(ValueError):
        trial(x,trade,record,datetime.now(UTC))


def overnight(rank, hour):
    # 23:10 首成，隔 80 秒又成一笔，00:00 扣资金费，03:10 卖清。第六仓走止损子单。
    trade, api = delayed()
    name, pair = f"C{rank}USDT", f"C{rank}/USDT:USDT"
    old = trade["open_timestamp"]
    trade.update(pair=pair, trade_id=rank+1, stop_loss_abs=75, funding_fees=-.01,
                 open_timestamp=hour, close_timestamp=hour+4*HOUR+600000,
                 open_fill_timestamp=hour+680000)
    trade["orders"][0].update(pair=pair, order_timestamp=hour, order_filled_timestamp=hour+680000)
    if rank == 5:
        trade.update(close_rate=75, close_profit_abs=-2.52, exit_reason="stoploss_on_exchange")
        trade["orders"][1].update(ft_order_side="stoploss", order_id="80")
        api.fapiPrivateGetAlgoOrder.return_value.update(symbol=name)
        price, quote, gross = "75", "7.5", "-2.5"
    else:
        trade.update(close_rate=102.2, close_profit_abs=.2)
        price, quote, gross = "102.2", "10.22", ".22"
    rows = api.fapiPrivateGetUserTrades({})
    for r in rows:
        r.update(time=r["time"]+hour-old, symbol=name)
        if r["side"] == "SELL":
            r.update(price=price, quoteQty=quote, realizedPnl=gross)
    bills = [dict(tranId=r["id"], time=r["time"], asset="USDT", symbol=name,
                  incomeType="COMMISSION", income="-"+r["commission"]) for r in rows]
    bills.extend([dict(tranId=13, time=hour+HOUR, asset="USDT", symbol=name,
                       incomeType="FUNDING_FEE", income="-.01"),
                  dict(tranId=14, time=trade["close_timestamp"], asset="USDT", symbol=name,
                       incomeType="REALIZED_PNL", income=gross)])
    api.fapiPrivateGetUserTrades.side_effect = lambda _: rows
    api.fapiPrivateGetIncome.side_effect = lambda _: bills
    api.fapiPublicGetFundingRate.side_effect = lambda _: [
        dict(symbol=name, fundingTime=hour+h*HOUR, fundingRate=".001") for h in (-7,1,9)]
    x = Intent(Bid(pair, when(hour), rank, D(100), D(75), D(".01"), D(".2"), D(20)))
    x.order_id, x.trade_id = "7", rank+1
    x.receive(x.bid.key, "CANCELED", ".1", [(r["id"], when(r["time"]), r["qty"])
              for r in rows if r["side"] == "BUY"])
    return trade, api, x


def test_six_overnight_settle_to_withdrawal(trade_fetch, tmp_path, monkeypatch):
    hour = START + 21*HOUR
    checked = hour+5*HOUR
    start, now = when(hour), when(checked)
    feed, ledger, proof, history = Feed(), {}, {}, {}
    monkeypatch.setattr(流水, "time_ns", lambda: checked*1_000_000)
    settled = Settled(tmp_path, lambda: now, ledger.__getitem__)
    for i in reversed(range(6)):
        t, api, x = overnight(i, hour)
        ledger[i+1] = t
        with pytest.raises(FileNotFoundError):
            settled.exited(x)
        proof[i+1] = trade_fetch(t, api)
        assert not x.flat and settled.exited(x) == D(".1")
        assert x.confirm_flat(0, settled.exited(x))
        history[x.bid.key] = x
        feed.events[feed.names[i], when(hour+600000)] = (99.9,1,90)
    book, _, notices = 整圈.post('{\n  "真钱": {}\n}', list(ledger.values()), proof.__getitem__)
    net = sum(D(str(r["净额"])) for r in json.loads(book)["真钱"].values())
    assert not notices and net == D("-1.52") and len(json.loads(book)["真钱"]) == 6
    path = tmp_path/"audit"
    Audit.initialize(path, start)
    audit = Audit(path, start, feed, settled)
    assert not audit.stop_new(now, history)
    rates, extra, missed, reasons = audit.report
    assert rates == {start.date():D(".02")} and extra == {x.bid.key for x in history.values() if x.bid.rank == 5}
    assert not missed and not reasons
    # 全账户含第六仓。日损已超 1%，即使同拍失去凭证也先锁住，重启不解。
    feed.current = 100 + net
    (tmp_path/"trial-6.json").unlink()
    assert audit.stop_new(now, history) and audit.reasons == {"账户单日亏过1%"}
    assert Audit(path, start, feed, settled).stop_new(now, history)


@pytest.mark.parametrize("why", ["补齐","漏成","日亏"])
def test_late_trial_only_defers_average(paid, tmp_path, why):
    x, trade, _, record = paid
    path, feed = tmp_path/"audit", Feed(1)
    start, now = x.bid.hour, when(record["end_ms"]+HOUR)
    Audit.initialize(path,start)
    history = {x.bid.key:x}
    read = Settled(tmp_path,lambda:datetime.now(UTC),lambda _:trade)
    audit = Audit(path,start,feed,read)
    file = tmp_path/"trial-2.json"
    delayed = file.rename(tmp_path/"late")
    if why=="漏成":
        feed.events[feed.names[0],start] = (99,1,90)
    if why=="日亏":
        feed.current = 98
    assert audit.stop_new(now,history)
    assert audit.reasons == {"漏成":{"漏成超过两成"},"日亏":{"账户单日亏过1%"},"补齐":set()}[why]
    delayed.rename(file)
    assert Audit(path,start,Feed(1),read).stop_new(now,history) is (why!="补齐")
