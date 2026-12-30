"""通知、撤平、解除的历史情形。只用临时目录和模拟账户。"""
import errno
import json
from unittest.mock import patch

import pytest
import test_halt
import test_unlock
from test_guard_history import setup_bot
from test_halt import CLOSE
from test_unlock import beats, click, glitch, sign

from ops.risk import halt, unlock
from ops.risk.halt import Guard

fixture = test_halt.fixture


def no_halt(path, data, write=halt.put):
    if path.name == "halt": raise OSError(errno.ENOSPC, "满了")
    write(path, data)


def full_events(path, data, write=halt.put):
    if path.parent.name == "events": raise OSError(errno.ENOSPC, "满了")
    write(path, data)


def assert_halt_notice(events):
    notices = [p for p in events.glob("*.json") if json.loads(p.read_bytes())["kind"] == "halt"]
    assert len(notices) == 1
    assert json.loads(notices[0].read_bytes())["id"] == notices[0].stem
    return notices[0].read_bytes()


def test_locked_book_still_exits_when_gap_stat_fails(fixture):
    root, ex, ft, now = fixture
    ft.show_config.return_value.update(state="paused")
    with Guard(root, ex, ft) as g:
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        assert g.step() == "flat"
        (root / "halt").unlink()
    gap = root / "continuity"
    assert beats(*fixture) == "flat" and gap.exists()
    assert halt.snapshot(root / "journal.ndjson")[1]["nav"]["locked"]
    def fail(path, *args, stat=halt.Path.stat, **kwargs):
        if path == gap: raise OSError(errno.EIO, "读不到属性")
        return stat(path, *args, **kwargs)
    with patch.object(halt.Path, "stat", fail), Guard(root, ex, ft) as g:
        with patch.object(ft, "status", side_effect=[[{"trade_id": 1}], []]):
            assert g.step() == "flat" and not (root / ".writer").read_bytes()
        ft.forceexit.assert_called_once_with("1", ordertype="market")


def test_notice_directory_recovers_for_first_event(fixture):
    root, ex, ft, now = fixture
    events = root / "events"
    events.rename(root / "旧目录")
    events.touch()  # 同名文件使启动时建目录失败
    with Guard(root, ex, ft) as g:
        events.rename(root / "占位")
        # 允许按需建目录。恢复许可不生成通知，下一次全停必须能写入。
        assert g.step() == "ready" and not list(events.glob("*.json"))
        now[0] += 6
        ft.show_config.return_value.update(state="paused")
        ex.fapiPrivateV2GetAccount.return_value.update(totalMarginBalance="80")
        assert g.step() == "flat" and events.is_dir()
        assert assert_halt_notice(events) == (root / "halt").read_bytes()


def test_failed_notice_does_not_interrupt_takeover(fixture, monkeypatch):
    # 反复因写提醒退出会让失联计时从头来，库外仓就一直没人平。
    root, ex, ft, now = fixture
    events = root / "events"
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        ft.stopbuy.side_effect = ft.status.side_effect = ft.show_config.side_effect = TimeoutError
        ex.fapiPrivateV2GetAccount.return_value.update(totalMarginBalance="79")
        ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
        with patch.object(halt, "put", full_events):
            now[0] += 6
            assert g.step() == "halt" and (root / "halt").exists()
            assert json.loads(g.journal.read_bytes())["state"]["nav"]["locked"]
            assert not any(events.iterdir())
            ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])
            ex.fapiPrivateGetOpenOrders.return_value = [dict(CLOSE["空"], orderId=8, reduceOnly=True,
                status="NEW", origQty="0.1", executedQty="0")]
            now[0] += 180
            assert g.step() == "halt"
            ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])
            now[0] += 420
            assert g.step() == "halt" and not (root / ".writer").read_bytes()
        now[0] += 6
        assert g.step() == "halt"
        assert sorted(json.loads(p.read_bytes())["kind"] for p in events.iterdir()) == ["halt", "stuck", "unresolved"]


def test_clock_jump_or_expired_book(fixture):
    root, ex, ft, now = fixture
    with Guard(root, ex, ft) as g:
        with patch.object(ex, "fapiPublicGetTime", return_value={"serverTime": 10**10}):
            assert g.step() == "hold" and not (root / "continuity").exists()
        now[0] += 6
        assert g.step() == "ready"
        # 本机距 88 天断档线还差一分钟，第二次取时跳过三个月流水边界。正常时钟仍能接账。
        now[0] += 88 * 86400 - 60
        with patch.object(ex, "fapiPublicGetTime", side_effect=[{"serverTime": t * 1000} for t in (now[0], now[0] + 2 * 86400 + 120)]):
            assert g.step() == "hold" and not (root / "continuity").exists()
        now[0] += 6
        assert g.step() == "ready"
        before = g.journal.read_bytes()
        now[0] += 173 * 86400
        assert g.step() == "hold" and (root / "continuity").exists()
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        assert g.journal.read_bytes() == before and not (root / "halt").exists()


def test_release_locked_book_with_intact_tip(fixture):
    # 主线已测标记与指纹一起丢失。另测仅丢标记，指纹仍能对上。
    def missing_lock(journal, kept, *desk):
        test_unlock.FALL(journal, *desk)
        journal.with_name("halt").unlink()
    test_unlock.test_release(fixture, missing_lock, True, 110, "转为全停", 5, "13/10")


@pytest.mark.parametrize("edge", [0.000001, 7])
def test_release_clock_boundary(fixture, edge):
    # 本机读钟跨过 88 天时，不能因为交易所跳钟就放弃副本中的峰值。
    root, ex, ft, now = fixture
    setup_bot(root, ft)
    journal, account = root / "journal.ndjson", ex.fapiPrivateV2GetAccount.return_value
    account.update(totalMarginBalance="130")
    assert beats(*fixture) == "ready"
    copy = journal.read_text()
    at = halt.snapshot(journal)[1]["nav"]["at"]
    journal.write_text("{")
    (root / ".tip").unlink()
    account.update(totalMarginBalance="100")
    assert beats(*fixture) == "hold"
    before = {p.name: p.read_bytes() for p in root.iterdir() if p.is_file()}
    end = at + 88 * 86400
    first = iter([end - edge])
    with (patch("time.time", side_effect=lambda: next(first, end)),
          glitch(ex, "fapiPublicGetTime", 8, dict(serverTime=10 ** 10))):
        assert "锁还在：" in click(*fixture, copy)
    assert {name: (root / name).read_bytes() for name in before} == before and not ft.start.called
    assert beats(*fixture) == "hold" and "转为全停" in click(*fixture, copy)
    nav = halt.snapshot(journal)[1]["nav"]
    assert (nav["peak"], nav["locked"]) == ("13/10", True) and not ft.start.called
    assert beats(*fixture) == "flat" and not (root / ".writer").read_bytes()


def confirm_halt(fixture, copy, old):
    # 旧断档的签名不能解全停。签了眼下的全停，交易所还有委托也不能解。
    root, ex, ft, now = fixture
    journal, mark = root / "journal.ndjson", root / "halt"
    raw = mark.read_bytes()
    if raw.startswith(b"{"): assert json.loads(raw)["kind"] == "halt"
    else: assert len(raw) == 64 and not set(raw) - set(b"0123456789abcdef")
    reply = click(*fixture, copy, old)
    assert "口令对不上" in reply and not ft.start.called
    with patch.object(ex, "fapiPrivateGetOpenOrders", return_value=[{}]):
        assert "还没清完" in click(*fixture, copy) and mark.exists() and not ft.start.called
    now[0] += 6
    said = click(*fixture, copy)
    assert "全停已解除" in said and beats(*fixture) == "ready"
    ft.start.assert_called_once_with()
    nav = json.loads(journal.read_text())["state"]["nav"]
    assert not nav["locked"] and nav["peak"] == nav["value"] == ("11/10" if copy else "1")
    if not copy: assert "重新起算" in said


def test_empty_gap_with_locked_book(fixture):
    # 锁账还在，断档标记却空了。确认断档只能转为全停，确认全停之前不能启动。
    root, ex, ft, now = fixture
    mark, gap, account = root / "halt", root / "continuity", ex.fapiPrivateV2GetAccount.return_value
    setup_bot(root, ft)
    account.update(totalMarginBalance="125")
    assert beats(*fixture) == "ready"
    account.update(totalMarginBalance="100")
    assert beats(*fixture) == "flat"
    copy = (root / "journal.ndjson").read_text()
    assert json.loads(copy)["state"]["nav"]["locked"]
    first = assert_halt_notice(root / "events")
    mark.rename(root / "丢失")
    assert beats(*fixture) == "flat" and not mark.exists() and gap.exists()
    assert halt.snapshot(root / "journal.ndjson")[1]["nav"]["peak"] == "5/4"
    old = sign(root)
    gap.write_bytes(b"")
    account.update(totalMarginBalance="110")
    assert beats(*fixture) == "flat" and not (root / ".writer").read_bytes()
    assert gap.read_bytes() == b"" and halt.snapshot(root / "journal.ndjson")[1]["nav"]["locked"]
    assert "口令对不上" in click(*fixture, copy, old) and not ft.start.called
    now[0] += 6
    assert "转为全停" in click(*fixture, copy) and mark.exists() and not ft.start.called
    assert beats(*fixture) == "flat" and not (root / ".writer").read_bytes()
    nav = halt.snapshot(root / "journal.ndjson")[1]["nav"]
    assert nav["locked"] and nav["peak"] == "5/4"
    second = mark.read_bytes()
    assert json.loads(second)["id"] != json.loads(first)["id"]
    for raw in (first, second):
        notice = root / "events" / (json.loads(raw)["id"] + ".json")
        assert notice.read_bytes() == raw
    confirm_halt(fixture, copy, old)


def test_bad_gap_id_does_not_obscure_drawdown(fixture):
    # 原始编号坏了仍按主账和副本判线，确认断档不能解掉刚触发的全停。
    root, ex, ft, now = fixture
    journal, gap, account = root / "journal.ndjson", root / "continuity", ex.fapiPrivateV2GetAccount.return_value
    setup_bot(root, ft)
    account.update(totalMarginBalance="125")
    assert beats(*fixture) == "ready"
    copy = journal.read_text()
    (root / ".tip").rename(root / "旧指纹")
    assert beats(*fixture) == "hold"
    gap.write_text(json.dumps(json.loads(gap.read_bytes()) | {"id": "bad"}))
    old = sign(root)
    account.update(totalMarginBalance="100")
    reply = click(*fixture, copy, old)
    assert "转为全停" in reply and (root / "halt").exists() and not ft.start.called
    nav = json.loads(journal.read_text())["state"]["nav"]
    assert nav["peak"] == "5/4"
    assert nav["locked"] and nav["value"] == "1"
    account.update(totalMarginBalance="110")
    with patch.object(ft, "status", side_effect=[[{"trade_id": 1}], []]):
        assert beats(*fixture) == "flat" and not (root / ".writer").read_bytes()
    ft.forceexit.assert_called_once_with("1", ordertype="market")
    confirm_halt(fixture, copy, old)


def test_lock_survives_lost_book_before_first_restart(fixture):
    # 新版盘满时可以用指纹硬链接做全停标记，峰值在主账里。移走主账后仍须撤平。
    root, ex, ft, now = fixture
    setup_bot(root, ft)
    account, mark = ex.fapiPrivateV2GetAccount.return_value, root / "halt"
    with Guard(root, ex, ft) as g, patch.object(halt, "put", no_halt):
        copy, old = g.journal.read_text(), sign(root)
        account.update(totalMarginBalance="125")
        assert g.step() == "ready"
        account.update(totalMarginBalance="100")
        for _ in range(3):
            now[0] += 6
            assert g.step() == "flat" and not (root / ".writer").read_bytes()
            nav = halt.snapshot(g.journal)[1]["nav"]
            assert nav["locked"] and nav["peak"] == "5/4"
        saved = mark.read_bytes()
        g.journal.rename(root / "丢失")
    account.update(totalMarginBalance="110")
    assert beats(*fixture) == "flat" and saved and mark.read_bytes() == saved
    assert "口令对不上" in click(*fixture, copy, old) and not ft.start.called


@pytest.mark.parametrize("error", [PermissionError, OSError, None])
def test_gap_upgrade_without_halt_marker(fixture, error):
    # 旧通知已收走。重新接账发现触线，不能凭原先确认断档的回执启动。
    root, ex, ft, now = fixture
    setup_bot(root, ft)
    gap, events, journal = root / "continuity", root / "events", root / "journal.ndjson"
    account = ex.fapiPrivateV2GetAccount.return_value
    account.update(totalMarginBalance="125")
    assert beats(*fixture) == "ready"
    copy = journal.read_text()
    (root / ".tip").rename(root / "旧指纹")
    assert beats(*fixture) == "hold"
    signed = sign(root)
    events.rename(root / "已收")
    account.update(totalMarginBalance="100")
    def write(path, data):
        if error and path == journal: raise OSError
        no_halt(path, data)
    now[0] += 6
    with patch.object(halt, "put", write), patch.object(unlock, "put", write):
        reply = click(*fixture, copy, signed)
        assert ("没解除" if error else "转为全停") in reply and not ft.start.called
    nav = halt.snapshot(journal)[1]["nav"]
    assert nav["peak"] == "5/4" and nav["locked"] is (error is None)
    def read(path, real=halt.Path.read_bytes):
        if error and path == gap: raise error
        return real(path)
    with patch.object(halt.Path, "read_bytes", read), patch.object(halt, "put", no_halt):
        with patch.object(ft, "status", side_effect=[[{"trade_id": 1}], []]):
            assert beats(*fixture) == "flat" and not (root / ".writer").read_bytes()
        ft.forceexit.assert_called_once_with("1", ordertype="market")
        assert "口令对不上" in click(*fixture, copy, signed) and not ft.start.called
        if error: return
        assert beats(*fixture) == "flat"
        notice = assert_halt_notice(events)
    assert beats(*fixture) == "flat" and (root / "halt").exists()
    assert assert_halt_notice(events) == notice


@pytest.mark.parametrize("gap,copied", [(False, True), (True, True), (False, False)])
def test_lost_journal_after_failed_halt_write(fixture, gap, copied):
    # 交收时写盘失败。旧副本没有新峰值，旧回执不能复工。
    root, ex, ft, now = fixture
    journal, mark, account = root / "journal.ndjson", root / "halt", ex.fapiPrivateV2GetAccount.return_value
    setup_bot(root, ft)
    copy = journal.read_text() if copied else ""
    account.update(totalMarginBalance="125")
    assert beats(*fixture) == "ready"
    if gap:
        (root / ".tip").rename(root / "旧指纹")
        assert beats(*fixture) == "hold" and (root / "continuity").exists()
        now[0] += 6
    old = sign(root)
    failed = False
    def full(path, data, write=halt.put):
        nonlocal failed
        if path == mark:
            failed = True
            raise OSError("满了")
        write(path, data)
    account.update(totalMarginBalance="100")
    with patch.object(halt, "put", full):
        if gap:
            assert "转为全停" in click(*fixture, copy, old) and not ft.start.called
        else:
            assert beats(*fixture) == "flat"
    assert failed and mark.exists()
    nav = halt.snapshot(journal)[1]["nav"]
    assert nav["locked"] and nav["peak"] == "5/4"
    if gap:
        assert "口令对不上" in click(*fixture, copy, old) and not ft.start.called
    assert beats(*fixture) == "flat" and mark.exists()
    notice = assert_halt_notice(root / "events")
    journal.rename(root / "丢失")
    account.update(totalMarginBalance="110")
    assert beats(*fixture) == "flat" and mark.exists() and not (root / ".writer").read_bytes()
    assert not journal.exists() and assert_halt_notice(root / "events") == notice
    if mark.read_bytes().startswith(b"{"): assert mark.read_bytes() == notice
    confirm_halt(fixture, copy, old)


def test_halt_notice_after_sync_error(fixture):
    # 通知已落盘，最后同步才报错。仍要当拍撤平，重启也不重写已交付的原件。
    root, ex, ft, now = fixture
    ft.show_config.return_value.update(state="paused")
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    events, saved = root / "events", []
    def sync(path, data, write=halt.put):
        write(path, data)
        if path.parent == events:
            saved.append(data)
            raise OSError(errno.EIO, "同步失败")
    with patch.object(halt, "put", sync):
        with Guard(root, ex, ft) as g, patch.object(ft, "status", side_effect=[[{"trade_id": 1}], []]):
            assert g.step() == "flat"
            ft.forceexit.assert_called_once_with("1", ordertype="market")
        now[0] += 6
        with Guard(root, ex, ft) as g:
            assert g.step() == "flat" and not (root / ".writer").read_bytes()
    assert saved == [assert_halt_notice(events)] == [(root / "halt").read_bytes()]
