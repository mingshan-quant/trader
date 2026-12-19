"""以交易所同一时点已含浮盈亏的权益计算单位净值。时间单位为 Unix 秒。"""
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction


class Unproven(ValueError):
    """历史无法核准，必须按持久状态不连续处理。"""


class UnprovenTail(Unproven):
    """权益时点前的流水已核准，仅此后的凭证不成立。"""

    def __init__(self, nav):
        super().__init__("采样后的划转无法核准")
        self.nav = nav


class Unavailable(ValueError):
    """只能暂缓使用，不能据此改变份额、峰值或锁。"""


def number(value: str) -> Fraction:
    """外部数字只收有限十进制文本，内部用分数避免临界回撤及向上取整的误差。"""
    if type(value) is not str:
        raise ValueError("需十进制文本")
    try:
        d = Decimal(value)
    except InvalidOperation as exc:
        raise ValueError("不是数值") from exc
    if not d.is_finite():
        raise ValueError("非有限数")
    return Fraction(d)


def stamp(value: int) -> bool:
    return type(value) is int and value >= 0


def ref(value: str) -> bool:
    return type(value) is str and bool(value.strip())


@dataclass(frozen=True)
class Policy:
    max_age: int
    max_pre_error: str

    def __post_init__(self):
        if not stamp(self.max_age) or number(self.max_pre_error) < 0:
            raise ValueError("无效的登记界限")


@dataclass(frozen=True)
class Transfer:
    seq: int              # 从首次起算后的 1 开始，按完整交易所流水的实际顺序编号
    txid: str
    at: int
    amount: str           # 正数划入，负数划出
    observation: str
    observed_at: int
    evidence: str         # 交易所凭证索引，指向仅本地可见的原始证据
    error_bound: str
    source: str           # before 或 after
    unchanged_proof: str = ""  # after 必须有期间无其他权益变动的凭证

    def identity(self):
        return {"seq": self.seq, "txid": self.txid, "at": self.at, "amount": self.amount}

    def awaiting_proof(self) -> bool:
        """仅采样之后的流水可用此占位。无观测时以流水时刻占位，不将其用作权益依据。"""
        return (self.source in ("before", "after") and self.observed_at == self.at
                and self.observation == self.evidence == self.unchanged_proof == ""
                and number(self.error_bound) == 0 and number(self.amount) != 0)

    def previous_equity(self, policy: Policy) -> Fraction:
        delta, measured = number(self.amount), number(self.observation)
        error = number(self.error_bound)
        if not stamp(self.observed_at) or not ref(self.evidence) or not delta:
            raise Unproven("划转依据缺失")
        if self.source == "before" and self.observed_at <= self.at:
            if not 0 <= error <= number(policy.max_pre_error):
                raise Unproven("划转前误差超出登记范围")
            before = measured
        elif (self.source == "after" and self.observed_at >= self.at
              and ref(self.unchanged_proof) and error == 0):
            before = measured - delta
        else:
            raise Unproven("无法证明划转前权益")
        if before <= 0 or before + delta <= 0:
            raise Unproven("划转后无法保有正份额")
        return before


def check_transfer_order(transfers, *, as_of=None):
    """全量核对流水顺序，凭证核对至指定权益时点。同秒顺序由读回层核准。"""
    prior = None
    seen = set()
    end = 0
    for index, flow in enumerate(transfers, 1):
        if (not isinstance(flow, Transfer) or not stamp(flow.seq) or flow.seq != index
                or not ref(flow.txid) or flow.txid in seen or not stamp(flow.at)
                or prior and flow.at < prior.at):
            raise Unproven("流水顺序或编号不可信")
        if (prior and (as_of is None or prior.at <= as_of)
                and prior.observed_at > flow.at):
            raise Unproven("划转凭证时序不符")
        if as_of is None or flow.at <= as_of:
            if (not ref(flow.amount) or not stamp(flow.observed_at)
                    or prior and flow.observed_at < prior.at):
                raise Unproven("划转凭证时序不符")
            end = index
        seen.add(flow.txid)
        prior = flow
    return end


@dataclass(frozen=True)
class Sample:
    equity: str
    at: int
    evidence: str
    through: int         # 已完整核对到的交易所时间，不能为空
    transfers: tuple[Transfer, ...]
    confirmed: bool      # 权益及流水由读回层核验，已排除同秒先后不明

    @classmethod
    def from_balance(cls, balance, *, at, evidence, through, transfers, confirmed):
        """只接受单资产模式同一快照。钱包与浮盈亏仅供对账，净值只用原始权益。"""
        try:
            total = balance["totalMarginBalance"]
            valid = (confirmed is True and balance["multiAssetsMargin"] is False
                     and number(total) == number(balance["totalWalletBalance"])
                     + number(balance["totalUnrealizedProfit"]))
        except (ValueError, KeyError, TypeError):
            total, valid = "", False
        return cls(total if valid else "", at, evidence, through, transfers, valid)

    def check(self, now: int, policy: Policy) -> Fraction:
        if (self.confirmed is not True or not ref(self.evidence)
                or not stamp(self.at) or not stamp(now)
                or not stamp(self.through) or not self.at <= self.through <= now
                or not 0 <= now - self.at <= policy.max_age
                or type(self.transfers) is not tuple):
            raise Unavailable("权益或流水未完成核验")
        try:
            return number(self.equity)
        except ValueError as exc:
            raise Unavailable("权益无效") from exc


@dataclass(frozen=True)
class Nav:
    shares: str
    value: str
    peak: str
    locked: bool
    at: int
    evidence: str
    ledger: tuple[dict, ...]

    @classmethod
    def first(cls, sample: Sample, now: int, policy: Policy):
        equity = sample.check(now, policy)
        if sample.transfers or equity <= 0:
            raise Unavailable("首次起算时权益或流水不合格")
        return cls(str(equity), "1", "1", False, sample.at, sample.evidence, ())

    def update(self, sample: Sample, now: int, policy: Policy, *, pending=()):
        equity = sample.check(now, policy)
        if sample.at < self.at:
            raise Unavailable("过时的权益快照")
        old = len(self.ledger)
        if len(sample.transfers) < old:
            raise Unproven("历史流水缺失")
        # 划分依据仅为流水的发生时刻。无法确定属于哪一段时不能认定采样有效。
        end = check_transfer_order(sample.transfers, as_of=sample.at)
        booked, later = sample.transfers[:end], sample.transfers[end:]
        if len(booked) < old:
            raise Unproven("已入账流水时序不符")
        due = [row for row in pending if row["at"] <= sample.at]
        if ([f.identity() for f in booked[old:old + len(due)]] != due
                or len(due) < len(pending) and end > old + len(due)):
            raise Unproven("已知划转与新流水不符")
        records = list(self.ledger)
        shares = Fraction(self.shares)
        peak, locked = Fraction(self.peak), self.locked
        previous = self.at
        for i, flow in enumerate(booked, 1):
            if i <= old:
                if asdict(flow) != records[i - 1]["flow"]:
                    raise Unproven("流水与已留存记录不符")
                continue
            if flow.at <= self.at or flow.at > sample.at or flow.observed_at > now:
                raise Unproven("划转时序无法还原")
            if flow.observed_at > sample.through:
                raise Unavailable("凭证尚未被流水覆盖")
            try:
                before = flow.previous_equity(policy)
            except ValueError as exc:
                raise Unproven("划转证明未通过") from exc
            prior = shares
            shares += number(flow.amount) * prior / before
            # 只把在时限内直接读到的权益列入采样，不使用误差上界内还原的估值触发。
            if (previous <= flow.observed_at and now - flow.observed_at <= policy.max_age):
                observed = number(flow.observation) / (prior if flow.source == "before" else shares)
                peak = max(peak, observed)
                locked |= 5 * observed <= 4 * peak
            records.append(dict(flow=asdict(flow), equity_before=str(before),
                                shares_before=str(prior), shares_after=str(shares)))
            previous = flow.at

        nav = equity / shares
        if sample.at == self.at and nav != Fraction(self.value):
            raise Unavailable("同一快照的权益不一致")
        peak = max(peak, nav)
        result = Nav(str(shares), str(nav), str(peak), locked or 5 * nav <= 4 * peak,
                     sample.at, sample.evidence, tuple(records))
        try:
            if later:
                check_transfer_order(sample.transfers)
                for flow in later:
                    if flow.at > sample.through or flow.observed_at > now:
                        raise Unproven("后续划转时序不符")
                    if not flow.awaiting_proof():
                        flow.previous_equity(policy)
            covered = [row for row in pending if row["at"] <= sample.through]
            if ([f.identity() for f in sample.transfers[old:old + len(covered)]] != covered
                    or len(covered) < len(pending) and len(sample.transfers) > old + len(covered)):
                raise Unproven("已知划转与新流水不符")
        except ValueError as exc:
            raise UnprovenTail(result) from exc
        return result
