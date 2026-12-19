"""交接只转移续做责任，不改变平台权限、资金状态或实盘条件。"""
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sqlite3


def _digest(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("未找到交接证据")
    data = path.read_bytes()
    if not data.strip():
        raise ValueError("交接证据为空")
    return hashlib.sha256(data).hexdigest()


def _evidence(state, snapshot):
    result = {k:snapshot[k] for k in ("order","agents","goal","acceptance")}
    for k in ("goal","acceptance"):
        if _digest(state/(k+".md")) != result[k]:
            raise ValueError("交接证据已发生变化")
    result["report"] = _digest(state/"阶段验收.md")
    return json.dumps(result, sort_keys=True)


def register(dispatcher, round_id, lock_fd):
    """只由施工主轮在给出四类结果后调用。终态登记和锁释放由原持锁者完成。"""
    from ops.dispatch.receipts import desktop_pending
    state = dispatcher.state
    if not os.path.samestat(os.fstat(lock_fd),(state/"writer.lock").stat()):
        raise PermissionError("不是本项目写入权")
    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    last = (state/"rounds.log").read_text().strip().splitlines()[-1].split()
    if len(last) not in (4,5) or last[1:4] != [round_id, "started", str(os.getpid())]:
        raise PermissionError("缺少本轮施工登记")
    snapshot = dispatcher._snapshot()
    evidence = _evidence(state, snapshot)
    with dispatcher._connect() as db, db:
        db.execute("BEGIN IMMEDIATE")
        if desktop_pending(db, state, remember=True):
            raise ValueError("施工期间远端动作尚待核准")
        previous = db.execute("SELECT e.key,h.evidence,h.event FROM handover h JOIN events e "
                              "ON h.event=e.id WHERE h.slot=1").fetchone()
        if previous:
            if previous[0] == round_id and previous[1] == evidence:
                return previous[2]
            raise ValueError("已存在交接，不得覆盖")
        if (db.execute("SELECT 1 FROM events WHERE done_by IS NULL LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM actions WHERE state='pending' LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM hold LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM rounds WHERE state='running' LIMIT 1").fetchone()
                or db.execute("SELECT 1 FROM waits WHERE deadline<=? LIMIT 1",
                              (dispatcher.clock(),)).fetchone()):
            raise ValueError("先处理已触发事件和在途动作")
        waits = [r[0] for r in db.execute("SELECT topic FROM waits ORDER BY topic")]
        if not dispatcher._put(db, "handoff", round_id):
            raise ValueError("交接事件来源未核实")
        event = db.execute("SELECT id FROM events WHERE kind='handoff' AND key=?", (round_id,)).fetchone()[0]
        db.execute("INSERT INTO handover VALUES(1,?,?,?)", (event,evidence,json.dumps(waits)))
        return event


def _read(state):
    file = Path(state).resolve()/"dispatch.sqlite3"
    if not file.is_file():
        return None
    with closing(sqlite3.connect(file.as_uri()+"?mode=ro",uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='handover'").fetchone():
            return None
        db.row_factory = sqlite3.Row
        return db.execute("""SELECT h.event, h.evidence, h.subjects, e.key, e.done_by,
             r.state, r.finished, r.summary, p.sent FROM handover h
             JOIN events e ON h.event=e.id AND e.kind='handoff'
             LEFT JOIN rounds r ON e.done_by=r.id
             LEFT JOIN reports p ON p.id='round-'||r.id WHERE h.slot=1""").fetchone()


def verify(state, ctx, root):
    """首次接手前及提交结果前复核。实时看板允许出现新增条目。"""
    events = [e for e in ctx.events if e.kind == "handoff"]
    if not events:
        return
    row = _read(state)
    if (len(events)!=1 or not row or row["event"] != events[0].id or row["key"] != events[0].key
            or row["done_by"] is not None or row["evidence"] != _evidence(state, ctx.snapshot)
            or _digest(root/"Dajiangjun.md") != ctx.snapshot["order"]
            or _digest(root/"AGENTS.md") != ctx.snapshot["agents"]):
        raise ValueError("交接事件无法核实")


def read_handoff(state):
    """只读查询。收到事件、已处理和看板已更新分别给出。"""
    row = _read(state)
    if not row:
        return {"registered":False, "taken":False}
    taken = bool(row["done_by"] and row["state"]=="done" and row["finished"] and row["summary"])
    return {"registered":True, "taken":taken, "event":row["event"], "source":row["key"],
            "topics":json.loads(row["subjects"]), "round":row["done_by"],
            "summary":row["summary"] if taken else None, "reported":bool(row["sent"])}
