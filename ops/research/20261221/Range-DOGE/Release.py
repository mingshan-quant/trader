import ccxt
from decimal import Decimal as D, ROUND_CEILING
from math import nextafter, inf
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy
import pandas as pd

class Release(IStrategy):
    timeframe = "1h"
    startup_candle_count = 102
    can_short = True
    stoploss = -0.05
    minimal_roi = {}
    follow = True
    contraction = True
    def informative_pairs(self):
        return [("DOGE/USDT:USDT","1m","mark")]

    def populate_indicators(self, dataframe, metadata):
        mark=self.dp.get_pair_dataframe(metadata["pair"],"1m","mark")
        # Entry at the following 1h open. Read this point only in the stake callback.
        self.mark_open=mark.set_index("date").open

        hi=dataframe.high.rolling(24).max().shift(6)
        lo=dataframe.low.rolling(24).min().shift(6)
        width=hi/lo-1
        ref=pd.concat([width.shift(j) for j in (24,48,72)],axis=1).median(axis=1,skipna=False)
        dataframe["eligible"]=ref.notna() & (dataframe.date.dt.hour == 0) & (dataframe.volume>0)
        dataframe["tight"]=width<ref
        dataframe["edge"]=(dataframe.close>hi).astype(int)-(dataframe.close<lo).astype(int)
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        active=dataframe.eligible
        if self.contraction:
            active=active & dataframe.tight
        edge=dataframe.edge if self.follow else -dataframe.edge
        dataframe["enter_long"]=(active & (edge>0)).astype(int)
        dataframe["enter_short"]=(active & (edge<0)).astype(int)
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_long"] = dataframe["exit_short"] = 0
        return dataframe

    def custom_stake_amount(self, pair, current_time, current_rate, min_stake, max_stake, **kwargs):
        r=self.dp.market(pair)
        step=D(str(r["precision"]["amount"]))
        minval=D(str(r["limits"]["cost"]["min"]))
        px=D(str(self.mark_open.at[current_time]))
        def native(stake):
            return D(str(amount_to_contract_precision(stake/current_rate,float(step),ccxt.TICK_SIZE,1.)))
        projected=native(min_stake)
        required=max(D(str(r["limits"]["amount"]["min"])),(minval/px/step).to_integral_value(rounding=ROUND_CEILING)*step)
        target=max(projected,required)
        cash=min_stake if projected==target else nextafter(float(target*D(str(current_rate))),inf)
        if cash>max_stake or native(cash)!=target or (target-step>=projected and target-step>=required):
            return 0.
        return cash

    def custom_exit(self, pair, trade, current_time, **kwargs):
        t = trade.date_entry_fill_utc
        if t and current_time >= t + timedelta(hours=20):
            return "elapsed"

class Revert(Release):
    follow = False

class Unfiltered(Release):
    contraction = False
