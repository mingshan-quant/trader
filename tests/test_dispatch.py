import json
from pathlib import Path
import sqlite3

import pytest
from ops.dispatch.__main__ import tick

@pytest.fixture
def state(tmp_path):
    (tmp_path / "host.json").write_text(json.dumps({"root": str(tmp_path)}))
    with sqlite3.connect(tmp_path / "dispatch.sqlite3") as db:
        db.executescript("""
            CREATE TABLE events(id INTEGER PRIMARY KEY, kind, key, created, done_by, UNIQUE(kind,key));
            CREATE TABLE rounds(id PRIMARY KEY, owner, state, started, snapshot, checkpoint, summary, finished);
            CREATE TABLE attempts(round_id,event_id);
            CREATE TABLE waits(topic PRIMARY KEY, deadline, period, watch, baseline, pending);
            CREATE TABLE research_registrations(topic PRIMARY KEY, digest);
        """)
    return tmp_path


def test_retry_same_events_after_error(state):
    db = sqlite3.connect(state / "dispatch.sqlite3")
    with db:
        db.executemany("INSERT INTO events VALUES(?,?,?,0,NULL)", [(1, "resume", "a"), (2, "risk", "b")])
    def fail(*args):
        tick(state, lambda *_: pytest.fail("重复持锁"))
        raise RuntimeError("usage limit 字样不应写成长期停调")
    with pytest.raises(RuntimeError):
        tick(state, fail)
    def resume(s, root, rid, ids, lock):
        assert ids == [2, 1]
        return dict(done=[2], checkpoint="风险已核对", resume=False)
    tick(state, resume)
    assert db.execute("SELECT id FROM events WHERE done_by IS NULL").fetchall() == [(1,)]
    assert db.execute("SELECT count(*) FROM attempts").fetchone() == (4,)


def test_changed_registration_only(state):
    record = state / "research/r203/registration.md"
    record.parent.mkdir(parents=True)
    calls = []
    def work(s, root, rid, ids, lock):
        calls.append(ids)
        return dict(done=ids, checkpoint="完成", resume=False)
    for text in ["a", "a", "b"]:
        record.write_text(text)
        tick(state, work)
    assert calls == [[1], [2]]


def test_client_result_and_offline_halt(state, monkeypatch):
    import subprocess
    from ops.dispatch.__main__ import client_failure
    board = state / "明山看板.md"
    board.write_text("# 明山看板\n进度\n\n## 按日归档\n\n")
    offline = state / "offline-events"
    offline.mkdir()
    item = dict(id="b"*32, ts=100, kind="halt", symbol="", side="", quantity="", reason="触线")
    (offline / (item["id"] + ".json")).write_text(json.dumps(item))
    tick(state)
    assert "账户全停" in board.read_text().split("## 按日归档")[0]
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 1, "", "Not logged in"))
    client_failure(state, subprocess.CompletedProcess([], 1, "usage limit", ""))
    assert "登录失效" in board.read_text() and "额度已尽" not in board.read_text()
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess([], 0, "", ""))
    raw = json.dumps(dict(type="turn.failed", error=dict(code="usage_limit_reached", resets_at=1800000000)))
    client_failure(state, subprocess.CompletedProcess([], 1, raw, ""))
    front = board.read_text().split("## 按日归档")[0].strip()
    assert "额度已尽" in front and "重置" in front and len(front.splitlines()) <= 5


def test_board_during_busy_round(state, monkeypatch):
    import subprocess
    from unittest.mock import MagicMock
    from ops.dispatch.__main__ import run
    offline = state / "offline-events"
    offline.mkdir()
    (state / "online").mkdir()
    proc = MagicMock()
    proc.returncode = 0
    proc.__enter__.return_value = proc
    def communicate(prompt, timeout):
        if prompt:
            item = dict(id="e"*32, ts=100, kind="halt", symbol="", side="", quantity="", reason="触线")
            (offline / (item["id"] + ".json")).write_text(json.dumps(item))
            raise subprocess.TimeoutExpired("codex", timeout)
        assert "账户全停" in (state / "明山看板.md").read_text().split("## 按日归档")[0]
        (state / "online/test/result.json").write_text('{"done":[1]}')
        return "", None
    proc.communicate.side_effect = communicate
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: proc)
    with (state / "writer.lock").open("ab") as lock:
        assert run(state, state, "test", [1], lock)["done"] == [1]
    assert proc.communicate.call_count == 2


def test_timeout_keeps_delivered_alert(state, monkeypatch):
    import subprocess
    from ops.dispatch.__main__ import sync_board
    config = state / "private/ssh/config"
    config.parent.mkdir(parents=True)
    config.touch()
    def timeout(cmd, cwd, **kwargs):
        item = dict(id="c"*32, ts=100, kind="halt", symbol="", side="", quantity="", reason="触线")
        (Path(cwd) / (item["id"] + ".json")).write_text(json.dumps(item))
        raise subprocess.TimeoutExpired(cmd, 15)
    monkeypatch.setattr(subprocess, "run", timeout)
    sync_board(state, state)
    front = (state / "明山看板.md").read_text().split("## 按日归档")[0]
    assert "账户全停" in front and "快照未确认" in front
