"""原生缺口：全账户单位净值永久锁及撤平读回。发单没回音留下的仓和止损，交易库不认，由守护只减仓收尾。导出线程只读交易记录，不发委托。"""
import argparse, fcntl, json, os, re, signal, time
from contextlib import suppress
from email.utils import parsedate_to_datetime
from math import ceil
from urllib.parse import urlsplit
from threading import Thread
from types import SimpleNamespace
from decimal import Decimal
from fractions import Fraction as F
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .nav import Stale, sample, snapshot, replace_file as put, encode, holdings, price, later_withdrawals, pending_quote
from .beat import collect, previous_stops, publish
from .notional import quantity

def venue(ex, prior=None, *, beat=None, trades=None, clearing=False, symbol=None):
    replies = []  # 复读中断就止于已收到的回执，未读到的沿用同一拍首读，不额外重试。
    for query in (ex.fapiPrivateGetOpenOrders, ex.fapiPrivateGetOpenAlgoOrders, ex.fapiPrivateV3GetPositionRisk):
        try:
            data = query({"symbol": symbol}) if symbol and len(replies) < 2 else query()
            if not isinstance(data, list): raise ValueError
        except Exception as err:
            if not clearing and not replies and beat is not None:
                from ccxt import RequestTimeout
                if type(err) not in (TimeoutError, RequestTimeout): raise
                beat = None
            elif not (clearing and (len(replies) == 1 or (not replies and prior is None))):
                if prior is None: raise
                return (*replies, *prior[len(replies):])
            data = None
        replies.append(data)
    orders, stops, rows = replies
    incomplete = orders is None or stops is None
    orders, stops = (orders or []) if clearing else orders, stops or []
    if beat is not None:
        beat["venue"] = orders, stops, rows, trades
        collect(beat, ex)
    usable, positions, bad = [], {}, set()
    for p in rows:
        s = p.get("symbol") if isinstance(p, dict) else None
        if not isinstance(s, str) or not s:
            bad.add(None)
            continue
        try:
            if F(str(p["positionAmt"])): positions[s] = p
            usable.append(p)
        except (KeyError, ArithmeticError, ValueError): bad.add(s)
    held, conflicts = holdings(usable)
    if incomplete and clearing: bad.add(None)  # 不把缺回执当成已清空。
    return orders, stops, held, positions, conflicts | bad

def distances():
    source = Path("/opt/config.json")
    if not source.is_file(): source = Path(__file__).resolve().parents[2] / "user_data/config-production.public.json"
    config = json.loads(source.read_text(encoding="utf-8"))
    default = -F(str(config["守护止损"]))
    if not isinstance(config["按标签止损"], dict): raise ValueError
    rates = {tag: -F(str(v)) for tag, v in config["按标签止损"].items()}
    if not all(0 < v < 1 for v in (default, *rates.values())): raise ValueError
    reserve = 1 + F(str(config.get("amount_reserve_percent", .05)))
    rules = config.get("逐笔止损", {})
    if not isinstance(rules, dict) or reserve < 1: raise ValueError
    dynamic = {tag: (F(str(r["杠杆"])), F(str(r["强平预留"]))) for tag, r in rules.items()}
    if rates.keys() & dynamic.keys() or any(k <= 0 or not 0 < b < 1 for k, b in dynamic.values()): raise ValueError
    # 停开仍要守住原仓。标签只认生产配置，不能从交易所回文增加。
    slots = config["max_open_trades"] if config.get("按权益定金额") is True else None
    return default, rates, dynamic, reserve, frozenset(config["撤下"]).union(rates, dynamic), slots

def registered_stop(t, entry, distance):  # 交易所均价可能夹在两档之间。只认按同一最小变动位复算后和交易库一致的开仓价。
    try:
        tick, rate, recorded = float(t["price_precision"]), float(t["open_rate"]), F(str(t["stop_loss_abs"]))
        if F(str(entry)) == F(str(rate)): return
        from ccxt import TICK_SIZE, ROUND_DOWN, ROUND_UP
        from freqtrade.exchange.exchange_utils import price_to_precision
        if t.get("precision_mode_price", t.get("precision_mode")) != TICK_SIZE or not (tick > 0 and rate > 0): return
        if price_to_precision(float(entry), tick, TICK_SIZE) != rate: return
        short = t["is_short"]
        bound = rate * float(1 + distance if short else 1 - distance)
        if price_to_precision(bound, tick, TICK_SIZE, rounding_mode=ROUND_DOWN if short else ROUND_UP) == float(recorded):
            return recorded
    except (KeyError, ImportError, TypeError, ValueError, ArithmeticError): return None

def protects(order, symbol, amount, positions, distance, limits=None):
    try:
        row = positions[symbol]
        entry, mark, stop = (F(str(q)) for q in (row["entryPrice"], row["markPrice"], order["triggerPrice"]))
        limit = (limits or {}).get((symbol, amount, row["entryPrice"]))
        if limit is None: limit = entry * (1-distance if amount > 0 else 1+distance)
        return (order.get("symbol") == symbol and order.get("algoStatus") == "NEW"
                and order.get("orderType") == "STOP_MARKET" and order.get("workingType") == "MARK_PRICE"
                and order.get("side") == ("SELL" if amount > 0 else "BUY") and entry > 0 and mark > 0 and stop > 0
                and (limit <= stop < mark if amount > 0 else mark < stop <= limit) and (order.get("closePosition") is True
                or order.get("reduceOnly") is True and type(order["quantity"]) is not bool and F(order["quantity"]) >= abs(amount)))
    except (KeyError, TypeError, ValueError, ArithmeticError): return False

def resting(trade, orders):  # Freqtrade 给未成交委托也建一笔交易。仅两边都报零成交且同一张进场限价单时，才不把它当持仓。
    try:
        order, = trade["orders"]
        remote, = [o for o in orders if o.get("symbol") == symbol(trade)]
        side = "sell" if trade["is_short"] else "buy"
        qty = F(str(order["amount"]))
        return (order["is_open"] is True and type(trade["is_short"]) is bool and order["pair"] == trade["pair"]
                and order["order_id"] == str(remote["orderId"]) and order["order_id"].isdigit()
                and order["ft_order_side"] == side and remote["side"] == side.upper() and remote["reduceOnly"] is False
                and order["order_type"] == "limit" and remote["type"] == "LIMIT"
                and order["status"] == "open" and remote["status"] == "NEW" and 0 < F(str(order["safe_price"])) == F(str(remote["price"]))
                and F(str(order["filled"])) == F(str(remote["executedQty"])) == 0
                and qty > 0 and qty == F(str(order["remaining"])) == F(str(remote["origQty"])) and F(str(trade["amount"])) in (0, qty))
    except (AttributeError, KeyError, TypeError, ValueError, ArithmeticError): return False

def target_order(t, orders):
    try:
        side = "buy" if t["is_short"] else "sell"
        local, = [o for o in t["orders"] if o["is_open"] is True and o.get("ft_order_side") == side]
        remote, = [o for o in orders if o.get("symbol") == symbol(t)]
        price, filled, amount = (F(str(local[k])) for k in ("safe_price", "filled", "amount"))
        return (remote["type"] == "LIMIT" and remote["reduceOnly"] is True and remote["side"] == side.upper()
                and local["order_type"] == "limit" and local["status"] == "open" and local["pair"] == t["pair"]
                and local["order_id"] == str(remote["orderId"]) and local["order_id"].isdigit()
                and 0 < price == F(str(remote["price"])) and (price < F(str(t["open_rate"])) if t["is_short"] else price > F(str(t["open_rate"])))
                and remote["status"] == ("PARTIALLY_FILLED" if filled else "NEW")
                and 0 <= filled == F(str(remote["executedQty"])) and amount == F(str(remote["origQty"]))
                and 0 < amount - filled == F(str(local["remaining"])) == F(str(t["amount"])))
    except (KeyError, AttributeError, TypeError, ValueError, ArithmeticError): return False


def known_stops(stops):
    by_id = {}  # 同号回执冲突不能证明保护，也不能按该号撤单。
    for o in stops:
        if not isinstance(o, dict) or type(o.get("algoId")) not in (int, str) or not o["algoId"]:
            by_id[None] = None
            continue
        key = str(o["algoId"])
        old = by_id.setdefault(key, o)
        if old is o or old is None: continue
        try:
            if encode(old) == encode(dict(o, algoId=old["algoId"])): continue
        except (TypeError, ValueError): pass
        by_id[key] = None
    known = [o for o in by_id.values() if o and isinstance(o.get("symbol"), str) and o["symbol"]]
    return known, len(known) == len(by_id)

def moving(orders, s, amount):  # 这个仓已经发出去、还在撮合的市价减仓一共还剩多少，最多算到 amount。有一张余量读不清就当全在路上，只等这一仓，不挡其他仓退出。
    left = F(0)
    for o in orders:
        if not isinstance(o, dict): continue
        if (o.get("symbol") == s and o.get("type") == "MARKET" and o.get("reduceOnly") is True
                and o.get("status") in ("NEW", "PARTIALLY_FILLED") and o.get("side") == ("SELL" if amount > 0 else "BUY")):
            try: left += max(F(0), F(o["origQty"]) - F(o["executedQty"]))
            except (KeyError, TypeError, ValueError, ArithmeticError): return abs(amount)
    return min(left, abs(amount))

def plain(q): return f"{Decimal(q.numerator) / q.denominator:f}"

def exit_each(client, trades):
    for trade in trades:
        try: client.forceexit(str(trade["trade_id"]), ordertype="market")
        except Exception: continue  # 原生 forceexit all 遇一笔异常会中断后面的合约

def symbol(trade): return trade["pair"].split(":")[0].replace("/", "")

def cause(step, since):  # 只写步骤名和秒数，报错原文、合约和金额都不写。单调时钟只用来计时，判断照旧看 time.time()。
    return f"{step} {time.monotonic() - since:.1f}秒"

def entry(nav, seq, digest):
    row = dict(state=dict(sequence=seq + 1, nav=nav), ts=int(time.time()), prev=digest)
    row["digest"] = sha256(encode(row)).hexdigest()
    return row

def same_book(a, b): return all(a.get(k) == b.get(k) for k in ("shares", "held", "wallet", "ledger"))

def funding_quote(nav, prior, base):  # 资金费已核平、持仓和份额未变，才能在原份额上续用扣费后的净值。
    return (nav.get("sure") and prior.get("sure") and all(nav[k] == base[k] for k in ("shares", "held", "ledger"))
            and any(k.startswith("FUNDING_FEE") and k not in prior.get("paid", ()) for k in nav.get("paid", ())))

def keep_origin(nav, old):  # 临时账按实际钱包继续对账。接回原账时用首拍钱包核对，资金费仍由原账从原游标补查。
    if old.get("origin") and old.get("basis") and nav["sure"]: nav["origin"] = old["origin"]
    if not old.get("origin") or any(nav[k] != old[k] for k in ("shares", "held", "ledger")): return
    seen = old.get("observed") or old
    if not nav["sure"]: nav["observed"] = dict(seen, basis=nav["basis"]) if "basis" in nav else seen
    elif nav["wallet"] != seen["wallet"]:
        if not (old["sure"] and same_book(nav, old) or funding_quote(nav, seen, seen)): return
        nav["observed"] = dict(seen, value=nav["value"], peak=nav["peak"], ms=nav["ms"], priced=quoted(nav), paid=nav["paid"])
    nav["origin"] = old["origin"]

def quoted(nav): return nav.get("priced", nav["ms"])

def follows(old, saved, *, quote=False):
    stamp = quoted(saved) if quote else saved["ms"]
    return (saved["born"] == old["born"] and stamp > old["ms"] and not old.get("pending") and not saved.get("pending")
            and saved["ledger"][:len(old["ledger"])] == old["ledger"])

def watch_withdrawal(old, nav):  # 转出前权益给出净值上界。上界到线当拍锁，否则停发，读回附档再按实际上一价重算。
    if not nav["sure"] or F(nav["shares"]) >= F(old["shares"]) or F(nav["value"]) <= 0: return
    moves = [F(r["amount"]) for r in nav["ledger"][len(old["ledger"]):] if r["ms"] >= old["born"]]
    if not moves or any(x > 0 for x in moves): return
    equity = F(nav["shares"]) * F(nav["value"])
    before = (equity - sum(moves)) / F(old["shares"])
    if before > F(nav["value"]):
        nav.update(shares=str(equity / before), value=str(before), locked=5 * before <= 4 * F(nav["peak"]))

def unpriced(beat):  # 断流时与主账不同的钱包可能正好与附档相同。和两账都暂缺时一样，先按首拍权益起算。
    row = beat["balance"]
    held, conflicts = holdings(row["positions"])
    equity = F(row["totalMarginBalance"])
    if not conflicts and equity > 0:
        return dict(held=held, wallet=str(F(row["totalWalletBalance"])), shares=str(equity),
                    born=beat["observed"], ms=beat["observed"], peak="1", value="1")

def first_balances(saved, observed, ledger):  # 两账都暂缺时另起了份额。须同仓，断流时还须先前的钱包已核平。
    if (not observed or not (saved["sure"] or observed.get("sure")) or not saved["ms"] < observed["born"] <= observed["ms"]
            or saved.get("held") != observed["held"] or "wallet" not in saved): return []
    start = end = len(saved["ledger"])
    seen = observed.get("ledger", [])
    moved = F(observed["wallet"]) - F(saved["wallet"])
    if moved:  # 首拍尚未收到的划转，须后来的流水逐项对得上。和正常在途时一样，先剔除钱包差额，下一拍再计份。
        late = [r for r in ledger[start:] if saved["ms"] < r["ms"] < observed["born"] and F(r["amount"])]
        if (not saved["sure"] or not saved.get("still") or seen != saved["ledger"]
                or not observed.get("sure") or len(late) != 1 or F(late[0]["amount"]) != moved): return []
    else:  # 首拍已查到的划转须恰好核平附档差额，在首拍计份。
        if (not saved["sure"] and saved.get("away") and len(seen) > start and ledger[:len(seen)] == seen
                and sum(F(r["amount"]) for r in seen[start:] if r["ms"] >= saved["born"]) == F(saved["away"][0])):
            end = len(seen)
        if any(r["ms"] <= observed["ms"] and F(r["amount"]) for r in ledger[end:]): return []
    shares = F(observed["shares"])
    first, last = shares - moved, F(observed["value"]) * shares - moved
    return [(end, (first, min(first, last), F(observed["peak"]) * shares - moved, last))]

def price_balances(saved, book, balances):
    start = len(saved["ledger"])
    units, value, peak = F(saved["shares"]), F(saved["value"]), F(saved["peak"])
    for end, (first, low, high, last) in balances:
        if end < start or end > len(book["ledger"]): continue
        moves = [F(r["amount"]) for r in book["ledger"][start:end] if r["ms"] >= saved["born"]]
        units, quote = price(units, value, first, sum(max(0, x) for x in moves), sum(min(0, x) for x in moves))
        low = min(quote, low / units)  # 只和这批观测之前的峰值比，不能把先低后高算成回撤。批内从新高回落已逐拍判过。
        if 5 * low <= 4 * peak: return dict(book, shares=str(units), value=str(low), peak=str(peak), locked=True)
        if high is not None: peak = max(peak, high / units)
        value, start = last / units, end
    return dict(book, shares=str(units), value=str(value), peak=str(peak), locked=saved["locked"])

def resume_observation(saved, observed, current=None, book=None, balances=None):
    # 从附档上一价重算已计份的划转。未核平的账保留在途差额，仍由 sample 从主账游标补查。
    if saved["locked"] or current and current["locked"]: return dict(saved, locked=True)
    if (book and balances and (away := F(saved.get("away", (0,))[0]))
            and all(high is None for _, _, high, _ in balances.values())):  # 后续转出在首拍已经计份。只有无法分开的旧流水才回到附档重算。
        first = book["ledger"][len(saved["ledger"]):next(iter(balances))]
        if later_withdrawals(saved, first):
            book = dict(book, pending_quote=pending_quote(saved, first))
            if away > 0 and len(balances) == 1 and "pending_equity" not in book and not F(book["away"][0]):
                # 同一份额按首拍扣除未决入金后的比例续算，实收原值留给交收对平后计份。
                end, (equity, low, high, last) = next(iter(balances.items()))
                if equity > away:
                    scale = (equity - away) / equity
                    book.update(pending_equity=str(equity), pending_offset=str(away))
                    balances = {end: (equity - away, low * scale, high, last * scale)}
        elif sum(F(r["amount"]) for r in first if r["ms"] >= saved["born"]) != away: book = None
    last_book = book or current
    if (not balances or not follows(saved, last_book, quote=True) or not book and current["ledger"] != saved["ledger"]):
        if current and all(saved[k] == current[k] for k in ("born", "shares", "ledger")):
            saved = dict(saved, peak=str(max(F(saved["peak"]), F(current["peak"]))))
        if not observed: return saved
        saved = dict(saved, observed=observed)
        if observed.get("ledger") != saved["ledger"]: return saved
        last_book, book, balances = saved, saved, {}
    elif observed and observed["ms"] >= quoted(last_book): observed = None
    earlier = first_balances(saved, observed, last_book["ledger"])
    if balances and (not book or book["ms"] <= saved["ms"]):
        book = dict(saved, priced=quoted(last_book))  # 只有报价、没有新账，不能倒退游标。
    return price_balances(saved, book, (*earlier, *balances.items()))

def provisional_books(nav):  # 旧附档只存一份，连续重启时上一份也可能还没核平。
    books = nav.get("provisional", ())
    return (books,) if isinstance(books, dict) else books

def sample_prior(nav):  # 流水若是交收而非划转，仍由 sample 按原份额的估值判线。
    if nav and "estimate_peak" in nav: return dict(nav, peak=str(max(F(nav["peak"]), F(nav["estimate_peak"]))))
    return nav

def posted(old, nav, beat, seen=None):  # 浮盈亏未动的同仓钱包变动，按首见时的权益判线，等流水逐项核实再改份额。
    if old["held"] != nav["held"] or "checking" in nav: return
    if seen and seen["wallet"] != old.get("wallet"): return
    if seen and not old["sure"] and not old.get("basis"): return
    seen = seen or old
    equity, wallet = F(beat["balance"]["totalMarginBalance"]), F(nav["wallet"])
    basis = old.get("basis") or seen.get("basis")
    first, left, raw, cash, changes, *start = basis or (seen["ms"], seen["ms"], str(F(seen["shares"]) * F(seen["value"])), seen["wallet"], [])
    amount = wallet - F(cash)
    if amount:
        if 0 >= F(raw) or equity != F(raw) + amount or equity <= 0: return
        changes = [*changes, (left, nav["ms"], str(amount), raw)]
    if not changes or (not old["sure"] or nav["sure"]) and not basis: return
    moves = sorted([r for r in nav["ledger"] if r["ms"] > first], key=lambda r: r["ms"])
    if any(not lo < r["ms"] < hi or F(d) != F(r["amount"]) for r, (lo, hi, d, _) in zip(moves, changes)): return
    if len(moves) > len(changes) or nav["sure"] and len(moves) != len(changes): return
    # 流水分批到时，sample 已计过其中几笔。整批从首笔前的份额重算，临时账接回来则换回原账份额。
    initial, high = start or (old["shares"], nav["peak"])
    if start and not old.get("basis"):
        high = F(high) * F(initial) / F(old["shares"])
        initial = old["shares"]
    units = F(initial)
    for _, _, change, prior in changes: units *= 1 + F(change) / F(prior)
    value = equity / units
    peak = max(F(old["peak"]), F(high), value)
    if nav["sure"]: nav.update(shares=str(units), value=str(value), peak=str(peak))
    else:
        # 尚未核平时分别留两种估值，只把两者都达到的高点写进峰值，避免核平后降峰。
        nav["basis"] = (first, nav["ms"], str(equity), str(wallet), changes, initial, str(peak))
        if F(nav["peak"]) > peak: nav["estimate_peak"], nav["peak"] = nav["peak"], str(peak)
    nav["locked"] = old["locked"] or 5 * value <= 4 * F(nav["peak"])

def carry_provisional(old, nav, beat, pages):  # 两账共用本拍余额和首轮完整流水。临时账按自己的起点剔除划转，不再请求交易所。
    def income(query):
        if "checking" in nav: raise ValueError
        return [r for page in pages for r in page
                if query["startTime"] <= int(r["time"]) <= query["endTime"]][:query["limit"]]
    source = SimpleNamespace(fapiPublicGetTime=lambda: {"serverTime": beat["observed"]},
                             fapiPrivateV2GetAccount=lambda: beat["balance"], fapiPrivateGetIncome=income)
    book, pending = nav.get("recent", nav), []  # 过期账可能另有复机后的份额。未对平前分别判线，等同一拍的权益可比再合峰值。
    for seen in provisional_books(old):
        try: current = sample(source, sample_prior(seen), line=True)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            pending.append(seen)
            continue
        posted(seen, current, beat)
        nav["locked"] |= current["locked"]
        if not (book["sure"] and current["sure"]) or "checking" in nav or "checking" in current:
            pending.append(current)
            continue
        peak = F(current["peak"]) * F(current["shares"]) / F(book["shares"])
        if peak >= F(book["peak"]):
            book["peak"] = str(peak)
            if not current["ledger"] and peak > F(old.get("recent", old)["peak"]): book["anchor"] = seen["born"]
    if pending: nav["provisional"] = pending
    else: nav.pop("provisional", None)

def sample_balance(ex, old, *, beat, receipts=None, cursor=None, **options):
    original, pages = None, []  # 分项只供原账判线，划转仍由 sample 扣除。交给只读消费者的始终是同一次回执原件。
    provisional = old and provisional_books(old)
    missing = {r["id"] for r in old["ledger"][len(cursor["ledger"]):]} if cursor else set()
    def account():
        nonlocal original
        row = ex.fapiPrivateV2GetAccount()
        if old and isinstance(row, dict) and "totalUnrealizedProfit" in row and not F(row["totalMarginBalance"]):
            equity = F(row["totalWalletBalance"]) + F(row["totalUnrealizedProfit"])
            if equity:
                original = row
                return dict(row, totalMarginBalance=equity)
        return row
    def income(query):
        rows = ex.fapiPrivateGetIncome(query)
        if missing and isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and "tranId" in row:
                    kind = row.get("incomeType")
                    missing.discard(("" if kind == "TRANSFER" else f"{kind}:") + str(row["tranId"]))
        if provisional and (not pages or len(pages[-1]) == query["limit"]):
            if pages:  # income 从上一页末毫秒整组重取。重放时只留下一页里完整的那组。
                edge = int(pages[-1][-1]["time"])
                pages[-1] = [r for r in pages[-1] if int(r["time"]) != edge]
            pages.append(rows)
        if receipts is not None: receipts.append(rows)
        return rows
    source = SimpleNamespace(fapiPublicGetTime=ex.fapiPublicGetTime, fapiPrivateV2GetAccount=account, fapiPrivateGetIncome=income)
    try:  # 让 sample 和翻页共用主账的查询起点。附档的对账时钟不改，断流也不退回主账游标。
        if cursor:
            options["history_ms"] = cursor["ms"]
            if options.get("observed") and options["observed"]["born"] <= old["ms"]: options["observed"] = None
        if provisional: options["observed"] = provisional[-1]  # 同仓同钱包的首拍高点和上一价要在本拍划转计份前接上。交收未齐也照常判线。
        nav = sample(source, sample_prior(old), beat=beat, **options)
        if cursor:
            if beat["observed"] <= old["ms"]: raise ValueError
            if ("checking" not in nav and nav["sure"] and (seen := options.get("observed")) and seen["wallet"] != old.get("wallet")
                    and (earlier := first_balances(old, seen, nav["ledger"]))):
                equity = F(nav["shares"]) * F(nav["value"])  # 两账同拍恢复时，直到 sample 读回流水，才知道首拍的钱包差额是否为划转。
                nav = price_balances(old, nav, (*earlier, (len(nav["ledger"]), (equity,) * 4)))
        if old and (anchor := old.get("anchor")) and all(nav.get(k) == old[k] for k in ("held", "wallet")):
            moves = nav["ledger"][len(old["ledger"]):]
            if not nav["sure"] and moves and all(r["ms"] < anchor for r in moves):
                value = F(beat["balance"]["totalMarginBalance"]) / F(old["shares"])
                nav = dict(old, value=str(value), locked=5 * value <= 4 * F(old["peak"]), isolated=nav["isolated"], sure=False)
            if not moves or not nav["sure"]: nav["anchor"] = anchor
        if old and (old.get("origin") or provisional or old.get("basis") or old.get("anchor") or old.get("resume_peak")):
            posted(old, nav, beat, provisional[-1] if provisional else None)
            if nav["sure"]: nav["resume_peak"] = True
        if provisional: carry_provisional(old, nav, beat, pages)
        if missing: nav["retried"] = True
    finally:
        if original is not None: beat["balance"] = original
    return nav, original is not None

def confirmed_balance(old, again, first, second, receipts):  # 划入后峰值不低于旧峰与划入时净值。乘上新份额，至少是原峰值权益加划入额。
    if not old.get("sure") or old.get("pending") or not again["isolated"]: return False
    added = again["ledger"][len(old["ledger"]):]
    if len(added) != 1 or not old["ms"] < added[0]["ms"] < first["observed"]: return False
    item, = added
    if not item["id"].isdecimal() or not receipts: return False
    amount = F(item["amount"])
    if amount <= 0 or F(again["wallet"]) - F(old["wallet"]) != amount: return False
    if set(again.get("paid", ())) - set(old.get("paid", ())): return False
    for rows in receipts:
        for r in rows:
            if int(r["time"]) <= old["ms"]: continue
            if (r["incomeType"] != "TRANSFER" or r["asset"] != "USDT" or str(r["tranId"]) != item["id"]
                    or int(r["time"]) != item["ms"] or F(r["income"]) != amount): return False
    for beat in (first, second):
        row = beat["balance"]
        if holdings(row["positions"]) != (old["held"], set()) or F(row["totalWalletBalance"]) != F(again["wallet"]): return False
        equity = F(row["totalWalletBalance"]) + F(row["totalUnrealizedProfit"])
        if F(row["totalMarginBalance"]) not in (0, equity) or equity != F(again["value"]) * F(again["shares"]): return False
    return 5 * equity <= 4 * (F(old["peak"]) * F(old["shares"]) + amount)

def keep_quote(nav, prior):  # 已经按新份额算过的判线账仍须留着第一次换份额前的报价，让主账从原游标补算。
    seen = prior.get("before", prior)
    if not seen.get("sure") or "wallet" not in seen or same_book(nav, seen): return
    priced = seen.get("priced", seen["ms"])
    value = seen["value"]
    if funding_quote(nav, prior, seen): value, priced = nav["value"], nav["ms"]
    nav["before"] = dict(shares=seen["shares"], held=seen["held"], wallet=seen["wallet"], ledger=seen["ledger"],
                         value=value, ms=seen["ms"], priced=priced, sure=True)

def carry(old, seq, digest, extra, *, quotes=False):
    if not extra or not digest or extra[1:] != (seq, digest): return old  # 只接同代峰值和锁。
    seen = extra[0]  # 只在同一份已核平的账上续用最近一次同仓同钱包的价格。流水仍从原游标补查。
    if quotes and not same_book(old, seen): seen = seen.get("before", seen)
    priced = seen.get("priced", seen.get("ms", 0))
    if quotes and seen.get("sure") and priced > old.get("priced", old.get("ms", 0)) and same_book(old, seen):
        old = dict(old, priced=priced, value=seen["value"])
    return dict(old, peak=str(max(F(old["peak"]), F(extra[0]["peak"]))), locked=old["locked"] or extra[0]["locked"])

class Guard:  # 正式的 6 秒看一次。一拍权重按币安文档约 122，ccxt 自己算是 114，隔 6 秒再来，每分钟约 1000，币安上限 2400。
    cover_after = 30  # 演练和验收写 30，一个每分钟约 230：几个守护共用一个出口，合起来超过上限会封 IP，封了连平仓都发不出去。
    interval = int(os.getenv("GUARD_SECONDS", "6"))

    def __init__(self, directory, exchange, client):
        self.root, self.ex, self.ft = Path(directory), exchange, client
        self.journal, self.tip = self.root / "journal.ndjson", self.root / ".tip"
        self.beat, self.publisher, self.verified = {}, None, None
        self.halted = self.leaving = self.idle = False
        self.reported, self.last, self.watched, self.retry_line = set(), None, None, False
        self.line_balances, self.line_book = {}, None
        self.halt_record, self.halt_notified = None, False  # 持有写锁期间，记住这把全停锁的原文。通知送达不能代替落锁。
        # astray 记每样对不上的从什么时候起，looked 是上次两边都读全的时候，real 是最近一次读到的 dry_run 是不是明写的 false。
        self.astray, self.looked, self.real = {}, 0, None
        self.paused = self.silent = None
        self.closed, self.naked, self.limits = {}, None, {}
        self.wake, self.poll_cost, self.read_cost = None, 0, 0
        self.read_after = 0
        self.orders, self.rejected = None, set()
        self.minimums, self.bounds = {}, {}
        try:
            self.standard, self.rates, self.dynamic, self.reserve, self.tags, self.slots = distances()
            self.rates_known = True
        except (OSError, ValueError, TypeError, KeyError, ArithmeticError):
            self.standard, self.rates, self.rates_known = F(1, 20), {}, False
            self.dynamic, self.reserve, self.tags, self.slots = {}, F(105, 100), frozenset(), None
        self.audit_at, self.unread, self.bad_key = 0, None, ""

    def __enter__(self):
        self.root.mkdir(parents=True, exist_ok=True)
        self.grant = None
        self.writer = (self.root / ".writer").open("a+b")
        try:
            fcntl.flock(self.writer, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.writer.truncate(0)
            self.entries = self.root / ".guard-entry.json"
            self.issued = {"last": 0}
            with suppress(OSError, ValueError):
                record = json.loads(self.entries.read_bytes())
                if isinstance(record, dict): self.issued = record
            try: (self.root / "events").mkdir(exist_ok=True)
            except OSError: pass  # 通知目录可以补建，不能因此耽误撤平。
            self.session = None if self.ex is None else vars(self.ex).get("session")  # 换版退回只锁本地账，不连接交易所。
            if self.session is not None:
                self.retry = self.root / ".read-after"
                try: self.read_after = float(self.retry.read_text())
                except (OSError, ValueError): self.read_after = 0
                self.request, self.session.request = self.session.request, self.request_with_backoff
            return self
        except BaseException:
            self.writer.close()
            raise

    def revoke(self):
        if self.grant is not None:
            grant, self.grant = self.grant, None
            try: grant.close()
            except OSError: pass

    def __exit__(self, *args):
        self.revoke()
        self.writer.close()
        if self.session is not None: self.session.request = self.request

    def request_with_backoff(self, method, url, *, _request=None, **kwargs):
        # 合约端明确要求退避时，这个会话不再发请求。主循环照常撤许可、认全停锁、经本机 Freqtrade 撤平。
        if time.time() < self.read_after: raise TimeoutError
        reply = (_request or self.request)(method, url, **kwargs)
        if reply.status_code in (429, 418):
            now = time.time()
            value = reply.headers.get("Retry-After", "").strip()
            try: until = now + int(value) if value.isdecimal() else parsedate_to_datetime(value).timestamp()
            except (TypeError, ValueError, OverflowError, OSError): until = 0
            if ban := re.search(r"banned until ([0-9]{13})", reply.text): until = max(until, int(ban[1]) / 1000)
            # 没给有效期限时，按一分钟权重窗口或首次封停的两分钟退避。
            if until <= now: until = now + (120 if reply.status_code == 418 else 60)
            if urlsplit(url).path.startswith("/sapi/"):  # 权限接口遵守自己的回执期限，合约净值、保护和退出仍按合约回执处理。
                self.audit_at = max(self.audit_at, ceil(until))
                return reply
            self.read_after = max(self.read_after, until)
            try: put(self.retry, str(self.read_after))
            except OSError: pass
        return reply

    def notify(self, uid, data):
        events = self.root / "events"
        events.mkdir(exist_ok=True)
        put(events / (uid + ".json"), data)

    def lock_present(self):
        marker = self.root / "halt"
        try: marker.stat()
        except OSError as err:  # 属性读不到时另核目录项。目录也读不出，只信能打开的锁。
            try: found = marker.name in os.listdir(self.root)
            except OSError:
                with marker.open("rb"): return True
            if not found and not isinstance(err, FileNotFoundError): raise
            return found
        return True

    def keep_lock(self, new=None):
        marker = self.root / "halt"
        if self.halt_record is None:
            self.halt_record = new
            if marker.exists(): self.halt_record = marker.read_bytes()
            if self.halt_record is None: return  # 只有旧账记着锁，仍按断档等明山确认。
        if not marker.exists():
            try: put(marker, self.halt_record)
            except OSError: os.link(self.tip, marker)  # 盘满写不进新文件，给现成的指纹文件加个名字当锁
        if self.halt_notified: return
        try:
            item = json.loads(self.halt_record)
            if item["kind"] != "halt" or not re.fullmatch("[0-9a-f]{32}", uid := item["id"]): return
            if not (self.root / "events" / (uid + ".json")).exists(): self.notify(uid, self.halt_record)
        except (OSError, ValueError, KeyError, TypeError): return  # 指纹也算锁，不拿它造通知。
        self.halt_notified = True

    def event(self, kind, reason):
        if (kind, reason) in self.reported: return
        uid = uuid4().hex
        data = encode(dict(id=uid, ts=int(time.time()), kind=kind, reason=reason, side="", quantity="", symbol=""))
        if kind == "halt": return self.keep_lock(data)
        if kind == "continuity":
            marker = self.root / kind
            if marker.exists():
                self.reported.add((kind, reason))
                return
            put(marker, data)
        try: self.notify(uid, data)
        except OSError:
            if kind == "unlock": raise
            return  # 守护下一拍再写
        self.reported.add((kind, reason))

    def lock(self): self.event("halt", "单位净值回撤达到触发线，全停")

    def save_peak(self):  # 只补没写成的同代记录，高点取高、锁不丢，硬链接锁和主账都不动。附档读不出时不覆盖。
        if self.retry_line: return
        nav, seq, digest = self.watched
        _, saved, tip, _ = snapshot(self.journal)
        if (saved["sequence"], tip) != (seq, digest) or self.tip.read_text() != tip: return
        line = self.root / ".line"
        try: _, saved, _, parent = snapshot(line)
        except FileNotFoundError: pass
        else:
            if (saved["sequence"], parent) != (seq + 1, digest): return
        seen = saved["nav"]
        peak, locked = max(F(seen["peak"]), F(nav["peak"])), seen["locked"] or nav["locked"]
        if quoted(seen) >= quoted(nav) and F(seen["peak"]) == peak and seen["locked"] == locked: return
        put(line, encode(entry(dict(nav, peak=str(peak), locked=locked), seq, digest)) + b"\n")

    def observe_line(self, old, nav, checking):
        end, equity = len(nav["ledger"]), F(nav["shares"]) * F(nav["value"])
        # 划转按到账当拍权益计份。交收未齐也要判低、留下一次计份的上一价，但不抬峰。
        if end > len(old["ledger"]): self.line_balances[end] = equity, equity, None, equity
        trusted = checking["same"] if checking else nav["sure"] or nav["still"]
        if not trusted and end not in self.line_balances: return
        first, low, high, _ = self.line_balances.get(end, (equity,) * 4)
        if high is None or (trusted and nav["sure"]): self.line_book = nav  # 首拍就计份也要留账，恢复时按划转当拍的权益重算。只有可信报价才能抬峰。
        if trusted: high = equity if high is None else max(high, equity)
        self.line_balances[end] = first, min(low, equity), high, equity

    def attachment(self, book=None, *, gap=False):
        if self.watched and not self.retry_line: return self.watched
        self.retry_line = False
        try:
            _, state, _, parent = snapshot(self.root / ".line")
            extra = state["nav"], state["sequence"] - 1, parent
        except FileNotFoundError:
            if not book or not self.line_balances: return self.watched
            extra, parent = book, book[2]
        except OSError:
            self.retry_line = True  # 不覆盖暂时读不出的附档，下一拍再接峰值。
            raise
        except Exception: return self.watched
        balances, line_book = self.line_balances, self.line_book
        self.line_balances, self.line_book = {}, None
        if not self.watched: return extra
        current, saved = self.watched[0], extra[0]  # 两份临时账各自按当时权益起算。只在原账可核时折算高点，划转仍由 sample 从原账查到本拍。
        if (book and self.watched[1:] == extra[1:] == (0, "") and current.get("origin") == saved.get("origin") == book[2]
                and all(n.get("sure") for n in (book[0], saved, current))
                and all(book[0].get(k) == saved.get(k) == current.get(k) for k in ("held", "wallet"))
                and saved.get("ledger") == current.get("ledger") == [] and book[0]["ms"] < saved["born"] <= saved["ms"] < current["born"]):
            peak = F(saved["peak"]) * F(saved["shares"]) / F(current["shares"])
            return dict(current, peak=str(max(peak, F(current["peak"])))), 0, ""
        if parent and self.watched[1:] == extra[1:]:
            saved = resume_observation(saved, current.get("observed"), current, line_book, balances)
        elif parent and self.watched[1:] == (0, "") and (not book or extra[1:] == book[1:]):
            if not book and current.get("origin") != parent:  # 主账仍不可读时，以同代附档为准。指纹核不上就保留附档，下一拍再读。
                self.retry_line = True
                return self.watched
            if current.get("origin") in (parent, self.previous_tip or parent):  # 临时份额只供判线。钱包差额和迟到的划转仍从附档的游标核。
                current = current.get("observed") or current
                if not gap: saved = resume_observation(saved, current)
                elif (saved.get("recent", saved)["ms"] < current["born"] and current.get("sure") and saved.get("held") == current["held"]):
                    saved = dict(saved, provisional=[*provisional_books(saved), current])
        else: return carry(*self.watched, extra, quotes=True), *self.watched[1:]
        self.watched = saved, *extra[1:]
        return self.watched

    def restore(self):
        book, self.previous_tip = (None, 0, ""), None
        try:
            _, state, digest, prev = snapshot(self.journal)
            self.halted |= state["nav"]["locked"]
            # 账换上了、收尾才出错的，手里还是上一份指纹。这份账正好接着它，也算连续。
            if self.halted or (tip := self.tip.read_text()) not in (digest, prev or None) or self.last not in (None, digest, prev or None):
                raise ValueError
            self.last, self.previous_tip = digest, tip if tip != digest else None
            book = state["nav"], state["sequence"], digest
            if time.time() - book[0]["at"] > 88 * 86400: raise ValueError
            if not (self.root / "continuity").exists():
                extra = self.attachment(book)
                return carry(*book, extra, quotes=True), book[1], digest, False, extra
        except Exception as exc:  # 磁盘暂时读不出不落断档。两种情况都只判线，不续主账。
            if not isinstance(exc, OSError) or isinstance(exc, FileNotFoundError):
                with suppress(OSError): self.event("continuity", "净值记录无法证明连续，请明山处理")
        return (*book, True, None)

    def read(self, old, observed=None, gap=False, cursor=None, *, source=None):
        # 附档暂时读不出时，不能让过期主账另起的份额顶掉下一拍读回的附档。
        watch = bool(gap and not self.retry_line and old and time.time() - old["ms"] / 1000 > 88 * 86400)
        nav, corrected = sample_balance(source or self.ex, old, observed=observed, watch=watch, line=True, beat=self.beat, cursor=cursor)
        first = nav.get("checking", nav)
        crossed = nav["locked"] or first.get("crossed")
        if not (corrected or crossed): return nav
        def keep_first():  # 分项算出的净值只用于全停，没到线不拿它续账或发许可。
            if corrected and not nav["locked"]: raise ValueError
            return nav
        try:  # 漏回一仓可能导致权益假跌。用同一旧账立即复读，每个请求最多一秒，首读已证实到线的读不全照锁。
            wait, self.ex.timeout = self.ex.timeout, 1000
            second, receipts = {}, [] if first.get("credit") else None
            try:
                again, corrected_again = sample_balance(self.ex, old, observed=observed, watch=watch, receipts=receipts,
                                                       line=not crossed or "checking" in nav, beat=second, cursor=cursor)
            finally: self.ex.timeout = wait
        except Exception: return keep_first()
        missed = ((old or {}).get("held", {}).keys() & again.get("checking", again)["held"].keys()) - first["held"].keys()
        if corrected_again and not corrected and (nav["locked"] or not again["locked"]):
            if missed and "checking" in nav and "checking" in again and not again["locked"]:
                a, b = self.beat["balance"], second["balance"]
                if (F(a["totalWalletBalance"]) == F(b["totalWalletBalance"])
                        and F(a["totalMarginBalance"]) == F(b["totalWalletBalance"]) + F(b["totalUnrealizedProfit"])):
                    raise ValueError
            return nav
        recovered = "checking" in nav and "checking" not in again  # 首读缺流水，复读拿全时按复读判，许可等下一拍。同仓同钱包真触线，反弹不能抹掉。
        if crossed and recovered:
            if not again["sure"] or first["same"] and not again["locked"]: return keep_first()
            if first["credit"] and again["locked"] and F(again["shares"]) > F(old["shares"]):
                try: confirmed = confirmed_balance(old, again, self.beat, second, receipts)
                except (KeyError, TypeError, ValueError, ZeroDivisionError): confirmed = False
                if not confirmed: return keep_first()
        elif crossed and not again["locked"]:
            if not missed: return keep_first()
        if corrected_again and not again["locked"]: raise ValueError
        self.beat.update(second)
        return dict(again, retried=True) if corrected or recovered else again

    def update(self, init):
        line = self.root / ".line"
        if init:
            if self.journal.exists() or self.tip.exists() or any((self.root / "events").iterdir()) or (self.root / "continuity").exists():
                raise ValueError
            old, seq, digest, gap, extra = None, 0, "", False, None
        else:
            old, seq, digest, gap, extra = self.restore()
            if self.halted: return False  # 主账里已有锁，照常撤平，不补标记。
        observed = None
        if gap:  # 账核不过时也要保住上一拍的峰值和划转游标。附档只判线，不给主账续写。
            # 主账读通就能核对附档的代次。仍在断档时，临时账另算，不能拿它续主账。
            temporary = digest and self.watched and not self.watched[2]
            try: extra = self.attachment((old, seq, digest) if temporary else None, gap=True)
            except OSError: extra = self.watched
            if extra and (not digest or extra[1:] == (seq, digest)): old, seq, digest = extra
        # 磁盘恢复时也按原指纹核临时高点，不把临时账当主账续写。
        if digest and extra and extra[1:] == (0, "") and extra[0].get("origin") in (digest, self.previous_tip or digest):
            observed = extra[0].get("observed") or extra[0]
        elif extra and extra[1:] == (seq, digest): observed = extra[0].get("observed")
        if old and old["locked"]:  # 同代附档已触线，不能等交易所读通才撤平。
            self.halted = True
            self.lock()
            return False
        # 附档是同代上拍的原账。份额、交收和在途时钟一起接，流水仍从主账游标补查。
        if not gap and digest and extra and extra[1:] == (seq, digest) and not self.previous_tip and follows(old, extra[0]):
            nav = self.read(dict(extra[0], peak=old["peak"]), observed, cursor=old)
        else:
            try: nav = self.read(old, observed, gap)
            except Stale:
                if not (gap and digest and self.retry_line): raise
                # 主账流水确已超期才改用同代临时账。首读复用本拍余额，触线仍向交易所复读。
                old, seq, digest = extra if temporary and extra[0].get("origin") == digest else (None, 0, "")
                source = SimpleNamespace(fapiPublicGetTime=lambda: {"serverTime": self.beat["observed"]},
                                         fapiPrivateV2GetAccount=lambda: self.beat["balance"], fapiPrivateGetIncome=self.ex.fapiPrivateGetIncome)
                nav = self.read(old, gap=True, source=source)
        checking = nav.pop("checking", None)
        gap |= checking is not None
        retried = nav.pop("retried", False)
        if gap and digest and self.retry_line and not self.line_balances: watch_withdrawal(old, nav)
        self.halted |= nav["locked"]
        if self.halted:
            with suppress(OSError): self.lock()  # 主账仍要落锁，撤平时再试标记。
        self.isolated_held = {s: F(q) for s, q in nav["held"].items()} if nav.pop("isolated") else None
        if gap and not digest:  # 重启第一拍读不到主账时，临时份额按当时权益起算。
            if old is not None: keep_origin(nav, old)
            elif nav["sure"]:
                with suppress(OSError, ValueError): nav["origin"] = self.tip.read_text()
        # 只在指纹已核为主账直接前件时补齐。补不成就保留这本主账，本拍另存同代记录。
        if (not init and not gap and self.previous_tip and old.get("sure") and nav["sure"] and same_book(old, nav)):
            try: put(self.tip, digest.encode())
            except OSError: gap = True
        if gap and digest and old:
            keep_quote(nav, old)
            if self.retry_line and checking and not checking["same"] and not observed and not self.line_balances:
                observed = unpriced(self.beat)
            if observed: nav["observed"] = observed
            if self.retry_line: self.observe_line(old, nav, checking)
        row = entry(nav, seq, digest)
        self.watched = nav, seq, digest  # 主账写成前，本拍仍接着旧指纹。
        if gap:
            if not self.retry_line: put(line, encode(row) + b"\n")
            return False
        # 新高那拍首次写入失败，重启会丢峰值。只补失败的原件一次，仍停发这一拍，已全停先撤平。
        for path, raw in ((self.journal, encode(row) + b"\n"), (self.tip, row["digest"].encode())):
            try: put(path, raw)
            except OSError:
                if init or self.halted: raise
                retried = True
                try: put(path, raw)
                except OSError:
                    if path == self.journal: put(line, raw)
                    return False
            if path == self.journal:
                self.last = row["digest"]
                self.watched = nav, seq + 1, self.last
        self.beat["book"] = nav, old, row["digest"]
        self.beat["parent"] = digest
        line.unlink(missing_ok=True)
        if retried: return False
        self.until = nav["at"] + self.interval * 2
        sure = nav["sure"] and not self.beat.get("unposted")
        row = self.beat["balance"]  # 同一次读回的三项总数齐全却对不上，只停这一拍许可，净值和全停照旧。建账本就不发，不核。
        agreed = init or "totalUnrealizedProfit" not in row or F(row["totalMarginBalance"]) == F(row["totalWalletBalance"]) + F(row["totalUnrealizedProfit"])
        if sure and not agreed: self.blocked = True
        if not (self.halted or sure and agreed): self.why = "权益不符" if sure else "钱在途"  # 净值算出来了，划转或交收还没对平
        return nav["at"] <= time.time() <= self.until and sure and agreed

    def close_only(self, s, q):
        return dict(symbol=s, side="SELL" if F(q) > 0 else "BUY", type="MARKET", quantity=q.lstrip("-"), reduceOnly="true")

    def config(self):  # 演练的交易库是空的，守护读的却是正式账户。dry_run 不是明写的 false，一张单也不发。
        config = self.ft.show_config()
        self.real = config.get("dry_run") is False
        self.stoploss = config.get("stoploss")
        self.isolated = config.get("margin_mode") == "isolated"
        return config

    def clear(self):
        try: self.ft.stopbuy()
        except Exception: pass
        try: exit_each(self.ft, self.ft.status())
        except Exception: pass
        state, orders, stops, amounts, trades, *_, consistent = self.mend()
        return not (orders or stops or amounts or trades) and consistent and state == "paused"

    def first_fill(self, s, q, wall, timeout):
        # 一笔入场分多次成交时，从当前数量倒扣逐笔成交，扣到开仓即止。
        try:
            wait = self.ex.timeout
            if type(wait) in (int, float): self.ex.timeout = min(wait, timeout)
            try: rows = self.ex.fapiPrivateGetUserTrades(dict(symbol=s, startTime=int((wall - self.cover_after) * 1000)))
            finally: self.ex.timeout = wait
            left = q
            for r in sorted(rows, key=lambda x: (x["time"], x.get("id", 0)), reverse=True):
                if (r["symbol"] != s or r["side"] not in ("BUY", "SELL") or
                        not 0 < r["time"] <= wall * 1000 or F(r["qty"]) <= 0): break
                left -= F(r["qty"]) * (1 if r["side"] == "BUY" else -1)
                if left * q <= 0: return r["time"] / 1000
        except Exception: pass  # 暂缺逐笔时沿用仓位和交易库已有时刻。

    def delay(self):
        if self.wake is None: return self.interval
        # 多仓相继到期时每批共用一轮实仓和委托复读，单仓仍按原期限唤醒。
        spacing = 4 if sum(t is not None for _, t in self.naked.values()) > 1 else 0
        # 读一拍并复读在途委托也花时间。提前准备，发单仍以首笔成交后的原时刻为准。
        remaining = self.wake - time.monotonic()
        if not spacing and remaining > 0:
            remaining -= min(remaining, self.poll_cost + self.read_cost)
        return min(self.interval, max(spacing, remaining))

    def intervals(self, amounts, valid, now, live, positions, fills):
        if self.naked is None:
            self.naked = {}
            if live:
                try:
                    seen = json.loads((self.root / ".guard-intervals").read_bytes())
                    self.naked = {s: (side, t) for s, (side, t) in seen.items()
                                  if side in (-1, 1) and (t is None or type(t) in (int, float) and -self.cover_after <= t <= now)}
                except (OSError, ValueError, TypeError, AttributeError): pass
            self.saved = self.naked.copy()
        pending, first = {}, []
        now, wall = time.monotonic(), time.time()
        for s, q in amounts.items():
            # 已有保护的时间不计入后来缺保护的 30 秒。换向或读到空仓后仍由首笔成交起算。
            if valid[s]:
                pending[s] = q, None
                continue
            previous, since = self.naked.get(s, (0, now))
            if previous * q <= 0 and live and not self.halted:
                stamps = (positions[s].get("updateTime"), fills.get(s))
                stamp = min([wall] + [t / 1000 for t in stamps if type(t) is int and 0 < t <= wall * 1000])
                since = now - min(self.cover_after, wall - stamp)
                first.append(s)
            elif since is None or (s, previous) in self.closed and abs(q) > abs(previous): since = now
            pending[s] = q, since
        # 所有新仓共用一秒查首笔，已到期的直接走撤平。
        end = min([now + 1] + [t + self.cover_after for _, t in pending.values() if t is not None])
        for s in first:
            remaining = int((end - time.monotonic()) * 1000)
            if remaining <= 0 or time.time() < self.read_after: break
            if (stamp := self.first_fill(s, amounts[s], wall, remaining)) is not None:
                pending[s] = amounts[s], now - min(self.cover_after, wall - stamp)
                end = min(end, pending[s][1] + self.cover_after)
        self.closed = {k: t for k, t in self.closed.items() if amounts.get(k[0]) == k[1]}
        self.naked = pending
        self.save_intervals(live)
        now = time.monotonic()
        deadlines = {s: since + self.cover_after for s, (_, since) in pending.items() if since is not None}
        self.wake = min((t for t in deadlines.values() if t > now), default=None) if live and not self.halted else None
        return {s for s, t in deadlines.items() if now >= t}

    def save_intervals(self, live):
        if not live: return
        seen = {s: (1 if q > 0 else -1, t) for s, (q, t) in self.naked.items() if (s, q) not in self.closed}
        if seen != self.saved:
            try:
                put(self.root / ".guard-intervals", encode(seen))
                self.saved = seen
            except OSError: pass  # 下拍再存，照常退出。

    def remember_orders(self):
        try: put(self.root / ".guard-orders", encode(self.orders))
        except OSError: pass  # 仍以本次读取和内存中的原号退出。

    def track_orders(self, amounts, conflicts):
        if self.orders is None:
            self.orders = {}
            try:
                state = json.loads((self.root / ".guard-orders").read_bytes())
                for s, (key, q, sent) in state.items():
                    if isinstance(key, str) and key and F(q) and type(sent) in (int, float):
                        self.orders[s] = [key, q, sent]
            except (ValueError, TypeError, ArithmeticError, AttributeError, OSError): pass
        for s in list(self.orders):
            if s not in conflicts and None not in conflicts and F(self.orders[s][1]) * amounts.get(s, 0) <= 0:
                del self.orders[s]
                self.remember_orders()

    @staticmethod
    def response_code(err):
        try:
            msg = str(err)
            return int(json.loads(msg[msg.index("{"):])["code"])
        except (ValueError, TypeError, KeyError): return None

    def resolved(self, s, q, position):
        if s not in self.orders: return True
        client, before, sent = self.orders[s]
        if time.time() - sent >= 60: return True  # 到原补发时刻一律转交实仓及在途复核，无须再等单笔回执。
        try:
            wait = getattr(self.ex, "timeout", None)
            if type(wait) in (int, float): self.ex.timeout = min(wait, 1000)
            try: reply = self.ex.fapiPrivateGetOrder(dict(symbol=s, origClientOrderId=client))
            finally:
                if type(wait) in (int, float): self.ex.timeout = wait
        except Exception as err: return self.response_code(err) == -2013 and time.time() - sent >= 5
        try:
            if reply["symbol"] != s or reply["clientOrderId"] != client: return False
            if reply["status"] == "REJECTED": return True
            if reply["status"] not in ("FILLED", "EXPIRED", "CANCELED", "EXPIRED_IN_MATCH"): return False
            done = F(reply["executedQty"])
            if done < 0 or (not done and reply["status"] == "FILLED"): return False
            if done and abs(q) + done > abs(F(before)): return 0 < reply["updateTime"] <= position["updateTime"]
            return True
        except (KeyError, TypeError, ArithmeticError, ValueError): return False

    def submit_exit(self, s, q, what):  # 取原生通道的委托号，在发出前留给下拍和重启后的查询。
        try: client = self.ex.generate_client_order_id(None, "fapiPrivate", "order")
        except Exception: client = uuid4().hex
        if isinstance(client, str) and client:
            self.orders[s] = [client, str(q), time.time()]
            self.remember_orders()
            what = dict(what, newClientOrderId=client, recvWindow=4000)
        else:  # 没有可对照的单号，保留两次查在途和实仓以及原等待时间。
            self.closed[s, q] = time.monotonic()
            self.save_intervals(True)
        try:
            reply = self.ex.fapiPrivatePostOrder(what)
            rejected = isinstance(reply, dict) and (reply.get("status") == "REJECTED" or reply.get("code") in (-2022, -2024))
        except Exception as err: rejected = self.response_code(err) in (-2022, -2024)
        if rejected:
            self.closed.pop((s, q), None)
            if self.orders.pop(s, None): self.remember_orders()
        return rejected

    def mend(self):  # 成交时间转为单调时钟，后续增量成交不推迟期限。
        try:
            state = self.config()["state"]
            trades = self.ft.status()
            if not isinstance(trades, list): raise ValueError
        except Exception: state, trades = None, []
        read_at = time.monotonic()
        orders, stops, held, positions, conflicts = venue(self.ex, beat=self.beat, trades=trades, clearing=self.halted)
        live = self.real is not False and os.getenv("LIVE_GUARD") == "1"
        now = time.monotonic()
        self.read_cost = min(1., max(0., now - read_at))
        self.poll_cost = min(2., max(0., now - getattr(self, "started", now)))
        amounts = {s: F(q) for s, q in held.items()}
        if not self.halted or not (held or orders): self.silent = None
        elif self.silent is None: self.silent = now
        # 交易库短时失联，只对上次核过且数量、入场价都没变的仓保留已登记距离。
        same = {s: (q, positions[s].get("entryPrice")) for s, q in amounts.items()}
        limits = {(s, *key): self.limits[s, *key] for s, key in same.items() if state is None and (s, *key) in self.limits}
        local, ids, tagged, active, pending, ambiguous = {}, {}, {}, set(), set(), set()
        targets, bounds, fills = set(), {}, {}
        for t in trades:
            try:
                s = symbol(t)
                if type(t["trade_id"]) is not int: raise ValueError
                if s in ids: ambiguous.add(s)
                ids[s] = t["trade_id"]
                active.update((s, o["order_id"]) for o in t["orders"] if o["is_open"])
                rule = self.dynamic.get(t.get("enter_tag"))
                if rule and t.get("leverage") != rule[0]: conflicts.add(s)
                if s not in amounts and resting(t, orders):
                    pending.add(s)
                    continue
                local[s] = F(str(t["amount"])) * (-1 if t["is_short"] else 1)
                if amounts.get(s) == local[s]:
                    fills[s] = t.get("open_fill_timestamp")
                    tag, short = t.get("enter_tag"), local[s] < 0
                    rate, limit = self.rates.get(tag), None
                    if rule:
                        # 逐笔按交易库的绝对止损价和逐仓强平价中更严的一条，原仓不放宽。
                        key = s, t["trade_id"]
                        entry = F(str(same[s][1]))
                        tighter = min if short else max
                        liquidation = tighter(F(str(positions[s]["liquidationPrice"])), F(str(t["liquidation_price"])))
                        stop = F(str(t["stop_loss_abs"]))
                        if stop <= 0 or not (liquidation > entry if short else 0 < liquidation < entry): raise ValueError
                        bound = tighter(stop, liquidation + (entry - liquidation) * rule[1], self.bounds.get(key, stop))
                        limits[s, *same[s]] = bounds[key] = bound
                        if target_order(t, orders): targets.add(s)
                    else:
                        limit = registered_stop(t, same[s][1], rate or self.standard)
                        if rate or limit: limits[s, *same[s]] = limit or F(str(same[s][1])) * (1 + rate if short else 1 - rate)
                    if t["is_short"] is short and (rule or rate or limit and tag in self.tags):
                        tagged[s] = {o["order_id"] for o in t["orders"]
                                     if o.get("ft_order_side") == "stoploss" and o["is_open"] is True}
            except (KeyError, AttributeError, TypeError, ValueError, ArithmeticError): conflicts.add(None)
        self.limits = limits
        if state is not None: self.bounds = bounds
        known, clear_ids = known_stops(stops)
        if state is not None: self.verified = {}
        else:
            if self.verified is None: self.verified = previous_stops(self.root, self.beat.get("parent"))
            self.verified = {s: v for s, v in self.verified.items() if s in amounts and s not in conflicts
                             and isinstance(v, list) and len(v) == 5
                             and v[:3] == [str(amounts[s]), same[s][1], positions[s].get("updateTime")]}

        def protected(o, s, q, prices):
            if s not in self.verified or s in conflicts: return protects(o, s, q, prices, self.standard, limits)
            try:
                qty, entry, stamp, stops, bound = self.verified[s]
                if (str(q), prices[s]["entryPrice"], prices[s]["updateTime"]) != (qty, entry, stamp): return False
                if str(o["algoId"]) not in stops and not protects(o, s, q, prices, self.standard, limits): return False
                if bound is None: return protects(o, s, q, prices, self.standard)
                return protects(o, s, q, prices, self.standard, {(s, q, entry): F(bound)})
            except (KeyError, TypeError, ValueError, ArithmeticError): return False

        valid = {s: [o for o in known if protected(o, s, q, positions)] for s, q in amounts.items()}
        if state is not None and live and self.real and None not in conflicts:
            for s, stop_ids in tagged.items():
                stamp = positions[s].get("updateTime")
                if s in conflicts or s in ambiguous or type(stamp) is not int or stamp <= 0: continue
                confirmed = sorted(stop_ids.intersection(str(o["algoId"]) for o in valid[s]))
                qty, entry = same[s]
                bound = limits[s, qty, entry]
                if confirmed or abs(bound - F(str(entry))) < F(str(entry)) * self.standard:
                    self.verified[s] = [str(qty), entry, stamp, confirmed, str(bound)]
        urgent = self.intervals(amounts, valid, now, live, positions, fills)
        due_at = self.wake
        if (not urgent and due_at and self.read_cost and due_at - time.monotonic() <= self.read_cost + .001
                and sum(t is not None for _, t in self.naked.values()) == 1):
            urgent.update(s for s, (_, t) in self.naked.items() if t is not None)
            self.wake = None
        else: due_at = None
        if orders is None: raise TimeoutError
        self.looked, self.astray = now, self.astray if 0 <= now - self.looked < 60 else {}
        self.beat["verified"] = self.verified
        kept = {s for s in amounts if any((s, str(o["algoId"])) in active for o in valid[s])}
        if live: self.track_orders(amounts, conflicts)
        if self.halted: urgent.update(amounts)
        # 库内那部分已有足额止损，只平多出的部分。对账和清理库外止损仍等 60 秒。
        extra = {s: amounts[s] - local.get(s, 0) for s in held if state and (s not in local or (amounts[s] - local[s]) * local[s] > 0)}
        for s in amounts:
            if s not in urgent: continue
            if (s not in extra or s not in local or self.halted
                    or not any(protects(o, s, local[s], positions, self.standard, limits) for o in known)):
                extra[s] = amounts[s]
        jobs = {("平仓", s, more): more for s, more in extra.items()}
        if self.halted and live:
            takeover = self.silent is not None and now - self.silent >= 180
            for o in orders:
                try:
                    if o.get("type") == "MARKET" and o.get("reduceOnly") is True: continue
                    if not takeover and (o["symbol"], str(o["orderId"])) in active: continue
                    self.ex.fapiPrivateDeleteOrder(dict(symbol=o["symbol"], orderId=o["orderId"]))
                except Exception: continue
        # 库外的止损可能是这个仓唯一的保护。库里那张已经护住全仓，或两边都没有这个仓了，才撤；不然只记着。
        candidates = [o for o in known if (o["symbol"], str(o["algoId"])) not in active and o["symbol"] not in conflicts]
        verify = {str(o["algoId"]) for o in candidates if o.get("reduceOnly") is not False or o.get("closePosition") is not False}
        jobs |= {("撤止损", str(o["algoId"])): (o["symbol"] in kept or o["symbol"] not in {**amounts, **local}) and (
                     self.ex.fapiPrivateDeleteAlgoOrder, dict(symbol=o["symbol"], algoId=o["algoId"]))
                 for o in candidates if None not in conflicts or str(o["algoId"]) not in verify}
        jobs |= {("对账", ids[s]): (self.ft._post, f"trades/{ids[s]}/reload")
                 for s, booked in local.items() if abs(amounts.get(s, 0)) < abs(booked)}
        self.astray = {k: self.astray.get(k, now) for k in jobs}
        due = {k: job for k, job in jobs.items() if job and (now - self.astray[k] >= 60 or live and k[0] == "平仓" and k[1] in urgent)}
        self.rejected.intersection_update(jobs)
        if due:
            rows, checked, sent = None, False, []
            closing = [k for k in due if live and k[0] == "平仓" and now - self.closed.get((k[1], amounts[k[1]]), -60) >= 60
                       and self.resolved(k[1], amounts[k[1]], positions[k[1]])]
            for attempt in range(2):
                if not closing or time.time() < self.read_after: break
                prior = orders, stops, held, positions, conflicts  # 先查完本批单号，再共读一次。只有首次明确拒单才当拍再核一遍。
                strict = attempt or any(k[1] in self.orders for k in closing)
                # 单币复读只取本币的普通和条件委托，首读和全停仍查全账户。
                scope = closing[0][1] if len(closing) == 1 and not self.halted else None
                try: open_now, stop_now, actual, prices, bad = venue(self.ex, None if strict else prior, clearing=self.halted, symbol=scope)
                except Exception:
                    if attempt: break
                    closing = [k for k in closing if k[1] not in self.orders]
                    open_now, stop_now, actual, prices, bad = prior
                retry = []
                for k in closing:
                    _, s, more = k
                    q = amounts[s]
                    try:
                        if time.time() < self.read_after or attempt and s in bad: continue
                        held_now = F(actual.get(s, 0))
                        if held_now != q:
                            if not attempt or more != q or not 0 < held_now / q < 1: continue
                            q = more = held_now
                        if not self.halted and s in urgent and any(protected(o, s, q, prices) for o in known_stops(stop_now)[0]):
                            self.naked[s] = q, None
                            self.save_intervals(live)
                            continue
                        left = abs(more) - max(moving(orders, s, more), moving(open_now, s, more))
                        if left <= 0: continue
                        if due_at and s in urgent:
                            remaining = due_at - time.monotonic()
                            if remaining > 0: time.sleep(remaining)
                            if time.monotonic() < due_at: continue
                        what = self.close_only(s, plain(left if more > 0 else -left))
                        self.astray[k] = time.monotonic()
                        sent.append(k)
                        if self.submit_exit(s, q, what):
                            if not attempt and k not in self.rejected: retry.append(k)
                            self.rejected.add(k)  # 同一平仓决定只在首次明确拒单时当拍再试。后续每拍继续核仓和在途。
                    except Exception: continue
                closing = retry
            for k, job in due.items() if live else ():
                if k[0] == "平仓": continue
                call, what = job
                if k[0] == "撤止损" and k[1] in verify:
                    try:
                        if not checked:
                            checked = True
                            rows = self.ex.fapiPrivateV2GetAccount()["positions"]
                        s = what["symbol"]
                        if not isinstance(rows, list) or not all(isinstance(p.get("symbol"), str) and p["symbol"] for p in rows): continue
                        account, bad = holdings([p for p in rows if p["symbol"] == s])
                        if bad or F(account.get(s, 0)) != amounts.get(s, 0): continue
                    except Exception: continue
                self.astray[k] = time.monotonic()
                sent.append(k)
                try: call(what)
                except Exception: continue  # 一样没成不挡别的
            if sent or not self.real:
                note = ("守护收尾 " if live else "演练只记 ") + ("没有止损 " if urgent and not self.halted else "")
                self.event("unresolved", note + "、".join(f"{k[0]} {k[1]}" for k in sent or due))
        fit = clear_ids and all(valid.values()) and sum(map(len, valid.values())) == len(known)
        matched = len(trades) == len(amounts) + len(pending) and len(orders) == len(pending) + len(targets)
        return state, orders, stops, amounts, trades, local, active, clear_ids, fit and matched, not conflicts

    def sized(self, trades, amounts):  # 首次读到这一笔时核原始委托价和档位。以后只比较余量，不随现价重算。
        if self.slots is not None:
            # 挂着的单沿用签发时权益，成交、换版和重启不拿后来的浮盈亏重定金额。
            known = self.issued.get("orders", {})
            equity = self.issued.get("equity") or self.beat["balance"]["totalMarginBalance"]
            self.issued["orders"] = {str(t["trade_id"]): known.get(str(t["trade_id"]), equity) for t in trades}
        if not amounts:
            self.minimums.clear()
            return True
        if self.session is None and not isinstance(getattr(self.ex, "markets", None), dict): return True
        try:
            current = {}
            rules = None
            for trade in trades:
                s = symbol(trade)
                if s not in amounts: continue
                key = (s, trade["trade_id"])
                if key in self.minimums:
                    current[key] = self.minimums[key]
                    continue
                if rules is None:
                    rules = {r["symbol"]: r["filters"] for r in self.ex.fapiPublicGetExchangeInfo()["symbols"]}
                data = {f["filterType"]: f for f in rules[s]}
                lot = data["LOT_SIZE"]
                step = F(lot["stepSize"])
                minimum = F(lot["minQty"])
                cost = F(data["MIN_NOTIONAL"]["notional"])
                price = F(str(trade.get("open_rate_requested") or trade["open_rate"]))
                if "MARKET_LOT_SIZE" in data:
                    market = data["MARKET_LOT_SIZE"]
                    minimum = max(minimum, F(market["minQty"]))
                    step = max(step, F(market["stepSize"]))
                if min(price, step, minimum, cost) <= 0: raise ValueError
                if self.slots is not None:
                    current[key] = quantity(self.issued["orders"][str(trade["trade_id"])], price, step, self.slots)
                    continue
                # Freqtrade 的止损预留按保证金计，预留上限 50%。最小保证金除以杠杆，下单时再乘回。
                rule = self.dynamic.get(trade.get("enter_tag"))
                loss = -F(str(self.stoploss)) if rule else self.standard
                leverage = F(str(trade["leverage"])) if rule else 1
                if not 0 < loss <= 1 or rule and leverage != rule[0]: raise ValueError
                factor = F(3, 2) if loss == 1 else min(F(3, 2), self.reserve / (1 - loss))
                stake = max(minimum * price * self.reserve, cost * factor) / leverage
                current[key] = step * max(stake * leverage // (price * step), ceil(minimum / step), ceil(cost / (price * step)))
            self.minimums = current
            if all(abs(amounts[s]) <= size for (s, _), size in current.items()): return True
            self.event("unresolved", "持仓超过权益额度，停发开仓许可" if self.slots is not None else "持仓超过最小数量，停发开仓许可")
        except Exception: self.event("unresolved", "持仓权益额度未核实，停发开仓许可" if self.slots is not None else "持仓最小数量未核实，停发开仓许可")
        return False

    def covered(self):  # 交易循环卡住也会显示 running。先核心跳，避免交易库同时失联时跳过接管。
        try:
            beat = self.ft.health().get("last_process_ts")
            alive = bool(beat) and abs(time.time() - beat) < 120
        except Exception: alive = False
        state, orders, stops, amounts, trades, local, active, clear_ids, fit, consistent = self.mend()
        if state == "stopped": self.ft.start()  # 开仓照样要许可
        if not clear_ids:
            self.event("unresolved", "保护委托回执冲突，请核实")
            remote = set()
        else:
            remote = {(o["symbol"], str(o["orderId"])) for o in orders} | {(o["symbol"], str(o["algoId"])) for o in stops}
        if state is None: return False  # 交易库没读到，不能确认哪些仓和单在库外。
        # 盘口已撤、交易库还没收到回执时只停本拍许可。实仓、同号委托或账户明确不符才撤在簿单。
        if (not clear_ids or not consistent or remote - active or any(local.get(s) != q for s, q in amounts.items())
                or amounts != local and not active - remote
                or "book" in self.beat and self.isolated_held is not None and self.isolated_held != amounts):
            self.blocked = True
        if amounts.keys() - local.keys() or remote - active:
            self.event("unresolved", "交易所持仓或委托未能由交易库接管，请核实")
            return False
        if not clear_ids: return False
        self.isolated = self.isolated and consistent and self.isolated_held == amounts
        return self.rates_known and alive and fit and active == remote and local == amounts and state == "running" and self.sized(trades, amounts)

    def receipt(self, result, previous):
        if result == "margin": return f"margin {self.last}"  # 只认持仓、止损核完的这一拍账。
        if result != previous: return result

    def key_allowed(self):  # 已读到的异常跨重启保留，只在两项都正常时恢复。接口超时本身不挡许可，退出已经先处理。
        if os.getenv("LIVE_GUARD") != "1": return True
        def midnight(stamp): return ((stamp + 32400) // 86400 + 1) * 86400 - 32400
        now = int(time.time())
        missed, restricted = self.root / ".key-unread", self.root / ".restricted"
        if not self.audit_at:  # 换版不能重置未读到的时长，也不能让重启变成每拍重试。只记时刻，-1 表示已提醒。
            try:
                since, last, *due = map(int, missed.read_text().split())
                if -1 <= since <= last <= now:
                    self.unread, self.audit_at = since, max(min(last + 3600, midnight(last)), due[0] if due else 0)
            except (OSError, ValueError): pass
        if now >= max(self.read_after, self.audit_at):
            self.audit_at = min(now + 3600, midnight(now))
            try:
                wait, self.ex.timeout = self.ex.timeout, 1000
                try: r = self.ex.sapiGetAccountApiRestrictions()
                finally: self.ex.timeout = wait
                fields = (("enableWithdrawals", True), ("ipRestrict", False))
                bad = "、".join(k for k, unsafe in fields if r.get(k) is unsafe)
                if not bad and any(type(r.get(k)) is not bool for k, _ in fields): raise ValueError
            except Exception:
                if self.unread is None: self.unread = now
                if self.unread >= 0 and now - self.unread >= 86400:
                    self.event(*(notice := ("unresolved", "连续 24 小时未读到权限")))
                    if notice in self.reported: self.unread = -1
                try: put(missed, f"{self.unread} {now} {self.audit_at}")
                except OSError: pass
            else:
                self.unread, self.bad_key = None, bad
                try: missed.unlink(missing_ok=True)
                except OSError: pass
                self.audit_at = midnight(now)
                if not bad: restricted.unlink(missing_ok=True)
        if self.bad_key:
            self.event("unresolved", self.bad_key)
            if not restricted.exists():
                try: put(restricted, self.bad_key)
                except OSError: restricted.touch()  # 写不下内容也先留下停发标记，防重启漏掉已知异常。
            return False
        return not restricted.exists()

    def share(self, result):  # 一拍一份原件。上次写盘卡住就跳过，不能让只读交接拖住下一拍撤平。
        try:
            if self.publisher and self.publisher.is_alive(): return
            args = self.root, self.beat, self.until if result == "ready" else 0
            self.publisher = Thread(target=publish, args=args, daemon=True)
            self.publisher.start()
        except Exception: pass

    def block_entries(self):
        # 只给在簿单读。短暂停发不续签，也不覆盖上次有效时刻。
        self.issued["blocked"] = True
        with suppress(OSError): put(self.entries, encode(self.issued))

    def step(self, init=False):  # why 记这一拍最先没过的那一步，只进日志，不参与判断。到线全停、净值断档算取净值没过，撤旧许可出错算写许可。
        self.beat = {"observed": int(time.time() * 1000), "tags": self.tags}
        self.until, self.idle, self.blocked = 0, False, False
        self.revoke()
        previous = self.watched
        self.why, begin = "写许可", time.monotonic()
        self.started = begin
        urgent = self.wake is not None
        if urgent and self.wake <= begin: self.wake = None
        # 撤许可和签发共用本拍的等待预算，有仓待接管不等。
        left = 32  # 每次 50 毫秒，给实际唤醒和本拍复读留时间。
        def wait_gate(gate):
            nonlocal left
            while True:
                try: return fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    if not left or urgent or time.monotonic() - begin >= 1.9: raise
                    left -= 1
                    time.sleep(.05)

        try:
            available, busy = True, False
            try: self.halted = self.halted or self.lock_present()
            except OSError: available = False
            try:
                gate = os.open(self.root, os.O_RDONLY)
                try:
                    if not self.halted:
                        try: fcntl.flock(gate, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError: busy = True
                    self.writer.truncate(0)
                finally: os.close(gate)
            except OSError:
                available = False
                with suppress(OSError): self.writer.truncate(0)
            self.why, begin = "取净值", time.monotonic()
            valid = not self.halted and (not init or available) and self.update(init) and available
            if busy and valid and not self.halted:
                # 先撤许可、算全停，再等正在发送的一单。
                gate = os.open(self.root, os.O_RDONLY)
                try: wait_gate(gate)
                finally: os.close(gate)
        except Exception: valid = False
        self.why = cause(self.why, begin)
        if init:
            if not valid: raise ValueError("未建立新账")
            return "initialized"
        if self.halted:
            self.block_entries()
            with suppress(Exception): self.keep_lock()
            try:
                if self.clear():
                    self.paused = None
                    return "flat"
            except Exception: pass
            finally:
                with suppress(Exception): self.save_peak()  # 已先撤平，盘未恢复就下一拍再补。
            self.event("unresolved", "全停撤平未确认，继续重试")
        else:
            check, held, margin = time.monotonic(), False, False
            try:
                timely = (held := self.covered()) and time.time() <= self.until
                margin = timely and not self.isolated
                allowed = self.key_allowed()
                if valid and timely and not margin and allowed and self.read_after <= time.time() <= self.until:
                    # checked 读许可和权益时持目录共享锁，两份签发记录在同一把排他锁里交接。
                    gate = os.open(self.root, os.O_RDONLY)
                    try:
                        wait_gate(gate)
                        if time.time() > self.until: raise TimeoutError
                        self.grant = self.journal.open("rb")
                        fcntl.flock(self.grant, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        deadline = str(self.until).encode()
                        if self.writer.write(deadline) != len(deadline): raise OSError
                        self.writer.flush()
                        issued = dict(self.issued, last=time.time(), blocked=False, equity=str(self.beat["balance"]["totalMarginBalance"]))
                        put(self.entries, encode(issued))
                        self.issued = issued
                    except Exception:
                        self.revoke()
                        self.writer.truncate(0)
                        raise
                    finally: os.close(gate)
                    self.reported.clear()
                    self.paused = None
                    return "ready"
            except Exception: pass
            with suppress(OSError):
                if self.blocked or (self.root / "continuity").exists(): self.block_entries()
            # 许可只管取净值后的两拍，所以写许可从取净值算起。11 秒以上是整拍太慢、净值过期，短的是写不进去。
            if not valid and previous and previous is self.watched:
                with suppress(Exception): self.save_peak()  # 先查持仓和退出，再补上一拍的高点。
            if margin: self.why = "逐仓未核平"
            elif valid: self.why = cause("写许可", begin) if held else cause("对持仓", check)
        self.paused = self.paused or time.time()
        if time.time() - self.paused >= 600: self.event("stuck", "开仓许可停发满 10 分钟，守护没能自己恢复，请核实")
        return "halt" if self.halted else "margin" if margin else "hold"

    def leave(self, *_):  # 停机前把已核的锁和记录留给下一次，不等交易所，写不进也照退。一拍跑到一半只记下，做完再来，不打断撤平，也不插进读写中间。
        self.leaving, idle, self.idle = True, self.idle, False
        if not idle: return
        if self.halted:
            with suppress(Exception): self.keep_lock()
        elif self.retry_line:
            with suppress(Exception): self.restore()  # 只读本机账，附档这时读得出就先并上。
        with suppress(Exception): self.save_peak()
        raise SystemExit

def export(root, client, guard=None):  # 先写原生交易记录，实盘同轮核对平仓回执。独立会话与主循环共用退避时刻。
    live = guard is not None and os.getenv("LIVE_GUARD") == "1"
    while True:
        try:
            trades = client.trades(limit=99999, order_by_id=False)["trades"] + client.status()
            put(root / "trades.json", encode(trades))
            if live:
                from .trial import settle
                settle(root, client, guard, trades)
        except Exception: pass
        time.sleep(15 if live else 60)

def main():
    import ccxt
    from freqtrade_client.ft_rest_client import FtRestClient
    parser = argparse.ArgumentParser()
    parser.add_argument("--init", action="store_true")
    args = parser.parse_args()
    os.umask(0o077)
    cfg = json.loads(Path(os.getenv("FT_PRIVATE_CONFIG", "/run/secrets/ft.json")).read_bytes())
    ex, api = cfg["exchange"], cfg["api_server"]
    # ccxt 默认每点权重等 50 毫秒，一拍光排队就要 6 秒，许可断断续续。本机拿真 ccxt 配 20 毫秒的假接口实测：50 是 6.1 秒，10 是 1.7 秒。
    venue_api = ccxt.binanceusdm(dict(apiKey=ex["key"], secret=ex["secret"], rateLimit=10))
    endpoint = os.getenv("FT_URL", "http://127.0.0.1:8080"), api["username"], api["password"]
    with Guard(os.getenv("RISK_DIR", "/freqtrade/user_data/risk"), venue_api, FtRestClient(*endpoint)) as guard:
        if args.init:
            print(guard.step(init=True))
            return
        if os.getenv("LIVE_GUARD") == "1":
            guard.trial_api = ccxt.binanceusdm(dict(apiKey=ex["key"], secret=ex["secret"]))
        Thread(target=export, args=(guard.root, FtRestClient(*endpoint), guard), daemon=True).start()
        last = None
        signal.signal(signal.SIGTERM, guard.leave)
        while True:
            result = guard.step()
            guard.share(result)
            if line := guard.receipt(result, last):  # 停发时先写原因再写状态，最后一行始终是状态。重启前可能正发着，所以第一拍就停的也写。
                if result != "ready" and last in (None, "ready"): print(guard.why)
                print(line, flush=True)
                last = result
            guard.idle = True  # 从这里到下一拍，信号来了当场退
            if guard.leaving: guard.leave()
            time.sleep(guard.delay())

if __name__ == "__main__":
    try: main()
    except Exception: raise SystemExit("全停服务异常，请检查本机配置、状态和运行权限") from None
