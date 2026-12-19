"""隔离换版演练。只有模拟运行时接口，不启动服务，不解全停，不提供增险入口。"""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
import time

from ops.board import replace_file
from .book import Book, CoverageUnconfirmed, compare
from .snapshot import digest, snapshot


def _encode(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _hash(obj):
    return sha256(_encode(obj).encode()).hexdigest()


@dataclass(frozen=True)
class Manifest:
    commit: str
    image: str
    config: str
    stop_rule: str
    exit_rule: str
    data: str
    ci: str
    review: str
    model: str | None = None

    def __post_init__(self):
        if (not re.fullmatch("[0-9a-f]{40}", self.commit)
                or not re.fullmatch("sha256:[0-9a-f]{64}", self.image)
                or not all(re.fullmatch("[0-9a-f]{64}", s) for s in self.artifacts)):
            raise ValueError("清单须钉住提交、镜像和证据摘要")

    @property
    def artifacts(self):
        items = (self.config, self.stop_rule, self.exit_rule, self.data, self.ci, self.review)
        return items if self.model is None else items + (self.model,)

    @property
    def key(self):
        return _hash(asdict(self))

    @property
    def loaded(self):
        fields = ("commit", "image", "config", "stop_rule", "exit_rule", "model")
        return {k: getattr(self, k) for k in fields}


@dataclass(frozen=True)
class Observation:
    processes: tuple[str, ...]
    settled: bool  # 已排除在途的启停动作
    frozen: bool   # 只管理已有风险
    exits_ready: bool
    loaded: dict
    local: Book
    exchange: Book


class Hold(RuntimeError):
    """读回不明时保留阶段，不重复发出启停动作。"""


class Rehearsal:
    def __init__(self, private_dir, db_path, runtime, *, max_age, clock=time.time):
        if getattr(runtime, "isolated_simulation", False) is not True:
            raise ValueError("仅限隔离演练")
        self.root = Path(private_dir)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.root.stat().st_uid != os.getuid() or self.root.stat().st_mode & 0o077:
            raise PermissionError("换版状态须保存在私有目录")
        self.db = Path(db_path).resolve(strict=True)
        self.runtime = runtime
        self.max_age, self.clock = max_age, clock
        self.path = self.root / "releases.json"

    @contextmanager
    def _locked(self):
        with (self.root / "release.lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.state = json.loads(self.path.read_text()) if self.path.exists() else {
                "receipts": [], "failed": [], "intent": None,
            }
            yield

    def _save(self):
        replace_file(self.path, _encode(self.state))

    def archive(self, content):
        """本机私有证据按内容引用，独立留存审查、测试、模型、输入和配置。"""
        if not content:
            raise ValueError("缺少留存证据")
        key = sha256(content).hexdigest()
        dest = self.root / key
        try:
            with dest.open("xb") as fp:
                fp.write(content)
                fp.flush()
                os.fsync(fp.fileno())
        except FileExistsError:
            self._verify_blob(key)
        return key

    def _verify_blob(self, key):
        path = self.root / key
        if path.is_symlink() or not path.is_file() or digest(path) != key:
            raise Hold("证据缺失或与清单不符")

    def _observe(self):
        obs = self.runtime.read()
        if obs.settled is not True or obs.frozen is not True or len(obs.processes) > 1:
            raise Hold("启停未决、未确认冻结或运行实例不唯一")
        return obs

    def _verified(self, obs, manifest):
        if (len(obs.processes) != 1 or not obs.processes[0]
                or obs.exits_ready is not True or obs.loaded != manifest.loaded):
            raise ValueError("实际加载值或退出能力不符")
        return compare(obs.local, obs.exchange, self.clock(), self.max_age)

    def _current(self):
        if not self.state["receipts"]:
            return None
        receipt = self.state["receipts"][-1]
        current = Manifest(**receipt["manifest"])
        if receipt["key"] != current.key or receipt["loaded"] != current.loaded:
            raise Hold("上版回执不符")
        return current

    def audit(self, expected):
        """供周期性检查调用，逐项比对清单、回执和实际模拟进程。"""
        with self._locked():
            if self.state["intent"] or self._current() != expected:
                raise Hold("目标清单与当前回执不一致")
            for key in expected.artifacts:
                self._verify_blob(key)
            obs = self._observe()
            self._verified(obs, expected)
            if self.state["receipts"][-1]["instance"] != obs.processes[0]:
                raise Hold("实例已更换，须重新核验")
            return self.state["receipts"][-1]

    def _probe(self, *versions):
        """所有兼容性试载都在一次性副本上，旧版还要试读新版迁移后的副本。"""
        with TemporaryDirectory(dir=self.root) as folder:
            copy = Path(folder) / "copy.sqlite3"
            checksum = snapshot(self.db, copy)
            for version in versions:
                if version and self.runtime.load_copy(version, copy) != version.loaded:
                    raise Hold("库或配置兼容性未验证")
            return checksum

    def _receipt(self, version, obs, positions, outcome):
        if any(o.kind == "entry" for o in obs.exchange.orders):
            raise Hold("入场余单尚未终结，保留当前进程管理风险")
        intent = self.state["intent"]
        changed = intent["changed_rules"]
        before = intent["before"]
        # 同号持仓可以减仓，不可跨合约或换向。旧中断记录若缺身份，保留退出待核实。
        for trade in before.keys() & positions.keys():
            p = positions[trade]
            if intent.get("identity", {}).get(trade) != [p.symbol, p.side]:
                raise Hold("未证实同号持仓的合约与方向连续，保留当前进程管理风险")
        exclude = [t for t, stop in before.items() if changed
                   or (t in positions and positions[t].stop_price != stop)]
        proof = {
            "manifest": asdict(version), "key": version.key, "loaded": obs.loaded,
            "instance": obs.processes[0], "time": self.clock(), "mode": "isolated",
            "attempt": intent["target"], "outcome": outcome, "copies": intent["copies"],
            "exchange": _hash(asdict(obs.exchange)), "local": _hash(asdict(obs.local)),
            "exclude": sorted(exclude), "round": intent["round"],
        }
        self.state["receipts"].append(proof)
        self.state["intent"] = None
        self._save()
        return proof

    def _transition(self, phase):
        self.state["intent"]["phase"] = phase
        self._save()

    def _start(self, version, phase):
        # 进入本函数前必须已经读回零个进程。持久登记在动作之前。
        self._transition(phase)
        self.runtime.start_frozen(version)
        return self._observe()

    def _probe_rollback(self, old, obs):
        intent = self.state["intent"]
        try:
            proof = self._probe(old)
        except (Hold, ValueError):
            # 仅在确认启停已结清且当前没有实例时，允许从空状态接手修复。
            if not obs.processes:
                intent["failed_instances"] = []
                intent["failed_loaded"] = _hash(obs.loaded)
            self._transition("repair-needed")
            raise Hold("上一版不兼容，保留退出并向前修复") from None
        if intent["phase"] == "failed" or proof != intent["copies"][-1]:
            intent["copies"].append(proof)

    def _rollback(self, old, obs):
        intent = self.state["intent"]
        if intent["phase"] == "failed":
            if old is None:
                self._transition("repair-needed")
                raise Hold("无上一版，保留退出并向前修复")
            self._probe_rollback(old, obs)
            self._transition("stopping-failed")
            if obs.processes:
                self.runtime.stop(obs.processes[0])
                obs = self._observe()
        if intent["phase"] == "stopping-failed" and obs.processes:
            raise Hold("失败版本尚未退出")
        if not obs.processes:
            # 失败进程退出前可能仍有写入，首次回滚和重试都须重新试载当前库。
            self._probe_rollback(old, obs)
            if self._observe().processes:
                raise Hold("试载后实例已变化，须重新核对")
            obs = self._start(old, "rolling-back")
        positions = self._verified(obs, old)
        return self._receipt(old, obs, positions, "rolled-back")

    def recover(self, expected, *, round_id):
        """演练主机重启或还原后的重新接管，禁止直接沿用旧实例的回执。"""
        if not re.fullmatch("[A-Za-z0-9_.-]+", round_id):
            raise ValueError("缺少轮次标识")
        with self._locked():
            if self._current() != expected or expected.key in self.state["failed"]:
                raise Hold("恢复时只认上一份有效清单")
            for key in expected.artifacts:
                self._verify_blob(key)
            intent = self.state["intent"]
            if intent and (intent["phase"] != "restarting" or intent["target"] != expected.key):
                raise Hold("换版仍未完成")
            self.runtime.freeze()
            obs = self._observe()
            if not intent:
                positions = compare(obs.local, obs.exchange, self.clock(), self.max_age,
                                    exit_restart=not obs.processes)
                if obs.processes:
                    self._verified(obs, expected)
                    if self.state["receipts"][-1]["instance"] == obs.processes[0]:
                        return self.state["receipts"][-1]
                self.state["intent"] = {
                    "target": expected.key, "phase": "restarting", "round": round_id,
                    "copies": [self._probe(expected)], "changed_rules": False,
                    "before": {k: p.stop_price for k, p in positions.items()},
                    "identity": {k: [p.symbol, p.side] for k, p in positions.items()},
                }
                self._save()
            if not obs.processes:
                if intent:
                    compare(obs.local, obs.exchange, self.clock(), self.max_age, exit_restart=True)
                    intent["copies"].append(self._probe(expected))
                obs = self._start(expected, "restarting")
            try:
                positions = self._verified(obs, expected)
            except CoverageUnconfirmed as exc:
                raise Hold("先恢复冻结进程管理退出，待保护核准后再接管") from exc
            return self._receipt(expected, obs, positions, "recovered")

    def switch(self, target, *, round_id):
        """同一目标幂等；中断后先读进程，禁止盲重发。演练永不放行新增风险。"""
        if not re.fullmatch("[A-Za-z0-9_.-]+", round_id):
            raise ValueError("缺少轮次标识")
        with self._locked():
            old = self._current()
            intent = self.state["intent"]
            repair = bool(intent and intent["phase"] == "repair-needed")
            if intent and not repair and intent["target"] != target.key:
                raise Hold("先核实未回执换版")
            if (not intent or repair) and target.key in self.state["failed"]:
                raise Hold("拒绝再次使用失败版本")
            for version in (target, old):
                if version:
                    for key in version.artifacts:
                        self._verify_blob(key)
            self.runtime.freeze()
            obs = self._observe()
            if not intent or repair:
                if repair:
                    # 等待修复期间原实例可能已退出。只对仍在运行的实例核对身份和加载值。
                    if obs.processes and (list(obs.processes) != intent["failed_instances"]
                                          or _hash(obs.loaded) != intent["failed_loaded"]):
                        raise Hold("失败实例已变更，须先核对")
                    positions = compare(obs.local, obs.exchange, self.clock(), self.max_age,
                                        exit_restart=not obs.processes)
                elif old:
                    positions = self._verified(obs, old)
                    if old == target:
                        receipt = self.state["receipts"][-1]
                        if receipt["instance"] != obs.processes[0]:
                            raise Hold("未知重启，不能沿用原回执")
                        return receipt
                else:
                    positions = compare(obs.local, obs.exchange, self.clock(), self.max_age)
                    if obs.processes or positions or obs.exchange.orders:
                        raise Hold("非空状态缺少之前的回执")
                proof = self._probe(target) if repair else self._probe(old, target, old)
                if repair:
                    current = self._observe()
                    if current.processes != obs.processes or (
                            current.processes and _hash(current.loaded) != intent["failed_loaded"]):
                        raise Hold("试载期间实例已变更，须先核对")
                    positions = compare(current.local, current.exchange, self.clock(), self.max_age,
                                        exit_restart=not current.processes)
                intent = self.state["intent"] = {
                    "target": target.key, "phase": "stopping", "round": round_id,
                    "copies": [proof], "before": {k: p.stop_price for k, p in positions.items()},
                    "identity": {k: [p.symbol, p.side] for k, p in positions.items()},
                    "changed_rules": repair or bool(old and (old.stop_rule, old.exit_rule)
                                                    != (target.stop_rule, target.exit_rule)),
                }
                self._save()
                if obs.processes:
                    self.runtime.stop(obs.processes[0])
                    obs = self._observe()
            if intent["phase"] == "stopping":
                if obs.processes:
                    raise Hold("未证实旧进程已退出")
                obs = self._start(target, "starting")
            if intent["phase"] == "starting":
                try:
                    positions = self._verified(obs, target)
                except CoverageUnconfirmed as exc:
                    raise Hold("保护待核实，保留当前进程管理风险") from exc
                except ValueError:
                    intent["failed_instances"] = list(obs.processes)
                    intent["failed_loaded"] = _hash(obs.loaded)
                    self.state["failed"].append(target.key)
                    self._transition("failed")
                else:
                    return self._receipt(target, obs, positions, "loaded")
            if intent["phase"] not in {"failed", "stopping-failed", "rolling-back"}:
                raise Hold("换版阶段无法确认")
            return self._rollback(old, obs)
