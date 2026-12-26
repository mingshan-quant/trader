"""原生缺口：MaxDrawdown 只看平仓且会到期，不管出入金。按单资产账户含浮盈亏权益算份额。"""
import json, os, tempfile
from hashlib import sha256
from pathlib import Path
from calendar import monthrange
from datetime import UTC, datetime
from fractions import Fraction as F


def reconcile(exchange, last, wallet, held, flows, start, end, born):
    """从上次对平起，钱包的变动应当等于划转加交收（资金费、手续费、已实现盈亏、返佣）。划转改份额，交收算盈亏。

    没对平就不许增险。返回在途差额（超时后只返回应算划入的部分）、净值可不可信、存下来接着对的账。"""
    flow, moved = sum(flows), wallet - F(last.get("wallet", wallet))
    (away, since), owed = map(F, last.get("away", (0, 0))), F(last.get("owed", 0))
    base, paid, bills = last.get("base", last.get("ms", end)), last.get("paid", []), {}
    # 钱包没变过，之后记账的交收就一定还没扣，所以没动静时对平时刻不往前推。
    book = dict(wallet=str(wallet), held=held, base=end if moved or away or owed else max(base, end - 600000))
    kept = all(F(held.get(s, 0)) / F(q) >= 1 for s, q in last.get("held", held).items())
    if away or owed or moved != flow or not kept:
        try:  # 资金费按整点记账、稍后才扣，所以往回多看十分钟。编号用过就不再用。
            bills = {k: F(r["income"]) for r in exchange.fapiPrivateGetIncome(dict(
                startTime=max(base - 600000, born), endTime=start, limit=1000))
                if (k := r["incomeType"] + str(r["tranId"])) not in paid and "TRANSFER" not in k and r["asset"] == "USDT"
                and (int(r["time"]) > base or k.startswith("FUNDING_FEE"))}
        except Exception:
            pass  # 查不到就当没对平，不能挡住全停
    spent = sum(bills.values())
    # 减仓才会把盈亏结进钱包。盈亏流水没到，减仓时少掉的钱（owed）当拍算亏，之后钱包不再变就认亏。
    # 其余对不上的钱先算在途（away），浮亏照算。两小时还没对平，多出算划入，少了算亏。
    known = bool(kept and last.get("still")) or any(k.startswith("REALIZED_PNL") for k in bills)
    waiting = "waiting" in last
    since = end if waiting else since or end
    expired = end - since > 7200000
    cash = away + owed + moved
    pending = cash - flow
    gap = pending - spent
    matched = abs(gap) < F(1, 10 ** 6)
    # 对平的划转先认账。减仓同拍有划入，不能让划入盖住真亏；
    # 已在等到账且没再减仓，少扣一笔不能当成整笔划转已到。
    if all(flows) and not matched and cash - spent in flows:
        # 反向划转分拍到账，只结算钱包已对上的方向。
        posted = cash - spent
        flows = tuple(F(0) if x == posted else x for x in flows)
        cash -= posted
        flow = sum(flows)
    if flow and not matched and (waiting or not (away or owed)) and (
            cash == spent or waiting and not (moved or bills)
            or cash < 0 and (not known and flow < cash or waiting and kept and flow > 0)):
        # 等流水到账不占用钱包差额的两小时。钱包没掺划转的浮盈仍可抬峰，不能增险。
        return F(0), (kept or known) and cash == spent, dict(book, still=known, sure=False, waiting=tuple(map(str, flows)),
                                                  away=("0", "0"), owed=str(cash), paid=paid, base=base)
    # 已经计过的浮盈转入钱包，不再当作划入扣一次。交收未对平前不抬峰值、不放行。
    released = F(last.get("released", 0)) if not known else F(0)
    if not kept and not known and moved > 0 and not flow:
        floating = F(last["shares"]) * F(last["value"]) - F(last["wallet"])
        released += min(moved, max(floating, F(0)))
    if known:
        away = pending
    elif away < 0:
        away -= flow
    else:
        # 减仓时只用到账和划入流水冲抵在途划入。钱包扣款先扣掉已知转出，剩下的才算亏。
        away = max(away + max(moved, 0) - max(flow, 0), F(0))
        if released:
            away = max(away - released, F(0))
            released = min(released, max(pending, F(0)))
            if released: book["released"] = str(released)
    owed = pending - away
    # 在途划入不能填平真亏。已扣的费用已在钱包和流水里各记一次，不再从权益扣第二次。
    lost = max(gap - released, away - spent if known or away < 0 else away)
    if (matched and not (away and owed) or expired
            or kept and not (known or released or away or moved or flow or lost)):
        return max(lost, F(0)) * expired, True, dict(book, still=known or kept, sure=True, away=("0", "0"), owed="0", paid=[*paid, *bills][-200:])
    return lost, known, dict(
        book, still=known, sure=False, away=(str(away), str(since)), owed=str(owed), paid=paid, base=base)


class Stale(ValueError):
    """旧账早过交易所查得到流水的期限，再取多少次都接不上。别的 ValueError 都可能是一时的。"""


def at_limit(value, peak):
    return 5 * value <= 4 * peak


def sample(exchange, old):
    start = int(exchange.fapiPublicGetTime()["serverTime"])
    balance = exchange.fapiPrivateV2GetAccount()
    end = int(exchange.fapiPublicGetTime()["serverTime"])
    if balance["multiAssetsMargin"] is not False or end < start:
        raise ValueError
    equity, wallet = F(balance["totalMarginBalance"]), F(balance["totalWalletBalance"])
    held = {p["symbol"]: p["positionAmt"] for p in balance["positions"] if F(p["positionAmt"])}
    # 初始资金已经包含在首次权益，只对之后的外部划转改变份额。
    last = old or {}
    cursor = old["ms"] + 1 if old else start
    born = last.get("born", cursor)
    stamp = datetime.fromtimestamp(end / 1000, UTC)
    y, m = stamp.year - (stamp.month <= 3), (stamp.month - 4) % 12 + 1
    earliest = stamp.replace(year=y, month=m, day=min(stamp.day, monthrange(y, m)[1]))
    if cursor > start or last.get("read_ms", -1) >= start:
        raise ValueError
    if cursor < earliest.timestamp() * 1000:
        raise Stale
    rows = exchange.fapiPrivateGetIncome(dict(
        incomeType="TRANSFER", startTime=cursor - 7200000, endTime=end, limit=1000))
    if not isinstance(rows, list) or len(rows) >= 1000:
        raise ValueError
    ledger = list(old["ledger"]) if old else []
    # 旧版只从 ledger 判断是否已计份额。待入账流水单独保留，避免回退后跳过。
    incoming = list(last.get("unposted", []))
    seen = {row["id"]: row for row in ledger + incoming}
    inflow, outflow = map(F, last.get("waiting", (0, 0)))
    for row in sorted(rows, key=lambda r: int(r["time"])):
        if row["incomeType"] != "TRANSFER":  # 返佣、交收等已在权益内
            continue
        # 单资产模式的权益只算 USDT，划转别的币不动净值，只记编号。
        item = dict(id=str(row["tranId"]), ms=int(row["time"]), amount=row["income"] if row["asset"] == "USDT" else "0")
        if item["id"] in seen and seen[item["id"]] == item:
            continue
        # 取权益期间的划转由下一个完整采样计入，不推进本次游标。流水可能晚到，往回多查两小时，按编号只计一次。
        if item["id"] in seen or item["ms"] >= start:
            raise ValueError
        amount = F(item["amount"])
        if item["ms"] >= born:  # 起算时的权益已含之前的划转，晚到也只记编号
            inflow += max(amount, 0)
            outflow += min(amount, 0)
        seen[item["id"]] = item
        incoming.append(item)
    lost, trusted, book = reconcile(exchange, last, wallet, held, (inflow, outflow), start, end, born)
    if "waiting" in book:
        pos, neg = map(F, book["waiting"])
        inflow -= pos
        outflow -= neg
        book["unposted"] = [r for r in incoming if r["ms"] >= born and
                            (F(r["amount"]) > 0 and pos or F(r["amount"]) < 0 and neg)]
        ledger.extend(r for r in incoming if r not in book["unposted"])
    elif book["sure"]: inflow += lost
    else: equity -= lost
    if "waiting" not in book: ledger.extend(incoming)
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
    if trusted:  # 盈亏流水没到时，净值里可能混着划转，不抬峰值
        peak = max(peak, value)
    # ms 是旧守护取划转的游标，不能把未交收的编号推进查询窗外。实际采样时刻仍取本轮结束。
    through = min([end] + [r["ms"] + 7200000 - 1 for r in book.get("unposted", ())])
    if through < end: book["read_ms"] = end
    return dict(shares=str(shares), value=str(value), peak=str(peak),
                locked=bool(old and old["locked"]) or at_limit(value, peak),
                at=end // 1000, ms=through, ledger=ledger,
                born=born, **book)

def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def replace_file(path, text, *, overwrite=True):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="wb", delete_on_close=False) as tmp:
        tmp.write(text.encode() if isinstance(text, str) else text)
        tmp.flush()
        os.fsync(tmp.fileno())
        if overwrite:
            os.replace(tmp.name, path)
        else:
            try: os.link(tmp.name, path)
            except FileExistsError: pass
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)

def snapshot(path):
    raw = path.read_text()
    data = json.loads(raw)
    tip = data.pop("digest")
    if not raw.endswith("\n") or sha256(encode(data)).hexdigest() != tip:
        raise ValueError
    new = data["state"]
    nav = new["nav"]
    if (new["sequence"] < 1 or type(nav["locked"]) is not bool or F(nav["shares"]) <= 0
            or F(nav["peak"]) <= 0):
        raise ValueError
    return raw, new, tip, data.get("prev")
