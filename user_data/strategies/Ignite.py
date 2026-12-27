"""点燃独验。ETH 参与三币表决，只在 BTC、BNB 开多。"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from urllib.request import urlopen

import ccxt
import pandas as pd
from freqtrade.enums import RunMode
from freqtrade.exchange import amount_to_contract_precision
from freqtrade.strategy import IStrategy


IGNITE = {"ETH/USDT:USDT": "ETHUSDT", "BTC/USDT:USDT": "BTCUSDT", "BNB/USDT:USDT": "BNBUSDT"}
TRADE = ("BTC/USDT:USDT", "BNB/USDT:USDT")


class Ignite(IStrategy):
    timeframe = "1h"
    startup_candle_count = 102
    stoploss = -0.05
    minimal_roi = {}

    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)

    def _taker(self, symbol, last):
        # 原生行情没有主动买成交额。实盘读币安公开小时线，回测读 datadir/taker 下的同名文件。
        if self._stream():
            with urlopen(f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval=1h&limit=1000", timeout=5) as reply:
                rows = [(int(r[0]), float(r[4]), float(r[7]), float(r[10])) for r in json.load(reply)]
            bars = pd.DataFrame(rows, columns=["date", "close", "quote", "buy"])
            bars["date"] = pd.to_datetime(bars.date, unit="ms", utc=True)
        else:
            bars = pd.read_feather(Path(self.config["datadir"]) / "taker" / f"{symbol}-1h.feather")
        bars = bars[bars.date <= last].set_index("date").asfreq("h")  # 没收线的去掉，缺的小时留空，算不出信号
        if bars.index[-1] != last: raise ValueError(symbol)
        return bars

    def _ignite(self, last):
        # 三个币一起算，每小时只算一次。返回每个币每根该不该开多。
        if getattr(self, "_lit", (None,))[0] != last:
            self._lit = last, {}  # 这次读不到，这一小时就不再问，免得三个币各等一次超时，拖慢平仓
            bars = dict(zip(IGNITE, self._each(lambda s: self._taker(s, last), list(IGNITE.values()))))
            hot = {}
            for pair, b in bars.items():
                share = b.buy / b.quote
                hot[pair] = (b.quote >= 1.5 * b.quote.rolling(168).mean().shift(1)) & (share >= share.rolling(720).quantile(.9).shift(1))
            hot = pd.DataFrame(hot).eq(True)
            many = hot.sum(axis=1) >= 2
            self._lit = last, {p: hot[p] & many & (b.close > b.close.rolling(480).mean()).reindex(hot.index).eq(True) for p, b in bars.items()}
        return self._lit[1]

    def _each(self, work, items):
        # 八个一起问，十六个一批，停机时最多等完手上这批。有一个出错就往外抛，前面取到的留着。
        for i in range(0, len(items), 16):
            with ThreadPoolExecutor(8) as pool: yield from pool.map(work, items[i:i + 16])

    def informative_pairs(self):
        return [] if self._stream() else [(p, "1m", "mark") for p in self.dp.current_whitelist()]

    def populate_indicators(self, dataframe, metadata):
        pair = metadata["pair"]
        dataframe["lit"] = False
        if pair in TRADE:
            if not self._stream():
                mark = self.dp.get_pair_dataframe(pair, "1m", "mark")
                self.mark_open = getattr(self, "mark_open", {})
                self.mark_open[pair] = mark.set_index("date").open
            signals = self._ignite(dataframe.date.iloc[-1])
            dataframe["lit"] = dataframe.date.map(signals[pair]).eq(True)
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"] = 0
        if metadata["pair"] in TRADE:
            dataframe.loc[dataframe.lit, ["enter_long", "enter_tag"]] = [1, "点燃"]
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        dataframe["exit_long"] = 0
        return dataframe

    def custom_stake_amount(self, pair, current_time, current_rate, min_stake, max_stake,
                            leverage, side, **kwargs):
        try:
            if pair not in TRADE or pair not in self.dp.current_whitelist() or leverage != 1 or not (0 < min_stake <= max_stake):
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
            least = Decimal(str(market["limits"]["cost"]["min"]))
            if mark.is_finite() and mark * Decimal(str(lot)) < least:
                # 一个步长可能值好几美元，截断后常不够最低名义，多要一个步长。多给半个步长的钱，免得原生再截断时又少一个。
                step = Decimal(str(step))
                lot = Decimal(str(lot)) + step
                min_stake = float((lot + step / 2) * Decimal(str(current_rate)))
                if not (mark * lot >= least and min_stake <= max_stake): return 0.0
            elif not mark.is_finite() or mark * Decimal(str(lot)) < least:
                return 0.0
            return min_stake
        except Exception:
            return 0.0

    def custom_exit(self, pair, trade, current_time, **kwargs):
        t = trade.date_entry_fill_utc
        if t and current_time >= t + timedelta(hours=48):
            return "elapsed"
