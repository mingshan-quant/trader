"""只读核验未决动作。文件是比对材料，独立读回必须由已核准的目标适配器提供。"""

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat

from ops.board import add
from . import Action, Receipt, _identifier
from .github_merge import intent, read_merge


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


def desktop_pending(db, state, *, remember=False):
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
        pending = set()
        for line in data[resolved:complete].splitlines():
            row = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
            key = tuple(_identifier(row[k]) for k in ("round", "target", "action"))
            if row["state"] in ("verified", "verified-by-readback", "failed-verified", "rejected-403"):
                pending.discard(key)
            else:
                pending.add(key)
        if remember and complete > seen:
            db.execute("INSERT OR REPLACE INTO desktop_receipts VALUES(1,?,?,?)",
                       (resolved if pending else complete, complete,
                        hashlib.sha256(data[:complete]).hexdigest()))
        return len(pending) + int(complete != len(data))
    except (OSError, TypeError, KeyError, ValueError, RecursionError):
        return 1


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
