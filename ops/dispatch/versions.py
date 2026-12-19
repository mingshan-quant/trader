"""独立的 CLI 版本切换入口。只切换清单，不更新软件、启动模型或触碰登录凭据。"""

from dataclasses import asdict, dataclass
import fcntl
from hashlib import file_digest
import json
import os
from pathlib import Path
import re
import time
from uuid import uuid4

from ops.board import replace_file

_ROLES = {"codex", "claude"}


def _sha(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def _dump(value):
    return json.dumps(value, sort_keys=True, allow_nan=False) + "\n"


@dataclass(frozen=True)
class Candidate:
    version: str
    path: str
    sha256: str


@dataclass(frozen=True)
class Proof:
    version: str
    sha256: str
    identity_sha256: str
    evidence_sha256: str
    subscription: bool
    no_api_key: bool
    overage_off: bool
    auto_update_off: bool
    unattended: bool
    access_checked: bool
    instructions_checked: bool

    def passed(self, candidate):
        return (self.version == candidate.version and self.sha256 == candidate.sha256
                and _sha(self.identity_sha256) and _sha(self.evidence_sha256)
                and all(v is True for v in (
                    self.subscription, self.no_api_key, self.overage_off, self.auto_update_off,
                    self.unattended, self.access_checked, self.instructions_checked,
                )))


class Registry:
    def __init__(self, state_dir):
        self.root = Path(state_dir).resolve(strict=True)
        if self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077:
            raise PermissionError("CLI 目录必须仅归运行身份使用")
        self.path = self.root / "cli-versions.json"
        self.journal = self.root / "cli-transition.json"

    def _manifest(self):
        if not self.path.is_file():
            return {}
        records = json.loads(self.path.read_text())
        if not isinstance(records, dict) or set(records) - _ROLES:
            raise ValueError("版本清单不符合约定")
        return records

    def _validate(self, role, candidate):
        if (role not in _ROLES or not isinstance(candidate, Candidate)
                or not re.fullmatch(r"\d+\.\d+\.\d+(?:[-+][A-Za-z0-9.-]+)?", candidate.version)
                or not _sha(candidate.sha256)):
            raise ValueError("CLI 身份、版本或文件摘要无效")
        rel = Path(candidate.path)
        path = self.root / rel
        if (rel.parts[:2] != ("tools", candidate.version)
                or rel.name != role or path.resolve(strict=True) != path or not path.is_file()
                or not os.access(path, os.X_OK) or path.stat().st_mode & 0o022):
            raise ValueError("CLI 路径或执行权限不符")
        with path.open("rb") as binary:
            stat = os.fstat(binary.fileno())
            actual = file_digest(binary, "sha256").hexdigest()
            if (candidate.sha256 != actual or not os.path.samestat(stat, path.stat())
                    or stat.st_ctime_ns != os.fstat(binary.fileno()).st_ctime_ns):
                raise ValueError("CLI 已偏离登记版本")
        return path

    def current(self, role):
        candidate = Candidate(**self._manifest()[role])
        self._validate(role, candidate)
        return candidate

    def resolve(self, role):
        return self.root / self.current(role).path

    def _finish(self, transition, status):
        transition.update(status=status, finished=time.time())
        history = self.root / "cli-history"
        history.mkdir(mode=0o700, exist_ok=True)
        replace_file(history / (transition["id"] + ".json"), _dump(transition))
        replace_file(self.journal, _dump(transition))
        return status

    def _recover(self, active, role, candidate):
        if not self.journal.exists():
            return None
        prior = json.loads(self.journal.read_text())
        if prior["status"] in {"updated", "rolled-back", "blocked"}:
            return None
        previous = prior["role"]
        if prior["status"] == "approved" and active.get(previous) == prior["candidate"]:
            self.current(previous)
            status = self._finish(prior, "updated")
        elif active.get(previous) != prior["old"]:
            raise ValueError("未完成的升级和已加载清单不一致")
        else:
            status = self._rollback(prior)
        if previous == role and prior["candidate"] == asdict(candidate):
            return status
        return "recovered"

    def _rollback(self, record):
        # 只有通过验收的候选才会切换指针，失败时旧指针应仍在原位。
        if record["old"] is None:
            return self._finish(record, "blocked")
        current = self.current(record["role"])
        if asdict(current) != record["old"]:
            raise ValueError("原可用版本不可证实")
        return self._finish(record, "rolled-back")

    def change(self, role, candidate, verify):
        """每次只试一个预先安装的版本。验证函数须持有同一写入权并等待子进程退出。"""
        with (self.root / "writer.lock").open("a+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return "busy"
            active = self._manifest()
            recovered = self._recover(active, role, candidate)
            if recovered:
                return recovered
            path = self._validate(role, candidate)
            if active.get(role) == asdict(candidate):
                return "unchanged"
            if role in active:
                self.current(role)
            record = dict(id=uuid4().hex, role=role, started=time.time(), old=active.get(role),
                          candidate=asdict(candidate), status="testing")
            replace_file(self.journal, _dump(record))
            try:
                proof = verify(role, path, candidate, lock.fileno())
                if not isinstance(proof, Proof) or not proof.passed(candidate):
                    return self._rollback(record)
                self._validate(role, candidate)
            except Exception:
                # 不保留模型返回文本、认证状态原文或异常正文。
                return self._rollback(record)
            if active != self._manifest():
                raise ValueError("试运行期间清单发生变化")
            record.update(status="approved", proof=asdict(proof))
            replace_file(self.journal, _dump(record))
            replace_file(self.path, _dump({**active, role: asdict(candidate)}))
            self.current(role)
            return self._finish(record, "updated")
