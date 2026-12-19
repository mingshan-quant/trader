"""只读核验未决动作。文件是比对材料，独立读回必须由已核准的目标适配器提供。"""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time

from ops.board import add
from . import Action, Receipt, _identifier
from .github_merge import intent, merge_key, read_merge


@dataclass(frozen=True)
class Readback:
    action_id: int
    round_id: str
    target: str
    key: str
    state: str
    proof: str
    terminal: bool  # absent 须证明原请求今后也不会生效，暂时查无记录不算。


# 仅允许受审代码绑定已核准身份的只读来源。不能从文件、环境或事件指定适配器。
# 适配器根据本机 Action 独立核对目标、原受理号和最终结果，不能采信投影文件。
_READERS = {"github": read_merge}
_TARGETS = {"github": "GitHub", "chengxiang": "东京交易主机"}


def _index(action):
    key = [action.id, action.round_id, action.target, action.key]
    return hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()


def _unique(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("回执字段重复")
    return dict(pairs)


def _private(info):
    return info.st_uid == os.getuid() and not info.st_mode & 0o077


def _online_round(db, rid):
    return re.fullmatch("[0-9a-f]{32}", rid) and db.execute(
        "SELECT 1 FROM attempts WHERE round_id=? LIMIT 1", (rid,)).fetchone()


def _online_merge(db, line):
    """只为未核销事件的原轮次定位固定快照，不接受日志指定路径或任意读回器。"""
    row = json.loads(line)
    rid, digest = row["round"], row.get("pre_sha256")
    if (row["target"] != "github" or not _online_round(db, rid)
            or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
            or not db.execute(
                "SELECT 1 FROM attempts a JOIN rounds r ON r.id=a.round_id "
                "JOIN events e ON a.event_id=e.id WHERE r.id=? AND e.done_by IS NULL "
                "AND r.state IN ('interrupted','stalled','blocked') LIMIT 1", (rid,)).fetchone()):
        return None
    return dict(path=f"online/{rid}/{digest}/pre-merge.json", sha256=digest)


def desktop_pending(db, state, *, remember=False, merge=None, root=None):
    """桌面动作先落意图，只有原轮次、目标、动作三者相符的明确终态才能核销。"""
    path = Path(state) / "receipts.jsonl"
    saved = None
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name='desktop_receipts'").fetchone():
        saved = db.execute("SELECT resolved,seen,digest FROM desktop_receipts WHERE slot=1").fetchone()
    resolved, seen, expected = saved or (0, 0, hashlib.sha256(b"").hexdigest())
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return int(seen != 0)
    except OSError:
        return 1
    try:
        with os.fdopen(fd, "rb") as file:
            meta = os.fstat(file.fileno())
            if not _private(meta) or not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1:
                return 1
            data = file.read()
            if (len(data) != meta.st_size or len(data) < seen
                    or os.fstat(file.fileno()).st_ctime_ns != meta.st_ctime_ns
                    or hashlib.sha256(data[:seen]).hexdigest() != expected):
                return 1
        complete = data.rfind(b"\n") + 1
        pending = {}
        for line in data[resolved:complete].splitlines():
            row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
            key = tuple(_identifier(row[k]) for k in ("round", "target", "action"))
            if row["state"] in ("verified", "verified-by-readback", "failed-verified", "rejected-403"):
                if key in pending and _online_round(db, key[0]):
                    if row["state"] == "verified":
                        proof = row.get("proof")
                        if not isinstance(proof, str) or not re.fullmatch("[0-9a-f]{64}", proof):
                            continue
                    if row["state"] == "verified-by-readback":
                        landed = row.get("landed")
                        if not isinstance(landed, str) or not db.execute(
                                "SELECT 1 FROM actions WHERE origin=? AND target=? AND key=? "
                                "AND state='applied' AND proof=?", (*key, landed)).fetchone():
                            continue
                pending.pop(key, None)
            elif row["state"] == "pending" and key in pending and _online_round(db, key[0]):
                continue
            else:
                pending[key] = line if row["state"] == "intent" and key not in pending else None
        if remember and root is not None and complete == len(data):
            for line in pending.values():
                if not line or data.count(line) != 1:
                    continue
                plan = _online_merge(db, line)
                if plan:
                    _desktop_merge(path, meta, line, plan, root, online=db)
                elif merge is not None and hashlib.sha256(line).hexdigest() == merge["intent_sha256"]:
                    _desktop_merge(path, meta, line, merge, root)
                else:
                    continue
                return desktop_pending(db, state, remember=True)
        if remember and complete > seen:
            db.execute("INSERT OR REPLACE INTO desktop_receipts VALUES(1,?,?,?)",
                       (resolved if pending else complete, complete,
                        hashlib.sha256(data[:complete]).hexdigest()))
        return len(pending) + int(complete != len(data))
    except (OSError, TypeError, KeyError, ValueError, RecursionError):
        return 1


def _desktop_merge(path, meta, line, plan, root, *, online=None):
    """只核对原写入者登记的动作。不能由当前 PR 或已完成回执补造发送意图。"""
    if (_READERS.get("github") is not read_merge
            or not re.fullmatch(r"(?:[a-zA-Z0-9_-]{1,64}/){1,3}pre-merge\.json", plan["path"])):
        raise ValueError("快照登记未核准")
    source = path.parent / plan["path"]
    raw = _read_local(source.parent, root, source.name)
    if hashlib.sha256(raw).hexdigest() != plan["sha256"]:
        raise ValueError("快照已改变")
    pre = json.loads(raw.decode(), object_pairs_hook=_unique)
    row = json.loads(line.decode(), object_pairs_hook=_unique)
    if (row["target"] != "github" or row["round"] != pre["round"] or row["action"] != pre["action"]
            or online is not None and row["action"] != pre["key"]
            or any(type(r["at"]) not in (int, float) for r in (row, pre))
            or not 0 < row["at"] <= pre["at"] <= time.time()):
        raise ValueError("快照与原意图不符")
    # 复用原读回接口。把完整编号无损映射为正整数，不生成后台动作或发送记录。
    action = Action(int.from_bytes(row["action"].encode("ascii"), "big"),
                    row["round"], row["target"], pre["key"], "")
    number, base, head = intent(action)
    if (merge_key(pre["observed"], number=number, base=base, head=head) != action.key
            or not re.fullmatch(head + r"\.[0-9a-f]{64}\.[0-9]+", pre["review"])):
        raise ValueError("受审提交与合并前登记不符")
    remote = read_merge(action, directory=path.parent/"readbacks", root=root, twice=True)
    if (not _matches(remote, action) or remote.state != "applied"
            or not re.fullmatch("[0-9a-f]{40}", remote.proof)
            or raw != _read_local(source.parent, root, source.name)):
        raise ValueError("未取得一致的合并结果")
    result = dict(round=action.round_id, target=action.target, action=row["action"], intent_at=row["at"],
                  state="verified-by-readback", at=time.time(), key=action.key, landed=remote.proof)
    record = (json.dumps(result, separators=(",", ":"))+"\n").encode()
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        current = os.fstat(fd)
        if (not os.path.samestat(current, meta) or current.st_ctime_ns != meta.st_ctime_ns
                or current.st_size != meta.st_size or not _private(current) or current.st_nlink != 1):
            raise ValueError("施工回执已变化")
        if online is not None:
            # 先保留同一逻辑键的已证结果，追加回执中断后 ctx.remote 仍可复用。
            with online:
                online.execute("INSERT INTO actions(origin,target,key,created,state,proof,updated) "
                               "VALUES(?,?,?,?,'applied',?,?) ON CONFLICT DO NOTHING",
                               (action.round_id, action.target, action.key, row["at"], remote.proof, time.time()))
                if not online.execute("SELECT 1 FROM actions WHERE origin=? AND target=? AND key=? "
                                      "AND state='applied' AND proof=?",
                                      (action.round_id, action.target, action.key, remote.proof)).fetchone():
                    raise ValueError("原动作与核对结果不符")
        if os.write(fd, record) != len(record):
            raise ValueError("施工回执写入不完整")
        os.fsync(fd)
    finally:
        os.close(fd)


def _read_local(directory, root, name, *, optional=False):
    directory = Path(directory).absolute()
    if optional and not directory.exists():
        if (directory.resolve() != directory or directory.is_relative_to(Path(root).resolve())
                or not _private(directory.parent.stat())):
            raise ValueError("回执目录未核准")
        directory.mkdir(mode=0o700)
    if directory.resolve(strict=True) != directory or directory.is_relative_to(Path(root).resolve()):
        raise ValueError("回执目录须独立且不可重定向")
    flags = os.O_RDONLY | os.O_NOFOLLOW
    folder = os.open(directory, flags | os.O_DIRECTORY)
    try:
        if not _private(os.fstat(folder)):
            raise ValueError("回执目录不私有")
        try:
            fd = os.open(name, flags | os.O_NONBLOCK, dir_fd=folder)
        except FileNotFoundError:
            if optional:
                return None
            raise
        try:
            info = os.fstat(fd)
            if (not _private(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                    or not 0 < info.st_size <= 4096):
                raise ValueError("回执不可用")
            raw = os.read(fd, 4097)
            if len(raw) != info.st_size or os.fstat(fd).st_ctime_ns != info.st_ctime_ns:
                raise ValueError("回执读取中变化")
        finally:
            os.close(fd)
    finally:
        os.close(folder)
    return raw


def _projection(directory, root, name, *, optional=False):
    raw = _read_local(directory, root, name, optional=optional)
    if raw is None:
        return None
    return Readback(**json.loads(raw.decode("utf-8"), object_pairs_hook=_unique))


def _matches(item, action):
    return (type(item) is Readback and type(item.action_id) is int
            and item.action_id == action.id and item.round_id == action.round_id
            and item.target == action.target and item.key == action.key
            and item.state in ("applied", "absent") and item.terminal is True
            and bool(_identifier(item.proof)))


def reconcile(action: Action, *, directory, root) -> Receipt:
    """仅供 Dispatcher.tick 的 reconcile 使用。未核准时保留原受理号，不发动作。"""
    name = _index(action)
    title = _TARGETS.get(action.target, "远端")
    try:
        reader = _READERS.get(action.target)
        if reader is read_merge:
            intent(action)
        local = _projection(directory, root, name + ".json", optional=reader is read_merge)
        if local is not None and not _matches(local, action):
            raise ValueError("本地回执不符")
        if reader is not None and action.target in _TARGETS:
            remote = (reader(action, directory=directory, root=root, twice=local is None)
                      if reader is read_merge else reader(action))
            if _matches(remote, action) and (local is None or remote == local):
                return Receipt(remote.state, remote.proof)
    except (OSError, TypeError, ValueError, RuntimeError):
        # 不转述源内容或错误详情。超时、文件缺失、无可信来源等一律保留未决状态。
        pass
    add("异常", f"{title}有一项未核准的远端动作。待大将军独立读回终态，期间不重发。",
        "remote-pending-" + name, root=root)
    return Receipt("pending", action.proof or "unconfirmed")
