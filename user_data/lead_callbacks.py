"""远价挂单的共用回调。FreqAI 不参加主规则。"""
from datetime import UTC, datetime, timedelta
from decimal import Decimal
import json
import math
import logging
from mmap import ACCESS_READ, mmap
from pathlib import Path

import numpy as np
import pandas as pd
from ccxt import TICK_SIZE
from freqtrade.exchange.exchange_utils import amount_to_contract_precision
from freqtrade.persistence import KeyValueStore
from freqtrade.strategy import stoploss_from_absolute

from user_data.lead_signal import LEVERAGE, exits, features, minimum, quote


class LeadCallbacks:
    timeframe = "1m"
    replay_quote = staticmethod(quote)
    replay_exits = staticmethod(exits)

    def init_lead(self):
        self.weight, self.requotes = (0, 0), {}
        self.recorded = {}
        self.sent = []
        self.requests = []
        self.requests_loaded, self.entry_request = False, None
        self.skipped = {}
        self.quotes = {}
        self.book_events = {}
        self.sizing_intent = self.size_record = None
        self.pair_counts, self.replace_from = {}, {}
        self.before_upgrade = None

    def skip(self, pair, reason, at=None, **record):
        at = at or datetime.now(UTC)
        minute = at.replace(second=0, microsecond=0)
        if self.skipped.get(pair) == (minute, reason):
            return False
        self.skipped[pair] = (minute, reason)
        try:
            with (Path(self.config["user_data_dir"]) / "lead_skips.jsonl").open("a") as stream:
                print(json.dumps(dict(record, time=at.isoformat(), pair=pair, reason=reason),
                                 allow_nan=False, ensure_ascii=False), file=stream)
        except (OSError, ValueError, TypeError):
            logging.getLogger(__name__).warning("%s %s，跳过记录未写入", pair, reason)
        return False

    def informative_pairs(self):
        return [(p, self.timeframe, "mark") for p in self.dp.current_whitelist()]

    def feature_engineering_expand_basic(self, dataframe, metadata, **kwargs):
        close = dataframe.close
        dataframe["%-ret"] = close.pct_change()
        dataframe["%-trend"] = close.pct_change(15)
        dataframe["%-range"] = (dataframe.high - dataframe.low) / close
        dataframe["%-deviation"] = close / close.rolling(60).mean() - 1
        dataframe["%-volume"] = np.log1p(dataframe.volume)
        return dataframe

    def set_freqai_targets(self, dataframe, metadata, **kwargs):
        """未来 4 小时先穿哪边、穿后到期反弹幅度、最大偏离。未到期不进训练集。"""
        horizon = 240
        cols = ["&-first", "&-rebound", "&-distance"]
        dataframe[cols] = np.nan
        n = len(dataframe) - horizon
        if n <= 0:
            return dataframe
        ref = features(dataframe.set_index("date").close).iloc[:n]
        base, sig = ref["mean"].to_numpy(), ref.sigma.to_numpy()

        def excursion(series, sign):
            future = np.lib.stride_tricks.sliding_window_view(series.to_numpy()[1:], horizon)
            distance = sign * (future / base[:, None] - 1)
            hit = distance >= 3 * sig[:, None]
            return np.where(hit.any(axis=1), hit.argmax(axis=1), horizon), distance.max(axis=1)

        up, high = excursion(dataframe.high, 1)
        down, low = excursion(dataframe.low, -1)
        first = np.sign(down - up)  # 先上为正；同分钟无法分先后或都未到为零
        end = dataframe.close.to_numpy()[horizon:]
        rebound = -first * (end / (base * (1 + first * 3 * sig)) - 1)
        y = np.column_stack((first, rebound, np.maximum(high, low)))
        y[~np.isfinite(sig)] = np.nan
        dataframe.loc[dataframe.index[:n], cols] = y
        return dataframe

    def populate_indicators(self, dataframe, metadata):
        try:
            dataframe = self.freqai.start(dataframe.copy(), metadata, self)
        except Exception as exc:
            # 预测只记分，不用上一次的预测冒充本分钟的结果。
            dataframe["do_predict"] = 0
            dataframe["score_error"] = type(exc).__name__
        pair = metadata["pair"]
        five = self.dp.get_pair_dataframe(pair=pair, timeframe="5m")
        # 交易缓存约千根，半衰期就有 864 根。用 FreqAI 已加载的更早部分，不重复拼接。
        if drawer := getattr(self.freqai, "dd", None):
            with drawer.history_lock:
                history = drawer.historic_data.get(pair, {}).get("5m")
                if history is not None and not five.empty:
                    five = pd.concat([history[history.date < five.date.iloc[0]], five], ignore_index=True)
        five = five.drop_duplicates("date", keep="last").sort_values("date")
        try:
            ref = features(dataframe.set_index("date").close, five.set_index("date").close)
        except (KeyError, ValueError, TypeError):
            dataframe[["mean", "sigma", "change"]] = np.nan
            self.skip(pair, "行情时间或价格不完整")
            return dataframe
        dataframe[ref.columns] = ref.to_numpy()
        if self._stream() and not dataframe.empty:
            row = dataframe.iloc[-1]
            if self.recorded.get(pair) != row.date and row.sigma > 0:
                tick = self.tick(pair)
                side, price = quote(row["mean"], row.sigma, row.change, tick=tick)
                score, reason = self.prediction(row)
                record = dict(time=datetime.now(UTC).isoformat(), pair=pair, decision=row.date.isoformat(),
                              mean=float(row["mean"]), sigma=float(row.sigma), change=float(row.change),
                              tick=tick, side=side, price=price, score=score, score_reason=row.get("score_error", reason))
                try:
                    with (Path(self.config["user_data_dir"]) / "lead_quotes.jsonl").open("a") as stream:
                        print(json.dumps(record, allow_nan=False), file=stream)
                    self.recorded[pair] = row.date
                except (OSError, ValueError):
                    self.skip(pair, "分钟报价未写入")
        return dataframe

    def populate_entry_trend(self, dataframe, metadata):
        ready = dataframe.sigma.gt(0) & dataframe["mean"].gt(0)
        dataframe["enter_long"] = (ready & dataframe.change.lt(0)).astype(int)
        dataframe["enter_short"] = (ready & dataframe.change.gt(0)).astype(int)
        return dataframe

    def populate_exit_trend(self, dataframe, metadata):
        dataframe[["exit_long", "exit_short"]] = 0
        return dataframe

    def leverage(self, pair, max_leverage, **kwargs):
        return min(max_leverage, LEVERAGE)

    def custom_stake_amount(self, pair, leverage, min_stake, max_stake, current_rate=None,
                            current_time=None, **kwargs):
        self.size_record = None
        if leverage != LEVERAGE:
            return 0.
        if self.config.get("按权益定金额") is not True:
            return min_stake if min_stake and min_stake <= max_stake else 0.
        try:
            from ops.risk.notional import quantity
            market = self.dp.market(pair)
            rules, step = market["limits"], market["precision"]["amount"]
            entry = json.loads((Path(self.config["user_data_dir"]) / "risk/.guard-entry.json").read_bytes())
            cap = [rules["cost"].get("max"), Decimal(str(max_stake)) * LEVERAGE]
            if "带单名义上限" in self.config:
                cap.append(self.config["带单名义上限"][pair])
            maximum = min(Decimal(str(x)) for x in cap if x is not None)
            spec = dict(equity=entry["equity"], n=self.config["max_open_trades"],
                        min_qty=rules["amount"]["min"], min_notional=rules["cost"]["min"],
                        max_qty=rules["amount"].get("max"), max_notional=str(maximum) if maximum.is_finite() else None)
            qty = quantity(price=current_rate, step=step, **spec)
            if not qty:
                self.skip(pair, "金额达不到交易所下限", current_time)
                return 0.
            # 原生先用浮点除法还原数量再向下截断。只修正尾数，最终档位必须等于统一计算的数量。
            stake = float(Decimal(str(float(qty))) * Decimal(str(current_rate)) / LEVERAGE)
            for _ in range(4):
                actual = self.sizing(market, current_rate, stake/current_rate*LEVERAGE)["amount"]
                if actual >= float(qty):
                    break
                stake = math.nextafter(stake, math.inf)
            if actual != float(qty) or not (min_stake or 0) <= stake <= max_stake:
                self.skip(pair, "保证金或数量不符", current_time)
                return 0.
            self.size_record = pair, current_rate, actual, spec
            return stake
        except Exception as exc:
            self.skip(pair, "核算金额 " + type(exc).__name__, current_time)
            return 0.

    def tick(self, pair):
        return self.dp.market(pair)["precision"]["price"]

    def decision(self, pair, previous=None):
        frame, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
        row = frame.iloc[-1]
        direction, limit = quote(row["mean"], row.sigma, row.change, previous or self.replace_from.get(pair), self.tick(pair))
        return row, direction, limit

    def _previous_counts(self, bucket):
        # 首次换版只扫一次旧回执。同一币同一单只算一次，已有实发计数时不叠加。
        orders = {}
        path = Path(self.config["user_data_dir"]) / "lead_orders.jsonl"
        if path.is_file():
            with path.open("rb") as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                        if int(datetime.fromisoformat(row["time"]).timestamp()) // 600 == bucket:
                            orders.setdefault(row["pair"], set()).add(row["order_id"])
                    except (KeyError, TypeError, ValueError):
                        continue
        return {pair: bucket*10 + min(8, len(ids)) for pair, ids in orders.items()}

    def pair_slot(self, pair, current_time, *, consume=False):
        # 只在实发入场请求时记一张，拒绝、无回音也算。整十分钟按交易所时钟分桶。
        bucket = int(current_time.timestamp()) // 600
        key = "entry.count." + pair
        live = self.config.get("dry_run") is False
        try:
            if pair not in self.pair_counts:
                count = KeyValueStore.get_value(key) if live else 0
                if count is None:
                    if self.before_upgrade is None:
                        self.before_upgrade = self._previous_counts(bucket)
                    count = self.before_upgrade.get(pair, 0)
                self.pair_counts[pair] = count
            previous, used = divmod(self.pair_counts[pair], 10)
            if previous > bucket:
                return False
            used = used if previous == bucket else 0
            if used >= 8:
                return False
            if consume:
                count = bucket*10 + used + 1
                if live:
                    KeyValueStore.store_value(key, count)
                    self.entry_request = current_time, pair
                self.pair_counts[pair] = count
            return True
        except Exception as exc:
            return self.skip(pair, "核发单次数 " + type(exc).__name__, current_time)

    def _resume_requests(self, path, now):
        # 重启只倒读本档与上一日档末尾，同一微秒的多张也各算一次。
        previous = max(path.parent.glob("lead_requests.????-??-??.jsonl"), default=None)
        for source in (previous, path):
            if not source or not source.is_file():
                continue
            with source.open("rb") as stream:
                if not stream.seek(0, 2):
                    continue
                with mmap(stream.fileno(), 0, access=ACCESS_READ) as data:
                    end = len(data)
                    while end:
                        start = data.rfind(b"\n", 0, end-1) + 1
                        try:
                            stamp = datetime.fromisoformat(json.loads(data[start:end])["time"])
                            if now - stamp >= timedelta(seconds=10):
                                break
                            self.requests.append(stamp)
                        except (KeyError, TypeError, ValueError):
                            pass
                        end = start

    def request_slot(self, current_time, *, consume=False):
        # 合并计入开仓、撤换、止盈及止损请求。最多使用 16 格发非紧急请求，退出只记数。
        folder = self.config.get("user_data_dir")
        live = folder and self.config.get("dry_run") is False and self.config.get("runmode") == "live"
        if live:
            path = Path(folder) / "lead_requests.jsonl"
            if not self.requests_loaded:
                self.requests_loaded = True
                try:
                    self._resume_requests(path, current_time)
                except (OSError, ValueError):
                    logging.getLogger(__name__).warning("请求记录未能恢复")
        entry = live and consume and self.entry_request and self.entry_request[0] is current_time
        if entry:
            current_time = datetime.now(UTC)  # 单币次数已写库，取发送前的时刻。
        self.requests = [t for t in self.requests if current_time - t < timedelta(seconds=10)]
        free = len(self.requests) < 16
        if consume:
            self.requests.append(current_time)
            if live:
                row = dict(time=current_time.astimezone(UTC).isoformat(), count_10s=len(self.requests))
                if entry:
                    row["entry_pair"] = self.entry_request[1]
                    self.entry_request = None
                try:
                    with path.open("a") as stream:
                        stream.write(json.dumps(row) + "\n")
                except (OSError, ValueError, TypeError):
                    logging.getLogger(__name__).warning("请求记录未能写入")
        return free

    def due(self, pair, current_time):
        # 将 40 币的换单分散到一分钟内。积压只放行本轮能处理的开仓单，不挡出场。
        pairs = self.dp.current_whitelist()
        return (pair in pairs and current_time.second >= pairs.index(pair) * 54 / len(pairs)
                and self.request_slot(current_time))

    def weight_room(self, pair, *, replace=False, send=False):
        # 只取同一出口已有回执。交易所分钟内只向上修正，给同拍晚到的回执预记本单。
        samples = [self.weight]
        orders = 0
        try:
            data = json.loads((Path(self.config["user_data_dir"]) / "risk/.guard-beat").read_bytes())["data"]
            stamp, meter = data["balance"]["meter"]
            samples.append((int(stamp), int(meter["x-mbx-used-weight-1m"])))
            orders = len(data.get("orders", []))
        except (OSError, KeyError, TypeError, ValueError): pass
        try:
            if latest := self._exit_read(meter=True): samples.append(latest)
        except (AttributeError, KeyError, TypeError, ValueError, OverflowError): pass
        stamp = max(samples)[0]
        if not stamp: return True
        minute, elapsed = divmod(stamp, 60000)
        used = max(n for t, n in samples if t // 60000 == minute)
        left = 60000 - elapsed
        # 守护每 6 秒 122，原生每 5 秒每币查单 1，另留一次整批撤单或至少一拍撤平。
        reserve = 122 * math.ceil(left / 6000) + len(self.dp.current_whitelist()) * math.ceil(left / 5000)
        # 先撤后挂。同轮要换的各留一份新挂用量，下一轮全按最新读数算。
        loop = getattr(self, "_loop_at", None)
        self.requotes = {p: t for p, t in self.requotes.items() if t == loop}
        reserve += max(122, 13 * orders) + 26 * len(self.requotes.keys() - {pair})
        self.weight = stamp, used
        if used + (42 if replace else 26) + reserve > 2400: return False
        if replace:
            self.weight = stamp, used + 16
            self.requotes[pair] = loop
        elif send:
            self.weight = stamp, used + 26
            self.requotes.pop(pair, None)
        return True

    def get_entry_signal(self, pair, timeframe, dataframe):
        # 原生先撤再挂。弱反向时，重挂仍取撤前一侧，不能丢掉原方向。
        if pair in self.replace_from and not dataframe.empty:
            row = dataframe.iloc[-1]
            if abs(row.change) < .25 * row.sigma and row["mean"] > 0:
                side = self.replace_from[pair][0]
                dataframe = dataframe.tail(1).assign(enter_long=int(side == 1), enter_short=int(side == -1))
            else:
                self.replace_from.pop(pair)
        signal, tag = super().get_entry_signal(pair, timeframe, dataframe)
        # 原生见信号就刷新余额和持仓。先读许可，不占决定锁，发单前仍复核。
        if signal and tag == "LeadLimit" and self._stream():
            now = datetime.now(UTC)
            if not self.due(pair, now) or not self._permitted(tag=tag, pair=pair, at=now):
                return None, None
            if not self.pair_slot(pair, now):
                self.skip(pair, "本币本段入场已满", now)
                return None, None
            if KeyValueStore.get_value("pending.entry." + pair):
                self.skip(pair, "委托待核", now)
                return None, None
            # 两次钱包同步 20、两次盘口最多 4、逐仓和杠杆 2。发单前再核、只记一次。
            if not self.weight_room(pair):
                self.skip(pair, "入场等待请求额度", now)
                return None, None
            # 只看本拍缓存。缺标记价时尚未询价，下一拍仍能用同一分钟的信号。
            try:
                row, market = dataframe.iloc[-1], self.dp.market(pair)
                limits = self.price_limits(pair, market, row, signal)
                if "mark" in limits and limits["mark"] is None:
                    self.skip(pair, "同分钟标记价缺失", now, side=signal, decision=row.date.isoformat(),
                              price=self.decision(pair)[2], native_price=None, limits=limits,
                              mean=float(row["mean"]), change=float(row.change), sigma=float(row.sigma),
                              tick=self.tick(pair), step=market["precision"]["amount"])
                    return None, None
            except Exception as exc:
                self.skip(pair, "入场核对 " + type(exc).__name__, now)
                return None, None
        return signal, tag

    def custom_entry_price(self, pair, proposed_rate, **kwargs):
        return self.decision(pair)[2]

    @staticmethod
    def sizing(market, price, amount):
        # Freqtrade 初始止损 -1 时保留 50% 名义金额。记录原生最小量与交易所最低量之差。
        step = market["precision"]["amount"]
        limits = market["limits"]
        qty = amount_to_contract_precision(amount, step, TICK_SIZE, market["contractSize"])
        floor = minimum(price, step, limits["amount"]["min"], limits["cost"]["min"])
        return dict(amount=qty, exchange_minimum=floor, difference=float(Decimal(str(qty)) - Decimal(str(floor))))

    @staticmethod
    def prediction(row):
        try:
            mask = float(row["do_predict"])
            if mask != 1:
                reasons = {0: "预热中或预测无效", 2: "模型过期"}
                return None, f"{reasons.get(mask, '预测不可用')} do_predict={mask:g}"
            score = {k: float(row["&-" + k]) for k in ("first", "distance", "rebound")}
        except (KeyError, ValueError, TypeError):
            return None, "缺少预测值"
        return (score, None) if all(map(math.isfinite, score.values())) else (None, "预测值非有限")

    def price_limits(self, pair, market, row, side):
        # 币安 U 本位 PERCENT_PRICE 对买单只限上界、卖单只限下界。
        # 用同一根已收完的标记价模拟，不能当成下单瞬间的交易所回执。
        limits = dict(market["limits"].get("price") or {})
        if any(limits.get(k) is None for k in ("min", "max")):
            return limits
        for rule in market["info"]["filters"]:
            if rule["filterType"] == "PERCENT_PRICE":
                mark = self.dp.get_pair_dataframe(pair, self.timeframe, candle_type="mark")
                limits.update(mark=None, multiplierUp=float(rule["multiplierUp"]),
                              multiplierDown=float(rule["multiplierDown"]))
                if not mark.empty and mark.date.iloc[-1] == row.date:
                    value = float(mark.close.iloc[-1])
                    if value > 0 and math.isfinite(value):
                        limits["mark"] = value
                        if side == "long":
                            limits["max"] = min(limits["max"], value * limits["multiplierUp"])
                        else:
                            limits["min"] = max(limits["min"], value * limits["multiplierDown"])
        return limits

    def stale(self, pair, current_time, row=None):
        if row is None:
            data, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            if data.empty:
                self.skip(pair, "行情缺失", current_time)
                return True
            row = data.iloc[-1]
        # 一分钟线用开盘时刻标记，收盘才是本次决策的行情事件。
        closed = row.date + timedelta(minutes=1)
        candle, observed = self.book_events.get(pair, (None, None))
        if candle is not None and row.date < candle:
            self.skip(pair, "行情时间倒退", current_time)
            return True
        latest = max(closed, observed) if candle == row.date else closed
        if current_time - latest > timedelta(seconds=180):
            self.skip(pair, "行情超过180秒", current_time)
            return True
        return False

    def passive(self, pair, direction, price, row, current_time):
        if self.stale(pair, current_time, row):
            return False
        if not direction * (price - float(row.close)) < 0:
            return self.skip(pair, "报价越过上一分钟收盘", current_time)
        book = self.dp.orderbook(pair, 1)
        other = float(book["asks" if direction > 0 else "bids"][0][0])
        if not (math.isfinite(other) and other > 0 and direction * (price - other) < 0):
            return self.skip(pair, "报价触及对手盘", current_time)
        # 实时盘口也是行情事件。读缓存、轮询旧 K 线都不能刷新这个时刻。
        stamp = book.get("timestamp")
        self.book_events[pair] = row.date, (datetime.fromtimestamp(stamp/1000, UTC) if stamp else current_time)
        return True

    def confirm_trade_entry(self, pair, side, rate, amount, order_type, current_time, **kwargs):
        if not self.due(pair, current_time) or order_type != "limit":
            return False
        if not self.pair_slot(pair, current_time):
            return self.skip(pair, "本币本段入场已满", current_time)
        row, direction, price = self.decision(pair)
        if direction != (1 if side == "long" else -1):
            return False
        market = self.dp.market(pair)
        limits = self.price_limits(pair, market, row, side)
        record = dict(time=current_time.isoformat(), pair=pair, side=side, price=price,
                      decision=row.date.isoformat(), mean=float(row["mean"]), change=float(row.change),
                      tick=self.tick(pair), step=market["precision"]["amount"],
                      native_price=rate, sigma=row.sigma, limits=limits)
        folder = Path(self.config["user_data_dir"])
        reason = None
        if any(limits.get(k) is None for k in ("min", "max")):
            reason = "价格上下限缺失"
        elif "mark" in limits and limits["mark"] is None:
            reason = "同分钟标记价缺失"
        elif not limits["min"] <= price <= limits["max"]:
            reason = "超出交易所模拟价格范围"
        elif rate != price:
            reason = "custom_price_max_distance_ratio"
        if reason:
            return self.skip(reason=reason, at=current_time, **record)
        if self._stream() and not self.weight_room(pair, send=True):
            return self.skip(pair, "入场等待请求额度", current_time)
        if self._stream() and self.wallets is not None and not self.passive(pair, direction, price, row, current_time):
            return False
        planned = self.sizing(market, price, amount)
        if pair in self.replace_from:
            record["previous"] = self.replace_from[pair]
        if self.config.get("按权益定金额") is True:
            size, self.size_record = self.size_record, None
            if not size or size[:3] != (pair, price, planned["amount"]):
                return self.skip(pair, "数量和预算不符", current_time)
            record["sizing"] = size[3]
        else:
            self.sent = [t for t in self.sent if current_time - t < timedelta(seconds=10)]
            if len(self.sent) >= 8:
                return False
            self.sent.append(current_time)
        score, missing = self.prediction(row)
        if missing and row.get("score_error"):
            missing = row["score_error"]
        record.update(score=score, score_reason=missing, **planned)
        try:
            with (folder / "lead_scores.jsonl").open("a") as stream:
                print(json.dumps(record, allow_nan=False), file=stream)
        except (OSError, ValueError, TypeError):
            return self.skip(pair, "打分记录未写入", current_time)
        self.quotes[pair] = record
        return True

    def accepted(self, trade):
        # 只关联 Freqtrade 已入库的同方向订单，未收到受理回执的报价留在单独的评分文件。
        self.replace_from.pop(trade.pair, None)
        record = self.quotes.pop(trade.pair, None)
        if not record:
            return
        order = next((o for o in reversed(trade.orders) if o.ft_order_side == trade.entry_side), None)
        if (not order or not order.order_id or order.safe_amount != record["amount"]
                or order.ft_price != record["price"] or trade.trade_direction != record["side"]):
            return
        with (Path(self.config["user_data_dir"]) / "lead_orders.jsonl").open("a") as stream:
            print(json.dumps(dict(record, order_id=order.order_id, trade_id=trade.id),
                             allow_nan=False), file=stream)

    def adjust_order_price(self, pair, order, side, current_order_rate, is_entry, current_time, **kwargs):
        if not is_entry:
            return current_order_rate
        if order.safe_filled:
            return None
        if not self.due(pair, current_time):
            return current_order_rate
        old = (1 if side == "long" else -1, current_order_rate)
        row, direction, limit = self.decision(pair, old)
        if (direction, limit) == old:
            return current_order_rate
        since = getattr(order, "order_date_utc", None)
        # 不改原单时无需询价。新报价不合格，也不能用它撤掉仍在簿的同向单。
        same = direction == old[0]
        if not direction or (same and (
                (since and current_time - since < timedelta(minutes=3)) or not self.pair_slot(pair, current_time))):
            return current_order_rate
        if self._stream() and self.wallets is not None:
            if same and not self.weight_room(pair, replace=True):
                return current_order_rate
            if not self.passive(pair, direction, limit, row, current_time):
                return current_order_rate if same else None
        # 只有价格或方向变化才撤，重挂时按当时的权益重新算金额。
        if direction == old[0] and abs(row.change) < .25 * row.sigma:
            self.replace_from[pair] = old
        return None

    def order_filled(self, pair, trade, order, current_time, **kwargs):
        if order.ft_order_side == trade.entry_side and order.safe_filled:
            if trade.get_custom_data("sigma") is not None:
                return
            frame, _ = self.dp.get_analyzed_dataframe(pair, self.timeframe)
            at = order.order_filled_utc or current_time
            known = frame.loc[frame.date + timedelta(minutes=1) <= at, "sigma"]
            if not known.empty and math.isfinite(known.iloc[-1]) and known.iloc[-1] > 0:
                trade.set_custom_data("sigma", float(known.iloc[-1]))

    def levels(self, pair, trade):
        return exits(-1 if trade.is_short else 1, trade.open_rate, trade.get_custom_data("sigma"),
                     trade.liquidation_price, self.tick(pair))

    def custom_stoploss(self, pair, trade, current_time, current_rate, current_profit,
                        after_fill=False, **kwargs):
        if not trade.get_custom_data("sigma") or not trade.liquidation_price:
            return None
        _, stop = self.levels(pair, trade)
        # 原生把距离换回价格后再向仓内取整。反算前补半个价位，避免 107.6 变成 107.59。
        adjustment = self.tick(pair) * (.5 if trade.is_short else -.5)
        return stoploss_from_absolute(stop + adjustment, current_rate,
                                      is_short=trade.is_short, leverage=trade.leverage)

    def check_entry_timeout(self, pair, trade, order, current_time, **kwargs):
        return bool(order and order.safe_filled > 0)

    def check_exit_timeout(self, pair, trade, order, current_time, **kwargs):
        # Freqtrade 撤销止盈后执行 emergency_exit，市价只减仓。
        opened = trade.date_entry_fill_utc or trade.open_date_utc
        return current_time >= opened + timedelta(hours=4)

    def custom_exit(self, pair, trade, current_time, current_rate=None, current_profit=0., **kwargs):
        if trade.has_open_orders:
            return False
        if self.check_exit_timeout(pair, trade, None, current_time):
            return "expiry"
        if not trade.get_custom_data("sigma") or not trade.liquidation_price:
            return "no_sigma"
        try:
            self.levels(pair, trade)
        except ValueError:
            return "invalid_levels"
        if not any(o.safe_remaining >= trade.amount for o in trade.open_sl_orders):
            return False
        return "target"

    def custom_exit_price(self, pair, trade, current_time, proposed_rate, **kwargs):
        if (kwargs.get("exit_tag", "target") != "target"
                or self.check_exit_timeout(pair, trade, None, current_time)):
            return proposed_rate
        return self.levels(pair, trade)[0]
