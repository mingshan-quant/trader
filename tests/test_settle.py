"""每分钟只取丞相还没交过或与最新快照对不上的区间平仓凭据。"""
import json
import plistlib
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from ops import board
from ops.research.流水 import statement
from test_book import exchange, exported, sold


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
    trade = sold('-.01', 'RangeShort', 'stoploss_on_exchange')
    row = exported(trade)
    proof = dict(statement(row, exchange()), trade=trade, export_matches=True, trial_version=1)
    (folder/'trades.json').write_text(json.dumps([row, dict(row, trade_id=3, is_open=True),
                                                dict(row, trade_id=4, enter_tag='ETHBreak')]))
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
    (path.parent.parent/'trades.json').write_text(json.dumps([row, exported(other)]))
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



def review_case(cash, *, short=True, legacy=False, reason='stoploss_on_exchange', launched=-1):
    import sqlite3
    from contextlib import closing
    from datetime import UTC, datetime
    from ops.research.流水 import order_digest
    path, _, proof, t = cash
    folder = path.parent.parent
    trial = 'RangeShort' if short else 'RangeLong'
    tag = 'ETHBreak' if legacy else trial
    t.update(enter_tag=tag, pair='ETH/USDT:USDT', is_short=short, exit_reason=reason)
    proof['trade'].update(enter_tag=tag, pair=t['pair'], is_short=short, exit_reason=reason)
    if not short:
        t['orders'][0]['ft_order_side'] = 'buy'
        proof['fills'][0]['side'], proof['fills'][1]['side'] = 'BUY', 'SELL'
    if reason != 'stoploss_on_exchange':
        t['orders'][1]['ft_order_side'] = 'buy' if short else 'sell'
    proof['order_digest'] = order_digest(t)
    path.parent.mkdir()
    path.write_text(json.dumps(proof))
    (folder/'trades.json').write_text(json.dumps([t]))
    (folder/'交易库').mkdir()
    a, b = [datetime.fromtimestamp(t[k]/1000, UTC) for k in ('open_timestamp', 'close_timestamp')]
    with closing(sqlite3.connect(folder/'交易库/2024-01-02.sqlite')) as db:
        db.execute('create table KeyValueStore (key, value_type, int_value)')
        db.execute('create table trades (id, pair, enter_tag, is_short, open_date, close_date, is_open)')
        if launched is not None:
            db.execute("insert into KeyValueStore values (?,'int',?)", ('trial.'+trial, int(a.timestamp())+launched))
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


@pytest.mark.parametrize('short,reason,signal,exit_text', [
    (True, 'stoploss_on_exchange', '触阻', '止损'), (False, 'range_timeout', '触撑', '72小时'),
    (False, 'range_target', '触撑', '止盈')])
def test_review_paid(tmp_path, cash, capsys, short, reason, signal, exit_text):
    review_case(cash, short=short, reason=reason)
    out = review_text(tmp_path, capsys, cash)
    assert all(word in out for word in (signal, 'ETH/USDT:USDT', exit_text, '回放相符', '净额 -0.01', '手续费', '资金费'))
    assert review_text(tmp_path, capsys, cash) == out


@pytest.mark.parametrize('launch,valid', [(60, True), (None, False), (-5, False), (3700, False)])
def test_review_legacy(tmp_path, cash, capsys, launch, valid):
    review_case(cash, short=False, legacy=True, launched=launch)
    out = review_text(tmp_path, capsys, cash)
    assert ('接手旧仓' in out) is valid and '触撑' not in out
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
    report.write_text(json.dumps([dict(row, diff='平仓理由不符', want_exit='range_timeout'),
                                  dict(row, got=0, diff='该开没开', close=None, exit=None)]))
    out = review_text(tmp_path, capsys, cash)
    assert all(word in out for word in ('平仓理由不符', '72小时', '止损', '该开没开'))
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
    # 同日 ETH 多、BTC 空同时平。超时平多仓实付为正，空仓超时退出亏手续费，胜率要分算。
    import sqlite3
    from contextlib import closing
    report, row = review_case(cash, short=False, reason='range_timeout')
    path, _, proof, long = cash
    folder = report.parent.parent
    short = exported(sold('-.01', 'RangeShort', 'range_timeout')) | dict(trade_id=5, pair='BTC/USDT:USDT')
    short_proof = dict(statement(exported(sold('-.01')), exchange()), trade=short, export_matches=True, trial_version=1)
    (path.parent/'receipt-5.json').write_text(json.dumps(short_proof))
    long.update(close_rate=101, close_profit_abs=.09)
    proof['trade'].update(close_rate=101, close_profit_abs=.09)
    proof['fills'][-1].update(price='101', quoteQty='10.1', realizedPnl='.1')
    proof['bills'].append(dict(time=long['close_timestamp'], asset='USDT', incomeType='REALIZED_PNL', income='.1'))
    path.write_text(json.dumps(proof))
    (folder/'trades.json').write_text(json.dumps([long, short]))
    report.write_text(json.dumps([row, dict(row, pair=short['pair'], side='short', tag='RangeShort')]))
    with closing(sqlite3.connect(folder/'交易库/2024-01-02.sqlite')) as db:
        db.execute("insert into KeyValueStore select 'trial.RangeShort','int',int_value-60 from KeyValueStore")
        db.execute("insert into trades select 5,?,'RangeShort',1,open_date,close_date,0 from trades", (short['pair'],))
        db.commit()
        out = review_text(tmp_path, capsys, cash)
        assert '200日均线' not in out and out.count('本次回放相符') == 2
        assert 'RangeLong 净盈利 1/1 笔，实际胜率 100.0%' in out
        assert 'RangeShort 净盈利 0/1 笔，实际胜率 0.0%' in out and '66.5%' in out and '超时' in out
        (report.parent/'replay-2024-01-02.json').write_text('[]')
        tomorrow = review_text(tmp_path, capsys, cash, '2024-01-02')
        assert 'RangeLong 净盈利 1/1' in tomorrow and 'RangeShort 净盈利 0/1' in tomorrow and '实际退出' not in tomorrow
        db.execute("update KeyValueStore set int_value=int_value+120 where key='trial.RangeShort'")
        db.commit()
        out = review_text(tmp_path, capsys, cash)
        assert 'RangeLong 净盈利 1/1' in out and 'RangeShort 胜率未判定' in out
    path.unlink()
    assert 'RangeLong 胜率未判定' in review_text(tmp_path, capsys, cash)


@pytest.mark.parametrize('case', ['缺撤下凭据', '缺交易快照', '方向不符'])
def test_review_win_rate_unverified(tmp_path, cash, capsys, case):
    report, row = review_case(cash)
    path, _, proof, trade = cash
    if case == '缺撤下凭据':
        path.write_text(json.dumps(dict(proof, trial_version=None)))
    if case == '缺交易快照': (report.parent.parent/'trades.json').write_text('[]')
    if case == '方向不符':
        trade.update(enter_tag='RangeLong')
        proof['trade'].update(enter_tag='RangeLong')
        path.write_text(json.dumps(proof))
        (report.parent.parent/'trades.json').write_text(json.dumps([trade]))
        report.write_text(json.dumps([dict(row, tag='RangeLong')]))
    out = review_text(tmp_path, capsys, cash)
    assert 'RangeShort 胜率未判定' in out and '实际胜率' not in out and '本次回放相符' not in out


def test_settle_long(tmp_path, cash):
    from ops.settle import main
    review_case(cash, short=False)
    path, fetch, proof, _ = cash
    path.unlink()
    assert main([], tmp_path) is None and json.loads(path.read_bytes()) == proof
    fetch.assert_called_once_with(tmp_path, 2)


@pytest.mark.parametrize('legacy,launch,taken', [(True, 60, True), (True, None, False),
                                               (True, 72*3600+1, False), (False, -1, False)])
def test_review_elapsed_only_for_confirmed_handover(tmp_path, cash, capsys, legacy, launch, taken):
    from test_book import HOUR, START
    # 从首笔到平仓整 72 小时。仅确认交接的旧仓沿用 elapsed，双标签另有 range_timeout。
    _, _, proof, trade = cash
    opened = START - 71*HOUR
    trade['open_timestamp'] = proof['trade']['open_timestamp'] = opened
    proof['fills'][0]['time'] = proof['bills'][0]['time'] = opened
    proof['bases'][str(opened)] = proof['bases'].pop(str(START))
    proof['funding_zero'] = proof['funding_times'] = [START+i*HOUR for i in range(-74, 7, 8)]
    review_case(cash, short=False, legacy=legacy, launched=launch, reason='elapsed')
    out = review_text(tmp_path, capsys, cash)
    assert ('实际退出 满72小时' in out) is taken
    assert ('预期 满72小时' in out) is taken
    assert ('本次回放相符' in out) is taken
