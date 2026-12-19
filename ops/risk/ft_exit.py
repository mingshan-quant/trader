"""FT 2026.11 内部接点。只消费本次 Guard 检查所得动作，终态由下次独立读回决定。"""
from contextvars import ContextVar
from dataclasses import replace
from datetime import datetime, UTC
from json import loads
from math import isfinite
from re import fullmatch
from time import time
from types import SimpleNamespace

from ccxt import BadRequest, InsufficientFunds, InvalidNonce, InvalidOrder, OrderImmediatelyFillable, OrderNotFillable
from freqtrade.enums import ExitCheckTuple, ExitType, MarginMode, State, TradingMode
from freqtrade.exceptions import ExchangeError, InvalidOrderException
from freqtrade.exchange import timeframe_to_minutes
from freqtrade.freqtradebot import FreqtradeBot
from freqtrade.persistence import Order, PairLocks, Trade
from freqtrade.util import FtPrecise
from sqlalchemy import select

from ops.decision import EntryChecks
from ops.reconcile.readback import _ordinary, _position, check_execution, closed_fills, execution_id
from .guard import ENTRY_PARAMETER_REJECTIONS, Guard
from .nav import Unproven, number
from .orders import Receipt, decimal_text
from .protection import Snapshot, Stop, _matches, check_protection


_late_sync = ContextVar("ft_late_sync", default=None)
_trigger = ContextVar("ft_trigger", default=None)
_protecting = ContextVar("ft_protection", default=None)
_preparing = ContextVar("ft_preparing", default=False)
_attempt = ContextVar("ft_entry", default=None)


def active_checks(strategy) -> EntryChecks | None:
    """只向本次入场使用的同一策略对象提供回调记录。"""
    attempt = _attempt.get()
    if attempt is not None:
        bot, check, intent, _, _ = attempt
        if bot.strategy is strategy and check.intent is intent and not check.closed:
            return check
    return None


def _same_leverage(ex, pos, symbol, expected):
    """V3 不一定给杠杆。仅缺字段时核同一实例的逐合约配置，不用持仓保证金倒推。"""
    leverage = pos.get("leverage")
    raw = pos["info"].get("leverage")
    if raw is not None and number(str(raw)) != number(str(expected)):
        return False
    if leverage is not None:
        return type(leverage) in (int, float) and leverage == expected
    config, = ex._api.fapiPrivateGetSymbolConfig({"symbol": symbol})
    return (config["symbol"] == symbol and config["marginType"] == "ISOLATED"
            and number(str(config["leverage"])) == number(str(expected)))


def _fee_matches(stored, exact, replay):
    # FT 的手续费列为 Float。只接受精确逐笔和的一次浮点转换，
    # 或同序重放原生逐笔浮点加法的结果。入账始终用逐笔原值。
    return (type(stored) in (int, float) and isfinite(stored)
            and stored in (float(exact), replay))


def _recalculated_fee(exchange, trade, order, fills):
    # FT 2026.11 以逐笔费率算术均值重算入场缓存。只校验缓存，入账仍用原始逐笔和。
    if (trade.fee_open_currency != "USDT" or not fills or order.safe_fee_base
            or any(f["fee"].get("rate") is not None for f in fills)):
        return False
    rates = [exchange.calculate_fee_rate(f["fee"], f["symbol"], f["cost"], f["amount"])
             for f in fills]
    if any(rate is None or not isfinite(rate) for rate in rates):
        return False
    rate = sum(rates) / len(rates)
    stake = float(FtPrecise(order.safe_filled) * FtPrecise(order.safe_price)) / trade.leverage
    return (rate < .02 and trade.fee_open == rate and trade.max_stake_amount == stake
            and trade.fee_open_cost == rate * stake)


class _Blocked(Exception):
    pass


class ReservedOrders:
    """置于原生 Binance 之前。只减仓原路通过，不修改任何 CCXT 全局参数。"""

    def fetch_order(self, order_id, pair, params=None, *, count=None):
        report = super().fetch_order(order_id, pair, params, **({} if count is None else {"count": count}))
        # FT 跟查普通单后不再返回条件单原文。保留本次读回，先核对归属再跟查。
        trace = _trigger.get()
        if trace is not None and params and params.get("stop") is True and report["status"] == "closed":
            saved = Order.order_by_id(order_id, pair)
            actual = execution_id(saved, report)
            prior = saved.trade.get_custom_data(key="ms-stop:" + order_id)
            if prior not in (None, actual):
                raise ValueError
            trace["condition"] = report
        return report

    def fetch_stoploss_order(self, order_id, pair, params=None):
        trace = {}
        token = _trigger.set(trace)
        try:
            result = super().fetch_stoploss_order(order_id, pair, params)
            if result.get("status") == "closed" or result.get("status_stop") == "triggered":
                check_execution(trace["condition"], result)
            elif number(str(result["filled"])):
                raise ValueError
            return result
        except (InvalidOrderException, AttributeError, KeyError, TypeError, ValueError, ArithmeticError):
            # FT 启动时可能把较旧的 InvalidOrderException 当撤销，无法查证须保留原单。
            raise ExchangeError("止损执行单未核准") from None
        finally:
            _trigger.reset(token)

    @staticmethod
    def _unplaced(reason):
        bot, _, intent, _, _ = _attempt.get()
        try:
            PairLocks.lock_pair(intent.pair, datetime.now(UTC), reason="Entry not placed", side=intent.side)
            bot._risk_guard.record_unplaced(intent.request_id, reason, int(bot._risk_clock()))
        except Exception as exc:
            # 原占位和留存异常保持不变。拒绝本次入场，继续管理既有持仓。
            raise _Blocked from exc

    def _failure(self, exc, path, tif=None):
        # 当前 FT 两条同步路径在 _lev_prep 成功返回后才交给 CCXT。
        if _preparing.get():
            return "not_sent"
        if not isinstance(exc, ExchangeError):
            return None
        cause = exc.__cause__
        try:
            source, raw = str(cause).split(" ", 1)
            reply = loads(raw)
            retries, _ = self._api.handle_option_integer_and_params({}, path, "maxRetriesOnFailure", 0)
        except (AttributeError, TypeError, ValueError):
            return None
        if (source != self._api.id or retries != 0 or type(reply) is not dict
                or set(reply) != {"code", "msg"} or type(reply["code"]) is not int
                or not isinstance(reply["msg"], str)):
            return None
        codes = {-1021: InvalidNonce, -2019: InsufficientFunds}
        if path == "algoOrder":
            codes[-2021] = OrderImmediatelyFillable
        else:
            # 同属 InvalidOrder 的重复客户号或一般拒单不足以认定未生成委托。
            codes.update(dict.fromkeys(ENTRY_PARAMETER_REJECTIONS, BadRequest))
            codes.update({-2018: InsufficientFunds, -4164: InvalidOrder, -5021: OrderNotFillable})
            if tif == "PO":
                codes[-5022] = OrderNotFillable
        if type(cause) is codes.get(reply["code"]):
            return reply["code"]
        return None

    def create_order(self, **kw):
        if kw.get("reduceOnly") is True:
            return super().create_order(**kw)
        if _attempt.get() is None:
            raise _Blocked
        bot, check, intent, checkpoint, tif = _attempt.get()
        guard = bot._risk_guard
        qty = None
        try:
            pair, rate = kw["pair"], kw["rate"]
            if (check.intent is not intent or not bot._entry_ready(self, tif)
                    or kw["time_in_force"] != tif
                    or kw["side"] != ("sell" if intent.side == "short" else "buy")
                    or kw["ordertype"] != "limit" or self.get_contract_size(pair) != 1
                    or self.price_to_precision(pair, rate) != rate):
                raise _Blocked
            qty = check.reserve(
                guard, pair=pair, side=intent.side, amount=kw["amount"], rate=rate,
                leverage=kw["leverage"], order_type=kw["ordertype"], now=int(bot._risk_clock()),
                initial=kw["initial_order"], reduce_only=kw["reduceOnly"],
                precision=self.amount_to_contract_precision,
            )
            if not qty:
                raise _Blocked
            guard.record_entry_basis(intent.request_id, bot._terms(tif), kw["amount"],
                                     kw["leverage"], int(bot._risk_clock()))
            if checkpoint(guard.store) != guard.store.tip or not bot._entry_ready(self, tif):
                raise _Blocked
        except Exception as exc:
            if qty:
                self._unplaced("not_sent")
            raise _Blocked from exc
        token = _preparing.set(True)
        try:
            return super().create_order(**kw)
        except Exception as exc:
            reason = self._failure(exc, "order", tif)
            if reason is not None:
                self._unplaced(reason)
                raise _Blocked from exc
            raise
        finally:
            _preparing.reset(token)

    def _get_stop_params(self, side, ordertype, stop_price):
        params = super()._get_stop_params(side, ordertype, stop_price)
        cid = _protecting.get()
        if cid is not None:
            if "clientAlgoId" in params or ordertype != "stop_market" or params.get("maxRetriesOnFailure"):
                raise _Blocked
            params["clientAlgoId"] = cid
        return params

    def _get_params(self, side, ordertype, leverage, reduceOnly, time_in_force="GTC"):
        params = super()._get_params(side, ordertype, leverage, reduceOnly, time_in_force)
        if not reduceOnly:
            if _attempt.get() is None:
                raise _Blocked
            if {"clientOrderId", "newClientOrderId"} & params.keys() or params.get("maxRetriesOnFailure"):
                raise _Blocked
            params["newClientOrderId"] = _attempt.get()[2].request_id
        return params

    def _lev_prep(self, pair, leverage, side, accept_fail=False):
        result = super()._lev_prep(pair, leverage, side, accept_fail=accept_fail)
        if not accept_fail and _attempt.get() is not None:
            bot, _, intent, _, tif = _attempt.get()
            if (not bot._entry_ready(self, tif)
                    or not any(entry.request_id == intent.request_id and entry.order_id is None
                               and entry.rules == intent.rule and not entry.receipt_complete
                               for entry in bot._risk_guard.active_entries(int(bot._risk_clock())))):
                raise _Blocked
        if _preparing.get():
            _preparing.set(False)
        return result


class GuardExits(FreqtradeBot):
    """替代 Worker 唯一的 Bot 构造类型。无额外进程或 RPC 服务。"""

    _risk_guard = None
    _pending_reduction = None

    def bind_guard(self, worker, guard, clock=time):
        if (not isinstance(self, FreqtradeBot) or worker.freqtrade is not self
                or self.rpc._rpc._freqtrade is not self or self._risk_guard is not None
                or not isinstance(guard, Guard)):
            raise RuntimeError("交易进程或风控绑定不一致")
        self._risk_worker = worker
        self._risk_clock = clock
        self._risk_guard = guard

    def _allow_increase(self):
        try:
            return (self._risk_worker.freqtrade is self and self.rpc._rpc._freqtrade is self
                    and self._risk_guard.status(int(self._risk_clock())) == "ready")
        except Exception:
            return False

    _entry_binding = None

    def bind_entries(self, prepare, checkpoint, tif):
        """候选的同次四个回调必须委派给 prepare 返回的 EntryChecks。"""
        if (self._entry_binding is not None or not isinstance(self.exchange, ReservedOrders)
                or not callable(prepare) or not callable(checkpoint) or tif not in ("PO", "GTC")):
            raise RuntimeError("缺少唯一原生入场检查")
        self._entry_binding = (prepare, checkpoint, tif)

    def _entry_ready(self, exchange, tif):
        return (self._allow_increase() and self.exchange is exchange and self.state == State.RUNNING
                and self.trading_mode == exchange.trading_mode == TradingMode.FUTURES
                and self.margin_mode == exchange.margin_mode == MarginMode.ISOLATED
                and self.strategy.position_adjustment_enable is False
                and self.strategy.order_types.get("stoploss_on_exchange") is True
                and self.strategy.order_types.get("entry") == "limit"
                and self.strategy.order_time_in_force.get("entry") == tif)

    def execute_entry(self, pair, stake_amount, price=None, *, is_short=False, enter_tag=None, **kw):
        if (not self._entry_binding or _attempt.get() is not None or kw.get("trade") is not None
                or kw.get("mode", "initial") != "initial" or type(is_short) is not bool):
            return False
        prepare, checkpoint, tif = self._entry_binding
        ex = self.exchange
        try:
            if not self._entry_ready(ex, tif):
                return False
            side = "short" if is_short else "long"
            now = int(self._risk_clock())
            if (PairLocks.is_pair_locked(pair, side=side)
                    or any(x.rules.symbol == pair.split("/")[0]+"USDT"
                           for x in self._risk_guard.active_entries(now))):
                return False
            check = prepare(pair, side, enter_tag)
            if (type(check) is not EntryChecks or check.closed or check.record
                    or check.intent.pair != pair or check.intent.side != side
                    or not fullmatch(r"ms[0-9a-f]{32}", check.intent.request_id)):
                return False
        except Exception:
            return False
        token = _attempt.set((self, check, check.intent, checkpoint, tif))
        try:
            return super().execute_entry(pair, stake_amount, price=price, is_short=is_short,
                                         enter_tag=check.intent.request_id, **kw)
        except _Blocked:
            return False
        finally:
            _attempt.reset(token)

    def replace_order(self, order, order_obj, trade):
        if order_obj.ft_order_side != trade.entry_side or self._allow_increase():
            return super().replace_order(order, order_obj, trade)

    def _terms(self, tif):
        return dict(strategy=type(self.strategy).__name__, timeframe=self.config["timeframe"],
                    stoploss=self.strategy.stoploss, tif=tif, exchange=self.exchange.id)

    def cancel_stoploss_on_exchange(self, trade, allow_nonblocking=False):
        if _late_sync.get() is trade:
            return trade
        return super().cancel_stoploss_on_exchange(trade, allow_nonblocking=allow_nonblocking)

    def _update_trade_after_fill(self, trade, order, send_msg):
        # 原生启动可能在整户读回之前同步已平 Trade 的原入场。保留旧保护至独立核验。
        if trade.is_open is False and order.ft_order_side == trade.entry_side and trade.open_sl_orders:
            token = _late_sync.set(trade)
            try:
                return super()._update_trade_after_fill(trade, order, send_msg)
            finally:
                _late_sync.reset(token)
        return super()._update_trade_after_fill(trade, order, send_msg)

    def update_trade_state(self, trade, order_id, action_order=None, *, stoploss_order=False, send_msg=True):
        if stoploss_order and order_id:
            action_order = action_order or self.exchange.fetch_stoploss_order(order_id, trade.pair)
            if action_order.get("status_stop") == "triggered":
                # 在原生订单结转前保留首次执行号。重启后仍按同一号码核对。
                actual = self.exchange.get_order_id_conditional(action_order)
                if action_order.get("id_stop") != actual or order_id != action_order.get("id"):
                    raise ExchangeError("止损执行号未绑定")
                key = "ms-stop:" + order_id
                if trade.get_custom_data(key=key) is None:
                    trade.set_custom_data(key=key, value=actual)
                if trade.get_custom_data(key=key) != actual:
                    raise ExchangeError("止损执行号不一致")
            elif action_order.get("status") == "closed" or action_order.get("filled"):
                raise ExchangeError("止损成交未绑定")
        return super().update_trade_state(trade, order_id, action_order,
                                          stoploss_order=stoploss_order, send_msg=send_msg)

    def _confirm_closed(self, pair, entry, basis, row, view):
        """明示零仓且曾成交。只读核对本机交易及原单和只减退出，未取得的首笔证据仍留空。"""
        ex = self.exchange
        if (not entry.order_id or row.local_match is not True or view.local_match is not True
                or any(o.ft_pair == pair for o in Order.get_open_orders())):
            return
        saved = Order.order_by_id(entry.order_id, pair)
        if not saved or saved.ft_order_tag != entry.request_id:
            return
        t = saved.trade
        if (not t or t.is_open is not False or t.pair != pair or t.exchange != ex.id
                or t.enter_tag != entry.request_id or t.trade_direction != entry.side
                or t.strategy != basis["terms"]["strategy"] or t.exchange != basis["terms"]["exchange"]
                or t.leverage != basis["leverage"]
                or t.fee_open_currency not in (None, "USDT") or t.fee_close_currency not in (None, "USDT")):
            return
        seen = {}

        def read(order, reducing):
            if order.ft_order_side == "stoploss":
                detail = ex.fetch_stoploss_order(order.order_id, pair)
                oid = ex.get_order_id_conditional(detail)
                if not reducing or oid != t.get_custom_data(key="ms-stop:" + order.order_id):
                    raise ValueError
            else:
                detail = ex.fetch_order(order.order_id, pair)
                oid = order.order_id
            fills = ex.get_trades_for_order(oid, pair, order.order_date_utc)
            size, fee = closed_fills(order, detail, fills, symbol=row.symbol,
                                     side=t.exit_side if reducing else t.entry_side,
                                     reducing=reducing, start=basis["at"], at=view.at, seen=seen)
            replay = 0.0
            for fill in fills:
                replay += float(fill["fee"]["cost"])
            return detail, size, fee, replay, fills

        original, qty, fee, open_float, entry_fills = read(saved, False)
        tif = {"GTC": "GTC", "PO": "GTX"}[basis["terms"]["tif"]]
        if (qty != number(entry.filled)
                or (t.fee_open_currency is not None or t.fee_open_cost is not None)
                and not _fee_matches(t.fee_open_cost, fee, open_float)
                and not _recalculated_fee(ex, t, saved, entry_fills)
                or original["info"]["timeInForce"] != tif):
            return
        amounts = {saved.order_id: decimal_text(fee)}
        exits = []
        charges, close_float = 0, 0.0
        for o in t.orders:
            if o.id == saved.id:
                continue
            if o.ft_is_open is not False or o.ft_order_side not in ("stoploss", t.exit_side):
                return
            if not number(str(o.filled)) and o.status in ("canceled", "expired", "rejected"):
                continue
            _, _, cost, floating, _ = read(o, True)
            if o.order_id in amounts:
                return
            exits.append((cost, floating))
            amounts[o.order_id] = decimal_text(cost)
            close_float += floating
            charges += cost
        # 原单可能在撤余量期间迟到成交。任何时点只减量不能超过此前已成交量。
        balance = 0
        for _, delta in sorted(seen.values(), key=lambda item: (item[0], -item[1])):
            balance += delta
            if balance < 0:
                return
        if balance or not exits:
            return
        # FT 每侧缓存首个成功提取费用的订单，补查顺序未必等于成交顺序。
        # 无缓存时仍需交易所全部明细，已有金额须与某一笔原单或合计相符。
        if ((t.fee_close_currency is not None or t.fee_close_cost is not None)
                and not any(_fee_matches(t.fee_close_cost, cost, replay)
                            for cost, replay in [*exits, (charges, close_float)])):
            return
        verified = dict(orders=amounts, entry=decimal_text(fee), exit=decimal_text(charges), asset="USDT")
        key = "ms-verified-fees"
        if t.get_custom_data(key=key) is None:
            t.set_custom_data(key=key, value=verified)
            Trade.commit()
        if t.get_custom_data(key=key) != verified:
            return
        receipt = Receipt(entry.request_id, entry.order_id, row.symbol, entry.quantity, entry.filled,
                          row.position, entry.side, True, decimal_text(fee), None, None,
                          True, True, True, view.exchange_ref, view.at)
        return self._risk_guard.limit_receipt(receipt, original, int(self._risk_clock())) == "verified"

    def _entry_balance(self, t, saved, current, report, symbol, start, at, *, working=None):
        """同一原单逐笔入场减去已核实的退出，另返入场手续费。"""
        ex, pair = self.exchange, t.pair
        if working is not None and (working.ft_order_side != "stoploss" or not working.ft_is_open
                                    or working.filled != 0 or working.trade is not t):
            raise ValueError
        seen = {}
        def read(o, detail, actual, closing):
            fills = ex.get_trades_for_order(actual, pair, o.order_date_utc)
            return closed_fills(o, detail, fills, symbol=symbol, side=t.exit_side if closing else t.entry_side,
                                reducing=closing, start=start, at=at, seen=seen,
                                allow_open_entry=not closing)

        _, fee = read(current, report, saved.order_id, False)
        for order in t.orders:
            if order.id == saved.id or order is working:
                continue
            if order.ft_is_open or order.ft_order_side not in ("stoploss", t.exit_side):
                raise ValueError
            if order.filled == 0 and order.status in ("canceled", "expired", "rejected"):
                continue
            if order.ft_order_side == "stoploss":
                detail = ex.fetch_stoploss_order(order.order_id, pair)
                actual = ex.get_order_id_conditional(detail)
                if actual != t.get_custom_data(key="ms-stop:" + order.order_id):
                    raise ValueError
            else:
                actual = order.order_id
                detail = ex.fetch_order(actual, pair)
            read(order, detail, actual, True)
        balance = 0
        for _, delta in sorted(seen.values(), key=lambda item: (item[0], -item[1])):
            balance += delta
            if balance < 0:
                raise ValueError
        return balance, fee

    def _resume_closed(self, pair, row, view, action, *, existing=None):
        """逐笔核对已执行的退出。未平持仓仅补原单回报，不重建 Trade。"""
        guard, ex = self._risk_guard, self.exchange
        now = int(self._risk_clock())
        if (not self._entry_binding or row.known is not True or ex._config["dry_run"] is not False
                or ex.get_contract_size(pair) != 1 or ex.trading_mode != TradingMode.FUTURES):
            return
        entries = [e for e in guard.active_entries(now) if e.rules.symbol == row.symbol]
        if len(entries) != 1 or entries[0].receipt_complete or entries[0].side != row.side:
            return
        entry, = entries
        cid = entry.request_id
        basis = guard.entry_basis(cid)
        orders = list(Trade.session.scalars(select(Order).where(Order.ft_order_tag == cid)))
        if not basis or len(orders) != 1:
            return
        saved, = orders
        t, oid = saved.trade, saved.order_id
        opened = existing is not None
        if (not t or t.is_open is not opened or t.pair != pair or t.exchange != ex.id
                or t.exchange != basis["terms"]["exchange"] or t.strategy != basis["terms"]["strategy"]
                or t.leverage != basis["leverage"] or t.trade_direction != row.side or t.enter_tag != cid
                or saved.ft_pair != pair or saved.ft_order_side != t.entry_side or not oid
                or entry.order_id not in (None, oid) or saved.side != t.entry_side
                or number(str(saved.amount)) != number(entry.quantity)
                or list(Trade.session.scalars(select(Trade.id).where(Trade.enter_tag == cid))) != [t.id]):
            return
        qty, remaining, protected = row.quantities()
        growth = opened and remaining > 0 and saved.ft_is_open and 0 < number(str(t.amount)) < qty
        if opened and (existing is not t or not qty or action != "restore_protection"
                       or not growth and (row.local_match is not True or number(str(t.amount)) != qty)
                       or basis["terms"] != self._terms(self._entry_binding[2])):
            return
        if (not qty and not remaining and not saved.ft_is_open and entry.order_id
                and number(entry.filled) == number(str(saved.filled)) > 0):
            return
        report = ex.fetch_order(oid, pair)
        raw = report["info"]
        cumulative = number(raw["executedQty"])
        terminal = report["status"] != "open"
        ack = Receipt(cid, oid, row.symbol, entry.quantity, raw["executedQty"], row.position, row.side,
                      True, None, None, None, terminal, False, False, view.exchange_ref, view.at)
        if (not entry.consistent_limit_report(report, ack) or not basis["at"]*1000 <= raw["time"]
                <= raw["updateTime"] < (view.at+1)*1000 or raw["time"] != report["timestamp"]
                or raw["timeInForce"] != {"GTC": "GTC", "PO": "GTX"}[basis["terms"]["tif"]]
                or cumulative < max(number(entry.filled), number(str(saved.filled)))
                or not saved.ft_is_open and (not terminal or cumulative != number(str(saved.filled)))):
            return
        working = None
        # 首次退出已关闭 Trade 时，撤入场期间的新成交仍可能由原止损覆盖。
        # 沿用在途增长的逐号核验，保留止损直至 FT 接管核实后的剩余量。
        if protected and (growth or not opened and qty):
            working, = t.open_sl_orders
            link, detail = self._stop_detail(working, row, pair)
            if number(link.quantity) != protected or not _matches(detail, row, link, pair):
                return
        # 整户缺证据不能结清空仓。非零残仓按本合约逐笔核对并复读持仓。
        if (not qty and view.complete is not True or row.other_orders or row.protection_known is not True
                or bool(remaining) == terminal or remaining and cumulative+remaining != number(entry.quantity)
                or not working and (protected or t.open_sl_orders)
                or any(o.ft_pair == pair and o.id != saved.id and o is not working for o in Order.get_open_orders())):
            return
        current = saved if opened else Order.parse_from_ccxt_object(report, pair, t.entry_side)
        balance, fee = self._entry_balance(t, saved, current, report, row.symbol,
                                           basis["at"], view.at, working=working)
        if balance != qty or cumulative <= balance:
            return
        positions = ex.fetch_positions(pair, params={"symbol": row.symbol, "maxRetriesOnFailure": 0}, count=0)
        if qty:
            pos, = positions
            detail = pos["info"]
            average = number(detail["entryPrice"])
            if (pos["symbol"] != pair or detail["symbol"] != row.symbol or pos["side"] != row.side
                    or detail["positionSide"] != "BOTH" or pos["marginMode"] != "isolated" or pos["hedged"] is not False
                    or pos["contractSize"] != 1 or not _same_leverage(ex, pos, row.symbol, t.leverage)
                    or number(detail["positionAmt"]) != (-qty if t.is_short else qty)
                    or number(str(pos["contracts"])) != qty or number(str(pos["entryPrice"])) != average or average <= 0
                    or detail["updateTime"] != pos["timestamp"]
                    or not raw["time"] <= pos["timestamp"] < (view.at+1)*1000):
                return
        elif positions != []:
            return
        if guard.limit_receipt(ack, report, int(self._risk_clock())) != "pending":
            return
        if opened and not growth:
            return t
        try:
            if not opened:
                saved.update_from_ccxt_object(report)
            # 原单未终结时保留 FT 的逐笔补费入口。已有费用仍由结清核对，不覆盖。
            if terminal and t.fee_open_cost is None and t.fee_open_currency is None:
                t.fee_open_cost, t.fee_open_currency = float(fee), "USDT"
            if qty:
                if not opened:
                    t.is_open = True
                    t.close_date = t.close_rate = t.close_rate_requested = None
                    t.exit_reason = t.exit_order_status = None
                t.amount, t.open_rate = float(qty), float(average)
                t.stake_amount = float(qty * average) / t.leverage
                t.recalc_open_trade_value()
            Trade.commit()
        except Exception:
            Trade.rollback()
            raise
        return t if qty else None

    def _recover_initial(self, pair, row, view, existing=None):
        """按持久客户号接管首单，终态剩余量不计入在途。调用方已持有退出锁。"""
        g, ex = self._risk_guard, self.exchange
        now = int(self._risk_clock())
        qty, remaining, protected = row.quantities()
        terminal = not remaining
        if (protected or row.other_orders or not qty and not terminal
                or ex._config["dry_run"] is not False or ex.trading_mode != TradingMode.FUTURES
                or row.known is not True or row.protection_known is not True
                or g.pending_stop(row.symbol) or ex.get_contract_size(pair) != 1):
            return
        entries = [e for e in g.active_entries(now) if e.rules.symbol == row.symbol]
        if len(entries) != 1:
            return
        entry, = entries
        cid = entry.request_id
        basis = g.entry_basis(cid)
        if not basis or basis["terms"]["exchange"] != ex.id or entry.side != row.side or entry.receipt_complete:
            return
        # 撤销在途原单与接管已有仓量按合约核对，空仓核销仍要求整户读全。
        if not qty and view.complete is not True and (terminal or number(entry.filled)):
            return
        if not qty and number(entry.filled):
            return self._confirm_closed(pair, entry, basis, row, view)
        # 零成交撤销和终态核销只认原单。接管 Trade 仍核对当前策略与原始条款。
        tif = basis["terms"]["tif"]
        if qty and (not self._entry_binding or tif != self._entry_binding[2]
                    or basis["terms"] != self._terms(tif) or self.strategy.order_time_in_force["entry"] != tif):
            return
        if qty > number(entry.quantity) or not terminal and qty + remaining != number(entry.quantity):
            return
        found = ex.fetch_order("", pair, {"origClientOrderId": cid})
        oid = found["id"]
        if not oid or entry.order_id not in (None, oid):
            return
        if existing is not None:
            # 原生 FT 在部分成交期间保留 amount=0。已有绑定只能复用，不能再建账。
            saved = self._original(existing)
            if (not qty or saved.order_id != oid or saved.ft_order_tag != cid
                    or saved.ft_order_side != existing.entry_side or existing.enter_tag != cid
                    or existing.trade_direction != entry.side or existing.strategy != basis["terms"]["strategy"]
                    or existing.exchange != ex.id or existing.leverage != basis["leverage"]
                    or saved.ft_pair != pair or number(str(saved.amount)) != number(entry.quantity)
                    or not terminal and not saved.ft_is_open
                    or number(str(saved.filled)) > qty
                    or number(str(existing.amount)) not in (0, qty, number(entry.filled))
                    or list(Trade.session.scalars(select(Order.id).where(Order.ft_order_tag == cid))) != [saved.id]
                    or list(Trade.session.scalars(select(Trade.id).where(Trade.enter_tag == cid))) != [existing.id]
                    or any(o.ft_pair == pair and o.id != saved.id for o in Order.get_open_orders())):
                return
        elif (Order.order_by_id(oid, pair) is not None
                or Trade.session.scalar(select(Order.id).where(Order.ft_order_tag == cid)) is not None
                or Trade.session.scalar(select(Trade.id).where(Trade.enter_tag == cid)) is not None
                or any(o.ft_pair == pair for o in Order.get_open_orders())):
            return
        candidates = ex._api.fetch_open_orders(pair)
        if (type(candidates) is not list or len(candidates) != int(not terminal)
                or ex._api.fetch_open_orders(pair, params={"stop": True}) != []):
            return
        positions = ex.fetch_positions(pair, params={"symbol": row.symbol, "maxRetriesOnFailure": 0}, count=0)
        final = ex.fetch_order(oid, pair)
        if not basis["at"] <= final["timestamp"] // 1000 <= view.at <= now:
            return
        ack = Receipt(cid, oid, row.symbol, entry.quantity, row.position, row.position, row.side,
                      True, None, None, None, terminal, not qty, not qty, view.exchange_ref, view.at)
        for order in (found, *candidates, final):
            info = order["info"]
            if (not entry.consistent_limit_report(order, ack)
                    or info["time"] != order["timestamp"] or info["timeInForce"] != {"GTC": "GTC", "PO": "GTX"}[tif]
                    or info["status"] != final["info"]["status"]
                    or (info["status"] == "FILLED") != (qty == number(entry.quantity))
                    or order["timestamp"] != final["timestamp"]
                    or not info["time"] <= info["updateTime"] < (view.at + 1)*1000
                    or number(info["cumQuote"]) != number(info["avgPrice"]) * qty):
                return
        if not qty:
            if (positions != [] or row.local_match is not True or view.local_match is not True
                    or any(number(o["info"]["avgPrice"]) for o in (found, final))):
                return
            snapshot = Snapshot(view.at, view.exchange_ref, True, ex._api.fetch_margin_mode(pair),
                                ex._api.fetch_position_mode(pair), (), (), ())
            # inspect 和 limit_receipt 按登记时限检查时效，此处只核对模式。
            if check_protection(row, snapshot, now=view.at, max_age=0)[1] != "absent":
                return
            # 先按 FT 原生方式锁住当前信号柱。原号结清以后也不能重放本次信号。
            PairLocks.lock_pair(pair, datetime.now(UTC), reason="Entry closed empty", side=row.side)
            return g.limit_receipt(ack, final, int(self._risk_clock())) == "verified"
        pos, = positions
        raw = pos["info"]
        signed = -qty if row.side == "short" else qty
        average = number(str(pos["entryPrice"]))
        if (raw["updateTime"] != pos["timestamp"] or pos["symbol"] != pair or raw["symbol"] != row.symbol or pos["side"] != row.side
                or pos["marginMode"] != "isolated" or pos["hedged"] is not False
                or raw["positionSide"] != "BOTH" or number(raw["positionAmt"]) != signed
                or pos["contractSize"] != 1 or number(str(pos["contracts"])) != qty
                or not _same_leverage(ex, pos, row.symbol, basis["leverage"]) or average <= 0
                or number(raw["entryPrice"]) != average):
            return
        if (not final["timestamp"] <= pos["timestamp"] < (view.at + 1)*1000
                or any(number(o["info"]["avgPrice"]) != average or number(str(o["average"])) != average
                       for o in (found, *candidates, final))
                or g.limit_receipt(ack, final, int(self._risk_clock())) != "pending"):
            return
        if existing is not None:
            if number(str(saved.filled)) != qty or saved.ft_is_open is terminal:
                self.update_trade_state(existing, oid, final, send_msg=False)
            if (not terminal and number(str(existing.amount)) < qty
                    and saved.ft_is_open and number(str(saved.filled)) == qty):
                # 与缺失订单重建路径相同，只同步交易所与原单共同确认的首笔已成交部分。
                existing.amount = float(qty)
                existing.stake_amount = float(qty * average) / basis["leverage"]
                existing.open_rate = float(average)
                existing.recalc_open_trade_value()
                try:
                    Trade.commit()
                except Exception:
                    Trade.rollback()
                    raise
            return
        # 原生初始费率仅作 FT 估算，不能作为实际费用收据。
        fee = ex.get_fee(symbol=pair, taker_or_maker="maker")
        item = Order.parse_from_ccxt_object(final, pair, final["side"], basis["amount"], final["price"])
        item.ft_order_tag = cid
        terms = basis["terms"]
        trade = Trade(
            pair=pair, base_currency=ex.get_pair_base_currency(pair), stake_currency="USDT",
            stake_amount=float(qty * average) / basis["leverage"], amount=float(qty),
            amount_requested=basis["amount"], fee_open=fee, fee_close=fee, is_open=True,
            open_rate=float(average), open_rate_requested=final["price"],
            open_date=datetime.fromtimestamp(final["timestamp"]/1000, UTC),
            exchange=ex.id, strategy=terms["strategy"], enter_tag=cid,
            timeframe=timeframe_to_minutes(terms["timeframe"]), leverage=basis["leverage"],
            is_short=entry.side == "short", trading_mode=self.trading_mode,
            amount_precision=ex.get_precision_amount(pair), price_precision=ex.get_precision_price(pair),
            precision_mode=ex.precisionMode, precision_mode_price=ex.precision_mode_price,
            contract_size=1,
        )
        trade.adjust_stop_loss(trade.open_rate, terms["stoploss"], initial=True)
        trade.orders.append(item)
        trade.recalc_open_trade_value()
        try:
            Trade.session.add(trade)
            Trade.commit()
        except Exception:
            Trade.rollback()
            raise

    def guard_readback(self, view, normal_interval):
        """在原生主循环中调用，调用者不持有 _exit_lock。返回计划和逐项尝试结果。"""
        with self._exit_lock:
            plan = self._risk_guard.inspect(view, int(self._risk_clock()), normal_interval)
            attempts = []
            # 零仓没有恢复止损任务。本地不同步时仅按原号核对所有成交，等待下次独立采样结清。
            empty = ()
            if view.running is True and "未确认" not in plan.pending:
                empty = tuple((r.symbol, "confirm_empty" if r.local_match is True else "sync_terminal") for r in view.exposures
                              if r.symbol in plan.pending and r.manageable is True and r.known is True
                              and r.protection_known is True and not any(r.quantities()) and not r.other_orders)
            owner = (view.running is True and self.state in (State.RUNNING, State.PAUSED)
                     and self.trading_mode == TradingMode.FUTURES
                     and self.margin_mode == MarginMode.ISOLATED
                     and self._risk_worker.freqtrade is self and self.rpc._rpc._freqtrade is self)
            for pair, action in plan.tasks + empty:
                status = "pending"
                try:
                    if owner:
                        row, = (x for x in view.exposures if x.symbol == pair)
                        name = pair[:-4] + "/USDT:USDT"
                        if action == "clear_residual_orders":
                            if self._clear_residual(name, row):
                                status = "requested"
                            attempts.append((pair, action, status))
                            continue
                        if action == "cancel_increasing":
                            sent = self._cancel_increasing(name, row)
                            attempts.append((pair, action, "requested" if sent else "pending"))
                            continue
                        resumed = None
                        matches = [x for x in Trade.get_open_trades() if x.pair == name]
                        if not matches:
                            # 本地恢复可能因入场登记不连续或原单查不到而失败。只减退出独立复读仓位。
                            try:
                                resumed = self._resume_closed(name, row, view, action)
                                if not resumed and action != "sync_terminal" and self._recover_initial(name, row, view):
                                    status = "verified"
                                matches = [x for x in Trade.get_open_trades() if x.pair == name]
                            except Exception as exc:
                                if action != "reduce_only_exit":
                                    raise
                                status = type(exc).__name__
                        if action == "sync_terminal" or len(matches) != 1:
                            if action == "reduce_only_exit" and self._reduce_unlinked(name, row):
                                status = "requested"
                            attempts.append((pair, action, status))
                            continue
                        trade = matches[0]
                        if (action == "restore_protection" and self._entry_binding and not resumed
                                and number(row.increasing) and number(str(trade.amount)) < number(row.position)
                                and any(o.ft_order_side in ("stoploss", trade.exit_side) and o.filled for o in trade.orders)):
                            resumed = self._resume_closed(name, row, view, action, existing=trade)
                            if resumed is not trade:
                                attempts.append((pair, action, status))
                                continue
                        if resumed is trade:
                            # 仅此处使用按原号和成交逐笔核对的当前数量，不替代独立全平读回。
                            row = replace(row, local_match=True)
                        if (action == "restore_protection" and row.side == trade.trade_direction
                                and (self._risk_guard.pending_stop(pair) or number(row.protective))):
                            if not self._retire_stop(trade, row, view):
                                attempts.append((pair, action, status))
                                continue
                            row = replace(row, protective="0")
                        if (action == "restore_protection" and self._entry_binding and not trade.open_sl_orders
                                and any(e.rules.symbol == pair and e.request_id == trade.enter_tag
                                        and (not e.order_id or not trade.amount or number(e.filled) < number(row.position))
                                        for e in self._risk_guard.active_entries(int(self._risk_clock())))):
                            if any(o.ft_order_side in ("stoploss", trade.exit_side) and o.filled for o in trade.orders):
                                if self._resume_closed(name, row, view, action, existing=trade) is not trade:
                                    attempts.append((pair, action, status))
                                    continue
                            else:
                                self._recover_initial(name, row, view, trade)
                        if (row.side == ("short" if trade.is_short else "long")
                                and self._dispatch_exit(trade, row, action)):
                            status = "requested"
                except Exception as exc:
                    status = type(exc).__name__
                attempts.append((pair, action, status))
            # 原生循环只跟查未平 Trade。撤单后详情可能滞后，此时列表不再有该单，
            # 甚至整批读回都不完整。先处理其余减险，再逐号补查，不据此报告全平。
            if owner and plan.pending and isinstance(self.exchange, ReservedOrders):
                clearing = {p for p, a in plan.tasks if a == "clear_residual_orders"}
                for saved in Order.get_open_orders():
                    try:
                        if saved.trade.is_open is not False:
                            continue
                        symbol = saved.ft_pair.split("/")[0] + "USDT"
                        if saved.ft_order_side == "stoploss" and symbol not in clearing:
                            self._sync_stop(saved, SimpleNamespace(symbol=symbol, side=saved.trade.trade_direction))
                        elif saved.ft_order_side == saved.trade.exit_side:
                            status = self._sync_limit_exit(saved, symbol, symbol in clearing)
                            attempts.append((symbol, "sync_limit_exit", status))
                    except Exception:
                        Trade.rollback()
            # 丢回报时本机没有可轮询的 Order，整户投影也可能缺行。先完成其余减险。
            if owner and isinstance(self.exchange, ReservedOrders):
                for key, pending in self._risk_guard.stops_to_check(view.at):
                    try:
                        self._find_stop(key, pending)
                    except Exception:
                        Trade.rollback()
                        attempts.append((key, "lookup_stop", "pending"))
            return plan, tuple(attempts)

    def _find_stop(self, symbol, pending):
        pair, cid = symbol[:-4] + "/USDT:USDT", pending["cid"]
        trade = Trade.session.get(Trade, int(pending["owner"]))
        if (not trade or trade.pair != pair or trade.exchange != self.exchange.id
                or trade.trade_direction != pending["side"]
                or Trade.session.scalar(select(Order.id).where(Order.ft_order_tag == cid)) is not None):
            return
        ack = self.exchange._api.fetch_order("", pair, params={"stop": True, "clientAlgoId": cid})
        row = SimpleNamespace(symbol=symbol, side=trade.trade_direction)
        link = Stop(ack["id"], cid, pending["qty"], pending["price"], "MARK_PRICE")
        if Order.order_by_id(link.order_id, pair) is not None:
            return
        if ack["status"] == "closed":
            # 原条件单已触发。先绑定登记，再交还给 FT 按父单号读取实际执行单。
            source = SimpleNamespace(ft_order_side="stoploss", ft_pair=pair, order_id=link.order_id,
                                     ft_order_tag=cid, amount=link.quantity, stop_price=link.trigger,
                                     trade=trade, side=trade.exit_side)
            actual = execution_id(source, ack)
            stop = self._attach_stop(trade, ack, cid, float(link.quantity), float(link.trigger))
            Trade.session.flush()
            _, detail = self._stop_detail(stop, row, pair)
            if detail.get("id_stop") != actual or detail.get("status_stop") != "triggered":
                raise ValueError
            self.update_trade_state(trade, link.order_id, detail, stoploss_order=True, send_msg=False)
            Trade.commit()
            return
        if not (_matches(ack, row, link, pair) or _matches(ack, row, link, pair, terminal=True)):
            return
        # 只找回原号，不以查询结果替代下一次独立的持仓和覆盖核准。
        self._attach_stop(trade, ack, cid, float(link.quantity), float(link.trigger))
        Trade.commit()

    @staticmethod
    def _original(trade):
        # 只允许已退出、未产生执行的历史保护与原始入场并存。
        order, = (o for o in trade.orders if o.ft_order_side != "stoploss" or o.ft_is_open
                  or o.status not in ("canceled", "expired", "rejected") or o.filled != 0)
        return order

    def _stop_detail(self, stop, row, pair):
        trade = stop.trade
        if (stop.ft_pair != pair or trade.pair != pair or trade.exchange != self.exchange.id
                or trade.trade_direction != row.side or stop.ft_order_side != "stoploss"
                or stop.side != trade.exit_side or not stop.order_id or not stop.ft_order_tag):
            raise ValueError
        link = Stop(stop.order_id, stop.ft_order_tag, str(stop.amount), str(stop.stop_price), "MARK_PRICE")
        return link, self.exchange.fetch_stoploss_order(stop.order_id, pair)

    def _retire_stop(self, trade, row, view):
        """按原登记核对旧单。只在独立查实终态后允许本次补足，撤单回执不能代替终态。"""
        g, pair = self._risk_guard, trade.pair
        pending = g.pending_stop(row.symbol)
        qty, _, protected = row.quantities()
        if (row.known is not True or not trade.is_open
                or row.protection_known is not True or row.other_orders or not qty > protected
                or not isinstance(self.exchange, ReservedOrders)):
            return False
        if not self._protection_price(trade, row, qty):
            return False
        if row.local_match is not True or number(str(trade.amount)) != qty:
            # 原生 FT 部分成交期间 Trade.amount 可以滞后，仅接收原始入场的逐单证据。
            entry, = (e for e in g.active_entries(int(self._risk_clock())) if e.rules.symbol == row.symbol)
            saved, = (o for o in trade.orders if o.ft_order_side != "stoploss")
            if (not entry.order_id or saved.order_id != entry.order_id or saved.ft_order_side != trade.entry_side
                    or entry.side != row.side or saved.ft_order_tag != entry.request_id or trade.enter_tag != entry.request_id
                    or number(str(saved.filled)) != qty or qty + number(row.increasing) != number(entry.quantity)
                    or number(str(trade.amount)) not in (0, qty, number(entry.filled))):
                return False
        if "unplaced" in pending:
            if (protected or view.at <= pending["unplaced"]["at"] or trade.open_sl_orders
                    or pending["owner"] != str(trade.id)
                    or any(o.ft_order_tag == pending["cid"] for o in trade.orders)):
                return False
            orders = self.exchange._api.fetch_open_orders(pair, params={"stop": True})
            return g.settle_stop(row, pending["cid"], str(trade.id), orders, int(self._risk_clock()))
        if protected:
            stop, = trade.open_sl_orders
        else:
            if not any(o.ft_order_tag == pending["cid"] for o in trade.orders):
                return False
            stop, = (o for o in trade.orders if o.ft_order_tag == pending["cid"])
        link, detail = self._stop_detail(stop, row, pair)
        if pending and (pending["cid"] != link.client_id or pending["owner"] != str(trade.id)
                        or pending["side"] != row.side or view.at <= pending["at"]
                        or number(pending["qty"]) != number(link.quantity)
                        or number(pending["price"]) != number(link.trigger)):
            return False
        if protected:
            if protected != number(link.quantity) or not _matches(detail, row, link, pair):
                return False
            self.exchange.cancel_stoploss_order(stop.order_id, pair)
            _, detail = self._stop_detail(stop, row, pair)
        execution = None
        if detail.get("status_stop") == "triggered":
            # 条件单成交可能早于首次覆盖核准。旧快照不能用于成交后的补单。
            if protected or stop.ft_is_open or not stop.filled or not pending:
                return False
            execution = trade.get_custom_data(key="ms-stop:" + stop.order_id)
            if not execution or execution != self.exchange.get_order_id_conditional(detail):
                return False
            original, = (o for o in trade.orders if o.ft_order_side == trade.entry_side)
            basis = g.entry_basis(trade.enter_tag)
            balance, _ = self._entry_balance(trade, original, original,
                                             self.exchange.fetch_order(original.order_id, pair),
                                             row.symbol, basis["at"], view.at)
            if balance != qty or number(str(trade.amount)) != qty:
                return False
        elif not _matches(detail, row, link, pair, terminal=True):
            return False
        if stop.ft_is_open:
            self.update_trade_state(trade, stop.order_id, detail, stoploss_order=True, send_msg=False)
            Trade.commit()
        if trade.open_sl_orders or self.exchange._api.fetch_open_orders(pair, params={"stop": True}) != []:
            return False
        return not pending or g.settle_stop(row, link, str(trade.id), detail, int(self._risk_clock()),
                                            execution=execution)

    def _clear_residual(self, pair, row):
        """平仓后按本地仍活跃的条件单查原持仓。撤单后仍等下一次完整读回。"""
        if (any(row.quantities()) or row.protection_known is not True
                or row.known is not True or not row.other_orders):
            return False
        # 入场原单在交易所已撤，本地可能还没同步。只核已平 Trade 的止损，
        # 不把待同步的普通单计作条件单，也不在这里核销它。
        stops = [o for o in Order.get_open_orders() if o.ft_pair == pair and o.ft_order_side == "stoploss"]
        if not stops or len(stops) > row.other_orders:
            return False
        for stop in stops:
            if stop.trade.is_open is not False and (not row.local_match or stop.trade.amount):
                return False
            link, detail = self._stop_detail(stop, row, pair)
            if not _matches(detail, row, link, pair):
                return False
            self.exchange.cancel_stoploss_order(stop.order_id, pair)
            self._sync_stop(stop, row)
        return True

    def _sync_limit_exit(self, order, symbol, clearing):
        """保护先成交后 FT 不再轮询已平交易。只按同一原号核实限价退出，不从缺行推断撤销。"""
        t, pair, oid = order.trade, order.ft_pair, order.order_id
        if (order.order_type != "limit" or t.pair != pair or t.exchange != self.exchange.id
                or pair != symbol[:-4] + "/USDT:USDT" or order.side != t.exit_side):
            return "pending"
        opts = {"maxRetriesOnFailure": 0}
        detail = self.exchange.fetch_order(oid, pair, params=opts.copy(), count=0)
        raw = detail["info"]
        if (detail["id"] != oid or str(raw["orderId"]) != oid or raw["symbol"] != symbol
                or detail["symbol"] != pair or raw["positionSide"] != "BOTH"
                or detail["type"] != "limit" or raw["type"] != "LIMIT"
                or raw["reduceOnly"] is not True or detail["reduceOnly"] is not True
                or detail["side"] != t.exit_side or raw["side"] != t.exit_side.upper()
                or not raw["clientOrderId"] or raw["clientOrderId"] != detail["clientOrderId"]
                or not (number(raw["price"]) == number(str(detail["price"])) == number(str(order.price)))
                or not (number(raw["origQty"]) == number(str(detail["amount"])) == number(str(order.amount)) > 0)):
            return "pending"
        if clearing and detail["status"] == "open" and _ordinary((detail,))[1] == 1:
            self.exchange.cancel_order(oid, pair, params=opts.copy(), count=0)
            return "requested"
        if (detail["status"] in ("canceled", "expired")
                and {"CANCELED": "canceled", "EXPIRED": "expired", "EXPIRED_IN_MATCH": "expired"}.get(
                    raw["status"]) == detail["status"]
                and number(str(detail["remaining"])) == number(raw["origQty"])
                and not any(number(str(x)) for x in (raw["executedQty"], raw["cumQuote"],
                                                    detail["filled"], order.filled))):
            self.update_trade_state(t, oid, detail, send_msg=False)
            Trade.commit()
            return "synced" if not order.ft_is_open else "pending"
        return "pending"

    def _sync_stop(self, stop, row):
        link, detail = self._stop_detail(stop, row, stop.ft_pair)
        # ReservedOrders 已绑定条件号、执行号和实际成交。其余只认原号的零成交终态。
        if ((isinstance(self.exchange, ReservedOrders) and detail.get("status_stop") == "triggered"
             and detail.get("status") in ("closed", "expired", "canceled", "rejected"))
                or _matches(detail, row, link, stop.ft_pair, terminal=True)):
            self.update_trade_state(stop.trade, stop.order_id, detail, stoploss_order=True, send_msg=False)
            Trade.commit()

    def create_stoploss_order(self, trade, stop_price):
        # FT 从详情查无推断缺单时，不得覆盖既有订单或仍未核准的请求。
        symbol = trade.pair.split("/")[0] + "USDT"
        if (trade.open_sl_orders or self._risk_guard is None
                or self._risk_guard.stop_under_review(symbol, int(self._risk_clock()))):
            return False
        return super().create_stoploss_order(trade, stop_price)

    def _protection_price(self, trade, row, qty):
        exchange = self.exchange
        kinds = self.strategy.order_types
        price = trade.stoploss_or_liquidation
        if (not qty or not trade.is_open or not trade.id
                or row.protection_known is not True or row.protection_failed is not False
                or not isinstance(exchange, ReservedOrders) or exchange.get_contract_size(trade.pair) != 1
                or kinds.get("stoploss_on_exchange") is not True or kinds.get("stoploss") != "market"
                or kinds.get("stoploss_price_type") != "mark"
                or not price or not isfinite(price) or price <= 0
                or exchange.price_to_precision(trade.pair, price) != price
                or number(str(exchange.amount_to_contract_precision(trade.pair, float(qty)))) != qty):
            return False
        return price

    def _restore_protection(self, trade, row, qty, protected):
        guard, exchange = self._risk_guard, self.exchange
        price = self._protection_price(trade, row, qty)
        if protected or trade.open_sl_orders or not price:
            return False
        now = int(self._risk_clock())
        if row.local_match is not True or number(str(trade.amount)) != qty:
            # 仅按已核对的原单补保护。终态必须是本次接管的唯一入场记录。
            entry, = (e for e in guard.active_entries(now) if e.rules.symbol == row.symbol)
            if number(row.increasing):
                order, = trade.open_orders
                if qty + number(row.increasing) != number(entry.quantity):
                    return False
            else:
                order = self._original(trade)
                if (row.known is not True or row.other_orders or trade.enter_tag != entry.request_id
                        or order.ft_is_open or number(str(trade.amount)) != qty
                        or number(str(order.amount)) != number(entry.quantity)):
                    return False
            if (number(str(trade.amount)) not in (0, qty) or order.ft_order_side != trade.entry_side
                    or entry.side != row.side or order.ft_order_tag != entry.request_id
                    or order.order_id != entry.order_id or not entry.order_id
                    or number(entry.filled) != qty or number(str(order.filled)) != qty):
                return False
        cid = guard.reserve_stop(row, str(price), str(trade.id), now)
        if not cid:
            return False
        token = _protecting.set(cid)
        preparing = _preparing.set(True)
        try:
            ack = exchange.create_stoploss(
                pair=trade.pair, amount=float(qty), stop_price=price, order_types=self.strategy.order_types,
                side=trade.exit_side, leverage=trade.leverage,
            )
        except Exception as exc:
            reason = exchange._failure(exc, "algoOrder")
            if reason is not None:
                guard.record_unplaced(cid, reason, int(self._risk_clock()), stop=row.symbol)
            raise
        finally:
            _preparing.reset(preparing)
            _protecting.reset(token)
        if (ack.get("clientOrderId") != cid or ack.get("status") != "open"
                or ack.get("side") != trade.exit_side or ack.get("reduceOnly") is not True
                or number(str(ack["amount"])) != qty or ack.get("symbol") != trade.pair):
            return False
        self._attach_stop(trade, ack, cid, float(qty), price)
        Trade.commit()
        return True

    @staticmethod
    def _attach_stop(trade, ack, cid, qty, price):
        order = Order.parse_from_ccxt_object(ack, trade.pair, "stoploss", qty, price)
        order.ft_order_tag = cid
        trade.orders.append(order)
        return order

    def _cancel_increasing(self, pair, row):
        """按在途原单撤余量。持仓量可能已被另一笔只减单改变，不能用来推断原单成交量。"""
        ex, guard = self.exchange, self._risk_guard
        side = "buy" if row.side == "long" else "sell"
        expected, oid = None, None
        try:
            entries = guard.active_entries(int(self._risk_clock()))
        except Unproven:
            entries = ()  # 仍按本地原单或当前列表逐号核准，不能据此确认已清。
        for entry in entries:
            if entry.rules.symbol == row.symbol:
                expected, oid = entry.request_id, entry.order_id
                break
        for saved in Order.get_open_orders():
            if saved.ft_pair == pair and saved.ft_order_side == side and saved.trade.entry_side == side:
                if (saved.ft_order_tag != saved.trade.enter_tag or not saved.ft_order_tag
                        or expected not in (None, saved.ft_order_tag) or oid not in (None, saved.order_id)):
                    return False
                expected, oid = saved.ft_order_tag, saved.order_id

        def eligible(o):
            return (o["symbol"] == pair and o["info"]["symbol"] == row.symbol
                    and o["type"] == "limit" and o["side"] == side
                    and fullmatch(r"ms[0-9a-f]{32}", o["clientOrderId"])
                    and expected in (None, o["clientOrderId"]) and _ordinary((o,))[0] != "0")

        # FT 和 CCXT 各有重试。单次只申请一次，后续仍以新一轮交易所读回决定。
        opts = {"maxRetriesOnFailure": 0}
        if oid is not None:
            candidates = [(oid, expected)]
        else:
            candidates = []
            for o in ex._api.fetch_open_orders(pair, params=opts.copy()):
                try:
                    if eligible(o):
                        candidates.append((o["id"], o["clientOrderId"]))
                except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError):
                    continue
        sent = False
        for order_id, cid in candidates:
            try:
                live = ex.fetch_order(order_id, pair, params=opts.copy(), count=0)
                if eligible(live) and live["id"] == order_id and live["clientOrderId"] == cid:
                    ex.cancel_order(order_id, pair, params=opts.copy(), count=0)
                    sent = True
            except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, InvalidOrderException):
                continue
        return sent

    def _reduce_unlinked(self, pair, row):
        """原生 execute_trade_exit 需要唯一 Trade。仅处理本轮已判定必须退出的残仓。"""
        ex = self.exchange
        if not isinstance(ex, ReservedOrders) or ex.get_contract_size(pair) != 1:
            return False
        position, = ex.fetch_positions(pair, params={"symbol": row.symbol, "maxRetriesOnFailure": 0}, count=0)
        if position["symbol"] != pair or position["info"]["symbol"] != row.symbol:
            return False
        side, qty = _position((position["info"],), (position,), row.side)
        if side != row.side or not qty or number(str(float(qty))) != qty:
            return False
        price = ex.get_rate(pair, side="exit", is_short=side == "short", refresh=True)
        if not isfinite(price) or price <= 0:
            return False
        # 复用唯一 FT 内部的原生精度、只减仓与异常处理，不伪造 Trade 或撤销现有保护。
        ex.create_order(pair=pair, ordertype="market", side="buy" if side == "short" else "sell",
                        amount=float(qty), rate=price, leverage=1., reduceOnly=True, initial_order=False)
        return True

    def _dispatch_exit(self, trade, row, action):
        exchange = self.exchange
        qty, increasing, protected = row.quantities()
        if action == "restore_protection":
            return self._restore_protection(trade, row, qty, protected)
        if action != "reduce_only_exit" or not qty:
            return False
        if trade.open_sl_orders and exchange.get_option("stoploss_blocks_assets", True):
            return False
        if any(o.ft_order_side != trade.entry_side for o in trade.open_orders):
            # 旧退出可能部分成交、过期或回执损坏。原单仍由 FT 按号跟查，
            # 全停只依独立复读的同方向残仓重试 reduceOnly，不把旧单登记为已撤。
            position, = exchange.fetch_positions(trade.pair, params={"symbol": row.symbol, "maxRetriesOnFailure": 0},
                                                 count=0)
            if (position["symbol"] != trade.pair or position["info"]["symbol"] != row.symbol
                    or _position((position["info"],), (position,), row.side) != (row.side, qty)):
                return False
        price = exchange.get_rate(trade.pair, side="exit", is_short=trade.is_short, refresh=True)
        if not isfinite(price) or price <= 0 or number(str(float(qty))) != qty:
            return False
        # 足量只减仓。显式传交易所读回的量，使策略拒绝不能阻挡全停。
        self._pending_reduction = (trade, float(qty), trade.exit_side, tuple(trade.open_orders_ids))
        try:
            return self.execute_trade_exit(
                trade, price, ExitCheckTuple(exit_type=ExitType.FORCE_EXIT),
                ordertype="market", sub_trade_amt=float(qty),
            )
        finally:
            self._pending_reduction = None

    def handle_similar_open_order(self, trade, price, amount, side):
        permit = self._pending_reduction
        if permit is None:
            return super().handle_similar_open_order(trade, price, amount, side)
        self._pending_reduction = None
        return not (permit[0] is trade and permit[1:] == (amount, side, tuple(trade.open_orders_ids)))
