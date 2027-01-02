import ccxt, fcntl, json, logging, os, time
import contextvars
import re
from hashlib import sha256
from threading import Lock
from pathlib import Path
from types import SimpleNamespace
from decimal import Decimal
from fractions import Fraction
from user_data.lead_callbacks import LeadCallbacks
import numpy as np
from freqtrade.constants import NON_OPEN_EXCHANGE_STATES
from freqtrade.exchange import ROUND_DOWN, Exchange, amount_to_contract_precision
from datetime import UTC, datetime, timedelta
from freqtrade.strategy import IStrategy, stoploss_from_absolute
from freqtrade.enums import ExitCheckTuple, ExitType, RunMode
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.persistence import KeyValueStore as K, Order, Trade
from freqtrade.exceptions import DDosProtection, FreqtradeException, DependencyException, ExchangeError, InvalidOrderException, PricingError, TemporaryError
REPLACING = set()  # 撤单前的读数失效。原生能直接认币安成功码时删掉撤单适配。
MISSING = {}  # 原生先查完每个止损号，再在补挂入口核对
ENTRY = contextvars.ContextVar("entry_intent", default=None)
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
    try:
        result = _poll_stop.native(bot, trade)
        if not trade.is_open and trade.enter_tag == "LeadLimit":
            _closed_limits(bot.exchange, trade)
        return result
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

def _closed_limits(ex, trade):
    # 止损已平仓，原生只轮询未平仓位，遗留的只减仓止盈不能留到下一笔。
    for order in trade.open_orders:
        if order.ft_order_side != trade.exit_side or order.order_type != "limit": continue
        try:
            row = ex.fetch_order(order.order_id, trade.pair)
            if row and row.get("status") == "open":
                row = ex.cancel_order(order.order_id, trade.pair)
            if (row and row.get("id") == order.order_id and row.get("status") in NON_OPEN_EXCHANGE_STATES
                    and row.get("filled") == order.safe_filled):
                order.update_from_ccxt_object(row)
                Trade.commit()
        except ExchangeError:
            logging.getLogger(__name__).warning("已平止盈待核")

def _closed_times(ex):
    # 原生补费不再查已知费率的平仓。只按子号补足成交时间，不重复触发退出。
    from sqlalchemy import select
    for trade in Trade.session.scalars(select(Trade).join(Order).filter(
            Trade.is_open.is_(False), Trade.enter_tag == "LeadLimit",
            Order.ft_is_open.is_(True), Order.order_type == "limit")).unique():
        _closed_limits(ex, trade)
    for o in Order.session.scalars(select(Order).join(Trade).filter(
            Trade.is_open.is_(False), Order.ft_order_side == "stoploss", Order.ft_order_tag.startswith("child:"),
            Order.ft_is_open.is_(False), Order.filled > 0, Order.order_filled_date.is_(None))):
        row = dict(id=o.ft_order_tag[6:], filled=o.safe_filled)
        _child_trades(ex, o, row)
        if stamp := _fill_time(row):
            o.order_filled_date = datetime.fromtimestamp(stamp/1000, UTC)
            o.trade.update_trade(o, recalculating=True)
            Trade.commit()

def _reconcile_entries(bot):
    # 原生启动查单只更新委托。用同拍守护读数核清这笔，再由原生核交易所历史和钱包、回收空记录。
    if bot.config.get("runmode") != RunMode.LIVE or bot.config.get("dry_run") is not False: return
    try:
        root = Path(bot.config["user_data_dir"]) / "risk"
        if (root / "halt").exists() or time.monotonic() < getattr(bot.exchange, "receipt_after", 0): return
        beat = json.loads((root / ".guard-beat").read_bytes())["data"]
        if not 0 <= time.time() * 1000 - beat["observed"] < 12000: return
        # 原生 status 只列有成交或尚在挂的单。回到交易库逐张核对方向和终态。
        candidates = {t["trade_id"]: t["pair"] for t in beat["trades"] if t.get("enter_tag") == "LeadLimit"
                      and t["is_open"] is True and t["amount"] == 0 and t["orders"] == []}
        if not candidates: return
        busy = {o["symbol"] for o in beat["orders"] + beat["stops"]}
        busy.update(p["symbol"] for p in beat["positions"] + beat["balance"]["positions"] if Decimal(p["positionAmt"]))
        now = time.monotonic()
        retry = bot._entry_recheck = {k: v for k, v in getattr(bot, "_entry_recheck", {}).items() if v > now}
        for t in Trade.get_open_trades():
            if (candidates.get(t.id) != t.pair or t.enter_tag != "LeadLimit" or t.amount != 0 or not t.orders
                    or any(o.ft_is_open is not False or o.status != "canceled" or o.filled != 0
                           or o.ft_order_side != t.entry_side for o in t.orders)
                    or t.pair.split(":")[0].replace("/", "") in busy or t.id in retry
                    or K.get_value("pending.entry." + t.pair)): continue
            if not bot.handle_onexchange_order(t): retry[t.id] = now + 60
    except (OSError, KeyError, AttributeError, TypeError, ValueError, ArithmeticError): return


def _start(bot):
    levels = []
    if bot.config.get("runmode") == RunMode.LIVE:
        table = bot.config.get("按标签止损", {})
        # 原生建仓只传全局比例。按标签初始化，后续调价与最低金额仍走原生。
        def adjust(trade, current_price, stoploss, initial=False, allow_refresh=False):
            if initial and (value := table.get(trade.enter_tag)) is not None:
                stoploss = value
            return adjust.native(trade, current_price, stoploss, initial, allow_refresh)
        adjust.native = getattr(Trade.adjust_stop_loss, "native", Trade.adjust_stop_loss)
        Trade.adjust_stop_loss = adjust
        for t in Trade.get_open_trades():
            value = table.get(t.enter_tag)
            if t.enter_tag == "LeadLimit":
                value = t.stop_loss_pct or bot.strategy.stoploss
            if value is None:
                value = bot.config.get("守护止损")
                if value is None or t.stop_loss_pct is None or t.stop_loss_pct <= value: continue
            if t.amount > 0 or (t.amount == 0 and not t.has_open_sl_orders
                    and t.initial_stop_loss_pct == value
                    and any(o.ft_order_side == t.entry_side for o in t.open_orders)):
                levels.append((t, t.stop_loss, t.stop_loss_pct, t.initial_stop_loss, t.initial_stop_loss_pct, value))
    if not levels:
        _start.native(bot)
    else:
        refresh = bot.startup_update_open_orders
        own = "startup_update_open_orders" in vars(bot)
        def restore():
            for t, price, pct, initial, ratio, value in levels:
                if price and ratio is not None:
                    t.stop_loss, t.stop_loss_pct = price, pct
                    t.initial_stop_loss, t.initial_stop_loss_pct = initial, ratio
                t.adjust_stop_loss(t.open_rate, value)
            return refresh()
        bot.startup_update_open_orders = restore
        try: _start.native(bot)
        finally:
            if own: bot.startup_update_open_orders = refresh
            else: del bot.startup_update_open_orders
    _reconcile_entries(bot)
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

def _has_cut(trade):
    # 只有曾发过分批退出的旧仓可能留有上调线。普通整仓退出和止损子单不算。
    return not trade.is_short and any(o.ft_order_side == trade.exit_side and o.ft_order_tag in ("减", "收") for o in trade.orders)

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
    target = tag == "target" and trade.enter_tag == "LeadLimit"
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
            if row.get("status") not in NON_OPEN_EXCHANGE_STATES and not ((cut or target) and row.get("status") == "open") or row.get("symbol") != trade.pair or row.get("filled") is None:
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
        kind = "limit" if target else "market"
        if o.get("side") != trade.exit_side or o.get("reduceOnly") is not True or o.get("type") != kind: continue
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
        if kind == "limit" and old.ft_is_open:
            Trade.commit()
            K.delete_value(key)  # 已认回的止盈单交给原生超时处理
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
            try:
                try:
                    if not bot.strategy._same(trade) and bot.strategy.wallets.get_owned(trade.pair, trade.base_currency) == 0: return False
                except TemporaryError as e:  # 钱包超时仍查列表，确认缺保照常退出。
                    if isinstance(e, DDosProtection) or isinstance(e.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)): raise
                bot.strategy._checked(trade)
            except DDosProtection: raise
            except Exception as e:
                if any(isinstance(err, (ccxt.DDoSProtection, ccxt.RateLimitExceeded)) for err in (e, e.__cause__)): raise DDosProtection("查询止损受限") from e
                # 列表已确认缺保，退出被拒后即使重启、再超时，也不能把本地旧单当保护。核回足额单由 _checked 清除。
                if trade.open_sl_orders and isinstance(e, StopIteration):
                    K.store_value("pending.stop." + trade.pair, trade.id)
                if K.get_int_value("pending.stop." + trade.pair) == trade.id or not isinstance(e, (TemporaryError, ccxt.BaseError)) or not any(MISSING.get((trade.pair, o.order_id)) == "timeout"
                        and o.safe_remaining >= trade.amount and (trade.pair, o.order_id) not in REPLACING for o in trade.open_sl_orders):
                    return _exit_uncovered(bot, trade, trade.stoploss_or_liquidation)
                bot.strategy._unread_stops.add(trade.pair)
    # 减仓在途，补挂失效后仍按上调线退出。足额追平才交还交易所的标记价触发。
    if _has_cut(trade):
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
    receipt = str(pending).split(":", 6)
    if not pending or receipt[2:3] == ["throttle"]:
        return _trail.native(bot, trade, order)
    if (not trade.is_short and len(receipt) > 5 and receipt[5] in ("减", "收")
            and (floor := trade.stoploss_or_liquidation) > max(order.get("stopPrice") or 0, trade.get_custom_data("deferred_floor", 0))):
        trade.set_custom_data("deferred_floor", floor)
_trail.native = getattr(FreqtradeBot.handle_trailing_stoploss_on_exchange, "native", FreqtradeBot.handle_trailing_stoploss_on_exchange)


def _tracked_exit(bot, trade, limit, exit_check, **kw):
    # 减仓丢了回执，再发一张就减两次，一律留号，查清再发。整仓退出只减仓，重发也平不过头，读不到保护时才留号。保留原生的数量、标签和返回值。
    def submit(): return _tracked_exit.native(bot, trade, limit, exit_check, **kw)
    if exit_check.exit_type == ExitType.EMERGENCY_EXIT: bot.strategy._refused = trade.id
    if (trade.enter_tag == "LeadLimit"
            and exit_check.exit_type == ExitType.CUSTOM_EXIT):
        reason = exit_check.exit_reason
        if trade.id in bot.strategy._exiting or K.get_value(f"pending.exit.{trade.id}"): return False
        if reason != "target": kw["ordertype"] = "market"
        return _exit_uncovered(bot, trade, limit, submit=submit, tag=reason)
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


def _protect_piece(bot, trade, order):
    # 余单撤回未确认时，先按累计成交保护，保留原始单号，交下一轮继续核。
    if not trade.is_open or not order.safe_filled: return
    trade.amount = order.safe_filled
    trade.open_rate = order.safe_price
    trade.stake_amount = trade.amount * trade.open_rate / trade.leverage
    bot.strategy.order_filled(trade.pair, trade, order, datetime.now(UTC))
    trade.set_liquidation_price(bot.exchange.get_liquidation_price(
        pair=trade.pair, open_rate=trade.open_rate, is_short=trade.is_short, amount=trade.amount,
        stake_amount=trade.stake_amount, leverage=trade.leverage, wallet_balance=trade.stake_amount))
    bot.strategy.ft_stoploss_adjust(trade.open_rate, trade, datetime.now(UTC), 0., 0., after_fill=True)
    Trade.commit()
    if not any(o.safe_remaining >= trade.amount for o in trade.open_sl_orders):
        bot.create_stoploss_order(trade, trade.stoploss_or_liquidation)


def _cancel_enter(bot, trade, order, order_obj, reason, replacing=False):
    if getattr(trade, "enter_tag", None) != "LeadLimit":
        return _cancel_enter.native(bot, trade, order, order_obj, reason, replacing)
    pair, oid = trade.pair, order_obj.order_id
    key = "pending.entry." + pair
    row = order
    if row.get("status") not in NON_OPEN_EXCHANGE_STATES:
        # 先存撤回意图。即使进程在发出后退出，也能按原客户单号认回。
        intent = trade.get_custom_data("entry_request") or dict(
            pair=pair, side=trade.entry_side, amount=order_obj.safe_amount, price=order_obj.ft_price,
            decision=order_obj.order_date_utc.isoformat(), client=order.get("clientOrderId"))
        K.store_value(key, json.dumps(dict(intent, oid=oid), separators=(",", ":")))
        try:
            row = bot.exchange.cancel_order_with_result(oid, pair, order_obj.safe_amount)
        except FreqtradeException:
            if order_obj.safe_filled: _protect_piece(bot, trade, order_obj)
            return False
    # 原生在撤单和单查都失败时会合成一份不含币种和方向的回执。
    if (not isinstance(row, dict) or row.get("id") != oid or row.get("symbol") != pair
            or row.get("side") != trade.entry_side or row.get("filled") is None
            or not order_obj.safe_filled <= row["filled"] <= order_obj.safe_amount
            or row.get("status") not in NON_OPEN_EXCHANGE_STATES):
        if (isinstance(row, dict) and row.get("id") == oid and row.get("symbol") == pair and row.get("side") == trade.entry_side
                and row.get("status") == "open" and order_obj.safe_filled < (row.get("filled") or 0) <= order_obj.safe_amount):
            order_obj.update_from_ccxt_object(row)
        if order_obj.safe_filled: _protect_piece(bot, trade, order_obj)
        return False
    result = _cancel_enter.native(bot, trade, row, order_obj, reason, False)
    K.delete_value(key)
    if row["filled"] and trade.is_open and trade.amount:
        bot.handle_stoploss_on_exchange(trade)
    return result
_cancel_enter.native = getattr(FreqtradeBot.handle_cancel_enter, "native", FreqtradeBot.handle_cancel_enter)


def _replace(bot, order, order_obj, trade, new_order_price, is_entry, cancel_reason, replacing=False):
    # 本策略撤单后从新信号重算最小量，未确认的旧单交下轮核对。
    if trade.enter_tag == "LeadLimit" and is_entry:
        return bot.handle_cancel_order(order, order_obj, trade, cancel_reason)
    return _replace.native(bot, order, order_obj, trade, new_order_price, is_entry, cancel_reason, replacing)
_replace.native = getattr(FreqtradeBot.handle_replace_order, "native", FreqtradeBot.handle_replace_order)


def _cancel_piece(bot, order, order_obj, trade, reason, replacing=False):
    if (trade.enter_tag != "LeadLimit" or order_obj.ft_order_side == trade.entry_side
            or order["status"] != "open" or not order_obj.safe_filled):
        return _cancel_piece.native(bot, order, order_obj, trade, reason, replacing)
    row = bot.exchange.cancel_order_with_result(order_obj.order_id, trade.pair, order_obj.safe_amount)
    if (not row or row.get("id") != order_obj.order_id or row.get("status") not in NON_OPEN_EXCHANGE_STATES
            or (row.get("filled") or 0) < order_obj.safe_filled):
        return False
    result = _cancel_piece.native(bot, row, order_obj, trade, reason, False)
    if trade.is_open and trade.amount and not trade.has_open_orders and not result:
        bot.emergency_exit(trade, order_obj.safe_price, trade.amount)
    return result
_cancel_piece.native = getattr(FreqtradeBot.handle_cancel_order, "native", FreqtradeBot.handle_cancel_order)


def _entry_receipt(record, row):
    return (isinstance(row, dict) and row.get("id") and row.get("symbol") == record["pair"]
            and row.get("side") == record["side"] and row.get("amount") == record["amount"]
            and row.get("price") == record["price"] and row.get("filled") is not None
            and 0 <= row["filled"] <= record["amount"] and row.get("clientOrderId") == record["client"]
            and row.get("status") in (*NON_OPEN_EXCHANGE_STATES, "open"))


def _recover_entry(bot, key, record):
    ex = bot.exchange
    pair, client, oid = record["pair"], record["client"], record.get("oid")
    params = {"origClientOrderId": client} if client else {}
    checked = time.time_ns() // 1000000
    try:
        row = ex.fetch_order(client or oid, pair, params, count=0)
    except InvalidOrderException as exc:
        if not client or oid or record.get("seen") or not isinstance(exc.__cause__, ccxt.OrderNotFound): raise
        # 从首次查无此单计，覆盖发单排队和中途重启。过了签名窗口再单查、核在途。
        if "end" not in record:
            window = int(record.get("window") or bot.strategy._exit_read()[0])
            K.store_value(key, json.dumps(dict(record, end=checked + window + 1000)))
            return
        if checked <= record["end"]: return
        active = bot.strategy._exit_read(SimpleNamespace(pair=pair))
        if not isinstance(active, list) or any(not o.get("clientOrderId") for o in active): return
        row = next((o for o in active if o["clientOrderId"] == client), None)
        if row is None:
            K.delete_value(key)
            return
    if row and row.get("clientOrderId") == client and row.get("id") and not (oid or record.get("seen")):
        record["seen"] = row["id"]
        K.store_value(key, json.dumps(record))
    known = oid or record.get("seen")
    if not _entry_receipt(record, row) or known and str(row["id"]) != known: return
    terminal = row["status"] in NON_OPEN_EXCHANGE_STATES
    entry = Order.order_by_id(row["id"], pair)
    if not entry:
        if terminal and not row["filled"]:
            K.delete_value(key)
            return
        if any(t.pair == pair for t in Trade.get_open_trades()): return
        # 只恢复已存在的交易所订单，交原生入账和补挂。不能再调用下单入口。
        price, amount = record["price"], record["amount"]
        fee = ex.get_fee(symbol=pair, taker_or_maker="maker")
        trade = Trade(pair=pair, exchange=ex.id, strategy="LeadLimit", enter_tag="LeadLimit",
                      base_currency=ex.get_pair_base_currency(pair), stake_currency=bot.config["stake_currency"],
                      stake_amount=amount * price / 10, open_rate=price, open_rate_requested=price,
                      amount=0., amount_requested=amount, fee_open=fee, fee_close=fee, timeframe=1,
                      open_date=datetime.fromtimestamp(row["timestamp"] / 1000, UTC), is_open=True,
                      is_short=record["side"] == "sell", leverage=10., trading_mode=bot.trading_mode,
                      amount_precision=ex.get_precision_amount(pair), price_precision=ex.get_precision_price(pair),
                      precision_mode=ex.precisionMode, precision_mode_price=ex.precision_mode_price,
                      contract_size=ex.get_contract_size(pair))
        trade.adjust_stop_loss(price, bot.strategy.stoploss, initial=True)
        entry = Order.parse_from_ccxt_object(row, pair, record["side"], amount, price)
        entry.ft_order_tag = "LeadLimit"
        trade.orders.append(entry)
        Trade.session.add(trade)
        Trade.commit()
        trade.set_custom_data("entry_request", record)
    else:
        trade = entry.trade
        if not trade.is_open or not entry.ft_is_open:
            if terminal and row["filled"] == entry.safe_filled: K.delete_value(key)
            return
    if terminal:
        if row["filled"]:
            bot.update_trade_state(trade, entry.order_id, row)
            if trade.is_open and not trade.open_sl_orders: bot.handle_stoploss_on_exchange(trade)
        else:
            bot.handle_cancel_enter(trade, row, entry, "timeout")
        K.delete_value(key)
    elif row["filled"] or oid:
        entry.update_from_ccxt_object(row)
        bot.handle_cancel_enter(trade, row, entry, "timeout")


def _manage(bot):
    for pair in bot.config["exchange"]["pair_whitelist"]:
        key = "pending.entry." + pair
        if not (payload := K.get_value(key)): continue
        if time.monotonic() < getattr(bot.exchange, "receipt_after", 0): break
        try:
            _recover_entry(bot, key, json.loads(payload))
        except Exception as exc:
            bot.strategy.skip(pair, "核对委托 " + type(exc).__name__)
            if _receipt_backoff(bot.exchange, exc): break
    result = _manage.native(bot)
    _reconcile_entries(bot)
    return result
_manage.native = getattr(FreqtradeBot.manage_open_orders, "native", FreqtradeBot.manage_open_orders)


def _enter(bot, pair, *args, **kw):
    # 原生到下一轮才挂止损，加仓还先撤旧的。成交后当轮就挂，没挂成的照旧由下一轮核对、补挂或平掉。
    key = "pending.entry." + pair
    lead = kw.get("enter_tag") == "LeadLimit"
    if lead and K.get_value(key): return bot.strategy.skip(pair, "委托待核")
    token = ENTRY.set(bot.strategy if lead else None)
    try:
        done = _enter.native(bot, pair, *args, **kw)
    finally: ENTRY.reset(token)
    for trade in Trade.get_trades([Trade.pair == pair, Trade.is_open.is_(True)]).all() if done else ():
        # 原生的汇总只含终态。未完成入场单保留原号，已成部分按累计量保护，终态以后仍让原生重算一次。
        if trade.enter_tag == "LeadLimit":
            if payload := K.get_value(key):
                trade.set_custom_data("entry_request", json.loads(payload))
                K.delete_value(key)
            partial = next((o for o in trade.open_orders if o.ft_order_side == trade.entry_side and o.safe_filled), None)
            if partial:
                bot.handle_cancel_order(partial.to_ccxt_object(), partial, trade, "partial")
            try: bot.strategy.accepted(trade)
            except Exception: bot.strategy.skip(pair, "委托记录未写入")
            # 原生先管退出再入场。发出当拍即成交的单不等下一轮，先挂止损，再走同一个退出入口。
            if trade.is_open and trade.has_open_position and not trade.has_open_orders:
                if not partial and not trade.open_sl_orders: bot.handle_stoploss_on_exchange(trade)
                if trade.is_open and any(o.safe_remaining >= trade.amount for o in trade.open_sl_orders):
                    bot.handle_trade(trade)
            continue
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
    strategy = ENTRY.get() if not kw.get("reduceOnly") else None
    try:
        if strategy:
            pair = kw["pair"]
            key = "pending.entry." + pair
            if K.get_value(key): raise InvalidOrderException("委托待核")
            if ex._config["dry_run"] and not strategy._entry_slot(pair):
                raise InvalidOrderException("入场等下一轮")
            quote = strategy.quotes[pair]
            record = dict(pair=pair, client=client, price=kw["rate"], side=kw["side"],
                          amount=quote["amount"], decision=quote["decision"])
            if "recvWindow" in params: record["window"] = params["recvWindow"]
            K.store_value(key, json.dumps(record, separators=(",", ":")))
        try:
            result = _send.native(ex, **kw)
            if strategy and (not result or not result.get("id") or result.get("status") not in (*NON_OPEN_EXCHANGE_STATES, "open")):
                raise TemporaryError("入场单回执待核")
        except (TypeError, AttributeError, KeyError, ValueError) as exc:
            if not strategy: raise
            strategy.skip(pair, "入场单回执待核")
            raise TemporaryError("入场单回执待核") from exc
        except FreqtradeException as exc:
            if strategy:
                strategy.skip(pair, "交易所回执 " + type(exc).__name__)
                cause = exc.__cause__
                if (isinstance(cause, (ccxt.OperationRejected, ccxt.InvalidNonce, ccxt.RateLimitExceeded,
                                       ccxt.OrderNotFillable, ccxt.InsufficientFunds))
                        or isinstance(cause, ccxt.InvalidOrder) and str(cause) == "entry permission expired"
                        or isinstance(cause, ccxt.ExchangeError) and re.search(r'"code"\s*:\s*-(5022|2019|4164)\b', str(cause))):
                    K.delete_value(key)
            raise
        if strategy and result and result.get("status") in NON_OPEN_EXCHANGE_STATES and result.get("filled") == 0:
            K.delete_value(key)
            strategy.skip(pair, "委托未受理")
        return result
    except TemporaryError as error:
        if isinstance(error.__cause__, ccxt.OperationFailed) and not isinstance(error.__cause__, (ccxt.DDoSProtection, ccxt.RateLimitExceeded, ccxt.InvalidNonce)):  # 这三种明说了没收
            for wait in 0, 1, 2:
                if time.monotonic() < getattr(ex, "receipt_after", 0): break
                time.sleep(wait)
                try:
                    row = ex.fetch_order(client, kw["pair"], {"origClientOrderId": client}, count=0)
                    if strategy and not _entry_receipt(record, row): break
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
    if trade.enter_tag == "LeadLimit":
        if trade.liquidation_price and trade.get_custom_data("sigma"):
            try:
                _, line = bot.strategy.levels(trade.pair, trade)
            except (ValueError, KeyError, TypeError):
                if not uncertain and trade.id not in bot.strategy._exiting and not K.get_value(f"pending.exit.{trade.id}"):
                    return _exit_uncovered(bot, trade, stop_price)
                line = stop_price
            prices = [line, stop_price, trade.stop_loss, *(o.stop_price for o in trade.open_sl_orders)]
            stop_price = (min if trade.is_short else max)(p for p in prices if p and p > 0)
            trade.stop_loss = stop_price
            # 标记价暂时读不到仍要挂保护，交易所拒绝已穿线的单时原生会立即退出。
            try:
                mark = float(bot.strategy._exit_read(mark_pair=trade.pair)["markPrice"])
            except Exception:
                mark = None
            if (mark and mark > 0 and (mark >= stop_price if trade.is_short else mark <= stop_price)
                    and not uncertain and not K.get_value(f"pending.exit.{trade.id}")
                    and trade.id not in bot.strategy._exiting):
                return _exit_uncovered(bot, trade, stop_price)
    missing = [(trade.pair, o.order_id) for o in trade.open_sl_orders if (trade.pair, o.order_id) in MISSING]
    if not uncertain and any(MISSING[k] for k in missing):
        # 暂不能撤换时仍保留已上调的退出线。实盘启用交易所止损后，原生不再本地判穿线。
        if len(trade.open_sl_orders) > 1 and _has_cut(trade) and stop_price > trade.get_custom_data("deferred_floor", 0):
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


class LeadLimit(LeadCallbacks, IStrategy):
    timeframe = "1m"
    startup_candle_count = 1000
    can_short = True
    stoploss = -1.0
    use_custom_stoploss = True
    minimal_roi = {}
    position_adjustment_enable = False

    def __init__(self, config):
        super().__init__(config)
        self.init_lead()
        self._quotes, self._write_wait = 0, Lock()
    def ft_bot_start(self, **kwargs):
        super().ft_bot_start(**kwargs)
        if self.config["runmode"] == RunMode.LIVE: self._market_start()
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
            if not opening.get():
                self._count_request(a[0] if a else kw.get("request"))
                return fetch(*a, **kw)
            gate = os.open(Path(self.config["user_data_dir"]) / "risk", os.O_RDONLY)
            try:
                intent, self._intent = self._intent, None
                try: fcntl.flock(gate, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError: raise ccxt.InvalidOrder("entry permission expired")
                if not intent or not self._permitted(intent) or not self._entry_slot(intent[0]):
                    raise ccxt.InvalidOrder("entry permission expired")
                return fetch(*a, **kw)
            finally: os.close(gate)
        def post(q):
            if q.get("reduceOnly") in (True, "true"): return send(q)
            token = opening.set(True)
            try: return send(dict(q, maxRetriesOnFailure=0))
            finally: opening.reset(token)
        api.session.send, api.fapiPrivatePostOrder = checked, post
    def _count_request(self, request):
        # 只数实发的订单写请求，重试也占一次。撤单、止损和退出只记数，不拦截。
        if (getattr(request, "method", None) in ("DELETE", "PUT", "POST")
                and getattr(request, "url", "").partition("?")[0].lower().endswith(("order", "orders"))):
            self.request_slot(datetime.now(UTC), consume=True)

    def _entry_slot(self, pair):
        now = datetime.now(UTC)
        if not self.request_slot(now) or not self.pair_slot(pair, now, consume=True):
            return False
        self.request_slot(now, consume=True)
        return True

    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)
    def _market_start(self):
        # Freqtrade 的合约行情用 ccxt.pro。只管实盘进程的币安 K 线，交易和账户请求走原生。
        from ccxt.pro import binance
        try: self._quotes = float((Path(self.config["user_data_dir"]) / ".market-after").read_text())
        except FileNotFoundError: pass
        except (OSError, ValueError): self._quotes = time.time() + 3600
        def bars(url): return url.partition("?")[0].lower().endswith("klines")
        async def candles(client, url, *a, **kw):
            # CCXT 排队结束、实际取数之前再查。已在途的回执只延长等待。
            if bars(url) and time.time() < self._quotes: raise RuntimeError("行情退避")
            return await candles.native(client, url, *a, **kw)
        def response(client, status, reason, url, method, headers, text, *more):
            if bars(url) and status in (403, 418, 429, 451):
                self._market_wait(headers, text)
                raise RuntimeError("行情退避")
            return response.native(client, status, reason, url, method, headers, text, *more)
        candles.native = getattr(binance.fetch, "native", binance.fetch)
        response.native = getattr(binance.on_rest_response, "native", binance.on_rest_response)
        binance.fetch, binance.on_rest_response = candles, response
    def _market_wait(self, headers, text):
        from email.utils import parsedate_to_datetime
        now = time.time()
        value = next((v.strip() for k, v in headers.items() if k.lower() == "retry-after"), "")
        try: until = now + int(value) if value.isdecimal() else parsedate_to_datetime(value).timestamp()
        except (TypeError, ValueError, OverflowError, OSError): until = 0
        if ban := re.search(r"banned until ([0-9]{13})", text): until = max(until, int(ban[1])/1000)
        if until <= now: until = now + 3600
        with self._write_wait:
            self._quotes = max(self._quotes, until)
            if self.config["runmode"] != RunMode.LIVE: return
            try:
                target = Path(self.config["user_data_dir"]) / ".market-after"
                tmp = target.with_suffix(".tmp")
                tmp.write_text(str(self._quotes))
                tmp.replace(target)
            except OSError: logging.getLogger(__name__).warning("行情等待时间未能写入")
    def populate_entry_trend(self, dataframe, metadata):
        dataframe = super().populate_entry_trend(dataframe, metadata)
        dataframe["enter_tag"] = "LeadLimit"
        return dataframe

    def custom_stake_amount(self, pair, current_time, current_rate, min_stake, max_stake,
                            leverage, side, **kwargs):
        self.sizing_intent = None
        if pair not in self.dp.current_whitelist(): return 0.
        stake = super().custom_stake_amount(pair, leverage, min_stake, max_stake,
                                            current_rate=current_rate, current_time=current_time)
        if stake and current_rate > 0:
            self.sizing_intent = (pair, side, current_rate, stake / current_rate * leverage)
            return stake
        return 0.

    def _exact(self, trade):
        tick = self.dp.market(trade.pair)["precision"]["amount"] if hasattr(self.dp, "market") else trade.amount_precision
        return amount_to_contract_precision(trade.amount, tick, ccxt.TICK_SIZE, 1) == trade.amount
    def _same(self, trade, sold=0):
        if not self._stream(): return True
        self.wallets.update()
        if abs(self.wallets.get_owned(trade.pair, trade.base_currency) + sold - trade.amount) < 1e-9: return True
        logging.getLogger(__name__).warning("交易所持仓和交易库对不上")
        return False
    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit, after_fill=False, **kwargs):
        if trade.enter_tag == "LeadLimit":
            return super().custom_stoploss(pair, trade, current_time, current_rate, current_profit, after_fill)
        # 迟到的成交使保护不足，按旧单价收紧一格触发原生换足量。
        if not after_fill: return None
        if not trade.open_sl_orders or any(o.safe_remaining >= trade.amount for o in trade.open_sl_orders):
            return None
        prices = [o.stop_price for o in trade.open_sl_orders if o.stop_price]
        if not prices: return None
        target = min(prices) - trade.price_precision if trade.is_short else max(prices) + trade.price_precision
        if (target >= trade.stop_loss if trade.is_short else target <= trade.stop_loss): return None
        return stoploss_from_absolute(target, current_rate, is_short=trade.is_short, leverage=trade.leverage)

    def _exit_read(self, trade=None, *, mark_pair=None, meter=False):
        api = self.dp._exchange._api
        if meter:
            from email.utils import parsedate_to_datetime
            if not str(api.last_request_url).startswith("https://fapi.binance.com/fapi/"): return None
            h = {k.lower(): v for k, v in (api.last_response_headers or {}).items()
                 if k.lower() in ("date", "x-mbx-used-weight-1m")}
            stamp = parsedate_to_datetime(h["date"])
            if stamp.tzinfo: return int(stamp.timestamp() * 1000), int(h["x-mbx-used-weight-1m"])
            return None
        if mark_pair:
            timeout = api.timeout
            try:
                api.timeout = min(timeout, 1000)
                return self.dp._exchange.fetch_funding_rate(mark_pair, count=0)
            finally: api.timeout = timeout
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
    def _checked(self, trade):
        real = Trade.session.get(Trade, trade.id)
        try:
            with Trade.session.begin_nested():
                keep = [o for o in real.open_sl_orders if MISSING.get((trade.pair, o.order_id))
                        or (o.ft_order_tag or "").startswith("child:")]
                self._listed_stop(trade)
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
        if self._stream() and current_rate is not None and _has_cut(trade) and current_rate <= trade.get_custom_data("deferred_floor", 0):
            self._deferred_rate = current_rate
            return None
        def crossed():  # 启用交易所止损后，原生在实盘不再本地判穿线。
            return current_rate is not None and (line := trade.stoploss_or_liquidation) and (current_rate >= line if trade.is_short else current_rate <= line)
        if self._stream() and pair in getattr(self, "_unread_stops", ()):
            if crossed() or not trade.open_sl_orders and _naked(trade) == 0: return "uncovered"
        elif self._stream():
            since = getattr(self, "_loop_at", current_time - timedelta(minutes=5))
            fresh = [o for o in trade.open_sl_orders if o.order_update_date and o.order_update_date.replace(tzinfo=UTC) >= since and (not REPLACING or (pair, o.order_id) not in REPLACING)]
            covered = any(o.safe_remaining >= trade.amount for o in fresh)
            if len(fresh) < len(trade.open_sl_orders) or not covered or any(o.safe_remaining < trade.amount for o in fresh):
                if trade.select_order(trade.exit_side, is_open=True): return None
                try:
                    if not covered and not self._same(trade): return "uncovered" if self.wallets.get_owned(pair, trade.base_currency) else None
                    self._checked(trade)
                    covered = True
                    # 新单已核足额，才清理仍在挂的旧小单。触发中、撤单在途和未知号继续对账。
                    for prev in Trade.session.get(Trade, trade.id).open_sl_orders:
                        key = pair, prev.order_id
                        if prev.safe_remaining >= trade.amount or key in REPLACING or key in MISSING or (prev.ft_order_tag or "").startswith("child:"): continue
                        r = _cancel_stop.retry(prev.order_id, pair, prev.ft_amount)
                        if r.get("status") == "canceled" and r.get("filled") == 0: prev.update_from_ccxt_object(r)
                except Exception:
                    # 刚才那张没挂上的，30 秒内下一轮再补，这期间自己盯线。时限读不出就当到了。
                    try: wait = not crossed() and _naked(trade)
                    except Exception: wait = None
                    if not covered and not wait: return "uncovered"
        try:
            # 公告了下架日就平，不等交割：到那时交易所的仓没了，库里那笔永远开着，守护对不上笔数，整个账户停开。
            # 查的是原生每小时重取的合约表，不另打接口。BTC 那行没取到时，原生会把永续统一的 2100 年也当下架日，所以只认一年内的。
            if self._stream() and (day := self.dp.check_delisting(pair)) and day < current_time + timedelta(days=365): return "delisted"
        except Exception as error: logging.getLogger(__name__).warning("下架日没查到，当没有 %s", type(error).__name__)
        if trade.enter_tag == "LeadLimit":
            return super().custom_exit(pair, trade, current_time, current_rate, **kwargs)
        if trade.date_entry_fill_utc and self.check_exit_timeout(pair, trade, None, current_time):
            return "expiry"

    def bot_loop_start(self, current_time, **kwargs):
        self._loop_at = datetime.now(UTC)
        self._exiting, self._unread_stops, self._stop_attempted = set(), set(), set()
        REPLACING.clear()  # 撤单之前的回报不作换单后的凭证
        MISSING.clear()
        if self._stream():
            FreqtradeBot.handle_cancel_order, FreqtradeBot.handle_cancel_enter = _cancel_piece, _cancel_enter
            FreqtradeBot.handle_replace_order, FreqtradeBot.manage_open_orders = _replace, _manage
            FreqtradeBot.handle_trade, FreqtradeBot.create_stoploss_order = _handle_trade, _create_stop
            Exchange.cancel_stoploss_order_with_result = _cancel_stop
            FreqtradeBot.handle_stoploss_on_exchange = _poll_stop
            FreqtradeBot.handle_trailing_stoploss_on_exchange = _trail
            FreqtradeBot.execute_trade_exit, FreqtradeBot.execute_entry, Exchange.create_order = _tracked_exit, _enter, _send
            if self.wallets is not None:
                late = any(t.open_sl_orders and all(o.safe_remaining < t.amount for o in t.open_sl_orders) for t in Trade.get_open_trades())
                interval = 0 if late else self.config["order_types"].get("stoploss_on_exchange_interval", 60)
                self.order_types = dict(self.order_types, stoploss_on_exchange_interval=interval)
        if self.config["runmode"] == RunMode.LIVE:
            # 相邻两轮开始的实时间隔包括等待，才知道下一次补挂要等多久。刚启动没有上一轮。
            tick = time.monotonic_ns()
            if (prev := getattr(self, "_last_loop_ns", None)) is not None:
                logging.getLogger(__name__).info("主循环间隔 %d 毫秒", (tick - prev + 999999) // 1000000)
            self._last_loop_ns = tick
            for tag in self.config["撤下"]:
                if tag == "LeadLimit" and not self.config["撤下"][tag]["天"]: continue
                key = "trial." + tag
                if K.get_value(key) is None: K.store_value(key, int(current_time.timestamp()))

    def _paid_return(self, trade, now):
        # 原生净额可能少末期资金费。发单前按本次看到的成交核对已结算回执，只读，缺失不回退。
        try:
            path = Path(self.config["user_data_dir"]) / "risk" / f"trial-{trade.id}.json"
            proof = json.loads(path.read_bytes())
            if (type(proof["version"]) is not int or proof["version"] != 1
                    or type(proof["trade_id"]) is not int or proof["trade_id"] != trade.id
                    or proof["is_short"] is not trade.is_short or proof["pair"] != trade.pair
                    or proof["enter_tag"] != trade.enter_tag or type(proof["checked_ms"]) is not int
                    or not int(trade.close_date_utc.timestamp()*1000) <= proof["checked_ms"] <= int(now*1000)):
                return None
            # 策略需独立加载。摘要格式与 ops/research/流水.py 的 order_digest 相同。
            rows = sorted((o.order_id, o.ft_order_side, str(Decimal(str(o.filled)).normalize()))
                          for o in trade.orders if o.filled)
            if proof["orders"] != sha256(json.dumps(rows).encode()).hexdigest(): return None
            if not all(re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", proof[k]) for k in ("net", "quote")): return None
            quote = Fraction(proof["quote"])
            return Fraction(proof["net"]) / quote if quote > 0 else None
        except (OSError, KeyError, ValueError, TypeError, ArithmeticError, AttributeError):
            return None

    def _trial(self, tag, pair=None, at=None, resting=False):
        name = tag.split(".")[0]  # 组合里的信号写成 候选号.序号，合在一起算
        rule, start = self.config["撤下"][name], K.get_int_value("trial." + name)
        now = time.time()
        if not start or not start <= now < start + rule["天"] * 86400:
            return False
        # 按币防重仓，旧策略的同币仓也算。异币已平的仓仍按同一标签累计。
        if pair and Trade.get_trades([Trade.pair == pair, Trade.is_open.is_(True)], include_orders=False).first():
            return False
        running = 0
        n = 0
        # 按平仓先后累加，没平的排最后。先开的可能后平，照开仓先后加会漏掉已经到过的线。
        for t in sorted(Trade.get_trades([Trade.enter_tag.startswith(name)]), key=lambda t: (t.close_date_utc or datetime.max.replace(tzinfo=UTC), t.pair, t.id)):
            if t.enter_tag.split(".")[0] != name:
                continue
            if t.is_open:
                if not pair and not resting: return False
                continue
            if not t.nr_of_successful_entries:
                continue
            if name == "LeadLimit" and self.config["runmode"] == RunMode.LIVE:
                paid = self._paid_return(t, now)
                if paid is None: return False
            else:
                # 模拟和旧标签沿用原生账，不读取真钱回执。
                paid = Fraction(str(t.close_profit_abs)) / sum(Fraction(str(o.safe_price)) * Fraction(str(o.safe_filled))
                                                              for o in t.select_filled_orders(t.entry_side))
            running += 10000 * paid
            n += 1
            if running <= rule["基点"] or n >= rule.get("笔", n + 1):
                return False
        return True
    def confirm_trade_entry(self, pair, side, rate, amount, order_type, current_time, **kwargs):
        self._intent = None
        tag = kwargs.get("entry_tag")
        if not self._permitted(tag=tag, pair=pair, at=current_time): return False
        try:
            expected, self.sizing_intent = self.sizing_intent, None
            if expected != (pair, side, rate, amount): return False
            if tag != "LeadLimit" or not super().confirm_trade_entry(
                    pair, side, rate, amount, order_type, current_time, **kwargs):
                return False
        except Exception as exc:
            # 原生回调抛出异常时默认允许，只记录错误类别。
            return self.skip(pair, "入场核对 " + type(exc).__name__, current_time)
        self._intent = (pair, side, current_time, tag)
        return True
    def check_entry_timeout(self, pair, trade, order, current_time, **kwargs):
        if order is None: return False
        return (super().check_entry_timeout(pair, trade, order, current_time, **kwargs)
                or not self._permitted(tag=trade.enter_tag, resting=True)
                or (trade.enter_tag == "LeadLimit" and self.stale(pair, current_time)))
    def _permitted(self, entry=None, tag=None, pair=None, at=None, *, resting=False):
        try:
            if entry: pair, _, at, tag = entry
            if (self.config["runmode"] == RunMode.DRY_RUN and self.config.get("dry_run") is True
                    and self.config.get("独立模拟") is True): return True
            if not self._stream():
                return self.config["runmode"] in (RunMode.BACKTEST, RunMode.HYPEROPT, RunMode.UTIL_NO_EXCHANGE)
            if not resting and time.time() < self._quotes: return False
            if self.config["runmode"] == RunMode.LIVE and not self._trial(tag, pair, at, resting): return False
            root = Path(self.config["user_data_dir"]) / "risk"
            try:
                record = json.loads((root / ".guard-entry.json").read_bytes())
            except FileNotFoundError:
                if entry and self.config.get("按权益定金额"): return False
            else:
                if record["blocked"] is not False: return False
                if entry and self.config.get("按权益定金额"):
                    equity = self.quotes[pair]["sizing"]["equity"]
                    if Fraction(str(record["equity"])) != Fraction(str(equity)): return False
                if resting:
                    return (0 <= time.time() - record["last"] < 60
                            and not (root / "halt").exists() and not (root / "continuity").exists())
            with (root / ".writer").open("rb") as owner:
                try:
                    fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    if resting and not owner.peek(1):
                        # 换拍时只保留原许可剩下的秒数，不给新单续期。
                        return (time.time() <= getattr(self, "_rest_until", 0)
                                and not (root / "halt").exists() and not (root / "continuity").exists())
                    with (root / "journal.ndjson").open("rb") as grant:
                        try: fcntl.flock(grant, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        except BlockingIOError: pass
                        else: return False
                    expires, reason = int(owner.read()), None
                    if entry is not None and expires >= time.time():
                        self.lock_pair(entry[0], entry[2] + timedelta(seconds=60), side=entry[1],
                                       reason=(reason := "entry " + os.urandom(8).hex()))
                    if expires >= time.time() and not (root / "halt").exists() and not (root / "continuity").exists():
                        self._rest_until = expires
                        return True
                    if reason: self.unlock_reason(reason)  # 还没调用发送。原生解掉全部同原因锁，原因唯一才只解本次新锁。
        except Exception: return False  # 原生回调异常默认允许，明确拒绝。
        return False
