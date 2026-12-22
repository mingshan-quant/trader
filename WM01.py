import ccxt, fcntl, json, os, time
from pathlib import Path
from decimal import Decimal
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode
class WM01(IStrategy):
    timeframe = "1h"
    startup_candle_count = 200
    can_short = False
    stoploss = -0.05
    minimal_roi = {}
    position_adjustment_enable = False
    # 撤下条件按标签写 (累计亏损基点, 笔数, 天数)，都是正数，先到哪条都停开新仓。None 表示没核准，实盘不开新仓，天数也不起算。
    trial_limits = {"WM01": None}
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
        import numpy as np
        L, p = 72, 0.01
        c, v = dataframe.close, dataframe.volume
        r = c/c.shift(L)-1
        u = c/c.shift(1)-1
        eligible = (v>0)
        eligible &= (v>0).rolling(2*L+1).sum()==2*L+1
        basis=(r<-p)&(u>0)
        idx=v.shift(1).rolling(L).apply(np.argmax,raw=True)
        offsets=(np.arange(len(v))-L+idx.fillna(0).to_numpy(dtype=int)).clip(min=0)
        anchor=dataframe.open.to_numpy()[offsets]
        extra=(c.to_numpy()[offsets]<anchor)&(c.shift(1)<=anchor)&(c>anchor)
        dataframe["entry"] = eligible & basis & extra
        return dataframe
    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_short"]=0
        dataframe["enter_long"]=dataframe.entry.astype(int)
        dataframe.loc[dataframe.entry, "enter_tag"]="WM01"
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
        if t and current_time >= t + timedelta(hours=48): return "elapsed"
    def bot_loop_start(self, current_time, **kwargs):
        if self.config["runmode"] == RunMode.LIVE:
            from freqtrade.persistence import KeyValueStore as K
            for tag, limit in self.trial_limits.items():
                key = "WM01.1." + tag
                if limit and K.get_value(key) is None:
                    K.store_value(key, int(current_time.timestamp()))
    def _trial(self, tag):
        from freqtrade.persistence import Trade, KeyValueStore as K
        if not self.trial_limits.get(tag):
            return False
        loss, count, days = self.trial_limits[tag]
        start = K.get_int_value("WM01.1." + tag)
        if not start or not start <= time.time() < start + days*86400:
            return False
        running = Decimal(0)
        n = 0
        for t in sorted(Trade.get_trades([Trade.strategy == "WM01", Trade.enter_tag == tag]), key=lambda t:t.id):
            if t.is_open:
                return False
            if not t.nr_of_successful_entries:
                continue
            path = Path(self.config["user_data_dir"]) / "risk" / f"closed-{t.id}.json"
            if not path.is_file(): return False
            actual = json.loads(path.read_bytes())
            if (actual["tag"], actual["pair"], actual["opened"], actual["closed"]) != (
                    tag,t.pair,int(t.open_date_utc.timestamp()*1000),int(t.close_date_utc.timestamp()*1000)):
                return False
            net, volume = (Decimal(str(actual[k])) for k in ("net", "entry_quote"))
            if not net.is_finite() or not volume.is_finite() or volume <= 0:
                return False
            running += 10000 * net / volume
            n += 1
            if running <= -loss or n >= count:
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
