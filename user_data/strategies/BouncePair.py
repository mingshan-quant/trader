import ccxt, fcntl, json, logging, os, re, time
from hashlib import sha256
from pathlib import Path
from decimal import Decimal
from fractions import Fraction
from urllib.request import urlopen
import pandas as pd
from freqtrade.exchange import amount_to_contract_precision
from datetime import UTC, datetime, timedelta
from freqtrade.strategy import IStrategy, merge_informative_pair, stoploss_from_absolute
from freqtrade.enums import RunMode
AAVE, ETH = "AAVE/USDT:USDT", "ETH/USDT:USDT"  # ETHBreak 只做 ETH，别的标签都只做 AAVE，登记见 #294、#284
IGNITE = {"ETH/USDT:USDT": "ETHUSDT", "BTC/USDT:USDT": "BTCUSDT", "BNB/USDT:USDT": "BNBUSDT"}  # 点燃只做这三个币
class BouncePair(IStrategy):
    timeframe = "1h"
    startup_candle_count = 102
    can_short = True
    stoploss = -0.05
    use_custom_stoploss = True
    minimal_roi = {}
    position_adjustment_enable = False
    def bot_start(self, **kwargs):
        if self.config["runmode"] != RunMode.LIVE: return
        from contextvars import ContextVar
        api = self.dp._exchange._api
        send, fetch = api.fapiPrivatePostOrder, api.session.send
        opening = ContextVar("opening", default=False)
        self._intent = None
        def checked(*a, **kw):
            if not opening.get(): return fetch(*a, **kw)
            gate = os.open(Path(self.config["user_data_dir"]) / "risk", os.O_RDONLY)
            try:
                fcntl.flock(gate, fcntl.LOCK_SH)
                intent, self._intent = self._intent, None
                if not intent or not self._permitted(intent):
                    raise ccxt.InvalidOrder("entry permission expired")
                return fetch(*a, **kw)
            finally: os.close(gate)
        def post(q):
            if q.get("reduceOnly") is True: return send(q)
            token = opening.set(True)
            try: return send(dict(q, maxRetriesOnFailure=0))
            finally: opening.reset(token)
        api.session.send, api.fapiPrivatePostOrder = checked, post
    def _stream(self):
        return self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN)
    def informative_pairs(self):
        pairs = self.dp.current_whitelist()
        return [(ETH, "1d")] * (ETH in pairs) + ([] if self._stream() else [(p, "1m", "mark") for p in pairs])
    def _breakout(self, dataframe):
        # hi20 是最近 20 根已收日线收盘价的最高值。缺一天、不足 20 根，或零点刚收的那根还没取到，就是空的，不开仓。
        # 真缺了一天，原生会先拿前一天的收盘价补一根零成交的，所以没成交的日线也算缺。
        try:
            day = self.dp.get_pair_dataframe(ETH, "1d")[["date", "close", "volume"]].copy()
            day["hi20"] = day.close.rolling(20).max().where((day.date - day.date.shift(19) == timedelta(days=19)) & (day.volume.rolling(20).min() > 0))
            dataframe = merge_informative_pair(dataframe, day[["date", "hi20"]], self.timeframe, "1d", ffill=True)
            fresh = dataframe.date_1d == (dataframe.date + timedelta(hours=1)).dt.floor("D") - timedelta(days=1)
            dataframe["hi20"] = dataframe.hi20_1d.where(fresh)
        except Exception as error:
            logging.getLogger(__name__).warning("ETHBreak 日线读不到，不开仓 %s", type(error).__name__)
            dataframe["hi20"] = float("nan")
        dataframe["entry"] = dataframe["fb"] = False
        return dataframe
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
            bars = {pair: self._taker(symbol, last) for pair, symbol in IGNITE.items()}
            hot = {}
            for pair, b in bars.items():
                share = b.buy / b.quote
                hot[pair] = (b.quote >= 1.5 * b.quote.rolling(168).mean().shift(1)) & (share >= share.rolling(720).quantile(.9).shift(1))
            hot = pd.DataFrame(hot).eq(True)
            many = hot.sum(axis=1) >= 2
            self._lit = last, {p: hot[p] & many & (b.close > b.close.rolling(480).mean()).reindex(hot.index).eq(True) for p, b in bars.items()}
        return self._lit[1]
    def populate_indicators(self, dataframe, metadata):
        if not self._stream():
            mark = self.dp.get_pair_dataframe(metadata["pair"], "1m", "mark")
            self.mark_open = getattr(self, "mark_open", {})
            self.mark_open[metadata["pair"]] = mark.set_index("date").open
        dataframe["lit"] = False
        if metadata.get("pair") in IGNITE:
            try:
                # 「撤下」里有「点燃」才开，和量成本一样，不看名单：原生前视检查会把名单砍成单币，看名单会误报。只跑 ETHBreak 就从「撤下」拿掉它，免得它先占住 ETH 的仓。
                if "点燃" in self.config.get("撤下", {}): dataframe["lit"] = dataframe.date.map(self._ignite(dataframe.date.iloc[-1])[metadata["pair"]]).eq(True)
            except Exception as error: logging.getLogger(__name__).warning("点燃读不到主动买成交额，不开仓 %s", type(error).__name__)
        if metadata.get("pair") == ETH: return self._breakout(dataframe)
        c=dataframe.close
        high=dataframe.high.shift(6).rolling(18).max()
        low=dataframe.low.shift(6).rolling(18).min()
        test=(dataframe.high.rolling(6).max()>high) & c.between(low,high)
        fb=test & (c<c.shift(24)) & (dataframe.date.dt.hour==0) & (dataframe.volume>0)
        r=c.pct_change()
        test=False
        for i in range(12,24):
            test=test|((r.shift(i)==r.rolling(24).min())&(c.rolling(i).max()<(c.shift(i)+dataframe.open.shift(i))/2))
        sp=test & (c<c.shift(24)) & (dataframe.date.dt.hour==0) & (dataframe.volume>0)
        ours=metadata.get("pair") in (None, AAVE)  # 登记时只看过 AAVE
        dataframe['entry']=(fb | sp) & ours
        dataframe['fb']=fb & ours
        return dataframe
    def populate_entry_trend(self, dataframe, metadata):
        dataframe["enter_long"]=0
        dataframe["enter_short"]=dataframe.entry.astype(int)
        dataframe.loc[dataframe.entry, 'enter_tag']='SP02'
        dataframe.loc[dataframe.fb, 'enter_tag']='FailedBounce'
        if metadata.get("pair") in (None, AAVE) and "量成本" in self.config.get("撤下", {}):  # 只为量实付成本：2、6、10、14、18 点各开一次最小仓，避开资金费整点，不赌方向
            dataframe.loc[dataframe.date.dt.hour.isin([1,5,9,13,17]) & (dataframe.volume>0), ['enter_short','enter_tag']]=[1,'量成本']
        if metadata.get("pair") in IGNITE:
            dataframe.loc[dataframe.lit, ['enter_long','enter_tag']]=[1,'点燃']
        if metadata.get("pair") == ETH:
            up=(dataframe.close>dataframe.hi20) & (dataframe.volume>0)
            dataframe.loc[up, 'enter_long']=1
            dataframe.loc[up, 'enter_tag']='ETHBreak'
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
            least = Decimal(str(market["limits"]["cost"]["min"]))
            if pair in IGNITE and mark.is_finite() and mark * Decimal(str(lot)) < least:
                # ETH 一个步长值好几美元，截断后常不够最低名义，多要一个步长。多给半个步长的钱，免得原生再截断时又少一个。
                step = Decimal(str(step))
                lot = Decimal(str(lot)) + step
                stake = float((lot + step / 2) * Decimal(str(current_rate)))
                return stake if mark * lot >= least and stake <= max_stake else 0.0
            if not mark.is_finite() or mark * Decimal(str(lot)) < least:
                return 0.0
            return min_stake
        except Exception:
            return 0.0
    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        # 只管 ETHBreak。进场后已收小时线的最高收盘价涨过 5%，止损才上移，原生只升不降。没涨过，留着原来的 -5%。
        if trade.enter_tag != "ETHBreak": return None
        bars, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        shut = bars.date + timedelta(hours=1)
        hi = bars.close[(shut > trade.date_entry_fill_utc) & (shut <= current_time)].max()
        if not hi >= trade.open_rate * 1.05: return None
        stop = max(trade.open_rate * 1.002, hi * 0.95)
        # 价格已经跌穿新止损，原生换算给 0，等于没设。给一个极小的数，把止损挂在现价上，马上走。
        return stoploss_from_absolute(stop, current_rate, is_short=trade.is_short, leverage=trade.leverage) or 1e-6
    def custom_exit(self, pair, trade, current_time, **kwargs):
        if self._stream() and not trade.has_open_sl_orders:
            if trade.select_order(trade.exit_side, is_open=True):
                return None
            try:
                self.wallets.update()
                if self.wallets.get_owned(pair, trade.base_currency) == 0:
                    return None
            except Exception:
                pass
            return "uncovered"
        t = trade.date_entry_fill_utc
        if trade.enter_tag != "ETHBreak" and t and current_time >= t + timedelta(hours={"量成本": 1, "点燃": 48}.get(trade.enter_tag, 20)): return "elapsed"
    def bot_loop_start(self, current_time, **kwargs):
        if self.config["runmode"] == RunMode.LIVE:
            from freqtrade.persistence import KeyValueStore as K
            for tag in self.config["撤下"]:
                if K.get_value("trial." + tag) is None:  # 旧键带着策略名，换版时把起算时间接过来
                    K.store_value("trial." + tag, K.get_int_value("BouncePair.1." + tag) or int(current_time.timestamp()))
    def _trial(self, tag):
        from freqtrade.persistence import Trade, KeyValueStore as K
        name = tag.split(".")[0]  # 组合里的信号写成 候选号.序号，合在一起算
        rule, start = self.config["撤下"][name], K.get_int_value("trial." + name)
        if not start or not start <= time.time() < start + rule["天"] * 86400:
            return False
        running = 0
        n = 0
        # 按平仓先后累加，没平的排最后。点燃几个币交错拿，先开的可能后平，照开仓先后加会漏掉已经到过的线，停了又开。
        for t in sorted(Trade.get_trades([Trade.enter_tag.startswith(name)]), key=lambda t: (t.close_date_utc or datetime.max.replace(tzinfo=UTC), t.id)):
            if t.enter_tag.split(".")[0] != name:
                continue
            if t.is_open:
                if name == "点燃": continue  # 三个币可以同时拿，同一个币原生只许一仓
                return False
            if not t.nr_of_successful_entries:
                continue
            if name == "量成本":
                # 按核账的实付净额和交易所入场成交额累加，核差在容差内、超差核清都不改这个数。分数不舍入，恰到线也认得出。
                if (net := self._settled(t)) is None: return False
                running += 10000 * Fraction(net) / sum(Fraction(str(o.cost)) for o in t.select_filled_orders(t.entry_side))
            else:
                # 原生已按交易所实付手续费和资金费入账。读不到就抛错，外层拒绝开仓。
                running += 10000 * Decimal(str(t.close_profit_abs)) / (Decimal(str(t.open_rate)) * Decimal(str(t.amount)))
            n += 1
            if running <= rule["基点"] or n >= rule.get("笔", n + 1):
                return False
        return name != "量成本" or self._replayed(start)
    # #284 的中止条件，只管「量成本」开新仓，不管平仓和止损，别的标签不看。防账对不上还接着亏钱。
    # 停了由大将军恢复：修好的 PR 合入，核清原因，再提 PR 在生产配置写 "核清": {"编号": "指纹"}，部署后续剩下的笔数。
    # 编号和指纹照日志里的抄。起算时间和已用笔数不动，证据变了指纹就对不上，要重新核。
    def _cleared(self, key, evidence):
        mark = sha256(evidence).hexdigest()
        if self.config.get("核清", {}).get(key) == mark: return True
        logging.getLogger(__name__).warning("量成本停开，待大将军核清 %s %s", key, mark)
        return False
    def _settled(self, t):
        # 给出这一笔的实付净额，没核过、核差没核清就给 None。
        # 每平一笔，大将军跑 ops.board book，流水.py 把交易所实付净额写进 cost-编号.json。没核过就不开下一笔，核完自动续。
        path = Path(self.config["user_data_dir"]) / "risk" / f"cost-{t.id}.json"
        if not path.exists():
            logging.getLogger(__name__).warning("量成本第 %s 笔还没核账，等大将军跑 ops.board book", t.id)
            return None
        raw = path.read_bytes()
        row = json.loads(raw)
        net, seen = Decimal(row["净额"]), Decimal(row["原生"])
        # 核账时和现在的交易库都要比，重启后原生改了旧账也看得出。
        wrong = {v for v in (seen, Decimal(str(t.close_profit_abs))) if not abs(v - net) <= Decimal("0.0001")}
        return net if not wrong or wrong == {seen} and self._cleared(f"cost-{t.id}", raw) else None
    def _replayed(self, start):
        # 起算以后的每日回放，不分标签，有 1 笔不符就停。报告重跑会被盖掉，提醒不会，两份都看，连起来算指纹。未知和发单慢不算不符。
        root = Path(self.config["user_data_dir"]) / "risk"
        found = {}
        for folder in (root, root / "events"):
            for name in os.listdir(folder):
                if re.fullmatch(r"replay-\d{4}-\d\d-\d\d\.json", name):
                    found.setdefault(name[:-5], {})[folder] = (folder / name).read_bytes()
        for key, files in sorted(found.items()):
            if datetime.fromisoformat(key[7:] + "T23:00+00:00").timestamp() <= start: continue  # 回放的一天到 23 点为止
            wrong = any(r["diff"] not in ("", "denied", "缺钱", "仓满") and not r["diff"].startswith("未知")
                        for r in json.loads(files.get(root, "[]")))
            if root / "events" in files:
                wrong |= int(re.match(r"不符 (\d+) 笔", json.loads(files[root / "events"])["reason"])[1]) > 0
            if wrong and not self._cleared(key, b"".join(files.values())): return False
        return True
    def confirm_trade_entry(self, pair, side, rate, amount, order_type, current_time, **kwargs):
        self._intent = None
        self._intent = (pair, side, current_time, kwargs.get("entry_tag")) if self._permitted(tag=kwargs.get("entry_tag")) else None
        return self._intent is not None
    def _permitted(self, entry=None, tag=None):
        try:
            if not self._stream():
                return self.config["runmode"] in (RunMode.BACKTEST, RunMode.HYPEROPT, RunMode.UTIL_NO_EXCHANGE)
            if self.config["runmode"] == RunMode.LIVE and not self._trial(entry[3] if entry else tag): return False
            root = Path(self.config["user_data_dir"]) / "risk"
            with (root / ".writer").open("rb") as owner:
                try:
                    fcntl.flock(owner, fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    expires, reason = int(owner.read()), None
                    if entry is not None and expires >= time.time():
                        self.lock_pair(entry[0], entry[2] + timedelta(seconds=60), side=entry[1],
                                       reason=(reason := "entry " + os.urandom(8).hex()))
                    if expires >= time.time() and not (root / "halt").exists() and not (root / "continuity").exists(): return True
                    if reason: self.unlock_reason(reason)  # 还没调用发送。原生解掉全部同原因锁，原因唯一才只解本次新锁。
        except Exception: return False  # 原生回调异常默认允许，明确拒绝。
        return False
