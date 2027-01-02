"""实付撤下凭证。交易所、交易库、订单和秘密配置均为离线合成。"""
import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
import pytest
from ops import board, settle as job
from ops.research import 流水, 整圈
from ops.research.整圈 import settle
from test_book import HOUR, START, exchange, exported as exported_raw, sold


def exported(trade):
    result = exported_raw(trade)
    if result["enter_tag"] == "LeadLimit":
        result["orders"][0].update(order_type="limit", is_open=False,
                                   order_timestamp=result["open_timestamp"], price=result["open_rate"])
    return result


@pytest.fixture
def fetch(tmp_path, monkeypatch):
    original = Path.read_bytes
    monkeypatch.setattr(Path, 'read_bytes', lambda p: b'{"exchange":{"key":"","secret":""},"api_server":{"username":"","password":""}}'
                        if str(p) == '/run/secrets/ft.json' else original(p))
    monkeypatch.setenv('RISK_DIR', str(tmp_path))
    monkeypatch.setenv('FT_URL', '')

    def get(trade, api, native=None):
        (tmp_path/'trades.json').write_text(json.dumps([trade]))
        monkeypatch.setattr('ccxt.binanceusdm', lambda _: api)
        monkeypatch.setattr('freqtrade_client.ft_rest_client.FtRestClient', lambda *_: Mock(trade=lambda _: native or trade))
        return 流水.read(trade['trade_id'])
    return get


@pytest.mark.parametrize('short', [False, True])
def test_paid_receipt(fetch, tmp_path, short, capsys):
    # 一张开仓单分两笔成。止损刚过交收秒，原生净额漏了末期；凭证仍要包括这期。
    duration = 6*HOUR + 3000
    tag = 'LeadLimit'
    trade = exported(sold('.09', tag, 'stoploss_on_exchange'))
    price = 99 if short else 101
    trade.update(is_short=short, close_timestamp=START+duration, close_rate=price, stop_loss_abs=price)
    trade['orders'][0]['ft_order_side'] = 'sell' if short else 'buy'
    api = exchange(duration=duration)
    enter, exit_ = api.fapiPrivateGetUserTrades.side_effect({})
    enter.update(side='SELL' if short else 'BUY', qty='.04', quoteQty='4', commission='.002')
    exit_.update(side='BUY' if short else 'SELL', price=str(price), quoteQty=str(price/10), realizedPnl='.1')
    api.fapiPrivateGetUserTrades.side_effect = lambda _: [enter, dict(enter, id='9', qty='.06', quoteQty='6', commission='.003'), exit_]
    first, last = api.fapiPrivateGetIncome.side_effect({})
    api.fapiPrivateGetIncome.side_effect = lambda _: [
        dict(first, income='-.002'), dict(first, tranId='9', income='-.003'), last,
        dict(last, incomeType='REALIZED_PNL', income='.1'),
        dict(last, incomeType='FUNDING_FEE', income='-.001', time=START+6*HOUR)]
    api.fapiPublicGetFundingRate.side_effect = lambda _: [
        dict(symbol='AAVEUSDT', fundingTime=START+i*HOUR, fundingRate='0.0001') for i in (-10, -2, 6, 14)]
    proof = fetch(trade, api)
    assert proof['trial_version'] == 1
    row = json.loads((tmp_path/'trial-2.json').read_bytes())
    checked = row.pop('checked_ms')
    assert type(checked) is int and checked >= trade['close_timestamp']
    assert row == dict(version=1, trade_id=2, pair=trade['pair'], is_short=short, enter_tag=tag,
                       orders=流水.order_digest(trade), net='0.089', quote='10')
    assert Decimal(str(settle(trade, proof)[0]['净额'])) == Decimal(row['net'])
    assert [call[0] for call in api.method_calls] == [
        'fapiPrivateGetAlgoOrder', 'fapiPrivateGetUserTrades', 'fapiPrivateGetIncome',
        'fapiPublicGetFundingRate']
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('bad', ['未平', '未核', '错单', '错均价', '缺费'])
def test_incomplete(fetch, tmp_path, bad):
    trade, api = exported(sold('-.01', 'LeadLimit')), exchange(bills=1 if bad == '缺费' else None)
    if bad == '未平': trade.update(is_open=True)
    if bad == '未核': trade.update(amount=.2)
    if bad == '错均价': trade.update(open_rate=98)
    native = trade | dict(orders=[dict(t, order_id='6') for t in trade['orders']]) if bad == '错单' else trade
    with pytest.raises(ValueError):
        fetch(trade, api, native)
    assert not list(tmp_path.glob('trial-*'))
    if bad == '错单': assert not api.method_calls


def test_retry(fetch, tmp_path, monkeypatch):
    trade, path = exported(sold('-.01', 'LeadLimit')), tmp_path/'trial-2.json'
    with monkeypatch.context() as m:
        m.setattr('os.replace', Mock(side_effect=OSError))
        with pytest.raises(OSError):
            fetch(trade, exchange())
        assert not path.exists()
    assert fetch(trade, exchange())['trial_version'] == 1
    before = path.read_bytes()
    with monkeypatch.context() as m:
        m.setattr('os.replace', Mock(side_effect=AssertionError))
        assert fetch(trade, exchange())['trial_version'] == 1
    assert path.read_bytes() == before
    other = exported(sold('-.01', '旧标签')) | dict(trade_id=3)
    assert 'trial_version' not in fetch(other, exchange())
    assert path.read_bytes() == before and not (tmp_path/'trial-3.json').exists()


def test_recheck_keeps_first_time_only_for_same_amounts(fetch, tmp_path, monkeypatch):
    trade, path = exported(sold('-.01', 'LeadLimit')), tmp_path/'trial-2.json'
    path.write_bytes(b'{')
    for i, fee in enumerate(('.005', '.0050', '.00000001')):
        api = exchange()
        fills, bills = api.fapiPrivateGetUserTrades.side_effect({}), api.fapiPrivateGetIncome.side_effect({})
        api.fapiPrivateGetUserTrades.side_effect = lambda _: [dict(f, commission=fee) for f in fills]
        api.fapiPrivateGetIncome.side_effect = lambda _: [dict(b, income='-'+fee) for b in bills]
        monkeypatch.setattr(流水, 'time_ns', lambda: (START+2*HOUR+i)*1_000_000)
        assert fetch(trade, api)['trial_version'] == 1
        got = json.loads(path.read_bytes())
        assert got['checked_ms'] == START+2*HOUR+(i if i == 2 else 0)
        assert got['net'] == ('-0.00000002' if i == 2 else '-0.01')


def test_wrong_side_has_no_trial_receipt(fetch, tmp_path):
    trade = exported(sold('-.01', 'LeadLimit'))
    trade["orders"][0]["ft_order_side"] = "buy"
    with pytest.raises(ValueError):
        fetch(trade, exchange())
    assert not (tmp_path / "trial-2.json").exists()


def delayed(wait=60_000):
    from datetime import UTC, datetime
    from freqtrade.persistence import Order
    from freqtrade.rpc.api_server.api_schemas import OrderSchema
    first, last = START + wait, START + wait + 80_000
    end = first + 4*HOUR
    # 真实原生订单序列化和 API 字段，撤余确认的时刻晚于首成。
    order = Order(ft_pair="AAVE/USDT:USDT", order_id="7", order_type="limit", ft_order_side="buy",
                  status="canceled", ft_is_open=False, filled=.1, amount=.2, price=100,
                  order_date=datetime.fromtimestamp(START/1000, UTC),
                  order_filled_date=datetime.fromtimestamp(last/1000, UTC))
    trade = sold("-.01", "LeadLimit") | dict(is_short=False, close_timestamp=end, open_fill_timestamp=last,
        orders=[OrderSchema(**order.to_json("buy")).model_dump(),
                dict(order_id="8", order_type="market", ft_order_side="sell", is_open=False, filled=.1)])
    api = exchange(duration=end-START)
    api.fapiPrivateGetOrder.side_effect = lambda q: dict(symbol=q['symbol'], orderId=7, side="BUY",
                                                         type="LIMIT", price="100", executedQty=".1")
    a,b = api.fapiPrivateGetUserTrades.side_effect({})
    a.update(time=first, side="BUY", qty=".04", quoteQty="4", commission=".002")
    b.update(side="SELL")
    c = dict(a, id="9", time=last, qty=".06", quoteQty="6", commission=".003")
    api.fapiPrivateGetUserTrades.side_effect = lambda _: [c, b, a]
    api.fapiPrivateGetIncome.side_effect = lambda _: [
        dict(tranId=x["id"], time=x["time"], symbol=x["symbol"], asset="USDT",
             incomeType="COMMISSION", income="-"+x["commission"]) for x in (a,c,b)]
    return trade, api


@pytest.mark.parametrize("tag", ["旧多", "旧空", None])
def test_existing_tags_keep_original_entry_time_check(tag):
    for wait in (60_000, 60_001):
        trade, api = delayed(wait)
        trade["enter_tag"] = tag
        proof = dict(export_matches=True, trade={k:trade[k] for k in 流水.FIELDS}, **流水.statement(trade, api))
        if wait == 60_000:
            assert settle(trade, proof)[0]["入场JST"] == 整圈.jst(START+wait)
        else:
            with pytest.raises(ValueError, match="成交时段不符"):
                settle(trade, proof)


@pytest.fixture
def paid(fetch, tmp_path):
    trade, api = delayed()
    proof = fetch(trade, api)
    record = json.loads((tmp_path/"trial-2.json").read_bytes())
    return trade, proof, record


def test_trial_in_minute_job(paid, tmp_path, monkeypatch):
    trade, proof, record = paid
    folder = tmp_path/"策略库/真钱"
    folder.mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps(dict(root=str(tmp_path))))
    (folder/"trades.json").write_text(json.dumps([trade]))
    get = Mock(return_value=proof)
    monkeypatch.setattr(board, "fetch_receipt", get)
    assert not job.main([], tmp_path) and not job.main([], tmp_path)
    get.assert_called_once_with(tmp_path,2)
    assert proof["trial_version"] == 1 and record["orders"] == proof["order_digest"]
    assert (Decimal(record["quote"]), Decimal(record["net"])) == (Decimal(10), Decimal("-.01"))


@pytest.mark.parametrize("bad", ["错号", "量变", "首成", "订单摘要", "终态", "缺净额", "改标签"])
def test_trial_readback_rejects_wrong_order(paid, bad):
    trade, proof, _ = paid
    job.verify(trade, proof)
    if bad == "错号": trade["orders"][0]["order_id"] = "70"
    if bad == "量变": proof["fills"][0]["qty"] = ".03"
    if bad == "首成": proof["fills"][0]["time"] = START + 60001
    if bad == "订单摘要": trade["orders"][-1]["order_id"] = "81"
    if bad == "终态": trade["is_open"] = True
    if bad == "缺净额": proof["bills"].pop()
    if bad == "改标签": trade["enter_tag"] = "错标签"
    with pytest.raises(ValueError):
        job.verify(trade, proof)


def overnight(rank, hour):
    # 23:01 首成，隔 80 秒又成一笔，00:00 扣资金费，03:01 卖清。第六仓走止损子单。
    trade, api = delayed()
    name, pair = f"C{rank}USDT", f"C{rank}/USDT:USDT"
    old = trade["open_timestamp"]
    trade.update(pair=pair, trade_id=rank+1, stop_loss_abs=75, funding_fees=-.01,
                 open_timestamp=hour, close_timestamp=hour+4*HOUR+60000,
                 open_fill_timestamp=hour+140000)
    trade["orders"][0].update(pair=pair, order_timestamp=hour, order_filled_timestamp=hour+140000)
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


def test_six_overnight_settle(fetch, tmp_path, monkeypatch):
    hour = START + 21*HOUR
    checked = hour+5*HOUR
    ledger, proof = {}, {}
    monkeypatch.setattr(流水, "time_ns", lambda: checked*1_000_000)
    for i in reversed(range(6)):
        t, api = overnight(i, hour)
        ledger[i+1] = t
        proof[i+1] = fetch(t, api)
        record = json.loads((tmp_path/f"trial-{i+1}.json").read_bytes())
        assert record["orders"] == 流水.order_digest(t)
        assert Decimal(record["net"]) == Decimal("-2.52" if i == 5 else ".2")
    book, _, notices = 整圈.post('{\n  "真钱": {}\n}', list(ledger.values()), proof.__getitem__)
    net = sum(Decimal(str(r["净额"])) for r in json.loads(book)["真钱"].values())
    assert not notices and net == Decimal("-1.52") and len(json.loads(book)["真钱"]) == 6


def test_receipt_cross_date_actual_quote_funding_and_costs(tmp_path, monkeypatch):
    from datetime import UTC, datetime, timedelta
    from ops.research.流水 import FIELDS, order_digest
    START = datetime(2040, 2, 1, tzinfo=UTC)
    HOUR = timedelta(hours=1)
    DAY = 24*HOUR
    hour = START+20*HOUR
    t = hour+timedelta(minutes=1)
    u = t+4*HOUR
    ms = lambda at: int(at.timestamp()*1000)
    a, b = ms(t), ms(u)
    orders = [dict(order_id=k, ft_order_side=side, filled=".4") for k,side in (("5001","buy"),("91","sell"))]
    orders[0].update(order_type="limit", is_open=False, order_timestamp=ms(hour), price=99)
    trade = dict(trade_id=2, pair="C1/USDT:USDT", enter_tag="LeadLimit", is_short=False, is_open=False,
                 strategy="Synthetic", amount=".40", open_timestamp=a, close_timestamp=b, orders=orders,
                 open_rate=99, close_rate=102, exit_reason="elapsed", stop_loss_abs=75,
                 funding_fees="-.02", close_profit_abs="1.13")
    def part(when, side, price, q, fee, pnl="0"):
        return dict(time=when, side=side, price=price, qty=q, quoteQty=str(Decimal(price)*Decimal(q)), realizedPnl=pnl,
                    commission=fee, commissionAsset="USDT")
    fills = [part(a,"BUY","99",".25",".01"), part(a+60000,"BUY","99",".15",".01"),
             part(b,"SELL","102",".4",".03","1.2")]
    bills = [dict(time=when, incomeType=kind, income=v, asset="USDT") for when, kind, v in (
        (a,"COMMISSION","-.01"),(a+60000,"COMMISSION","-.01"),(b,"COMMISSION","-.03"),
        (b,"REALIZED_PNL","1.20"),(ms(START+DAY),"FUNDING_FEE","-.02"))]
    proof = dict(trade={k:trade[k] for k in FIELDS}, order_digest=order_digest(trade), orders_matched=2,
                 export_matches=True, fills=fills, bills=bills, funding_times=[ms(START+i*HOUR) for i in (16,24,32)],
                 bases={str(ms(START+i*HOUR)):100 for i in (20,24)})
    monkeypatch.setattr(流水, "time_ns", lambda: b*1_000_000)
    proof["entry_fills"] = 流水.entry_fills(fills, "BUY", orders[0]["order_id"])
    流水.write_trial(tmp_path, trade, proof)
    path = tmp_path/"trial-2.json"
    record = json.loads(path.read_bytes())
    assert (Decimal(record["quote"]), Decimal(record["net"])) == (Decimal("39.6"), Decimal("1.13"))
    with pytest.raises(ValueError):
        流水.write_trial(tmp_path, trade, dict(proof,bills=bills[:-1]))
    orders[0]["order_id"] = "90"
    with pytest.raises(ValueError):
        流水.write_trial(tmp_path, trade, proof)
    assert json.loads(path.read_bytes()) == record
