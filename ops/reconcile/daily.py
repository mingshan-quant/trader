"""私有回流文件只读导入。本机只追加脱敏投影，不修改、查询或连接源账户。"""
from collections import defaultdict
from dataclasses import asdict, dataclass, fields
from fractions import Fraction
import json
from pathlib import Path
import sqlite3

from ops.risk.nav import Nav, Transfer, check_transfer_order, number, ref, stamp
from ops.risk.orders import symbol_ok


@dataclass(frozen=True)
class Fill:
    account: str
    symbol: str
    trade_id: str
    order_id: str
    candidate: str
    side: str
    quantity: str
    price: str
    realized: str          # 成交归属的实际毛实现损益，成交价已含滑点
    fee: str               # 正数为费用支出，负数为返还
    asset: str
    at: int
    decision_at: int
    prediction_id: str     # 纯规则传空串

    def key(self):
        return self.account, self.symbol, self.trade_id


@dataclass(frozen=True)
class Cash:
    account: str
    kind: str
    txid: str
    amount: str           # 收入为正，支出为负
    asset: str
    at: int
    symbol: str           # 划转为空
    trade_id: str         # 仅逐笔成交损益和手续费
    candidate: str        # 资金费按当时持仓归属，其余来源由成交确定

    def key(self):
        return self.account, self.kind, self.txid


@dataclass(frozen=True)
class Prediction:
    account: str
    symbol: str
    prediction_id: str
    candidate: str
    model: str
    trained_until: int
    available_at: int
    decision_at: int
    expires_at: int
    score: str
    do_predict: int
    origin: str            # 只有 forward 可作实盘前向证据

    def key(self):
        return self.account, self.symbol, self.prediction_id

    def valid_for(self, fill):
        return (self.candidate == fill.candidate and self.origin == "forward"
                and self.do_predict == 1 and self.decision_at == fill.decision_at
                and self.trained_until <= self.available_at <= self.decision_at < self.expires_at)


@dataclass(frozen=True)
class Snapshot:
    account: str
    equity: str            # 已含未实现损益的同一时间交易所权益
    unrealized: str        # 仅用变动量核准日损益，不能再加回上述权益
    nav: Nav
    complete: bool         # 上游已核对流水分页、时点一致和区间完整性


@dataclass(frozen=True)
class Report:
    realized_net: Fraction
    equity_net: Fraction
    candidate_realized: dict
    nav_return: Fraction | None
    drawdown: Fraction | None
    issues: tuple[str, ...]

    @property
    def blocks_promotion(self):
        """无差异只代表完成这项检查，不能单独触发晋级。"""
        return bool(self.issues)


_TYPES = {t.__name__: t for t in (Fill, Cash, Prediction)}


def _merge_fields(pairs):
    """在构造映射前核对同名字段。按 JSON 类型比较，包括嵌套的布尔值和整数。"""
    row = {}
    for name, value in pairs:
        if name in row and json.dumps(row[name], sort_keys=True) != json.dumps(value, sort_keys=True):
            raise ValueError("回流同名字段值不一致")
        row[name] = value
    return row


def _validate(row):
    if type(row) not in _TYPES.values():
        raise ValueError("未登记的回流记录")
    for f in fields(row):
        value = getattr(row, f.name)
        if ((f.type is int and (type(value) is not int or (f.name != "do_predict" and value < 0)))
                or (f.type is str and not isinstance(value, str))):
            raise ValueError("回流字段类型不符")
    if not all(ref(field) for field in row.key()):
        raise ValueError("去重键不完整")
    if isinstance(row, Cash):
        number(row.amount)
        return
    if not symbol_ok(row.symbol) or not ref(row.candidate):
        raise ValueError("缺少合约或候选归属")
    if isinstance(row, Fill):
        if (not ref(row.order_id) or row.side not in {"buy", "sell"}
                or min(number(row.quantity), number(row.price)) <= 0 or row.decision_at > row.at):
            raise ValueError("成交要素不完整")
        number(row.fee)
        number(row.realized)
    else:
        if not ref(row.model):
            raise ValueError("缺少模型定义")
        number(row.score)


def _check_nav(start, end, transfers, issues):
    """核对整个区间的流水顺序、净值及每笔份额变化。"""
    a, b = start.nav, end.nav
    if not (start.complete is True and end.complete is True
            and a.at < b.at and ref(a.evidence) and ref(b.evidence)):
        issues.add("快照或流水区间未核准")
    shares = Fraction(a.shares)
    for point in (start, end):
        current = point.nav
        if (Fraction(current.shares) <= 0 or Fraction(current.peak) < Fraction(current.value)
                or Fraction(current.shares) * Fraction(current.value) != number(point.equity)):
            issues.add("单位净值与账户权益不符")
    if a.locked or b.locked:
        issues.add("全停期间不晋级")
    if Fraction(a.peak) > Fraction(b.peak) or list(b.ledger[:len(a.ledger)]) != list(a.ledger):
        issues.add("净值或划转历史不连续")
    check_transfer_order(Transfer(**entry["flow"]) for entry in b.ledger)
    last_ts = a.at
    for index, entry in enumerate(b.ledger[len(a.ledger):], len(a.ledger) + 1):
        flow = entry["flow"]
        amount = number(flow["amount"])
        proof = Fraction(entry["equity_before"])
        observed = number(flow["observation"])
        if flow["source"] == "after":
            if not ref(flow["unchanged_proof"]) or flow["observed_at"] < flow["at"]:
                issues.add("划转还原凭证缺失")
            observed -= amount
        elif flow["source"] != "before" or flow["observed_at"] > flow["at"]:
            issues.add("划转凭证时点不符")
        if (proof <= 0 or not ref(flow["evidence"]) or flow["seq"] != index
                or observed != proof or amount == 0
                or flow["at"] < last_ts or flow["at"] > b.at
                or Fraction(entry["shares_before"]) != shares
                or transfers.pop(flow["txid"], None) != (flow["at"], amount)):
            issues.add("划转前权益、顺序或原流水不符")
            return
        shares += shares * amount / proof
        if shares <= 0 or Fraction(entry["shares_after"]) != shares:
            issues.add("划转后的份额不符")
        last_ts = flow["at"]
    if shares != Fraction(b.shares) or transfers:
        issues.add("份额或划转总账不符")


class Archive:
    """私有目录须与代码目录分离。重复内容不重算，冲突留痕并持续阻止晋级。"""

    def __init__(self, directory):
        path = Path(directory)
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
        db = path / "archive.sqlite3"
        db.touch(mode=0o600, exist_ok=True)
        self.db = sqlite3.connect(db)
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS records (
                account TEXT, kind TEXT, identity TEXT, payload TEXT NOT NULL,
                PRIMARY KEY(account,kind,identity));
            CREATE TABLE IF NOT EXISTS conflicts (
                account TEXT, kind TEXT, identity TEXT, payload TEXT NOT NULL,
                PRIMARY KEY(account,kind,identity,payload));
        """)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.db.close()

    def add(self, row):
        with self.db:
            return self._insert(row)

    def _insert(self, row):
        _validate(row)
        key = row.account, type(row).__name__, json.dumps(row.key())
        payload = json.dumps(asdict(row), sort_keys=True)
        written = self.db.execute(
            "INSERT OR IGNORE INTO records VALUES(?,?,?,?)", (*key, payload))
        if written.rowcount:
            return "added"
        previous = self.db.execute(
            "SELECT payload FROM records WHERE account=? AND kind=? AND identity=?", key
        ).fetchone()[0]
        if payload == previous:
            return "duplicate"
        self.db.execute("INSERT OR IGNORE INTO conflicts VALUES(?,?,?,?)", (*key, payload))
        return "conflict"

    def receive(self, file):
        """输入为每行一个 {type, data} 的 JSON 文件。禁止额外字段和任意对象反序列化。"""
        if Path(file).is_symlink() or not Path(file).is_file():
            raise ValueError("只接受本地常规文件")
        counts = defaultdict(int)
        with self.db, Path(file).open(encoding="utf-8") as lines:
            for line in lines:
                item = json.loads(line, object_pairs_hook=_merge_fields)
                if (not isinstance(item, dict) or set(item) != {"type", "data"}
                        or item["type"] not in _TYPES or not isinstance(item["data"], dict)):
                    raise ValueError("回流文件格式不符")
                cls = _TYPES[item["type"]]
                if set(item["data"]) != {f.name for f in fields(cls)}:
                    raise ValueError("缺少必要字段或存在未登记字段")
                counts[self._insert(cls(**item["data"]))] += 1
        return dict(counts)

    def daily(self, start: Snapshot, end: Snapshot) -> Report:
        """时间区间为左开右闭，资金和成交均以同一账户的同一计价资产核对。"""
        if start.account != end.account or not ref(start.account):
            raise ValueError("快照账户不一致")
        issues, predictions, transfers = set(), {}, {}
        flows, required, by_candidate = defaultdict(Fraction), {}, defaultdict(Fraction)
        trades = []
        external = Fraction()
        # 同一查询读明细和冲突，避免两次读之间恰好提交一批更正。
        rows = self.db.execute("""
            SELECT kind, payload FROM records WHERE account=?1
            UNION ALL
            SELECT NULL, NULL WHERE EXISTS (SELECT 1 FROM conflicts WHERE account=?1)
        """, (start.account,))
        for kind, raw in rows:
            if kind is None:
                issues.add("同一去重键内容冲突")
                continue
            row = _TYPES[kind](**json.loads(raw))
            if isinstance(row, Prediction):
                predictions[row.key()] = row
                continue
            if not start.nav.at < row.at <= end.nav.at:
                continue
            if row.asset != "USDT":
                issues.add("计价资产未核准")
                continue
            if isinstance(row, Fill):
                trades.append(row)
                continue
            amount = number(row.amount)
            if row.kind == "TRANSFER":
                transfers[row.txid] = row.at, amount
                external += amount
            elif row.kind == "FUNDING_FEE":
                if not symbol_ok(row.symbol) or not ref(row.candidate):
                    issues.add("资金费缺少持仓归属")
                by_candidate[row.candidate] += amount
            elif row.kind in {"COMMISSION", "REALIZED_PNL"}:
                flows[row.symbol, row.trade_id, row.kind] += amount
            else:
                issues.add("存在未登记的资金流水类型")
        for trade in trades:
            if trade.prediction_id:
                key = trade.account, trade.symbol, trade.prediction_id
                if key not in predictions or not predictions[key].valid_for(trade):
                    issues.add("成交缺乏有效的当时预测")
            gross = number(trade.realized)
            fee = number(trade.fee)
            by_candidate[trade.candidate] += gross - fee
            required[trade.symbol, trade.trade_id, "REALIZED_PNL"] = gross
            required[trade.symbol, trade.trade_id, "COMMISSION"] = -fee
        if any(flows.get(k, 0) != required.get(k, 0) for k in flows.keys() | required.keys()):
            issues.add("逐笔成交与损益或手续费流水不符")
        realized = sum(by_candidate.values(), Fraction())
        equity_net = number(end.equity) - number(start.equity) - external
        if realized + number(end.unrealized) - number(start.unrealized) != equity_net:
            issues.add("账户权益变动与净损益不符")
        try:
            _check_nav(start, end, transfers, issues)
            nav_return = Fraction(end.nav.value) / Fraction(start.nav.value) - 1
            drawdown = 1 - Fraction(end.nav.value) / Fraction(end.nav.peak)
        except (ValueError, TypeError, KeyError, ZeroDivisionError):
            issues.add("净值凭证缺失或损坏")
            nav_return = drawdown = None
        return Report(realized, equity_net, dict(by_candidate), nav_return,
                      drawdown, tuple(sorted(issues)))
