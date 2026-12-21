import ccxt
from decimal import Decimal
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode

class AD01(IStrategy):
    timeframe = "1h"
    startup_candle_count = 792
    can_short = True
    stoploss = -0.05
    minimal_roi = {}
    position_adjustment_enable = False

    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)

    thin = False
    process_only_new_candles = False

    def informative_pairs(self):
        pairs = self.dp.current_whitelist()
        return [(p, "1h") for p in pairs] + ([] if self._stream() else [(p, "1m", "mark") for p in pairs])

    def populate_indicators(self, dataframe, metadata):
        import numpy as np
        import pandas as pd
        if not self._stream():
            self.mark_open = getattr(self, "mark_open", {})
            self.mark_open[metadata["pair"]] = self.dp.get_pair_dataframe(metadata["pair"], "1m", "mark").set_index("date").open
        pairs = self.dp.current_whitelist()
        hourly = {p: self.dp.get_pair_dataframe(p, "1h").set_index("date") for p in pairs}
        closes = pd.DataFrame({p: h.close for p, h in hourly.items()}).sort_index().asfreq("h")
        c = closes
        h,b,v = [pd.DataFrame({p:g[k] for p,g in hourly.items()}).reindex(c.index) for k in ['high','low','volume']]
        y=c.pct_change(fill_method=None)
        m=y.rsub(y.sum(axis=1),axis=0)/(len(pairs)-1)
        z=((2*c-h-b)/(h-b)).fillna(0)*v/v.rolling(720).median()
        z=z.sub(z.median(axis=1),axis=0)
        picks={}
        exits={}
        for i in range(792,len(c)):
            t=c.index[i]
            anchor=pd.Timestamp('2024-04-01' if t<pd.Timestamp('2024-08-13',tz='UTC') else '2024-08-13',tz='UTC')
            if t.hour or (t-anchor).days%3 or not (v.iloc[i-792:i+1]>0).all().all(): continue
            w=slice(i-791,i-71)
            a=slice(i-71,i+1)
            beta=y.iloc[w].corrwith(m.iloc[w])*y.iloc[w].std()/m.iloc[w].std()
            path=(y.iloc[a]-beta*m.iloc[a]).cumsum()
            pool=path.iloc[-1]<=0
            if not pool.any(): continue
            leader=z.iloc[a].sum()[pool].idxmax()
            if leader!=metadata['pair']: continue
            picks[t]=1
        for i in range(816,len(c)):
            t=c.index[i]
            for n in [24,48]:
                if t-timedelta(hours=n) not in picks: continue
                j=i-n
                w=slice(j-791,j-71)
                p=metadata['pair']
                u=y[p].iloc[w]; market=m[p].iloc[w]
                beta=u.cov(market)/market.var()
                path=(y[p].iloc[j-71:i+1]-beta*m[p].iloc[j-71:i+1]).cumsum()
                if z[p].iloc[j+1:i+1].sum()<0 or path.iloc[-1]<path.iloc[:72].min(): exits[t]=1
        dataframe["leave"]=dataframe.date.isin(exits)
        dataframe["direction"] = dataframe.date.map(pd.Series(picks, dtype=float)).fillna(0).astype(int)
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"] = dataframe.direction.gt(0).astype(int)
        dataframe["enter_short"] = dataframe.direction.lt(0).astype(int)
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
        t = trade.date_entry_fill_utc
        if t and current_time >= t + timedelta(hours=72):
            return "elapsed"
        if t and current_time-t in [timedelta(hours=24),timedelta(hours=48)]:
            df,_=self.dp.get_analyzed_dataframe(pair,self.timeframe)
            if df.iloc[-1].leave: return "elapsed"

    def confirm_trade_entry(self, pair, side, rate, amount, order_type, current_time, **kwargs):
        # 原生 PAUSED 只约束后续循环。当前信号在确定委托前也要核对同机守护。
        import fcntl
        from pathlib import Path
        from time import time

        try:
            if not self._stream():
                return self.config["runmode"] in (RunMode.BACKTEST, RunMode.HYPEROPT, RunMode.UTIL_NO_EXCHANGE)
            root = Path(self.config["user_data_dir"]) / "risk"
            with (root / ".writer").open("rb") as owner:
                try:
                    fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    return (int(owner.read()) >= int(time())
                            and not (root / "halt").exists()
                            and not (root / "continuity").exists())
        except Exception:
            pass  # FT 回调抛错时默认允许入场，此处必须显式拒绝。
        return False

