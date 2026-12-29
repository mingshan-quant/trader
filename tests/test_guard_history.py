"""守护重启时仍须保住峰值、锁和退出能力。仅用模拟账户与临时目录。"""
import errno
import json
from unittest.mock import patch

import test_halt
from test_unlock import beats, click

from ops.risk import halt, unlock
from ops.risk.halt import Guard

fixture = test_halt.fixture


def test_restart_clears_before_notice_directory_recovers(fixture):
    # 全停后重启，建不出通知目录也要立即撤平，盘一好就按原编号补通知。
    root, ex, ft, now = fixture
    with Guard(root, ex, ft) as g:
        g.lock()
    saved, events = (root / "halt").read_bytes(), root / "events"
    events.rename(root / "移走")
    blocked = True
    def mkdir(path, *args, real=halt.Path.mkdir, **kwargs):
        if blocked and path == events: raise OSError(errno.ENOSPC, "满了")
        return real(path, *args, **kwargs)
    ft.show_config.return_value.update(state="paused")
    with patch.object(halt.Path, "mkdir", mkdir), Guard(root, ex, ft) as g:
        with patch.object(ft, "status", side_effect=[[{"trade_id": 1}], []]):
            assert g.step() == "flat" and not events.exists() and not (root / ".writer").read_bytes()
        ft.stopbuy.assert_called_once_with()
        ft.forceexit.assert_called_once_with("1", ordertype="market")
        blocked = False
        now[0] += 6
        assert g.step() == "flat"
        assert (events / (json.loads(saved)["id"] + ".json")).read_bytes() == (root / "halt").read_bytes() == saved


def setup_bot(root, ft):
    bot = ft.show_config.return_value
    ft.stopbuy.side_effect, ft.start.side_effect = lambda: bot.update(state="paused"), lambda: bot.update(state="running") or {"status": "starting"}
    (root / "ft.json").write_text('{"exchange": {"key": "", "secret": ""}, "api_server": {"username": "", "password": ""}}')
    return bot


def test_lost_halt_after_failed_journal_write(fixture):
    # 到线那拍只写成了全停和事件。两份账都没锁，标记丢失、权益回升后，不能只认断档就开工。
    root, ex, ft, now = fixture
    mark, account = root / "halt", ex.fapiPrivateV2GetAccount.return_value
    setup_bot(root, ft)
    with Guard(root, ex, ft) as g:
        account.update(totalMarginBalance="125")
        assert g.step() == "ready"
        copy, failed = g.journal.read_text(), False
        def full(path, data):
            nonlocal failed
            if path == g.journal and not failed:
                failed = True
                raise OSError("满了")
            unlock.put(path, data)
        now[0] += 6
        account.update(totalMarginBalance="100")
        with patch("ops.risk.halt.put", full):
            assert g.step() == "flat" and not (root / ".writer").read_bytes()
        assert failed and g.journal.read_text() == copy and not json.loads(copy)["state"]["nav"]["locked"]
        assert (root / "events" / (json.loads(mark.read_bytes())["id"] + ".json")).read_bytes() == mark.read_bytes()
        mark.rename(root / "丢失")
        now[0] += 6
        account.update(totalMarginBalance="110")
        with patch.object(ft, "status", side_effect=[[{"trade_id": 1}], []]):
            assert g.step() == "flat" and not (root / ".writer").read_bytes()
        ft.forceexit.assert_called_once_with("1", ordertype="market")
    if not mark.exists() and (root / "continuity").exists():
        click(*fixture, copy)  # 只确认断档，绝不确认全停
    assert not ft.start.called and mark.exists() and beats(*fixture) == "flat"
    assert json.loads(g.journal.read_text())["state"]["nav"]["peak"] == "5/4" and not (root / ".writer").read_bytes()
