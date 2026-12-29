"""原生缺口：MaxDrawdown 只看平仓且会到期，不管出入金。按单资产账户含浮盈亏权益算份额。"""
import json, os, tempfile
from hashlib import sha256
from pathlib import Path
from calendar import monthrange
from datetime import UTC, datetime
from fractions import Fraction as F


def reductions(last, held):
    return {s: 1 - max(0, ratio) for s, q in last.get("held", {}).items()
            if (ratio := F(held.get(s, 0)) / F(q)) < 1}


def realized(last, delta, cuts):
    # 只抵减掉的那部分浮盈，其他仓的亏损不抵它。旧账没有分仓浮盈时沿用总额。
    if not cuts or delta <= 0: return F(0)
    try: prior = sum(max(0, F(last["floating"][s])) * ratio for s, ratio in cuts.items())
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        prior = F(last["value"]) * F(last["shares"]) + F(last.get("excluded", 0)) - F(last["wallet"])
    return min(delta, max(prior, 0))


def adrift(last, wallet, held, end):
    # 流水查不到时代替 reconcile，只为比 20% 线。减了仓的那拍和下一拍算真盈亏，其余的钱包变动都当在途，多久都不算亏，免得提现误停。
    # 上一笔隔了一分钟以上，中间没人看着，减了仓也分不清是亏还是提现，同样当在途。
    cuts = reductions(last, held)
    kept = not cuts
    real = not (kept and last.get("still", True)) and end - last["at"] * 1000 < 60000
    delta = wallet - F(last.get("wallet", wallet))
    gain = realized(last, delta, cuts)
    away = F(last.get("excluded", last.get("away", (0, 0))[0])) + (max(delta, 0) if real else delta) - gain
    book = dict(wallet=str(wallet), held=held, base=end, still=kept, sure=False, away=(str(away), str(end)),
                owed="0", paid=last.get("paid", []), credit=str(F(last.get("credit", 0)) + gain))
    # 断流中有钱在途，记住此前的净值。未发份额前不拿新本金的浮盈抬峰值。
    if away > 0: book["mark"] = last.get("mark", last["value"])
    return away, kept and away <= 0, book


def reconcile(exchange, last, wallet, held, flow, start, end, born):
    """从上次对平起，钱包的变动应当等于划转加交收（资金费、手续费、已实现盈亏、返佣）。划转改份额，交收算盈亏。

    没对平就不许增险。返回要从权益里剔出的在途钱、净值可不可信、存下来接着对的账。"""
    moved = wallet - F(last.get("wallet", wallet))
    (away, since), owed = map(F, last.get("away", (0, 0))), F(last.get("owed", 0))
    base, paid, bills = last.get("base", last.get("ms", end)), last.get("paid", []), {}
    # 对平只到读余额之前。两次时钟之间成交，不能跳过这张回执。
    book = dict(wallet=str(wallet), held=held, read=start, base=start if moved or away or owed else max(base, start - 600000))
    cuts = reductions(last, held)
    kept = not cuts
    available = True
    if away or owed or moved != flow or not kept:
        try:  # 资金费按整点记账、稍后才扣，所以往回多看十分钟。编号用过就不再用。
            bills = {k: (F(r["income"]), r.get("symbol"), int(r["time"])) for r in exchange.fapiPrivateGetIncome(dict(
                startTime=max(base - 600000, born), endTime=start, limit=1000))
                if (k := r["incomeType"] + str(r["tranId"])) not in paid and "TRANSFER" not in k and r["asset"] == "USDT"
                and (int(r["time"]) > base or k.startswith("FUNDING_FEE"))}
        except Exception:
            available = False  # 查不到就当没对平，不能挡住全停
    amounts = [v for v, _, _ in bills.values()]
    spent = sum(amounts)
    # 减仓才会把盈亏结进钱包。盈亏流水没到，变动当拍先算盈亏（owed），真亏不等流水；之后钱包不再变，就此认账。
    # 多出来的钱不这样认：可能是入金，认成赚的会把净值和峰值一起抬高，之前的回撤就清零了。等盈亏或划转流水到了再分。
    # 除此以外对不上的，不论多少都是在途（away）：不算盈亏，浮亏照算。没有混合交收的普通在途款沿用两小时观察期。
    settled = [(s, ms) for k, (_, s, ms) in bills.items() if k.startswith("REALIZED_PNL")]
    # 没有新收支，止盈待核的金额留在原账，不转成待核划转。
    known = bool(kept and last.get("still") and (not owed or moved or flow) or settled)
    # 在途扣款对平时又减仓，扣除划转后钱包没变，不能拿旧回执认定本次也已交收。
    prior_debit = not kept and known and away < 0 and moved == flow
    if not kept and known and (away + owed > 0 or prior_debit):
        book["base"] = min(book["base"], last.get("ms", end))
    # 已在途的钱对应的划转不再从这拍的减仓款里扣。只核差额，不推算各笔先后。
    matched = min(flow, max(away, 0)) if flow > 0 else max(flow, min(away, 0))
    delta = moved - (flow - matched)
    # 回款还在对账时又减仓，记下钱包实际扣的数。这拍没动才看下一拍。
    reduced = bool(cuts and last.get("pending"))
    if reduced and not delta: book["reduced"] = True
    debit = F(last.get("debit", 0))
    marks = {s: F(last["floating"][s]) * r for s, r in cuts.items() if s in last.get("floating", {})}
    # 两仓同拍减，净到账可能盖住亏损，已计浮盈转入钱包后少的钱也算亏。
    if len(marks) > 1: debit += max(sum(max(v, 0) for v in marks.values()) - delta, 0)
    elif reduced or last.get("reduced"): debit += max(-delta, 0)
    if known:
        away, owed = away + owed + moved - flow, F(0)
    elif away:
        away, owed = away - flow, owed + moved
    else:
        owed += moved - flow
    since = end if moved > flow and away > 0 else since or end
    lost = away - spent if known or away else F(0)
    # 平仓时未对上的入金和混合流水只核合计，不按时间推定先后，也不因等得久而放行。
    pending = last.get("pending", False) or (not kept and away + owed > spent) or bool(away and owed)
    # 减仓实扣多于已记录的浮亏，不能凭一拍静默认账，否则晚到的资金费会再扣一次。
    if last.get("estimates") and owed < sum(map(F, last["estimates"].values())) <= 0: pending = True
    balanced = abs(away + owed - spent) < F(1, 10 ** 6) and not (away and owed)
    if available and (balanced or not pending and (end - since > 7200000
            or kept and owed <= 0 and not (known or away or moved or flow))):
        still = (known or kept) and not prior_debit
        return max(lost, F(0)) * (end - since > 7200000), True, dict(book, still=still, sure=True, away=("0", "0"), owed="0", paid=[*paid, *bills][-200:])
    # 平仓多出来的未核款不算收益，也不能盖住浮亏。保留净差额等流水，沿用原账的结算周期。
    if not known and not away: lost = max(owed, 0)
    # 两仓同时平，一盈一亏，钱包只反映净额。按合约留各自的浮盈亏，
    # 只替换有实收的那一仓。老回执没合约名时沿用合计实收。
    estimates = dict(last.get("estimates", {}))
    # 同一合约分批减，保留合计和最近一次减仓额。上一拍取余额前的回执只能核销前一段。
    latest = dict(last.get("latest", {}))
    for s, v in marks.items():
        if s in estimates: latest[s] = (last.get("read", last["ms"]), str(v))
        estimates[s] = str(F(estimates.get(s, 0)) + v)
    for s, ms in settled:
        if not s: estimates.clear()
        elif s in estimates and s in latest and ms < latest[s][0]: estimates[s] = latest[s][1]
        else: estimates.pop(s, None)
    if estimates: book["estimates"] = estimates
    if latest and estimates: book["latest"] = {s: latest[s] for s in estimates if s in latest}
    unpaid = sum(map(F, estimates.values())) if settled else 0
    if settled:
        gain = max(unpaid, 0)
    elif view := last.get("observed"):
        gain = F(view.get("credit", 0)) + realized(view, wallet - F(view["wallet"]), reductions(view, held))
    else:
        gain = F(last.get("credit", 0)) + realized(last, delta, cuts)
    if gain: book["credit"] = str(gain)
    if debit: book["debit"] = str(debit)
    # 未认交收、另有在途款时，lost 只含在途款，不能再抵减仓盈亏。
    if known or not away:
        charged = -sum(v for v in amounts if v < 0)
        lost -= min(max(lost, 0), gain)
        lost += min(max(-lost, 0), max(debit - charged, -unpaid, 0))
    # 剔出在途钱之后，余仓创新高照记。等止盈回款且下一拍没再减仓，之后的提现不当亏损。
    trusted = known or bool(not away and (kept or gain and not lost))
    still = known or (kept and pending and owed > 0)
    if pending: book["pending"] = True
    return lost, trusted, dict(
        book, still=still, sure=False, away=(str(away), str(since)), owed=str(owed), paid=paid, base=base)


class Stale(ValueError):
    """旧账早过交易所查得到流水的期限，再取多少次都接不上。别的 ValueError 都可能是一时的。"""


def holdings(rows):
    # 数量冲突不发许可。仍按原文保留非零仓位，不能挡住净值判停和撤平。
    held = {p["symbol"]: p["positionAmt"] for p in rows if F(p["positionAmt"])}
    conflicts = set()
    for p in rows:
        symbol = p.get("symbol")
        if not isinstance(symbol, str) or not symbol: conflicts.add(None)
        elif F(p["positionAmt"]) != F(held.get(symbol, 0)): conflicts.add(symbol)
    return held, conflicts


def sample(exchange, old, *line):
    # 给了 line，流水查不到、账户换了保证金模式或旧账太旧时，就从它接着只比 20% 线，标 blind：不写账，不发许可。
    start = int(exchange.fapiPublicGetTime()["serverTime"])
    balance = exchange.fapiPrivateV2GetAccount()
    end = int(exchange.fapiPublicGetTime()["serverTime"])
    try: return settle(exchange, old, start, balance, end)
    except Exception:
        if not line: raise
        return dict(settle(exchange, *line, start, balance, end, blind=True), blind=True)


def settle(exchange, old, start, balance, end, blind=False):
    if balance["multiAssetsMargin"] is not False and not blind or end < start:
        raise ValueError
    equity, wallet = F(balance["totalMarginBalance"]), F(balance["totalWalletBalance"])
    held, conflicts = holdings(balance["positions"])
    # 初始资金已经包含在首次权益，只对之后的外部划转改变份额。
    last = old or {}
    cursor = old["ms"] + 1 if old else start
    born = last.get("born", cursor)
    stamp = datetime.fromtimestamp(end / 1000, UTC)
    y, m = stamp.year - (stamp.month <= 3), (stamp.month - 4) % 12 + 1
    earliest = stamp.replace(year=y, month=m, day=min(stamp.day, monthrange(y, m)[1]))
    if cursor > start and not blind:
        raise ValueError
    if cursor < earliest.timestamp() * 1000 and not blind:
        raise Stale
    rows = [] if blind else exchange.fapiPrivateGetIncome(dict(
        incomeType="TRANSFER", startTime=cursor - 7200000, endTime=end, limit=1000))
    if not isinstance(rows, list) or len(rows) >= 1000:
        raise ValueError
    ledger = list(old["ledger"]) if old else []
    seen = {row["id"]: row for row in ledger}
    inflow = outflow = 0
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
        ledger.append(item)
    lost, trusted, book = adrift(last, wallet, held, end) if blind else reconcile(exchange, last, wallet, held, inflow + outflow, start, end, born)
    book["floating"] = {p["symbol"]: p["unrealizedProfit"] for p in balance["positions"]
                        if p.get("symbol") in held and "unrealizedProfit" in p}
    if book["sure"]: inflow += lost
    else:
        book["excluded"] = str(lost)
        equity -= lost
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
    return dict(shares=str(shares), value=str(value), peak=str(peak),
                locked=bool(old and old["locked"]) or 5 * value <= 4 * peak,
                at=end // 1000, ms=old["ms"] if old and blind else end, ledger=ledger,  # 流水从上次查全的地方接着查
                isolated=not conflicts and all(p.get("isolated") is True for p in balance["positions"] if F(p["positionAmt"])),
                born=born, **book)

def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def replace_file(path, text):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="wb", delete_on_close=False) as tmp:
        tmp.write(text.encode() if isinstance(text, str) else text)
        tmp.flush()
        os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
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
