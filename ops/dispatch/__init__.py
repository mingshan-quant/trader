"""本地派工。外部输入只有经过准入的事件标识，单写者同步处理一批任务。"""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import time
import uuid

from .child import Stalled, supervise
from ops.board import SENSITIVE

_QUOTA = "额度用尽"
_ORDER = "273f3c2a57dfc2422530d3a1017ab8ce252aaae7cf981a92d0ed89e960db5d59"


def _identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,159}", value):
        raise ValueError("只接受稳定的本地编号")
    return value


def _digest(source):
    return hashlib.sha256(source).hexdigest()


def _signal(signals, topic):
    # 仅保留比对所需摘要。不向模型传入外部正文。
    return _digest(json.dumps(signals.get(topic), sort_keys=True, allow_nan=False).encode())


def _note(value):
    if not value.strip() or SENSITIVE.search(value) or any(c in value for c in "\r\n<>\0"):
        raise ValueError("需脱敏的单行摘要")
    return value


def _same_owner(pid, registered, recorded_start=None):
    """只探活，不发送终止信号。PID 复用时，不能把新进程认成施工轮次。"""
    if pid <= 0:
        raise ValueError("无效轮次 PID")
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        timestamp = datetime.fromisoformat(registered)
        if recorded_start is None and timestamp.tzinfo is None:
            return True  # 老式无时区记录无法证明 PID 已重用
        raw = subprocess.check_output(
            ["/bin/ps", "-p", str(pid), "-o", "lstart="],
            env={"TZ": "UTC", "LC_ALL": "C"}, text=True, stderr=subprocess.DEVNULL, timeout=5,
        )
        born = datetime.strptime(raw.strip(), "%a %b %d %H:%M:%S %Y").replace(tzinfo=timezone.utc)
        if recorded_start is not None:
            return int(born.timestamp()) == int(recorded_start)
        return born <= timestamp
    except (OSError, subprocess.SubprocessError, ValueError, OverflowError):
        return True  # 证据不足，继续让位


def read_status(state_dir):
    """进度查询只读，不取 writer.lock，不创建目录或数据库。"""
    from .receipts import desktop_pending
    path = Path(state_dir).resolve() / "dispatch.sqlite3"
    if not path.is_file():
        return None
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        latest = db.execute("SELECT id,started,finished,state,checkpoint,summary "
                            "FROM rounds ORDER BY rowid DESC LIMIT 1").fetchone()
        held = dict(db.execute("SELECT topic,baseline FROM hold"))
        # 军师收件改变最近轮次，Codex 的额度复查仍按原停调轮次计时。
        quota = None
        if "quota" in held:
            quota = db.execute("SELECT id,state,finished FROM rounds WHERE state='blocked' "
                               "AND summary=? ORDER BY rowid DESC LIMIT 1", (_QUOTA,)).fetchone()
        return {
            "latest": dict(latest) if latest else None,
            "quota_origin": dict(quota) if quota else None,
            "outstanding": len(_pending(db)) + desktop_pending(db, state_dir),
            "events": db.execute("SELECT count(*) FROM events WHERE done_by IS NULL").fetchone()[0],
            "next_due": db.execute("SELECT min(deadline) FROM waits WHERE pending IS NULL").fetchone()[0],
            "held": list(held),
            "claude_quota_origin": held.get("claude_quota"),
        }


@dataclass(frozen=True)
class Event:
    id: int
    kind: str
    key: str


@dataclass(frozen=True)
class Wait:
    topic: str
    due: float
    interval: float
    on_change: bool = True


@dataclass(frozen=True)
class Outcome:
    summary: str
    resume: str | None = None
    waits: tuple[Wait, ...] = ()
    research_only: bool = False


@dataclass(frozen=True)
class Action:
    id: int
    round_id: str
    target: str
    key: str
    proof: str


@dataclass(frozen=True)
class Receipt:
    state: str
    proof: str


class ResearchDeferred(RuntimeError):
    """仅暂停受影响的独立研究，保留它的事件与本轮尝试。"""


class Unavailable(RuntimeError):
    def __init__(self, reason, signal):
        if reason not in {"auth", "quota", "version", "permission", "interruption"}:
            raise ValueError("未知停调原因")
        self.reason, self.signal = reason, _identifier(signal)
        super().__init__(reason)


def _pending(db):
    return tuple(Action(*r) for r in db.execute(
        "SELECT id,origin,target,key,proof FROM actions WHERE state='pending' ORDER BY id"
    ))


def _receipt(db, action_id, result, now, *, readback=False):
    valid = {"pending", "applied"}
    if readback:
        valid.add("absent")  # 仅用于已能证明未来也不会落地的操作
    if not isinstance(result, Receipt) or result.state not in valid:
        raise ValueError("无有效回执，仍为待查")
    with db:
        changed = db.execute("UPDATE actions SET state=?, proof=?, updated=? WHERE id=? AND state='pending'",
                             (result.state, _identifier(result.proof), now, action_id)).rowcount
        if not changed or result.state != "absent":
            return
        # 中断轮次仍有原事件。正常轮次已核销原事件，失败终态和续办须同一事务落地。
        origin = db.execute("SELECT origin FROM actions a JOIN rounds r ON a.origin=r.id "
                            "WHERE a.id=? AND r.state='done'", (action_id,)).fetchone()
        if origin:
            key = f"absent-{origin[0]}-{action_id}"
            # 只有研究续做或研究回执在等时，另留异常来源，不自动重发动作。
            db.execute("INSERT INTO events(kind,key,created) SELECT 'resume',?,? WHERE NOT EXISTS "
                       "(SELECT 1 FROM events WHERE kind='resume' AND done_by IS NULL "
                       "AND key NOT GLOB 'junshi.v2.*' "
                       "AND id NOT IN (SELECT event FROM research_continuations))", (key, now))
            db.execute("INSERT INTO reports(id,category,body) VALUES(?,'异常',?)",
                       (key, "上一轮远端动作已核准未生效且不会再生效。已登记续办，核对原任务，未重发。"))


class Round:
    def __init__(self, db, fd, clock, identity, events, previous, snapshot):
        self._db, self._owner, self._clock = db, os.getpid(), clock
        self.lock_fd, self.round_id = fd, identity
        self.events, self.previous, self.snapshot = events, previous, snapshot

    def _check(self):
        if self._owner != os.getpid() or self.lock_fd is None:
            raise RuntimeError("本轮写入权已失效")

    @property
    def pending(self):
        self._check()
        return _pending(self._db)

    def triggered_waits(self):
        """按本轮事件取回原复查策略。只有在提交结果时才替换旧记录。"""
        self._check()
        now = self._clock()
        return {topic: Wait(topic, now + period, period, bool(watch))
                for topic, period, watch in self._db.execute(
                    "SELECT w.topic,w.period,w.watch FROM waits w JOIN attempts a "
                    "ON a.event_id=w.pending WHERE a.round_id=?", (self.round_id,))}

    def already_waiting(self, topic):
        self._check()
        return self._db.execute("SELECT 1 FROM waits WHERE topic=? AND pending IS NULL",
                                (topic,)).fetchone() is not None

    def rechecking(self):
        """只按本轮所接事件找中断过的尝试，其他轮次和新催办互不影响。"""
        self._check()
        return self._db.execute(
            "SELECT 1 FROM attempts a JOIN attempts p ON a.event_id=p.event_id "
            "JOIN rounds r ON r.id=p.round_id WHERE a.round_id=? "
            "AND r.state IN ('interrupted','stalled') LIMIT 1", (self.round_id,)
        ).fetchone() is not None

    def checkpoint(self, text):
        self._check()
        with self._db:
            self._db.execute("UPDATE rounds SET checkpoint=? WHERE id=?", (_note(text), self.round_id))

    def new_work(self):
        """本轮中途是否已到期或有其他新事件。保留新事件给下一轮。"""
        self._check()
        return bool(self._db.execute(
            "SELECT 1 FROM events e WHERE done_by IS NULL AND NOT EXISTS "
            "(SELECT 1 FROM attempts WHERE round_id=? AND event_id=e.id) "
            "UNION ALL SELECT 1 FROM waits WHERE pending IS NULL AND deadline<=? LIMIT 1",
            (self.round_id, self._clock()),
        ).fetchone())

    def run_ai(self, argv, **kwargs):
        self._check()
        return supervise(self.lock_fd, argv, **kwargs)

    def remote(self, target, key, send):
        """先记意图再调用 send(round_id, key)。已确认成功的同一动作直接复用。"""
        self._check()
        if target not in {"github", "chengxiang"}:
            raise ValueError("未知远端")
        _identifier(key)
        db = self._db
        prior = db.execute("SELECT state,proof FROM actions WHERE target=? AND key=? "
                           "AND state!='absent'", (target, key)).fetchone()
        if prior:
            return Receipt(*prior)
        if self.pending:
            raise RuntimeError("尚有未核对动作，只读")
        now = self._clock()
        with db:
            ident = db.execute("INSERT INTO actions(origin,target,key,created,updated) VALUES(?,?,?,?,?)",
                               (self.round_id, target, key, now, now)).lastrowid
        result = send(self.round_id, key)
        _receipt(db, ident, result, self._clock())
        return result


class Dispatcher:
    def __init__(self, state_dir, *, root=None, clock=time.time, publish=None, trusted_ids=()):
        self.state = Path(state_dir).resolve()
        self.root = Path(root or Path.cwd()).resolve()
        self.clock = clock
        self.publish = publish
        self.trusted_ids = frozenset(trusted_ids)
        if self.state == self.root or self.root in self.state.parents:
            raise ValueError("运行数据须在项目以外")
        self.state.mkdir(parents=True, mode=0o700, exist_ok=True)
        if self.state.stat().st_uid != os.getuid() or self.state.stat().st_mode & 0o077:
            raise PermissionError("派工状态目录须仅本机运行身份可用")

    @contextmanager
    def _connect(self):
        db = sqlite3.connect(self.state / "dispatch.sqlite3", isolation_level="IMMEDIATE")
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA synchronous=FULL")
            db.execute("PRAGMA fullfsync=ON")
            db.executescript(Path(__file__).with_name("state.sql").read_text())
            yield db
        finally:
            db.close()

    def enqueue(self, kind, key):
        """仅提交本机事件 ID。调用者持有写入权时也可入队。"""
        if kind not in {"handoff", "nudge", "resume", "interrupt", "risk", "review", "research"}:
            raise ValueError("未知或非任务事件")
        with self._connect() as db, db:
            return self._put(db, kind, key)

    def commit(self, actor_id, sha, *, evidence=None, criteria=None):
        """由可信适配器先只读身份、提交号，作者在白名单内才投递，不接收正文。"""
        if type(actor_id) is not int or actor_id <= 0 or actor_id not in self.trusted_ids:
            return False
        if not re.fullmatch("[0-9a-f]{40}", sha):
            raise ValueError("无有效提交号")
        with self._connect() as db, db:
            if evidence is None and criteria is None:
                return self._put(db, "commit", sha)
            if not all(isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v)
                       for v in (evidence, criteria)):
                raise ValueError("须同时提供证据和审查标准的内容摘要")
            # 已撤销的审查即使恢复到早先的证据，也必须重新取得结论。
            inputs = _digest((evidence + criteria).encode())
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute("SELECT inputs,revision FROM review_inputs WHERE sha=?", (sha,)).fetchone()
            if previous and previous["inputs"] == inputs:
                return False
            revision = previous["revision"] + 1 if previous else 1
            db.execute("INSERT OR REPLACE INTO review_inputs VALUES(?,?,?)", (sha, inputs, revision))
            return self._put(db, "commit", f"{sha}.{inputs}.{revision}")

    def _put(self, db, kind, key):
        return db.execute("INSERT INTO events(kind,key,created) VALUES(?,?,?) "
                          "ON CONFLICT(kind,key) DO NOTHING",
                          (kind, _identifier(key), self.clock())).rowcount == 1

    def _bootstrap(self, db):
        self._desktop_state = "无登记"
        log = self.state / "rounds.log"
        if not log.exists():
            return True
        # 只有完整的登记才能替代上一条。忽略断电留下的半行和尾部空行。
        for line in reversed(log.read_bytes().splitlines()):
            parts = line.decode("utf-8", errors="replace").split()
            if len(parts) < 3:
                continue
            registered, rid, status, *details = parts
            if status in {"done", "handoff-registered"} or (
                    status.startswith("waiting-") and "registered" in status.split("-")):
                self._desktop_state = {"done":"已结束","handoff-registered":"已登记交接"}.get(
                    status, "已登记等待")
                return True
            if status != "started" or not details:
                continue
            if len(details) > 2:
                raise ValueError("施工轮次登记字段无效")
            self._desktop_state = "中断，查最近断点"
            if db.execute("SELECT 1 FROM events WHERE kind='interrupt' AND key=?", (rid,)).fetchone():
                return True
            if _same_owner(int(details[0]), registered, *details[1:]):
                return False
            # 发现中断时即登记报告，和续做事件一并提交，不依赖模型可用。
            if self._put(db, "interrupt", rid):
                db.execute("INSERT INTO reports(id,category,body) VALUES(?,?,?)",
                           ("interrupt-" + rid, "异常", "施工轮次已中断，已登记续做，保留未办事项和未回执动作。"))
            return True
        return True

    def _snapshot(self):
        order = (self.root / "Dajiangjun.md").read_bytes()
        agents = (self.root / "AGENTS.md").read_bytes()
        if _digest(order) != _ORDER:
            raise ValueError("施工令原文与登记不符")
        text = order.decode()
        for section in ("硬约束", "异常处置与恢复"):
            start = text.index(f"## {section}\n")
            exact = text[start:text.index("\n## ", start)]
            if exact not in agents.decode() or agents.decode().count(f"## {section}\n") != 1:
                raise ValueError("项目共用指令不完整")
        board = (self.root / "明山看板.md").read_bytes()
        if not board.strip():
            raise ValueError("缺少本机进展与未完成验收")
        goal = text[text.index("## 目标\n"):text.index("## 硬约束\n")]
        snapshot = {"order": _ORDER, "agents": _digest(agents),
                    "goal": _digest(goal.encode()), "board": _digest(board)}
        for name in ("goal", "acceptance"):
            source = self.state / (name + ".md")
            if source.exists():
                snapshot[name] = _digest(source.read_bytes())
        return snapshot

    def _flush(self, db):
        queued = db.execute("SELECT id,category,body FROM reports WHERE sent=0 ORDER BY rowid").fetchall()
        for report, category, text in queued:
            publish = self.publish
            if publish is None:
                from ops.board import add as publish
            publish(category, text, report, root=self.root)
            with db:
                db.execute("UPDATE reports SET sent=1 WHERE id=?", (report,))

    def _wake(self, db, signals, now, *, deferred=()):
        for row in db.execute("SELECT * FROM waits WHERE pending IS NULL").fetchall():
            topic, due = row["topic"], row["deadline"]
            if topic in deferred:
                continue
            # 采集失效不能当作状态变化。到期无数据，保留到期事件待核对。
            observed = _signal(signals, topic)
            changed = topic in signals and observed != row["baseline"]
            if now < due and not (row["watch"] and changed):
                continue
            if not changed and topic in signals:
                repeat = row["period"]
                next_due = due + (math.floor((now - due) / repeat) + 1) * repeat
                db.execute("INSERT INTO reviews VALUES(?,?,?,'unchanged')", (topic, due, observed))
                db.execute("UPDATE waits SET deadline=? WHERE topic=?", (next_due, topic))
            else:
                event = db.execute("INSERT INTO events(kind,key,created) VALUES(?,?,?)",
                                   ("wake" if now < due else "due", topic + "." + uuid.uuid4().hex, now))
                db.execute("UPDATE waits SET pending=? WHERE topic=?", (event.lastrowid, topic))

    def _finish(self, db, ctx, outcome, signals):
        if not isinstance(outcome, Outcome):
            raise ValueError("无结构化结果，保留事件")
        _note(outcome.summary)
        if len(set(w.topic for w in outcome.waits)) != len(outcome.waits):
            raise ValueError("同题复查须合并")
        now = self.clock()
        with db:
            db.execute("UPDATE rounds SET state='done',summary=?,finished=? WHERE id=?",
                       (outcome.summary, now, ctx.round_id))
            if outcome.resume:
                new = self._put(db, "resume", outcome.resume)
                pending = db.execute("SELECT id FROM events WHERE kind='resume' AND key=? "
                                     "AND done_by IS NULL", (outcome.resume,)).fetchone()
                if not pending or pending[0] in {e.id for e in ctx.events}:
                    raise ValueError("后续步骤需要新的进度标识")
                if new and outcome.research_only:
                    db.execute("INSERT INTO research_continuations VALUES(?,?)", (pending[0], ctx.round_id))
                elif not new:  # 合并来源时保留同一编号，按普通待办优先处理。
                    db.execute("DELETE FROM research_continuations WHERE event=?", (pending[0],))
            for event in ctx.events:
                db.execute("DELETE FROM waits WHERE pending=?", (event.id,))
                db.execute("UPDATE events SET done_by=? WHERE id=?", (ctx.round_id, event.id))
            for w in outcome.waits:
                if not (math.isfinite(w.due) and w.due > now and math.isfinite(w.interval)
                        and w.interval > 0 and w.due + w.interval > w.due):
                    raise ValueError("需未来复查时点和有效间隔")
                # 本轮已处理的等待已随上面的事件删除。其余等待若在执行期间到期，
                # 仍需下一次轻量检查比对输入，不能被本轮的同名新等待提前核销。
                db.execute("INSERT INTO waits VALUES(?,?,?,?,?,NULL) ON CONFLICT(topic) "
                           "DO UPDATE SET deadline=excluded.deadline, period=excluded.period, "
                           "watch=excluded.watch, baseline=excluded.baseline "
                           "WHERE waits.pending IS NULL AND waits.deadline>?",
                           (_identifier(w.topic), w.due, w.interval, w.on_change,
                            _signal(signals, w.topic), now))
            handoff = any(e.kind == "handoff" for e in ctx.events)
            lead = "后台首次接管" if handoff else "后台轮次结束"
            db.execute("INSERT INTO reports(id,category,body) VALUES(?,?,?)",
                       ("round-" + ctx.round_id, "进度", f"{lead}，{outcome.summary}"))

    def _batch(self, db, events, signals, *, quota_wait=False):
        return () if quota_wait else events

    def tick(self, worker=None, *, signals=None, reconcile=None, desktop_merge=None):
        """一次轻量检查。worker 缺席时不替任何轮次核销任务。"""
        from .receipts import desktop_pending
        signals = dict(signals or {})
        with (self.state / "writer.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
            with self._connect() as db:
                with db:
                    if not self._bootstrap(db):
                        return "busy"
                    now = self.clock()
                    db.execute("INSERT INTO reports(id,category,body) "
                               "SELECT 'round-'||id,'异常','上一轮进程已中断，保留未办事项和未回执动作。' "
                               "FROM rounds WHERE state='running'")
                    db.execute("UPDATE rounds SET state='interrupted',finished=? WHERE state='running'",
                               (now,))
                    self._wake(db, signals, now)
                    unconfirmed = desktop_pending(db, self.state, remember=True)
                # 先提交已见账本前缀。只有持锁接手才可核对桌面登记，进度查询不读远端。
                if unconfirmed:
                    with db:
                        unconfirmed = desktop_pending(db, self.state, remember=True,
                                                      merge=desktop_merge, root=self.root)
                try:
                    for action in _pending(db):
                        if reconcile is not None:
                            _receipt(db, action.id, reconcile(action), self.clock(), readback=True)
                finally:
                    self._flush(db)
                if unconfirmed:
                    from ops.board import add
                    offset = db.execute("SELECT COALESCE(MAX(seen),0) FROM desktop_receipts").fetchone()[0]
                    add("异常", "施工轮次有远端动作或记录待核准，未重发。由大将军核对原动作终态。",
                        f"desktop-unconfirmed-{offset}", root=self.root)
                    return "blocked"
                if _pending(db):
                    return "blocked"
                quota_wait = False
                for topic, baseline in db.execute("SELECT topic,baseline FROM hold").fetchall():
                    # 军师停调只挡新的军师调用。原轮次核准恢复前仍让大将军处理独立事项。
                    if topic == "claude_quota":
                        if signals.get(topic) != baseline:
                            continue
                    elif topic not in signals or _signal(signals, topic) == baseline:
                        if topic != "quota":
                            return "blocked"
                        quota_wait = True
                        continue
                    with db:
                        db.execute("DELETE FROM hold WHERE topic=?", (topic,))
                events = tuple(Event(*r) for r in db.execute(
                    "SELECT id,kind,key FROM events WHERE done_by IS NULL ORDER BY (kind='risk') DESC,id"
                ))
                if not events:
                    return "blocked" if quota_wait else "idle"
                events = self._batch(db, events, signals, quota_wait=quota_wait)
                if not events:
                    return "blocked"
                if worker is None:
                    return "ready"
                snapshot = self._snapshot()
                snapshot["desktop"] = self._desktop_state
                prev = db.execute("SELECT * FROM rounds ORDER BY rowid DESC LIMIT 1").fetchone()
                rid = uuid.uuid4().hex
                ctx = Round(db, lock.fileno(), self.clock, rid, events, dict(prev) if prev else None, snapshot)
                with db:
                    db.execute("INSERT INTO rounds(id,owner,started,state,snapshot) "
                               "VALUES(?,?,?,'running',?)",
                               (rid, os.getpid(), self.clock(), json.dumps(snapshot, sort_keys=True)))
                    db.executemany("INSERT INTO attempts VALUES(?,?)", [(rid, e.id) for e in events])
                try:
                    result = worker(ctx)
                    self._finish(db, ctx, result, signals)
                except ResearchDeferred:
                    with db:
                        db.execute("UPDATE rounds SET state='blocked',finished=? WHERE id=?",
                                   (self.clock(), rid))
                        if db.execute("SELECT 1 FROM junshi_results WHERE round_id=?", (rid,)).fetchone():
                            report = "round-" + rid, "军师研究结果未核准，待核对本次调用，未重发。"
                        else:
                            report = "research-preflight-" + str(events[0].id), "军师研究预检未通过，尚未调用，保留待办。"
                        db.execute("INSERT OR IGNORE INTO reports(id,category,body) VALUES(?,'异常',?)",
                                   report)
                    self._flush(db)
                    return "blocked"
                except Unavailable as exc:
                    recheck = exc.reason == "interruption" and not ctx.rechecking()
                    reason = {"auth": "登录失效", "quota": _QUOTA,
                              "version": "版本待验证", "permission": "权限待核准",
                              "interruption": ("本机子进程中断，下轮重新核准后复核"
                                               if recheck else "本机子进程再次中断，待核验运行环境")}[exc.reason]
                    if exc.signal == "claude_quota":
                        reason = "军师额度受限，暂停调用军师，原研究结果待核"
                    with db:
                        if not recheck:
                            baseline = rid if exc.signal == "claude_quota" else _signal(signals, exc.signal)
                            db.execute("INSERT INTO hold VALUES(?,?)", (exc.signal, baseline))
                        db.execute("UPDATE rounds SET state=?,finished=?,summary=? WHERE id=?",
                                   ("interrupted" if recheck else "blocked", self.clock(), reason, rid))
                        db.execute("INSERT INTO reports(id,category,body) VALUES(?,?,?)",
                                   ("round-" + rid, "异常", f"后台轮次暂停，{reason}，已保留未办事项。"))
                    self._flush(db)
                    return "blocked"
                except Exception as exc:
                    with db:
                        stalled = isinstance(exc, Stalled)
                        text = "已确认本轮子进程卡死并退出。" if stalled else "后台轮次中断。"
                        db.execute("UPDATE rounds SET state=?,finished=? WHERE id=?",
                                   ("stalled" if stalled else "interrupted", self.clock(), rid))
                        db.execute("INSERT INTO reports(id,category,body) VALUES(?,?,?)",
                                   ("round-" + rid, "异常", text + "未办事项和未回执动作已保留。"))
                    self._flush(db)
                    raise
                finally:
                    ctx.lock_fd = None
                self._flush(db)
                return "done"
