import json
from decimal import Decimal
from unittest.mock import Mock
import pytest
from ops.research import 流水
from ops.research.整圈 import settle, post


@pytest.mark.parametrize('first', ['0.00045003', '-0.00045005'])
@pytest.mark.parametrize('age,seen', [(age, seen) for age in (62, 63) for seen in ('both','first','last','none')])
def test_stop_funding(first, age, seen):
    # 合成空单跨两期。原生逐项加浮点数，台账按实付十进制相加，核差只排除 62 秒内的漏项。
    hour, start = 3600000, 1704070800000
    end = start + 15 * hour + age * 1000
    last = '-0.00075050'
    native = sum(float(v) for k, v in [('first', first), ('last', last)] if seen in (k, 'both'))
    trade = dict(trade_id=2, strategy='Example', enter_tag='A', pair='TEST/USDT:USDT', amount=.1, is_open=False,
                 is_short=True, open_timestamp=start, close_timestamp=end, open_rate=100, close_rate=104.99,
                 stop_loss_abs=105, exit_reason='stoploss_on_exchange', funding_fees=native,
                 close_profit_abs=round(-.5092495+native, 8))
    fills = [dict(time=t, side=s, qty='0.1', price=p, quoteQty=q, commissionAsset='USDT', commission=c, realizedPnl=r)
             for t,s,p,q,c,r in [(start,'SELL','100','10','.005','0'), (end,'BUY','104.99','10.499','.0052495','-.499')]]
    bills = [dict(time=t, asset='USDT', incomeType=k, income=v) for k,t,v in [
        ('COMMISSION',start,'-.005'), ('COMMISSION',end,'-.0052495'), ('REALIZED_PNL',end,'-.499'),
        ('FUNDING_FEE',start+7*hour,first), ('FUNDING_FEE',start+15*hour,last)]]
    proof = dict(trade=trade, fills=fills, bills=bills, orders_matched=2, export_matches=True,
                 funding_times=[start+i*hour for i in (-9,-1,7,15,23)], bases={str(start):'100'})
    row, delta = settle(trade, proof)
    assert Decimal(str(row['净额'])) == Decimal(first)-Decimal('.51') and row['cost_bp'] == [5., 4.0476]
    # 前一期即使也漏了，仍要计入核差。只在末期漏记且不超过 62 秒时排掉末期。
    expected = -Decimal(first) if seen in ('last', 'none') else 0
    assert delta == expected + (Decimal('.00075050') if seen in ('first', 'none') and age > 62 else 0)
    # 两个方向都要对比。实付跨线和核差是两件事，末期在 62 秒内也可能影响撤下。
    assert [v.split()[1] for v in post('{\n  "真钱": {}\n}', [trade], lambda _: proof,
            '{"撤下":{"A":{"基点":-510,"笔":9}}}')[2] if '撤下' in v] == (
        ['实付应撤下'] if Decimal(first)<0 and seen in ('first','none') else
        ['原生提前撤下'] if Decimal(first)>0 and seen=='last' else [])
    if age == 62:
        trade['funding_fees'] = native + 1e-8
        with pytest.raises(ValueError, match='原生交收期次不明'):
            settle(trade, proof)
    with pytest.raises(ValueError, match='交收缺期'):
        settle(trade, dict(proof, bills=bills[:-1]))

    if age == 62 and seen in ('first', 'none'):
        # 同额时只认到一笔、反向抵消时认到零，都不能断言末期在不在。
        trade['funding_fees'] = float(first) if seen == 'first' else 0
        bills[-1]['income'] = first if seen == 'first' else str(-Decimal(first))
        with pytest.raises(ValueError, match='原生交收期次不明'):
            settle(trade, proof)


def test_pending_book_preserves_warning(tmp_path, monkeypatch):
    # 已有待交记录时不得覆盖，也不能把本次核差提醒吞掉。
    from ops import board
    (tmp_path/'host.json').write_text(board.json.dumps({'root': str(tmp_path)}))
    (tmp_path/'策略库/真钱').mkdir(parents=True)
    (tmp_path/'策略库/真钱/trades.json').write_text('[]')
    (tmp_path/'book').mkdir()
    monkeypatch.setattr(board.subprocess, 'check_output', lambda cmd, **kw: b'pending' if '-C' in cmd else b'main')
    monkeypatch.setattr('ops.research.整圈.post', lambda *args: ('changed', 'note', ['A 止损核差 0.00075050 USDT']))
    message = board.book(tmp_path)
    assert '上次工作树' in message and 'A 止损核差 0.00075050 USDT' in message and not list((tmp_path/'book').iterdir())


HOUR, START = 3600000, 1704074400000
def sold(native, tag='量成本', reason='elapsed'):
    # 合成空单，02:00 开、03:00 平，实付净额 -0.01。
    return dict(trade_id=2, strategy='BouncePair', enter_tag=tag, pair='AAVE/USDT:USDT', amount=.1, is_open=False, is_short=True,
                open_timestamp=START, close_timestamp=START+HOUR, open_rate=100, close_rate=100, stop_loss_abs=100, exit_reason=reason,
                funding_fees=0, close_profit_abs=float(native))


def exchange(bills=2):
    # 离线假接口，照 流水.py 问的几样回。
    sides = [('7', START, 'SELL'), ('8', START+HOUR, 'BUY')]
    return Mock(**{
        'fapiPrivateGetUserTrades.side_effect': lambda q: [dict(id=n, orderId=n, time=t, side=s, symbol='AAVEUSDT', qty='0.1', price='100', quoteQty='10',
                                                                commission='.005', commissionAsset='USDT', realizedPnl='0') for n, t, s in sides],
        'fapiPrivateGetIncome.side_effect': lambda q: [dict(tranId=n, time=t, symbol='AAVEUSDT', asset='USDT', incomeType='COMMISSION', income='-.005') for n, t, _ in sides[:bills]],
        'fapiPublicGetFundingRate.side_effect': lambda q: [dict(symbol='AAVEUSDT', fundingTime=START+i*HOUR) for i in (-10, -2, 6)],
        'fapiPublicGetKlines.side_effect': lambda q: [[q['startTime'], '100', '', '', '', '', q['endTime']]]})


def receipt(monkeypatch, root, trade, api):
    # 走 read 整条路，密钥、交易所和 Freqtrade 都是假的。
    native = trade | dict(orders=[dict(order_id=n, ft_order_side=s, filled=.1) for n, s in (('7', 'sell'), ('8', 'buy'))])
    (root/'trades.json').write_text(json.dumps([native]))
    real = 流水.Path.read_bytes
    monkeypatch.setattr(流水.Path, 'read_bytes', lambda p: b'{"exchange":{"key":"","secret":""},"api_server":{"username":"","password":""}}'
                        if str(p) == '/run/secrets/ft.json' else real(p))
    monkeypatch.setenv('RISK_DIR', str(root))
    monkeypatch.setenv('FT_URL', '')
    monkeypatch.setattr('ccxt.binanceusdm', lambda _: api)
    monkeypatch.setattr('freqtrade_client.ft_rest_client.FtRestClient', lambda *_: Mock(trade=lambda _: native))
    return 流水.read(2)


@pytest.mark.parametrize('reason', ['elapsed', 'uncovered', 'stoploss_on_exchange'])
@pytest.mark.parametrize('native,stop', [('-.01', False), ('-.0099', False), ('-.0101', False), ('-.00989999', True), ('-.01010001', True), ('-.0098', True), ('-.0102', True)])
def test_cost_gap(tmp_path, monkeypatch, native, stop, reason):
    # #284：怎么平的都比，恰好 0.0001 不报，正负超出都报。丞相上留下的那份，策略拿来判停不停。
    trade = sold(native, reason=reason)
    proof = receipt(monkeypatch, tmp_path, trade, exchange())
    new, _, alerts = post('{\n  "真钱": {}\n}', [trade], lambda _: proof, '{"撤下":{"量成本":{"天":14,"基点":-1530,"笔":18}}}')
    assert [a.split()[0] + a.split()[3] for a in alerts] == (['量成本笔核差'] if stop else [])
    row = json.loads((tmp_path/'cost-2.json').read_bytes())
    assert Decimal(row['净额']) == Decimal('-.01') and Decimal(row['原生']) == Decimal(native)
    assert next(iter(json.loads(new)['真钱'].values()))['净额'] == -.01


def test_cost_record(tmp_path, monkeypatch):
    # 流水没到齐不写，策略就等着。别的标签不写。记下的不符，后来相符了也不盖掉。
    with pytest.raises(ValueError, match='流水不齐'):
        receipt(monkeypatch, tmp_path, sold('-.01'), exchange(bills=1))
    receipt(monkeypatch, tmp_path, sold('-.0098', tag='SP02'), exchange())
    assert not (path := tmp_path/'cost-2.json').exists()
    for native, kept in ('-.0098', '-0.0098'), ('-.01', '-0.0098'), ('-.02', '-0.02'):
        receipt(monkeypatch, tmp_path, sold(native), exchange())
        assert json.loads(path.read_bytes())['原生'] == kept


def test_other_tags_keep_old_rule():
    # 别的标签只比交易所止损那一笔，和以前一样。
    for reason, want in ('elapsed', []), ('stoploss_on_exchange', ['SP02 止损核差 0.00020000 USDT']):
        trade = sold('-.0098', tag='SP02', reason=reason)
        proof = dict(export_matches=True, trade=trade, **流水.statement(trade | dict(
            orders=[dict(order_id=n, ft_order_side=s, filled=.1) for n, s in (('7', 'sell'), ('8', 'buy'))]), exchange()))
        assert post('{\n  "真钱": {}\n}', [trade], lambda _: proof)[2] == want
