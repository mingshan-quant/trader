import ccxt
from decimal import Decimal
from freqtrade.exchange import amount_to_contract_precision
from datetime import timedelta
from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode

class CP01(IStrategy):
    timeframe = "1h"
    startup_candle_count = 746
    can_short = True
    stoploss = -0.05
    minimal_roi = {}
    position_adjustment_enable = False

    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)

    raw=False
    def informative_pairs(self):
        pairs=self.dp.current_whitelist()
        return [(k, "1h") for k in pairs]+([] if self._stream() else [(k, "1m", "mark") for k in pairs])

    def populate_indicators(self,frame,metadata):
        import pandas as pd
        if not self._stream():
            self.mark_open=getattr(self,"mark_open",{})
            self.mark_open[metadata["pair"]]=self.dp.get_pair_dataframe(metadata["pair"],"1m","mark").set_index("date").open
        import numpy as np
        ranks, dirs={},{}
        for k in self.dp.current_whitelist():
            h=self.dp.get_pair_dataframe(k,"1h").set_index("date").reindex(frame.date)
            c=h.close.shift()
            tr=np.maximum(h.high,c)-np.minimum(h.low,c)
            atr=tr.rolling(24).mean().shift()
            pct=atr.rolling(720).rank(pct=True)
            up=h.close>h.high.shift().rolling(24).max()+0.5*atr
            dn=h.close<h.low.shift().rolling(24).min()-0.5*atr
            ranks[k]=pct.where(h.volume>0).to_numpy()
            dirs[k]=up.astype(int).sub(dn.astype(int)).to_numpy()
        rank=pd.DataFrame(ranks,index=frame.index)
        side=pd.DataFrame(dirs,index=frame.index)
        ok=(rank.ge(.4)&rank.le(.8)) if self.raw else rank.le(.2)
        choice=rank.where(ok&side.ne(0)).fillna(2)
        top=choice.idxmin(axis=1)
        k=metadata["pair"]
        frame["movement"]=side[k].where(rank.notna().all(axis=1)&choice[k].le(1)&top.eq(k),0)
        return frame

    def populate_entry_trend(self,frame,metadata):
        frame["enter_short"]=(frame.movement<0).astype(int)
        frame["enter_long"]=(frame.movement>0).astype(int)
        return frame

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
        if t and current_time >= t + timedelta(hours=8):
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

class MidCP01(CP01):
    raw=True
