"""原生缺口：MaxDrawdown 只看平仓且会到期，不管出入金。按单资产账户含浮盈亏权益算份额。"""
import json, os, tempfile
from hashlib import sha256
from pathlib import Path
from calendar import monthrange
from datetime import UTC, datetime
from fractions import Fraction as F


def whole(last, held):
    return all(F(held.get(s, 0)) / F(q) >= 1 for s, q in last.get("held", held).items())  # 每个仓都没减


def reductions(last, kept, end):
    # 一次只核销已付的交收号。后一次减仓、同拍划转和短时断流都不抹掉前一次减仓的起止时间。
    recent = [pair for pair in last.get("closes", ()) if end - pair[1] <= 600000]
    if not kept:
        recent.append([last.get("start", last.get("ms", end)), end])
    return recent


def adrift(last, wallet, held, end):
    # 断流只判线，不推进上次对平的时刻。减仓后到账的钱先保留为待核盈亏，不用它抬峰；长时间没看到的扣款也可能是提现。
    kept = whole(last, held)
    moved = wallet - F(last.get("wallet", wallet))
    # 一次减仓的交收可能分两拍。只接这次交收，不让一直没来的流水把这个窗口往后推。
    closing = not kept or last.get("reduced", not last.get("still", True)) or last.get("settling", False)
    real = closing and (moved > 0 or end - last["at"] * 1000 < 60000)
    away = last.get("away", (0, 0))[0]
    away = F(away) + moved * (not real)
    owed = F(last.get("owed", 0)) + moved * real
    return away, kept and not owed, dict(closes=reductions(last, kept, end), wallet=str(wallet), held=held, base=last.get("base", last.get("ms", end)),
        still=kept and not owed, sure=False, away=(str(away), str(end if away else 0)), owed=str(owed), paid=last.get("paid", []))


def reconcile(exchange, last, wallet, held, flow, start, end, born, ledger, proof=None):
    """从上次对平起，钱包的变动应当等于划转加交收（资金费、手续费、已实现盈亏、返佣）。划转改份额，交收算盈亏。

    没对平就不许增险。返回要从权益里剔出的在途钱、净值可不可信、存下来接着对的账。"""
    moved = wallet - F(last.get("wallet", wallet))
    (away, since), owed = map(F, last.get("away", (0, 0))), F(last.get("owed", 0))
    base, paid, bills = last.get("base", last.get("ms", end)), last.get("paid", []), {}
    # 钱包没变过，之后记账的交收就一定还没扣，所以没动静时对平时刻不往前推。
    # 本次交收流水只读到 start。余额读完到 end 之间的新成交仍属于下一次核对。
    book = dict(wallet=str(wallet), held=held, base=start if moved or away or owed else max(base, end - 600000))
    kept = whole(last, held)
    prior_start = last.get("start", last.get("ms", end))
    # 减仓后尚未核平，又减仓也要查原窗口。只有上次仍有一笔减仓待结，才用它的回执核实盈利。
    target = away + owed + moved - flow
    change = moved or owed or away
    deferred = "deferred" in last and end - last["deferred"] <= 600000
    debit = min(moved, away, owed) < 0
    if deferred and (not kept and not change or debit or change and (not last.get("still") or not last.get("reduced"))):
        # 补查同一次减仓的其余扣款。不拿这个额外窗口内的旧盈利去解释新入金。
        if not last.get("debits_only"):
            book["deferred"] = last["deferred"]
        elif target <= 0:
            book.update(deferred=last["deferred"], debits_only=True)
    opened = book["closes"] = reductions(last, kept, end)
    older, late = False, {}
    review = last.get("credit_low")
    if away or owed or since or moved != flow or not kept or review and (review["waiting"] or len(ledger) > len(last["ledger"])):
        try:  # 资金费按整点记账、稍后才扣，所以往回多看十分钟。编号用过就不再用。
            rows = exchange.fapiPrivateGetIncome(dict(startTime=max(base - 600000, born), endTime=start, limit=1000))
            if len(rows) < 1000:
                # 复读和后续的复核用同一批原始收入明细，已计入钱包的费用也能证明哪个币已报到。
                for check, result in ((review, book), (proof, proof)):
                    if check is None: continue
                    hour = check["at"] // 3600000 * 3600000
                    # 整点可早于上次读余额。按交收号留到复核结束，滚动查询窗口移走后也不覆盖旧回执。
                    fees = {r["incomeType"] + str(r["tranId"]): r for r in rows if r["incomeType"] == "FUNDING_FEE"
                            and r["asset"] == "USDT" and hour <= int(r["time"]) <= check["at"]}
                    result["funded"] = [r.get("symbol") for r in fees.values()]
                    excluded = check.get("settled", paid)
                    result["fees"] = {k: r["income"] for k,r in fees.items() if k not in excluded}
            bills = {k: (int(r["time"]), F(r["income"])) for r in rows
                if (k := r["incomeType"] + str(r["tranId"])) not in paid and "TRANSFER" not in k and r["asset"] == "USDT"
                and (int(r["time"]) > base or k.startswith("FUNDING_FEE"))}
            # 普通复核窗口结束后，只接受未用回执合计与钱包净扣款完全一致的那一批。
            debit_check = kept and opened and target < 0
            if ("deferred" in book or debit_check) and len(rows) < 1000:
                closing = {k: (int(r["time"]), F(r["income"])) for r in rows
                    if (k := r["incomeType"] + str(r["tranId"])) not in paid and r["asset"] == "USDT"
                    and r["incomeType"] in ("REALIZED_PNL", "COMMISSION") and int(r["time"]) <= start}
                late = {k: pair for k, pair in closing.items() if book.get("deferred", base) < pair[0] <= base}
                if late and (change or flow) and (not book.get("debits_only") or kept or bills and moved):
                    total = sum(v for _, v in (bills | late).values())
                    previous = {k: pair for k, pair in bills.items() if pair[0] <= last["ms"]}
                    if total == target or total == 0 and (owed or away) and not moved and not last.get("reduced"):
                        bills.update(late)
                        older = True
                    elif not kept and target and sum(v for _, v in (previous | late).values()) == target:
                        bills, older = previous | late, True
                    elif not kept and moved and not book.get("debits_only") and sum(v for _, v in late.values()) == target:
                        # 后一笔回执先于钱包，上一笔已逐分核平。保留后一笔交收窗口。
                        bills, older = late, True
                if debit_check and sum(v for _, v in bills.values()) != target:
                    # 只用截止某次减仓的整批回执，金额必须和未核净扣款完全相符。
                    for _, until in reversed(opened):
                        owing = bills | {k: pair for k, pair in closing.items() if opened[0][0] < pair[0] <= until}
                        if sum(v for _, v in owing.values()) == target:
                            bills = owing
                            break
            if (cut := last.get("late_cut")) and base - 600000 <= cut["before_ms"] and len(rows) < 1000:
                book["receipts"] = {r["incomeType"] + str(r["tranId"]): (int(r["time"]), F(r["income"]), r["incomeType"])
                    for r in rows if "TRANSFER" not in r["incomeType"] and r["asset"] == "USDT"
                    and cut["before_ms"] < int(r["time"]) <= start}
        except Exception:
            pass  # 查不到就当没对平，不能挡住全停
    # 减仓时余额没动，交收可在随后扣款。下一次已是到账待核，不拿更早的负回执冲它。
    if (owed > 0 and (cut := last.get("late_cut")) and (pending := last.get("pending_nav"))
            and cut["until"] <= pending.get("before_ms", 0)
            # 划出先记账时正差额并非到账。全程只有扣款，仍要核原来的平仓凭据。
            and (any(F(p[2]) > 0 for p in pending["points"]) or not any(
                F(r["amount"]) < 0 for r in ledger[pending["offset"]:]))):
        bills = {k: (t, v) for k, (t, v) in bills.items() if not (k.startswith("REALIZED_PNL") and t <= cut["until"] and v < 0)}
    if proof is not None and len(proof["waiting"]) > 1 and any(k.startswith("REALIZED_PNL") for k in bills):
        proof["net"] = sum(v for k, (_, v) in bills.items() if k.startswith(("REALIZED_PNL", "COMMISSION")))
    spent = sum(v for _, v in bills.values())
    # 减仓才会把盈亏结进钱包。盈亏流水没到，变动当拍先算盈亏（owed），真亏不等流水；之后钱包不再变，就此认账。
    # 多出来的钱不这样认：可能是入金，认成赚的会把净值和峰值一起抬高，之前的回撤就清零了。等盈亏或划转流水到了再分。
    # 除此以外对不上的，不论多少都是在途（away）：不算盈亏，浮亏照算。两小时还没对平，才当盈亏。
    known = bool(kept and last.get("still")) or any(k.startswith("REALIZED_PNL") for k in bills)
    # 上一笔亏损已核清，本笔只有盈利凭据却净扣款。保留未解释的差额等划转，不扣第二遍。
    if kept and last.get("prior_debit") and late and not bills and moved < 0 and sum(v for _, v in late.values()) > 0:
        known = True
    if known:
        away, owed = away + owed + moved - flow, F(0)
    elif kept and last.get("reduced") is False and owed and moved < min(flow, 0):
        # 早先平仓的钱还没对上，不能把随后每一笔提现都算成平仓亏损。
        away += moved - flow
    elif away:
        away, owed = away - flow, owed + moved
    else:
        owed += moved - flow
    since = end if moved > flow and away > 0 else since or end
    lost = away - spent if known or away else F(0)
    delta = away + owed - spent
    balanced = abs(delta) < F(1, 10 ** 6) and not (away and owed)
    prior = last.get("recheck") if last.get("held") == held and not moved and not flow else None
    # 后一期资金费不能对掉上一拍的欠额。钱包没动，后续交收也可能与尚未显示的划转相抵。
    if balanced and owed > 0 and moved == flow and bills and (pending := last.get("pending_nav")):
        point = next((p for p in reversed(pending["points"]) if F(p[2])), None)
        if point and all(ms > point[0] and k.startswith("FUNDING_FEE") for k, (ms, _) in bills.items()):
            balanced = False
            # 先按这笔钱等额划出的情形复核浮动，保留主账，等到账凭据。
            book["after_fee"] = F(point[1]) - spent
    assume = kept and owed < 0 and not (known or away or moved or flow)
    if (balanced or assume) and (pending := last.get("pending_nav")):
        # 等额往返也等流水。两小时后沿用现有认账时限，逐拍还原份额，不让一次旧余额永久锁住许可。
        gross = abs(moved) + sum(abs(F(point[2])) for point in pending["points"])
        transfers = [(r["ms"], F(r["amount"])) for r in ledger[pending["offset"]:] if r["ms"] >= born and F(r["amount"])]
        cashflows = [v for _, v in transfers]
        confirmed = sum(map(abs, cashflows))
        # 采样期间的划转可能下一拍才到账。两拍都夹有交收时，等明细齐了再分。
        if assume and confirmed:
            for r in ledger[pending["offset"]:]:
                for i, before in pending.get("balance_windows", {}).items():
                    j = int(i)
                    if before <= r["ms"] <= pending["points"][j][0] and all(
                            F(p[2]) != F(r["amount"]) for p in pending["points"][j:j+2]):
                        assume = False
        gap = gross - confirmed - sum(abs(v) for _, v in bills.values())
        # 连续减仓时，先增后减的余额可能夹着划转。流水未齐，照每拍权益判线，
        # 不把暂时的高点计进主账，也不让净扣款把对账游标推过尚未收到的划转。
        if assume and confirmed and any(t < pending.get("before_ms", 0) for t, _ in transfers):
            assume = False
        if assume and not confirmed and gap > abs(delta):
            if last.get("reduced") and any(prev for _, prev in pending.get("windows", {}).values()):
                book["mixed"] = True
            assume = False
        # 照旧认亏损。连续减仓的扣款若混有迟到的划转，只在同一余额上复核那段交收。
        if assume and not confirmed and "before_ms" in pending:
            book["late_cut"] = dict(pending, top=last.get("late_cut", {}).get("high", last["peak"]), until=end)
        if assume and not confirmed and any(prev for _, prev in pending.get("windows", {}).values()):
            book["recheck"] = dict(pending, base=base, end=end, owed=str(owed), paid=paid)
        balanced = balanced and gap < F(1, 10 ** 6)
        # 一笔划转只能对应一次余额变化。多次减仓的盈亏可能相抵，合计恰巧相等也要等明细。
        if balanced and not bills and len(cashflows) == 1:
            stamp, amount = transfers[0]
            balanced = amount == moved or any(stamp <= t and amount == F(v) for t, _, v in pending["points"])
            if not balanced and stamp > pending["points"][0][0]:
                book["mixed"] = True
        if not balanced and not confirmed and spent < 0 and not moved:
            # 总扣款已有交收证明，期间的明细还不齐。只复核最后这个已对平余额对应的低点。
            # 一旦有划转，份额就不同，不能拿旧份额去比。
            for _, raw, change in reversed(pending["points"]):
                if 5 * F(raw) <= 4 * F(last["peak"]) * F(pending["shares"]):
                    book["touch"] = True
                    break
                if F(change): break
    if prior and end-prior["end"] <= 7200000:
        book["recheck"] = prior
    charges = [(ms, amount, k) for k, (ms, amount) in bills.items()]
    if balanced or end - since > 7200000 or assume:
        # 只有交收改变净值。没有回执的减仓亏损和两小时仍未对平的扣款继续算亏。
        if delta < 0 or abs(delta) < F(1, 10 ** 6) and delta:
            charges.append((end, delta, ""))
        if assume or end - since > 7200000: book["closes"] = []
        book.pop("deferred", None)
        book.pop("debits_only", None)
        # 上一笔核平不代表这笔减仓也已交收。保留尚未核清的区间，已付的编号照旧去重。
        own = any(k.startswith("REALIZED_PNL") and t > prior_start for k, (t, _) in bills.items())
        unsettled = not kept and not flow and bills and not own and (
            older or moved < 0 or moved and last.get("sure") and last.get("reduced") or not moved and last.get("pending_nav"))
        if (unsettled and moved < 0 and last.get("reduced") and (prior_batch := last.get("pending_nav"))
                and len(prior_batch["points"]) == 1 and "before_ms" in prior_batch
                and all(t > prior_batch["before_ms"] for t, _ in bills.values())):
            book["prior_debit"] = True
        # 划转补报只核清了先前的余额。本拍减仓还没有扣款，留下它的交收起点。
        if not kept and flow and not moved and not bills and last.get("pending_nav"):
            book["deferred"] = prior_start
        elif late.keys() - bills.keys() and not flow:
            book["deferred"] = last["deferred"]
        elif unsettled:
            book["deferred"] = prior_start
        elif kept and last.get("reduced") and not flow and bills and moved and not own:
            book["deferred"] = base
        elif deferred and not (moved or flow or bills) and (not last.get("still") or not kept and last.get("reduced")):
            book["deferred"] = last["deferred"]
        elif kept and last.get("reduced") and (pending := last.get("pending_nav")) and not moved and bills:
            if len(points := pending["points"]) >= 2 and all(t <= points[-2][0] for t, _ in bills.values()):
                book["deferred"] = points[-2][0]
        if ("deferred" in book and book["deferred"] == last.get("deferred")
                and (last.get("debits_only") or last.get("still") and not moved and not bills)):
            book["debits_only"] = True
        # 同拍可能有多张成交。下次核对从上次读余额之前算，已核过的编号不再入账。
        if not kept and not flow and bills and "deferred" not in book:
            book.update(deferred=prior_start, debits_only=True)
        # 只有上一笔已证实分批延迟到账且紧接着又减仓，才把未完的交收窗口延续一拍。
        # 普通平仓后隔两拍发生的扣款可能是另行划出，凭据不足先停增险。
        if kept and older and moved and not flow:
            book["split_receipt"] = True
        if last.get("split_receipt") and not (kept or flow or moved or bills):
            book["split_close"] = True
        accounted = any(k.startswith("REALIZED_PNL") and t > opened[-1][0] for k, (t, _) in bills.items()) if opened else own
        outstanding = last.get("reduced") and not flow and not accounted and (older or
            last.get("split_close") and not moved and not bills and not last.get("still") and last.get("sure"))
        still = not outstanding if kept else known and not (unsettled and (older or moved))
        return max(lost, F(0)) * (end - since > 7200000), True, dict(book, still=still, sure=True,
            away=("0", "0"), owed="0", paid=[*paid, *bills][-200:], charges=charges)
    return lost, known, dict(
        book, charges=charges, still=known, sure=False, away=(str(away), str(since)), owed=str(owed), paid=paid, base=base)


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


def highest(nav):
    # 两次减仓夹有待核划转时，判线还要看复核期间落盘的高点。
    return max(F(nav["peak"]), F(nav.get("recheck", {}).get("high", 0)), F(nav.get("late_cut", {}).get("high", 0)))


def sample(exchange, old, *line, proof=None):
    # 给了 line，流水查不到、账户换了保证金模式或旧账太旧时，就从它接着只比 20% 线，标 blind：不写账，不发许可。
    start = int(exchange.fapiPublicGetTime()["serverTime"])
    balance = exchange.fapiPrivateV2GetAccount()
    end = int(exchange.fapiPublicGetTime()["serverTime"])
    try: nav = settle(exchange, old, start, balance, end, proof=proof)
    except Exception:
        if not line: raise
        return dict(settle(exchange, *line, start, balance, end, blind=True), blind=True)
    if not line or not old or nav["sure"] or nav["locked"]: return nav
    # 未核扣款可能是划出，也可能是资金费。按交收算已到线，或减仓前还有待核款，补读一次同一时段。
    pending = old.get("pending_nav")
    debit = F(nav["wallet"]) < F(old.get("wallet", nav["wallet"]))
    new_flow = pending and nav["ledger"] != old["ledger"]
    # 迟到的划转会改份额。原始权益也拿来判断要不要补查，不用它代替净值落锁。
    at_line = False
    equity = F(balance["totalMarginBalance"])
    points = pending["points"] if pending else []
    if debit or new_flow or (points and equity < F(points[-1][1])):
        raw = (F(v) for k in ("pending_nav", "late_cut", "recheck") for _, v, _ in old.get(k, {}).get("points", ()))
        top = max(highest(old) * F(old["shares"]), max(raw, default=0))
        just_crossed = points and 5 * F(points[-1][1]) > 4 * top
        at_line = (debit or new_flow or just_crossed) and 5 * equity <= 4 * top
    if (nav["reduced"] and pending) or at_line:
        timeout, exchange.timeout = exchange.timeout, 1000
        try:
            check = settle(exchange, old, start, balance, end)
            if check["locked"] or check["sure"]: return check
        except Exception: pass
        finally: exchange.timeout = timeout
    return nav


def price(shares, previous, equity, deposit, withdrawal):
    before = (equity - deposit - withdrawal) / shares
    # 两端估算，划入取低、划出取高。净划转前已耗尽时直接锁，不用零作分母。
    if before <= 0 or previous <= 0: return shares, before
    shares += deposit / min(previous, before) + withdrawal / max(previous, before)
    if shares <= 0: raise ValueError
    return shares, equity / shares


def record(last, start, end, wallet, raw, reduced):
    # 划转和交收可能抵消，只按钱包分段会把划转记到变价之前。保留未对平的变动点，
    # 没变的连续读数并作一条。复读和写盘失败还得从原账起算，不改 last。
    pending = last.get("pending_nav", dict(shares=last["shares"], value=last["value"],
                                           offset=len(last["ledger"]), points=[]))
    if not pending["points"] and last.get("sure"):
        pending = dict(pending, before_ms=last["ms"])
    points = list(pending["points"])
    moved = wallet - F(last["wallet"])
    # 旧主线的在途余额可能已含部分交收。接上金额，权益只用实际读数，不从净值倒推。
    if not points and not last.get("sure", True):
        moved += F(last["away"][0]) + F(last["owed"])
    # 首两次减仓不能折成一条，否则会把两笔待核的交收当成一笔。
    if points and not (reduced and len(points)==1) and not moved and not F(points[-1][2]) and F(points[-1][1]) == raw:
        _, _, moved = points.pop()
    points.append([end, str(raw), str(moved)])
    # 成交恰好发生在余额读完、结束时间读回之前，不能把下一拍才见到的平仓记到前一拍。
    windows = dict(pending.get("windows", {}))
    if reduced and len(points) > 1 and "start" in pending:
        windows[str(len(points)-2)] = [pending["start"], last.get("reduced", False)]
    balance_windows = dict(pending.get("balance_windows", {}))
    if moved and len(points) > 1 and "start" in pending:
        balance_windows[str(len(points)-2)] = pending["start"]
    return dict(pending, points=points, start=start, windows=windows, balance_windows=balance_windows)


def reprice(pending, charges, peak, wallet, ledger, born, provisional=False, reviewing=False, exact=False):
    # 流水能早到也能晚到。以余额变动为准，扣掉对应时刻的交收，剩下的才是这一拍实际进出的钱。
    shares, value = F(pending["shares"]), F(pending["value"])
    points = pending["points"]
    # 只有交收、没有划转时，入账时刻不一定是扣款时刻。逐拍的份额不变。
    flows = [F(p[2]) for p in points]
    last_bill = [0] * len(points)
    transfers = [F(0)] * len(points)
    records = [[] for _ in points]
    for row in ledger[pending["offset"]:]:
        if row["ms"] >= born:
            i = next(i for i, p in enumerate(points) if p[0] >= row["ms"])
            transfers[i] += F(row["amount"])
            if F(row["amount"]): records[i].append(row)
    # 没有划转且余额都已认作交收，待核期间的每一拍都沿用原份额。
    if (charges and not provisional and not any(records) and sum(flows) == sum(c[1] for c in charges)
            and sum(map(abs, flows)) <= sum(abs(c[1]) for c in charges)):
        flows, charges = [F(0)] * len(points), ()
    closes, missing = set(), F(0)
    for ms, amount, kind in sorted(charges, key=lambda c: c[2].startswith("FUNDING_FEE")):
        if not kind:
            missing += amount
            continue
        i = next(i for i, p in enumerate(points) if p[0] >= ms)
        window = pending.get("windows", {}).get(str(i))
        if window and window[0] <= ms and kind.startswith(("REALIZED_PNL", "COMMISSION")):
            if not window[1] or flows[i] - transfers[i] != amount and flows[i+1] - transfers[i+1] == amount:
                i += 1
        # 记账时钱包可能尚未动。已由划转配平的拍次不能再扣一次。
        if flows[i] == transfers[i]:
            i = next((j for j in range(i+1, len(points)) if flows[j] != transfers[j]), i)
        elif provisional and kind.startswith("FUNDING_FEE") and flows[i] - transfers[i] != amount:
            return None
        flows[i] -= amount
        last_bill[i] = max(last_bill[i], ms)
        if kind.startswith("REALIZED_PNL"): closes.add(i)
    # 余额取完到读回结束时刻之间的划转，看前后两拍扣除已知交收后的实际变化。
    for key, before in pending.get("balance_windows", {}).items():
        i = int(key)
        for row in records[i][:]:
            amount = F(row["amount"])
            if before <= row["ms"] and flows[i] != transfers[i] and flows[i+1] - transfers[i+1] == amount:
                records[i].remove(row)
                records[i+1].append(row)
                transfers[i] -= amount
                transfers[i+1] += amount
    if exact and flows != transfers: return None
    # 连续减仓可能先盈后亏。减仓期的余额变动能逐笔对上划转与交收总额，就沿用实际划转。
    if (missing or charges and not any(k for _, _, k in charges)) and sum(flows) - sum(transfers) == missing:
        flows, missing = transfers, F(0)
    for i, flow in enumerate(flows):
        if not missing: break
        rest = flow - transfers[i]
        if missing * rest > 0:
            debit = max(rest, missing) if missing < 0 else min(rest, missing)
            flows[i] -= debit
            missing -= debit
    # 每次余额变动都有对应的平仓回执，而已报的划入仍解释不了余额，另一笔划转可能还在路上。
    partial = (reviewing and "high" in pending and sum(transfers) > 0
               and all(i in closes for i, point in enumerate(points) if F(point[2])))
    crossed = False
    cash = wallet - sum(F(point[2]) for point in points)
    for i, (_, equity, moved) in enumerate(points):
        flow, bill, rows = flows[i], last_bill[i], records[i]
        equity, moved = F(equity), F(moved)
        cash += moved
        # 两端都无浮动才按交收后净值换份额。同刻入金沿用先交收，提现跟平仓同刻仍取两端。
        ordered = (flow >= 0 and i not in closes or bill and flow == transfers[i]
                   and all(r["ms"] > bill or r["ms"] == bill and (i not in closes or F(r["amount"]) > 0) for r in rows))
        if ordered and equity == cash and equity - moved == shares * value:
            value = (equity - flow) / shares
        # 流水和实际变动对上时，划入划出沿用即时读回时的两个价格，不相抵。
        withdrawal = sum(min(0, F(r["amount"])) for r in rows) if flow == transfers[i] else min(flow, 0)
        shares, value = price(shares, value, equity, flow - withdrawal, withdrawal)
        peak = max(peak, value)
        # 只收到部分划转时，之前已经判过的中间读数等份额对平才追判。原减仓和当前读数照常判线。
        if not partial or points[i][0] <= pending["end"] or i == len(points)-1:
            crossed |= 5 * value <= 4 * peak
    return shares, value, peak, crossed


def check_flows(cut, book, receipts, ledger, wallet, born, end, late, crossed):
    # 先看到第二笔划转时，不能用它改第一笔的份额。没有减仓或交收的余额变化先按划转比线，
    # 只在本次复核的临时账上算，不能写进真实划转流水。
    rows = ledger[cut["offset"]:]
    shadow = list(ledger)
    # 减仓时钱包没变，后来一笔入金夹着亏损。两张回执都到了，按原来每拍的权益复核，不发许可。
    if (not book["sure"] and len(rows) == 1 and rows[0]["ms"] > cut["until"] and F(rows[0]["amount"]) > 0
            and any(t <= cut["until"] and k == "REALIZED_PNL" and v < 0 for t, v, k in receipts.values())):
        proof = reprice(cut, sorted(receipts.values()), F(cut["top"]), wallet, ledger, born, provisional=True, exact=True)
        if proof and proof[-1]: return True
    # 已经逐笔核平的余额不能再假作划转。先减仓、后一拍才动钱包的扣款也要留给交收。
    if book["sure"]:
        cut["verified"] = end
    since = max(cut["until"], cut.get("verified", 0))
    for i, (t, _, change) in enumerate(cut["points"]):
        if not i or t <= since or not F(change) or str(i-1) in cut.get("windows", {}): continue
        earlier = cut["points"][i-1][0]
        if i >= 2 and str(i-2) in cut.get("windows", {}):
            # 刚平仓也可能打平后另有一笔划出。上一拍的交收能对上此次扣款才按交收判。
            settled = sum(v for ts, v, k in receipts.values() if cut["points"][i-2][0] < ts <= earlier and k in ("REALIZED_PNL", "COMMISSION"))
            if settled == F(change):
                if not F(cut["points"][i-1][2]): continue
                # 上拍入账是否含划转不影响从上拍到这拍的跌幅。扣款与交收精确一致才用这两个读数。
                if (not rows and settled < 0 and F(cut["points"][i-1][2]) > 0
                        and 5 * F(cut["points"][i][1]) <= 4 * F(cut["points"][i-1][1])): return True
                # 连续分批成交，前一笔也在扣钱。交收逐拍对齐且仍触线，不能把扣款再当成划出。
                if not rows and settled < 0:
                    proof = reprice(cut, sorted(receipts.values()), F(cut["top"]), wallet, ledger, born,
                                    provisional=True, exact=True)
                    if proof and proof[-1]: return True
        if any(earlier < r["ms"] <= t for r in rows): continue
        if any(earlier < ts <= t for ts, _, _ in receipts.values()): continue
        # 减仓后才到钱包的净盈利，成交和佣金已经对平时不再假作入金。整点资金费可能先于划转报到。
        if i == 1 and not F(cut["points"][0][2]) and F(change) > 0:
            fills = [(v, k) for ts, v, k in receipts.values() if ts <= earlier and k in ("REALIZED_PNL", "COMMISSION")]
            if any(k == "REALIZED_PNL" for _, k in fills) and sum(v for v, _ in fills) == F(change): continue
        shadow.append(dict(ms=t, amount=change))
    if len(shadow) == len(ledger) and (not late or book.get("recheck")): return crossed
    # 已核平的划转以余额实际变化为准。流水早一拍，不能在之后补判时拿划出前的权益抬峰。
    for i, (t, _, change) in enumerate(cut["points"]):
        if not i or t > since or not F(change) or F(cut["points"][i-1][2]): continue
        lo = cut["points"][i-2][0] if i > 1 else cut["before_ms"]
        part = [j for j in range(cut["offset"], len(ledger)) if lo < ledger[j]["ms"] <= t and F(ledger[j]["amount"])]
        if len(part) == 1 and F(ledger[part[0]]["amount"]) == F(change):
            shadow[part[0]] = dict(ledger[part[0]], ms=t)
    flows = shadow[cut["offset"]:]
    gap = sum(F(m) for _, _, m in cut["points"]) - sum(F(r["amount"]) for r in flows)
    check = reprice(cut, [(end, gap, "")], F(cut["top"]), wallet, shadow, born)[-1]
    if not book.get("recheck"): crossed &= check
    if any(F(r["amount"]) and r["ms"] > cut["until"] for r in flows): crossed |= check
    return crossed


def settle(exchange, old, start, balance, end, blind=False, proof=None):
    if balance["multiAssetsMargin"] is not False and not blind or end < start:
        raise ValueError
    equity, wallet = F(balance["totalMarginBalance"]), F(balance["totalWalletBalance"])
    held, conflicts = holdings(balance["positions"])
    # 初始资金已经包含在首次权益，只对之后的外部划转改变份额。
    last = old or {}
    # 旧版只记未对平的合计。补上已发生的余额变动，避免把交收再当成一次划转。
    if not last.get("sure", True) and "pending_nav" not in last:
        change = F(last["owed"])
        if change and not F(last["away"][0]):
            raw = F(last["shares"]) * F(last["value"])
            last = dict(last, pending_nav=dict(shares=last["shares"], value=last["value"],
                        offset=len(last["ledger"]), points=[[last["ms"], str(raw), str(change)]]))
    cursor = old["ms"] + 1 if old else start
    born = last.get("born", cursor)
    stamp = datetime.fromtimestamp(end / 1000, UTC)
    y, m = stamp.year - (stamp.month <= 3), (stamp.month - 4) % 12 + 1
    earliest = stamp.replace(year=y, month=m, day=min(stamp.day, monthrange(y, m)[1]))
    if cursor > start:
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
    if (prior := last.get("recheck")) and held == last["held"] and wallet == F(last["wallet"]) and (inflow or outflow):
        after = prior.get("after", prior["base"])
        if end-prior["end"] <= 7200000 and all(after < r["ms"] <= prior["end"] for r in ledger[len(last["ledger"]):]):
            last = dict(last, pending_nav=prior, owed=prior["owed"], base=prior["base"], paid=prior["paid"])
            last.pop("recheck")
    lost, trusted, book = adrift(last, wallet, held, end) if blind else reconcile(exchange, last, wallet, held, inflow + outflow, start, end, born, ledger, proof)
    book["start"] = start
    book["reduced"] = not whole(last, held)
    if last.get("reduced") and F(book["owed"]): book["settling"] = True
    shares = F(last["shares"]) if old else equity
    if shares <= 0: raise ValueError
    peak = F(last["peak"]) if old else F(1)
    if last.get("late_cut"):
        peak = max(peak, F(last["late_cut"].get("high", peak)))
    if last.get("recheck") and not book.get("recheck"):
        # 复核期结束且没有对应的迟报划转，期间的高点转为正式峰值。
        peak = max(peak, F(last["recheck"].get("high", peak)))
    previous = F(last["value"]) if old else F(1)
    charges = book.pop("charges", ())
    touched, crossed = book.pop("touch", False), False
    closing = any(k.startswith("REALIZED_PNL") for _, _, k in charges)
    if old and ("pending_nav" in last or not book["sure"] or charges and outflow and not inflow or closing and inflow):
        pending = record(last, start, end, wallet, equity, book["reduced"])
    else: pending = None
    # 只接同一余额上迟到的等额划出。余额再动就结束这一段。
    level = book.pop("after_fee", None)
    fee = pending.pop("late_fee", None) if pending else None
    if book.pop("mixed", False) or fee and not inflow and outflow == -F(fee) and F(last["wallet"]) == wallet:
        pending["end"] = end
    if level is not None and (book["reduced"] or "end" in pending):
        pending["end"] = end
    # 平仓交收正好解释先前的到账。后一拍余额没动却有划出，先按已知划转比线，不把同一笔钱再扣一次。
    if pending and closing and not book["sure"] and wallet == F(last["wallet"]) and held == last["held"]:
        rows = ledger[pending["offset"]:]
        movement = [(t, F(v)) for t, _, v in pending["points"] if F(v)]
        if len(rows) == len(movement) == 1 and F(rows[0]["amount"]) < 0 and movement[0][0] < rows[0]["ms"]:
            if movement[0][1] > 0 and movement[0][1] == sum(v for _, v, _ in charges):
                pending["end"] = end
    revisiting = pending and "end" in pending and not blind and not book["sure"] and all(
        not F(point[2]) for point in pending["points"] if point[0] > pending["end"])
    if pending and (book["sure"] or revisiting):
        if revisiting:
            # 迟到的划转按到账时的权益重算。余额未再动，交收还没齐也照常判线，许可继续停发。
            book["pending_nav"] = pending
            gap = sum(F(p[2]) for p in pending["points"]) - sum(F(r["amount"]) for r in ledger[pending["offset"]:])
            if level is not None: charges = []
            charges.append((end, gap - sum(c[1] for c in charges), ""))
        # 复核从原来的峰值出发，后来的新高不能让先前的低点触线。主账峰值只升不降。
        before = F(pending.get("prior_peak", peak))
        shares, value, high, crossed = reprice(pending, charges, before, wallet, ledger, born, reviewing=revisiting)
        if book["sure"]:
            peak = max(peak, high)
            # 平仓流水先到时，余额不动也可能混有同额入金和资金费。只接这一段内晚报的划转。
            if closing and F(last["wallet"]) == wallet and pending["offset"] == len(ledger) and F(last["owed"]) > 0:
                changed = [t for t, _, move in pending["points"] if F(move)]
                if len(changed) == 1:
                    book["recheck"] = dict(pending, prior_peak=str(before), after=changed[0], end=end,
                                           base=last["base"], owed=last["owed"], paid=last.get("paid", []))
    else:
        if book["sure"]: inflow += lost
        else: equity -= lost
        shares, value = price(shares, previous, equity, inflow, outflow)
        if pending:
            book["pending_nav"] = pending
            # 流水未齐，主账峰值不动。额外的浮盈回撤要按含在途资金的仓值比，
            # 否则入金后原仓赚了又吐回去，会把这段浮动全算在旧份额上。
            prior, high, mark = map(F, last.get("watch", (previous * F(last["shares"]), peak, previous)))
            raw = F(pending["points"][-1][1])
            # 只剔已知划转和未对平的钱。已确认的交收（尤其是止损成交）必须当拍计入。
            moved = inflow + outflow + lost - F(pending.get("unmatched", 0))
            pending["unmatched"] = str(lost)
            if prior > 0 and mark > 0:
                # 按本拍前后的净值换份额。划出后留下的权益已跌穿时，不等流水补齐。
                _, mark = price(prior / mark, mark, raw, max(moved, 0), min(moved, 0))
            # 连续减仓，已知划转足以解释钱包净变动，先到的一笔盈利不能把后一次实际扣款改判成提现。
            # 只按实际到账的拍次复核判线，不修改主账，不发许可。
            split = closing and lost < 0 and any(
                prev and F(pending["points"][int(i)+1][2]) == lost for i, (_, prev) in pending.get("windows", {}).items())
            if split: charges.append((end, lost, ""))
            if trusted and charges and len(pending["points"]) > 1 and (split or any(k.startswith("FUNDING_FEE") for _, _, k in charges)):
                if replay := reprice(pending, charges, peak, wallet, ledger, born, provisional=True):
                    if split and F(book["away"][0]):
                        # 净额还没对上，此次复核只补判触线，不能冲销仍在等回执的差额。
                        crossed |= replay[-1]
                    else:
                        _, mark, high, crossed = replay
                        if split: pending["unmatched"] = "0"
            if trusted:
                high = max(high, mark)
                value = mark
            crossed |= 5 * mark <= 4 * high and 5 * value <= 4 * high
            book["watch"] = [str(raw), str(high), str(mark)]
        elif trusted:
            peak = max(peak, value)
    if pending and not book["sure"]:
        # 交收未齐也要保留浮盈高点。余额扣款可能是划出，只用两种解释中较低的高点判线。
        raw = F(balance["totalMarginBalance"])
        moved = wallet - F(last["wallet"])
        high = pending.pop("unsettled_high", None)
        if inflow or outflow or raw - moved <= 0:
            high = None
        elif high is not None and moved < 0:
            # 本拍减仓，尚未看到平仓回执时按亏损判线。早先的交收不能解释本拍扣款。
            after = pending["points"][-2][0]
            now = [(v, k) for t, v, k in charges if k and t > after]
            if not book["reduced"] or any(k.startswith("REALIZED_PNL") for _, k in now):
                debit = min(moved - sum(v for v, _ in now), 0)
                if raw > 0: high = F(high) * raw / (raw - debit)
        elif level is not None and not revisiting and not moved and last.get("held") == held:
            pending["late_fee"] = book["owed"]
            high = max(level, F(high)) if high is not None else level
            for _, observed, move in reversed(pending["points"]):
                if F(move): break
                crossed |= 5 * F(observed) <= 4 * level
        # 末笔扣款逐分对上交收后，按不变的份额补判扣款前后这一段，不跨过其他钱包变动。
        if charges and not blind:
            points = pending["points"]
            i = next((j for j in range(len(points)-1, -1, -1) if F(points[j][2])), 0)
            if (i or "before_ms" in pending) and F(points[i][2]) < 0:
                low = points[i-1][0] if i else pending["before_ms"]
                at = points[i][0]
                start_at = next((j for j in range(i-1, -1, -1) if F(points[j][2])), 0)
                after = points[start_at][0] if i else low
                bills = sum(v for t, v, k in charges if low < t <= at and k)
                # 上拍只见减仓，余额这拍才扣。上一拍的平仓回执也要核，不能把它当划出。
                if i >= 2 and not F(points[i-1][2]) and str(i-2) in pending.get("windows", {}) and bills != F(points[i][2]):
                    bills += sum(v for t, v, k in charges if points[i-2][0] < t <= low and k.startswith(("REALIZED_PNL", "COMMISSION")))
                if bills == F(points[i][2]) and not any(
                        r["ms"] > after and F(r["amount"]) for r in ledger[pending["offset"]:]):
                    top = F(0) if i else F(pending["value"]) * F(pending["shares"])
                    for _, observed, _ in points[start_at:]:
                        top = max(top, F(observed))
                        crossed |= 5 * F(observed) <= 4 * top
        # 流水晚到转入复核时，把这段份额没再变过的高点接回来。以后再有交收也不能丢。
        if revisiting:
            high = max(F(high or 0), *(F(v) for t, v, _ in pending["points"] if t >= pending["end"]))
        if high is not None or F(book["owed"]) or F(book["away"][0]):
            top = max(raw, F(high)) if high is not None else raw
            pending["unsettled_high"] = str(top)
            crossed |= 5 * raw <= 4 * top
    # 先按平仓亏损认账后，原来的划转可能跨过又一次交收才报到。只复用交收查询已有的十分钟明细。
    receipts = book.pop("receipts", {})
    cut = book.get("late_cut", last.get("late_cut"))
    if (not blind and book["reduced"] and not charges and last.get("sure") and book["sure"]
            and F(last["wallet"]) == wallet and not (inflow or outflow)):
        cut = dict(shares=last["shares"], value=last["value"], points=[], offset=len(ledger),
                   top=last.get("late_cut", {}).get("high", last["peak"]), until=end, before_ms=last["ms"])
    if cut and cut["until"] == end and (older := last.get("late_cut")) and end - older["before_ms"] <= 600000:
        cut = dict(older, until=end)
    first = min((r["ms"] for r in ledger[cut["offset"]:] if F(r["amount"])), default=end+1) if cut else end+1
    late = cut and cut["before_ms"] < first <= cut["until"]
    if cut and not blind and end - cut["until"] <= 600000:
        cut = book["late_cut"] = record(dict(last, pending_nav=cut), start, end, wallet,
                                          F(balance["totalMarginBalance"]), book["reduced"])
        # 未核实的高点接着判线、落盘。划转还没分清时，不把它抬成不可撤回的峰值。
        # 减仓首拍还没有窗口。净扣款和新高同拍，可能有入金，先用待核高点判线。
        _, raw, change = cut["points"][0]
        new_high = F(change) < 0 and F(raw) > F(cut["top"]) * F(cut["shares"])
        if ("high" in cut or cut.get("windows") or late or new_high) and (not book.get("recheck") or "prior_peak" in book["recheck"]):
            cut["high"] = str(peak)
            crossed |= 5 * value <= 4 * peak
            peak = F(last["peak"])
        if end > cut["until"]:
            crossed = check_flows(cut, book, receipts, ledger, wallet, born, end, late, crossed)
        # 同次减仓分批扣款。前一笔已按余额认亏，再用整批交收从原份额核一次，不把它扣两次。
        split = (not book["sure"] and not ledger[cut["offset"]:] and len(receipts) > 1
                 and all(t <= cut["until"] and v <= 0 and k in ("REALIZED_PNL", "COMMISSION")
                         for t, v, k in receipts.values())
                 and sum(F(p[2]) for p in cut["points"]) == sum(v for _, v, _ in receipts.values()))
        if (late or split) and any(k == "REALIZED_PNL" for _, _, k in receipts.values()):
            replay = reprice(cut, list(receipts.values()), F(cut["top"]), wallet, ledger, born, exact=True)
            if replay:
                crossed |= replay[-1]
                # 同一余额仍走原来的复核。跨过新的交收，每一拍都能独立对平才接回主账。
                if "recheck" not in book:
                    shares, value, high, crossed = replay
                    peak = max(F(last["peak"]), high)
                    steady = book["sure"] and F(last["wallet"]) == wallet
                    book = dict(wallet=str(wallet), held=held, closes=book.get("closes", []), base=book["base"] if steady else start,
                                still=True, sure=True,
                                away=("0", "0"), owed="0", reduced=book["reduced"],
                                paid=list(dict.fromkeys([*book["paid"], *receipts]))[-200:])
                    # 原来的划转对平了，本拍的减仓扣款可能还没入账。只凭后续交收核实，不把划转当亏损。
                    if book["reduced"] and F(last["wallet"]) == wallet and not (inflow or outflow):
                        book["deferred"] = last.get("start", last["ms"])
    if review := book.get("recheck"):
        # 两次减仓只按余额先认亏时，份额还可能被迟报的划转改写。这期间照常比线、逐拍存盘。
        # 到单后按实际份额回放，不能拿尚未核实的高点反推早先触线，也不降低已确认的峰值。
        if review is last.get("recheck") or "prior_peak" not in review:
            review = book["recheck"] = record(dict(last, pending_nav=review), start, end, wallet, equity, False)
        if "prior_peak" not in review:
            high = max(peak, F(review.get("high", peak)))
            review["high"] = str(high)
            crossed |= 5 * value <= 4 * high
            peak = F(last["peak"])
    # 复核期间再平仓，不能拿后来的余额替换当时触线的权益。划转只认首读前的。
    if credit := last.get("credit_low"):
        waiting = set(credit["waiting"]) - set(book.pop("funded", []))
        flows = [r for r in ledger[credit["offset"]:] if F(r["amount"])]
        fees = credit.get("fees", {}) | book.pop("fees", {})
        # 交收已解释首读的钱包增量。按记账时刻查对相抵的划转，后到账的入金不改首读份额。
        ordered = sorted((r["ms"], F(r["amount"])) for r in flows if credit["after"] < r["ms"] <= credit["at"])
        rest = sum(map(F, fees.values()))
        confirmed = 0
        for i, (stamp, amount) in enumerate(ordered, 1):
            rest += amount
            if not rest and (i == len(ordered) or ordered[i][0] != stamp):
                confirmed = i
        # 只有剩余划转恰好等于之后的首次余额变化，才能把它从首读中分出来。
        changed = credit.get("change")
        if not changed and wallet != F(credit.get("wallet", wallet)):
            changed = (end, str(wallet - F(credit["wallet"])))
        if rest and (not changed or F(changed[1]) != rest):
            confirmed = 0
        cash = [amount for _, amount in ordered[:confirmed]]
        expired = end - credit["at"] > 7200000
        # 首次入账的份额未核清，暂存此后逐次下探的原始权益。划转可晚报，按实际时刻截断。
        until = min((r["ms"] for r in flows if r["ms"] > credit["at"]), default=end+1)
        if confirmed and rest: until = min(until, changed[0])
        lows = [(t, v) for t, v in credit.get("lows", ()) if t < until]
        observed = F(balance["totalMarginBalance"])
        if end < until and observed < F(lows[-1][1] if lows else credit["low"]):
            lows.append((end, str(observed)))
        # 多仓的整点费用可能一收一付。只见一组时不能断言另一笔划转不存在。
        if cash and (not waiting and book["sure"] or expired):
            units, first = price(F(credit["units"]), F(credit["mark"]), F(credit["low"]),
                                 sum(max(0, x) for x in cash), sum(min(0, x) for x in cash))
            if lows: first = min(first, F(lows[-1][1]) / units)
            crossed |= 5 * first <= 4 * F(credit["top"])
            if book["sure"] and len(flows) == len(cash):
                shares, value = units, equity / units
                peak = max(peak, value)
        if not expired and (waiting or not ordered or not book["sure"]):
            book.update(credit_low=dict(credit, waiting=sorted(waiting), lows=lows, fees=fees, change=changed), sure=False)
    return dict(shares=str(shares), value=str(value), peak=str(peak),
                locked=bool(old and old["locked"]) or touched or crossed or 5 * value <= 4 * peak,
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
