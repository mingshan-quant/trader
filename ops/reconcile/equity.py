"""唯一 FT 客户端上的一次只读尝试。上游先核准账户归属、权重和时间范围。"""
from dataclasses import dataclass
from time import time_ns

from ops.risk.nav import Sample, Transfer, Unavailable, number, ref, stamp


@dataclass(frozen=True, repr=False)
class Equity:
    start_ms: int
    end_ms: int
    total: str
    wallet: str
    unrealized: str
    booked: tuple[Transfer, ...] | None
    changes: tuple[tuple[int, str, str], ...]

    def sample(self, *, at_ms=None, through_ms=None, reference=None, complete=False, proofs=()):
        """必须另证本次权益的时刻和整段流水完整，缺时间或连续证据时不构造有效样本。"""
        if (self.booked is None or complete is not True or not ref(reference) or not stamp(at_ms) or not stamp(through_ms)
                or not self.start_ms <= at_ms <= self.end_ms or through_ms < self.end_ms
                or type(proofs) is not tuple or any(type(p) is not Transfer for p in proofs)):
            return None
        supplied = {p.txid: p for p in proofs}
        if len(supplied) != len(proofs) or supplied.keys() - {r[1] for r in self.changes}:
            return None
        flows = list(self.booked)
        for ms, uid, amount in self.changes:
            at, seq = ms // 1000, len(flows)+1
            if at >= at_ms // 1000:
                return None  # 不把同秒先后或采样后的流水强行推到采样前。
            item = supplied.get(uid)
            if not (type(item) is Transfer and item.seq == seq and item.at == at
                    and number(item.amount) == number(amount)):
                # 已确认划转发生，但没有可核准的逐笔依据。由原 Nav.update 持久处理不连续。
                item = Transfer(seq, uid, at, amount, "", at, "", "0", "before")
            flows.append(item)
        account = dict(multiAssetsMargin=False, totalMarginBalance=self.total,
                       totalWalletBalance=self.wallet, totalUnrealizedProfit=self.unrealized)
        return Sample.from_balance(account, at=at_ms//1000, evidence=reference,
                                   through=self.end_ms//1000, transfers=tuple(flows), confirmed=True)


def _mode(client):
    cfg = client.fapiPrivateGetAccountConfig({})
    if (type(cfg) is not dict or cfg.get("multiAssetsMargin") is not False
            or cfg.get("dualSidePosition") is not False or "code" in cfg):
        raise Unavailable("账户模式未核准")


def collect_equity(client, prior, *, max_window_ms, limit, clock=time_ns):
    """只读一次。仅处理已登记账户的增量单页，缺口由调用方保留，禁止自动重试。"""
    if not stamp(max_window_ms) or not stamp(limit) or not 1 <= limit <= 1000:
        raise Unavailable("流水区间未经核准")
    start = clock()//1_000_000
    since = prior.at * 1000 if prior is not None else start
    if not 0 <= start - since <= max_window_ms:
        raise Unavailable("缺少连续读取区间")
    _mode(client)
    begin = clock()//1_000_000
    response = client.fapiPrivateV3GetAccount({})
    end = clock()//1_000_000
    if not start <= begin <= end <= since + max_window_ms:
        raise Unavailable("读取时间异常")
    if (type(response) is not dict or "code" in response
            or response.get("dualSidePosition", False) is not False
            or response.get("multiAssetsMargin", False) is not False):
        raise Unavailable("权益响应未核准")
    total, wallet, floating = (response[k] for k in
                               ("totalMarginBalance", "totalWalletBalance", "totalUnrealizedProfit"))
    if prior is None:
        # 首次接入或恢复未决时只供核对余额，不推定有空流水，也不生成净值样本。
        return Equity(begin, end, total, wallet, floating, None, ())
    rows = client.fapiPrivateGetIncome(dict(startTime=since, endTime=end, limit=limit))
    if type(rows) is not list or len(rows) >= limit or clock()//1_000_000 < end:
        raise Unavailable("流水读取不完整")
    changes, seen = [], set()
    for row in rows:
        if type(row) is not dict:
            raise Unavailable("无法核对流水")
        kind, uid, ms = row.get("incomeType"), row.get("tranId"), row.get("time")
        if (kind not in ("TRANSFER", "REALIZED_PNL", "FUNDING_FEE", "COMMISSION", "INSURANCE_CLEAR")
                or type(uid) not in (str, int) or not str(uid).isascii() or not str(uid).isdigit()
                or (kind, str(uid)) in seen or row.get("asset") != "USDT" or not stamp(ms)
                or not since <= ms <= end or {"code", "hasMore", "nextPage", "nextCursor"} & row.keys()):
            raise Unavailable("流水范围或类别未核准")
        seen.add((kind, str(uid)))
        amount = number(row.get("income"))
        if kind == "TRANSFER":
            # 与上次采样同秒的划转也须交给 Nav 证明连续性，不能在此吞掉。
            if not amount or row.get("symbol") or any(ms == t for t, *_ in changes):
                raise Unavailable("划转顺序不明")
            changes.append((ms, str(uid), row["income"]))
    return Equity(begin, end, total, wallet, floating,
                  tuple(Transfer(**r["flow"]) for r in prior.ledger), tuple(sorted(changes)))
