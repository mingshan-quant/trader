import ccxt, fcntl, logging, os, time
from pathlib import Path
from decimal import Decimal
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy, merge_informative_pair, stoploss_from_absolute
from freqtrade.enums import RunMode
ETH = "ETH/USDT:USDT"  # ETHBreak 只做它，另两个信号只做 AAVE，登记见 #294
class BouncePair(IStrategy):
    timeframe = "1h"
    startup_candle_count = 102
    can_short = True
    stoploss = -0.05
    use_custom_stoploss = True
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
        pairs = self.dp.current_whitelist()
        return [(ETH, "1d")] * (ETH in pairs) + ([] if self._stream() else [(p, "1m", "mark") for p in pairs])
    def _breakout(self, dataframe):
        # hi20 是最近 20 根已收日线收盘价的最高值。缺一天、不足 20 根，或零点刚收的那根还没取到，就是空的，不开仓。
        try:
            day = self.dp.get_pair_dataframe(ETH, "1d")[["date", "close"]].copy()
            day["hi20"] = day.close.rolling(20).max().where(day.date - day.date.shift(19) == timedelta(days=19))
            dataframe = merge_informative_pair(dataframe, day[["date", "hi20"]], self.timeframe, "1d", ffill=True)
            fresh = dataframe.date_1d == (dataframe.date + timedelta(hours=1)).dt.floor("D") - timedelta(days=1)
            dataframe["hi20"] = dataframe.hi20_1d.where(fresh)
        except Exception as error:
            logging.getLogger(__name__).warning("ETHBreak 日线读不到，不开仓 %s", type(error).__name__)
            dataframe["hi20"] = float("nan")
        dataframe["entry"] = dataframe["fb"] = False
        return dataframe
    def populate_indicators(self, dataframe, metadata):
        if not self._stream():
            mark = self.dp.get_pair_dataframe(metadata["pair"], "1m", "mark")
            self.mark_open = getattr(self, "mark_open", {})
            self.mark_open[metadata["pair"]] = mark.set_index("date").open
        if metadata.get("pair") == ETH: return self._breakout(dataframe)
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
        ours=metadata.get("pair") in (None, "AAVE/USDT:USDT")  # 登记时只看过 AAVE
        dataframe['entry']=(fb | sp) & ours
        dataframe['fb']=fb & ours
        return dataframe
    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"]=0
        dataframe["enter_short"]=dataframe.entry.astype(int)
        dataframe.loc[dataframe.entry, 'enter_tag']='SP02'
        dataframe.loc[dataframe.fb, 'enter_tag']='FailedBounce'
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
            if pair == ETH and mark.is_finite() and mark * Decimal(str(lot)) < least:
                # ETH 一个步长值好几美元，截断后常不够最低名义，多要一个步长。多给半个步长的钱，免得原生再截断时又少一个。
                step = Decimal(str(step))
                lot = Decimal(str(lot)) + step
                stake = float((lot + step / 2) * Decimal(str(current_rate)))
                return stake if mark * lot >= least and stake <= max_stake else 0.0
            if not mark.is_finite() or mark * Decimal(str(lot)) < least:
                return 0.0
            return min_stake
        except Exception:
            return 0.0
    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        # 只管 ETHBreak。进场后已收小时线的最高收盘价涨过 5%，止损才上移，原生只升不降。没涨过，留着原来的 -5%。
        if trade.enter_tag != "ETHBreak": return None
        bars, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        shut = bars.date + timedelta(hours=1)
        hi = bars.close[(shut > trade.date_entry_fill_utc) & (shut <= current_time)].max()
        if not hi >= trade.open_rate * 1.05: return None
        stop = max(trade.open_rate * 1.002, hi * 0.95)
        # 价格已经跌穿新止损，原生换算给 0，等于没设。给一个极小的数，把止损挂在现价上，马上走。
        return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short, leverage=trade.leverage) or 1e-6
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
        if trade.enter_tag != "ETHBreak" and t and current_time >= t + timedelta(hours=20): return "elapsed"
    def bot_loop_start(self, current_time, **kwargs):
        if self.config["runmode"] == RunMode.LIVE:
            from freqtrade.persistence import KeyValueStore as K
            for tag in self.config["撤下"]:
                if K.get_value("trial." + tag) is None:  # 旧键带着策略名，换版时把起算时间接过来
                    K.store_value("trial." + tag, K.get_int_value("BouncePair.1." + tag) or int(current_time.timestamp()))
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
            # 原生已按交易所实付手续费和资金费入账。读不到就抛错，外层拒绝开仓。
            running += 10000 * Decimal(str(t.close_profit_abs)) / (Decimal(str(t.open_rate)) * Decimal(str(t.amount)))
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
