"""按单资产账户含浮盈亏权益算份额。MaxDrawdown 只看平仓且会到期。"""
from calendar import monthrange
from datetime import UTC, datetime
from fractions import Fraction as F


def sample(exchange, old):
    start = int(exchange.fapiPublicGetTime()["serverTime"])
    balance = exchange.fapiPrivateV2GetAccount()
    end = int(exchange.fapiPublicGetTime()["serverTime"])
    if balance["multiAssetsMargin"] is not False or end < start:
        raise ValueError
    equity = F(balance["totalMarginBalance"])
    # 初始资金已经包含在首次权益，只对之后的外部划转改变份额。
    cursor = old["ms"] + 1 if old else start
    stamp = datetime.fromtimestamp(end / 1000, UTC)
    y, m = stamp.year - (stamp.month <= 3), (stamp.month - 4) % 12 + 1
    earliest = stamp.replace(year=y, month=m, day=min(stamp.day, monthrange(y, m)[1]))
    if not earliest.timestamp() * 1000 <= cursor <= start:
        raise ValueError
    rows = exchange.fapiPrivateGetIncome(dict(
        incomeType="TRANSFER", startTime=cursor, endTime=end, limit=1000))
    if not isinstance(rows, list) or len(rows) >= 1000:
        raise ValueError
    ledger = list(old["ledger"]) if old else []
    seen = {row["id"]: row for row in ledger}
    inflow = outflow = 0
    for row in sorted(rows, key=lambda r: int(r["time"])):
        if row["incomeType"] != "TRANSFER":  # 返佣、交收等已在权益内
            continue
        item = dict(id=str(row["tranId"]), ms=int(row["time"]), amount=row["income"])
        if item["id"] in seen and seen[item["id"]] == item:
            continue
        # 取权益期间的划转由下一个完整采样计入，不推进本次游标。
        if row["asset"] != "USDT" or item["id"] in seen or not cursor <= item["ms"] < start:
            raise ValueError
        amount = F(item["amount"])
        inflow += max(amount, 0)
        outflow += min(amount, 0)
        seen[item["id"]] = item
        ledger.append(item)
    shares = F(old["shares"]) if old else equity
    if shares <= 0:
        raise ValueError
    peak = F(old["peak"]) if old else F(1)
    previous = F(old["value"]) if old else F(1)
    before = (equity - inflow - outflow) / shares
    # 两端估算，划入取低、划出取高。净划转前已耗尽时直接锁，不用零作分母。
    if before > 0:
        shares += inflow / min(previous, before) + outflow / max(previous, before)
        if shares <= 0:
            raise ValueError
    value = equity / shares if before > 0 else before
    peak = max(peak, value)
    return dict(shares=str(shares), value=str(value), peak=str(peak),
                locked=bool(old and old["locked"]) or 5 * value <= 4 * peak,
                at=end // 1000, ms=end, ledger=ledger)
