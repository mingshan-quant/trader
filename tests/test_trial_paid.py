"""实付撤下凭证。交易所、交易库、订单和秘密配置均为离线合成。"""
import json
from decimal import Decimal
from pathlib import Path
from unittest.mock import Mock
import pytest
from ops.research import 流水
from ops.research.整圈 import settle
from test_book import HOUR, START, exchange, exported, sold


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
    tag = 'RangeShort' if short else 'RangeLong'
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
        'fapiPublicGetFundingRate', 'fapiPublicGetKlines', 'fapiPublicGetKlines']
    assert capsys.readouterr() == ('', '')


@pytest.mark.parametrize('bad', ['未平', '未核', '错单', '错均价', '缺费'])
def test_incomplete(fetch, tmp_path, bad):
    trade, api = exported(sold('-.01', 'RangeShort')), exchange(bills=1 if bad == '缺费' else None)
    if bad == '未平': trade.update(is_open=True)
    if bad == '未核': trade.update(amount=.2)
    if bad == '错均价': trade.update(open_rate=98)
    native = trade | dict(orders=[dict(t, order_id='6') for t in trade['orders']]) if bad == '错单' else trade
    with pytest.raises(ValueError):
        fetch(trade, api, native)
    assert not list(tmp_path.glob('trial-*'))
    if bad == '错单': assert not api.method_calls


def test_retry(fetch, tmp_path, monkeypatch):
    trade, path = exported(sold('-.01', 'RangeShort')), tmp_path/'trial-2.json'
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
    other = exported(sold('-.01', 'ETHBreak')) | dict(trade_id=3)
    assert 'trial_version' not in fetch(other, exchange())
    assert path.read_bytes() == before and not (tmp_path/'trial-3.json').exists()


def test_recheck_keeps_first_time_only_for_same_amounts(fetch, tmp_path, monkeypatch):
    trade, path = exported(sold('-.01', 'RangeShort')), tmp_path/'trial-2.json'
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
    trade = exported(sold('-.01', 'RangeLong'))
    proof = fetch(trade, exchange())
    assert 'trial_version' not in proof and not (tmp_path/'trial-2.json').exists()
    assert settle(trade, proof)[0]['净额'] == -.01


def test_deepbid_paid_receipt(fetch, tmp_path, monkeypatch):
    from ops import board, settle
    from test_deepbid_paid import delayed

    # 已出逐笔账，仍须把延迟首成时间和实付净额交给撤下核算。上一笔的普通凭据不能代替。
    trade, api = delayed()
    folder = tmp_path/'策略库/真钱'
    folder.mkdir(parents=True)
    (tmp_path/'host.json').write_text(json.dumps(dict(root=str(tmp_path))))
    (folder/'trades.json').write_text(json.dumps([trade]))
    get = Mock(side_effect=lambda *_: fetch(trade, api))
    monkeypatch.setattr(board, 'fetch_receipt', get)
    assert not settle.main([], tmp_path)
    get.assert_called_once_with(tmp_path, 2)
    row = json.loads((tmp_path/'trial-2.json').read_bytes())
    assert (row['first_ms'], row['end_ms']) == (START+600000, START+600000+4*HOUR)
    assert row['bid_fills'] and Decimal(row['net']) == Decimal('-.01')
