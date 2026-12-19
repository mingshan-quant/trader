"""隔离演练使用的本地追加日志与独立副本接口。远端受保护的最新回执由调用者提供。"""
from contextlib import contextmanager
import fcntl
from hashlib import sha256
import hmac
import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID, uuid4

from .nav import number, stamp
from .orders import symbol_ok


_STOP = {
    "halt": {"单位净值回撤达到触发线，已全停", "留存显示全停已锁定"},
    "continuity": {
        "运行中持久状态发生外部变化，停止新增风险", "撤平记录无法核准，停止新增风险",
        "持久状态连续性未证实，停止新增风险", "划转流水或划转前权益无法核准，停止新增风险",
    },
}


def _encode(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      allow_nan=False, separators=(",", ":")).encode()


def _read_event(path):
    info = path.lstat()
    if (info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1 or info.st_size > 4096 or info.st_mode & 0o022):
        raise ValueError("留存文件不符")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        data = f.read(4097)
        final = os.fstat(f.fileno())
        if (not os.path.samestat(info, final) or info.st_ctime_ns != final.st_ctime_ns
                or len(data) != info.st_size):
            raise ValueError("读取时变化")
    return json.loads(data)


def _sync(directory):
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic(path, data):
    scratch = path.with_name("." + uuid4().hex)
    with scratch.open("xb") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(scratch, path)
    _sync(path.parent)


def _read(path):
    data = path.read_bytes()
    if not data.endswith(b"\n"):
        raise ValueError("缺尾")
    tip = ""
    latest = None
    for line in data.splitlines():
        record = json.loads(line)
        if not isinstance(record, dict):
            raise ValueError("不是记录")
        digest = record.pop("digest")
        if digest != sha256(_encode(record)).hexdigest() or record["prev"] != tip:
            raise ValueError("连续性核验失败")
        state = record["state"]
        if type(state["nav"]["locked"]) is not bool:
            raise ValueError("全停状态无效")
        if latest is not None and latest["nav"]["locked"] and not state["nav"]["locked"]:
            raise ValueError("锁倒退")
        tip, latest = digest, state
    if latest is None:
        raise ValueError("无起点")
    return data, tip, latest


@contextmanager
def exclusive(directory):
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / ".writer").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield directory


class RiskStore:
    """必须在 exclusive(local) 保护下使用。副本路径仅用于模拟第二台机器。"""

    def __init__(self, directory):
        self.root = Path(directory)
        self.path = self.root / "journal.ndjson"
        self.tip = ""
        self._written = None
        self.halted = (self.root / "halt").exists()
        self.unknown = (self.root / "continuity").exists()
        self.exit_max_age = 0
        self.exit_readback_at = 0
        self.pending_since = 0
        self._pending_readable = True
        self._scope = None
        self._unwritten = {}
        self.events = self.root / "events"
        self.events.mkdir(mode=0o700, exist_ok=True)

    def bind(self, scope):
        """由调用方独立留存每账户、每次合法起算的随机值。事件、日志均不保存原值。"""
        if scope is None:
            self._scope = None
            return None
        if not isinstance(scope, str) or not re.fullmatch("[0-9a-f]{32}", scope):
            raise ValueError("登记不符")
        self._scope = bytes.fromhex(scope)
        return sha256(b"risk-scope-v1:" + self._scope).hexdigest()

    def _notice_id(self, body):
        # 保持现行收件格式。认证标识与旧版本机随机 UUID4 分开。
        tag = hmac.digest(self._scope, b"risk-event-v1:" + _encode(body), "sha256").hex()
        return tag[:12] + "8" + tag[13:32]

    def _recover_notices(self, folder, *, local):
        """只继承停止条件。既不采用外来余额，也不从没有告警推断未锁。"""
        try:
            folder = Path(folder).absolute()
            info = folder.lstat()
            if (info.st_uid != os.getuid() or info.st_mode & 0o022
                    or not stat.S_ISDIR(info.st_mode)):
                raise ValueError("来源目录不符")
            for path in folder.iterdir():
                if path.suffix != ".json":
                    continue
                try:
                    body = _read_event(path)
                    if not isinstance(body, dict):
                        raise ValueError
                    uid = body.pop("id")
                    kind = body["kind"]
                    if uid != path.stem or not re.fullmatch("[0-9a-f]{32}", uid):
                        raise ValueError
                    if kind in ("first_fill", "unresolved"):
                        continue
                    if (set(body) != {"kind", "ts", "reason", "symbol", "side", "quantity"}
                            or body["reason"] not in _STOP[kind] or not stamp(body["ts"])
                            or not body["symbol"] == body["side"] == body["quantity"] == ""):
                        raise ValueError
                    if self._scope is None:
                        if not local or UUID(hex=uid).version != 4:
                            raise ValueError
                    elif not hmac.compare_digest(uid, self._notice_id(body)):
                        raise ValueError
                    if kind == "halt":
                        self.halted = True
                        self.exit_readback_at = max(self.exit_readback_at, body["ts"])
                    else:
                        self.unknown = True
                    marker = self.root / kind
                    if not marker.exists() and marker not in self._unwritten:
                        self._retain(marker, _encode(dict(body, id=uid)))
                except (OSError, ValueError, TypeError, KeyError, RecursionError):
                    self.unknown = True
        except (OSError, ValueError, TypeError, RuntimeError):
            self.unknown = True

    def _retain(self, target, data):
        """待办和告警另行补写。它们未落盘时禁止增险，仍用完整账本判断全停。"""
        try:
            _atomic(target, data)
        except OSError:
            self._unwritten[target] = data
        else:
            self._unwritten.pop(target, None)

    @property
    def deferred(self):
        return bool(self._unwritten)

    def intact(self, now):
        if self.unknown:
            return False
        if self.tip:
            try:
                if self._written == self._fingerprint():
                    return True
            except OSError:
                pass
            self.event("continuity", now, "运行中持久状态发生外部变化，停止新增风险")
            return False
        return True

    def _fingerprint(self):
        stat = self.path.stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    def mark_first(self, now, max_age):
        marker = self.root / "origin"
        if marker.exists():
            raise ValueError("禁止重复起算")
        # 退出读回时限独立留存，仅用于核准减险任务。
        origin = {"started": now, "max_age": max_age}
        _atomic(marker, _encode(dict(origin, digest=sha256(_encode(origin)).hexdigest())))

    def _exit_limits(self, local, remote):
        """只恢复读回边界，不从单份副本恢复净值或开放新增风险。"""
        ages = []
        try:
            origin = json.loads((self.root / "origin").read_bytes())
            if isinstance(origin, dict):
                digest = origin.pop("digest", None)
                if digest == sha256(_encode(origin)).hexdigest() and stamp(origin.get("max_age")):
                    ages.append(origin["max_age"])
        except (OSError, ValueError, TypeError):
            pass
        for copy in (local, remote):
            if not copy:
                continue
            state = copy[2]
            policy = state.get("policy")
            if isinstance(policy, dict) and stamp(policy.get("max_age")):
                ages.append(policy["max_age"])
            for key in ("readback_at", "halt_at"):
                if stamp(state.get(key)):
                    self.exit_readback_at = max(self.exit_readback_at, state[key])
        self.exit_max_age = min(ages, default=0)
        if self.halted:
            try:
                marker = json.loads((self.root / "halt").read_bytes())
                if isinstance(marker, dict) and stamp(marker.get("ts")):
                    self.exit_readback_at = max(self.exit_readback_at, marker["ts"])
            except (OSError, TypeError, ValueError):
                pass

    def pending(self, now):
        """撤平待办与份额分开保存，净值记录损坏时仍可追踪。"""
        for target, data in tuple(self._unwritten.items()):
            self._retain(target, data)
        path = self.root / "pending"
        self._pending_readable = True
        if path not in self._unwritten and not path.exists():
            return {}
        try:
            pending = json.loads(self._unwritten.get(path) or path.read_bytes())
            if not isinstance(pending, dict):
                raise ValueError()
            for pair, row in pending.items():
                if (not symbol_ok(pair) or not isinstance(row, dict)
                        or not stamp(row["since"])
                        or not stamp(row.get("readback_at", 0))
                        or type(row["forced"]) is not bool or row["side"] not in ("long", "short", "")
                        or any(qty != "" and number(qty) < 0
                               for qty in (row["quantity"], row.get("remainder", "")))):
                    raise ValueError()
            self.pending_since = max((row["since"] for row in pending.values()), default=0)
            for row in pending.values():
                self.exit_readback_at = max(self.exit_readback_at, row.get("readback_at", 0))
            return pending
        except (OSError, TypeError, ValueError, KeyError):
            self._pending_readable = False
            self.event("continuity", now, "撤平记录无法核准，停止新增风险")
            return {}

    def retry_pending(self):
        """交回本地写入权前，补写仍在内存的撤平待办。"""
        path = self.root / "pending"
        if path in self._unwritten:
            self._retain(path, self._unwritten[path])

    def save_pending(self, pending):
        if not self._pending_readable:
            return  # 部分可见的读回不能覆盖未能核验的原记录。
        self._retain(self.root / "pending", _encode(pending))
        self.pending_since = max((row["since"] for row in pending.values()), default=0)

    def event(self, kind, now, reason, *, symbol="", side="", quantity="", once=""):
        if kind not in {"halt", "continuity", "unresolved", "first_fill"}:
            raise ValueError("未登记的事件")
        if kind in ("halt", "continuity"):
            marker = self.root / kind
            if kind == "halt":
                self.halted = True
            else:
                self.unknown = True
            if marker in self._unwritten or marker.exists():
                try:
                    payload = self._unwritten.get(marker) or marker.read_bytes()
                    uid = json.loads(payload)["id"]
                    if not isinstance(uid, str) or UUID(hex=uid).hex != uid:
                        raise ValueError()
                except (ValueError, TypeError, KeyError, OSError):
                    pass
                else:
                    if not (self.events / f"{uid}.json").exists():
                        self._retain(self.events / f"{uid}.json", payload)
                    return
        body = dict(ts=now, kind=kind, symbol=symbol, side=side, quantity=quantity, reason=reason)
        if kind in _STOP and self._scope is not None:
            uid = self._notice_id(body)
        else:
            uid = sha256(_encode([kind, once])).hexdigest()[:32] if once else uuid4().hex
        payload = _encode(dict(id=uid, **body))
        if kind in ("halt", "continuity"):
            self._retain(marker, payload)
        target = self.events / f"{uid}.json"
        if not target.exists():
            if kind == "first_fill":
                _atomic(target, payload)
            else:
                self._retain(target, payload)

    def append(self, state, now):
        if not self.intact(now) or self.halted and not state["nav"]["locked"]:
            raise ValueError("留存状态不允许写入")
        record = dict(prev=self.tip, ts=now, state=state)
        digest = sha256(_encode(record)).hexdigest()
        record["digest"] = digest
        try:
            with self.path.open("r+b" if self.tip else "xb") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.seek(0, os.SEEK_END)
                stream.write(_encode(record) + b"\n")
                stream.flush()
                os.fsync(stream.fileno())
            _sync(self.root)
            self._written = self._fingerprint()
        except OSError:
            self.unknown = True
            raise
        self.tip = digest

    def replicate(self, peer):
        """只扩展已知前缀，不覆盖冲突副本。实际启用前还需独立的异机存储和最新写入证明。"""
        data, tip, _ = _read(self.path)
        if self.unknown or self.deferred or tip != self.tip:
            raise ValueError("本机状态不可信")
        if Path(peer).resolve() == self.root.resolve():
            raise ValueError("副本必须独立")
        with exclusive(peer) as target:
            archive = target / self.path.name
            if archive.exists() and not data.startswith(_read(archive)[0]):
                raise ValueError("异机记录分叉")
            _atomic(archive, data)
        return tip

    def recover(self, peer, trusted_tip, now, *, scope=None, retained=None):
        tag = self.bind(scope)
        local = remote = None
        try:
            local = _read(self.path)
        except (OSError, KeyError, ValueError, TypeError):
            pass
        try:
            if Path(peer).resolve() != self.root.resolve():
                remote = _read(Path(peer) / self.path.name)
        except (OSError, KeyError, ValueError, TypeError):
            pass
        self.pending(now)
        self._recover_notices(self.events, local=True)
        if retained is not None:
            self._recover_notices(retained, local=False)
        if local and local[2].get("scope_tag") != tag:
            self.unknown = True
        if remote and remote[2].get("scope_tag") != tag:
            self.unknown = True
            remote = None
        self._exit_limits(local, remote)
        if self.halted or any(copy and copy[2]["nav"]["locked"] for copy in (local, remote)):
            self.event("halt", now, "留存显示全停已锁定")
        if (self.unknown or not local or not remote or local[1] != remote[1]
                or local[2].get("unproven_tail")
                or self.halted and not local[2]["nav"]["locked"]
                or local[1] != trusted_tip):
            self.event("continuity", now, "持久状态连续性未证实，停止新增风险")
            return None
        self.tip = local[1]
        self._written = self._fingerprint()
        return local[2]
