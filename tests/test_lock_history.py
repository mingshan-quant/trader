"""旧支 650337d 的异机留底、交接和通知。全部收件来自临时目录。"""
import json
from pathlib import Path

import pytest
import test_board

from ops import backup, board
from test_board import HALT, ledger, release, sftp

mailbox = test_board.mailbox


def archive(old):
    return {name + ".u": text for name, text in old.items()}


@pytest.mark.parametrize("fault", [
    "archiving", "rename", "tip", "late-event", "missing", "behind", "unrelated", "stale",
    "missing-tip", "behind-tip", "twice-tip", "halt-tip", "fork-tip",
])
def test_interrupted_release(tmp_path, mailbox, monkeypatch, fault):
    # 旧支 376。先留底，账和指纹都写妥才撤旧锁。迟到的解除回执不能接管比它新的账。
    peer, receive = mailbox
    old, event, _ = release()
    prev = json.loads(old["journal.ndjson"])["prev"]
    if fault == "stale": old.update(ledger(2, prev, ts=102, at=100))
    new = ledger(3, old[".tip"], ts=103, at=103, locked=False, peak="3/2", value="3/2")
    stamp = {"stale": 101, "late-event": 104}.get(fault, 103)
    event["events/u.json"] = event["events/u.json"].replace("104", str(stamp))
    kept = old.copy()
    if fault == "archiving":
        (peer/"events/u.json").write_text(event["events/u.json"])
        kept["journal.ndjson.u"] = kept.pop("journal.ndjson")
    if fault in ("missing", "missing-tip", "fork-tip"): kept.pop(".tip")
    if fault in ("behind", "behind-tip", "twice-tip"): kept[".tip"] = prev
    if fault == "unrelated": kept[".tip"] = ledger(7)[".tip"]
    for name, text in kept.items(): (peer/name).write_text(text)
    panel = tmp_path/"明山看板.md"
    def clash():
        return panel.exists() and "全停异机快照未确认" in panel.read_text()
    def interrupt(name):
        # 原来的改名已换成写副本和撤锁，仍分别在指纹留底、新指纹落盘、旧锁撤下前中断。
        obj, method = (Path, "unlink") if name == "halt" else (backup, "replace_file")
        write, hit = getattr(obj, method), []
        def fail(path, *a, **kw):
            if path == peer/name and (name != ".tip" or (peer/"journal.ndjson").read_text() == new["journal.ndjson"]):
                hit.append(name)
                raise OSError
            return write(path, *a, **kw)
        with monkeypatch.context() as patch:
            patch.setattr(obj, method, fail)
            saved = receive(new | event)
        assert hit == [name]
        if name != ".tip.u":
            assert saved["journal.ndjson"] == new["journal.ndjson"] and saved["halt"] == old["halt"]
            assert (saved.get(".tip") == new[".tip"]) == (name == "halt")
            assert all(saved[k+".u"] == old[k] for k in ("journal.ndjson", ".tip"))
            assert not clash()
        return saved
    if fault == "rename": interrupt(".tip.u")
    if fault.endswith("tip"):
        saved = interrupt("halt" if fault == "halt-tip" else ".tip")
        if fault == "fork-tip": kept = saved
        if fault in ("tip", "twice-tip", "halt-tip", "fork-tip"):
            new = ledger(4, prev if fault == "fork-tip" else new[".tip"], ts=109, at=109, locked=False, peak="3/2")
        if fault in ("twice-tip", "halt-tip"): interrupt(".tip")
    expected = kept if fault in ("fork-tip", "unrelated", "stale") else new | archive(old)
    for _ in range(2):
        assert receive(new | event) == expected | event
        if fault.endswith("tip"): assert clash() == (fault == "fork-tip")


@pytest.mark.parametrize("locked", [False, True])
def test_gap_restart(mailbox, locked):
    # 旧支 306。过期账带峰值和划转，只有从未锁住的账能凭断档解除重新起算。
    _, receive = mailbox
    old, event, _ = release(gap=True, reset=True)
    old.update(ledger(1, "", ts=99, at=99, locked=locked, value="3/2" if locked else "2",
                      ledger=[dict(id="1", ms=90000, amount="2")]))
    assert receive(old) == old
    stamp = 10_000_000
    event["events/u.json"] = event["events/u.json"].replace("104", str(stamp))
    new = ledger(2, "", ts=stamp, at=stamp, locked=False, peak="1", value="1", ledger=[])
    assert receive(new | event) == event | (old if locked else new | archive(old))


@pytest.mark.parametrize("case", ["old-lock", "late-event", "halt", "halt-first", "weak"])
def test_gap_release(mailbox, case):
    # 旧支 326。当前峰值在净值账里，弱证据用新账峰值低于旧账来重放。
    _, receive = mailbox
    old, event, _ = release(gap=True)
    if case == "weak": old.update(ledger(2, ts=100, at=100, locked=False, peak="3"))
    assert receive(old) == old
    halted = case in ("halt", "halt-first", "weak")
    halt = {"halt": json.dumps(dict(id="H", kind="halt", ts=103))} if halted else {}
    new = ledger(3, old[".tip"], ts=103, at=103, locked=halted, value="3/2" if halted else "2")
    receipt = json.loads(event["events/u.json"])
    if case != "halt-first": receipt["ts"] = 103
    if halted: receipt["reason"] += "净值到过全停线，转为全停，平完仓再点一次"
    event["events/u.json"] = json.dumps(receipt)
    if case not in ("halt", "weak"):
        first = {} if case == "late-event" else {"continuity": old["continuity"]}
        saved = receive(new | halt | first | (event if case == "old-lock" else {}))
        assert saved["continuity"] == old["continuity"]
        if halted: assert saved["halt"] == halt["halt"]
    saved = receive(new | halt | event)
    if case == "weak":
        assert saved == old | halt | event
        return
    assert saved == new | archive(old) | halt | event
    present = halt or {"continuity": json.dumps(dict(id="G", kind="continuity", ts=106))}
    assert receive(new | present | event) == saved | present


@pytest.fixture
def transport(tmp_path, monkeypatch):
    # 和 test_board.mailbox 一样用假 SFTP，这里还要收坏编码，不能把所有原件都按文本读回。
    far, peer = tmp_path/"far/risk", tmp_path/"halt-backup-v5"
    (far/"events").mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    monkeypatch.setattr(backup.subprocess, "run", sftp)
    return far, peer, tmp_path/"明山看板.md"


@pytest.mark.parametrize("fault", ["utf8", "read_text", "repeat"])
def test_pending_failure_does_not_block_others(tmp_path, monkeypatch, transport, fault):
    # 旧支 460。现在直接读本机事件，读不出和处理后旧件仍在都不应妨碍另一条，也不应重复报。
    far, peer, panel = transport
    pending = peer/"events/b.json"
    pending.parent.mkdir(parents=True)
    pending.write_text('{"id":"b","kind":"first_fill","ts":101}')
    for name, text in HALT.items(): (far/name).write_text(text)
    read, hits = Path.read_text, []
    def faulty(path, *a, **kw):
        if path == pending:
            hits.append(path)
            if fault == "read_text": raise OSError
            if fault == "utf8": return b"\xff".decode()
        return read(path, *a, **kw)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", faulty)
        for _ in range(3): backup.backup(tmp_path)
        assert hits and "账户全停" in panel.read_text()
    backup.backup(tmp_path)
    body = panel.read_text().partition("\n")[2]
    assert body.count("账户全停") == body.count("首笔成交待核验") == 1


def test_backup_without_event_write(tmp_path, transport, monkeypatch):
    # 旧支 481。通知未能写入时两把锁和净值账都要留下，下轮还要补齐原事件。
    far, peer, panel = transport
    sent = HALT | ledger(2) | {"continuity": json.dumps(dict(kind="continuity", id="gap", ts=100))}
    for name, text in sent.items(): (far/name).write_text(text)
    write = backup.replace_file
    def fail(path, data):
        if path == peer/"events/a.json": raise OSError
        write(path, data)
    with monkeypatch.context() as patch:
        patch.setattr(backup, "replace_file", fail)
        backup.backup(tmp_path)
        assert all((peer/name).read_text() == text for name, text in sent.items() if name != "events/a.json")
    backup.backup(tmp_path)
    assert (peer/"events/a.json").read_text() == sent["events/a.json"] and "账户全停" in panel.read_text()


def budgeted_round(state, panel, monkeypatch):
    # 旧支 510 的单轮读预算。只跑收件与看护，不用真实闹钟或交易库连接。
    read, left = Path.read_text, 16
    class Budget(BaseException): pass
    def limited(path, *args, **kwargs):
        nonlocal left
        if path == panel or path.parent == panel.parent/"明山看板归档":
            if not left: raise Budget
            left -= 1
        return read(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", limited)
        try:
            backup.backup(state)
            backup.watch(panel.parent, state)
        except Budget: assert left == 0


@pytest.mark.parametrize("seen", [None, "board"])
def test_watch_after_archive(tmp_path, monkeypatch, seen):
    from test_daily import site
    # 旧支 525。有旧归档时，净值停写仍要报，只唤醒一次。
    pages, age = 8, 16
    old = ledger(1, "", ts=100, at=100, value="2", locked=False, ledger=[])
    root, state = site(tmp_path, {f"halt-backup-v5/{k}": (v, age) for k, v in old.items()} |
                       {f"明山看板归档/{i}.md": "旧记录" for i in range(pages)})
    monkeypatch.setattr(backup.subprocess, "run", sftp)
    monkeypatch.setattr(backup, "latest", lambda *_: None)
    monkeypatch.setattr(backup, "behind", lambda *_: [])
    panel, wake = root/"明山看板.md", state/"wake"
    if seen:
        events = state/"halt-backup-v5/events"
        events.mkdir()
        (events/"old.json").write_text('{"id":"old","kind":"size","ts":99}')
        board.ingest(events, {}, root=root, wake=wake)
        wake.unlink()
    calls = 0
    for _ in range(3):
        budgeted_round(state, panel, monkeypatch)
        if wake.exists():
            calls += 1
            wake.unlink()
    header, _, body = panel.read_text().partition("\n")
    alarm = "丞相净值 15 分钟没动"
    assert alarm in header and body.count(alarm) == calls == 1
    budgeted_round(state, panel, monkeypatch)
    assert not wake.exists()


def test_continuity_keeps_original(mailbox):
    # 旧支 182。现行锁原文不随观测值改写。同名异物、缺字段或断线不能盖掉锁和通知。
    _, receive = mailbox
    mark = dict(id="G", kind="continuity", ts=100, symbol="", side="", quantity="")
    raw = json.dumps(mark)
    kept = {"continuity": raw, "events/G.json": raw}
    assert receive(kept) == kept
    samples = [dict(mark, id="other"), dict(mark, kind="halt"), dict(mark, ts=101),
               {k: v for k, v in mark.items() if k != "quantity"}]
    for sent in [*(json.dumps(v) for v in samples), raw[:-1] + "…"]:
        assert receive({"continuity": sent}) == kept
