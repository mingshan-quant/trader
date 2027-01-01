"""原生缺口：MaxDrawdown 只看平仓且会到期，不管出入金。按单资产账户含浮盈亏权益算份额。"""
import json, os, tempfile
from hashlib import sha256
from pathlib import Path
from calendar import monthrange
from datetime import UTC, datetime
from fractions import Fraction as F

# USDⓈ-M /fapi/v1/income。只把明确的划转类型从交收中剔除。
TRANSFERS = {"TRANSFER", "INTERNAL_TRANSFER", "CROSS_COLLATERAL_TRANSFER", "STRATEGY_UMFUTURES_TRANSFER"}
NAV_KEYS = ("shares", "value", "peak")

def income(exchange, start, end):
    rows = []
    while True:
        page = exchange.fapiPrivateGetIncome(dict(startTime=start, endTime=end, limit=1000))
        if not isinstance(page, list) or len(page) > 1000: raise ValueError
        rows.extend(page)
        if len(page) < 1000: return rows
        # 末毫秒整组重取，划转和交收各自按编号去重。时间不前进就不能确认取全。
        first, last = int(page[0]["time"]), int(page[-1]["time"])
        if start <= first < last <= end: start = last
        elif start <= last < first <= end: end = last
        else: raise ValueError

def later_withdrawals(last, moves):
    """旧划转若有，须核平先前差额。之后的转出按看到它时的权益计份。"""
    if not moves or not last.get("away") or F(last.get("owed", 0)): return False
    away, since = map(F, last["away"])
    # 上拍钱包已经包含的变动不能当成本拍新转出。差额起点可能早于第二笔划转。
    if not away or any(F(r["amount"]) >= 0 or since < r["ms"] <= last.get("ms", since) for r in moves): return False
    prior = [F(r["amount"]) for r in moves if r["ms"] <= since]
    return len(prior) < len(moves) and (not prior or sum(prior) == away)

def pending_quote(last, moves):
    return last["away"], last["shares"], last["value"], str(sum(F(r["amount"]) for r in moves))

def posted_credit(last, moves, held, wallet):
    # 只对先前观测间已核出的入金恢复当时的计份，再接后一次转出。
    amount, left, right, raw, units, before = last["credit_quote"]
    terms, credit = last.get("pending_quote"), moves[0]
    if (not left < credit["ms"] < right or F(credit["amount"]) != F(amount) or any(r["ms"] <= right or F(r["amount"]) >= 0 for r in moves[1:])): return None
    shares, value = price(F(units), F(before), F(raw), F(amount), 0)
    prior = dict(away=("0", str(right)))
    if terms:
        if (len(moves) != 1 or last["held"] != held or F(last["wallet"]) != wallet or "pending_equity" not in last or F(terms[0][0]) != F(amount)): return None
        prior.update(pending_quote=(prior["away"], str(shares), str(value), terms[-1]), pending_offset="0")
        shares, value = price(shares, value, F(last["pending_equity"]), 0, F(terms[-1]))
    elif (len(moves) == 1 or not last.get("still") or last["held"] == held or F(last["away"][0]) != F(amount) or F(last.get("owed", 0))): return None
    return dict(last, shares=str(shares), value=str(value), **prior)

def settled_entry(last, book, ledger, held, wallet, start, equity):
    """先见余额后见原号。转入之前的差额确有原号，且两笔可分别落到已采样时段，才重算。"""
    first, credit = last.get("first_cash"), last.get("next_cash")
    if not first: return
    left, middle, raw, delta, units, quote, n, balance = first
    moves = ledger[n:]
    if not credit:
        if not any(middle < r["ms"] < start and F(r["amount"]) > 0 for r in moves): return
        credit = start, str(equity), str(wallet)
    elif held != last["held"] or F(last["wallet"]) != wallet: return
    right, second, cash = credit
    if not book["sure"]: return book.update(first_cash=first, next_cash=credit)
    if len(moves) != 2 or F(cash) != wallet: return
    a, b = sorted(moves, key=lambda r: r["ms"])
    if (not left < a["ms"] < middle < b["ms"] < right or F(a["amount"]) != F(delta)
            or F(b["amount"]) <= 0 or wallet - F(balance) == F(b["amount"])): return
    if not any(k.startswith("REALIZED_PNL") and k not in last.get("paid", ()) for k in book.get("paid", ())): return
    x, q = price(F(units), F(quote), F(raw), max(0, F(delta)), min(0, F(delta)))
    y, r = price(x, q, F(second), F(b["amount"]), 0)
    return y, r, max(q, r)

def transfer_id(row):
    key = str(row["tranId"])
    return key if row["incomeType"] == "TRANSFER" else row["incomeType"] + ":" + key

def reconcile(exchange, last, wallet, held, kept, flow, start, end, born, begin, rows, moves, seen, beat):
    """从上次对平起，钱包的变动应当等于划转加交收（资金费、手续费、已实现盈亏、返佣）。划转改份额，交收算盈亏。"""
    moved = wallet - F(last.get("wallet", wallet))
    (away, since), owed = map(F, last.get("away", (0, 0))), F(last.get("owed", 0))
    base, paid, bills = last.get("base", last.get("ms", end)), last.get("paid", []), {}
    # 钱包没变过，之后记账的交收就一定还没扣，所以没动静时对平时刻不往前推。
    book = dict(wallet=str(wallet), held=held, base=end if moved or away or owed else max(base, end - 600000))
    if away or owed or moved != flow or not kept:
        try:  # 资金费按整点记账、稍后才扣，所以往回多看十分钟。编号用过就不再用。
            since_ms = max(base - 600000, born)
            # 多页已齐且覆盖对账区间时，交收直接复用，避免重复翻页。
            if len(rows) < 1000 or begin > since_ms: rows = income(exchange, since_ms, start)
            bills = {k: (int(r["time"]), F(r["income"])) for r in rows if since_ms <= int(r["time"]) <= start
                if (k := r["incomeType"] + str(r["tranId"])) not in paid and r["incomeType"] not in TRANSFERS and r["asset"] == "USDT"
                and (int(r["time"]) > base or k.startswith("FUNDING_FEE"))}
            if beat is not None and any(not (prior := seen.get(transfer_id(r))) or prior["ms"] != int(r["time"])
                    or F(prior["amount"]) != F(r["income"]) for r in rows if r["incomeType"] in TRANSFERS
                    and r["asset"] == "USDT" and born <= int(r["time"]) <= start and F(r["income"])): beat["unposted"] = True
        except Exception: pass  # 查不到就当没对平，不能挡住全停
    spent = sum(r[1] for r in bills.values())
    # 减仓才会把盈亏结进钱包。盈亏流水没到，变动当拍先算盈亏（owed），真亏不等流水；之后钱包不再变，就此认账。
    # 除此以外对不上的，不论多少都是在途（away）：不算盈亏，浮亏照算。两小时还没对平，才当盈亏。
    known = bool(kept and last.get("still")) or any(k.startswith("REALIZED_PNL") for k in bills)
    if (last.get("pending_quote") and not known and not moves and not moved and held == last["held"] and end - since <= 7200000):
        # 同一份额等交收，钱包没变不能替代回执。保留首拍权益，后续照实判线。
        return (away - spent if away else F(0)), False, dict(book, base=base, still=False, sure=False, paid=paid, owed=str(owed), away=(str(away), str(since))), ()
    if known: away, owed = away + owed + moved - flow, F(0)
    elif not kept and away and later_withdrawals(last, moves):
        # 转出按本拍权益计份，旧差额留待交收核实，不拿转出再抵一次。
        owed += moved - flow
        book["pending_quote"] = pending_quote(last, moves)
        if any(r["ms"] <= since for r in moves): away, owed = F(0), owed + away
    elif away:
        # 平仓交收还在途，本拍另有新转出且与钱包变动相符，不要再冲抵先前的入金。
        if not (kept and owed and away > 0 and moved == flow < 0 and all(r["ms"] > last["ms"] and F(r["amount"]) < 0 for r in moves)):
            away, owed = away - flow, owed + moved
    else: owed += moved - flow
    since = end if moved > flow and away > 0 else since or end
    lost = away - spent if known or away else F(0)
    if (abs(away + owed - spent) < F(1, 10 ** 6) and not (away and owed) or end - since > 7200000 or kept and not (known or away or moved or flow)):
        return max(lost, F(0)) * (end - since > 7200000), True, dict(book, still=known or kept, sure=True, away=("0", "0"), owed="0", paid=[*paid, *bills][-200:]), bills.values()
    return lost, known, dict(book, still=known, sure=False, away=(str(away), str(since)), owed=str(owed), paid=paid, base=base), bills.values()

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

def price(shares, previous, equity, inflow, outflow):
    before = (equity - inflow - outflow) / shares
    # 两端估算，划入取低、划出取高。净划转前已耗尽时直接锁，不用零作分母。
    if before <= 0: return shares, before
    if previous <= 0: previous = before  # 待核时扣过在途钱，上一价可能不是正数
    shares += inflow / min(previous, before) + outflow / max(previous, before)
    if shares <= 0: raise ValueError
    return shares, equity / shares

def arrivals(late, moves, bills, sure, side):
    """钱包先变、回执后到的划转，按钱包变的那一拍计份，不拿回执到时的权益定价。没回执的差额先当划转，side 是把分不清的进账（1）或出账（-1）改当盈亏。"""
    (shares, value, peak), left, gaps = map(F, late["base"]), 0, []
    for n, (delta, right, known, cut, *quotes) in enumerate(late["rows"]):
        first, high, end = map(F, quotes)
        flows = [(k in known, q) for k, ms, q in moves if left < ms <= right]
        gap = F(delta) - sum(q for ms, q in bills if left < ms <= right) - sum(q for _, q in flows)
        if abs(gap) < F(1, 10 ** 6): gap = F(0)
        gaps.append(F(0) if cut else gap)
        # 前一笔还没核清又变了钱包，差额可能是盈亏。同拍减了仓的（cut），和原来的算法一样先算盈亏，对平了就认。当拍就有回执的照常计份。晚到的按扣掉它以后的净值计份，不改变这一拍的净值。
        rest = sum(q for seen, q in flows if not seen) + (F(0) if gap * side > 0 and (n or cut) or cut and (sure or not side) else gap)
        cash = [sum(q for seen, q in flows if seen and q * way > 0) for way in (1, -1)]
        if first - rest <= max(F(0), sum(cash)): raise ValueError  # 划转前已经不剩，交给原来的算法直接锁
        shares = price(shares, value, first - rest, *cash)[0] * first / (first - rest)
        peak, value, left = max(peak, high / shares), end / shares, right
    return (shares, value, peak), gaps

def first_seen(old, book, ledger, bills, wallet, equity, end, reduced):
    """记下钱包先变的各拍权益。回执下一拍到，扣除划转后仍是原权益，就按钱包变化时的权益计份。"""
    late = old.get("late", {})
    moved, owed = wallet - F(late.get("wallet", old.get("wallet", wallet))), F(book["owed"]) != 0
    if "part" not in late and (owed or {"pending_quote", "credit_quote", "first_cash"} & (old.keys() | book.keys())): return
    if "rows" in late:
        if late["seen"] != [old[k] for k in NAV_KEYS]: return
    elif moved and not book["sure"] and "wallet" in old and (old.get("sure") or old.get("base") == old["ms"]):
        late = dict(base=[old[k] for k in NAV_KEYS], n=len(old["ledger"]), rows=[])
    else: return
    moves = [(r["id"], r["ms"], F(r["amount"])) for r in ledger[late["n"]:] if r["ms"] >= old.get("born", old["ms"] + 1)]
    cut = "part" in late and not book["sure"] and reduced  # 分批回执期间，只按相邻两拍的仓量判断减仓。
    *rows, (*row, high, _) = [*late["rows"], *[[str(moved), end, [r[0] for r in moves], cut, *[str(equity)] * 3]] * bool(moved)]
    late = {k: late[k] for k in ("base", "n", "part", "reduced") if k in late} | dict(rows=[*rows, [*row, str(max(F(high), equity)), str(equity)]])
    try: (exact, gaps), *ends = [arrivals(late, moves, bills, book["sure"], side) for side in (0, 1, -1)]
    except (ValueError, ZeroDivisionError): return
    if book["sure"] and (gaps[0] < 0 or any(gaps[1:])): return
    if book["sure"] and "part" not in late and not rows and row[1] == old["ms"]:
        if F(row[4]) - F(row[0]) != F(late["base"][0]) * F(late["base"][1]): return
    best, worst = (5 * v <= 4 * max(top, F(old["peak"])) for (_, v, top), _ in ends)
    return late, exact, min(exact[2], *(e[0][2] for e in ends)) if best == worst else F(old["peak"]), best if best == worst else None

def sample(exchange, old, *, observed=None, watch=False, line=False, beat=None, history_ms=None):
    start = int(exchange.fapiPublicGetTime()["serverTime"])
    balance = exchange.fapiPrivateV2GetAccount()
    end = int(exchange.fapiPublicGetTime()["serverTime"])
    if beat is not None: beat.update(observed=start, balance=balance)
    if balance["multiAssetsMargin"] is not False or end < start: raise ValueError
    equity, wallet = F(balance["totalMarginBalance"]), F(balance["totalWalletBalance"])
    held, conflicts = holdings(balance["positions"])
    # 初始资金已经包含在首次权益，只对之后的外部划转改变份额。
    # 只有守护在断档时读临时判线。正式续账和解除仍须证明旧账能接上。
    parent = old if watch and old and "recent" in old else None
    if parent: old = parent["recent"]
    if old and "wallet" in old.get("late", {}): old = dict(old, ms=old["late"]["ms"])  # 回执只到一部分的那几拍，账留在原处
    last = old or {}
    cursor = old["ms"] + 1 if old else start
    born = last.get("born", cursor)
    stamp = datetime.fromtimestamp(end / 1000, UTC)
    y, m = stamp.year - (stamp.month <= 3), (stamp.month - 4) % 12 + 1
    earliest = stamp.replace(year=y, month=m, day=min(stamp.day, monthrange(y, m)[1]))
    if cursor > start: raise ValueError
    if history_ms is not None: cursor = min(cursor, history_ms + 1)
    limit = round(earliest.timestamp() * 1000)
    stale = cursor < limit
    if stale and not watch: raise Stale
    if stale:
        # 只用还能查到的划转和交收核钱包。过期部分不能当作零，也不能先认作亏损。
        born, last = limit, dict(last, base=limit - 1)
    try:
        begin = limit if stale else cursor - 7200000
        rows = income(exchange, begin, end)
        if beat is not None and old and old.get("sure") is False: beat["day_rows"] = rows
        for row in rows:  # 回执里金额读不出，和整页没取到一样处理。
            if row["incomeType"] in TRANSFERS and row["asset"] == "USDT": F(row["income"])
    except Exception:
        if not line or stale or parent or not last.get("sure") or "wallet" not in last: raise
        # 只有守护判线可以走这里。钱包变化可能是划转，先剔除，只看浮动部分；流水游标、份额留在上次对平处。
        moved = wallet - F(last["wallet"])
        # 减仓可能同时止盈、提现，不能把结进钱包的盈利再扣成入金。估算到线只催复读，不能凭估算锁。
        # 钱包没动，权益仍含浮亏却一个仓都没回，不能认作已平仓，仍按漏仓旧例复读判线。
        cut = any(F(held.get(s, 0)) / F(q) < 1 for s, q in last["held"].items())
        uncertain = cut and (moved != 0 or bool(held) or wallet == equity)
        value, peak = (equity - moved) / F(last["shares"]), F(last["peak"])
        same = not moved and not conflicts and held == last["held"]
        if same: peak, last = max(peak, value), dict(last, value=str(value), priced=end)
        # 钱包增加、只按旧份额扣掉这笔钱才触线的，未核实先后次序不能据此锁。
        credit = not cut and moved > 0 and 5 * equity > 4 * peak * F(last["shares"])
        crossed = 5 * value <= 4 * peak
        return dict(last, at=end // 1000, peak=str(peak), locked=last["locked"] or crossed and not (uncertain or credit),
                    isolated=False, checking=dict(held=held, crossed=crossed, same=same, credit=credit), observed=observed)
    ledger = list(old["ledger"]) if old else []
    settled, pending = len(ledger), last.get("pending", []) if stale else []
    ledger.extend(pending)
    seen = {row["id"]: row for row in ledger}
    confirm = False
    for row in sorted(rows, key=lambda r: int(r["time"])):
        if row["incomeType"] not in TRANSFERS: continue  # 返佣、交收等已在权益内
        # 单资产模式的权益只算 USDT，划转别的币不动净值，只记编号。
        # 流水号只在同一类内唯一。沿用旧 TRANSFER 编号，防止换版重记。
        key = transfer_id(row)
        item = dict(id=key, ms=int(row["time"]), amount=row["income"] if row["asset"] == "USDT" else "0")
        if (prior := seen.get(key)) is not None:
            # 旧账用 0 代记其他币种。仅非零 USDT 按确数核对，保留首次回执原文。
            if prior == item: continue
            if row["asset"] == "USDT" and dict(prior, amount=item["amount"]) == item:
                amount = F(item["amount"])
                if amount and amount == F(prior["amount"]): continue
            raise ValueError
        # 取权益期间的划转由下一个完整采样计入，不推进本次游标。流水可能晚到，往回多查两小时，按编号只计一次。
        if item["ms"] >= start: raise ValueError
        # 内部划转当拍计份、判线，沿用下一拍复核钱包后才放行。
        if row["incomeType"] != "TRANSFER" and item["ms"] >= born and F(item["amount"]): confirm = True
        seen[item["id"]] = item
        ledger.append(item)
    moves, applied = ledger[settled:], None
    amounts = [F(r["amount"]) for r in moves if r["ms"] >= born or r in pending]  # 起算时的权益已含之前的划转，晚到也只记编号
    inflow = sum(q for q in amounts if q > 0)
    outflow = sum(q for q in amounts if q < 0)
    if (not stale and not parent and not conflicts and last.get("credit_quote") and moves and inflow):
        applied = posted_credit(last, moves, held, wallet)
        if applied:
            old = last = applied
            inflow, moves = 0, moves[1:]
    previous_held = last.get("late", {}).get("held", last.get("held", {}))
    cut = any(F(held.get(s, 0)) / F(q) < 1 for s, q in previous_held.items())
    lost, trusted, book, bills = reconcile(exchange, last, wallet, held, not cut, inflow + outflow, start, end, born, begin, rows, moves, seen, beat)
    if applied and not book["sure"] and moves: book["pending_quote"] = pending_quote(last, moves)
    if not stale and not book["sure"] and not applied:
        if last.get("credit_quote") and (book.get("pending_quote") or (not moves and last["held"] == held and F(last["wallet"]) == wallet)):
            book["credit_quote"] = last["credit_quote"]
    if stale and (not book["sure"] or not old.get("sure") or "wallet" not in old):
        # 旧钱包差额可能是转出，不能两小时后当成亏损。原份额和峰值不改，另看复机后的可证回撤。
        if not parent and old.get("sure") and "wallet" in old and old.get("held") == held and not conflicts:
            parent = dict(old, resume=(str(equity), str(wallet)))
        parent, old, born = parent or old, None, start
        trusted, inflow, outflow, lost = True, 0, 0, 0
        book = dict(wallet=str(wallet), held=held, base=end, still=True, sure=True)
    elif stale and not held and not conflicts and not equity and not wallet and inflow + outflow == -F(old["wallet"]):
        # 钱已全部转空，没有份额可定价。保留最后的净值和回执，等再划入时合算一次。
        return dict(old, held=held, isolated=True, pending=ledger[settled:])
    if "pending_quote" in book:
        book.update(pending_equity=str(equity), pending_offset=str(lost))
    elif (last.get("pending_quote") and not book["sure"] and not stale and len(ledger) == settled and last["held"] == held and F(last["wallet"]) == wallet):
        # 钱包和持仓未变，初次扣掉的在途金额须与权益按同一比例换算，不能改变后续回撤率。
        first = F(last.get("pending_equity", F(last["shares"]) * F(last["value"])))
        offset = F(last.get("pending_offset", 0))
        if first > 0: lost = offset * equity / first
        book.update(pending_quote=last["pending_quote"], pending_equity=str(first), pending_offset=str(offset))
    if applied and not moves and not book["sure"]:
        book.update(pending_quote=last["pending_quote"], pending_equity=last["pending_equity"], pending_offset="0")
    if book["sure"]: inflow += lost
    else: equity -= lost
    shares, previous, peak = (F(old[k]) for k in NAV_KEYS) if old else (equity, F(1), F(1))
    if shares <= 0: raise ValueError
    wait = old.get("late", {}) if old else {}
    if wait:
        units, _, top = map(F, wait["seen"])
        # 恢复时换过份额，按同一峰值权益折回。峰值变低或改成了当时净值，是全停解除后重算过，旧记录作废。
        if units != shares: peak = peak if "rows" in wait else max(peak, top * units / shares)
        elif peak < top or old["peak"] == old["value"] == wait["seen"][1] != wait["seen"][2]: wait = {}
        elif "rows" in wait: peak = max(peak, F(wait["peak"]))  # 待核时写下的不高估，接不上就用原算法的峰值
    # 主账读通，临时高点和上一拍都换回原份额，避免高点后划入多算份额。迟到的划转也要核。
    if (observed and old and old.get("sure") and old["ms"] < observed["born"] <= observed["ms"] < end
            and all(old.get(k) == observed[k] for k in ("held", "wallet"))
            and not any(r["ms"] <= observed["ms"] and F(r["amount"]) for r in ledger[len(old["ledger"]):])):
        scale = F(observed["shares"]) / shares
        peak = max(peak, F(observed["peak"]) * scale)
        if observed.get("priced", observed["ms"]) > old.get("priced", 0): previous = F(observed["value"]) * scale
    if old and pending and (cash := F(old["wallet"]) + inflow + outflow) > 0:
        # 转空和重新划入之间确实见过零余额，后来的浮亏只对重新划入的本金算。
        shares, inflow, outflow = cash / previous, 0, 0
    if (old and old.get("pending_quote") and book["sure"] and not stale and old["held"] == held and F(old["wallet"]) == wallet):
        # 补到的旧划转仍按转出当拍权益计份，不拿后来的权益定价。
        (away, since), units, quote, moved = old["pending_quote"]
        first = F(old.get("pending_equity", shares * previous))
        late = ledger[settled:]
        if (late and sum(F(r["amount"]) for r in late) == F(away) and all(r["ms"] <= int(since) for r in late)):
            shares, previous = price(F(units), F(quote), first, max(F(away), 0), F(moved) + min(F(away), 0))
            inflow = outflow = 0
        elif not late and "pending_equity" in old:
            # 已按旧差额补计的入金属于首拍，不能再在本拍计一次。
            shares, previous = price(F(units), F(quote), first, lost, F(moved))
            inflow -= lost
        if not late or not (inflow or outflow): peak = max(peak, first / shares)
    if old and not parent and not stale and not conflicts and not observed and not old.get("pending_quote"):
        recovered = settled_entry(old, book, ledger, held, wallet, start, F(balance["totalMarginBalance"]))
        if recovered:
            shares, previous, seen_peak = recovered
            peak, inflow, outflow = max(peak, seen_peak), 0, 0
    record = None if not old or stale or parent or conflicts or observed else first_seen(
        old, book, ledger, bills, wallet, F(balance["totalMarginBalance"]), end, cut)
    isolated = not conflicts and all(p.get("isolated") is True for p in balance["positions"] if F(p["positionAmt"]))
    try: shares, value = price(shares, previous, equity, inflow, outflow)
    except ValueError:
        # 回执只到一部分，原算法会把份额减成负数。这一拍按精算值判线，账留在原处，和没读成一样，下一拍原算法接着算。已全停的不拿它解除。
        if not record or old["locked"]: raise
        wait, (_, value, _), high, known = record
        top = str(max(F(old["peak"]), min(peak, high)))
        # 主账不动，临时记录的仓量和钱包要来自同一拍，钱包没变也要记。
        wait["held"] = held
        if cut: wait["reduced"] = True
        return dict(old, at=end // 1000, ms=end, peak=top, locked=5 * value <= 4 * peak if known is None else known, isolated=isolated, sure=False,
                    late=dict(wait, part=True, wallet=str(wallet), ms=old["ms"], peak=str(peak), seen=[old["shares"], old["value"], top]))
    if parent and "resume" in parent:
        # 只用复机以前发生、能对平首拍钱包的划转接回旧峰。新份额从首拍净值 1 起，按同一比例换回。
        first, balance0 = map(F, parent["resume"])
        prior = [F(r["amount"]) for r in ledger[len(parent["ledger"]):] if r["ms"] < born]
        if prior and F(parent["wallet"]) + sum(prior) == balance0:
            _, scale = price(F(parent["shares"]), F(parent["value"]), first, sum(max(m, 0) for m in prior), sum(min(m, 0) for m in prior))
            if scale > 0:
                shares, value, peak, parent = shares / scale, value * scale, max(F(parent["peak"]), peak * scale), None
    if trusted: peak = max(peak, value)  # 盈亏流水没到时，净值里可能混着划转，不抬峰值
    crossed, top = 5 * value <= 4 * peak, str(peak)
    if record:
        wait, (units, quote, _), high, known = record
        if known is not None: crossed = known
        elif wait.get("reduced") and not book["sure"] and not F(book["owed"]): crossed = 5 * quote <= 4 * peak
        # 复机附档的同仓钱包差额还没有划转回执。按交收算，份额不变。
        basis = old.get("basis") and len(ledger) == wait["n"]
        if book["sure"]:
            # 原账已触线，附档保留触发锁的峰值。回执补出的更高峰由 sample_prior 接续。
            if basis and units == shares and high > peak and 5 * quote <= 4 * peak:
                book["estimate_peak"], high = str(high), peak
            shares, value, peak, wait = units, quote, max(high, F(old["peak"])), {}
        else:
            peak = F(old["peak"]) if "rows" in old.get("late", {}) else max(F(old["peak"]), min(peak, high))
            # 只有一笔待核时，保留按划转和按交收都达到的高点，供守护在回执到来前判线。
            if basis and len(wait["rows"]) == 1:
                peak = max(peak, min(high, F(balance["totalMarginBalance"]) / shares))
            wait = dict(wait, peak=top)
    if record or wait and "rows" not in wait and shares == F(old["shares"]):
        book["late"] = dict(wait, seen=[str(shares), str(value), str(peak)])
    nav = dict(shares=str(shares), value=str(value), peak=str(peak),
                locked=bool(old and old["locked"]) or crossed, at=end // 1000, ms=end, ledger=ledger,
                isolated=isolated, born=born, **book)
    if confirm: nav["sure"] = False
    if parent: return dict(parent, recent=nav, locked=parent["locked"] or nav["locked"], held=held, isolated=nav["isolated"], sure=False)
    return nav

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
    try: os.fsync(directory)
    finally: os.close(directory)

def snapshot(path):
    raw = path.read_text()
    data = json.loads(raw)
    tip = data.pop("digest")
    if not raw.endswith("\n") or sha256(encode(data)).hexdigest() != tip: raise ValueError
    new = data["state"]
    nav = new["nav"]
    if (new["sequence"] < 1 or type(nav["locked"]) is not bool or F(nav["shares"]) <= 0 or F(nav["peak"]) <= 0): raise ValueError
    return raw, new, tip, data.get("prev")
