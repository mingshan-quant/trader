import ccxt
from decimal import Decimal as D, ROUND_CEILING
from math import nextafter, inf
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode

class Decoupled(IStrategy):
    timeframe = "1h"
    startup_candle_count = 102
    can_short = True
    stoploss = -0.05
    minimal_roi = {}
    position_adjustment_enable = False

    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)

    def informative_pairs(self):
        return [("BTC/USDT:USDT", "1h")] + ([] if self._stream() else [("AAVE/USDT:USDT", "1m", "mark")])

    def populate_indicators(self, dataframe, metadata):
        if not self._stream():
            mark = self.dp.get_pair_dataframe(metadata["pair"], "1m", "mark")
            self.mark_open = mark.set_index("date").open
        btc = self.dp.get_pair_dataframe("BTC/USDT:USDT", "1h").set_index("date").close
        market = dataframe.date.map(btc.pct_change(72, fill_method=None))
        local = dataframe.close.pct_change(72, fill_method=None)
        dataframe["eligible"] = (market.notna() & local.notna() & (dataframe.volume > 0)
                                  & (dataframe.date.dt.hour == 0) & dataframe.date.dt.dayofweek.isin([0, 3]))
        dataframe["tight"] = market * local < 0
        dataframe["edge"] = (local > 0).astype(int) - (local < 0).astype(int)
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        active = dataframe.eligible & dataframe.tight
        edge = dataframe.edge
        dataframe["enter_long"]=(active & (edge>0)).astype(int)
        dataframe["enter_short"]=(active & (edge<0)).astype(int)
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_long"] = dataframe["exit_short"] = 0
        return dataframe

    def custom_stake_amount(self, pair, current_time, current_rate, min_stake, max_stake,
                            leverage, side, **kwargs):
        self._proposal = None
        try:
            if pair != "AAVE/USDT:USDT" or leverage != 1:
                return 0.0
            market = self.dp.market(pair)
            if market["contractSize"] != 1 or not market["active"]:
                return 0.0
            step = D(str(market["precision"]["amount"]))
            floor = D(str(market["limits"]["amount"]["min"]))
            cost = D(str(market["limits"]["cost"]["min"]))
            px = D(str(self.dp.funding_rate(pair)["markPrice"] if self._stream()
                       else self.mark_open.at[current_time]))
            if not px.is_finite() or px <= 0:
                return 0.0
            def rounded(cash):
                return D(str(amount_to_contract_precision(cash/current_rate, float(step), ccxt.TICK_SIZE, 1.0)))
            required = max(floor, (cost/px/step).to_integral_value(rounding=ROUND_CEILING)*step)
            amount = max(rounded(min_stake), required)
            cash = min_stake if rounded(min_stake) == amount else nextafter(float(amount*D(str(current_rate))), inf)
            if cash > max_stake or rounded(cash) != amount:
                return 0.0
            self._proposal = (pair, side, current_rate, amount, step)
            return cash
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
            target, self._proposal = self._proposal, None
            expected_pair, direction, price, quantity, step = target
            actual = amount_to_contract_precision(amount, float(step), ccxt.TICK_SIZE, 1.0)
            if (pair, side, rate, D(str(actual))) != (expected_pair, direction, price, quantity):
                return False
            if order_type != "market" or (current_time.hour, current_time.minute) != (1, 0):
                return False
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
