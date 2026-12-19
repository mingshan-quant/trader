"""唯一交易进程的策略入口。当前版本没有通过审查的入场信号。"""
from freqtrade.strategy import IStrategy


class Production(IStrategy):
    INTERFACE_VERSION = 3
    timeframe = "1m"
    can_short = True
    position_adjustment_enable = False
    minimal_roi = {}
    stoploss = -0.02
    process_only_new_candles = True

    def populate_indicators(self, dataframe, metadata):
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"] = 0
        dataframe["enter_short"] = 0
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_long"] = 0
        dataframe["exit_short"] = 0
        return dataframe

    def _entry(self, method, default, values):
        # 由唯一 Bot 的本次 execute_entry 提供，禁止跨委托重用检查。
        from ops.risk.ft_exit import active_checks

        checks = active_checks(self)
        if checks is None:
            return default
        return getattr(checks, method)(**values)

    def custom_entry_price(self, **kwargs):
        return self._entry("custom_entry_price", 0.0, kwargs)

    def leverage(self, **kwargs):
        return self._entry("leverage", 1.0, kwargs)

    def custom_stake_amount(self, **kwargs):
        return self._entry("custom_stake_amount", 0.0, kwargs)

    def confirm_trade_entry(self, **kwargs):
        return self._entry("confirm_trade_entry", False, kwargs)
