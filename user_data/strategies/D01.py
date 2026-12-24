"""盘口深度三条信号合成一份，规格照 挑.txt 的「能送 吃单 跑满D」，信号代码和 screen.py native 生成的三份逐字相同：
474_4_3_0_0_0_0_0_2 托压小时顺·价背离·追踪回撤，看24拿8小时，全部只空
490_3_4_0_0_3_1_1_1 跌时补买顺·回落·止盈止损，看336拿24小时，前五只多
398_2_3_0_0_4_1_1_2 薄冰顺·穿越·追踪回撤，看672拿24小时，前五只空
每笔等额。同一个币同时只拿一仓，同一刻撞上了按上面的次序，先到先得。"""
import concurrent.futures as cf, io, time, types, zipfile
import numpy as np, pandas as pd, requests
from freqtrade.enums import RunMode
from freqtrade.strategy import IStrategy


def roll(x, n):
    return x.rolling(n, min_periods=n)


def aliases(coin):
    return [(coin, 1)] + [(coin.removeprefix(str(k)), k) for k in (1000000, 1000) if coin.startswith(str(k))]


def recent_gap(x, pool):
    return (pool & x.isna() & x.notna().shift().rolling(72, min_periods=1).max().eq(1)).any(axis=1).values


def basis(g, rank):
    g = g.copy()
    day = rank.index.floor("D")
    for k in g.keys() & set("iwxsqyzda"):
        v = g[k].where(g[k] > 0)
        if k == "s":
            v = v.where((v / g["c"] - 1).abs() <= .2)
        # 只看此前完整的在池日。首次有料前和全市场缺失日不进分母，后来缺失不能抹去早先信号。
        has = v.notna().groupby(day).any()
        want = has.cummax() & (rank <= 20).groupby(day).first()
        missing = (~has).where(want).where(has.any(axis=1), axis=0).rolling(30,min_periods=1).mean().shift()
        g[k] = (v.ffill(limit=3) if k in "iwxda" else v).mask(missing.ge(.2).reindex(day).set_axis(rank.index))
    p = types.SimpleNamespace(**g, r=np.log(g["c"]).diff(), rank=rank.clip(upper=21), pool=rank <= 20, hour=g["c"].index.hour)
    p.m = p.r.where(p.pool).mean(axis=1)
    p.t = p.v * p.c
    p.fr = p.f.ffill()
    p.wide = p.h - p.l
    return p


def std(p, n):
    return roll(p.r, n).std()


def drift(p, x, n):
    return roll(x, n).sum() / std(p, n) / n ** .5


def standard(x, level, pool):
    """同一时刻币间名次（-0.5 到 0.5），和按全池近四周幅度归一的强度。水平类信号先减自己近四周均值。"""
    x = x.replace([np.inf, -np.inf], np.nan)
    inside = x.where(pool)
    count = inside.count(axis=1)
    even = inside.div(((inside ** 2).mean(axis=1) ** .5).clip(lower=1e-12), axis=0).round(4)  # 差不到万分之一算并列，累加的零头不当名次
    rank = ((even.rank(axis=1) - .5).div(count, axis=0) - .5).where(count >= 8)
    move = x - x.rolling(672, min_periods=336).mean() if level else x
    size = (move.where(pool) ** 2).mean(axis=1).rolling(672, min_periods=168).mean() ** .5
    return move.div(size, axis=0), rank


def once(p, key, make):
    """同一份行情里反复用到的中间量只算一次。"""
    if not hasattr(p, key):
        setattr(p, key, make())
    return getattr(p, key)


def lc(p):
    return once(p, "_lc", lambda: np.log(p.c))


def order(p, n):
    """排列熵：相邻三个收盘谁大谁小只有六种次序，越有规律熵越低。"""
    a, b, c = lc(p).shift(2), lc(p).shift(1), lc(p)
    code = (a < b) * 4 + (b < c) * 2 + (a < c) * 1
    share = [roll((code == v).astype(float), n).mean() for v in range(8)]
    return -sum(s * np.log(s + 1e-9) for s in share)


def signal(enter, flip, z, r, mom, cz, sign, whole, rank, low, high, side):
    """进场方向 -1/0/1 和带方向的强度，形状 币×决策时刻。flip 为 -1 就是反着做。只有当天在池里的币能进。策略文件里也抄这一段。"""
    def whole_mean(x):
        got = (rank <= 20) & ~np.isnan(x)
        count = got.sum(0)
        return np.broadcast_to(np.where(count >= 8, np.where(got, x, 0).sum(0) / np.maximum(count, 1), np.nan), x.shape)
    x = r if enter == 0 else whole_mean(z) if enter == 5 else z
    size, was = abs(x), np.c_[np.full(len(z), np.nan), z[:, :-1]] if enter in (2, 3) else 0
    go = size > {0: .25, 5: .5}.get(enter, 1) if enter != 3 else (abs(was) > 1.5) & (size <= 1.5) & (was * x > 0)
    if enter == 2:
        go &= abs(was) <= 1
    if enter == 4:
        go &= mom * x < 0
    s = (x * flip).astype(np.float32, order="C")
    go &= (low <= rank) & (rank <= high) & (side * s >= 0)
    if sign:
        go &= (np.round(whole_mean(cz), 4) if whole else cz) * sign > 0  # 减过全场的信号，全场平均是浮点零头，不当有方向
    return (go * np.where(s > 0, 1, -1)).astype(np.int8), s


SIG = {'动量': ("趋势", 0, lambda p, n: drift(p, p.r, n)), '托压小时': ("暴跌", 0, lambda p, n: (lambda f: f(p.d, p.v - p.b) - f(p.a, p.b))(lambda x, y: np.log(roll(x, n).mean() / roll(y * p.c, n).mean()))), '跌时补买': ("暴跌", 0, lambda p, n: (lambda r: (roll(np.log(p.d).diff() * (r < 0), n).sum() - roll(np.log(p.a).diff() * (r > 0), n).sum()) / n ** .5)(p.r.shift(72))), '薄冰': ("暴涨前", 0, lambda p, n: roll(np.log(p.d / p.a), max(n // 8, 1)).mean() - roll(np.log(p.d / p.a), n).mean())}
# 编号: 出场方式的叫法, 出场方式, 拿几小时
RULES = {'474': ("追踪回撤", 3, 8), '490': ("止盈止损", 4, 24), '398': ("追踪回撤", 3, 24)}


class D01(IStrategy):
    timeframe, can_short, stoploss, minimal_roi, max_open_trades = "1h", True, -0.25, {}, -1
    startup_candle_count = 2494

    def __init__(self, config):
        super().__init__(config)
        self.book, self.extra, self.asked, self.pause, self.lack, self.spot, self.spot_at = {}, {}, 0, 0, False, {}, 0
        if config.get("runmode") == RunMode.BACKTEST:
            self.startup_candle_count = 0  # 预热不足处信号本来就是空值，和粗筛同一起点

    def informative_pairs(self):
        return [(p, "1h", k) for p in self.dp.current_whitelist() for k in (("funding_rate", "premiumIndex", "mark") if set("bda") & set("qyz") else ("funding_rate", "premiumIndex"))]

    def twins(self):
        """每个合约对着哪个现货对、几倍计价、还在不在交易。没有现货的不列。"""
        found = {p: [(m["id"], k, m["active"]) for x, k in aliases(p.split("/")[0]) if (m := self.dp.market(f"{x}/USDT"))] for p in self.dp.current_whitelist()}
        return {p: x[0] for p, x in found.items() if x}

    def pull_spot(self):
        """现货收盘，从公开接口取，不带密钥。原生做不到：合约模式下问现货对，ccxt 会换成同名合约的价，BONK 这种没有同名合约的直接报错。
        跟着原生收完的最后一根走，一根只取一轮，最多二十秒。取不到就空着，那一刻不开新仓，平仓照常；被限流就停到对方给的时间。"""
        last = max((int(d.date.iloc[-1].timestamp() * 1000) for d in map(self.dp.get_pair_dataframe, self.dp.current_whitelist()) if len(d)), default=0)
        if last == self.spot_at:
            return
        self.spot_at, until, old, first = last, time.time() + 20, self.spot, last - 2494 * 3600000

        def pull(pair):
            (q, on), have = pair, dict(old.get(pair[0], {}))
            while last not in have and self.pause < time.time() < until:
                try:
                    got = requests.get("https://api.binance.com/api/v3/klines", timeout=5, params=dict(symbol=q, interval="1h", startTime=max(have, default=first) + 3600000, limit=1000))
                    if got.status_code in (403, 418, 429, 451):  # 对方说不行就停，没说停多久就停一小时
                        wait = got.headers.get("Retry-After", "")
                        self.pause = time.time() + (int(wait) if wait.isdigit() else 3600)
                    got.raise_for_status()
                    page = got.json()
                except (requests.RequestException, ValueError):
                    time.sleep(1)
                    continue
                if not page and not on:  # 下架的没有新的一根，问清了，记个空
                    have[last] = np.nan
                    break
                sure = page and page[-1][0] > last or time.time() > until - 5  # 刚收的那根，等后面一根出来才算定，和原生一样；快到点了还没有，就用手上的
                page = {x[0]: float(x[4]) for x in page if x[0] < last or sure and x[0] == last}
                have.update(page)
                if not page:
                    time.sleep(1)
            return {t: x for t, x in have.items() if t > first}
        pairs = sorted({(q, on) for q, _, on in self.twins().values()})
        with cf.ThreadPoolExecutor(8) as pool:
            self.spot = dict(zip((q for q, _ in pairs), pool.map(pull, pairs)))
        with open(f"{self.config['user_data_dir']}/现货.csv", "a") as note:  # 收线时看到的数，留着和归档逐根核对
            for q, x in self.spot.items():
                if x.get(last, 0) > 0:
                    print(q, last, x[last], sep=",", file=note)

    def bot_loop_start(self, current_time, **kwargs):
        """原生 K 线不带成交笔数 k、主动买入量 b，也没有持仓额 i、大户持仓多空比 w、全体账户多空比 x，实盘从公开接口和公开归档补，不带密钥。跟着原生收完的最后一根走，一根只取一轮，没收完的不要。
        取不到就空着，那一刻不开新仓，平仓照常；被限流就停到对方给的时间。刚启动要补历史，一分钟最多五十页，免得挤掉全停和平仓的查询。"""
        if not "bda" or self.config["runmode"] not in (RunMode.LIVE, RunMode.DRY_RUN) or time.time() < self.pause:
            return
        if "s" in "bda":
            self.pull_spot()
        hour, pairs = 3600000, self.dp.current_whitelist()
        span = {q: [int(d.date.iloc[i].timestamp() * 1000) for i in (0, -1)] for q, d in zip(pairs, map(self.dp.get_pair_dataframe, pairs)) if len(d)}
        last = max((x[1] for x in span.values()), default=0)
        if last == self.asked:
            return
        self.asked, until, left = last, time.time() + 20, iter(range(50))

        def pull(pair):
            have = dict(old.get(pair, {}))
            for _ in range(8):  # 头一回要五页，余下的次数留给重试。一页不到五百根，权重最省
                begin = max(have, default=last - 2494 * hour) + hour
                need = (last - begin) // hour + 1
                if need < 1 or time.time() > until or time.time() < self.pause:
                    break
                if need > 99 and next(left, None) is None:  # 份额用完，歇一分钟接着补；只差几根的不占份额
                    self.asked, self.pause = 0, max(self.pause, time.time() + 60)
                    break
                try:
                    got = requests.get("https://fapi.binance.com/fapi/v1/klines", timeout=5, params=dict(
                        symbol=self.dp.market(pair)["id"], interval="1h", startTime=begin, limit=min(499, need)))
                    if got.status_code in (403, 418, 429, 451):
                        wait = got.headers.get("Retry-After", "")
                        self.pause = time.time() + (int(wait) if wait.isdigit() else 3600)
                    got.raise_for_status()
                    page = {x[0]: dict(k=float(x[8]), b=float(x[9])) for x in got.json() if x[0] <= last}
                except (requests.RequestException, ValueError):
                    time.sleep(1)
                    continue
                if not page:
                    break
                have.update(page)
            return {t: x for t, x in have.items() if t > last - 2494 * hour}

        def ask(url, read, **params):
            """问一次，读成表。没有这个文件返回空；三次都问不到就报错，外面停下。"""
            for _ in range(3):
                if time.time() > until or time.time() < self.pause:
                    break
                try:
                    got = requests.get(url, timeout=5, params=params)
                    if got.status_code in (403, 418, 429, 451):
                        wait = got.headers.get("Retry-After", "")
                        self.pause = time.time() + (int(wait) if wait.isdigit() else 3600)
                    if got.status_code == 404:
                        return None
                    got.raise_for_status()
                    return read(got)
                except (requests.RequestException, ValueError, KeyError, zipfile.BadZipFile):
                    time.sleep(1)
            raise TimeoutError(url)

        def dig(pair):
            """持仓额和多空比。日包出了的日子读归档，和研究同一份。日包次日七点多才出，没出的和今天的先问接口，它只留三十天，日包一出就换掉。只认正好整点的，放在那一点开盘的那根，比最后一根晚的不要。
            后面的日包都出了、中间缺一天，是真缺，和研究一样空着，不再问；币安事后补发的，重启才重取。先旧后新，问不到就停，所以最后一根有数，前面就都问过了。问清的每一根记「清」，跟着数据走，币出了名单再回来就重取。"""
            if pair not in span:
                return {}
            have, coin, day = dict(old.get(pair, {})), self.dp.market(pair)["id"], 24 * hour
            begin, today = span[pair][0] // day * day, last // day * day
            try:
                for at in range(begin, today, day):
                    if "清" in have.get(at, {}):
                        continue
                    date = f"{pd.Timestamp(at, unit='ms'):%Y-%m-%d}"
                    page = ask(f"https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data/futures/um/daily/metrics/{coin}/{coin}-metrics-{date}.zip", lambda got: pd.read_csv(io.BytesIO(got.content), compression="zip", header=None, dtype=str)
                               .drop_duplicates(0, keep="last").set_index(0).reindex([f"{date} {h:02}:00:00" for h in range(24)])[[3, 5, 6]].apply(pd.to_numeric, errors="coerce").values.tolist())
                    if page:
                        have.update({t: dict(清=1) for t in range(begin, at, hour) if "清" not in have.get(t, {})})
                        have.update({at + h * hour: dict(zip("iwx", x), 清=1) for h, x in enumerate(page)})
                for k, path, word in (("i", "openInterestHist", "sumOpenInterestValue"), ("w", "topLongShortPositionRatio", "longShortRatio"), ("x", "globalLongShortAccountRatio", "longShortRatio")):
                    gaps = [t for t in range(max(begin, today - 28 * day, last - 499 * hour), last + hour, hour) if not {k, "清"} & have.get(t, {}).keys()]
                    if k in "bda" and gaps:
                        page = ask(f"https://fapi.binance.com/futures/data/{path}", lambda got: {int(x["timestamp"]): float(x[word]) for x in got.json()},
                                   symbol=coin, period="1h", startTime=gaps[0], endTime=last + hour - 1, limit=500)
                        have.update({t: {**have.get(t, {}), k: page[t]} for t in gaps if t in (page or ())})
            except TimeoutError:
                if time.time() > until:  # 头一回一个币要一百多个日包，这一轮没取完，歇一分钟接着补
                    self.asked, self.pause = 0, max(self.pause, time.time() + 60)
            return {t: x for t, x in have.items() if t >= begin}
        def depth(pair):
            if pair not in span:
                return {}
            day, delay = 24 * hour, 72 * hour
            have, coin = dict(old.get(pair, {})), self.dp.market(pair)["id"]
            start = (span[pair][0] - delay) // day * day
            for at in range(start, last - delay + 1, day):
                if at + delay in have:
                    continue
                date = f"{pd.Timestamp(at, unit='ms'):%Y-%m-%d}"
                try:
                    t = ask(f"https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/data/futures/um/daily/bookDepth/{coin}/{coin}-bookDepth-{date}.zip", lambda got: pd.read_csv(io.BytesIO(got.content), compression="zip", header=None, skiprows=1))
                except TimeoutError:
                    self.asked = 0
                    break
                if t is None:
                    continue
                w = t[t[1].abs() == 1]
                m = w.groupby([w[0].str[:13], 1])[3].mean().unstack().reindex(columns=[-1, 1])
                for h in range(24):
                    key = f"{date} {h:02}"
                    have[at + h * hour + delay] = dict(zip("da", m.loc[key])) if key in m.index else {}
            return {t:v for t,v in have.items() if t >= start + delay}
        for file, keys, work in (("料", "kb", pull), ("持仓", "iwx", dig), ("深度", "da", depth)):
            if set(keys) & set("bda"):
                old = self.extra.get(file, {})
                with cf.ThreadPoolExecutor(8) as pool:
                    self.extra[file] = dict(zip(pairs, pool.map(work, pairs)))
                with open(f"{self.config['user_data_dir']}/{file}.csv", "a") as note:  # 收线时看到的数，留着和归档逐根核对
                    for q, x in self.extra[file].items():
                        if last in x and last not in old.get(q, {}):
                            print(self.dp.market(q)["id"], last, *(x[last].get(k, "") for k in keys), sep=",", file=note)

    def board(self, last):
        if last in self.book:
            return self.book[last]
        pairs = sorted(self.dp.current_whitelist())
        def table(kind, column):
            got = {p: self.dp.get_pair_dataframe(p, "1h", kind) for p in pairs}
            return pd.DataFrame({p: d.set_index("date")[column] for p, d in got.items() if len(d)}).reindex(columns=pairs)
        bars = {k[0]: table("futures", k) for k in ("open", "high", "low", "close", "volume")}
        index = bars["c"].index
        turn = (bars["v"] * bars["c"]).groupby(index.floor("D"))
        rank = turn.sum(min_count=1).rolling(30, min_periods=1).sum().shift(1).where(turn.count() > 0).rank(axis=1, ascending=False)
        rank = rank.reindex(index.floor("D")).set_axis(index)
        live, clock = self.config["runmode"] in (RunMode.LIVE, RunMode.DRY_RUN), [int(t.timestamp() * 1000) for t in index]
        def extra(k):
            """新料：回测读 native 写好的文件，实盘读 bot_loop_start 取来的。没成交的小时，笔数和买入量记零，和粗筛补空一样。"""
            if live and k in "qyz":
                return table("mark", dict(q="close", y="low", z="high")[k]).reindex(index)
            if live and k == "s":
                twins = self.twins()
                def cash(q):
                    symbol, scale, _ = twins.get(q, ("", 1, False))
                    return pd.Series(self.spot.get(symbol, {}),dtype=float).reindex(clock).values * scale
                return pd.DataFrame({q:cash(q) for q in pairs},index)
            data = self.extra.get("持仓" if k in "iwx" else "深度" if k in "da" else "料", {})
            x = (pd.DataFrame({q: [data.get(q, {}).get(t, {}).get(k, np.nan) for t in clock] for q in pairs}, index) if live
                 else pd.read_feather(f"{self.config['datadir']}/{k}.feather").set_index("date").reindex(index=index, columns=pairs))
            return x.where(bars["v"] != 0, 0) if k in "kb" else x  # 只有成交笔数、主动买入量可以记零，别的料是零就成了假数
        more = {k: extra(k) for k in "bda"}
        p = basis(dict(bars, **more, f=table("funding_rate", "open").reindex(index), p=table("premiumIndex", "close").reindex(index)), rank)
        lack = np.zeros(len(index), dtype=bool)
        for x in more.values():
            lack |= recent_gap(x, p.pool & p.v.notna())
        self.lack = live and lack[-1]  # 原生有这根、料没有，而三天内有过，才算没取到。没上现货的币一直没有，不算
        pick = np.isin(index.hour, (0, 8, 16))
        def score(name, n):
            _, level, make = SIG[name]
            with np.errstate(all="ignore"):
                return [x.values[pick].T for x in standard(make(p, n), level, p.pool)]
        place, vol = np.nan_to_num(rank.values[pick].T, nan=99), p.r.rolling(336, min_periods=168).std().values[pick].T
        made = {"474": signal(4, 1, *score("托压小时", 24), score("动量", 24)[0], 0, 0, 0, place, 1, 20, -1),
                "490": signal(3, 1, *score("跌时补买", 336), 0, 0, 0, 0, place, 1, 5, 1),
                "398": signal(2, 1, *score("薄冰", 672), 0, 0, 0, 0, place, 1, 5, -1)}
        made = {k: (np.where(np.isnan(vol) | lack[pick], 0, way), s) for k, (way, s) in made.items()}
        self.book = {last: {q: pd.DataFrame({"date": index[pick], "vol": vol[i], **{f"way{k}": way[i] for k, (way, _) in made.items()}, **{f"score{k}": s[i] for k, (_, s) in made.items()}}) for i, q in enumerate(pairs)}}
        return self.book[last]

    def populate_indicators(self, df, metadata):
        last = 0 if self.config["runmode"] == RunMode.BACKTEST else df.date.iloc[-1]
        return df.merge(self.board(last)[metadata["pair"]], "left", "date")

    def populate_entry_trend(self, df, metadata):
        df["enter_long"], df["enter_short"], df["enter_tag"] = 0, 0, None
        # 池里有一个币的料没取到，名次就不准，这一刻谁都不开。次序在前的后写，盖住后面的。标签写成 候选号.规格，合在一起登记、检验、撤下。
        df.loc[(df.way398 == -1) & (not self.lack), ["enter_long", "enter_short", "enter_tag"]] = [0, 1, "D-01.398"]
        df.loc[(df.way490 == 1) & (not self.lack), ["enter_long", "enter_short", "enter_tag"]] = [1, 0, "D-01.490"]
        df.loc[(df.way474 == -1) & (not self.lack), ["enter_long", "enter_short", "enter_tag"]] = [0, 1, "D-01.474"]
        return df

    def populate_exit_trend(self, df, metadata):
        return df

    def custom_exit(self, pair, trade, current_time, current_rate, current_profit, **kwargs):
        df, _ = self.dp.get_analyzed_dataframe(pair, "1h")
        k, row, way = trade.enter_tag.split(".")[1], df.iloc[-1], -1 if trade.is_short else 1
        word, leave, hold = RULES[k]
        age = round((current_time - trade.date_entry_fill_utc).total_seconds() / 3600)  # 实盘晚几秒成交，按整小时算
        if row.date.hour % 8 or age < 4:  # 最后一根还不是判单那根就不判
            return None
        if trade.get_custom_data("at") == str(row.date):  # 每个判单点只判一次，和回测同一刻；要平就一直报到平掉
            return trade.get_custom_data("go")
        price, entry = way * current_rate, trade.open_rate
        best = max(trade.get_custom_data("best", way * entry), price)
        trade.set_custom_data("best", best)
        wide = trade.get_custom_data("wide")
        if wide is None:
            wide = float(df.loc[df.date < trade.date_entry_fill_utc, "vol"].dropna().iloc[-1]) * hold ** .5
            trade.set_custom_data("wide", wide)
        move = way * (current_rate / entry - 1)
        flip = not row[f"score{k}"] * way > 0
        go = word if (leave == 0 and age >= hold or leave == 1 and (flip or age >= 2 * hold)
                or leave == 2 and (row[f"way{k}"] == -way or age >= 3 * hold)
                or leave == 3 and (best - price >= wide * entry or age >= 3 * hold)
                or leave == 4 and (move >= 1.5 * wide or move <= -.75 * wide or age >= 2 * hold)) else None
        trade.set_custom_data("at", str(row.date))
        trade.set_custom_data("go", go)
        return go
