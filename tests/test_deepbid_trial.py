"""逐分钟任务、原生导出、成交和账单都用合成副本。"""
from decimal import Decimal as D
import json
from unittest.mock import Mock

import pytest

from ops import board, settle
from test_book import START, HOUR
from test_deepbid_paid import delayed
import test_trial_paid
from ops.research import 流水, 整圈


trade_fetch = test_trial_paid.fetch


@pytest.fixture
def paid(trade_fetch, tmp_path):
    trade, api = delayed()
    proof = trade_fetch(trade, api)
    record = json.loads((tmp_path/"trial-2.json").read_bytes())
    return trade, proof, record


def test_deepbid_trial_in_minute_job(paid, tmp_path, monkeypatch):
    trade, proof, record = paid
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
    assert (D(record["quote"]), D(record["net"])) == (D(10), D("-.01"))


@pytest.mark.parametrize("bad", ["错号", "量变", "首成", "订单摘要", "终态", "缺净额", "改标签", "缺逐笔"])
def test_deepbid_trial_readback_rejects_wrong_order(paid, bad):
    trade, proof, _ = paid
    settle.verify(trade, proof)
    if bad == "错号": trade["orders"][0]["order_id"] = "70"
    if bad == "量变": proof["fills"][0]["qty"] = ".03"
    if bad == "首成": proof["fills"][0]["time"] = START
    if bad == "订单摘要": trade["orders"][-1]["order_id"] = "81"
    if bad == "终态": trade["orders"][0]["is_open"] = True
    if bad == "缺净额": proof["bills"].pop()
    if bad == "改标签": trade["enter_tag"] = "RangeLong"
    if bad == "缺逐笔": proof.pop("bid_fills")
    with pytest.raises(ValueError):
        settle.verify(trade, proof)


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
    return trade, api


def test_six_overnight_settle(trade_fetch, tmp_path, monkeypatch):
    hour = START + 21*HOUR
    checked = hour+5*HOUR
    ledger, proof = {}, {}
    monkeypatch.setattr(流水, "time_ns", lambda: checked*1_000_000)
    for i in reversed(range(6)):
        t, api = overnight(i, hour)
        ledger[i+1] = t
        proof[i+1] = trade_fetch(t, api)
        record = json.loads((tmp_path/f"trial-{i+1}.json").read_bytes())
        assert record["orders"] == 流水.order_digest(t)
        assert record["bid_fills"] == proof[i+1]["bid_fills"]
        assert record["first_ms"] == hour+600000
        assert record["end_ms"] == hour+4*HOUR+600000
        assert D(record["net"]) == D("-2.52" if i == 5 else ".2")
    book, _, notices = 整圈.post('{\n  "真钱": {}\n}', list(ledger.values()), proof.__getitem__)
    net = sum(D(str(r["净额"])) for r in json.loads(book)["真钱"].values())
    assert not notices and net == D("-1.52") and len(json.loads(book)["真钱"]) == 6
