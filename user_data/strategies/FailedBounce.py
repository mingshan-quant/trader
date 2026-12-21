import ccxt
from pathlib import Path
from decimal import Decimal
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode
class FailedBounce(IStrategy):
    timeframe = "1h"
    startup_candle_count = 102
    can_short = True
    stoploss = -0.05
    minimal_roi = {}
    position_adjustment_enable = False
    def bot_start(self, **kwargs):
        if self.config["runmode"] != RunMode.LIVE:
            return
        from freqtrade.persistence import Trade
        api = self.dp._exchange._api
        send, fetch = api.fapiPrivatePostOrder, api.fetch
        root = Path(self.config["user_data_dir"])
        pending = {}
        from contextvars import ContextVar
        entry = ContextVar("entry", default=False)
        def checked(*a, **kw):
            if entry.get() and not self._permitted(): raise ccxt.InvalidOrder("entry permission expired")
            return fetch(*a, **kw)
        api.fetch = checked
        def resolved(q, stamp, ref):
            symbol = q["symbol"]
            try:
                row = api.fapiPrivateGetOrder(dict(symbol=symbol, origClientOrderId=ref))
            except ccxt.OrderNotFound:
                # 未收单也可能是查询早于请求。等该签名确实过期，核对交易所历史和持仓。
                if int(api.fapiPublicGetTime()["serverTime"]) <= stamp + api.options["recvWindow"]:
                    return False
                window = dict(symbol=symbol, startTime=stamp-1000, endTime=stamp+api.options["recvWindow"])
                orders = api.fapiPrivateGetAllOrders(window)
                if (not isinstance(orders, list) or len(orders) >= 500
                        or any(o["clientOrderId"] == ref for o in orders)
                        or any(f["side"] == q["side"] for f in api.fapiPrivateGetUserTrades(window))):
                    return False
            else:
                if not (row["clientOrderId"] == ref and row["symbol"] == symbol and row["orderId"]
                        and row["reduceOnly"] is True and row["side"] == q["side"]
                        and row["positionSide"] == "BOTH" and row["type"] == "MARKET"
                        and row["status"] in ("EXPIRED", "CANCELED", "REJECTED", "FILLED", "EXPIRED_IN_MATCH")):
                    return False
                fills = api.fapiPrivateGetUserTrades(dict(symbol=symbol, orderId=row["orderId"]))
                filled = Decimal(row["executedQty"])
                if (sum(Decimal(f["qty"]) for f in fills) != filled or filled < 0
                        or row["status"] == "FILLED" or Decimal(row["origQty"]) - filled != Decimal(q["quantity"])):
                    return False
            pos, = api.fapiPrivateV3GetPositionRisk(dict(symbol=symbol))
            return (pos["symbol"] == symbol and pos["positionSide"] == "BOTH"
                    and Decimal(pos["positionAmt"]) == Decimal(q["quantity"]) * (-1 if q["side"] == "BUY" else 1))
        def post(q):
            if q.get("reduceOnly") is not True:
                token = entry.set(True)
                try: return send(dict(q, maxRetriesOnFailure=0))
                finally: entry.reset(token)
            if q["type"] != "MARKET": return send(q)
            try:
                trade, = (t for t in Trade.get_open_trades() if api.market_id(t.pair) == q["symbol"])
                key = f"exit-{trade.id}-"
                refs = [trade.get_custom_data("exit_ref"), pending.get(key)]
                refs.extend(p.name[len(key):] for p in root.glob(key + "*"))
                if old := max(filter(None, refs), default=None):
                    stamp, ref = old.split("-", 1)
                    if not resolved(q, int(stamp), ref):
                        raise ccxt.RequestTimeout()
            except Exception as exc:
                raise ccxt.RequestTimeout("exit receipt pending") from exc
            q["timestamp"] = max(api.nonce(), int(old.split("-", 1)[0])+1 if old else 0)
            pending[key] = token = f'{q["timestamp"]}-{q["newClientOrderId"]}'
            try:
                trade.set_custom_data("exit_ref", token)
            except Exception:
                try:
                    (root / (key + token)).touch()
                except OSError:
                    pass
            return send(q)
        api.fapiPrivatePostOrder = post
    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)
    def informative_pairs(self):
        return [] if self._stream() else [(p, "1m", "mark") for p in self.dp.current_whitelist()]
    def populate_indicators(self, dataframe, metadata):
        if not self._stream():
            mark = self.dp.get_pair_dataframe(metadata["pair"], "1m", "mark")
            self.mark_open = getattr(self, "mark_open", {})
            self.mark_open[metadata["pair"]] = mark.set_index("date").open
        c=dataframe.close
        high=dataframe.high.shift(6).rolling(18).max()
        low=dataframe.low.shift(6).rolling(18).min()
        test=(dataframe.high.rolling(6).max()>high) & c.between(low,high)
        dataframe['entry']=test & (c<c.shift(24)) & (dataframe.date.dt.hour==0) & (dataframe.volume>0)
        return dataframe
    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"]=0
        dataframe["enter_short"]=dataframe.entry.astype(int)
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
            if not mark.is_finite() or mark * Decimal(str(lot)) < Decimal(str(market["limits"]["cost"]["min"])):
                return 0.0
            return min_stake
        except Exception:
            return 0.0
    def custom_exit(self, pair, trade, current_time, **kwargs):
        if self._stream() and not trade.has_open_sl_orders:
            if trade.select_order(trade.exit_side, is_open=True):
                return None
            try:
                self.wallets.update()
                if self.wallets.get_owned(pair, trade.base_currency) == 0:
                    return None
            except Exception:
                pass
            return "uncovered"
        t = trade.date_entry_fill_utc
        if t and current_time >= t + timedelta(hours=20):
            return "elapsed"
    def confirm_trade_entry(self, pair, side, rate, amount, order_type, current_time, **kwargs):
        return self._permitted((pair, side, current_time))

    def _permitted(self, entry=None):
        import fcntl, time
        try:
            if not self._stream():
                return self.config["runmode"] in (RunMode.BACKTEST, RunMode.HYPEROPT, RunMode.UTIL_NO_EXCHANGE)
            root = Path(self.config["user_data_dir"]) / "risk"
            with (root / ".writer").open("rb") as owner:
                try:
                    fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    if int(owner.read()) >= int(time.time()) and not (root / "halt").exists() and not (root / "continuity").exists():
                        if entry is not None:
                            pair, side, current_time = entry
                            self.lock_pair(pair, current_time + timedelta(seconds=60), reason="entry", side=side)
                        return True
        except Exception:
            pass  # FT 回调抛错时默认允许入场，此处必须显式拒绝。
        return False
