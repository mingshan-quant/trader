"""Backtest-only Freqtrade adapter for the R001 rule signal, never a live strategy."""

from datetime import timedelta

from freqtrade.enums import RunMode
from freqtrade.exceptions import OperationalException
from freqtrade.strategy import IStrategy

from ops.research.market import breakout


class R001Research(IStrategy):
    INTERFACE_VERSION = 3
    can_short = True
    timeframe = "15m"
    startup_candle_count = 97
    position_adjustment_enable = False
    minimal_roi = {}
    stoploss = -0.99

    def __init__(self, config):
        if not self._research_only(config):
            raise OperationalException("R001Research is restricted to isolated futures backtests.")
        super().__init__(config)

    @staticmethod
    def _research_only(config):
        return (
            config.get("runmode") == RunMode.BACKTEST
            and config.get("dry_run") is True
            and config.get("trading_mode") == "futures"
            and config.get("margin_mode") == "isolated"
            and config.get("timeframe", "15m") == "15m"
        )

    def populate_indicators(self, dataframe, metadata):
        dataframe["breakout_side"] = breakout(
            dataframe[["open", "high", "low", "close", "volume"]]
        )["%-side"]
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        allow = self._research_only(self.config)
        dataframe["enter_long"] = ((dataframe.breakout_side == 1) & allow).astype(int)
        dataframe["enter_short"] = ((dataframe.breakout_side == -1) & allow).astype(int)
        return dataframe

    def confirm_trade_entry(self, **kwargs):
        return self._research_only(self.config)

    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_long"] = dataframe["exit_short"] = 0
        return dataframe

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        if current_time >= trade.open_date_utc + timedelta(hours=4):
            return "four_hours"
        return None
