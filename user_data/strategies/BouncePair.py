import ccxt, fcntl, io, json, logging, os, time
from concurrent.futures import ThreadPoolExecutor
import contextvars
from threading import Thread
from pathlib import Path
from types import SimpleNamespace
from decimal import Decimal
from fractions import Fraction
from urllib.request import urlopen
import numpy as np, pandas as pd, requests
from freqtrade.constants import NON_OPEN_EXCHANGE_STATES
from freqtrade.exchange import ROUND_DOWN, Exchange, amount_to_contract_precision, price_to_precision
from datetime import UTC, datetime, timedelta
from freqtrade.strategy import IStrategy, merge_informative_pair, stoploss_from_absolute
from freqtrade.enums import ExitCheckTuple, ExitType, RunMode
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.persistence import KeyValueStore as K, Order, Trade
from freqtrade.exceptions import DDosProtection, FreqtradeException, DependencyException, ExchangeError, InvalidOrderException, PricingError, TemporaryError
REPLACING = set()  # 撤单前的读数失效。原生能直接认币安成功码时删掉撤单适配。
MISSING = {}  # 原生先查完每个止损号，再在补挂入口核对
POLL = contextvars.ContextVar("stop_poll", default=False)
def _poll_stop(bot, trade):
    # 加仓已成、汇总中断时先补账，让原生本轮就按新数量保护。钱包下修不改变累计入场本金。
    if _booked(trade) > Decimal(str(trade.amount)):
        paid = sum(Decimal(str(o.safe_amount_after_fee)) * Decimal(str(o.safe_price))
                   for o in trade.select_filled_orders(trade.entry_side))
        if float(paid) / (trade.leverage or 1.) > (trade.max_stake_amount or 0.):
            _replay(trade)
            Trade.commit()
    token = POLL.set(trade)
    try: return _poll_stop.native(bot, trade)
    except DDosProtection:
        # 原生收到限流会跳过这一仓的退出判断。补挂受限时仍判穿线、到期和下架，不再追问止损清单。
        if trade.is_open and trade.has_open_position and not trade.open_sl_orders and _naked(trade) is not None:
            bot.strategy._unread_stops.add(trade.pair)
            bot.handle_trade(trade)
        raise
    finally: POLL.reset(token)
_poll_stop.native = getattr(FreqtradeBot.handle_stoploss_on_exchange, "native", FreqtradeBot.handle_stoploss_on_exchange)
def _query_stop(ex, order_id, pair, params=None):
    _cancel_stop.retry = ex.cancel_stoploss_order_with_result
    stop, p = order_id, Order.order_by_id(order_id, pair)
    def fetch(order_id, pair, params=None):
        # 原生先查条件单再按其回报查成交子单。子单暂时查不到时，对账也得认同一个号。
        try: return ex.fetch_order(order_id, pair, params)
        except InvalidOrderException as error:
            # 启动会把五天前的无效父单当作已撤，刚触发的子单查不到不能走这条路。
            if str(order_id) != str(stop) and p and p.trade and p.trade.is_open: raise TemporaryError("子单未核清") from error
            raise
        finally:
            if str(order_id) != str(stop) and p and p.ft_order_tag != "child:" + str(order_id):
                p.ft_order_tag = "child:" + str(order_id)
                Trade.commit()
    try:
        if p and (p.ft_order_tag or "").startswith("child:"):
            # 已触发的父号只用于对账，不能再用它的旧快照覆盖子单成交或判断保护。
            child = fetch(p.ft_order_tag[6:], pair)
            if (not child or child.get("id") != p.ft_order_tag[6:] or child.get("filled") is None
                    or child["filled"] < p.safe_filled):
                if p.trade and not p.trade.is_open: raise InvalidOrderException("已平仓子单待核")
                raise TemporaryError("子单未核清")
            row = dict(child, id_stop=child["id"], id=stop, type="stoploss", stopPrice=p.stop_price, status_stop="triggered")
        else: row = _query_stop.native(SimpleNamespace(fetch_order=fetch, get_option=ex.get_option), order_id, pair, params)
        if row and row.get("status_stop") == "triggered" and row.get("status") == "open": MISSING[pair, order_id] = "open"
        return row
    except TemporaryError as error:
        if isinstance(error, DDosProtection) or isinstance(error.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded, ccxt.AuthenticationError, ccxt.OperationRejected)): raise
        if not POLL.get(): raise  # 只在轮询中让原生跳到下一单。启动核对会把五天前的无效单当作已撤。
        MISSING[pair, stop] = True if p and (p.ft_order_tag or "").startswith("child:") else "timeout"
        raise InvalidOrderException("止损待核") from error
    except InvalidOrderException as error:
        msg = str(error)
        if "-2013" in msg: MISSING[pair, order_id] = " id: " in msg and f" id: {order_id})" not in msg  # 触发后的成交子单
        raise
_query_stop.native = getattr(Exchange.fetch_stoploss_order, "native", Exchange.fetch_stoploss_order)

# 原生按父号更新止损，但对账取回的是子号。两边用同一个号，原生导入就不会把一笔记两次。
def _history(ex, pair, since, params=None, *, receipts=False):
    rows = _history.native(ex, pair, since, params)
    from sqlalchemy import select
    keys = ["child:" + str(r["id"]) for r in rows]
    parents = {o.ft_order_tag: o for o in Order.session.scalars(select(Order).filter(
        Order.ft_pair == pair, Order.ft_order_side == "stoploss", Order.ft_order_tag.in_(keys)))}
    if not parents: return rows
    # 对账时略过已入账的旧行。找紧急退出回执仍需要原行认回客户单号。
    trades = {p.trade for p in parents.values()}
    done = {o.order_id: o for t in trades for o in t.orders if not o.ft_is_open and o.funding_fee is not None}
    entry = next((t.entry_side for t in trades if t.is_open), None)
    out = []
    for r, key in zip(rows, keys):
        filled = r.get("filled") or 0
        if p := parents.get(key):
            if not p.trade.is_open: continue
            booked = not p.ft_is_open and filled <= p.safe_filled
            if booked:
                if not p.safe_filled or p.funding_fee is not None and p.order_filled_utc: continue
                # 旧快照不能覆盖终态成交。已结算的父单只补缺失时间，不再扣量。
                if filled < p.safe_filled or r.get("status") not in NON_OPEN_EXCHANGE_STATES:
                    stamp = int(p.order_filled_utc.timestamp()*1000) if p.order_filled_utc else None
                    r = dict(p.to_ccxt_object(), id=r["id"], side=p.side, timestamp=r.get("timestamp"), lastTradeTimestamp=stamp)
            elif r.get("filled") is None or filled < p.safe_filled or r.get("status") not in ("open", *NON_OPEN_EXCHANGE_STATES): continue
            r = dict(r, id_stop=r["id"], id=p.order_id, type="stoploss", stopPrice=p.stop_price, status_stop="triggered")
            if not r.get("timestamp"): r["timestamp"] = int(p.order_date_utc.timestamp()*1000)
            if not receipts and not _fill_time(r) and r.get("filled") and r.get("status") in NON_OPEN_EXCHANGE_STATES:
                _child_trades(ex, p, r)
                r["checked_child"] = True
            if booked and p.order_type == "stoploss" and p.order_filled_utc and not _fill_time(r):
                r["lastTradeTimestamp"] = int(p.order_filled_utc.timestamp()*1000)
            if booked and p.funding_fee is not None:
                if _fill_time(r): _receipt_fee(ex, p.trade, p, r)
                if stamp := _fill_time(r):
                    p.order_filled_date = datetime.fromtimestamp(stamp / 1000, UTC)
                    _replay(p.trade)
                    Trade.session.flush()  # 包括退出回执。原生下一步会 refresh 持仓。
                continue
        elif (old := done.get(str(r["id"]))) and filled <= old.safe_filled:
            if not receipts: continue
            r = dict(r, status=old.status, filled=old.safe_filled, amount=old.safe_amount)
        out.append(r)
    # 入场先入库防提前平仓。出场按成交先后，资金费仍由最早未入账的那笔承担。
    if not entry: return out
    out.sort(key=lambda r: _fill_time(r) or r.get("timestamp") or 0)
    first = next((r for r in out if r.get("filled") and r.get("status") in NON_OPEN_EXCHANGE_STATES), None)
    return [dict(r, wait_fee=r is not first and r.get("side") == entry)
            for r in sorted(out, key=lambda r: r.get("side") != entry)]
_history.native = getattr(Exchange.fetch_orders, "native", Exchange.fetch_orders)

def _fills(row):
    fills = row.get("trades")
    if (fills and row.get("filled") and all(t.get("amount") and t.get("order") == (row.get("id_stop") or row["id"]) for t in fills)
            and sum(Decimal(str(t["amount"])) for t in fills) == Decimal(str(row["filled"]))):
        return fills

def _fill_time(row):
    if row.get("defer_funding"): return
    if row.get("lastTradeTimestamp"): return row["lastTradeTimestamp"]
    if (fills := _fills(row)) and all(t.get("timestamp") for t in fills): return max(t["timestamp"] for t in fills)

def _receipt_backoff(ex, error, history=None, *, explicit=False):
    limits = (ccxt.RateLimitExceeded, ccxt.DDoSProtection)
    if isinstance(error, (DDosProtection, *limits)) or isinstance(error.__cause__, limits):
        import re
        # 穿线且补挂被拒时，首次无期限的 429 至少等 10 秒，连续限频加倍。明示时限和封禁都不缩短。
        text = str(error.__cause__ or error)
        wait = ex.receipt_headers()[1]
        if ban := re.search(r"banned until ([0-9]{13})", text):
            wait = max(wait, int(ban[1]) / 1000 - time.time())
        if not wait and re.search(r"\b418\b", text):
            wait = 120
        # 单查与在途查询遵守明确期限。没有期限时仍按原生轮询，不额外阻断其他退出。
        if explicit and not wait: return False
        now = time.monotonic()
        ex.urgent_receipt = None
        if not wait and history and re.search(r"\b429\b", text):
            ex.history_delay = min(60, max(10, 2 * getattr(ex, "history_delay", 0)))
            ex.urgent_receipt = SimpleNamespace(key=history, after=now + ex.history_delay, crossed=False)
        ex.receipt_after = max(getattr(ex, "receipt_after", 0), now + (wait or 60))
        return True

def _child_trades(ex, current, row):
    if time.monotonic() < getattr(ex, "receipt_after", 0): return
    # 成交明细用子号取一次。委托时间只用来查找，不当作成交时间。
    try:
        since = datetime.fromtimestamp(row["timestamp"]/1000, UTC) if row.get("timestamp") else current.order_date_utc
        fills = ex.get_trades_for_order(row.get("id_stop") or row["id"], current.ft_pair, since, count=0)
        if _fills(dict(row, trades=fills)): row["trades"] = fills
    except FreqtradeException as error:
        _receipt_backoff(ex, error)
        logging.warning("退出成交明细待核")

def _state(bot, trade, order_id, action_order=None, **kw):
    # 启动列表里原本在挂的止损，可能在前一笔入场回调中已经成交结算。不能再用它扣一次余仓。
    if action_order and (child := action_order.get("id_stop")):
        o = trade.select_order_by_order_id(order_id)
        if o and o.ft_order_tag == "child:" + str(child) and not o.ft_is_open and o.funding_fee is not None and o.safe_filled:
            qty = action_order.get("filled") or 0
            if action_order.get("status") not in NON_OPEN_EXCHANGE_STATES or qty < o.safe_filled: return False
            if trade.is_open and qty == o.safe_filled:
                # 同量只补迟到的时间和手续费，不让入场回调再次扣减仓位。
                if not o.order_filled_utc or not trade.fee_updated(trade.exit_side):
                    if not o.order_filled_utc: _receipt_fee(bot.exchange, trade, o, action_order)
                    _child_fee(bot, trade, o, action_order)
                    _replay(trade)
                    Trade.commit()
                return False
        # 原生轮询自己处理 closed；启动、历史同步及过期子单全平都走同一个保护和通知入口。
        if (trade.is_open and o and o.ft_order_side == "stoploss" and action_order.get("status") in NON_OPEN_EXCHANGE_STATES
                and (not kw.get("stoploss_order") and not kw.get("send_msg", True)
                     or kw.get("stoploss_order") and kw.get("send_msg", True) and (POLL.get() is not trade or action_order["status"] == "expired"))):
            return _apply_stop_history(bot, trade, action_order)
    # 原生先从历史导入时也得认出这张减仓单，不能让回执到达时间推进资金费起点。
    if (action_order and trade.is_open and action_order.get("status") in NON_OPEN_EXCHANGE_STATES
            and 0 < (action_order.get("filled") or 0) < trade.amount and action_order.get("side") == trade.exit_side
            and action_order.get("type") == "market" and action_order.get("reduceOnly") is True
            and (current := trade.select_order_by_order_id(order_id)) and current.funding_fee is None):
        client = action_order.get("clientOrderId")
        if action_order.get("receipt") or client and str(K.get_value(f"pending.exit.{trade.id}")).split(":")[1:2] == [client]:
            action_order = dict(action_order, receipt=True)
            _receipt_fee(bot.exchange, trade, current, action_order)
    return _state.native(bot, trade, order_id, action_order, **kw)
_state.native = getattr(FreqtradeBot.update_trade_state, "native", FreqtradeBot.update_trade_state)

def _snapshot(current, order):
    # 原生在 update_orders 里立即提交；提交前就不能用恢复时间填空，也不能让旧回报重开终态。
    if not order.get("id_stop") and not order.get("receipt"): return _snapshot.native(current, order)
    known = not current.ft_is_open and current.safe_filled
    if known and (order.get("status") not in NON_OPEN_EXCHANGE_STATES or (order.get("filled") or 0) < known):
        order["stale"] = True
        return
    old = current.order_filled_utc if known and current.funding_fee is not None and order.get("filled") == known else None
    _snapshot.native(current, order)
    if current.safe_filled and not current.ft_is_open:
        stamp = _fill_time(order)
        current.order_filled_date = datetime.fromtimestamp(stamp/1000, UTC) if stamp else old
_snapshot.native = getattr(Order.update_from_ccxt_object, "native", Order.update_from_ccxt_object)

def _stop_fee(bot, trade, current, order):
    if order.get("stale") or order.get("defer_funding"): return
    if trade.is_open and not current.ft_is_open and current.safe_filled and ("wait_fee" in order or order.get("id_stop")):
        if order.get("wait_fee") and current.funding_fee is None: current.funding_fee = 0.
        if current.ft_order_side != trade.entry_side:
            # 钱包可能先扣了部分成交，结算前还原本笔和其余尚未入账的量。
            pending = (o for o in trade.select_filled_orders() if o is current or (o.ft_order_tag or "").startswith("child:") and o.funding_fee is None)
            trade.amount = float(_booked(trade) + sum(Decimal(str(o.safe_amount_after_fee)) for o in pending))
    if (order.get("id_stop") or order.get("receipt")) and order.get("filled") and not current.ft_is_open:
        return _child_fee(bot, trade, current, order)
    _stop_fee.native(bot, trade, current, order)
_stop_fee.native = getattr(FreqtradeBot.handle_order_fee, "native", FreqtradeBot.handle_order_fee)

def _child_fee(bot, trade, current, order):
    missing = not trade.fee_updated(trade.exit_side) and not bot.exchange.order_has_fee(order)
    if not order.get("checked_child") and (missing and not _fills(order) or order.get("id_stop") and not _fill_time(order)):
        _child_trades(bot.exchange, current, order)
    if trade.is_open and order.get("id_stop") and current.funding_fee is None and current.safe_filled < trade.amount and _fill_time(order):
        _receipt_fee(bot.exchange, trade, current, order)
    if stamp := _fill_time(order): current.order_filled_date = datetime.fromtimestamp(stamp/1000, UTC)
    if missing and (not _fills(order) or any(t.get("cost") is None for t in order["trades"])): return
    _stop_fee.native(bot, trade, current, order)

def _undated(trade, since):
    # 子单在交收区间内创建，尚缺成交时间的已记部分也在回读总额内。
    return sum(o.funding_fee for o in trade.select_filled_orders("stoploss") if o.funding_fee and not o.order_filled_utc
               and (o.ft_order_tag or "").startswith("child:") and o.order_date_utc >= since)

def _funding(trade, funding_fee):
    # 流水读不到，原生给 0。本段已经记过的不能因此抹掉。
    if funding_fee: funding_fee -= _undated(trade, trade.date_last_filled_utc)
    else: funding_fee = trade.funding_fee_running or 0.
    _funding.native(trade, funding_fee)
_funding.native = getattr(Trade.set_funding_fees, "native", Trade.set_funding_fees)

def _sort(trade):
    trade.orders.sort(key=lambda o: o.order_filled_utc or o.order_date_utc)

def _replay(trade):
    _sort(trade)
    trade.recalc_trade_from_orders(is_closing=not trade.is_open)
    if trade.is_open: _funding.native(trade, trade.funding_fee_running)

def _closed_fee(trade, order, recalculating=False):
    # 成交时间在原生查费后才最终确认，每次计算前按实成交重排。
    if any((o.ft_order_tag or "").startswith("child:") for o in trade.orders):
        _sort(trade)
        if (recalculating and order.order_filled_utc and not _booked(trade)
                and (last := trade.select_order(is_open=False, only_filled=True)) and last.order_filled_utc
                and (trade.is_open and order.ft_order_side == trade.exit_side and last.ft_order_side == "stoploss"
                     and last.order_filled_utc > order.order_filled_utc
                     or not trade.is_open and order.ft_order_side == "stoploss" and last.ft_order_side != trade.entry_side)):
            # 先按实成顺序重算末笔前的余仓，再交原生按末笔结算。已平仓补时间不重发通知。
            with Trade.session.no_autoflush:
                last.ft_is_open = True
                try: trade.recalc_trade_from_orders()
                finally: last.ft_is_open = False
            order = last
            if not trade.is_open:
                trade.close_date = last.order_filled_utc
                if last.ft_order_side == trade.exit_side and last.ft_order_tag: trade.exit_reason = last.ft_order_tag
        elif recalculating and not trade.is_open:
            # 补普通卖单的手续费只重算整仓，不改写末笔。
            return trade.recalc_trade_from_orders(is_closing=True)
    result = _closed_fee.native(trade, order, recalculating)
    if trade.is_open and trade.funding_fee_running and order.ft_order_side in (trade.exit_side, "stoploss"):
        _funding.native(trade, trade.funding_fee_running)
    return result
_closed_fee.native = getattr(Trade.update_trade, "native", Trade.update_trade)

def _closed_times(ex):
    # 原生补费不再查已知费率的平仓。只按子号补足成交时间，不重复触发退出。
    from sqlalchemy import select
    for o in Order.session.scalars(select(Order).join(Trade).filter(
            Trade.is_open.is_(False), Order.ft_order_side == "stoploss", Order.ft_order_tag.startswith("child:"),
            Order.ft_is_open.is_(False), Order.filled > 0, Order.order_filled_date.is_(None))):
        row = dict(id=o.ft_order_tag[6:], filled=o.safe_filled)
        _child_trades(ex, o, row)
        if stamp := _fill_time(row):
            o.order_filled_date = datetime.fromtimestamp(stamp/1000, UTC)
            o.trade.update_trade(o, recalculating=True)
            Trade.commit()

def _start(bot):
    _start.native(bot)
    # 原生定时任务在本轮退出之后运行，重启从数据库找未核回执。
    if not bot.config["dry_run"] and not bot._schedule.get_jobs("closed-stop"):
        bot._schedule.every().minute.do(_closed_times, bot.exchange).tag("closed-stop")
_start.native = getattr(FreqtradeBot.startup, "native", FreqtradeBot.startup)

def _apply_stop_history(bot, trade, row):
    try:
        return bot.update_trade_state(trade, row["id"], row, stoploss_order=True, send_msg=False)
    finally:
        if not trade.is_open:  # 已平仓后刷新余额也可能报错，通知前先锁同向入场。
            trade.exit_reason = ExitType.STOPLOSS_ON_EXCHANGE.value
            bot.handle_protections(trade.pair, trade.trade_direction)
            bot._notify_exit(trade, "stoploss", True)

def _receipt_fee(ex, trade, current, row):
    # 原生按收到回报的时间填空。没有完整成交时只记数量，保留上笔交收起点。
    current.order_filled_date = None
    if not _fill_time(row):
        _child_trades(ex, current, row)
        row["checked_child"] = True
    if ex._config["dry_run"]: return
    if current.funding_fee is None: current.funding_fee = 0.
    stamp = _fill_time(row)
    if not stamp: return
    since = trade.date_last_filled_utc
    start = int(since.timestamp()*1000)
    if stamp <= start: return
    paid = row.get("id_stop") and current.funding_fee
    if paid:
        orders = trade.select_filled_orders()
        first = trade.date_entry_fill_utc or trade.open_date_utc
        # 按实际成交分段，上一笔交收和它之前的流水都不再扣。
        since = max((o.order_filled_utc for o in orders if o.funding_fee and o.order_filled_utc
                     and o.order_filled_utc < current.order_date_utc), default=first)
        booked = sum(o.funding_fee for o in orders if o is not current and o.funding_fee
                     and (o.order_filled_utc > since if o.order_filled_utc else o.order_date_utc >= since))
    else: booked = _undated(trade, since)
    if time.monotonic() < getattr(ex, "receipt_after", 0):
        row["defer_funding"] = True
        return
    # get_funding_fees 在请求失败时也返回 0。沿用原生分页，失败时只记仓量，下轮再认交收。
    try:
        fees = ex._get_funding_fees_from_exchange
        later = fees(trade.pair, stamp, count=0)
        total = fees(trade.pair, since, count=0)
        amount = total - later - booked
        if paid and not any(np.isclose(v, paid, rtol=0, atol=1e-10) for v in (amount, total - booked)):
            # 成交前可以净付零。按对答案用的交收档分段，只有交易所流水能核回原账才重分摊。
            # 不用同一流水反算的浮动额作证，也不随持仓天数增加回读。
            start = int(since.timestamp()*1000)
            if not any(np.isclose(total - booked - fees(trade.pair, t, count=0), paid, rtol=0, atol=1e-10)
                       for h in (1, 2, 4, 8) if (t := stamp - h * 3600000) > start):
                # 前单若晚入账，已经扣过子单费用。只多核一段，合计能对平才保留原分摊。
                previous = max((o.order_filled_utc for o in orders if o.funding_fee and o.order_filled_utc
                                and o.order_filled_utc < since), default=first)
                prior = sum(o.funding_fee for o in orders if o.funding_fee and o.order_filled_utc == since)
                amount = paid if previous < since and np.isclose(
                    fees(trade.pair, previous, count=0) - prior - booked - later, paid, rtol=0, atol=1e-10) else None
        if later != fees(trade.pair, stamp, count=0): raise TemporaryError("跨交收，稍后重读")
        if amount is None:
            # 原生从残缺流水扣过整笔子单，立即平仓前只把成交后的实付交给原生，不抹已记费用。
            if total and since == trade.date_last_filled_utc and _undated(trade, since):
                _funding.native(trade, later)
            raise TemporaryError("交收历史不足，保留子单已记费用")
    except FreqtradeException as error:
        _receipt_backoff(ex, error)
        row["defer_funding"] = True
        logging.warning("减仓资金费待核")
        return
    current.funding_fee = amount
    trade.funding_fee_running = later


def _retry_receipt(bot, trade):
    # 晚到的明细只能补时间和费用，不能第二次扣减余仓。
    for current in trade.select_filled_orders():
        if current.order_filled_utc or not current.ft_order_tag: continue
        if current.ft_order_side == "stoploss" and current.ft_order_tag.startswith("child:") and current.funding_fee is not None:
            row = dict(current.to_ccxt_object(), id_stop=current.ft_order_tag[6:], side=trade.exit_side)
        elif current.ft_order_side == trade.exit_side and current.order_type == "market": row = current.to_ccxt_object()
        else: continue
        _receipt_fee(bot.exchange, trade, current, row)
        if _fill_time(row):
            amount, paid = trade.amount, trade.max_stake_amount
            _child_fee(bot, trade, current, row)
            _replay(trade)
            # 累计入场本金没增加才保留钱包下修。中断的加仓按原生重算的数量补保。
            if trade.max_stake_amount <= (paid or 0.): trade.amount = amount
            Trade.commit()


def _stopped(trade):
    return sum((Decimal(str(o.safe_amount_after_fee)) for o in trade.select_filled_orders("stoploss")
                if o.funding_fee is not None and (o.ft_order_tag or "").startswith("child:")), Decimal(0))

def _recover_exit(bot, trade, key, stop_price, *, check_floor=False):
    pending = K.get_value(key)
    if not pending: return
    stamp, client, known, size, end, reason, stopped = (str(pending).split(":", 6) + [""] * 6)[:7]
    start, tag = int(stamp), reason or "uncovered"
    if known == "throttle":
        if time.time_ns() // 1000000 < int(end): raise DDosProtection("交易所要求稍后重试")
        K.delete_value(key)
        return
    def remember(oid):
        nonlocal known
        K.store_value(key, f"{stamp}:{client}:{oid}:{size}:{end}:{tag}:{stopped}")
        if not known: logging.getLogger(__name__).info("按单号查回发单")
        known = oid
    children = [o.order_date_utc for o in trade.orders if (o.ft_order_tag or "").startswith("child:")
                and (o.ft_is_open or o.safe_filled and o.funding_fee is None)]
    def interrupted(order):
        return not order.ft_is_open and order.safe_filled and _booked(trade) < Decimal(str(trade.amount))
    cut = not children and tag in ("减", "收")
    deferred = cut and trade.get_custom_data("deferred_floor", 0)
    order = not children and known and trade.select_order_by_order_id(known)
    fresh = (cut and (check_floor or deferred) and order and order.ft_is_open and order.ft_order_tag == tag and order.status == "open"
             and order.order_update_date and order.order_update_date.replace(tzinfo=UTC) >= bot.strategy._loop_at)
    if (order and order.status in NON_OPEN_EXCHANGE_STATES
            and not order.ft_is_open and not interrupted(order) and bot.strategy._same(trade)):
        if client and order.ft_order_side == trade.exit_side and order.order_type == "market" and order.safe_filled and not order.ft_order_tag:
            order.ft_order_tag = trade.exit_reason = tag
            Trade.commit()
        K.delete_value(key)  # 原生已确认这张退出单的终态。
        return
    now = time.monotonic()
    if now < getattr(bot.exchange, "receipt_after", 0):
        urgent = getattr(bot.exchange, "urgent_receipt", None)
        if not (urgent and urgent.key == key and urgent.crossed and now >= urgent.after
                and sum(o.safe_remaining for o in trade.open_sl_orders) < trade.amount):
            raise TemporaryError("查询退出受限")
    try: orders = bot.exchange.fetch_orders(trade.pair, min([datetime.fromtimestamp(start / 1000, UTC), *children]), receipts=True)
    except TemporaryError as error:
        if _receipt_backoff(bot.exchange, error, history=key) or not fresh: raise
        return True
    bot.exchange.history_delay, bot.exchange.urgent_receipt = 0, None
    # 终态缺量或成交倒退时保留本轮单查，继续判穿线。同量终态或更多成交仍核账。
    if fresh and not any(o.get("id") == known and (not client or o.get("clientOrderId") == client)
                         and o.get("filled") is not None and (o["filled"] > order.safe_filled
                              or o["filled"] == order.safe_filled and o.get("status") in NON_OPEN_EXCHANGE_STATES)
                         for o in orders): return True
    # 单查还没回时，历史里已终结的子单也要先交还父单，不能一直阻住另一笔退出。
    for o in orders:
        if o.get("id_stop") and o.get("status") in NON_OPEN_EXCHANGE_STATES:
            parent = trade.select_order_by_order_id(o["id"])
            if (parent and (parent.ft_is_open or parent.funding_fee is None) and parent.ft_order_tag == "child:" + str(o["id_stop"])
                    and o.get("filled") is not None and o["filled"] >= parent.safe_filled):
                _apply_stop_history(bot, trade, o)
                if not trade.is_open: return
    absent = False
    if client and not any(o.get("clientOrderId") == client for o in orders):
        # 下单超时不等于没送达。过了签名有效期，仍须按原客户号核对历史、在途和实仓。
        deadline = int(end) if end else start + int(bot.strategy._exit_read()[0])
        if not known and (time.time_ns() // 1000000 <= deadline + 1000 or trade.has_open_orders):
            raise TemporaryError("退出终态未明")
        # 每轮单查一次。已见过的回执或在途单，不能凭查无此单清掉。
        try: row = bot.exchange.fetch_order(client, trade.pair, {"origClientOrderId": client}, count=0)
        except TemporaryError as error:
            _receipt_backoff(bot.exchange, error, explicit=True)
            raise
        except InvalidOrderException as e:
            if known or not isinstance(e.__cause__, ccxt.OrderNotFound): raise TemporaryError("退出单查未明") from e
            try: active = bot.strategy._exit_read(trade)
            except (ccxt.RateLimitExceeded, ccxt.DDoSProtection) as err:
                _receipt_backoff(bot.exchange, err, explicit=True)
                raise DDosProtection("查询退出受限") from err
            except ccxt.BaseError as err: raise TemporaryError("退出在途未明") from err
            for o in active:
                if o.get("clientOrderId") == client and o.get("id"): remember(o["id"])
            if any(o.get("side") == trade.exit_side or o.get("clientOrderId") == client for o in active):
                raise TemporaryError("退出仍在途")
            if size and trade.amount != float(size):
                # 只能用发单后已确认的止损成交解释余仓变化，不能拿钱包先改的数量当凭据。
                sold = _stopped(trade) - Decimal(stopped or 0)
                if sold <= 0 or Decimal(size) - sold != Decimal(str(trade.amount)) or _booked(trade) != Decimal(str(trade.amount)):
                    raise TemporaryError("退出余仓未核清")
            absent = True
        else:
            if not row.get("id") or row.get("clientOrderId") != client or known and row["id"] != known:
                raise TemporaryError("退出单号待核")
            if not known: remember(row["id"])
            if row.get("status") not in NON_OPEN_EXCHANGE_STATES and not (cut and row.get("status") == "open") or row.get("symbol") != trade.pair or row.get("filled") is None:
                raise TemporaryError("退出终态未明")
            orders = [*orders, row]  # 按历史回执的同一套规则核对成交、实仓和标签。
    live = {o["id"] for o in orders if client and not absent and o.get("id_stop") and o["status"] == "open"
            and MISSING.get((trade.pair, o["id"])) == "open"}
    def same(sold=0):
        # 钱包已扣在途子单成交，原生到终态才入账。钱包先下修过持仓时不能再扣一次。
        if live and _booked(trade) <= Decimal(str(trade.amount)):
            sold += sum(o.safe_filled for o in trade.open_sl_orders if o.order_id in live)
        return bot.strategy._same(trade, sold)
    def matches(o, amount):
        return (o.get("timestamp") or 0) >= start and o.get("amount") in (amount, bot.exchange.amount_to_contract_precision(trade.pair, amount))
    settled = None
    for o in orders:
        if client and o.get("clientOrderId") != client or known and o["id"] != known: continue
        if o.get("side") != trade.exit_side or o.get("reduceOnly") is not True or o.get("type") != "market": continue
        old = Order.order_by_id(o["id"], trade.pair)
        if old and (old.ft_trade_id != trade.id or old.ft_order_side != trade.exit_side): continue
        if not old and not client and not matches(o, trade.amount): continue
        if client and not known and o.get("id"): remember(o["id"])
        if o.get("status") in NON_OPEN_EXCHANGE_STATES and o.get("filled") is not None: settled = o["filled"]
        elif o.get("status") != "open": raise TemporaryError("退出终态未明")
        if old and interrupted(old):
            # 原生先提交委托。仅当这笔终态成交恰好解释差额时，继续走下方实仓核对和原生记账。
            if not (client and settled == old.safe_filled and 0 <= _booked(trade) == Decimal(str(trade.amount)) - Decimal(str(old.safe_amount_after_fee))):
                raise TemporaryError("退出余仓未核清")
        elif old:
            if not old.ft_is_open:
                # 原生已按实仓认回部分成交，只补退出原因，重复记账会误平余仓。
                if not old.ft_order_tag and old.safe_filled and old.safe_filled == o.get("filled"):
                    before = float(Decimal(str(trade.amount)) + Decimal(str(old.safe_filled)))
                    if client or matches(o, before):
                        old.ft_order_tag = trade.exit_reason = tag
                        Trade.commit()
                continue
            if old.ft_order_tag != tag: continue
        filled, price = o.get("filled") or 0, o.get("average") or o.get("price")
        if o["status"] != "open" and filled:
            sold = filled
            if size and trade.amount < float(size) and (held := Decimal(str(trade.amount))) < (booked := _booked(trade)):
                # 原生可能已按钱包减过这笔。发单前仓量、止损增量和成交账须能还原同一笔差额。
                if booked != Decimal(size) - (_stopped(trade) - Decimal(stopped or 0)) or booked - held != Decimal(str(filled)):
                    raise TemporaryError("退出余仓未核清")
                sold = 0
            if not price or not same(sold): raise TemporaryError("退出成交待对账")
        if not old:
            if o["status"] != "open" and not filled: continue
            old = Order.parse_from_ccxt_object(o, trade.pair, trade.exit_side, price=price or stop_price)
            trade.orders.append(old)
        old.ft_order_tag = trade.exit_reason = tag
        if o["status"] != "open" and 0 < filled < trade.amount: o = dict(o, receipt=True)
        try:
            bot.update_trade_state(trade, o["id"], o, send_msg=False)
        finally:
            if not trade.is_open:
                # 认回模式原生只锁不通知。平仓后刷新余额失败时还没锁，先补保护再报成交。
                if not bot.strategy.is_pair_locked(trade.pair, side=trade.trade_direction):
                    bot.handle_protections(trade.pair, trade.trade_direction)
                if trade.exit_reason == ExitType.STOPLOSS_ON_EXCHANGE.value: bot._notify_exit(trade, "stoploss", True)
                else: bot._notify_exit(trade, old.order_type, fill=True, sub_trade=False, order=old)
        if not trade.is_open:
            K.delete_value(key)
            return
        if cut and old.ft_is_open and (check_floor or deferred): return True  # 历史仍在途，交原生判上调线。
    # 单查和历史均确认止损子单还在执行。另一单终结后核清实成量，下一步只退未覆盖的余量。
    if settled is None and not absent: raise TemporaryError("退出终态未明")
    if (any(o["side"] == trade.exit_side and o["status"] == "open" and o["id"] not in live for o in orders)
            or any((o.ft_order_tag or "").startswith("child:") and o.order_id not in live for o in trade.open_sl_orders)
            or ((not live or settled) and not same())):
        raise TemporaryError("退出待交易所对账")
    if not live: K.delete_value(key)  # 止损子单未结，下轮继续核对。


def _booked(trade):
    return sum(Decimal(str(o.safe_amount_after_fee)) * (1 if o.ft_order_side == trade.entry_side else -1)
               for o in trade.select_filled_orders())


def _handle_trade(bot, trade):
    _retry_receipt(bot, trade)
    # 有止损时原生会跳过补挂入口。先认回上一轮退出，再让原生决定剩余仓位。
    def protect(error):
        # 单查未回仍可按列表补挂。原生只有读到触发子单才把类型改成 stoploss，已知在途量不能再盖一次。
        stops = trade.open_sl_orders
        if not trade.is_open or not stops or trade.id in bot.strategy._stop_attempted: return
        if isinstance(error.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)): return
        short = sum(o.safe_remaining for o in stops) < trade.amount and all(
            (trade.pair, o.order_id) not in MISSING and not o.safe_filled and not (o.ft_order_tag or "").startswith("child:") for o in stops)
        if short or all((state := MISSING.get((trade.pair, o.order_id))) in (False, "timeout")
                        or state is True and o.order_type != "stoploss" for o in stops):
            _create_stop(bot, trade, trade.stoploss_or_liquidation, uncertain=error)
    try: cut = _recover_exit(bot, trade, f"pending.exit.{trade.id}", trade.stoploss_or_liquidation, check_floor=True)
    except DDosProtection: raise
    except (ExchangeError, PricingError) as error:
        protect(error)
        raise
    if cut: protect(TemporaryError("减仓在途"))
    if not trade.is_open: return True
    if stops := trade.open_sl_orders:
        # 触发后的子单单查未回，历史仍可能确认首次成交、在途量或终态。
        waiting = {o.order_id: o for o in stops if MISSING.get((trade.pair, o.order_id)) is True
                   and o.safe_remaining and (o.ft_order_tag or "").startswith("child:")}
        if waiting:
            try: rows = bot.exchange.fetch_orders(trade.pair, min(o.order_date_utc for o in waiting.values()))
            except DDosProtection: raise
            except ExchangeError as exc:
                if isinstance(exc.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)): raise
                rows = ()
            for row in rows:
                if (o := waiting.get(row["id"])) and o.ft_order_tag == "child:" + str(row.get("id_stop")):
                    _apply_stop_history(bot, trade, row)
                    if not trade.is_open: return True
                    if o.ft_is_open: MISSING[trade.pair, o.order_id] = "open"
        # 重载可能先按钱包减去未结单的已成量。用终态成交作基数，子单只减一次。
        closing = [o for o in trade.open_sl_orders if MISSING.get((trade.pair, o.order_id)) == "open"]
        def reduce_left(price):
            # 已知在途的扣委托全量，单查未回的只扣已成量。实仓已含成交，只扣仍在途的余量。
            booked = _booked(trade)
            left = booked - sum(Decimal(str(o.safe_amount if o in closing else o.safe_filled)) for o in trade.open_sl_orders)
            try:
                bot.wallets.update()
                owned = bot.wallets.get_owned(trade.pair, trade.base_currency)
                left = min(left, Decimal(str(owned)) - sum(Decimal(str(o.safe_remaining)) for o in closing))
            except DDosProtection: raise
            except Exception as exc:
                if any(isinstance(err, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)) for err in (exc, exc.__cause__)):
                    raise DDosProtection("查询实仓受限") from exc
                logging.getLogger(__name__).warning("未能刷新实仓，按成交账只减未覆盖量")
            else:
                if (Decimal(str(owned)) == booked > Decimal(str(trade.amount))
                        and not any(o.safe_filled for o in trade.open_sl_orders)):
                    _replay(trade)  # 最新实仓印证成交账，撤掉此前钱包的临时下修。
                    Trade.commit()
            left = float(left)
            if left <= 0 or trade.select_order(trade.exit_side, is_open=True): return False
            lot = bot.exchange.amount_to_contract_precision(trade.pair, left)
            return _exit_uncovered(bot, trade, price, lot if closing or lot < trade.amount else None) if lot else False
        if closing: return reduce_left(trade.stoploss_or_liquidation)
        if (K.get_int_value("pending.stop." + trade.pair) == trade.id
                and all(o.safe_remaining < trade.amount for o in trade.open_sl_orders) and not bot.strategy._exact(trade)):
            if trade.select_order(trade.exit_side, is_open=True): return False
            return _exit_uncovered(bot, trade, trade.stoploss_or_liquidation)
        missing = {MISSING.get((trade.pair, o.order_id)) for o in trade.open_sl_orders}
        # 历史确认最后一张止损已终结，或普通止损超时且其余号只报无单，余仓退出都要跟踪回执。
        if (not missing or missing - {False} == {"timeout"}) and not trade.select_order(trade.exit_side, is_open=True):
            prior = None
            try:
                try:
                    if not bot.strategy._same(trade) and bot.strategy.wallets.get_owned(trade.pair, trade.base_currency) == 0: return False
                except TemporaryError as e:  # 钱包超时仍查列表，确认缺保照常退出。
                    if isinstance(e, DDosProtection) or isinstance(e.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)): raise
                try: bot.strategy._checked(trade)
                except StopIteration:
                    # 新线没查到，旧单仍足额才留仓并本地盯新线。已确认缺保或撤过的旧单不能作数。
                    if trade.enter_tag != "ETHBreak" or trade.is_short or K.get_int_value("pending.stop." + trade.pair) == trade.id: raise
                    prior = max((o.stop_price for o in trade.open_sl_orders
                                 if MISSING.get((trade.pair, o.order_id)) == "timeout" and (trade.pair, o.order_id) not in REPLACING
                                 and o.safe_remaining >= trade.amount and 0 < (o.stop_price or 0) < trade.stoploss_or_liquidation), default=None)
                    if not prior: raise
                    bot.strategy._checked(trade, prior)  # 复核也没能证明足额时，保留首次查无合格止损的结论。
                    bot.strategy._unread_stops.add(trade.pair)
            except DDosProtection: raise
            except Exception as e:
                if any(isinstance(err, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)) for err in (e, e.__cause__)): raise DDosProtection("查询止损受限") from e
                # 列表已确认缺保，退出被拒后即使重启、再超时，也不能把本地旧单当保护。核回足额单由 _checked 清除。
                if trade.open_sl_orders and (isinstance(e, StopIteration) or prior):
                    K.store_value("pending.stop." + trade.pair, trade.id)
                if K.get_int_value("pending.stop." + trade.pair) == trade.id or not isinstance(e, (TemporaryError, ccxt.BaseError)) or not any(MISSING.get((trade.pair, o.order_id)) == "timeout"
                        and o.safe_remaining >= trade.amount and (trade.pair, o.order_id) not in REPLACING for o in trade.open_sl_orders):
                    return _exit_uncovered(bot, trade, trade.stoploss_or_liquidation)
                bot.strategy._unread_stops.add(trade.pair)
    # 减仓在途，补挂失效后仍按上调线退出。足额追平才交还交易所的标记价触发。
    if trade.enter_tag == "ETHBreak":
        old = trade.get_custom_data("deferred_floor", 0)
        floor = max(old, trade.stoploss_or_liquidation or 0) if cut else old
        if floor and any(o.safe_remaining >= trade.amount and (o.stop_price or 0) >= floor
                         and not (o.ft_order_tag or "").startswith("child:") and (trade.pair, o.order_id) not in REPLACING
                         and o.order_update_date and o.order_update_date.replace(tzinfo=UTC) >= bot.strategy._loop_at
                         for o in trade.open_sl_orders):
            floor = 0.
        if old != floor: trade.set_custom_data("deferred_floor", floor)
    bot.strategy._deferred_rate = None
    closed = _handle_trade.native(bot, trade)
    if closed or (rate := bot.strategy._deferred_rate) is None: return closed
    if sell := trade.select_order(trade.exit_side, is_open=True):
        if sell.safe_remaining >= trade.amount or Decimal(str(sell.safe_amount)) >= _booked(trade): return False
        # 原生下单会先定量再撤单。这里先撤小单、记入撤单时的成交，再按剩余仓位退出。
        try:
            if bot.handle_similar_open_order(trade, rate, trade.amount, trade.exit_side): return False
        except PricingError:
            # 补价在成交入账之后。只有小单已终结、余仓核平才沿用触线时的报价。
            if trade.has_open_orders or sell.status not in NON_OPEN_EXCHANGE_STATES or sell.filled is None or _booked(trade) != Decimal(str(trade.amount)): raise
        if not trade.is_open: return False
        _recover_exit(bot, trade, f"pending.exit.{trade.id}", rate)
    return reduce_left(rate) if stops else _exit_uncovered(bot, trade, rate)
_handle_trade.native = getattr(FreqtradeBot.handle_trade, "native", FreqtradeBot.handle_trade)


def _trail(bot, trade, order):
    # 退出在途时只缓追踪换单，保留旧保护和上调后的退出线。平仓撤单不走这里。
    pending = K.get_value(f"pending.exit.{trade.id}")
    if not pending or str(pending).split(":")[2:3] == ["throttle"]:
        return _trail.native(bot, trade, order)
    if trade.enter_tag == "ETHBreak" and (floor := trade.stoploss_or_liquidation) > max(order.get("stopPrice") or 0, trade.get_custom_data("deferred_floor", 0)):
        trade.set_custom_data("deferred_floor", floor)
_trail.native = getattr(FreqtradeBot.handle_trailing_stoploss_on_exchange, "native", FreqtradeBot.handle_trailing_stoploss_on_exchange)


def _tracked_exit(bot, trade, limit, exit_check, **kw):
    # 减仓丢了回执，再发一张就减两次，一律留号，查清再发。整仓退出只减仓，重发也平不过头，读不到保护时才留号。保留原生的数量、标签和返回值。
    def submit(): return _tracked_exit.native(bot, trade, limit, exit_check, **kw)
    if exit_check.exit_type == ExitType.EMERGENCY_EXIT: bot.strategy._refused = trade.id
    if exit_check.exit_type not in (ExitType.CUSTOM_EXIT, ExitType.PARTIAL_EXIT) or (
            exit_check.exit_type == ExitType.CUSTOM_EXIT and exit_check.exit_reason != "uncovered" and trade.pair not in getattr(bot.strategy, "_unread_stops", ())
            and not any((trade.pair, o.order_id) in MISSING for o in trade.open_sl_orders)):
        return submit()
    if trade.id in bot.strategy._exiting or K.get_value(f"pending.exit.{trade.id}"): return False
    if exit_check.exit_reason == "uncovered" and any(o.safe_filled and MISSING.get((trade.pair, o.order_id)) is True for o in trade.open_sl_orders):
        # 原生已判缺保。子单单查超时，交回本轮 reduce_left 核实已成量和实仓后退出。
        bot.strategy._deferred_rate = limit
        return False
    return _exit_uncovered(bot, trade, limit, submit=submit, tag=kw.get("exit_tag") or exit_check.exit_reason)
_tracked_exit.native = getattr(FreqtradeBot.execute_trade_exit, "native", FreqtradeBot.execute_trade_exit)


def _enter(bot, pair, *args, **kw):
    # 原生到下一轮才挂止损，加仓还先撤旧的。成交后当轮就挂，没挂成的照旧由下一轮核对、补挂或平掉。
    done = _enter.native(bot, pair, *args, **kw)
    for trade in Trade.get_trades([Trade.pair == pair, Trade.is_open.is_(True)]).all() if done else ():
        # 原生的汇总只含终态。未完成入场单保留原号，已成部分按累计量保护，终态以后仍让原生重算一次。
        part = sum(Decimal(str(o.safe_amount_after_fee)) for o in trade.open_orders if o.ft_order_side == trade.entry_side and o.safe_filled)
        if part:
            trade.amount = float(_booked(trade) + part)
            Trade.commit()
        if any(o.safe_remaining >= trade.amount for o in trade.open_sl_orders): continue
        try:
            if part: bot.create_stoploss_order(trade, trade.stoploss_or_liquidation)
            elif not trade.open_sl_orders: bot.handle_stoploss_on_exchange(trade)
        except FreqtradeException as error: logging.getLogger(__name__).warning("成交后没挂上止损，下一轮再核 %s", type(error).__name__)
        Trade.commit()
    return done
_enter.native = getattr(FreqtradeBot.execute_entry, "native", FreqtradeBot.execute_entry)


def _send(ex, **kw):
    # 没回音不等于没成交。先按这张的单号查，查到就当回执交原生入库、挂止损。没有这张或查不到，照旧报错，不在这里重发。
    from uuid import uuid4
    params = ex._params
    ex._params = dict(params, newClientOrderId=(client := params.get("newClientOrderId") or uuid4().hex))
    try: return _send.native(ex, **kw)
    except TemporaryError as error:
        if isinstance(error.__cause__, ccxt.OperationFailed) and not isinstance(error.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded, ccxt.InvalidNonce)):  # 这三种明说了没收
            for wait in 0, 1, 2:
                if time.monotonic() < getattr(ex, "receipt_after", 0): break
                time.sleep(wait)
                try:
                    row = ex.fetch_order(client, kw["pair"], {"origClientOrderId": client}, count=0)
                    if row: logging.getLogger(__name__).info("按单号查回发单")
                    return row
                except ExchangeError as lookup:
                    if _receipt_backoff(ex, lookup): break  # 保留原来的发单超时，减仓仍须记下这张单号。
        raise
    finally: ex._params = params
_send.native = getattr(Exchange.create_order, "native", Exchange.create_order)


def _exit_uncovered(bot, trade, stop_price, partial=None, submit=None, tag="uncovered"):
    from uuid import uuid4
    key, client, ex = f"pending.exit.{trade.id}", uuid4().hex, bot.exchange
    bot.strategy._exiting.add(trade.id)  # 同轮先处理退出，不另起计划调仓。
    params = ex._params
    before, amount, start = len(trade.orders), trade.amount, time.time_ns() // 1000000
    stopped = _stopped(trade)
    ex._params = dict(params, newClientOrderId=client)
    try:
        if submit: return submit()
        bot.execute_trade_exit(trade, stop_price, ExitCheckTuple(ExitType.EMERGENCY_EXIT, "uncovered"), sub_trade_amt=partial)
    except DependencyException as error:
        cause = error.__cause__
        if len(trade.orders) == before and not isinstance(cause, ccxt.OperationRejected):
            msg = str(cause)
            try: msg = str(json.loads(msg[msg.index("{"):]).get("code"))
            except ValueError: pass
            window, wait = bot.strategy._exit_read()
            now = time.time_ns() // 1000000
            if msg in ("-1008", "-1003", "-1015") or wait and isinstance(cause, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)):
                if wait: K.store_value(key, f"{start}::throttle::{now + wait*1000}")
                raise
            if msg == {ccxt.InvalidOrder: "-2022", ccxt.InvalidNonce: "-1021"}.get(type(cause)):
                if msg == "-2022": bot.wallets.update()  # 止损可能已经成交，下一轮按最新实仓对账。
                raise TemporaryError(f"退出被拒 {msg}") from cause  # 原生会吞 InvalidOrder 后当拍再卖。
            end = now + int(params.get("recvWindow", window))
            K.store_value(key, f"{start}:{client}::{amount}:{end}:{tag}:{stopped}")  # 和当前仓位同一事务，兼容旧版前三段。
        # 原生先通知再记账，通知取价失败只补记已成交部分。
        for o in trade.orders[before:]:
            if trade.is_open and trade.amount == amount and o.ft_order_side == trade.exit_side and o.status in ("closed", "expired") and o.safe_filled:
                bot.update_trade_state(trade, o.order_id, o.to_ccxt_object())
        raise
    finally: ex._params = params
    return False


def _rounded_stop(bot, trade, stop_price):
    # 只认回实际能发出的数量。保留父单给原生记成交，不当作足额保护。
    lot = bot.exchange.amount_to_contract_precision(trade.pair, trade.amount)
    if not 0 < lot < trade.amount: return False
    probe = SimpleNamespace(id=trade.id, pair=trade.pair, amount=lot, exit_side=trade.exit_side,
                            is_short=trade.is_short, stoploss_or_liquidation=stop_price)
    try: bot.strategy._listed_stop(probe)
    except StopIteration: return False
    except (ccxt.DDoSProtection, ccxt.RateLimitExceeded) as e: raise DDosProtection("查询止损受限") from e
    except Exception: return True  # 结果不明不重复挂，仍走只减仓退出
    Trade.commit()
    return True


def _naked(trade, begin=None):
    # 止损发出去没挂上，从哪一刻起（毫秒）记进库，重启不重数。最多裸 30 秒，返回还剩多少毫秒，下一轮再补。
    # 剩的不够再走一轮（5 秒）就给 0，平掉。没记过给 None，照旧当场平。
    now, key = time.time_ns() // 1000000, "naked." + trade.pair
    owner, _, since = str(K.get_value(key)).partition(":")
    if owner != str(trade.id):
        if begin is None: return None
        K.store_value(key, f"{trade.id}:{(since := begin)}")
    left = 30000 + int(since) - now
    return left if 5000 < left <= 30000 else 0


def _create_stop(bot, trade, stop_price, uncertain=None):
    begin, lost = time.time_ns() // 1000000, None  # lost 是这次发的那张：没回音、明说不收或不够、没发
    missing = [(trade.pair, o.order_id) for o in trade.open_sl_orders if (trade.pair, o.order_id) in MISSING]
    if not uncertain and any(MISSING[k] for k in missing):
        # 暂不能撤换时仍保留已上调的退出线。实盘启用交易所止损后，原生不再本地判穿线。
        if trade.enter_tag == "ETHBreak" and len(trade.open_sl_orders) > 1 and stop_price > trade.get_custom_data("deferred_floor", 0):
            trade.set_custom_data("deferred_floor", stop_price)
        return False
    key = f"pending.exit.{trade.id}"
    pending = uncertain or K.get_int_value("pending.stop." + trade.pair) == trade.id or K.get_value(key)
    if missing or pending:
        absent = False
        for _ in range(2 if pending else 1):  # 断网恢复时只重查，未确认缺单不补发。
            try:
                bot.strategy._checked(trade)
                return True
            except StopIteration:
                absent = True
                break
            except Exception as e:
                if any(isinstance(exc, (DDosProtection, ccxt.DDoSProtection, ccxt.RateLimitExceeded)) for exc in (e, e.__cause__)):
                    if _naked(trade) == 0: break  # 限流也不能让裸着的仓过了时限还等
                    raise DDosProtection("查询止损受限") from e
                if not pending: return False
                if not isinstance(e, ccxt.OperationFailed): break
        if pending:
            try:
                if not uncertain: _recover_exit(bot, trade, key, stop_price)
            except DDosProtection: raise
            except (ExchangeError, PricingError) as e:
                if not absent or isinstance(e.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)): raise
                uncertain = e  # 退出回执未明，仍可补缺失的止损，不能因补挂失败重发市价单。
            if not trade.is_open: return False
            stop_price = trade.stoploss_or_liquidation  # 认回部分成交后，原生可能已上调止损
            if absent and _rounded_stop(bot, trade, stop_price): lost = False
            elif absent and (uncertain or (left := _naked(trade)) is None or left >= 10000):  # 一张最多卡 10 秒，剩的不够就不再发
                # 原生 bot 的补挂会在拒单后自行退出并吞下超时。只调交易所补挂接口，退出统一走下面一次。
                K.store_value("pending.stop." + trade.pair, trade.id)
                lost = False
                try:
                    bot.strategy._stop_attempted.add(trade.id)  # 只认本轮实发，超时未回也不重发。
                    o = bot.exchange.create_stoploss(pair=trade.pair, amount=trade.amount, stop_price=stop_price,
                        order_types=bot.strategy.order_types, side=trade.exit_side, leverage=trade.leverage)
                except DDosProtection: raise
                except ExchangeError as e:
                    if isinstance(e.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)): raise DDosProtection("补挂受限") from e
                    # 交易所明说已穿线，补挂不可能成功。只加快这一笔未决退出核对，别的查询继续等。
                    if uncertain and isinstance(e.__cause__, ccxt.OrderImmediatelyFillable):
                        urgent = getattr(bot.exchange, "urgent_receipt", None)
                        if urgent and urgent.key == key: urgent.crossed = True
                    if (lost := isinstance(e, TemporaryError)) and _naked(trade, begin) != 0:
                        try:
                            bot.strategy._checked(trade)
                            logging.getLogger(__name__).info("止损补挂已确认")
                            return True
                        except DDosProtection: raise
                        except StopIteration: lost = not _rounded_stop(bot, trade, stop_price)
                        except Exception as check:
                            if any(isinstance(err, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)) for err in (check, check.__cause__)): raise DDosProtection("查询止损受限") from check
                else:
                    order = Order.parse_from_ccxt_object(o, trade.pair, "stoploss", price=stop_price)
                    trade.orders.append(order)
                    if order.ft_is_open and order.safe_remaining >= trade.amount and not bot.exchange.stoploss_adjust(stop_price, o, trade.exit_side):
                        for name in "pending.stop.", "naked.": K.delete_value(name + trade.pair)
                        logging.getLogger(__name__).info("止损补挂已确认")
                        return True
            if trade.select_order(trade.exit_side, is_open=True): return False
            if uncertain: raise uncertain
            if lost is not False and _naked(trade, begin if lost else None): return False
            return _exit_uncovered(bot, trade, stop_price)
    bot.strategy._refused = None
    ok = _create_stop.native(bot, trade, stop_price)
    if not ok and trade.is_open:
        K.store_value("pending.stop." + trade.pair, trade.id)
        if bot.strategy._refused != trade.id: _naked(trade, begin)  # 明说不收的，原生已经在平，不等
    return ok
_create_stop.native = getattr(FreqtradeBot.create_stoploss_order, "native", FreqtradeBot.create_stoploss_order)
def _cancel_result(ex, order_id, pair, amount):
    row = _cancel_result.native(ex, order_id, pair, amount)
    # 撤单和单查都找不到时，原生用整仓量合成零成交。让原生保留小单，不发撤单成功通知。
    if (row and row.get("status") == "canceled" and not row.get("info")
            and (cut := Order.order_by_id(order_id, pair)) and cut.ft_is_open and cut.ft_order_tag in ("减", "收")
            and (row.get("amount") != cut.safe_amount or (row.get("filled") or 0) < cut.safe_filled)):
        raise InvalidOrderException("减仓撤单未确认")
    return row
_cancel_result.native = getattr(Exchange.cancel_order_with_result, "native", Exchange.cancel_order_with_result)

def _cancel_stop(self, order_id, pair, amount):
    if (pair, order_id) in MISSING and MISSING[pair, order_id] != "timeout" or (pair, order_id) in REPLACING: raise InvalidOrderException("单号待核对")
    if (trade := POLL.get()) and trade.is_open:
        if any(k == pair and state for (k, _), state in MISSING.items()):
            raise InvalidOrderException("上一单还没核清，保留当前保护")
        # 限流期间补挂也会被挡，换单前保留旧止损，原生照常读取成交。
        pending = str(K.get_value(f"pending.exit.{trade.id}") or "").split(":", 5)
        if pending[2:3] == ["throttle"] and time.time_ns() // 1000000 < int(pending[4]):
            raise DDosProtection("交易所要求稍后重试")
    REPLACING.add((pair, order_id))
    try: r = self.cancel_stoploss_order(order_id, pair)
    except DDosProtection: raise
    except TemporaryError as e:
        if isinstance(e.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)): raise
        raise InvalidOrderException("撤单未确认") from e
    if isinstance(r, dict) and r.get("id") == order_id:
        if r.get("filled") is not None and (r.get("status") == "canceled" or self.is_cancel_order_result_suitable(r)): return r
        if r.get("status") in (None, "canceled") and not r.get("filled") and (r.get("info") or {}).get("code") in ("200", 200): return dict(id=order_id, status="canceled", filled=0., fee={}, info=r["info"])
    try: row = self.fetch_stoploss_order(order_id, pair)
    except DDosProtection: raise
    except TemporaryError as e:
        if isinstance(e.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)): raise
        raise InvalidOrderException("撤单状态未知") from e
    if isinstance(row, dict) and row.get("id") == order_id and row.get("filled") is not None:
        if row.get("status") in ("closed", "triggered", "canceled") or row.get("id_stop") and row.get("status") == "expired" and row["filled"] > 0: return row
    raise InvalidOrderException("撤单未确认，保留原记录，按当前止损列表核对")
AAVE, ETH = "AAVE/USDT:USDT", "ETH/USDT:USDT"  # ETHBreak 只做 ETH，别的标签都只做 AAVE，登记见 #294、#284
IGNITE = {"ETH/USDT:USDT": "ETHUSDT", "BTC/USDT:USDT": "BTCUSDT", "BNB/USDT:USDT": "BNBUSDT"}  # 点燃只做这三个币
# D-01 的三条信号：标签后半截对应的出场叫法和基准小时数，登记见 #306。止损 25%，别的标签还是类上的 5%。
DEEP, DEEP_STOP = {"474": ("追踪回撤", 8), "490": ("止盈止损", 24), "398": ("追踪回撤", 24)}, .25
STEPS = {"ETHBreak.追": 4, "ETHBreak.满": 7}  # 分步加仓：许可用的标签，和加到几份。价位和每份多少钱在生产配置「分步」
REACH = 1.003  # 加仓最多比报价贵千分之三，再贵就不成交
HOUR, DAY, WARM, LAG = 3600000, 86400000, 2494, 72  # 毫秒；算信号要回看几根小时线；盘口日包次日才出，统一用 72 小时前的
FAPI, ARCHIVE = "https://fapi.binance.com/fapi/v1/", "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data/futures/um/daily/bookDepth/"
def deep_signals(c, v, b, d, a):
    """D-01 的三条信号，算法和登记的那一份逐格相同。五张表都是 小时×合约：收盘、成交量、主动买入量、买卖两边 1% 以内的挂单金额（已推迟 72 小时）。
    名次按此前 30 天成交额排，前二十进池，所以表里要有全市场排得进前二十的每一个，不只是名单里的。返回 8 小时一行的进场表和波动。"""
    hour, day = c.index, c.index.floor("D")
    turn = (v * c).groupby(day)
    daily = turn.sum(min_count=1).rolling(30, min_periods=1).sum().shift(1).where(turn.count() > 0).rank(axis=1, ascending=False)
    rank = daily.reindex(day).set_axis(hour)
    pool, b = rank <= 20, b.where(v != 0, 0)
    # 原生有这根、料没有，而三天内有过，才算没取到。池里有一个这样，名次和强弱就不准，这一刻谁都不开。
    lack = np.logical_or.reduce([(pool & v.notna() & x.isna() & x.notna().shift().rolling(72, min_periods=1).max().eq(1)).any(axis=1) for x in (b, d, a)])
    def book(x):
        x = x.where(x > 0)
        has = x.notna().groupby(day).any()
        want = has.cummax() & (daily <= 20)
        gone = (~has).where(want).where(has.any(axis=1), axis=0).rolling(30, min_periods=1).mean().shift()
        return x.ffill(limit=3).mask(gone.ge(.2).reindex(day).set_axis(hour))
    d, a, r = book(d), book(a), np.log(c).diff()
    mean = lambda x, n: x.rolling(n, min_periods=n).mean()
    total = lambda x, n: x.rolling(n, min_periods=n).sum()
    def score(x):
        x = x.replace([np.inf, -np.inf], np.nan)
        return x.div((x.where(pool) ** 2).mean(axis=1).rolling(672, min_periods=168).mean() ** .5, axis=0)
    late, ratio = r.shift(LAG), np.log(d / a)
    with np.errstate(all="ignore"):
        press = score(np.log(mean(d, 24) / mean((v - b) * c, 24)) - np.log(mean(a, 24) / mean(b * c, 24)))
        trend = score(total(r, 24) / r.rolling(24, min_periods=24).std() / 24 ** .5)
        refill = score((total(np.log(d).diff() * (late < 0), 336) - total(np.log(a).diff() * (late > 0), 336)) / 336 ** .5)
        thin = score(mean(ratio, 84) - mean(ratio, 672))
    pick = hour.hour % 8 == 0
    press, trend, refill, thin, rank, vol = (x[pick] for x in (press, trend, refill, thin, rank, r.rolling(336, min_periods=168).std()))
    ok = vol.notna().mul(~lack[pick], axis=0)
    return {"474": ok & (rank <= 20) & (press < -1) & (trend * press < 0),
            "490": ok & (rank <= 5) & (refill.shift() > 1.5) & (refill > 0) & (refill <= 1.5),
            "398": ok & (rank <= 5) & (thin < -1) & (thin.shift().abs() <= 1)}, vol
class BouncePair(IStrategy):
    timeframe = "1h"
    startup_candle_count = 102
    can_short = True
    stoploss = -0.05
    use_custom_stoploss = True
    minimal_roi = {}
    position_adjustment_enable = False
    high_minimum = "ETHBreak.minimum"  # 高价只开最小仓的起算时刻，换版不重算
    def __init__(self, config):
        super().__init__(config)
        # D-01 的料由后台线程备，全是公开数据。_ready 是备齐到哪一根小时线，_saved 是五张表做到并存下的那一根，_pause 之前不再问。
        self._web, self._job, self._ready, self._saved, self._pause, self._today = requests.Session(), None, None, 0, 0, None
        self._days, self._bars, self._book, self._frames, self._need, self._open = {}, {}, None, {}, {}, set()
    def ft_bot_start(self, **kwargs):
        super().ft_bot_start(**kwargs)
        # 原生启动核对在首轮前。图表和历史回放没有运行中的交易钱包。
        if self._stream() and self.wallets is not None:
            Exchange.receipt_headers = staticmethod(self._exit_read)
            Exchange.fetch_stoploss_order, Exchange.fetch_orders = _query_stop, _history
            Exchange.cancel_order_with_result = _cancel_result
            Trade.update_trade, Trade.set_funding_fees = _closed_fee, _funding
            Order.update_from_ccxt_object, FreqtradeBot.handle_order_fee = _snapshot, _stop_fee
            FreqtradeBot.update_trade_state = _state
            FreqtradeBot.startup = _start
    def bot_start(self, **kwargs):
        if self.config["runmode"] != RunMode.LIVE: return
        from contextvars import ContextVar
        api = self.dp._exchange._api
        send, fetch = api.fapiPrivatePostOrder, api.session.send
        opening = ContextVar("opening", default=False)
        self._intent = None
        def checked(*a, **kw):
            if not opening.get(): return fetch(*a, **kw)
            gate = os.open(Path(self.config["user_data_dir"]) / "risk", os.O_RDONLY)
            try:
                fcntl.flock(gate, fcntl.LOCK_SH)
                intent, self._intent = self._intent, None
                if not intent or not self._permitted(intent):
                    raise ccxt.InvalidOrder("entry permission expired")
                return fetch(*a, **kw)
            finally: os.close(gate)
        def post(q):
            if q.get("reduceOnly") in (True, "true"): return send(q)
            token = opening.set(True)
            try: return send(dict(q, maxRetriesOnFailure=0))
            finally: opening.reset(token)
        api.session.send, api.fapiPrivatePostOrder = checked, post
    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)
    def informative_pairs(self):
        pairs = self.dp.current_whitelist()
        return [(ETH, "1d")] * (ETH in pairs) + ([] if self._stream() else [(p, "1m", "mark") for p in pairs])
    def _breakout(self, dataframe):
        # hi20 是最近 20 根已收日线收盘价的最高值。缺一天、不足 20 根，或零点刚收的那根还没取到，就是空的，不开仓。
        # 真缺了一天，原生会先拿前一天的收盘价补一根零成交的，所以没成交的日线也算缺。
        try:
            day = self.dp.get_pair_dataframe(ETH, "1d")[["date", "close", "volume"]].copy()
            day["hi20"] = day.close.rolling(20).max().where((day.date - day.date.shift(19) == timedelta(days=19)) & (day.volume.rolling(20).min() > 0))
            day["day"] = day.close.where(day.volume > 0)  # 分步「追」要看的已收日线收盘价
            dataframe = merge_informative_pair(dataframe, day[["date", "hi20", "day"]], self.timeframe, "1d", ffill=True)
            fresh = dataframe.date_1d == (dataframe.date + timedelta(hours=1)).dt.floor("D") - timedelta(days=1)
            dataframe["hi20"], dataframe["day"] = dataframe.hi20_1d.where(fresh), dataframe.day_1d.where(fresh)
        except Exception as error:
            logging.getLogger(__name__).warning("ETHBreak 日线读不到，不开仓 %s", type(error).__name__)
            dataframe["hi20"] = dataframe["day"] = float("nan")
        dataframe["entry"] = dataframe["fb"] = False
        return dataframe
    def _taker(self, symbol, last):
        # 原生行情没有主动买成交额。实盘读币安公开小时线，回测读 datadir/taker 下的同名文件。
        if self._stream():
            with urlopen(f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval=1h&limit=1000", timeout=5) as reply:
                rows = [(int(r[0]), float(r[4]), float(r[7]), float(r[10])) for r in json.load(reply)]
            bars = pd.DataFrame(rows, columns=["date", "close", "quote", "buy"])
            bars["date"] = pd.to_datetime(bars.date, unit="ms", utc=True)
        else:
            bars = pd.read_feather(Path(self.config["datadir"]) / "taker" / f"{symbol}-1h.feather")
        bars = bars[bars.date <= last].set_index("date").asfreq("h")  # 没收线的去掉，缺的小时留空，算不出信号
        if bars.index[-1] != last: raise ValueError(symbol)
        return bars
    def _ignite(self, last):
        # 三个币一起算，每小时只算一次。返回每个币每根该不该开多。
        if getattr(self, "_lit", (None,))[0] != last:
            self._lit = last, {}  # 这次读不到，这一小时就不再问，免得三个币各等一次超时，拖慢平仓
            bars = dict(zip(IGNITE, self._each(lambda s: self._taker(s, last), list(IGNITE.values()))))
            hot = {}
            for pair, b in bars.items():
                share = b.buy / b.quote
                hot[pair] = (b.quote >= 1.5 * b.quote.rolling(168).mean().shift(1)) & (share >= share.rolling(720).quantile(.9).shift(1))
            hot = pd.DataFrame(hot).eq(True)
            many = hot.sum(axis=1) >= 2
            self._lit = last, {p: hot[p] & many & (b.close > b.close.rolling(480).mean()).reindex(hot.index).eq(True) for p, b in bars.items()}
        return self._lit[1]
    def _ask(self, url, **params):
        # 没有这个文件、没有这个合约给 None。对方说限流就停到它给的时间，没给就停一小时。别的错往外抛，这一轮作罢。
        if time.time() < self._pause: raise TimeoutError("限流")
        reply = self._web.get(url, params=params, timeout=5)
        if reply.status_code in (403, 418, 429, 451):
            wait = reply.headers.get("Retry-After", "")
            self._pause = time.time() + (int(wait) if wait.isdigit() else 3600)
        if reply.status_code in (400, 404): return None
        reply.raise_for_status()
        return reply
    def _each(self, work, items):
        # 八个一起问，十六个一批，停机时最多等完手上这批。有一个出错就往外抛，前面取到的留着。
        for i in range(0, len(items), 16):
            with ThreadPoolExecutor(8) as pool: yield from pool.map(work, items[i:i + 16])
    def _market(self, today):
        # 每天零点后问一遍全市场日线，找出这段时间里成交额排到过前 25 的（留 5 名余量，准确名次由小时线算），连同它们各要哪几天的盘口：进池前 40 天起，和研究一样。
        # 八条线程各歇 2.4 秒，一分钟最多 200 个、约 400 权重，给守护和原生留足。
        listed = self._ask(FAPI + "exchangeInfo").json()["symbols"]
        listed = {m["symbol"]: m["status"] == "TRADING" for m in listed if m["quoteAsset"] == "USDT" and m["contractType"] in ("PERPETUAL", "TRADIFI_PERPETUAL")}
        def pull(symbol):
            have = self._days.setdefault(symbol, {})
            if reply := self._ask(FAPI + "klines", symbol=symbol, interval="1d", limit=min(141, (today - max(have, default=0)) // DAY + 1)):
                have.update({r[0]: float(r[7]) for r in reply.json() if r[0] < today})
            time.sleep(2.4)
        list(self._each(pull, [s for s, on in listed.items() if today - DAY not in (have := self._days.get(s, {})) and (on or not have)]))
        turn = pd.DataFrame({s: pd.Series(x, dtype=float) for s, x in self._days.items() if x}).reindex(range(today - 140 * DAY, today + DAY, DAY))
        rank = turn.rolling(30, min_periods=1).sum().shift(1).where(turn.notna() | (turn.index == today)[:, None]).rank(axis=1, ascending=False)
        near = ((rank <= 25)[::-1].rolling(40, min_periods=1).max()[::-1] > 0).loc[today - (WARM // 24 + 4) * DAY:]
        self._need = {s: [t for t in near.index[near[s]] if t >= min(self._days[s])] for s in near.columns[near.any()]}
        self._open = {s for s in self._need if listed.get(s)}
        self._book = {k: x for k, x in self._book.items() if x is not None}  # 归档里没有的那天，隔天再问一次
        self._today = today
    def _pull(self, symbol, last):
        # 小时线补到 last 这根。头一回六页，平时一根，权重 1。
        have, first = self._bars.get(symbol, {}), last - (WARM - 1) * HOUR
        while (need := (last - max(have, default=first - HOUR)) // HOUR) > 0:
            reply = self._ask(FAPI + "klines", symbol=symbol, interval="1h", startTime=last - (need - 1) * HOUR, endTime=last + HOUR - 1, limit=min(need, 499))
            rows = reply.json() if reply else []
            if not rows: break
            have.update({r[0]: (float(r[4]), float(r[5]), float(r[9])) for r in rows})
            if need > 99: time.sleep(2)  # 八条线程一起补历史，一分钟不到 450 权重
        if symbol in self._open and last not in have: raise ValueError(symbol)
        self._bars[symbol] = {t: x for t, x in have.items() if t >= first}
    def _depth(self, key):
        # 一个合约一天的盘口日包，压成 24 行：买卖两边 1% 以内挂单金额的小时均值。归档里没有给 None。
        symbol, date = key[0], f"{pd.Timestamp(key[1], unit='ms'):%Y-%m-%d}"
        if not (reply := self._ask(f"{ARCHIVE}{symbol}/{symbol}-bookDepth-{date}.zip")): return None
        t = pd.read_csv(io.BytesIO(reply.content), compression="zip", header=None, skiprows=1)
        t = t[t[1].abs() == 1]
        t = t.groupby([t[0].str[:13], 1])[3].mean().unstack().reindex(index=[f"{date} {h:02}" for h in range(24)], columns=[-1, 1])
        return [[None if x != x else x for x in row] for row in t.values.tolist()]
    def _gather(self, last):
        """D-01 的料，在后台备，不占下单和平仓的那条线程。last 是最近收完的那根小时线。有一样没取到，_ready 就不动，那一刻不开仓。"""
        try:
            path, today = Path(self.config["user_data_dir"]) / "盘口.jsonl", (last + HOUR) // DAY * DAY
            if self._book is None:  # 盘口日包几千个，存在本机，重启不重下。过期的顺手清掉
                kept = {}
                for line in path.read_text().splitlines() if path.exists() else ():
                    try: symbol, day, rows = json.loads(line)
                    except ValueError: continue  # 写到一半断掉的那行，重取
                    if day >= today - (WARM // 24 + 6) * DAY: kept[symbol, day] = rows
                (new := path.with_suffix(".new")).write_text("".join(json.dumps([*k, x], ensure_ascii=False) + "\n" for k, x in kept.items()))
                new.replace(path)
                self._book = kept
            if self._today != today: self._market(today)
            list(self._each(lambda s: self._pull(s, last), list(self._need)))
            # 日包提前一小时下好，不然 01:00 那个判单点现下，三秒里赶不上，会漏开。只是先存着，做表时仍推迟 72 小时才用。
            lack = [(s, day) for s, days in self._need.items() for day in days if day <= last - (LAG - 1) * HOUR and (s, day) not in self._book]
            with path.open("a") as note:
                for key, rows in zip(lack, self._each(self._depth, lack)):
                    self._book[key] = rows
                    if rows: print(json.dumps([*key, rows], ensure_ascii=False), file=note, flush=True)
            # 判单点做一次表。刚启动，或上个判单点没做成、没存下，也补一次，不然下个判单点以前每日回放没有盘口可比。
            if stale := self._saved < last - last % (8 * HOUR):
                hours = range(last - (WARM - 1) * HOUR, last + HOUR, HOUR)
                bars = {s: pd.DataFrame.from_dict(self._bars[s], orient="index", columns=list("cvb")) for s in self._need if self._bars[s]}
                late = {s: {day + (h + LAG) * HOUR: x for day in days for h, x in enumerate(self._book.get((s, day)) or ())} for s, days in self._need.items() if s in bars}
                late = {s: pd.DataFrame.from_dict(x, orient="index", columns=list("da"), dtype=float) for s, x in late.items()}
                self._frames = {k: pd.DataFrame({s: x[k] for s, x in part.items()}).reindex(hours).set_axis(pd.to_datetime(hours, unit="ms", utc=True)).astype(float)
                                for part, keys in ((bars, "cvb"), (late, "da")) for k in keys}
            self._ready = last
            if stale:  # 盘口两张表留给每日回放，小时线它自己重取
                (folder := path.with_name("D-01")).mkdir(exist_ok=True)
                for k in "da":
                    self._frames[k].rename_axis("date").reset_index().to_feather(folder / "new")
                    (folder / "new").replace(folder / f"{k}.feather")
                self._saved = last
        except Exception as error:
            self._pause = max(self._pause, time.time() + 60)
            logging.getLogger(__name__).warning("D-01 的料没备齐，一分钟后再取 %s", type(error).__name__)
    def _deep(self, last):
        # 每个判单点只算一次。实盘等后台把最后一根取回来，最多三秒，没齐就不开仓；回测读 datadir/D-01 下的五张表，没收线的去掉。
        if getattr(self, "_shot", (None,))[0] != last:
            self._shot = last, None
            if self._stream():
                if self._job: self._job.join(3)
                if self._ready != int(last.timestamp() * 1000): raise TimeoutError
                frames = self._frames
            else:
                frames = {k: pd.read_feather(Path(self.config["datadir"]) / "D-01" / f"{k}.feather").set_index("date").loc[:last] for k in "cvbda"}
            self._shot = last, deep_signals(**frames)
        return self._shot[1]
    def populate_indicators(self, dataframe, metadata):
        if not self._stream():
            mark = self.dp.get_pair_dataframe(metadata["pair"], "1m", "mark")
            self.mark_open = getattr(self, "mark_open", {})
            self.mark_open[metadata["pair"]] = mark.set_index("date").open
        dataframe["lit"] = False
        if metadata.get("pair") in IGNITE:
            try:
                # 「撤下」里有「点燃」才开，不看名单：原生前视检查会把名单砍成单币，看名单会误报。只跑 ETHBreak 就从「撤下」拿掉它，免得它先占住 ETH 的仓。
                if "点燃" in self.config.get("撤下", {}): dataframe["lit"] = dataframe.date.map(self._ignite(dataframe.date.iloc[-1])[metadata["pair"]]).eq(True)
            except Exception as error: logging.getLogger(__name__).warning("点燃读不到主动买成交额，不开仓 %s", type(error).__name__)
        if metadata.get("pair") not in (None, AAVE, *IGNITE):  # 旧标签和点燃在做的四个币让给它们，同一个币只许一仓，D-01 先占住会把它们挤掉。名次和强弱照样算上这四个
            dataframe["vol"], last, symbol = float("nan"), dataframe.date.iloc[-1], metadata["pair"].split("/")[0] + "USDT"
            for key in DEEP: dataframe[key] = False
            try:
                if (not self._stream() or last.hour % 8 == 0) and (made := self._deep(last)) and symbol in made[1]:
                    dataframe["vol"] = dataframe.date.map(made[1][symbol])
                    for key in DEEP: dataframe[key] = dataframe.date.map(made[0][key][symbol]).eq(True)
            except Exception as error: logging.getLogger(__name__).warning("D-01 的料没取到，不开仓 %s", type(error).__name__)
        if metadata.get("pair") == ETH: return self._breakout(dataframe)
        dataframe["entry"] = dataframe["fb"] = False
        if metadata.get("pair") not in (None, AAVE): return dataframe
        c=dataframe.close
        high=dataframe.high.shift(6).rolling(18).max()
        low=dataframe.low.shift(6).rolling(18).min()
        test=(dataframe.high.rolling(6).max()>high) & c.between(low,high)
        fb=test & (c<c.shift(24)) & (dataframe.date.dt.hour==0) & (dataframe.volume>0)
        r=c.pct_change()
        test=False
        for i in range(12,24):
            test=test|((r.shift(i)==r.rolling(24).min())&(c.rolling(i).max()<(c.shift(i)+dataframe.open.shift(i))/2))
        sp=test & (c<c.shift(24)) & (dataframe.date.dt.hour==0) & (dataframe.volume>0)
        dataframe['entry']=fb | sp
        dataframe['fb']=fb
        return dataframe
    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"]=0
        dataframe["enter_short"]=dataframe.entry.astype(int)
        dataframe.loc[dataframe.entry, 'enter_tag']='SP02'
        dataframe.loc[dataframe.fb, 'enter_tag']='FailedBounce'
        if metadata.get("pair") in IGNITE and not (metadata["pair"] == ETH and self.position_adjustment_enable):
            dataframe.loc[dataframe.lit, ['enter_long','enter_tag']]=[1,'点燃']
        if "474" in dataframe:  # 同一刻撞上，后写的盖住先写的，次序照登记
            dataframe.loc[dataframe["398"], ['enter_long','enter_short','enter_tag']]=[0,1,'D-01.398']
            dataframe.loc[dataframe["490"], ['enter_long','enter_short','enter_tag']]=[1,0,'D-01.490']
            dataframe.loc[dataframe["474"], ['enter_long','enter_short','enter_tag']]=[0,1,'D-01.474']
        if metadata.get("pair") == ETH:
            up=(dataframe.close>dataframe.hi20) & (dataframe.volume>0)
            dataframe.loc[up, 'enter_long']=1
            dataframe.loc[up, 'enter_tag']='ETHBreak'
        return dataframe
    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_long"] = dataframe["exit_short"] = 0
        return dataframe
    def custom_stake_amount(self, pair, current_time, current_rate, min_stake, max_stake,
                            leverage, side, **kwargs):
        try:
            if pair not in self.dp.current_whitelist() or leverage != 1 or not (0 < min_stake <= max_stake):
                return 0.0
            market = self.dp.market(pair)
            step = market["precision"]["amount"]
            lot = amount_to_contract_precision(min_stake / current_rate, step, ccxt.TICK_SIZE, 1)
            mark = (self.dp.funding_rate(pair)["markPrice"] if self._stream()
                    else self.mark_open[pair].at[current_time])
            # 原生最低金额截断到手数后，仍可能低于市价单按标记价计的最低名义。
            if not market["active"] or market["contractSize"] != 1 or lot < market["limits"]["amount"]["min"]:
                return 0.0
            mark = Decimal(str(mark))
            least = Decimal(str(market["limits"]["cost"]["min"]))
            if not mark.is_finite(): return 0.0
            if mark * Decimal(str(lot)) < least:
                # ETH 这样的一个步长值好几美元，截断后常不够最低名义，多要一个步长。多给半个步长的钱，免得原生再截断时又少一个。
                step = Decimal(str(step))
                lot = Decimal(str(lot)) + step
                # 补步只修正最小仓，过了名义和余额检查还要按分步算 ETHBreak 头仓。
                min_stake = float((lot + step / 2) * Decimal(str(current_rate)))
                if not (mark * lot >= least and min_stake <= max_stake): return 0.0
            if kwargs.get("entry_tag") == "ETHBreak" and self.position_adjustment_enable and current_rate < (plan := self.config["分步"]["ETHBreak"])["头"]:
                return min(plan["每份"] * 2, max_stake)  # 头仓两份。不低于「头」的不分步，和别的标签一样只开最小数量
            return min_stake
        except Exception:
            return 0.0
    def _plan(self, trade):  # 只给按头仓价开出的 ETHBreak 分步
        if self.position_adjustment_enable and trade.enter_tag == "ETHBreak" and trade.open_rate_requested < (plan := self.config["分步"]["ETHBreak"])["头"]: return plan
    def _done(self, trade):  # 只数原生买卖成交，止损不算减仓
        orders = [o for o in trade.select_filled_orders() if o.ft_order_side in (trade.entry_side, trade.exit_side)]
        return "".join("买" if o.ft_order_side == trade.entry_side else "卖" for o in orders), orders[-1] if orders else None
    def adjust_trade_position(self, trade, current_time, current_rate, current_profit, min_stake, max_stake, current_entry_rate, current_exit_rate, current_entry_profit, current_exit_profit, **kwargs):
        self._intent = None
        self._bound(False)
        if not (plan := self._plan(trade)) or trade.has_open_orders: return None
        if self._stream() and (trade.id in self._exiting or trade.id and K.get_value(f"pending.exit.{trade.id}")
                or any((o.ft_order_tag or "").startswith("child:") or MISSING.get((trade.pair, o.order_id)) == "open"
                       for o in trade.open_sl_orders)):
            return None  # 止损已触发或退出在途，原生退出照常，同轮不另做计划调仓。
        (done, last), share, held = self._done(trade), plan["每份"], trade.stake_amount  # 按本钱算，留半份容差
        added = done.count("买") - 1
        if done == "买" and held > 1.5 * share: return (share - held, "减") if current_exit_rate >= plan["减"] and self._same(trade) else None  # 头仓先减
        if added not in (0, 1, 2) or added and done[-1] == "卖": return None  # 收过就不再加，等止损走
        if added and held > 3.5 * share and current_exit_rate >= plan["收"]: return (3 * share - held, "收") if self._same(trade) else None
        if added == 2 or self._stream() and (trade.exit_reason == "uncovered" or self._covered != trade.id or not self._exact(trade)): return None
        if self._stream() and _booked(trade) != Decimal(str(trade.amount)): return None  # 钱包能先改余仓，成交未对上只挡加仓
        # 加仓只看上一步成交以后新收的那根小时线，和开仓一样收线后一分钟内才发，过了等下一根。
        bar = self.dp.get_analyzed_dataframe(trade.pair, self.timeframe)[0].iloc[-1]
        shut = bar.date + timedelta(hours=1)
        if not last.order_filled_utc or not last.order_filled_utc < shut <= current_time < shut + timedelta(seconds=60): return None
        step, line = ("满", plan["满"]) if added else ("追", plan["追"])
        ready = bar.close >= line if added else bar.close > line and bar.day > line
        if not ready or not bar.volume > 0 or bar.close > bar.open * 1.03: return None  # 一根涨过 3% 不追，等下一根
        # 已经投进去的，按均价减和按成交额减两种算法取大的。这一单带限价，数量是 stake 除以限价，所以成交多贵都花不过 stake，加起来不过「最多」。
        paid = sum(o.safe_price * o.safe_filled * (1 if o.ft_order_side == trade.entry_side else -1) for o in trade.select_filled_orders())
        stake = min(STEPS["ETHBreak." + step] * share - held, plan["最多"] - max(held, paid), max_stake)
        if not stake >= (min_stake or 0) * REACH or not self._same(trade): return None  # 限价成交也不让原生抬高投入
        # 原生加仓不问 confirm_trade_entry。照开仓那一套取许可，守护不许就不加。发出去的那一刻 bot_start 还会再查一次，并锁一分钟，没回音也不会再发一笔。
        if self.is_pair_locked(trade.pair, side="long"): return None
        if not self._permitted(tag="ETHBreak." + step):
            logging.getLogger(__name__).info(f"User denied entry for {trade.pair}.")  # 和原生开仓被拒同一句，每日回放靠它分清是守护拒的，还是该加没加
            return None
        self._intent = (trade.pair, "long", current_time, "ETHBreak." + step)
        self._bound(True)
        return stake, step
    def _bound(self, on):
        # 加仓那一单改成限价、要么全成要么不成：不会买贵，也不会只成一半。别的单照配置，配置那两份不动。回测没有盘口，照旧按市价算。
        if not self._stream(): return
        types, force = self.config["order_types"], self.config["order_time_in_force"]
        self.order_types, self.order_time_in_force = (dict(types, entry="limit"), dict(force, entry="FOK")) if on else (types, force)
    def custom_entry_price(self, pair, trade, current_time, proposed_rate, entry_tag, side, **kwargs):
        # 原生发每张进场单以前都来问。trade 是空的就是开新仓，换回配置里的市价单。没问成的，加仓留着限价单、按报价发，照样不超。
        if trade is None or not self._stream():
            self._bound(False)
            return proposed_rate
        return price_to_precision(proposed_rate * REACH, trade.price_precision, trade.precision_mode_price, rounding_mode=ROUND_DOWN)
    def _exact(self, trade):
        tick = self.dp.market(trade.pair)["precision"]["amount"] if hasattr(self.dp, "market") else trade.amount_precision
        return amount_to_contract_precision(trade.amount, tick, ccxt.TICK_SIZE, 1) == trade.amount
    def _same(self, trade, sold=0):
        if not self._stream(): return True
        self.wallets.update()
        if abs(self.wallets.get_owned(trade.pair, trade.base_currency) + sold - trade.amount) < 1e-9: return True
        logging.getLogger(__name__).warning("分步：交易所持仓和交易库对不上，这一步先不做")
        return False
    def order_filled(self, pair, trade, order, current_time, **kwargs):
        # D-01 的出场宽度在进场时就定下，记进交易库，以后断料、重启都不影响平仓。
        if (trade.enter_tag or "").startswith("D-01.") and order.ft_order_side == trade.entry_side:
            vol = self.dp.get_analyzed_dataframe(pair, self.timeframe)[0].vol.iloc[-1]
            if vol > 0: trade.set_custom_data("wide", float(vol) * DEEP[trade.enter_tag.split(".")[1]][1] ** .5)
    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit, after_fill=False, **kwargs):
        if after_fill and (trade.enter_tag or "").startswith("D-01."):  # D-01 仅成交时按 25% 放宽
            return stoploss_from_absolute(trade.open_rate * (1 + DEEP_STOP * (1 if trade.is_short else -1)), current_rate, is_short=trade.is_short, leverage=trade.leverage)
        if trade.enter_tag != "ETHBreak" or after_fill and not self._plan(trade): return None  # 收线追踪，原生只升不降
        bars, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        hi = bars.close[(bars.date + timedelta(hours=1)).between(trade.date_entry_fill_utc, current_time, inclusive="right")].max()
        stop = max(trade.open_rate * 1.002, hi * 0.95) if hi >= trade.open_rate * 1.05 else 0
        done, last = self._done(trade) if self._plan(trade) else ("", None)
        if last:
            step = last.safe_price * 0.95 if done[-1] == "买" else trade.open_rate * 1.002 if done.count("买") == 1 else hi * 0.95 if hi > 0 else 0
            stop = max(stop, step, trade.stop_loss + trade.price_precision * (done[-1] == "卖") if after_fill else 0)
            if self._stream() and trade.open_sl_orders and not self._exact(trade):
                if (floor := max(stop, trade.stop_loss)) > trade.get_custom_data("tail_floor", 0): trade.set_custom_data("tail_floor", float(floor))
                return None  # 尾量保留原单，退出线随仓存，重启不降
            if trade.open_sl_orders and all(o.safe_remaining < trade.amount for o in trade.open_sl_orders) and getattr(self, "_lifted_for", None) != last.order_id:
                self._lifted_for, self._lifted_now = last.order_id, (trade.id, current_time)  # 加仓后旧单不足只抬一档
                stop = max(stop, max(o.stop_price for o in trade.open_sl_orders) + trade.price_precision)
        if stop: return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short, leverage=trade.leverage) or 1e-6  # 跌穿时交原生退出
    def _deep_exit(self, pair, trade, current_time, current_rate):
        # 每 8 小时判一次，和回测同一刻；要平就一直报到平掉。只看这一笔自己的价，不等盘口的料。
        key, bars = trade.enter_tag.split(".")[1], self.dp.get_analyzed_dataframe(pair, self.timeframe)[0]
        word, hold = DEEP[key]
        limit, age = hold * (2 if key == "490" else 3), round((current_time - trade.date_entry_fill_utc).total_seconds() / 3600)  # 实盘晚几秒成交，按整小时算
        if age > limit: return word  # 行情断过、错过了最后那个判单点，也照平
        if bars.empty or bars.date.iloc[-1].hour % 8 or age < 4: return None
        if trade.get_custom_data("at") == str(bars.date.iloc[-1]): return trade.get_custom_data("go")
        way, entry = -1 if trade.is_short else 1, trade.open_rate
        best, wide = max(trade.get_custom_data("best", way * entry), way * current_rate), trade.get_custom_data("wide")
        if wide is None:  # 成交那一刻没记上，用原生小时线补算
            vol = np.log(bars.close).diff().rolling(336, min_periods=168).std()[(bars.date < trade.date_entry_fill_utc) & (bars.date.dt.hour % 8 == 0)].dropna()
            wide = vol.iloc[-1] * hold ** .5 if len(vol) else float("inf")
        move = way * (current_rate / entry - 1)
        go = word if age >= limit or (move >= 1.5 * wide or move <= -.75 * wide if key == "490" else best - way * current_rate >= wide * entry) else None
        for name, value in ("best", best), ("at", str(bars.date.iloc[-1])), ("go", go): trade.set_custom_data(name, value)
        return go
    def _exit_read(self, trade=None):
        api = self.dp._exchange._api
        if trade is not None: return api.fetch_open_orders(trade.pair)
        wait = next((v for k, v in (api.last_response_headers or {}).items() if k.lower() == "retry-after"), "")
        return api.options.get("recvWindow", 10000), int(wait) if str(wait).isdigit() else 0
    def _stop(self, trade):
        # 原生已经发过，没回音只认回，不重发。按交易所原始类型区分止损和止盈。
        from freqtrade.persistence import Order, Trade
        from freqtrade.exchange import ROUND_UP
        ex = self.dp._exchange
        target = ex.price_to_precision(trade.pair, trade.stoploss_or_liquidation, rounding_mode=ROUND_DOWN if trade.is_short else ROUND_UP)
        orders = ex._api.fetch_open_orders(trade.pair, params={"stop": True})
        order = next(o for raw in orders if raw.get("symbol") == trade.pair for o in [ex._order_contracts_to_amount(raw)]
                     if o.get("id") and o["status"] == "open" and o["side"] == trade.exit_side and o["reduceOnly"] is True
                     and ((prev := Order.order_by_id(o["id"], trade.pair)) is None or prev.ft_trade_id == trade.id and prev.ft_is_open)  # 排除同币旧仓和已撤旧单
                     and o["info"].get("orderType") == "STOP_MARKET" and o["info"].get("algoStatus") == "NEW" and o["info"].get("workingType") == "MARK_PRICE"
                     and (o["remaining"] if o.get("remaining") is not None else o["amount"] - (o.get("filled") or 0)) >= trade.amount
                     and o.get("stopPrice") and 0 < o["stopPrice"] < float("inf") and not ex.stoploss_adjust(target, o, trade.exit_side))
        real, = Trade.get_trades([Trade.id == trade.id])  # 回调收到的是深拷贝
        old = real.select_order_by_order_id(order["id"])
        if old is None:
            real.orders.append(Order.parse_from_ccxt_object(order, trade.pair, "stoploss", order["amount"], order["stopPrice"]))
        elif old.ft_order_side == "stoploss": old.update_from_ccxt_object(order)
        else: raise ValueError("回报不属于止损")
        for prev in real.open_sl_orders:
            if not any(o.get("id") == prev.order_id for o in orders): prev.ft_is_open = False
    def _listed_stop(self, trade):
        # 已触发的父号只留作子单对账。核止损列表时临时排除，旧快照不能改写成交。
        parents = [o for o in Trade.session.get(Trade, trade.id).open_sl_orders if (o.ft_order_tag or "").startswith("child:")]
        with Trade.session.no_autoflush:
            try:
                for o in parents: o.ft_is_open = False
                self._stop(trade)
            finally:
                for o in parents: o.ft_is_open = True
    def _checked(self, trade, prior=None):
        real = Trade.session.get(Trade, trade.id)
        try:
            with Trade.session.begin_nested():
                keep = [o for o in real.open_sl_orders if MISSING.get((trade.pair, o.order_id))
                        or (o.ft_order_tag or "").startswith("child:")]
                probe = SimpleNamespace(id=trade.id, pair=trade.pair, amount=trade.amount, exit_side=trade.exit_side,
                                        is_short=trade.is_short, stoploss_or_liquidation=prior) if prior else trade
                self._listed_stop(probe)
                if not self._same(trade): raise ValueError("实仓已变")
                for order in keep: order.ft_is_open = True
        except Exception:
            for order in real.orders: _ = order.order_id  # 回滚使订单过期，原生退出会深拷贝
            raise
        for o in real.open_sl_orders:
            if o not in keep: MISSING.pop((trade.pair, o.order_id), None)
        for name in "pending.stop.", "naked.": K.delete_value(name + trade.pair)
        Trade.commit()  # 先释放外层写锁，后面的退出信号另用一条连接
    def custom_exit(self, pair, trade, current_time, current_rate=None, **kwargs):
        if self._stream():
            if trade.enter_tag == "ETHBreak" and current_rate is not None and current_rate <= trade.get_custom_data("deferred_floor", 0):
                self._deferred_rate = current_rate
                return None
            if trade.enter_tag == "ETHBreak" and current_rate is not None and current_rate <= trade.get_custom_data("tail_floor", 0): return "uncovered"
        def crossed():  # 启用交易所止损后，原生在实盘不再本地判穿线。
            return current_rate is not None and (line := trade.stoploss_or_liquidation) and (current_rate >= line if trade.is_short else current_rate <= line)
        if self._stream() and pair in getattr(self, "_unread_stops", ()):
            if crossed() or not trade.open_sl_orders and _naked(trade) == 0: return "uncovered"
        elif self._stream():
            since = getattr(self, "_loop_at", current_time - timedelta(minutes=5))
            fresh = [o for o in trade.open_sl_orders if o.order_update_date and o.order_update_date.replace(tzinfo=UTC) >= since and (not REPLACING or (pair, o.order_id) not in REPLACING)]
            covered = any(not self._plan(trade) or o.safe_remaining >= trade.amount for o in fresh)
            short = self._plan(trade) and any(o.safe_remaining < trade.amount for o in fresh)
            if not fresh or len(fresh) < len(trade.open_sl_orders) or short and (covered or getattr(self, "_lifted_now", None) != (trade.id, current_time)):
                if trade.select_order(trade.exit_side, is_open=True): return None
                try:
                    if not covered and not self._same(trade): return "uncovered" if self.wallets.get_owned(pair, trade.base_currency) else None
                    self._checked(trade)
                    covered = True
                    for prev in Trade.session.get(Trade, trade.id).open_sl_orders:
                        if not self._plan(trade) or prev.safe_remaining >= trade.amount or (pair, prev.order_id) in REPLACING: continue
                        if (pair, prev.order_id) in MISSING or (prev.ft_order_tag or "").startswith("child:"): continue
                        r = _cancel_stop.retry(prev.order_id, pair, prev.ft_amount)
                        if r.get("status") == "canceled" and r.get("filled") == 0: prev.update_from_ccxt_object(r)
                except Exception:
                    # 刚才那张没挂上的，30 秒内下一轮再补，这期间自己盯线。时限读不出就当到了。
                    try: wait = not crossed() and _naked(trade)
                    except Exception: wait = None
                    if not covered and not wait: return "uncovered"
            elif covered and self._plan(trade): self._covered = trade.id
        try:
            # 公告了下架日就平，不等交割：到那时交易所的仓没了，库里那笔永远开着，守护对不上笔数，整个账户停开。
            # 查的是原生每小时重取的合约表，不另打接口。BTC 那行没取到时，原生会把永续统一的 2100 年也当下架日，所以只认一年内的。
            if self._stream() and (day := self.dp.check_delisting(pair)) and day < current_time + timedelta(days=365): return "delisted"
        except Exception as error: logging.getLogger(__name__).warning("下架日没查到，当没有 %s", type(error).__name__)
        t = trade.date_entry_fill_utc
        if (trade.enter_tag or "").startswith("D-01."): return self._deep_exit(pair, trade, current_time, current_rate) if t else None
        if trade.enter_tag != "ETHBreak" and t and current_time >= t + timedelta(hours=48 if trade.enter_tag == "点燃" else 20): return "elapsed"
    def bot_loop_start(self, current_time, **kwargs):
        self._loop_at, self._covered = datetime.now(UTC), None
        self._exiting, self._unread_stops, self._stop_attempted = set(), set(), set()
        REPLACING.clear()  # 撤单之前的回报不作换单后的凭证
        MISSING.clear()
        if self._stream():
            FreqtradeBot.handle_trade, FreqtradeBot.create_stoploss_order = _handle_trade, _create_stop
            Exchange.cancel_stoploss_order_with_result = _cancel_stop
            FreqtradeBot.handle_stoploss_on_exchange = _poll_stop
            FreqtradeBot.handle_trailing_stoploss_on_exchange = _trail
            FreqtradeBot.execute_trade_exit, FreqtradeBot.execute_entry, Exchange.create_order = _tracked_exit, _enter, _send
        if self._stream() and self.position_adjustment_enable:
            late = any(self._plan(t) and any(o.safe_remaining != t.amount for o in t.open_sl_orders) for t in Trade.get_open_trades())
            self.order_types = dict(self.order_types, stoploss_on_exchange_interval=0 if late else self.config["order_types"].get("stoploss_on_exchange_interval", 60))
        if self.config["runmode"] == RunMode.LIVE:
            # 相邻两轮开始的实时间隔包括等待，才知道下一次补挂要等多久。刚启动没有上一轮。
            tick = time.monotonic_ns()
            if (prev := getattr(self, "_last_loop_ns", None)) is not None:
                logging.getLogger(__name__).info("主循环间隔 %d 毫秒", (tick - prev + 999999) // 1000000)
            self._last_loop_ns = tick
            for key in [*("trial." + tag for tag in self.config["撤下"]), self.high_minimum]:
                if K.get_value(key) is None: K.store_value(key, int(current_time.timestamp()))
        last = int(current_time.timestamp()) // 3600 * HOUR - HOUR
        if self._stream() and getattr(self, "dp", None) and self._ready != last and time.time() >= self._pause and not (self._job and self._job.is_alive()):
            if {*self.dp.current_whitelist()} - {AAVE, *IGNITE}:
                self._job = Thread(target=self._gather, args=(last,), daemon=True)
                self._job.start()
    def _trial(self, tag):
        name = tag.split(".")[0]  # 组合里的信号写成 候选号.序号，合在一起算
        rule, start = self.config["撤下"][name], K.get_int_value("trial." + name)
        if not start or not start <= time.time() < start + rule["天"] * 86400:
            return False
        running = 0
        n = 0
        # 按平仓先后累加，没平的排最后。点燃几个币交错拿，先开的可能后平，照开仓先后加会漏掉已经到过的线，停了又开。
        for t in sorted(Trade.get_trades([Trade.enter_tag.startswith(name)]), key=lambda t: (t.close_date_utc or datetime.max.replace(tzinfo=UTC), t.id)):
            if t.enter_tag.split(".")[0] != name:
                continue
            if t.is_open:
                if name in ("点燃", "D-01") or tag in STEPS: continue  # 几个币可以同时拿，同一个币原生只许一仓。分步加仓加的就是没平的这一仓，三条撤下线照算
                return False
            if not t.nr_of_successful_entries:
                continue
            # 原生已按交易所实付手续费和资金费入账。
            # 除以全部入场成交额，一笔里加减几次都算这一笔。
            running += 10000 * Fraction(str(t.close_profit_abs)) / sum(Fraction(str(o.safe_price)) * Fraction(str(o.safe_filled)) for o in t.select_filled_orders(t.entry_side))
            n += 1
            if running <= rule["基点"] or n >= rule.get("笔", n + 1):
                return False
        return True
    def confirm_trade_entry(self, pair, side, rate, amount, order_type, current_time, **kwargs):
        self._intent = None
        self._intent = (pair, side, current_time, kwargs.get("entry_tag")) if self._permitted(tag=kwargs.get("entry_tag")) else None
        return self._intent is not None
    def _permitted(self, entry=None, tag=None):
        try:
            if not self._stream():
                return self.config["runmode"] in (RunMode.BACKTEST, RunMode.HYPEROPT, RunMode.UTIL_NO_EXCHANGE)
            if self.config["runmode"] == RunMode.LIVE and not self._trial(entry[3] if entry else tag): return False
            root = Path(self.config["user_data_dir"]) / "risk"
            with (root / ".writer").open("rb") as owner:
                try:
                    fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    expires, reason = int(owner.read()), None
                    if entry is not None and expires >= time.time():
                        self.lock_pair(entry[0], entry[2] + timedelta(seconds=60), side=entry[1],
                                       reason=(reason := "entry " + os.urandom(8).hex()))
                    if expires >= time.time() and not (root / "halt").exists() and not (root / "continuity").exists(): return True
                    if reason: self.unlock_reason(reason)  # 还没调用发送。原生解掉全部同原因锁，原因唯一才只解本次新锁。
        except Exception: return False  # 原生回调异常默认允许，明确拒绝。
        return False
