"""只核验本机结构化证据并生成含 SHA 的 PR 合并参数。无联网、写检查或合并操作。"""
from dataclasses import dataclass
import hashlib
import json
import re


REPO = "mingshan-quant/trader"
REPO_ID = 1500510868
ACTIONS = 15368
CI = "ci"
REVIEW = "junshi-shencha"
WORKFLOW = ".github/workflows/ci.yml"
CHECKOUT_STEP = "Check out proposed head"
TEST_STEP = "Run all tests"


def _positive(value):
    return type(value) is int and value > 0


def _matches(value, expected):
    return _positive(value) and value == expected


def _commit(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{40}", value) is not None


def _digest(value):
    return type(value) is str and re.fullmatch("[0-9a-f]{64}", value) is not None


@dataclass(frozen=True)
class App:
    app_id: int
    installation_id: int
    bot_id: int

    def valid(self):
        return all(_positive(v) for v in vars(self).values())


@dataclass(frozen=True)
class Registry:
    owner_id: int
    dajiangjun: App
    junshi: App

    def __post_init__(self):
        a, b = self.dajiangjun, self.junshi
        if (not _positive(self.owner_id) or not a.valid() or not b.valid()
                or len({a.app_id, b.app_id, ACTIONS}) != 3
                or a.installation_id == b.installation_id
                or len({a.bot_id, b.bot_id, self.owner_id}) != 3):
            raise ValueError("身份登记不完整或冲突")

    def accepts(self, actor_id):
        return _positive(actor_id) and actor_id in (
            self.owner_id, self.dajiangjun.bot_id, self.junshi.bot_id)


@dataclass(frozen=True)
class Basis:
    commit: str
    evidence: str
    standard: str
    revision: int

    @classmethod
    def digest(cls, commit, evidence: bytes, standard: bytes, *, revision: int):
        if not _commit(commit) or not evidence or not standard or not _positive(revision):
            raise ValueError("审查依据缺失")
        return cls(commit, hashlib.sha256(evidence).hexdigest(),
                   hashlib.sha256(standard).hexdigest(), revision)

    def valid(self):
        return (_commit(self.commit) and _digest(self.evidence) and _digest(self.standard)
                and _positive(self.revision))

    @property
    def event_key(self):
        """使用 Dispatcher.commit 已登记的摘要与递增版本，不自行另开计数器。"""
        inputs = hashlib.sha256((self.evidence + self.standard).encode()).hexdigest()
        return f"{self.commit}.{inputs}.{self.revision}"

    def current(self, registrations):
        """传入已核准的派工库只读连接。每次都读取现行登记，不复用旧事务。"""
        if not self.valid() or registrations.in_transaction:
            return False
        row = registrations.execute(
            "SELECT inputs,revision FROM review_inputs WHERE sha=?", (self.commit,)
        ).fetchone()
        return bool(row and _positive(row[1]) and self.event_key == f"{self.commit}.{row[0]}.{row[1]}")


@dataclass(frozen=True)
class Review:
    app: App
    basis: Basis
    checkout: str
    check_id: int
    invocation_ok: bool
    report: str


def _unique_fields(pairs):
    if len(dict(pairs)) != len(pairs):
        raise ValueError("报告字段重复")
    return dict(pairs)


def ci_receipt(line: str, *, run_id: int, run_attempt: int, check_run_id: int):
    """仅解析由本次作业提取的一行机器摘要。作业归属不由摘要自行声明。"""
    if (type(line) is not str or len(line.splitlines()) != 1
            or not all(map(_positive, (run_id, run_attempt, check_run_id)))):
        raise ValueError("测试摘要来源或行数不符")
    result = json.loads(line, object_pairs_hook=_unique_fields)
    if (type(result) is not dict or set(result) != {"sha", "tests", "failures", "errors", "skipped"}
            or not _commit(result["sha"]) or not _positive(result["tests"])
            or not all(type(result[k]) is int and 0 <= result[k] <= result["tests"]
                       for k in ("failures", "errors", "skipped"))):
        raise ValueError("测试摘要字段无效")
    return dict(result, run_id=run_id, run_attempt=run_attempt, check_run_id=check_run_id)


def review_state(registry: Registry, current: Basis, review: Review | None) -> str:
    """stale 要求原审查方撤回旧结论。pending 和 stale 都不得当作否决。"""
    if (type(review) is not Review or type(review.app) is not App or not review.app.valid()
            or review.app != registry.junshi or type(review.basis) is not Basis
            or not review.basis.valid() or type(current) is not Basis or not current.valid()):
        return "pending"
    if current != review.basis:
        return "stale"
    if (review.invocation_ok is not True or review.checkout != current.commit
            or not _positive(review.check_id) or type(review.report) is not str):
        return "pending"
    try:
        value = json.loads(review.report, object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        return "pending"
    if (type(value) is not dict or set(value) != {"commit", "passed"}
            or value["commit"] != review.checkout or type(value["passed"]) is not bool):
        return "pending"
    return "success" if value["passed"] else "failure"


@dataclass(frozen=True)
class Verdict:
    reason: str
    review: str = "pending"
    proof: tuple = ()

    @property
    def eligible(self):
        return self.reason == "已核验" and bool(self.proof)


@dataclass(frozen=True)
class Readback:
    """受信调用层采集的响应编号及同一时钟下的采集区间。分页请求须完整留存。"""
    started_ns: int
    finished_ns: int
    requests: tuple[tuple[str, str], ...]

    def valid(self):
        required = {"pr", "main", "rules", "comparison", "checks", "run", "job", "result"}
        return (_positive(self.started_ns) and _positive(self.finished_ns)
                and self.started_ns <= self.finished_ns and type(self.requests) is tuple
                and all(type(item) is tuple and len(item) == 2 and item[0] in required
                        and type(item[1]) is str and re.fullmatch("[a-zA-Z0-9:_-]+", item[1])
                        for item in self.requests)
                and {name for name, _ in self.requests} == required)

    def follows(self, previous):
        return (self.valid() and self.started_ns >= previous.finished_ns
                and {key for _, key in self.requests}.isdisjoint(key for _, key in previous.requests))


@dataclass(frozen=True)
class MergeDraft:
    number: int
    sha: str
    review_event: str
    reads: tuple[Readback, Readback]
    writer_rerun: bool

    @property
    def body(self):
        return {"sha": self.sha}


def _success(item):
    return item["status"] == "completed" and item["conclusion"] == "success"


def _is_app(item, expected):
    return type(item) is App and item.valid() and item == expected


def _rules(rules, registry):
    expected = {CI: ACTIONS, REVIEW: registry.junshi.app_id}
    return (rules["branch"] == "main" and rules["active"] is True
            and rules["pull_request"] is True and rules["strict"] is True
            and rules["deny_force_push"] is True and rules["deny_delete"] is True
            and rules["bypass_actors"] == [] and rules["sources"] == expected
            and all(map(_positive, rules["sources"].values())))


def _checks(data, registry, head):
    """仅接收完整的当前检查集合。任何同名歧义、错来源或旧结论均拒绝。"""
    if data["checks_complete"] is not True:
        return None
    found = {}
    expected = {CI: ACTIONS, REVIEW: registry.junshi.app_id}
    for check in data["checks"]:
        name = check["name"]
        if name not in expected:
            continue
        if (name in found or not _positive(check["id"]) or check["head_sha"] != head
                or not _positive(check["app"]["id"]) or check["app"]["id"] != expected[name]
                or not _success(check)):
            return None
        found[name] = check
    if found.keys() != expected.keys() or found[CI]["id"] == found[REVIEW]["id"]:
        return None
    return found


def _ci(data, check, head, number, registry):
    run, job, result = data["run"], data["job"], data["result"]
    if (not _success(run) or not _success(job) or run["path"] != WORKFLOW
            or run["event"] != "pull_request" or not _matches(run["repository_id"], REPO_ID)
            or not _matches(run["pr_number"], number) or not registry.accepts(run["actor_id"])
            or run["head_sha"] != head or job["head_sha"] != head or job["name"] != CI
            or not _positive(run["id"]) or not _positive(run["run_attempt"])
            or not _positive(run["check_suite_id"])
            or not _matches(check["check_suite"]["id"], run["check_suite_id"])
            or not _matches(job["check_run_id"], check["id"])
            or not _matches(job["run_id"], run["id"])
            or not _matches(job["run_attempt"], run["run_attempt"])
            or run["run_attempt"] > 1 and not registry.accepts(run["triggering_actor_id"])):
        return False
    steps = job["steps"]
    if type(steps) is not list or not all(_success(s) for s in steps):
        return False
    important = [s["name"] for s in steps if s["name"] in (CHECKOUT_STEP, TEST_STEP)]
    if important != [CHECKOUT_STEP, TEST_STEP]:
        return False
    if set(result) != {"sha", "run_id", "run_attempt", "check_run_id",
                       "tests", "failures", "errors", "skipped"}:
        return False
    return (result["sha"] == head and _matches(result["run_id"], run["id"])
            and _matches(result["run_attempt"], run["run_attempt"])
            and _matches(result["check_run_id"], check["id"]) and _positive(result["tests"])
            and all(type(result[k]) is int and result[k] == 0
                    for k in ("failures", "errors", "skipped")))


def evaluate(registry: Registry, data: dict) -> Verdict:
    """输入由调用层投影为机器元数据。该函数不获取或处理 GitHub 正文。"""
    state = "pending"
    try:
        pr = data["pr"]
        if not registry.accepts(pr["author_id"]):
            return Verdict("身份不在登记范围")
        if (data["repository"] != REPO or not _matches(data["repository_id"], REPO_ID)
                or not _matches(pr["base_repository_id"], REPO_ID)
                or not _matches(pr["head_repository_id"], REPO_ID)
                or not _is_app(data["writer"], registry.dajiangjun)):
            return Verdict("仓库或合并身份不符")
        head, main = pr["head"], data["main"]
        if (not _positive(pr["number"]) or pr["state"] != "open" or pr["draft"] is not False
                or pr["base"] != "main" or not _commit(head) or not _commit(main) or head == main
                or pr["mergeable"] is not True):
            return Verdict("并非可合并的 main 拉取请求")
        if not _rules(data["rules"], registry):
            return Verdict("规则集不符")
        # compare 的两端须是本次独立读回的 main 和 PR head。
        comparison = data["comparison"]
        if (comparison["base"] != main or comparison["head"] != head
                or comparison["merge_base"] != main):
            return Verdict("分支未包含最新 main")
        basis, review = data["basis"], data.get("review")
        if type(basis) is not Basis or basis.commit != head:
            return Verdict("当前审查依据未绑定 head", "stale")
        state = review_state(registry, basis, review)
        if state != "success":
            return Verdict("审查无有效通过结论", state)
        checks = _checks(data, registry, head)
        if not checks or checks[REVIEW]["id"] != review.check_id:
            return Verdict("检查来源、提交或结果不符", state)
        if not _ci(data, checks[CI], head, pr["number"], registry):
            return Verdict("测试执行证据无效", state)
        return Verdict("已核验", state, (pr["number"], head, main, basis, review,
                                        checks[CI]["id"], data["run"]["id"],
                                        data["run"]["run_attempt"], data["result"]["tests"],
                                        data["run"]["actor_id"], data["run"].get("triggering_actor_id")))
    except (KeyError, TypeError, AttributeError, ValueError):
        return Verdict("缺少完整的结构化读回", state)


def prepare(registry: Registry, snapshot: dict, read_again, *, registrations=None) -> MergeDraft | None:
    """两次读回都满足条件且依据相同才生成参数。调用失败或在途变化均不生成。"""
    first = evaluate(registry, snapshot)
    if not first.eligible or registrations is None:
        return None
    try:
        earlier = snapshot["readback"]
        basis = snapshot["basis"]
        if type(earlier) is not Readback or not earlier.valid() or not basis.current(registrations):
            return None
        fresh = read_again()
        if fresh is snapshot:
            return None
        later = fresh["readback"]
        if type(later) is not Readback or not later.follows(earlier):
            return None
        if evaluate(registry, fresh) != first or not basis.current(registrations):
            return None
        run = fresh["run"]
        writer_rerun = (run["run_attempt"] > 1
                        and _matches(run["triggering_actor_id"], registry.dajiangjun.bot_id))
    except Exception:
        return None
    number, head = first.proof[:2]
    return MergeDraft(number, head, basis.event_key, (earlier, later), writer_rerun)
