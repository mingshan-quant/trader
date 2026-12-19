"""本机隔离归因。只读回流记录，不发请求。指纹须由独立读回端提供，不能证明其身份。"""
from dataclasses import asdict, dataclass
from fractions import Fraction
from hashlib import sha256
import json
import sqlite3

from .daily import Archive, Cash, Fill, Prediction
from ops.risk.nav import number, ref, stamp
from ops.risk.orders import symbol_ok


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return sha256(_encode(value).encode()).hexdigest()


def _row_id(row):
    return _encode([type(row).__name__, row.key()])


@dataclass(frozen=True)
class Plan:
    account: str
    experiment: str
    registered_at: int
    mode: str            # paired 只执行规则，split 按预登记种子分派
    seed: str
    rule: str
    simple: str
    model: str
    model_version: str

    def owner(self, symbol, at):
        if self.mode == "paired":
            return self.rule
        # 不接受预测、判定、方向、成本或事后收益作为分配依据。
        key = _digest([self.account, self.experiment, self.seed, symbol, at])
        return (self.rule, self.simple, self.model)[int(key, 16) % 3]


@dataclass(frozen=True)
class Signal:
    symbol: str
    at: int
    side: str
    simple: bool
    model: bool | None
    prediction_id: str
    blocked: str = ""
    occupant: str = ""     # 在占用的持仓或平台限制读回凭证


@dataclass(frozen=True)
class ZeroFill:
    """独立读回的终态。at 为终结时点，evidence 指向原始读回凭证。"""
    account: str
    symbol: str
    order_id: str
    candidate: str
    status: str
    filled: str
    at: int
    evidence: str


@dataclass(frozen=True)
class Receipt:
    at: int
    origin: str
    complete: bool
    orders: tuple[str, ...]  # 独立读回全部相关委托，含已终结的
    fingerprint: str
    zero_fills: tuple[ZeroFill, ...] = ()


def fingerprint(key, at, orders, records, zero_fills=()):
    """归属、查验时点、委托终态、逐笔成交和资金流水的内容指纹。"""
    rows = sorted(_encode([type(row).__name__, asdict(row)]) for row in (*records, *zero_fills))
    return _digest([key, at, sorted(orders), rows])


@dataclass(frozen=True)
class Result:
    action: str
    net: Fraction | None
    avoided_simple: Fraction | None
    avoided_model: Fraction | None
    model_minus_simple: Fraction | None
    veto_confirmed: bool
    # 固定基线成交集的避损无法识别容量互不占用的完整执行路径差异。
    portfolio_increment: None = None


class Attribution:
    def __init__(self, archive: Archive, plan: Plan):
        if (plan.mode not in ("paired", "split") or not stamp(plan.registered_at)
                or len({plan.rule, plan.simple, plan.model}) != 3
                or not all(ref(v) for k, v in asdict(plan).items() if k != "registered_at")):
            raise ValueError("归因计划不完整")
        self.plan, self.archive, self.db = plan, archive, archive.db
        self.scope = _encode([plan.account, plan.experiment])
        self.db.executescript("""
           CREATE TABLE IF NOT EXISTS allocation_plan(scope TEXT PRIMARY KEY, body TEXT NOT NULL);
           CREATE TABLE IF NOT EXISTS signal_stream(
             scope TEXT,symbol TEXT,at INTEGER,active TEXT,PRIMARY KEY(scope,symbol));
           CREATE TABLE IF NOT EXISTS signal_clear(
             scope TEXT,symbol TEXT,at INTEGER,prior TEXT,PRIMARY KEY(scope,symbol));
           CREATE TABLE IF NOT EXISTS opportunity(
             id TEXT PRIMARY KEY,scope TEXT,body TEXT NOT NULL,receipt TEXT);
           CREATE TABLE IF NOT EXISTS attributed_record(
             row_id TEXT PRIMARY KEY, opportunity TEXT NOT NULL);
        """)
        raw = _encode(asdict(plan))
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO allocation_plan VALUES(?,?)",(self.scope, raw))
            if self.db.execute("SELECT body FROM allocation_plan WHERE scope=?",
                               (self.scope,)).fetchone()[0] != raw:
                raise ValueError("不能改变已登记的分派")

    def _rows(self):
        account = (self.plan.account,)
        if self.db.execute("SELECT 1 FROM conflicts WHERE account=? LIMIT 1", account).fetchone():
            raise ValueError("回流存在未解决冲突")
        for kind, payload in self.db.execute("SELECT kind,payload FROM records WHERE account=?", account):
            yield {"Fill": Fill, "Cash": Cash, "Prediction": Prediction}[kind](**json.loads(payload))

    def _advance(self, symbol, at, active):
        self.db.execute("INSERT OR REPLACE INTO signal_stream VALUES(?,?,?,?)",
                        (self.scope, symbol, at, active))

    def _last(self, symbol):
        return self.db.execute("SELECT at,active FROM signal_stream WHERE scope=? AND symbol=?",
                               (self.scope, symbol)).fetchone()

    def clear(self, symbol, at):
        """仅在原始信号消失的已收盘时点调用，过滤器否决不结束行情。"""
        if not symbol_ok(symbol) or not stamp(at):
            raise ValueError("重置时点错误")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            last = self._last(symbol)
            if last and last[0] >= at:
                return
            if last and last[1]:
                self.db.execute("INSERT OR REPLACE INTO signal_clear VALUES(?,?,?,?)",
                                (self.scope, symbol, at, last[1]))
            self._advance(symbol, at, "")

    def mark(self, signal: Signal, sealed_at: int):
        p, s = self.plan, signal
        if (not symbol_ok(s.symbol) or s.side not in ("long", "short")
                or not stamp(s.at) or not stamp(sealed_at) or not p.registered_at < s.at <= sealed_at
                or type(s.simple) is not bool or (s.model is not None and type(s.model) is not bool)
                or s.blocked not in ("", "slot", "margin", "position", "platform")
                or bool(s.blocked) != ref(s.occupant)):
            raise ValueError("信号或占用凭证不完整")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            last = self._last(s.symbol)
            if last:
                if s.at < last[0]:
                    raise ValueError("拒绝倒填机会")
                if last[1]:
                    if self.read(last[1])["signal"]["side"] == s.side:
                        self._advance(s.symbol, s.at, last[1])
                        return last[1]
                    if s.at == last[0]:
                        raise ValueError("同一时点方向冲突")
                elif s.at == last[0]:
                    # 同一根线上先结束原方向再反转，须有此时点的原方向记录。
                    cleared = self.db.execute(
                        "SELECT prior FROM signal_clear WHERE scope=? AND symbol=? AND at=?",
                        (self.scope, s.symbol, s.at)).fetchone()
                    if not cleared or self.read(cleared[0])["signal"]["side"] == s.side:
                        raise ValueError("拒绝倒填机会")
            owner = p.owner(s.symbol, s.at)
            prediction = None
            for row in self._rows():
                if row.symbol != s.symbol:
                    continue
                # 资金流水或平仓成交可能先到。以决策时点为界，同一时刻也无法证明先后。
                if isinstance(row, (Fill, Cash)) and row.at >= s.at:
                    raise ValueError("已有该合约的成交或资金流水，不能倒填判定")
                if isinstance(row, Prediction) and row.prediction_id == s.prediction_id:
                    prediction = row
            if s.model is not None and not (
                    prediction and prediction.candidate == p.model and prediction.model == p.model_version
                    and prediction.origin == "forward" and prediction.do_predict == 1
                    and prediction.trained_until <= prediction.available_at <= s.at < prediction.expires_at
                    and prediction.decision_at == s.at):
                raise ValueError("模型缺少有效前向预测")
            allowed = {p.rule: True, p.simple: s.simple, p.model: s.model}[owner]
            action = "blocked" if s.blocked else (
                "unavailable" if allowed is None else "execute" if allowed else "veto")
            body = dict(plan=asdict(p), signal=asdict(s), owner=owner, sealed_at=sealed_at,
                        prediction=asdict(prediction) if prediction else None, action=action)
            key = _digest(body)
            self.db.execute("INSERT INTO opportunity VALUES(?,?,?,NULL)", (key, self.scope, _encode(body)))
            self._advance(s.symbol, s.at, key)
            return key

    def read(self, key):
        record = self.db.execute("SELECT body FROM opportunity WHERE id=? AND scope=?",
                                 (key, self.scope)).fetchone()
        if not record:
            raise ValueError("机会未登记")
        body = json.loads(record[0])
        if _digest(body) != key or body["plan"] != asdict(self.plan):
            raise ValueError("事前判定已改变")
        return body

    def _prior_exit(self, fill: Fill):
        """只认本计划中已经结清的旧机会逐笔归属，不按时间或委托号推断。"""
        record = self.db.execute("""
            SELECT o.id, o.receipt FROM attributed_record AS a
            JOIN opportunity AS o ON o.id = a.opportunity
            WHERE a.row_id = ? AND o.scope = ? AND o.receipt IS NOT NULL
        """, (_row_id(fill), self.scope)).fetchone()
        if not record:
            return False
        prior = self.read(record[0])
        signal = prior["signal"]
        proof = json.loads(record[1])
        return (prior["action"] == "execute" and prior["owner"] == fill.candidate
                and signal["symbol"] == fill.symbol and signal["at"] < fill.decision_at
                and fill.side == ("sell" if signal["side"] == "long" else "buy")
                and proof["origin"] == "exchange" and proof["complete"] is True
                and fill.order_id in proof["orders"] and fill.at <= proof["at"])

    def settle(self, key, receipt: Receipt, start, end):
        """只有已核准快照区间、完整独立读回和已平的成交链可以进入成对比较。"""
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            body = self.read(key)
            s, p = Signal(**body["signal"]), self.plan
            if (receipt.origin != "exchange" or receipt.complete is not True
                    or not stamp(receipt.at) or not body["sealed_at"] < receipt.at
                    or not start.nav.at <= s.at < receipt.at <= end.nav.at
                    or start.account != p.account or self.archive.daily(start, end).blocks_promotion
                    or type(receipt.orders) is not tuple or not all(map(ref, receipt.orders))
                    or type(receipt.zero_fills) is not tuple
                    or len(set(receipt.orders)) != len(receipt.orders)):
                raise ValueError("缺少完整交易所证据或日对账未核准")
            rows = [r for r in self._rows() if r.symbol == s.symbol]
            if body["prediction"] is not None and not any(
                    isinstance(r, Prediction) and asdict(r) == body["prediction"] for r in rows):
                raise ValueError("原始预测与事前留证不一致")
            fills = [r for r in rows if isinstance(r, Fill) and
                     (r.order_id in receipt.orders or
                      (r.decision_at == s.at and r.candidate in (p.rule, p.simple, p.model)
                       and not self._prior_exit(r)))]
            fills.sort(key=lambda f: f.at)
            action, owner = body["action"], body["owner"]
            linked = list(fills)
            net = None
            if action == "execute":
                filled = {f.order_id for f in fills}
                terminal = set()
                for order in receipt.zero_fills:
                    if (type(order) is not ZeroFill or not ref(order.order_id)
                            or order.account != p.account or order.symbol != s.symbol
                            or order.candidate != owner or not ref(order.evidence)
                            or order.status not in ("CANCELED", "EXPIRED", "EXPIRED_IN_MATCH", "REJECTED")
                            or not stamp(order.at) or not body["sealed_at"] < order.at <= receipt.at
                            or number(order.filled) != 0 or order.order_id in terminal):
                        raise ValueError("零成交委托终态未核准")
                    terminal.add(order.order_id)
                if not fills or filled & terminal or set(receipt.orders) != filled | terminal:
                    raise ValueError("委托与成交未闭合")
                opening = "buy" if s.side == "long" else "sell"
                size = net = Fraction()
                for i, f in enumerate(fills):
                    entry = f.side == opening
                    if (f.candidate != owner or not body["sealed_at"] < f.at <= receipt.at
                            or (entry and (f.decision_at != s.at or f.order_id != fills[0].order_id))
                            or (entry and owner == p.model and f.prediction_id != s.prediction_id)):
                        raise ValueError("实际成交与归属不符")
                    size += number(f.quantity) * (1 if entry else -1)
                    if size < 0 or (size == 0 and i < len(fills)-1):
                        raise ValueError("成交链跨越多次仓位")
                    net += number(f.realized) - number(f.fee)
                if size != 0:
                    raise ValueError("持仓尚未结清")
                trade_ids = {f.trade_id for f in fills}
                for cash in (r for r in rows if isinstance(r, Cash)):
                    if cash.kind == "FUNDING_FEE" and fills[0].at <= cash.at <= fills[-1].at:
                        if cash.candidate != owner:
                            raise ValueError("资金费归属不符")
                        net += number(cash.amount)
                        linked.append(cash)
                    elif cash.kind in ("COMMISSION", "REALIZED_PNL") and cash.trade_id in trade_ids:
                        linked.append(cash)
            elif fills or receipt.orders or receipt.zero_fills:
                raise ValueError("被否决或受阻机会不得补做")
            if any(not start.nav.at < row.at <= receipt.at for row in linked):
                raise ValueError("流水不在已核对的查验区间内")
            if receipt.fingerprint != fingerprint(key, receipt.at, receipt.orders, linked, receipt.zero_fills):
                raise ValueError("独立读回指纹不一致")
            if not self.db.execute("UPDATE opportunity SET receipt=? WHERE id=? AND receipt IS NULL",
                                   (_encode(asdict(receipt)), key)).rowcount:
                raise ValueError("同一机会已归因")
            try:
                for order_id in receipt.orders:
                    identity = _encode(["Order", (p.account, s.symbol, order_id)])
                    self.db.execute("INSERT INTO attributed_record VALUES(?,?)", (identity, key))
                for row in linked:
                    self.db.execute("INSERT INTO attributed_record VALUES(?,?)", (_row_id(row), key))
            except sqlite3.IntegrityError as conflict:
                raise ValueError("流水已归属其他机会") from conflict
            simple = model = delta = None
            if net is not None and p.mode == "paired":
                simple = Fraction() if s.simple else -net
                if s.model is not None:
                    model = Fraction() if s.model else -net
                    delta = model - simple if s.simple != s.model else Fraction()
            return Result(action, net, simple, model, delta, action == "veto" and owner == p.model)
