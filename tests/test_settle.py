"""每分钟只取丞相还没交过或与最新快照对不上的带单平仓凭据。"""
import json
import plistlib
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from ops import board
from ops.research.流水 import statement
from test_book import START, HOUR, exchange, exported, sold


def test_settle_launchd(tmp_path):
    env = dict(HOME=str(tmp_path), TMPDIR=str(tmp_path), PATH='/usr/bin:/bin')
    script = Path('ops/launchd/install.sh').resolve()
    out = Path(subprocess.check_output(['/bin/sh', script, 'settle'], text=True, env=env).strip())
    job, = out.glob('*.plist')
    data = plistlib.loads(job.read_bytes())
    home = tmp_path/'Library/Application Support/mingshan-quant'
    assert data['Label'] == 'org.mingshan.quant.settle'
    assert data['WorkingDirectory'] == str(home/'host')
    assert data['ProgramArguments'] == [str(home/'python/bin/python3'), '-B', '-m', 'ops.settle']
    assert data['RunAtLoad'] and data['StartInterval'] == 60


@pytest.fixture
def cash(tmp_path, monkeypatch):
    root = tmp_path/'root'
    folder = root/'策略库/真钱'
    folder.mkdir(parents=True)
    (tmp_path/'host.json').write_text(json.dumps({'root': str(root)}))
    trade = sold('-.01', 'LeadLimit', 'stoploss_on_exchange') | dict(strategy='LeadLimit', leverage=10, close_timestamp=START+4*HOUR)
    row = exported(trade)
    row['orders'][0].update(order_type='limit', order_timestamp=START, is_open=False, price=100)
    proof = dict(statement(row, exchange(duration=4*HOUR)), trade=trade, export_matches=True, trial_version=1)
    (folder/'trades.json').write_text(json.dumps([row, dict(row, trade_id=3, is_open=True),
                                                dict(row, trade_id=4, enter_tag='归档')]))
    fetch = Mock(return_value=proof)
    monkeypatch.setattr(board, 'fetch_receipt', fetch)
    return folder/'核对/receipt-2.json', fetch, proof, row


def test_settle_retry_and_repair(tmp_path, cash, capsys):
    from ops.settle import main
    path, fetch, proof, _ = cash
    fetch.side_effect = [subprocess.TimeoutExpired(['不能输出'], 40), dict(proof, bills=[]),
                         dict(proof, order_digest='bad'), dict(proof, trial_version=None), proof, proof]
    for _ in range(4):
        error = main([], tmp_path)
        assert '下一分钟重试' in error and '不能输出' not in error and not path.exists()
    assert not main([], tmp_path) and json.loads(path.read_bytes()) == proof
    assert not main([], tmp_path) and fetch.call_count == 5
    assert not main(['2'], tmp_path) and fetch.call_count == 6
    assert all(c.args == (tmp_path, 2) for c in fetch.call_args_list)
    assert path.stat().st_mode & 0o077 == 0
    assert main(['3'], tmp_path) and main(['不是编号'], tmp_path) and fetch.call_count == 6
    assert capsys.readouterr() == ('', '')


def test_settle_one_failure_does_not_block_another(tmp_path, cash):
    from ops.settle import main
    path, fetch, proof, row = cash
    path.parent.mkdir()
    path.write_text(json.dumps(dict(proof, trial_version=None)))  # 旧 book 未写撤下凭据
    other = dict(proof['trade'], trade_id=5)
    (path.parent.parent/'trades.json').write_text(json.dumps([row, dict(row, trade_id=5)]))
    fetch.side_effect = [ValueError('不能输出'), dict(proof, trade=other), proof]
    assert main([], tmp_path)
    assert [c.args[1] for c in fetch.call_args_list] == [2, 5]
    assert not main([], tmp_path) and fetch.call_count == 3
    assert fetch.call_args.args == (tmp_path, 2)
    assert not main([], tmp_path) and fetch.call_count == 3


def test_changed_snapshot_or_invalid_id(tmp_path, cash):
    from ops.settle import main
    path, fetch, _, row = cash
    assert not main([], tmp_path)
    old = path.read_bytes()
    exported_rows = path.parent.parent/'trades.json'
    changed = dict(row, orders=[row['orders'][0], dict(row['orders'][1], order_id='81')])
    exported_rows.write_text(json.dumps([changed]))
    assert main([], tmp_path) and fetch.call_count == 2 and path.read_bytes() == old
    for bad in ({}, [row, changed], [dict(row, trade_id=True)], [dict(row, trade_id='../2')]):
        exported_rows.write_text(json.dumps(bad))
        assert main([], tmp_path) and fetch.call_count == 2



def review_case(cash, *, short=True, reason='stoploss_on_exchange', launched=-1):
    import sqlite3
    from contextlib import closing
    from datetime import UTC, datetime
    path, _, proof, t = cash
    folder = path.parent.parent
    tag = t['enter_tag']
    t.update(is_short=short, exit_reason=reason)
    proof['trade'].update(is_short=short, exit_reason=reason)
    api = exchange(duration=4*HOUR)
    if not short:
        t['orders'][0]['ft_order_side'] = 'buy'
        fills = api.fapiPrivateGetUserTrades({})
        fills[0]['side'], fills[1]['side'] = 'BUY', 'SELL'
        api.fapiPrivateGetUserTrades.side_effect = lambda q: fills
    if reason != 'stoploss_on_exchange':
        t['orders'][1].update(ft_order_side='buy' if short else 'sell', order_id='8', order_type='limit', price=100)
    proof.update(statement(t, api))
    path.parent.mkdir()
    path.write_text(json.dumps(proof))
    (folder/'trades.json').write_text(json.dumps([t]))
    (folder/'交易库').mkdir()
    a, b = [datetime.fromtimestamp(t[k]/1000, UTC) for k in ('open_timestamp', 'close_timestamp')]
    with closing(sqlite3.connect(folder/'交易库/2024-01-02.sqlite')) as db:
        db.execute('create table KeyValueStore (key, value_type, int_value)')
        db.execute('create table trades (id, pair, enter_tag, is_short, open_date, close_date, is_open)')
        if launched is not None:
            db.execute("insert into KeyValueStore values (?,'int',?)", ('trial.'+tag, int(a.timestamp())+launched))
        db.execute('insert into trades values (?,?,?,?,?,?,0)', (t['trade_id'], t['pair'], tag, short,
                   str(a.replace(tzinfo=None)), str(b.replace(tzinfo=None))))
        db.commit()
    row = dict(pair=t['pair'], tag=tag, side='short' if short else 'long', open=str(a), close=str(b),
               exit=reason, want_exit='stop_loss' if reason == 'stoploss_on_exchange' else reason,
               want_close=str(b), want=.1, got=.1, over=False, diff='', delay=2)
    report = folder/'risk/replay-2024-01-01.json'
    report.parent.mkdir()
    report.write_text(json.dumps([row]))
    return report, row


def review_text(tmp_path, capsys, cash, day='2024-01-01'):
    from ops.settle import main
    before = {p: p.stat().st_mtime_ns for p in tmp_path.rglob('*')}
    assert main(['--review', day], tmp_path) is None
    cash[1].assert_not_called()
    assert before == {p: p.stat().st_mtime_ns for p in tmp_path.rglob('*')}
    out = capsys.readouterr().out
    assert 'trade_id' not in out and 'order_id' not in out and '不能输出' not in out
    return out


@pytest.mark.parametrize('short,reason,exit_text', [
    (True, 'stoploss_on_exchange', '交易所止损'), (False, 'expiry', '满4小时'),
    (False, 'target', '止盈'), (True, 'liquidation', '强平'), (True, 'emergency_exit', '紧急退出')])
def test_lead_limit_review_paid(tmp_path, cash, capsys, short, reason, exit_text):
    review_case(cash, short=short, reason=reason)
    out = review_text(tmp_path, capsys, cash)
    assert all(word in out for word in ('AAVE/USDT:USDT', exit_text, '回放相符', '净额 -0.01', '手续费', '资金费'))
    assert ('LeadLimit 空' if short else 'LeadLimit 多') + ' 净盈利 0/1' in out
    assert '66.5%' not in out and '区间' not in out
    assert review_text(tmp_path, capsys, cash) == out


@pytest.mark.parametrize('launch,valid', [(-1, True), (None, False), (60, False)])
def test_review_launch(tmp_path, cash, capsys, launch, valid):
    review_case(cash, short=False, launched=launch)
    out = review_text(tmp_path, capsys, cash)
    assert ('本次回放相符' in out) is valid
    assert ('未判定' in out) != valid


@pytest.mark.parametrize('case', ['缺回放', '同笔两行', '资金未核', '旧版', '未知', '方向', '库时刻', '重复编号', '实付变更'])
def test_review_incomplete(tmp_path, cash, capsys, case):
    report, row = review_case(cash)
    path, _, proof, t = cash
    folder = report.parent.parent
    if case == '缺回放': report.unlink()
    if case == '同笔两行': report.write_text(json.dumps([row, row]))
    if case == '资金未核': path.unlink()
    if case == '旧版': report.write_text(json.dumps([{k:v for k,v in row.items() if k != 'want_exit'}]))
    if case == '未知': report.write_text(json.dumps([dict(row, diff='未知：实付未核')]))
    if case == '方向': report.write_text(json.dumps([dict(row, side='long')]))
    if case == '库时刻': (folder/'trades.json').write_text(json.dumps([dict(t, open_timestamp=t['open_timestamp']+1)]))
    if case == '重复编号': (folder/'trades.json').write_text(json.dumps([t, t]))
    if case == '实付变更': path.write_text(json.dumps(dict(proof, bills=[])))
    out = review_text(tmp_path, capsys, cash)
    assert '未判定' in out and '回放相符' not in out


def test_review_mismatch(tmp_path, cash, capsys):
    report, row = review_case(cash)
    report.write_text(json.dumps([dict(row, diff='平仓理由不符', want_exit='expiry'),
                                  dict(row, got=0, diff='该开没开', close=None, exit=None)]))
    out = review_text(tmp_path, capsys, cash)
    assert all(word in out for word in ('平仓理由不符', '满4小时', '止损', '该开没开'))
    assert out.count('净额') == 1


def test_review_refuses_bad_selector(tmp_path, cash):
    from ops.settle import main
    for selector in ([], ['2'], ['../2'], ['2024-01-01', '2']):
        assert main(['--review', *selector], tmp_path)
    cash[1].assert_not_called()


def test_review_prior_alert_and_stale_backup(tmp_path, cash, capsys):
    import sqlite3
    from contextlib import closing
    report, row = review_case(cash)
    event = tmp_path/'halt-backup-v5/events'/report.name
    event.parent.mkdir(parents=True)
    event.write_text(json.dumps(dict(rows=[dict(row, diff='平仓理由不符')])))
    assert '历史回放曾报偏差' in review_text(tmp_path, capsys, cash)
    with closing(sqlite3.connect(report.parent.parent/'交易库/2024-01-02.sqlite')) as db:
        db.execute("update trades set open_date='2024-01-01 02:00:00.001'")
        db.commit()
    assert '未判定' in review_text(tmp_path, capsys, cash)


def test_review_stale_snapshot(tmp_path, cash, capsys):
    report, _ = review_case(cash)
    (report.parent.parent/'trades.json').write_text('[]')
    assert '缺交易快照，未判定' in review_text(tmp_path, capsys, cash)


def test_review_open_and_no_fill(tmp_path, cash, capsys):
    import sqlite3
    from contextlib import closing
    report, row = review_case(cash)
    path, _, _, trade = cash
    path.unlink()
    (report.parent.parent/'trades.json').write_text(json.dumps([dict(trade, is_open=True, close_timestamp=None, exit_reason=None)]))
    with closing(sqlite3.connect(report.parent.parent/'交易库/2024-01-02.sqlite')) as db:
        db.execute("update trades set is_open=1, close_date=null")
        db.commit()
    report.write_text(json.dumps([dict(row, close=None, exit=None, want_exit=None, want_close=None)]))
    out = review_text(tmp_path, capsys, cash)
    assert '持仓中，退出未判定' in out and '回放相符' not in out and '实付 USDT' not in out


def test_review_both_trials(tmp_path, cash, capsys):
    # 同日多空同时平。超时平多仓实付为正，空仓超时退出亏手续费，胜率要分算。
    import sqlite3
    from contextlib import closing
    report, row = review_case(cash, short=False, reason='expiry')
    path, _, proof, long = cash
    folder = report.parent.parent
    short = dict(long, pair='BTC/USDT:USDT', is_short=True, trade_id=5,
                 orders=[dict(long['orders'][0], ft_order_side='sell'), dict(long['orders'][1], ft_order_side='buy')])
    short_proof = dict(statement(short, exchange(duration=4*HOUR, symbol='BTCUSDT')), trade=short, export_matches=True, trial_version=1)
    (path.parent/'receipt-5.json').write_text(json.dumps(short_proof))
    long.update(close_rate=101, close_profit_abs=.09)
    proof['trade'].update(close_rate=101, close_profit_abs=.09)
    proof['fills'][-1].update(price='101', quoteQty='10.1', realizedPnl='.1')
    proof['bills'].append(dict(time=long['close_timestamp'], asset='USDT', incomeType='REALIZED_PNL', income='.1'))
    path.write_text(json.dumps(proof))
    (folder/'trades.json').write_text(json.dumps([long, short]))
    report.write_text(json.dumps([row, dict(row, pair=short['pair'], side='short')]))
    with closing(sqlite3.connect(folder/'交易库/2024-01-02.sqlite')) as db:
        db.execute("insert into trades select 5,?,'LeadLimit',1,open_date,close_date,0 from trades", (short['pair'],))
        db.commit()
        out = review_text(tmp_path, capsys, cash)
        assert '200日均线' not in out and out.count('本次回放相符') == 2
        assert 'LeadLimit 多 净盈利 1/1 笔，实际胜率 100.0%' in out
        assert 'LeadLimit 空 净盈利 0/1 笔，实际胜率 0.0%' in out and '66.5%' not in out and '满4小时' in out
        (report.parent/'replay-2024-01-02.json').write_text('[]')
        tomorrow = review_text(tmp_path, capsys, cash, '2024-01-02')
        assert 'LeadLimit 多 净盈利 1/1' in tomorrow and 'LeadLimit 空 净盈利 0/1' in tomorrow and '实际退出' not in tomorrow
        db.execute("update KeyValueStore set int_value=int_value+120 where key='trial.LeadLimit'")
        db.commit()
        out = review_text(tmp_path, capsys, cash)
        assert 'LeadLimit 多 胜率未判定' in out and 'LeadLimit 空 胜率未判定' in out
    path.unlink()
    assert 'LeadLimit 多 胜率未判定' in review_text(tmp_path, capsys, cash)


@pytest.mark.parametrize('case', ['缺撤下凭据', '缺交易快照', '方向不符'])
def test_review_win_rate_unverified(tmp_path, cash, capsys, case):
    report, row = review_case(cash)
    path, _, proof, trade = cash
    if case == '缺撤下凭据':
        path.write_text(json.dumps(dict(proof, trial_version=None)))
    if case == '缺交易快照': (report.parent.parent/'trades.json').write_text('[]')
    if case == '方向不符':
        trade.update(is_short=False)
        proof['trade'].update(is_short=False)
        path.write_text(json.dumps(proof))
        (report.parent.parent/'trades.json').write_text(json.dumps([trade]))
        report.write_text(json.dumps([dict(row, side='long')]))
    out = review_text(tmp_path, capsys, cash)
    assert 'LeadLimit 空 胜率未判定' in out and '实际胜率' not in out and '本次回放相符' not in out


def test_settle_long(tmp_path, cash):
    from ops.settle import main
    review_case(cash, short=False)
    path, fetch, proof, _ = cash
    path.unlink()
    assert main([], tmp_path) is None and json.loads(path.read_bytes()) == proof
    fetch.assert_called_once_with(tmp_path, 2)
