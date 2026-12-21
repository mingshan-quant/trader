import ccxt
from decimal import Decimal as D, ROUND_CEILING
from math import nextafter, inf
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy, IntParameter

class NYLead(IStrategy):
    timeframe = "15m"
    startup_candle_count = 6
    can_short = True
    stoploss = -0.05
    minimal_roi = {}
    buy_edge = IntParameter(100, 300, default=150, space="buy")
    follow = True
    hour = 9

    def informative_pairs(self):
        return [("LINK/USDT:USDT","1m","mark")]

    def populate_indicators(self, dataframe, metadata):
        mark=self.dp.get_pair_dataframe(metadata["pair"],"1m","mark")
        # Entry at the following 15m open. Read this point only in the stake callback.
        self.mark_open=mark.set_index("date").open

        local = dataframe.date.dt.tz_convert('America/New_York')
        pre = dataframe.close.shift(1) - dataframe.open.shift(6)
        move = dataframe.close - dataframe.open
        valid = ((local.dt.weekday < 5) & (local.dt.hour == self.hour) &
                 (local.dt.minute == 30) & (pre * move < 0) &
                 ((dataframe.date - dataframe.date.shift(6)) == timedelta(minutes=90)))
        dataframe['move'] = move.where(valid)
        dataframe['avg'] = dataframe.volume.shift(1).rolling(6).mean()
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        edge = dataframe.move if self.follow else -dataframe.move
        ready = (dataframe.avg > 0) & (dataframe.volume > self.buy_edge.value / 100 * dataframe.avg)
        dataframe["enter_long"] = (ready & (edge > 0)).astype(int)
        dataframe["enter_short"] = (ready & (edge < 0)).astype(int)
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
        if t and current_time >= t + timedelta(minutes=120):
            return "elapsed"

class NYInvert(NYLead):
    follow = False

class NYEarly(NYLead):
    hour = 6
