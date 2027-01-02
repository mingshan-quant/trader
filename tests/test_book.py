from pathlib import Path
import json, runpy, shutil, subprocess
from decimal import Decimal
from unittest.mock import Mock
import pytest
from ops.research import 流水
from ops.research.整圈 import jst, settle, post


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
        assert settle(trade, proof)[1] == Decimal(str(trade['close_profit_abs'])) - sum(Decimal(r['income']) for r in bills)
    with pytest.raises(ValueError, match='交收缺期'):
        settle(trade, dict(proof, bills=bills[:-1]))

    if age == 62 and seen in ('first', 'none'):
        # 同额时只认到一笔、反向抵消时认到零，都不能断言末期在不在。
        trade['funding_fees'] = float(first) if seen == 'first' else 0
        bills[-1]['income'] = first if seen == 'first' else str(-Decimal(first))
        assert settle(trade, proof)[1] == Decimal(str(trade['close_profit_abs'])) - sum(Decimal(r['income']) for r in bills)


@pytest.mark.parametrize('content', ['pending', 'changed'])
def test_pending_book_preserves_warning(tmp_path, monkeypatch, capsys, desk, content):
    # 重建后核差照样报。专用树若被换成指向别处的链接，不能顺着它强删。
    from ops import board
    (desk[-1].parent/'trades.json').write_text('[]')
    path = tmp_path/'book/ops/research/登记.json'
    path.parent.mkdir(parents=True)
    path.write_text(content)
    head = tmp_path/'book/HEAD'
    head.write_text('old')
    monkeypatch.setattr('ops.research.整圈.post', lambda *args: ('changed', 'note', ['A 止损核差 0.00075050 USDT']))
    assert board.book(tmp_path) is None
    assert 'A 止损核差 0.00075050 USDT' in capsys.readouterr().out
    assert path.read_text() == 'changed' and head.read_text() == 'main'
    tree = tmp_path/'book'
    other = tree.rename(tmp_path/'other')
    tree.symlink_to(other)
    with pytest.raises(ValueError, match='链接'):
        board.book(tmp_path)
    assert path.read_text() == 'changed' and '止损核差' in capsys.readouterr().out


HOUR, START = 3600000, 1704074400000
def sold(native, tag='样本', reason='elapsed'):
    # 合成空单，02:00 开、03:00 平，实付净额 -0.01。
    return dict(trade_id=2, strategy='Example', enter_tag=tag, pair='AAVE/USDT:USDT', amount=.1, is_open=False, is_short=True,
                open_timestamp=START, close_timestamp=START+HOUR, open_rate=100, close_rate=100, stop_loss_abs=100, exit_reason=reason,
                funding_fees=0, close_profit_abs=float(native))


def exchange(bills=None, duration=HOUR, extra=(), symbol='AAVEUSDT'):
    # 离线假接口，照 流水.py 问的几样回。
    sides = [('7', START, 'SELL'), ('8', START+duration, 'BUY'), *extra]
    return Mock(**{
        'fapiPrivateGetAlgoOrder.return_value': dict(algoId='80', algoStatus='FINISHED', symbol=symbol, actualOrderId=8),
        'fapiPrivateGetUserTrades.side_effect': lambda q: [dict(id=n, orderId=n, time=t, side=s, symbol=symbol, qty='0.1', price='100', quoteQty='10',
                                                                commission='.005', commissionAsset='USDT', realizedPnl='0') for n, t, s in sides],
        'fapiPrivateGetIncome.side_effect': lambda q: [dict(tranId=n, time=t, symbol=symbol, asset='USDT', incomeType='COMMISSION', income='-.005') for n, t, _ in sides[:bills]],
        'fapiPublicGetFundingRate.side_effect': lambda q: [dict(symbol=symbol, fundingTime=START+i*HOUR, fundingRate='0.0001') for i in (-10, -2, 6)],
        'fapiPublicGetKlines.side_effect': lambda q: [[q['startTime'], '100', '', '', '', '', q['endTime']]]})


def exported(trade):
    close = ('80', 'stoploss') if trade['exit_reason'] == 'stoploss_on_exchange' else ('8', 'buy')
    return trade | dict(orders=[dict(order_id=n, ft_order_side=s, filled=.1) for n, s in (('7', 'sell'), close)])


def receipt(monkeypatch, root, trade, api):
    # 走 read 整条路，密钥、交易所和 Freqtrade 都是假的。
    native = exported(trade)
    (root/'trades.json').write_text(json.dumps([native]))
    real = 流水.Path.read_bytes
    monkeypatch.setattr(流水.Path, 'read_bytes', lambda p: b'{"exchange":{"key":"","secret":""},"api_server":{"username":"","password":""}}'
                        if str(p) == '/run/secrets/ft.json' else real(p))
    monkeypatch.setenv('RISK_DIR', str(root))
    monkeypatch.setenv('FT_URL', '')
    monkeypatch.setattr('ccxt.binanceusdm', lambda _: api)
    monkeypatch.setattr('freqtrade_client.ft_rest_client.FtRestClient', lambda *_: Mock(trade=lambda _: native))
    return 流水.read(2)


def test_funding_change(tmp_path, monkeypatch):
    # 表盖过平仓，8 小时改为 4 小时再改为 1 小时，05 点调回 08 点结算。零费率不出流水，非零少一笔都不行。
    duration = 3*HOUR + 60000
    trade, api = sold('-.011') | dict(close_timestamp=START+duration), exchange(duration=duration)
    first, second = START + 2*HOUR, START + 3*HOUR
    times = [first - 12*HOUR, first - 4*HOUR, first, second, second + 3*HOUR]
    api.fapiPublicGetFundingRate.side_effect = lambda q: [
        dict(symbol='AAVEUSDT', fundingTime=t+1, fundingRate='0.00000000' if t == first else '-0.0001') for t in times]
    bills = api.fapiPrivateGetIncome.side_effect({})
    api.fapiPrivateGetIncome.side_effect = lambda q: bills
    bill = dict(tranId='9', time=second, asset='USDT', symbol='AAVEUSDT', incomeType='FUNDING_FEE', income='-.001')
    bills.append(bill)
    proof = receipt(monkeypatch, tmp_path, trade, api)
    assert proof['funding_zero'] == [first+1] and proof['funding_times'] == [t+1 for t in times]
    assert settle(trade, proof)[0]['净额'] == -.011
    api.fapiPublicGetPremiumIndex.assert_not_called()
    for wrong in ([], [bill, dict(bill, tranId='10')], [bill, dict(bill, tranId='10', time=first)]):
        bills[2:] = wrong
        with pytest.raises(ValueError, match='交收缺期'):
            receipt(monkeypatch, tmp_path, trade, api)


@pytest.mark.parametrize('hours,opened,closed', [
    ((-10, -2, 14), 0, 8*HOUR), ((-2, 2, 10), 0, 8*HOUR),  # 缺 08 点
    ((-2, -1, 0, 1, 3, 4), 90*60000, 2*HOUR+5000),  # 03 点直接跳到 05 点
])
def test_funding_gap(capsys, desk, hours, opened, closed):
    run, trades, proofs, _, saved = desk
    trade = sold('-.01') | dict(open_timestamp=START+opened, close_timestamp=START+closed)
    trades.append(trade)
    proof = proofs[2] = split_fills(trade)
    proof['bases'][str(trade['close_timestamp']//HOUR*HOUR)] = '100'
    proof['funding_times'] = [START+i*HOUR for i in hours]
    if 2 in hours:
        proof['bills'].append(dict(time=START+2*HOUR, asset='USDT', incomeType='FUNDING_FEE', income='-.001'))
    out, keys = run(capsys)
    assert '交收缺期' in out and not keys and not (saved/'receipt-2.json').exists()


def test_funding_preview(tmp_path, monkeypatch):
    # 预告不能当成已公布的一期，间隔不合时等表补齐。旧凭据把预告并在表尾，照收。
    trade, api = sold('-.01'), exchange()
    times = [START-i*HOUR for i in (10, 2)]
    api.fapiPublicGetFundingRate.side_effect = lambda q: [dict(symbol='AAVEUSDT', fundingTime=t, fundingRate='.01') for t in times]
    api.fapiPublicGetPremiumIndex.return_value = dict(symbol='AAVEUSDT', time=START+2*HOUR, nextFundingTime=START+6*HOUR)
    proof = receipt(monkeypatch, tmp_path, trade, api)
    assert proof['funding_times'] == times and proof['next_funding'] == START+6*HOUR
    legacy = dict(proof)
    legacy.pop('funding_zero')
    legacy['funding_times'] = times + [legacy.pop('next_funding')]
    assert settle(trade, legacy) == settle(trade, proof)
    api.fapiPublicGetPremiumIndex.return_value['nextFundingTime'] += HOUR
    with pytest.raises(ValueError, match='交收缺期'):
        receipt(monkeypatch, tmp_path, trade, api)


@pytest.mark.parametrize('delay', [5000, 15000, 15001])
def test_opening_funding(delay):
    trade = sold('-.011') | dict(open_timestamp=START+delay)
    proof = split_fills(trade)
    proof['funding_times'] = [START+i*HOUR+1 for i in (-16, -8, 0, 8)]
    proof['funding_checks'] = []
    assert settle(trade, proof)[0]['净额'] == -.01  # 开仓前的期没收就不添
    proof['bills'].append(dict(time=START, asset='USDT', incomeType='FUNDING_FEE', income='-.001'))
    proof['funding_checks'].append((START, '-0.0001', '-.001', None))
    if delay <= 15000:
        row, _ = settle(trade, proof)
        assert row['净额'] == -.011 and row['资金费'] == '-0.001'
    else:
        with pytest.raises(ValueError, match='交收缺期'):
            settle(trade, proof)


@pytest.mark.parametrize('offset', [-10000, HOUR+10000, HOUR//2])
def test_neighbour_trade(tmp_path, monkeypatch, offset):
    trade, api = sold('-.01'), exchange(extra=[('9', START+offset, 'SELL')])
    if 0 < offset < HOUR:
        with pytest.raises(KeyError):
            receipt(monkeypatch, tmp_path, trade, api)
    else:
        assert settle(trade, receipt(monkeypatch, tmp_path, trade, api))[0]['净额'] == -.01


def test_only_exchange_stop_is_compared(tmp_path, monkeypatch):
    # 核差只比交易所止损那一笔。
    for reason, want in ('elapsed', []), ('stoploss_on_exchange', ['样本 止损核差 0.00020000 USDT']):
        trade = exported(sold('-.0098', reason=reason))
        proof = receipt(monkeypatch, tmp_path, trade, exchange())
        assert post('{\n  "真钱": {}\n}', [trade], lambda _: proof)[2] == want


WEEK = 7 * 24 * HOUR
def long_hold(cut, days=15):
    # 合成多单，平仓首笔在 cut 毫秒处成交一半，剩余到第 15 天才平。资金费 8 小时一期，其中一期正好落在第二段的头一毫秒。
    # 假交易所照币安的规矩：一次超过 7 天就拒，两头的毫秒都算，满 1000 条就截断。
    begin = START - 60000
    end = START + days * 24 * HOUR
    trade = dict(trade_id=2, strategy='X', enter_tag='样本', pair='ETH/USDT:USDT', amount=.1, is_open=False, is_short=False,
                 open_timestamp=START, close_timestamp=end, open_rate=100, close_rate=100, stop_loss_abs=95, exit_reason='trailing_stop_loss',
                 funding_fees=0, close_profit_abs=0, orders=[dict(order_id=n, ft_order_side=s, filled=q) for n, s, q in (('7', 'buy', .1), ('8', 'sell', .05), ('9', 'sell', .05))])
    fills = [dict(id=n, orderId=n, time=t, side=s, symbol='ETHUSDT', qty=q, price='100', quoteQty=v, commission=c, commissionAsset='USDT', realizedPnl='0')
             for n, t, s, q, v, c in (('7', START, 'BUY', '0.1', '10', '.005'), ('8', begin + cut, 'SELL', '0.05', '5', '.0025'), ('9', end, 'SELL', '0.05', '5', '.0025'))]
    grid = [begin + i * 8 * HOUR for i in range(-3, days * 3 + 3)]
    income = [dict(tranId=r['id'], time=r['time'], symbol='ETHUSDT', asset='USDT', incomeType='COMMISSION', income='-' + r['commission']) for r in fills]
    income += [dict(tranId=f'f{t}', time=t, symbol='ETHUSDT', asset='USDT', incomeType='FUNDING_FEE', income=f'-0.0000{i + 11}') for i, t in enumerate(grid) if START < t < end]
    asked = []
    def serve(rows):
        def fetch(q):
            assert 0 <= q['endTime'] - q['startTime'] < WEEK, '一次最多 7 天'
            asked.append((q['startTime'], q['endTime']))
            return sorted((r for r in rows if q['startTime'] <= r['time'] <= q['endTime']), key=lambda r: r['time'])[:q['limit']]
        return fetch
    api = Mock(**{'fapiPrivateGetUserTrades.side_effect': serve(fills), 'fapiPrivateGetIncome.side_effect': serve(income),
                  'fapiPublicGetFundingRate.side_effect': lambda q: [dict(symbol='ETHUSDT', fundingTime=t, fundingRate='0.0001') for t in grid],
                  'fapiPublicGetKlines.side_effect': lambda q: [[q['startTime'], '100', '', '', '', '', q['endTime']]]})
    return trade, api, fills, income, asked


@pytest.mark.parametrize('cut', [WEEK - 1, WEEK, 2 * WEEK - 1, 2 * WEEK])
def test_long_hold(cut):
    # 拿过 7 天的也要能入账。段末、段首恰好落一笔成交或交收，都只算一次。
    trade, api, fills, income, asked = long_hold(cut)
    assert START - 60000 + WEEK in [r['time'] for r in income if r['incomeType'] == 'FUNDING_FEE']
    proof = dict(export_matches=True, trade=trade, **流水.statement(trade, api))
    assert [r['time'] for r in proof['fills']] == [r['time'] for r in fills]
    assert sorted((r['time'], r['income']) for r in proof['bills']) == sorted((r['time'], r['income']) for r in income)
    assert len(asked) == 6 and asked[:3] == asked[3:]  # 成交和资金流水各三段
    assert asked[0][0] == START - 60000 and asked[2][1] == trade['close_timestamp'] + 60000 and all(b[0] == a[1] + 1 for a, b in zip(asked[:2], asked[1:3]))
    row, _ = settle(trade, proof)
    total = {kind: sum(Decimal(r['income']) for r in income if r['incomeType'] == kind) for kind in ('COMMISSION', 'FUNDING_FEE')}
    assert (-Decimal(row['手续费USDT']), Decimal(row['资金费'])) == tuple(total.values())
    assert Decimal(str(row['净额'])) == sum(total.values())


def test_long_hold_short_of_rows():
    # 中间一段少一期资金费，或一段满 1000 条可能被截断，都不给实付。
    trade, api, _, income, _ = long_hold(WEEK)
    income.pop(20)
    api.fapiPrivateGetIncome.side_effect = lambda q: [r for r in income if q['startTime'] <= r['time'] <= q['endTime']]
    with pytest.raises(ValueError, match='交收缺期'):
        settle(trade, dict(export_matches=True, trade=trade, **流水.statement(trade, api)))
    api.fapiPrivateGetIncome.side_effect = lambda q: [dict(income[0], tranId=i) for i in range(1000)]
    with pytest.raises(ValueError, match='未对平'):
        流水.statement(trade, api)


def test_incomplete_receipt_not_handed_over(tmp_path, monkeypatch):
    # 哪个标签流水不齐都不交凭据，在丞相那头就拦下。
    with pytest.raises(ValueError, match='流水不齐'):
        receipt(monkeypatch, tmp_path, sold('-.01'), exchange(bills=1))


def later(trade, proof, number, hours=2, **change):
    # 照样再来一笔，晚几小时，编号另给。
    move = hours * HOUR
    trade = trade | dict(trade_id=number, open_timestamp=trade['open_timestamp'] + move, close_timestamp=trade['close_timestamp'] + move) | change
    return trade, proof | dict(trade=trade, bases={str(int(k) + move): v for k, v in proof['bases'].items()}, funding_times=[t + move for t in proof['funding_times']],
                               **{k: [r | dict(time=r['time'] + move) for r in proof[k]] for k in ('fills', 'bills')})


def ledger(rows):
    return json.dumps({'真钱': rows}, ensure_ascii=False, indent=2)


def legacy(trade, entry='.003', exit_fee='.007'):
    return {'规则基线': '#1 Example-A', '合约': trade['pair'], '入场JST': jst(trade['open_timestamp']), '退出JST': jst(trade['close_timestamp']),
            '入场费': entry, '出场费': exit_fee, '毛额USDT': '0', '资金费': '0', '实付净额USDT': '-.01'}


def split_fills(t, fees=('.001', '.002', '.003', '.004')):
    enter, leave = ('SELL', 'BUY') if t['is_short'] else ('BUY', 'SELL')
    fills = [dict(time=ms, side=side, qty='.05', price='100', quoteQty='5', commissionAsset='USDT', commission=fee, realizedPnl='0')
             for ms, side, parts in ((t['open_timestamp'], enter, fees[:2]), (t['close_timestamp'], leave, fees[2:])) for fee in parts]
    bills = [dict(time=r['time'], asset='USDT', incomeType='COMMISSION', income='-' + r['commission']) for r in fills]
    return dict(trade=t, fills=fills, bills=bills, orders_matched=2, export_matches=True,
                funding_times=[START+i*HOUR for i in (-10, -2, 6)], bases={str(START): '100', str(START+HOUR): '100'})


@pytest.mark.parametrize('short', [False, True])
def test_legacy_fees_by_side(short):
    # 同一秒内两次开平，另一个合约同时开平。每边同价成交两次，三笔总费用都一样。
    first = sold('-.01') | dict(is_short=short, open_timestamp=START+101, close_timestamp=START+201)
    second = first | dict(trade_id=3, open_timestamp=START+301, close_timestamp=START+401)
    other = first | dict(trade_id=4, pair='LINK/USDT:USDT')
    proofs = {2: split_fills(first), 3: split_fills(second, ['.002', '.002', '.003', '.003']),
              4: split_fills(other, ['.001', '.001', '.004', '.004'])}
    rows = {'丙': legacy(other, '.002', '.008'), '乙': legacy(second, '.004', '.006'), '甲': legacy(first)}
    trades = [second, first, other]
    text = ledger(rows)
    same, _, alerts = post(text, trades, proofs.__getitem__)
    assert same == text and not alerts
    del rows['甲']
    new, _, alerts = post(ledger(rows), trades[::-1], proofs.__getitem__)
    assert not alerts and json.loads(new)['真钱'] == rows | {'20240101-样本-2': settle(first, proofs[2])[0]}
    assert post(new, trades, proofs.__getitem__)[0] == new
    rows['甲'] = legacy(first, '.007', '.003')
    with pytest.raises(ValueError, match='历史实付记录不符'):
        post(ledger(rows), trades, proofs.__getitem__)


@pytest.mark.parametrize('change', [dict(strategy='Other'), dict(trade_id=3)])
def test_missing_receipt_identity(change):
    trade = sold('-.01')
    text = ledger({'甲': legacy(trade)}) if 'strategy' in change else post(ledger({}), [trade], lambda _: split_fills(trade))[0]
    assert post(text, [trade], {}.__getitem__)[0] == text
    with pytest.raises(ValueError, match='已平与登记对不上'):
        post(text, [trade | change], {}.__getitem__)


def test_missing_receipts_need_distinct_rows():
    # 候选分别为 {甲}、{甲}、{乙, 丙}。三行都有人认，前两笔却只能认同一行。
    def trades(seconds):
        return [sold('-.01') | dict(trade_id=i, open_timestamp=START+s*1000, close_timestamp=START+s*1000+5000)
                for i, s in enumerate(seconds, 1)]
    text = ledger({k: legacy(t) for k, t in zip('甲乙丙', trades([0, 200, 220]))})
    with pytest.raises(ValueError, match='已平与登记对不上'):
        post(text, trades([0, 20, 210]), {}.__getitem__)
    # 第一笔能配两行，第二笔只能配甲。第一笔让出甲就能一一对上。
    text = ledger({k: legacy(t) for k, t in zip('甲乙', trades([80, 0]))})
    assert post(text, trades([40, 100]), {}.__getitem__)[0] == text


@pytest.fixture
def desk(tmp_path, monkeypatch):
    # 走 board.book 整条路，只把 git 和丞相换成假的。proofs 是丞相答得出的凭据，值是异常就照抛。
    from ops import board
    root, trades, proofs, config, told = tmp_path/'root', [], {}, {'撤下': {'样本': {'天': 365, '基点': -1530, '笔': 9}}}, {'真钱': {}}
    (root/'策略库/真钱').mkdir(parents=True)
    (tmp_path/'host.json').write_text(json.dumps({'root': str(root)}))
    def git(cmd, **_):
        if '-C' in cmd: return (tmp_path/'book/HEAD').read_bytes()
        if 'remove' in cmd:
            assert '--force' in cmd and (tmp_path/'book').samefile(cmd[-1])
            shutil.rmtree(tmp_path/'book')
        if 'add' in cmd:
            assert '-f' in cmd and '--detach' in cmd and cmd[-1] == 'main' and (tmp_path/'book').resolve() == Path(cmd[-2]).resolve()
            assert not (tmp_path/'book').exists()
            (tmp_path/'book/ops/research').mkdir(parents=True)
            (tmp_path/'book/HEAD').write_text(cmd[-1])
        return json.dumps(told if cmd[-1].endswith('登记.json') else config, ensure_ascii=False, indent=2).encode() if cmd[1] == 'show' else b'main'
    def fetch(_, number):
        if isinstance(proofs[number], Exception): raise proofs[number]
        return proofs[number]
    monkeypatch.setattr(board.subprocess, 'check_output', git)
    monkeypatch.setattr(board, 'fetch_receipt', fetch)
    def run(capsys):
        (root/'策略库/真钱/trades.json').write_text(json.dumps(trades))
        assert board.book(tmp_path) is None
        path = tmp_path/'book/ops/research/登记.json'
        told.update(json.loads(path.read_text()) if path.exists() else {})  # 当作已合入
        return capsys.readouterr().out, [k.rsplit('-', 1)[1] for k in told['真钱']]
    return run, trades, proofs, config, root/'策略库/真钱/核对'


@pytest.mark.parametrize('why,said', [(ValueError('交易 2 未取得完整流水'), '交易 2 未取得完整流水'), (subprocess.TimeoutExpired(['ssh', '不该印出来'], 40), 'TimeoutExpired')])
def test_one_stuck(tmp_path, monkeypatch, capsys, desk, why, said):
    # 一笔查不全只停这一笔，写明是哪笔、为什么，后面平仓的照样入账。查得到了再补上。
    run, trades, proofs, _, saved = desk
    trade = exported(sold('-.01'))
    proof = receipt(monkeypatch, tmp_path, trade, exchange())
    after, good = later(trade, proof, 3)
    trades += [trade, after]
    proofs.update({2: why, 3: good})
    out, keys = run(capsys)
    assert keys == ['3'] and '第 2 笔 AAVE/USDT:USDT 没核平' in out and said in out and '没核平 1 笔' in out and '不该印出来' not in out
    assert [p.name for p in saved.iterdir()] == ['receipt-3.json']
    proofs[2] = proof
    out, keys = run(capsys)
    assert sorted(keys) == ['2', '3'] and '没核平' not in out
    # 已入账的凭据丢了又查不到，也不挡新的，台账原样留着。
    (saved/'receipt-2.json').unlink()
    proofs[2] = why
    last, proofs[4] = later(trade, proof, 4, hours=4)
    trades.append(last)
    out, keys = run(capsys)
    assert sorted(keys) == ['2', '3', '4'] and '第 2 笔' in out
    # 台账里有、成交里没有的，还是整个不写。
    trades.pop(0)
    with pytest.raises(ValueError, match='对不上'):
        run(capsys)


@pytest.mark.parametrize('stored', [False, True])
def test_unsettled_receipt_not_saved(tmp_path, monkeypatch, capsys, desk, stored):
    # 流水齐了，但原生记的平仓均价不对。没对平的不落盘，原生自己改对后重跑就补上。以前存下的没对平的，也会重新取。
    run, trades, proofs, _, saved = desk
    good = exported(sold('-.01'))
    bad = good | dict(close_rate=100.01)
    proofs[2] = receipt(monkeypatch, tmp_path, bad, exchange())
    after, proofs[3] = later(good, receipt(monkeypatch, tmp_path, good, exchange()), 3)
    trades += [bad, after]
    if stored:
        saved.mkdir()
        (saved/'receipt-2.json').write_text(json.dumps(proofs[2]))
    out, keys = run(capsys)
    assert keys == ['3'] and '第 2 笔 AAVE/USDT:USDT 没核平，这笔不入账，别的照常：数量或均价不符' in out
    assert (saved/'receipt-3.json').exists() and (saved/'receipt-2.json').exists() is stored
    trades[0], proofs[2] = good, receipt(monkeypatch, tmp_path, good, exchange())
    out, keys = run(capsys)
    assert sorted(keys) == ['2', '3'] and '没核平' not in out
    assert json.loads((saved/'receipt-2.json').read_bytes()) == proofs[2]
    # 对平的存下就不再取。
    proofs.clear()
    assert '没核平' not in run(capsys)[0]


def test_stuck_exit_code(tmp_path, monkeypatch, capsys, desk):
    # 照命令行那样跑：卡住一笔，别的照常进工作树，退出码不为 0。都对平了退出码是 0。
    from ops import board
    _, trades, proofs, _, saved = desk
    trade = exported(sold('-.01'))
    proof = receipt(monkeypatch, tmp_path, trade, exchange())
    after, proofs[3] = later(trade, proof, 3)
    trades += [trade, after]
    (saved.parent/'trades.json').write_text(json.dumps(trades))
    state = tmp_path/'home/Library/Application Support/mingshan-quant'
    state.parent.mkdir(parents=True)
    state.symlink_to(tmp_path)
    monkeypatch.setattr('pathlib.Path.home', lambda: tmp_path/'home')
    monkeypatch.setattr('sys.argv', ['ops.board', 'book'])
    def ssh(cmd, **_):
        number = int(cmd[-1].split()[-1])
        return Mock(returncode=number not in proofs, stdout=json.dumps(proofs.get(number)), stderr=b'')
    monkeypatch.setattr(subprocess, 'run', ssh)
    def code():
        with pytest.raises(SystemExit) as e:
            runpy.run_path(board.__file__, run_name='__main__')
        return e.value.code
    # 退出时带话，Python 把话印到标准错误，退出码是 1。
    assert code() == '卡住 1 笔没核平，重跑 book 会重新取' and '没核平 1 笔' in capsys.readouterr().out
    assert [k.rsplit('-', 1)[1] for k in json.loads((tmp_path/'book/ops/research/登记.json').read_text())['真钱']] == ['3']
    # 工作树还没合入，也照样报卡住几笔。
    trades.append(later(trade, proof, 4, hours=4)[0])
    (saved.parent/'trades.json').write_text(json.dumps(trades))
    assert '卡住 2 笔' in code()
    trades.pop()
    (saved.parent/'trades.json').write_text(json.dumps(trades))
    proofs[2] = proof
    assert code() is None


def test_stuck_cuts_threshold(tmp_path, monkeypatch):
    # 同一标签有一笔没核平，撤下线只比到它前面。样本两笔合计两边都到线，缺了头一笔去比，会误报成只有实付到线。别的标签照比。
    trade = exported(sold('-.01'))
    proof = receipt(monkeypatch, tmp_path, trade, exchange())
    pairs = [later(trade, proof, n, hours=2*n, enter_tag=tag, close_profit_abs=-.0098) for n, tag in ((3, '样本'), (4, '样本'), (5, 'A'))]
    proofs = {t['trade_id']: p for t, p in pairs}
    rules = json.dumps({'撤下': {tag: {'基点': -9.9} for tag in ('样本', 'A')}})
    def book(): return post('{\n  "真钱": {}\n}', [t for t, _ in pairs], proofs.__getitem__, rules)[2]
    assert book() == ['A 实付应撤下']
    del proofs[3]
    assert [a.split('，')[0] for a in book()] == ['第 3 笔 AAVE/USDT:USDT 没核平', 'A 实付应撤下']


@pytest.mark.parametrize('first,then,gap,said', [
    # 每笔实付 -10 基点，两笔到线。原生先平的记成 first，后平的记成 then，后平的编号在前，标签按候选号合着算。
    ('.02', '-.03', 2, ['样本 实付应撤下']),  # 先赚后亏，原生合计 -10，没到过线。照编号加先是 -30，会漏报
    ('-.03', '.02', 2, []),  # 先亏到线再赚回来，两边都该撤下。照编号加先是 +20，会误报
    ('-.03', '.02', 0, ['样本 实付应撤下']),  # 同一刻平的按编号，原生先是 +20
])
def test_threshold_by_close(tmp_path, monkeypatch, first, then, gap, said):
    trade = exported(sold('-.01'))
    proof = receipt(monkeypatch, tmp_path, trade, exchange())
    early, paid = later(trade, proof, 3, enter_tag='样本.1', close_profit_abs=float(first))
    late, owed = later(trade, proof, 2, hours=2+gap, enter_tag='样本.2', close_profit_abs=float(then), pair='LINK/USDT:USDT')
    proofs = {3: paid, 2: owed}
    # 传入次序和排好的正相反：不同刻的先传后平的，同一刻的先传编号大的。
    rows = [late, early] if gap else [early, late]
    def book(): return [a.split('，')[0] for a in post('{\n  "真钱": {}\n}', rows, proofs.__getitem__, '{"撤下":{"样本":{"基点":-19.9}}}')[2]]
    assert book() == said
    if gap:  # 后平的没核平，不挡先平的那笔。先平的没核平，后平的不单独比。
        del proofs[2]
        assert book() == ['第 2 笔 LINK/USDT:USDT 没核平'] + ['样本 原生提前撤下'] * (first == '-.03')
        proofs = {2: owed}
        assert book() == ['第 3 笔 AAVE/USDT:USDT 没核平']


# 旧仓回执。首单分两笔成交，退出只成了一部分，1 毫秒后又有一笔迟到的入场成交。
LATE = [('BUY', '1576.87', '0.120', 0), ('SELL', '1576.53', '0.030', 7*HOUR),
        ('BUY', '1576.81', '0.041', 7*HOUR+1)]
PARTIAL = LATE + [('SELL', '1576.47', '0.050', 15*HOUR), ('SELL', '1575.19', '0.081', 23*HOUR)]


def settled_fills(orders=PARTIAL, reason='exit_signal'):
    # 原生用 Trade 记账。交易所按持仓均价逐笔算盈亏，取到第八位，交收落在相邻成交之间。
    from datetime import UTC, datetime
    from freqtrade.persistence import Order, Trade, init_db
    init_db('sqlite://')
    fills, bills, held, spent = [], [], Decimal(0), Decimal(0)
    native = Trade(id=2, pair='ETH/USDT:USDT', base_currency='ETH', stake_currency='USDT', exchange='binance', strategy='Example', enter_tag='样本', is_short=False, is_open=True, amount=0,
                   stake_amount=0, open_rate=float(orders[0][1]), trading_mode='futures', leverage=1, fee_open=.0005, fee_close=.0005, open_date=datetime.fromtimestamp(START/1000, UTC),
                   amount_precision=.001, price_precision=.01, precision_mode=4, precision_mode_price=4, contract_size=1)
    native.adjust_stop_loss(native.open_rate, -.05, initial=True)
    grid = list(range(START - 2*HOUR, START + orders[-1][3] + 9*HOUR, 8*HOUR))
    at = START
    for i, (side, price, qty, offset) in enumerate(orders):
        before, at, price, qty = at, START + offset, Decimal(price), Decimal(qty)
        paid = {t: f'-0.0000{t // HOUR % 89 + 10}' for t in grid if before < t < at}
        bills += [dict(time=t, asset='USDT', incomeType='FUNDING_FEE', income=v) for t, v in paid.items()]
        native.orders.append(Order(ft_order_side=side.lower(), ft_pair=native.pair, ft_is_open=False, ft_amount=float(qty), ft_price=float(price), order_id=str(i), status='closed', filled=float(qty),
                                   average=float(price), cost=float(price*qty), funding_fee=sum(map(float, paid.values())), order_filled_date=datetime.fromtimestamp(at/1000, UTC)))
        for part in ([qty/2, qty/2] if i == 0 else [qty]):
            gain = Decimal(0) if side == 'BUY' else ((price - spent/held) * part).quantize(Decimal('1e-8'))
            fee = price * part * Decimal('.0005')
            fills.append(dict(time=at, side=side, qty=str(part), price=str(price), quoteQty=str(price*part), commissionAsset='USDT', commission=str(fee), realizedPnl=str(gain)))
            bills += [dict(time=at, asset='USDT', incomeType='COMMISSION', income=str(-fee))] + [dict(time=at, asset='USDT', incomeType='REALIZED_PNL', income=str(gain))] * bool(gain)
            spent, held = (spent + price*part, held + part) if side == 'BUY' else (spent - part*spent/held, held - part)
        native.recalc_trade_from_orders()
    native.exit_reason = reason
    native.close(float(orders[-1][1]), show_msg=False)
    native.stop_loss = float(orders[-1][1])
    trade = native.to_json() | dict(open_timestamp=START, close_timestamp=at)
    return trade, dict(trade=trade, export_matches=True, orders_matched=len(orders), fills=fills, bills=bills, funding_times=grid,
                       bases={str(t // HOUR * HOUR): b for t, b in ((START, '1576'), (at, '1575'))})


@pytest.mark.parametrize('orders', [
    PARTIAL,
    LATE + [('SELL', '1575.90', '0.131', 15*HOUR)],
    [('BUY', '1576.33', '0.014', 0), ('BUY', '1576.30', '0.011', 61000), ('SELL', '1575.12', '0.025', 7*HOUR)],
])
def test_partial_fills_settle(orders):
    # 净额按实付，和原生只差浮点尾数。滑点量首张入场和末张退出。
    trade, proof = settled_fills(orders)
    row, diff = settle(trade, proof)
    assert diff is None and row['净额'] == float(sum(Decimal(r['income']) for r in proof['bills']))
    assert row['净额'] == pytest.approx(trade['close_profit_abs'], abs=1e-5)
    assert Decimal(row['手续费USDT']) == sum(Decimal(f['commission']) for f in proof['fills'])
    assert Decimal(row['资金费']) == sum(Decimal(r['income']) for r in proof['bills'] if r['incomeType'] == 'FUNDING_FEE')
    head, out = Decimal(orders[0][1]), Decimal(orders[-1][1])
    assert row['cost_bp'] == [pytest.approx(float((head / 1576 - 1) * 10000) + 5, abs=1e-3), pytest.approx(float((1 - out / 1575) * 10000) + 5, abs=1e-3)]


def test_partial_fills_stop_on_exchange():
    # 被交易所止损打掉的，多笔入场也要认得出资金费期次，核差照报。
    trade, proof = settled_fills(reason='stoploss_on_exchange')
    row, diff = settle(trade, proof)
    assert abs(diff) < Decimal('1e-5') and row['cost_bp'][1] == 5
    assert abs(settle(trade | dict(close_profit_abs=trade['close_profit_abs'] + .01), proof | dict(trade=trade | dict(close_profit_abs=trade['close_profit_abs'] + .01)))[1]) > Decimal('.009')


@pytest.mark.parametrize('spoil', ['先出后进', '没平光', '半路平光', '平过头', '均价', '数量', '少一笔'])
def test_partial_fills_refused(spoil):
    # 配不上的一律不入账。
    trade, proof = settled_fills()
    fills = proof['fills']
    if spoil == '先出后进': proof['fills'] = [fills[2] | dict(time=START), *fills[:2], *fills[3:]]
    if spoil == '没平光': fills[-1] |= dict(qty='0.080')
    if spoil in ('半路平光', '平过头'):
        # 卖出总量仍对，必须逐笔按时间核对余量才能发现。
        fills[2]['qty'], fills[4]['qty'], fills[5]['qty'] = ('0.120', '0.020', '0.021') if spoil == '半路平光' else ('0.121', '0.020', '0.020')
    if spoil == '均价': trade['open_rate'] += .02
    if spoil == '数量': trade['amount'] = .080
    if spoil == '少一笔': del fills[4]
    why = '成交方向或次序不符' if spoil in ('先出后进', '半路平光', '平过头') else None
    with pytest.raises(ValueError, match=why):
        settle(trade, proof)


def test_partial_fills_threshold():
    # 撤下按全部入场名义折算，迟到成交也计入同一笔。
    trade, proof = settled_fills(LATE + [('SELL', '1560.00', '0.131', 15*HOUR)])
    spent = sum(Decimal(p) * Decimal(q) for side, p, q, _ in LATE if side == 'BUY')
    bp = 10000 * sum(Decimal(r['income']) for r in proof['bills']) / spent
    trade['close_profit_abs'] = float(Decimal(str(trade['close_profit_abs'])) + spent * Decimal('.0002'))  # 原生少记两个基点的亏
    def book(line): return [a.split('，')[0] for a in post('{\n  "真钱": {}\n}', [trade], lambda _: proof, json.dumps({'撤下': {'样本': {'基点': float(line), '笔': 9}}}))[2]]
    assert (book(bp - 1), book(bp + 1), book(bp + 3)) == ([], ['样本 实付应撤下'], [])


def test_quarter_zero_bound(tmp_path, monkeypatch):
    from datetime import date
    from ops import board
    cash = tmp_path/'策略库/真钱'
    cash.mkdir(parents=True)
    (cash/'trades.json').write_text('[]')
    monkeypatch.setattr('ops.research.整圈.post', lambda text, *a, **kw: (text, '', []))
    monkeypatch.setattr(board, 'add', Mock())
    def report(base, last):
        # 末日比前 29 天多出 d，样本标准误为 d/30，下限为 base − (t₂₉ − 1)d/30。
        rows = {str(i): {'退出JST': f'2024-01-{i:02}', '净额': 'base' if i < 30 else 'last'} for i in range(1, 31)}
        raw = ledger(rows).replace('"base"', base).replace('"last"', last).encode()
        monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: raw)
        return board.quarter(tmp_path, tmp_path, raw, date(2024, 4, 1).timetuple())
    # 三个末日净额转成浮点后相同，复用同季报告也必须分清。
    assert '95% 下限每天 0 USDT，未达标。' in report('1.045229642133', '31.045229642133')
    assert '95% 下限每天 3.484e-19 USDT，达标。' in report('1.045229642133', '31.04522964213299999')
    assert '95% 下限每天 -3.484e-19 USDT，未达标。' in report('1.045229642133', '31.04522964213300001')
    # 下限都恰为 1/64，即使输入超过 28 位，四位有效数字仍在中点取偶。
    assert '95% 下限每天 0.01562 USDT，达标。' in report('1.060854642133', '31.060854642133')
    assert '95% 下限每天 0.01562 USDT，达标。' in report(
        '1.0608546421330000000000000000000001045229642133', '31.0608546421330000000000000000000031045229642133')



@pytest.mark.parametrize("days", [0, 1, 29, 30])
def test_quarter_accumulates(tmp_path, monkeypatch, days):
    # 上季 29 天全赚，当季只有亏损。第一天平仓后样本满 30 天，不改变之前的季报。
    from datetime import date
    from ops import board
    cash = tmp_path/'策略库/真钱'
    cash.mkdir(parents=True)
    (cash/'trades.json').write_text('[]')
    monkeypatch.setattr('ops.research.整圈.post', lambda text, *a, **kw: (text, '', []))
    monkeypatch.setattr(board, 'add', Mock())
    rows = {f'a{i}': {'退出JST': f'2024-12-{i:02}', '净额': 10} for i in range(3, 32)}
    rows.update({f'b{i}': {'退出JST': f'2025-01-{i:02}', '净额': -1} for i in range(1, days+1)})
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: raw)
    rows['later'] = {'退出JST': '2025-04-01', '净额': -1000}
    raw = ledger(rows).encode()
    for _ in range(2):
        result = board.quarter(tmp_path, tmp_path, raw, date(2025, 4, 1).timetuple())
        assert f'2025-03-31 季末，累计策略平仓 {29+days} 天，净收益 {290-days:+.8f} USDT' in result
        assert '不足 30 天，未判定。' in json.loads((cash/'G1-2024-12-31.json').read_text())['结果']
        if days:
            assert '95% 下限每天' in result and '，达标。' in result
        else:
            assert '不足 30 天，未判定。' in result and '95% 下限每天' not in result


def test_missing_filled_trade(tmp_path):
    from ops.backup import collect
    src, wake = tmp_path/'incoming', tmp_path/'wake'
    src.mkdir()
    t = dict(sold('0'), is_open=True, close_timestamp=None, orders=[dict(ft_order_side='sell', filled=.01)])
    def send(rows):
        (src/'trades.json').write_text(json.dumps(rows))
        collect(src, tmp_path, wake)
        return json.loads((tmp_path/'trades.json').read_text())
    send([t, dict(t, trade_id=9, orders=[])])
    assert send([t]) == [t]  # 只撤了未成单
    assert send([dict(t, orders=[])]) == [t]  # 换版回退到第一次成交以前
    assert send([]) == [t]  # 成交单恰在两次导出之间平仓
    assert send([sold('0')]) == [sold('0')]


@pytest.mark.parametrize("locked,late", [(True,False), (False,False), (False,True)])
@pytest.mark.parametrize("source", ["recheck", "late_cut"])
def test_quarter_during_review(tmp_path, monkeypatch, locked, late, source):
    from datetime import UTC, datetime
    from ops import board
    from ops.backup import mirror
    from ops.risk.nav import encode, sha256
    src, peer = tmp_path/"src", tmp_path/"halt-backup-v5"
    src.mkdir()
    peer.mkdir()
    end = int(datetime(2024,3,31,15,tzinfo=UTC).timestamp())
    cash = tmp_path/"策略库/真钱"
    cash.mkdir(parents=True)
    (cash/"trades.json").write_text("[]")
    raw = ledger({"1": {"退出JST": "2024-03-31", "净额": -1}}).encode()
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: raw)
    monkeypatch.setattr("ops.research.整圈.post", lambda text, *a, **kw: (text, "", []))
    monkeypatch.setattr(board, "add", Mock())
    def report():
        return board.quarter(tmp_path, tmp_path, raw, datetime(2024,4,1).timetuple())
    def send(seq, at, value, peak, **extra):
        nav = dict(at=at, ms=at*1000, value=value, peak=peak, sure=True, shares="100", locked=False, ledger=[]) | extra
        row = dict(state=dict(sequence=seq,nav=nav))
        row["digest"] = sha256(encode(row)).hexdigest()
        (src/"journal.ndjson").write_bytes(encode(row)+b"\n")
        (src/".tip").write_text(row["digest"])
        mirror(src, peer)
        assert (peer/"journal.ndjson").read_bytes() == (src/"journal.ndjson").read_bytes()
    send(1, end-600, "1", "1")
    send(2, end-6, "79/100" if locked else "9/8", "1", locked=locked,
         **{source:dict(high="1" if locked else "5/4")})
    drop = "23:59:54 JST 离峰值回撤 " + ("21.0000%" if locked else "10.0000%")
    assert drop+"（待核）" in report()
    if not locked:
        # 后一季即便再创新高，也不能冲掉上一季最后时刻的回撤。若另有上季划转就还不能确认。
        send(3, end+20, "2", "2", late_cut=dict(high="2"))
        assert drop+"（待核）" in report()
        send(4, end+7300, "2", "2", ledger=[dict(ms=(end-12)*1000, amount="10")] if late else [])
        assert drop+("（待核）。" if late else "。") in report()


def test_quarter_cash_proof(tmp_path, monkeypatch):
    # 前 29 天各赚 .028，末日 .903。旧下限恰为零，按 29 个自由度为负，不能把账里的尾差当成赚钱。
    from datetime import date
    from ops import board
    cash = tmp_path/'策略库/真钱'
    (cash/'核对').mkdir(parents=True)
    rows, proofs = [], {}
    for i in range(1, 31):
        net = Decimal('.028' if i < 30 else '.903')
        t = sold(net)
        proof = split_fills(t)
        price = 100 - 10 * (net + Decimal('.01'))
        t['close_rate'] = float(price)
        for r in proof['fills'][2:]:
            r.update(price=str(price), quoteQty=str(price*Decimal('.05')), realizedPnl=str((net+Decimal('.01'))/2))
            proof['bills'].append(dict(time=r['time'], asset='USDT', incomeType='REALIZED_PNL', income=r['realizedPnl']))
        trade, proofs[i] = later(t, proof, i, (i-1)*24)
        rows.append(trade)
        (cash/'核对'/f'receipt-{i}.json').write_text(json.dumps(proofs[i]))
    (cash/'trades.json').write_text(json.dumps(rows))
    raw, _, _ = post(ledger({}), rows, proofs.__getitem__, require_all=True)
    def report(text):
        monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: text.encode())
        return board.quarter(tmp_path, tmp_path, text.encode(), date(2024, 4, 1).timetuple())
    assert '95% 下限每天 -0.002486 USDT，未达标。' in report(raw)
    for other in ('0.90299999999999999', '0.90300000000000001'):
        changed = raw.replace('"净额": 0.903', '"净额": '+other)
        assert changed != raw
        with pytest.raises(ValueError):
            report(changed)
    assert '95% 下限每天 -0.002486 USDT，未达标。' in report(raw)


@pytest.mark.parametrize('bad', ['拆单', '数量', '方向', '重号'])
def test_cached_receipt_matches_orders(bad):
    # 旧凭据只有笔数和成交明细；同一张委托允许多笔成交，未成交的撤单不参加。
    t = sold('-.01')
    p = split_fills(t)
    def order(n, qty, side):
        return dict(order_id=str(n), filled=qty, ft_order_side=side)
    good = [order(1, .1, 'sell'), order(2, .1, 'stoploss'), order(3, 0, 'buy')]
    settle(t | dict(orders=good), p)
    wrong = {'拆单': [order(1, .05, 'sell'), order(4, .05, 'sell'), good[1]],
             '数量': [order(1, .2, 'sell'), order(2, .2, 'buy')],
             '方向': [good[0], order(2, .1, 'sell')],
             '重号': [good[0], order(1, .1, 'buy')]}[bad]
    with pytest.raises(ValueError):
        settle(t | dict(orders=wrong), p)


def test_receipt_keeps_order_identity(tmp_path, monkeypatch):
    t = sold('-.01')
    proof = receipt(monkeypatch, tmp_path, t, exchange())
    trade, = json.loads((tmp_path/'trades.json').read_bytes())
    trade['orders'].reverse()
    settle(trade, proof)
    with pytest.raises(ValueError):
        settle(t | dict(nr_of_successful_entries=1), proof)
    trade['orders'][0]['order_id'] = '98'
    with pytest.raises(ValueError):
        settle(trade, proof)


def test_cash_same_day_offsets(tmp_path, monkeypatch):
    from datetime import date
    from ops import board
    cash = tmp_path/'策略库/真钱'
    (cash/'核对').mkdir(parents=True)
    t = sold('-.01')
    nxt, other = later(t, split_fills(t), 3)
    proofs = {2: split_fills(t), 3: other}
    (cash/'trades.json').write_text(json.dumps([t, nxt]))
    for i, p in proofs.items():
        (cash/'核对'/f'receipt-{i}.json').write_text(json.dumps(p))
    raw = post(ledger({}), [t, nxt], proofs.__getitem__, require_all=True)[0]
    def report(text):
        monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: text.encode())
        return board.quarter(tmp_path, tmp_path, text.encode(), date(2024, 4, 1).timetuple())
    assert '未判定' in report(raw)
    # 同日两笔一加一减，日净额不变，不能复用此前的报告。
    head, middle, tail = raw.split('"净额": -0.01')
    changed = head + '"净额": -0.0100000000000000001' + middle + '"净额": -0.0099999999999999999' + tail
    with pytest.raises(ValueError):
        report(changed)
    with pytest.raises(ValueError):
        post(changed, [t, nxt], proofs.__getitem__)


def test_book_rechecks_changed_orders(capsys, desk):
    run, trades, proofs, _, saved = desk
    t = sold('-.01')
    trade = t | dict(orders=[dict(order_id=k, ft_order_side=side, filled=.1) for k, side in [('7', 'sell'), ('8', 'buy')]])
    trades.append(trade)
    proofs[2] = split_fills(t) | dict(order_digest=流水.order_digest(trade))
    assert run(capsys)[1] == ['2']
    trade['orders'][0]['order_id'] = '9'
    proofs[2] = split_fills(t) | dict(order_digest=流水.order_digest(trade))
    assert run(capsys)[1] == ['2']
    assert json.loads((saved/'receipt-2.json').read_text()) == proofs[2]
    # 已有逐单凭据时，不能用少了委托清单的旧导出核账。
    with pytest.raises(ValueError):
        post(ledger({}), [t], proofs.__getitem__, require_all=True)


def test_old_receipt_with_multiple_orders_needs_evidence(capsys, desk):
    run, trades, proofs, _, saved = desk
    t = sold('-.01')
    def sale(n, qty):
        return dict(order_id=str(n), ft_order_side='sell', filled=qty)
    buy = dict(order_id='3', ft_order_side='buy', filled=.1)
    trade = t | dict(orders=[sale(1, .05), sale(2, .05), buy])
    other = t | dict(orders=[sale(1, .03), sale(2, .07), buy])
    old = split_fills(t) | dict(orders_matched=3)
    checked = old | dict(order_digest=流水.order_digest(trade))
    for p in (old, old | dict(trade=trade), checked):
        with pytest.raises(ValueError):
            post(ledger({}), [other], lambda _: p, require_all=True)
    # 没存逐单凭据时重新核实。换成对得上的那一份后，同一笔才能入账。
    saved.mkdir()
    path = saved/'receipt-2.json'
    path.write_text(json.dumps(old))
    trades.append(trade)
    proofs[2] = checked
    assert run(capsys)[1] == ['2']
    assert json.loads(path.read_bytes()) == checked


def test_incomplete_native_export_cannot_post():
    t = sold('-.01')
    orders = [dict(order_id=k, ft_order_side=side, filled=.1) for k, side in [('1', 'sell'), ('2', 'buy')]]
    proof = split_fills(t) | dict(order_digest=流水.order_digest(dict(orders=orders)))
    trade = t | dict(trading_mode='futures', leverage=1, nr_of_successful_exits=1)
    new, _, alerts = post(ledger({}), [trade], lambda _: proof)
    assert alerts and not json.loads(new)['真钱']
    assert not post(new, [trade | dict(orders=orders)], lambda _: proof)[2]


def test_new_receipt_needs_orders_even_in_short_export():
    trade = sold('-.01')
    proof = split_fills(trade) | dict(order_digest=流水.order_digest(exported(trade)))
    text, _, alerts = post(ledger({}), [trade], lambda _: proof)
    assert alerts and not json.loads(text)['真钱']
    verified, _, alerts = post(text, [exported(trade)], lambda _: proof)
    assert not alerts and len(json.loads(verified)['真钱']) == 1


def test_old_short_export_with_more_orders():
    # 旧版精简记录没有委托清单。多于一进一出时，光对两侧总量不足以核平。
    trade = sold('-.01')
    proof = split_fills(trade)
    assert not post(ledger({}), [trade], lambda _: proof)[2]
    old = proof | dict(orders_matched=3)
    text, _, alerts = post(ledger({}), [trade], lambda _: old)
    assert alerts and not json.loads(text)['真钱']
    with pytest.raises(ValueError):
        post(text, [trade], lambda _: old, require_all=True)


def test_board_verified_pending(tmp_path, monkeypatch):
    from ops import board
    root = tmp_path/"root"
    cash = root/"策略库/真钱/核对"
    cash.mkdir(parents=True)
    t = sold('9')  # 原生估值不能代替实付
    trades, proofs = [], {}
    for i in range(1, 14):
        trade, proof = later(t, split_fills(t), i, 2*i)
        trades.append(trade)
        proofs[i] = proof
        (cash/f"receipt-{i}.json").write_text(json.dumps(proof))
    raw = post(ledger({}), trades[:-1], proofs.__getitem__)[0].encode()
    at = trades[-1]['close_timestamp']
    nav = dict(ms=at, born=START, shares='1000', value='1', wallet='1000', held={}, ledger=[])
    monkeypatch.setattr(board, "account", lambda *_: ("", nav, "", []))
    monkeypatch.setattr(board, "inventory", lambda *_: ("", "", trades))
    def show():
        board.dashboard(root, tmp_path, raw, at/1000, "")
        return (root/"明山看板.md").read_text()
    text = show()
    assert "总共 -0.13 U" in text and "已核待入账" in text and "平掉的 -0.12 U" in text
    # 今日手上另有隔夜仓，旧基准缺失也可列已核净额与浮动，持仓费用须另标。
    (tmp_path/"看板日界.json").unlink()
    nav.update(held={"ETHUSDT": ".014"}, wallet="1000.05")
    text = show()
    assert "总共 -0.18 U" in text and "持仓费用待核" in text
    nav["ms"] -= 1
    assert "总共 读不到" in show()
    nav["ms"] += 1
    path = cash/"receipt-13.json"
    path.write_text(json.dumps(proofs[12]))
    assert "总共 读不到" in show()
    path.unlink()
    assert "总共 读不到" in show()


def test_accounting_by_tag():
    trade = sold('-.01', '测试甲') | dict(is_short=False)
    old = sold('-.01', '测试乙') | dict(trade_id=3, pair='LINK/USDT:USDT')
    proofs = {2: split_fills(trade), 3: split_fills(old)}
    rules = json.dumps({'撤下': {name: {'天': 0, '基点': -1000, '笔': 20} for name in ('测试甲', '测试乙')}})
    rows = [trade, old]
    text, _, alerts = post(ledger({}), rows, proofs.__getitem__, rules, require_all=True)
    paid = json.loads(text)['真钱']
    assert not alerts and len(paid) == 2
    assert {v['标签']: v['净额'] for v in paid.values()} == {'测试甲': -.01, '测试乙': -.01}
    assert post(text, rows[::-1], proofs.__getitem__, rules, require_all=True)[0] == text
    incomplete, _, alerts = post(ledger({}), rows, {3: proofs[3]}.__getitem__, rules)
    assert len(alerts) == 1 and list(json.loads(incomplete)['真钱']) == ['20240101-测试乙-3']


@pytest.mark.parametrize('short', [False, True])
def test_lead_limit_actual_fills(tmp_path, monkeypatch, short):
    # 等待成交两分钟后才开仓。十倍按实际成交额入账，手续费、交收和逐笔止损均不乘杠杆。
    from ops import board
    monkeypatch.setattr(board, 'HANDOVER', '2024-01-01')
    (tmp_path/board.ARCHIVE).mkdir(parents=True)
    old = ledger({'旧户-2': {'退出JST': '2023-12-31 12:00:00.000', '净额': .01}})
    t = sold('-.01', 'LeadLimit', 'stoploss_on_exchange') | dict(strategy='LeadLimit', leverage=10,
        is_short=short, open_timestamp=START-120000, stop_loss_abs=101 if short else 99)
    trade = exported(t)
    order = trade['orders'][0]
    order.update(ft_order_side='sell' if short else 'buy', order_type='limit', order_timestamp=t['open_timestamp'],
                 price=100, is_open=False)
    api = exchange()
    fills = api.fapiPrivateGetUserTrades({})
    if not short: fills[0]['side'], fills[1]['side'] = 'BUY', 'SELL'
    api.fapiPrivateGetUserTrades.side_effect = lambda q: fills
    api.fapiPublicGetFundingRate.side_effect = lambda q: [dict(symbol='AAVEUSDT', fundingTime=START+i*HOUR,
        fundingRate='0.0001') for i in (-3, -2, 0, 2)]
    # 避开交收同秒开仓，查一笔实收资金费。最后一笔真实止损净额比原生差 0.001。
    fills[0]['time'] -= 1000
    bills = api.fapiPrivateGetIncome({})
    bills[0]['time'] -= 1000
    bills.append(dict(bills[0], tranId='9', time=START, incomeType='FUNDING_FEE', income='-.001'))
    api.fapiPrivateGetIncome.side_effect = lambda q: bills
    proof = dict(流水.statement(trade, api), trade=t, export_matches=True)
    api.fapiPublicGetKlines.assert_not_called()
    流水.write_trial(tmp_path, trade, proof)
    receipt = json.loads((tmp_path/'trial-2.json').read_bytes())
    assert receipt['net'] == '-0.011' and receipt['quote'] == '10' and receipt['is_short'] is short
    row, delta = settle(trade, proof)
    assert row['净额'] == -.011 and row['资金费'] == '-0.001' and delta == Decimal('.001')
    assert row['cost_bp'] == [5., -94.0099 if short else -96.0101]
    assert row['入场JST'] == jst(START-1000)
    config = json.dumps({'撤下': {'LeadLimit': {'天': 0}}})
    text, _, alerts = board.post_account(tmp_path, old, [trade], lambda _: proof, config, require_all=True)
    assert len(json.loads(text)['真钱']) == 2 and alerts == ['LeadLimit 止损核差 0.00100000 USDT']
    config = json.dumps({'撤下': {'LeadLimit': {'天': 30, '笔': 20, '基点': -11}}})
    again, _, alerts = board.post_account(tmp_path, text, [trade], lambda _: proof, config, require_all=True)
    assert again == text and 'LeadLimit 实付应撤下' in alerts
    assert board.post_account(tmp_path, text, [trade], lambda _: {})[0] == text
    with pytest.raises(ValueError):
        settle(trade, dict(proof, bills=proof['bills']+[dict(bills[0], incomeType='OTHER', income='1')]))
    order['order_id'] = '42'
    with pytest.raises(ValueError):
        settle(trade, dict(proof, order_digest=流水.order_digest(trade)))


@pytest.mark.parametrize('reason,price,pnl', [('target', '98', '.2'), ('liquidation', '110', '-1'), ('expiry', '101', '-.1')])
def test_lead_limit_exit_actual(reason, price, pnl):
    # 名义成交十元，十倍逐仓占用一元。止盈、强平或到期都按实际成交和收费逐项入账。
    t = sold(Decimal(pnl)-Decimal('.01'), 'LeadLimit', reason) | dict(strategy='LeadLimit',
        leverage=10, close_rate=float(price), close_timestamp=START+4*HOUR)
    trade = exported(t)
    trade['orders'][0].update(is_open=False, order_timestamp=START, order_type='limit', price=100)
    trade['orders'][1].update(order_type='limit' if reason == 'target' else 'market', price=98)
    api = exchange(duration=4*HOUR)
    fills = api.fapiPrivateGetUserTrades({})
    fills[-1].update(price=price, quoteQty=str(Decimal(price)/10), realizedPnl=pnl)
    api.fapiPrivateGetUserTrades.side_effect = lambda q: fills
    bills = api.fapiPrivateGetIncome({})
    bills.append(dict(bills[1], incomeType='REALIZED_PNL', income=pnl, tranId='9'))
    api.fapiPrivateGetIncome.side_effect = lambda q: bills
    proof = dict(流水.statement(trade, api), trade=t, export_matches=True)
    row, _ = settle(trade, proof)
    assert row['净额'] == t['close_profit_abs'] and Decimal(row['毛额USDT']) == Decimal(pnl)
    assert row['cost_bp'] == ([5., 5.102] if reason == 'target' else [5.])
    assert not post(ledger({}), [trade], lambda _: proof, require_all=True)[2]


def test_limit_from_exchange_not_rpc_average():
    # 原生 OrderSchema 只给 safe_price，假设卖单实成 100，挂价 99，不能把有利成交当成零滑点。
    trade = exported(sold('-.01', 'LeadLimit', 'target') | dict(strategy='LeadLimit', leverage=10))
    for i, order in enumerate(trade['orders']):
        order.update(is_open=False, order_timestamp=START+i*HOUR, order_type='limit', safe_price=100)
    api = exchange()
    def receipt(q):
        n = str(q['orderId'])
        return dict(symbol=q['symbol'], orderId=int(n), side='SELL' if n == '7' else 'BUY',
                    type='LIMIT', price='99' if n == '7' else '101', executedQty='0.1', avgPrice='100')
    api.fapiPrivateGetOrder.side_effect = receipt
    proof = dict(流水.statement(trade, api), trade=trade, export_matches=True)
    row, _ = settle(trade, proof)
    assert row['cost_bp'] == [-96.0101, -94.0099]
    assert api.fapiPrivateGetOrder.call_count == 2
