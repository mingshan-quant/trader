import ccxt, fcntl, json, os, time
from pathlib import Path
from decimal import Decimal
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode
class BouncePair(IStrategy):
    timeframe = "1h"
    startup_candle_count = 102
    can_short = True
    stoploss = -0.05
    minimal_roi = {}
    position_adjustment_enable = False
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
            if q.get("reduceOnly") is True: return send(q)
            token = opening.set(True)
            try: return send(dict(q, maxRetriesOnFailure=0))
            finally: opening.reset(token)
        api.session.send, api.fapiPrivatePostOrder = checked, post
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
            quote = (self.dp.funding_rate(pair) if self._stream()
                     else dict(markPrice=self.mark_open[pair].at[current_time], fundingTimestamp=0))
            # 顺带记下开仓后第一次结算的时刻，放行时存进交易库，取不到就不开仓。
            mark, self._settle = quote["markPrice"], (f"settle.{pair}.{current_time:%Y%m%d%H}", quote["fundingTimestamp"] // 1000)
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
        if t and current_time >= t + timedelta(hours=20): return "elapsed"
    def bot_loop_start(self, current_time, **kwargs):
        if self.config["runmode"] == RunMode.LIVE:
            from freqtrade.persistence import KeyValueStore as K
            for tag in self.config["撤下"]:
                if K.get_value("trial." + tag) is None:  # 旧键带着策略名，换版时把起算时间接过来
                    K.store_value("trial." + tag, K.get_int_value("BouncePair.1." + tag) or int(current_time.timestamp()))
    def _paid(self, t, first):
        # 原生只保留资金费合计，少一笔也可能非零。只核对已平仓的入账，不接管结算或退出。
        if {t.fee_open_currency, t.fee_close_currency} != {self.config["stake_currency"]}:
            return False
        start, end = int(t.open_date_utc.timestamp() * 1000), int(t.close_date_utc.timestamp() * 1000)
        if first and end + 15000 < first * 1000:
            return t.funding_fees == 0
        # 只读原生交易导出里随单附的交收时点和流水。发单路径不能等网络，也不重算原生盈亏。
        try:
            rows = json.loads((Path(self.config["user_data_dir"]) / "risk/trades.json").read_bytes())
            events, bills = next(r["funding_check"] for r in rows if
                (r["trade_id"], r["pair"], r["open_timestamp"], r["close_timestamp"]) == (t.id, t.pair, start, end))
            return (0 < len(set(events)) == len(events) == len(bills) < 1000
                    and (not first or abs(events[0] - first * 1000) <= 15000)
                    and all(start < stamp < end and start < at < end and abs(at - stamp) <= 15000
                            for at, (stamp, _) in zip(events, bills))
                    and abs(sum(Decimal(str(v)) for _, v in bills) - Decimal(str(t.funding_fees))) < Decimal("1e-8"))
        except Exception:
            return False
    def _trial(self, tag):
        from freqtrade.persistence import Trade, KeyValueStore as K
        name = tag.split(".")[0]  # 组合里的信号写成 候选号.序号，合在一起算
        rule, start = self.config["撤下"][name], K.get_int_value("trial." + name)
        if not start or not start <= time.time() < start + rule["天"] * 86400:
            return False
        running = Decimal(0)
        n = 0
        for t in sorted(Trade.get_trades([Trade.enter_tag.startswith(name)]), key=lambda t:t.id):
            if t.enter_tag.split(".")[0] != name:
                continue
            if t.is_open:
                return False
            if not t.nr_of_successful_entries:
                continue
            # 只停本候选。实付由大将军逐笔核过后按交易编号登记。
            net = rule.get("实付", {}).get(str(t.id))
            if net is None and self._paid(t, K.get_int_value(f"settle.{t.pair}.{t.open_date_utc:%Y%m%d%H}")):
                net = t.close_profit_abs
            if net is None:
                return False
            running += 10000 * Decimal(str(net)) / (Decimal(str(t.open_rate)) * Decimal(str(t.amount)))
            n += 1
            if running <= rule["基点"] or n >= rule.get("笔", n + 1):
                return False
        K.store_value(*self._settle)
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
