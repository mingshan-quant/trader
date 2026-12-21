import ccxt
from decimal import Decimal
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode

class FlowRank01(IStrategy):
    timeframe = "1h"
    startup_candle_count = 192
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
        cash = pd.DataFrame({p: (h.close * h.volume).where(h.volume > 0)
                             for p, h in hourly.items()}).reindex(closes.index)
        scores = cash.shift(24).rolling(168).median()
        move = closes.pct_change(24, fill_method=None)
        clock = (closes.index - pd.Timestamp("2024-04-01", tz="UTC")).days
        valid = cash.rolling(192).count().eq(192).all(axis=1)
        picks = {}
        for t in closes.index[(clock % 2 == 0) & (closes.index.hour == 0) & valid]:
            rank = scores.loc[t].rank(ascending=False, method="first")
            r = move.loc[t]
            if not np.isfinite(r).all():
                continue
            leader = r[rank <= 5].abs().idxmax()
            if r[leader] == 0:
                continue
            if self.thin:
                other = r[(rank > len(pairs) - 5) & (r * r[leader] > 0)]
                if other.empty:
                    continue
                leader = (other - r[leader]).abs().idxmin()
            if leader == metadata["pair"]:
                picks[t] = int(np.sign(r[leader]))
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
        if t and current_time >= t + timedelta(hours=24):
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

class ThinFlow01(FlowRank01):
    thin = True
