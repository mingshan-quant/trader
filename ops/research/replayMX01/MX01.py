import ccxt
from decimal import Decimal
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode

class MX01(IStrategy):
    timeframe = "1h"
    startup_candle_count = 361
    can_short = True
    stoploss = -0.05
    minimal_roi = {}
    position_adjustment_enable = False

    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)

    cumulative = False

    def informative_pairs(self):
        pairs = self.dp.current_whitelist()
        return [(p, "1h") for p in pairs] + ([] if self._stream() else [(p, "1m", "mark") for p in pairs])

    def populate_indicators(self, dataframe, metadata):
        import pandas as pd
        if not self._stream():
            self.mark_open = getattr(self, "mark_open", {})
            self.mark_open[metadata["pair"]] = self.dp.get_pair_dataframe(metadata["pair"], "1m", "mark").set_index("date").open
        closes = {}
        for p in self.dp.current_whitelist():
            h = self.dp.get_pair_dataframe(p, "1h")
            closes[p] = h.loc[h.date.dt.hour == 23].set_index("date").close
        daily = pd.DataFrame(closes).sort_index().asfreq("D")
        if self.cumulative:
            scores = daily.pct_change(14, fill_method=None)
        else:
            scores = daily.pct_change(fill_method=None).rolling(14).max()
        scores = scores.where(daily.rolling(15).count().eq(15)).dropna()
        scores.index = scores.index + pd.Timedelta(hours=1)
        choice = scores.idxmax(axis=1) if len(scores) else pd.Series(dtype="object")
        days = (dataframe.date - pd.Timestamp("2024-04-01", tz="UTC")).dt.days
        dataframe["entry"] = (days % 3 == 0) & (dataframe.date.dt.hour == 0) & dataframe.date.map(choice).eq(metadata["pair"])
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_short"] = 0
        dataframe["enter_long"] = dataframe.entry.astype(int)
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
        if t and current_time >= t + timedelta(hours=48):
            return "elapsed"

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

class TotalMX01(MX01):
    cumulative = True
