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
