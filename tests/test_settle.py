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
    trade = sold('-.01', 'RangeRevert', 'stoploss_on_exchange')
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
