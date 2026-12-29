"""650337d 的归档提醒与备份交接。只在临时目录收发。"""
import json, os
from pathlib import Path

import pytest

from ops import backup, board
import test_board
import test_lock_history
from test_board import HALT, deals, ledger, release, sftp
from test_daily import site
from test_lock_history import archive

mailbox = test_board.mailbox
transport = test_lock_history.transport


def test_old_notice_in_archive_does_not_hide_stale_book(tmp_path, monkeypatch):
    # 525。旧件在第八页。首页、工作记录和归档合计每轮最多读 16 次。
    old = ledger(1, "", ts=100, at=100, value="2", locked=False, ledger=[])
    root, state = site(tmp_path, {f"halt-backup-v5/{k}": (v, 16) for k, v in old.items()} |
                       {f"明山看板归档/{i}.md": "旧记录" for i in range(7)} |
                       {"工作记录.md": "", "明山看板归档/切换前.md": ""})
    monkeypatch.setattr(backup.subprocess, "run", sftp)
    monkeypatch.setattr(backup, "latest", lambda *_: None)
    monkeypatch.setattr(backup, "behind", lambda *_: [])
    panel, log, wake = root/"明山看板.md", root/"工作记录.md", state/"wake"
    events, before = state/"halt-backup-v5/events", panel.read_text()
    events.mkdir()
    (events/"old.json").write_text('{"id":"old","kind":"size","ts":99}')
    board.ingest(events, {}, root=root, wake=wake)
    log.replace(root/"明山看板归档/0.md")
    log.touch()
    panel.write_text(before)
    wake.unlink()

    read, glob = Path.read_text, Path.glob
    monkeypatch.setattr(Path, "glob", lambda path, pattern: iter(sorted(glob(path, pattern), reverse=True)))
    def counted(path, *a, **kw):
        if path in (panel, log) or path.parent == root/"明山看板归档":
            reads.append(path)
        return read(path, *a, **kw)
    calls = 0
    for n in range(4):
        reads = []
        with monkeypatch.context() as patch:
            patch.setattr(Path, "read_text", counted)
            backup.backup(state)
            backup.watch(root, state)
        assert 0 < len(reads) <= 16
        if n == 3:
            assert not wake.exists()
        elif wake.exists():
            calls += 1
            wake.unlink()
        if n == 2:
            alarm = "丞相净值 15 分钟没动"
            assert alarm in panel.read_text().partition("\n")[0]
            assert log.read_text().count(alarm) == calls == 1


def send(folder, packet):
    for name, text in packet.items(): (folder/name).write_text(text)


def stored(peer):
    return {p.name: p.read_text() for p in peer.iterdir() if p.is_file()}


def test_receipts_before_board_write(tmp_path, transport, monkeypatch):
    # 125 的落盘部分。等写板锁被中断，仍能读回成交、两把锁、账和未解码的通知。
    far, peer, panel = transport
    wake = tmp_path/"wake"
    (tmp_path/"工作记录.md").touch()
    locks = {"halt": HALT["events/a.json"], "continuity": json.dumps(dict(kind="continuity", id="gap", ts=100))}
    send(far, HALT | locks)
    (far/"events/bad.json").write_bytes(b"{\xff}")
    class Busy(BaseException): pass
    def busy(*_): raise Busy
    for n, (sent, kept) in enumerate(((2, 2), (1, 2), (3, 2), (3, 3)), 1):
        if n == 2:
            for name in (*locks, "events/a.json", "events/bad.json"): (far/name).unlink()
            (peer/"events/b.json").write_text('{"id":"b","kind":"first_fill","ts":101}')
        # 新账到了，两锁不齐且无解除回执，必须继续保留旧账。
        if n == 4: send(far, locks)
        trades = deals(*range(1, n+1))
        send(far, ledger(sent) | trades)
        wake.unlink(missing_ok=True)
        with monkeypatch.context() as patch:
            patch.setattr(board.fcntl, "flock", busy)
            with pytest.raises(Busy): backup.backup(tmp_path)
        assert not panel.exists() and wake.exists()
        assert (tmp_path/"策略库/真钱/trades.json").read_text() == trades["trades.json"]
        assert stored(peer) == locks | ledger(kept)
        assert (peer/"events/a.json").read_text() == HALT["events/a.json"]
        assert (peer/"events/bad.json").read_bytes() == b"{\xff}"


def test_bad_receipt_cannot_replace_lock(tmp_path, transport):
    # 204 的坏件阶段。回执虽有完整的解除指令和编号，编码有误就只留证，不改账。
    far, peer, panel = transport
    (tmp_path/"工作记录.md").touch()
    old, event, new = release()
    send(far, old | {"events/old.json": old["halt"]})
    backup.backup(tmp_path)
    assert stored(peer) == old
    (far/"halt").unlink()
    bad = json.dumps(json.loads(event["events/u.json"]), ensure_ascii=False).encode().replace("全停".encode(), b"\xff")
    (far/"events/u.json").write_bytes(bad)
    send(far, new)
    backup.backup(tmp_path)
    assert (peer/"events/u.json").read_bytes() == bad and stored(peer) == old
    assert "全停提醒待核" in panel.read_text()


@pytest.mark.parametrize("ts,relock", [(99, False), (100, False), (103, False), (103, True), (103, "cut")])
def test_unlock_order_across_two_books(tmp_path, mailbox, monkeypatch, ts, relock):
    # 204 的交接阶段。从收到完整回执起验，旧回执不能撤掉同秒或更新的锁。
    peer, receive = mailbox
    log = tmp_path/"工作记录.md"
    log.touch()
    old, _, third = release()
    assert receive(old) == old
    action = dict(id="u", kind="unlock", ts=ts, reason="全停已解除，接着原账算。")
    event = {"events/u.json": json.dumps(action)}
    def locked(seq, prev, stamp):
        mark = json.dumps(dict(id="H"+str(seq), kind="halt", ts=stamp))
        return ledger(seq, prev, ts=stamp, at=stamp, value="6/5", peak="3/2") | {"halt": mark}
    if relock:
        fourth = locked(4, third[".tip"], 109)
    else:
        fourth = ledger(4, third[".tip"], ts=109, at=109, locked=False, peak="3/2", value="3/2")
        assert receive(fourth | {".tip": third[".tip"]} | event) == old | event
    if relock == "cut":
        write, hit = backup.replace_file, []
        def cut(path, data):
            write(path, data)
            if path == peer/"halt.u":
                hit.append(path)
                raise OSError
        with monkeypatch.context() as patch:
            patch.setattr(backup, "replace_file", cut)
            assert receive(fourth | event) == old | archive(old) | event
        assert hit == [peer/"halt.u"]
    for _ in range(2):
        assert receive(fourth | event) == event | (fourth | archive(old) if ts > 100 else old)
    if ts > 100 and not relock:
        latest = locked(5, fourth[".tip"], 115)
        for _ in range(2):
            assert receive(latest | event) == latest | archive(old) | event
    assert log.read_text().count("全停或断档已解除") == 1
    if ts < 100:
        late = {"events/late.json": json.dumps(dict(action, id="late", ts=98))}
        for packet in ({}, fourth):
            assert receive(packet | late) == old | event | late


@pytest.mark.parametrize("seq,archived", [(2, False), (0, False), (2, True)])
def test_restart_preserves_old_files(mailbox, seq, archived):
    # 278 的重新起算。只有两把锁或旧账已部分归档也要能交接，重放不改写原件。
    peer, receive = mailbox
    old, event, _ = release(reset=True)
    if not seq:
        old = {"halt": json.dumps(dict(kind="halt", id="H", ts=101)),
               "continuity": json.dumps(dict(kind="continuity", id="G", ts=100))}
    send(peer, old)
    if archived:
        for name in ("journal.ndjson", ".tip"): (peer/name).rename(peer/(name+".u"))
    new = ledger(seq+1, "", ts=103, at=103, locked=False, peak="1", value="1", ledger=[])
    expected = new | archive(old) | event
    assert receive(new | event) == expected
    for name in expected: os.utime(peer/name, (1, 1))
    assert receive(new | event) == expected
    assert all((peer/name).stat().st_mtime == 1 for name in expected)


@pytest.mark.parametrize("kind,title", [("first_fill", "首笔成交待核验"), ("unlock", "全停或断档已解除")])
def test_standalone_notice_keeps_book(tmp_path, transport, kind, title):
    # 433 的单独通知。只收到首笔或解除消息，同号重发不得改账、动锁或重复叫醒。
    far, peer, panel = transport
    log = tmp_path/"工作记录.md"
    log.touch()
    kept = ledger(2) | {"halt": "locked", "continuity": json.dumps(dict(kind="continuity", id="G", ts=100))}
    send(far, kept)
    backup.backup(tmp_path)
    far.rename(tmp_path/"旧")
    (far/"events").mkdir(parents=True)
    for name in kept: os.utime(peer/name, (1, 1))
    event, wake = "events/fix.json", tmp_path/"wake"
    fixed = json.dumps(dict(id="fix", kind=kind, ts=101))
    for n, sent in enumerate((fixed, fixed, json.dumps(dict(id="fix", kind="unlock", ts=102)))):
        (far/event).write_text(sent)
        backup.backup(tmp_path)
        assert (peer/event).read_text() == fixed
        assert stored(peer) == kept and all((peer/name).stat().st_mtime == 1 for name in kept)
        assert title in panel.read_text().partition("\n")[0] and log.read_text().count(title) == 1
        assert wake.exists() == (n == 0)
        wake.unlink(missing_ok=True)
