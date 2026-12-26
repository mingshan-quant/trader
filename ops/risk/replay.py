"""原生缺口：Freqtrade 不拿实盘逐笔去对回测。每天用现场的策略和配置重跑昨天，和交易库副本一笔一笔比。没有密钥，不下单，不写交易库。
币、方向、标签、收线的那个小时都一样才算同一笔。开仓差出一小时，就是该开没开加不该开开了两行。行情没下全就报错退出，不出结果。
文件名里是被重放的那一天，不是跑的那一天。分不清是不是实盘的错，`diff` 写「未知：原因」，不算不符也不算一致，跑完以非零退出。"""
import json, re, sqlite3, time
from collections import namedtuple
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote
from urllib.request import urlopen
import pandas as pd
from freqtrade.configuration import setup_utils_configuration
from freqtrade.data.btanalysis import load_trades
from freqtrade.data.history import get_datahandler
from freqtrade.data.history.history_utils import download_data, load_data, validate_backtest_data
from freqtrade.enums import CandleType, RunMode
from freqtrade.optimize.backtesting import Backtesting
from freqtrade.persistence import KeyValueStore, Trade
from freqtrade.plugins.pairlistmanager import PairListManager
from freqtrade.resolvers import ExchangeResolver, StrategyResolver
from .nav import F, encode, replace_file, snapshot

# 实盘日志里用得上的几句原生原文，排前面的先认。过了确认、临发单时守护收回许可，也是拒单。
SAYS = [(what, re.compile(text)) for what, text in (
    ("拒", r"User denied entry for (\S+)\.$"), ("拒", r"Unable to (?:create trade|adjust position of trade) for (\S+): .*entry permission expired"),
    ("发", r"(?:signal found: about create a new trade|Unable to create trade|Unable to adjust position of trade) for (\S+?):? "),
    ("剔", r"Removed (\S+) from whitelist, because it will be delisted"), ("态", r"(?:state='|Changing state.* to: )(\w+)'?$"))]

# 「分步」每一步做到几份，照「以太坊分步」令写死，不问策略：策略算错了，这里要认得出。低于「头」两份，否则最小仓。
PARTS = {"减": 1, "追": 4, "满": 7, "收": 3}
Fill = namedtuple("Fill", "step sent done amount left stake gain")


def fills(trade):
    """这一笔的成交，一张一行：哪一步、发单和成交的时刻、多少、做完还剩多少和多少本钱、到这时落袋多少。
    步子照成交先后认，头仓是空串，平光和止损给 None。没回音、后来对账补进来的单没有标签，所以不看标签。"""
    rows, left, stake, gain, adds, way = [], 0.0, 0.0, 0.0, 0, -1 if trade.is_short else 1
    for o in trade.orders:
        if o.ft_is_open or not (size := o.safe_filled):
            continue
        if o.ft_order_side == trade.entry_side:
            step, left, stake, adds = {0: "", 1: "追", 2: "满"}.get(adds, "加"), left + size, stake + size * o.safe_price, adds + 1
        else:
            cost = stake * min(size / left, 1) if left else 0
            gain += (size * o.safe_price - cost) * way - size * o.safe_price * trade.fee_close - cost * trade.fee_open
            left, stake = max(left - size, 0), stake - cost
            step = None if o.ft_order_side != trade.exit_side or left * o.safe_price < 1e-6 else "减" if adds < 2 else "收"
        sent = pd.Timestamp(o.order_date_utc if o.order_date else trade.open_date_utc)
        rows.append(Fill(step, sent, pd.Timestamp(o.order_filled_utc or sent), size, left, stake, gain))
    return rows


def read_log(folder):
    """返回日志头尾两个时刻和上面那几句。没有文件返回 None；原生一启动就写日志，全空就是没跑起来，头尾都是空串。"""
    first, last, said, files = "", "", [], list(folder.glob("freqtrade.log*"))
    for file in files:
        with file.open(errors="replace") as lines:
            for line in lines:
                if not re.match(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,", line):
                    continue
                stamp = line[:23]
                first, last = min(first or stamp, stamp), max(last, stamp)
                hit = next(((what, m[1]) for what, text in SAYS if (m := text.search(line.rstrip()))), None)
                hit and said.append((stamp, *hit))
    return (first, last, sorted(said, key=lambda r: r[0])) if files else None


def takers(home, symbols, end):
    """原生行情没有主动买成交额。照策略 _taker 要的四列，从币安公开小时线补一份，一次最多一千根。缺一根就不比，免得把真单误报成不符。"""
    (home / "taker").mkdir(exist_ok=True)
    for symbol in symbols:
        with urlopen(f"https://fapi.binance.com/fapi/v1/klines?symbol={symbol}&interval=1h&limit=1000&endTime={end.timestamp() * 1000 - 1:.0f}", timeout=30) as reply:
            bars = pd.DataFrame([(int(r[0]), float(r[4]), float(r[7]), float(r[10])) for r in json.load(reply)], columns=["date", "close", "quote", "buy"])
        bars["date"] = pd.to_datetime(bars.date, unit="ms", utc=True)
        if list(bars.date) != list(pd.date_range(end=end - pd.Timedelta("1h"), periods=len(bars), freq="h")) or bars.empty:
            raise ValueError("行情没下全，不比")
        bars.to_feather(home / "taker" / f"{symbol}-1h.feather")


def settled(paid, start, end):
    """资金费一期不缺。币安会临时调短周期再调回，每一期都得落在 1、2、4、8 小时某一档的下一个整点；比前后两档都长的，是中间缺了。临时调短的那几期里漏一期，和换成下一档分不清，放过：漏的只是一期费，不影响开平。"""
    steps = [next((h for h in (1, 2, 4, 8) if (due := a.floor(f"{h}h") + pd.Timedelta(hours=h)) == b or b is None and due >= end), 0)
             for a, b in zip([start - pd.Timedelta("1s"), *paid], [*paid, None])]
    return all(h and h <= max(steps[max(i - 1, 0):i] + steps[i + 1:i + 2], default=0) for i, h in enumerate(steps))


def books(home, saved, end):
    """D-01 要的五张表。盘口两张用实盘存下的，归档日包几千个，每天重下划不来；收盘、量、主动买入量从币安公开小时线重取，同一段、同一批合约。
    实盘没存，或存的没到最近一个判单点，给 False，D-01 这天不比。"""
    try:
        depth = {k: pd.read_feather(saved / f"{k}.feather").set_index("date") for k in "da"}
    except FileNotFoundError:
        return False
    hours = depth["d"].index
    if hours[-1] < (end - pd.Timedelta("1h")).floor("8h"):
        return False
    bars = {}
    for symbol in depth["d"].columns:
        got, at = [], hours[0]
        while at <= hours[-1]:
            with urlopen(f"https://fapi.binance.com/fapi/v1/klines?symbol={quote(symbol)}&interval=1h&limit=499&startTime={at.timestamp() * 1000:.0f}&endTime={hours[-1].timestamp() * 1000:.0f}", timeout=30) as reply:
                page = json.load(reply)
            if not page:  # 已经下架的，后面没有了
                break
            got += page
            at = pd.Timestamp(page[-1][0], unit="ms", tz="UTC") + pd.Timedelta("1h")
            time.sleep(.2)  # 一页权重 2，一分钟不到 600，给实盘和守护留着
        bars[symbol] = pd.DataFrame([(float(r[4]), float(r[5]), float(r[9])) for r in got], pd.to_datetime([r[0] for r in got], unit="ms", utc=True), list("cvb"))
    (home / "D-01").mkdir()
    for k in "cvbda":
        table = depth[k] if k in depth else pd.DataFrame({s: x[k] for s, x in bars.items()}).reindex(hours).astype(float)  # 小时线被清空的合约补出来是对象列，策略取对数会抛错
        table.rename_axis("date").reset_index().to_feather(home / "D-01" / f"{k}.feather")
    return True


def simulate(setup, strategies, home, first, end, scope, saved=None, moves=None, asked=None):
    """用现场名单和持仓回测。没在实盘开的只记信号，避免占掉后面实盘的仓位。
    分步的那一笔也跟着实盘走：实盘哪一分钟加减了多少，这里照做，免得错一步，后面全错位。moves 是实盘的步子，策略自己想做的每一刻记进 asked。"""
    wants, opened, moves, asked = {}, set(), moves or {}, {} if asked is None else asked
    config = setup_utils_configuration(dict(
        config=[str(setup)], strategy_path=str(strategies), user_data_dir=str(home), datadir=str(home),
        timeframe_detail="1m", backtest_cache="none", export="trades"), RunMode.BACKTEST)
    # 名单长了，要下的分钟线多。原生默认一分钟最多 1200 权重，和守护、实盘加起来贴着币安的 2400，这里减半。
    config["exchange"]["ccxt_config"] = {**config["exchange"].get("ccxt_config", {}), "rateLimit": 100}
    # 预热根数读类上写的，有的策略回测时把实例上的置零。预热完的头一根原生不开仓，多拉一根。
    kind = type(StrategyResolver.load_strategy(config))
    begin = first - (kind.startup_candle_count + 1) * pd.Timedelta("1h")
    exchange = ExchangeResolver.load_exchange(config, load_leverage_tiers=True)
    # 原生只在实盘和模拟盘查下架。另起一个模拟盘身份的交易所照现场筛一遍，差出来的就是现在要下架的，照样回测：当时剔没剔要看日志。
    live = {**config, "runmode": RunMode.DRY_RUN, "exchange": {**config["exchange"], "enable_ws": False}}
    listed, kept = (PairListManager(*pair) for pair in (
        (exchange, {**config, "runmode": RunMode.UTIL_EXCHANGE}), (ExchangeResolver.load_exchange(live), live)))
    listed.refresh_pairlist()
    kept.refresh_pairlist()
    pairs = list(dict.fromkeys([*listed.whitelist, *(t.pair for t in scope)]))
    config.update(timerange=f"{begin.timestamp():.0f}-{end.timestamp() - 1:.0f}", pairlists=[{"method": "StaticPairList"}],
                  exchange={**config["exchange"], "pair_whitelist": pairs})
    # 预热只用 1h，1m 从最早那笔拉起，免得占满实盘同一个 IP 的请求额度。终点放开：原生会丢掉最后一根，写死可能丢掉要用的。
    # 有的信号看前 20 根已收日线，日线从预热起点再往前拉 21 天，核到最近一根收完的为止。
    for frame, start, until, kinds in (("1h", begin, end, [CandleType.FUTURES, CandleType.MARK, CandleType.FUNDING_RATE]),
                                       ("1m", first, end, [CandleType.FUTURES, CandleType.MARK]),
                                       ("1d", begin.floor("D") - pd.Timedelta("21d"), end.floor("D"), [CandleType.FUTURES])):
        download_data({**config, "pairs": pairs, "timeframes": [frame], "candle_types": kinds,
                       "timerange": f"{start.timestamp():.0f}-"}, exchange)
        # 原生回测会补空柱，先验原始数据。资金费尾项新鲜也可能漏掉前面的交收。
        for candle in kinds:
            data = load_data(home, frame, pairs, candle_type=candle, fill_up_missing=False)
            for pair in pairs:
                bars = data[pair].loc[data[pair].date.between(start, until, inclusive="left")]
                if candle == CandleType.FUNDING_RATE:
                    missing = not settled(list(bars.date.dt.floor("s")), start, end)
                else:
                    missing = validate_backtest_data(bars, pair, start, until, {"1h": 60, "1m": 1, "1d": 1440}[frame])
                if missing:
                    raise ValueError("行情没下全，不比")
    tops = marked(home, pairs)
    if hasattr(kind, "_taker"):  # 策略不看主动买的，不多问币安
        takers(home, [exchange.markets[pair]["id"] for pair in pairs], end)
    config["dry_run_wallet"] = 10 ** 6  # 钱够不够照守护账倒推，回测这边不拦
    ready = not (hasattr(kind, "_deep") and "D-01" in config.get("撤下", {})) or books(home, saved, end)  # 撤掉的不再有盘口，也不用比
    test = Backtesting(config, exchange)
    strategy, real = test.strategylist[0], {(t.pair, t.open_date.floor("h"), t.is_short, t.enter_tag) for t in scope}

    def confirm(allow=strategy.confirm_trade_entry, **k):
        # 回测跟着实盘走：实盘开了才开，没开的记下来，免得一笔没开，后面全错位。
        key = k["pair"], pd.Timestamp(k["current_time"]).floor("h"), k["side"] == "short", k["entry_tag"] or ""
        if not allow(**k):
            return False
        if key not in real:
            wants.setdefault(key, k)
        # 实盘平仓后原生锁到下一根才能再进。回测里当分钟开了又平的不锁，下一分钟会再开，把头一笔盖掉。
        again = key in opened
        opened.add(key)
        return key in real and not again
    strategy.confirm_trade_entry = confirm
    if strategy.position_adjustment_enable:
        follow(strategy, tops, moves, asked, exchange)
    test.start()
    back = {(b.pair, b.open_date.floor("h"), b.is_short, b.enter_tag): b for b in
            load_trades("file", "", home / "backtest_results", strategy=config["strategy"]).fillna({"enter_tag": ""}).itertuples()}
    return back, wants, listed.whitelist, strategy, exchange, set(listed.whitelist) - set(kept.whitelist), ready


def marked(home, pairs):
    """交易所的止损看标记价，回测看分钟线的最高最低。把最高最低换成标记价的，两头一个口径，不用事后解释。
    开盘价留在区间里，原生按它开平仓。返回原来的最高最低：分步的「减」「收」看的是成交价。标记价缺一根，上面已经不比了。"""
    kept, handler = {}, get_datahandler(home, "feather")
    for pair in pairs:
        last, mark = (load_data(home, "1m", [pair], candle_type=candle, fill_up_missing=False)[pair] for candle in (CandleType.FUTURES, CandleType.MARK))
        kept[pair], mark = last.set_index("date")[["high", "low"]], mark.set_index("date").reindex(last.date).reset_index()
        handler.ohlcv_store(pair, "1m", last.assign(high=pd.concat([last.open, mark.high], axis=1).max(axis=1), low=pd.concat([last.open, mark.low], axis=1).min(axis=1)), CandleType.FUTURES)
    return kept


def follow(strategy, tops, moves, asked, exchange):
    """回测里的加减仓跟着实盘走。实盘做了的照数做，没做的不做，策略那一刻想做什么都记下来。"""
    at = {}

    def size(pair, tag, now, short):
        _, real = moves.get((pair, now.floor("h"), short, tag), (0, ()))
        # 多给半个步长的钱，免得原生截断时又少一个。
        return real and (real[0].amount + exchange.get_precision_amount(pair) / 2)

    def stake(allow=strategy.custom_stake_amount, **k):
        want, tag = allow(**k), k["entry_tag"] or ""
        lot = tag in strategy.config.get("分步", {}) and size(k["pair"], tag, pd.Timestamp(k["current_time"]), k["side"] == "short")
        return lot * k["current_rate"] if want and lot else want

    def adjust(allow=strategy.adjust_trade_position, **k):
        trade, now = k["trade"], pd.Timestamp(k["current_time"])
        key = trade.pair, pd.Timestamp(trade.open_date_utc).floor("h"), trade.is_short, trade.enter_tag or ""
        # 分不分步看发单时的价，拿实盘那个数，免得回测的分钟开盘价落在「头」的另一边。
        trade.open_rate_requested, done = moves.get(key, (trade.open_rate_requested, ()))
        rest = [f for f in done if f.step][at.get(key, 0):]
        real = rest[0] if rest and rest[0].sent.floor("min") <= now else None
        if real:  # 碰价就做的那两步，实盘几秒看一次价，回测只看分钟开盘。这一分钟碰到过就算到了。
            top = tops[key[0]]["low" if trade.is_short else "high"]
            k |= dict.fromkeys(("current_rate", "current_entry_rate", "current_exit_rate"), top.get(now, k["current_rate"]))
        got = allow(**k)
        want, step = got if isinstance(got, tuple) else (got, "")
        if want:
            asked.setdefault(key, {}).setdefault(step, []).append((now, k["current_rate"]))
        if not real:
            return None
        at[key] = at.get(key, 0) + 1
        lot = real.amount + exchange.get_precision_amount(trade.pair) / 2
        return (-lot * trade.stake_amount / trade.amount if real.step in ("减", "收") else lot * k["current_rate"]), real.step
    strategy.custom_stake_amount, strategy.adjust_trade_position = stake, adjust


def swapped(risk):
    """现场这一版是哪一刻换上、核过的。没有记录或读不出，当一直是这一版，照旧全判。"""
    try:
        return pd.Timestamp(float(json.loads((risk / "deploy.json").read_bytes())["verified"]), unit="s", tz="UTC")
    except (OSError, ValueError, KeyError, TypeError):
        return pd.Timestamp(0, tz="UTC")


def replay(state, risk, setup, strategies, now):
    # 回测最后一根不开仓，所以一天从前一天 23 点切到当天 23 点，天天首尾相接，哪一根都不漏。
    hour, end, since, until = pd.Timedelta("1h"), now.floor("h"), now.floor("D") - pd.Timedelta("25h"), now.floor("D") - pd.Timedelta("1h")
    # 重放用的是现场这一版。换上它以前的时段，旧版该不该这么做它说不准，对不上的写未知，不算不符。对得上的照旧算对。
    swap, BEFORE = swapped(risk), "未知：换版前"
    with TemporaryDirectory() as tmp:
        home, source, rows, oversize = Path(tmp), state / "tradesv3.sqlite", [], []
        # 原生一打开库就要写，所以只读地抄一份给它。没有 -wal，说明实盘停着，没人在写。
        sqlite3.connect(f"file:{source}?{'mode=ro' if Path(f'{source}-wal').exists() else 'immutable=1'}", uri=True).execute(
            "VACUUM INTO ?", [f"{home}/trades.sqlite"])
        # 没标签的原生存 NULL，和有标签的读在一列会变成 NaN，一律当空串。
        trades, nav = list(load_trades("DB", f"sqlite:///{home}/trades.sqlite", None).fillna({"enter_tag": ""}).itertuples()), snapshot(risk / "journal.ndjson")[1]["nav"]
        # 原生 load_trades 精简了订单，编号、策略、发单时刻和逐笔成交从同一份副本的原生记录取，两边次序一样。
        natives = Trade.get_trades().all()
        sent = [(t.id, t.strategy, min((o.order_date_utc for o in t.orders if o.ft_order_side == t.entry_side and o.order_date), default=None)) for t in natives]
        # 分步的仓，本钱和盈亏一步一变，都从成交算。banked 是一共落袋多少，没平的只有减掉那几次的；spend 是全部入场成交额，和策略算撤下线同一个数。
        deeds, asks = [fills(t) for t in natives], [t.open_rate_requested or t.open_rate for t in natives]
        banked = [(t.realized_profit if t.is_open else t.close_profit_abs) or 0 for t in natives]
        spend = [sum(F(str(o.cost)) if o.cost else F(str(o.safe_price)) * F(str(o.safe_filled)) for o in t.orders if o.ft_order_side == t.entry_side and not o.ft_is_open and o.safe_filled) for t in natives]
        log = read_log(state / "logs")
        head, tail, said = log or ("", "", [])
        scope = [t for t in trades if t.open_date < until and not t.close_date < since]
        first = min([since, *(t.open_date.floor("h") for t in scope)])
        asked, moves = {}, {(t.pair, t.open_date.floor("h"), t.is_short, t.enter_tag): (asks[t.Index], deeds[t.Index]) for t in scope}
        back, wants, whitelist, strategy, exchange, leaving, ready = simulate(setup, strategies, home, first, end, scope, state / "D-01", moves, asked)
        plans = strategy.config.get("分步", {}) if strategy.position_adjustment_enable else {}
        cut = KeyValueStore.get_int_value(policy) if (policy := getattr(strategy, "high_minimum", None)) else None
        first_trial = min((KeyValueStore.get_int_value("trial." + name) or 0 for name in strategy.config["撤下"]), default=0)

        def least(pair, rate, marks=None):
            # 这个价上原生能发的最小数量。截断到步长后不够最低名义的，多要一个步长。
            lot, step = (exchange.amount_to_precision(pair, exchange.get_min_pair_stake_amount(pair, rate, strategy.stoploss) / rate),
                         exchange.get_precision_amount(pair))
            floor = exchange.markets[pair]["limits"]["cost"]["min"] or 0
            if marks is None: return lot + step * (lot * rate < floor)
            lot, step, high, low = (F(str(v)) for v in (lot, step, *marks))
            if (lot + step) * high < floor: return 0, 0, 0  # 补一步也不能开
            small, large = (float(lot + step * (lot * p < floor)) for p in (high, low))
            return small, large, small if small == large and (lot + step) * low >= floor else None

        def purse(edge, late):
            # 那一刻手上能用的钱。守护账里现在的钱包，减掉那以后的划转和落袋的盈亏，再减 late 以前开的仓占着的本钱。
            wallet, tied = float(F(nav["wallet"]) - sum(F(r["amount"]) for r in nav["ledger"] if r["ms"] > edge.timestamp() * 1000)), 0
            for t in trades:
                if not t.close_date <= edge:
                    past = [f for f in deeds[t.Index] if f.done <= edge]
                    wallet -= banked[t.Index] - (past[-1].gain if past else 0)
                    tied += (past[-1].stake if past else t.stake_amount) if t.open_date < late else 0
            return wallet * strategy.config["tradable_balance_ratio"] - tied

        def allowed(name, at):
            # 照策略 _trial 的三条撤下线按那一刻算，撤下的不许开也不许加；读不到哪天起算，当许。
            rule, start, edge = strategy.config["撤下"].get(name), KeyValueStore.get_int_value("trial." + name), at + pd.Timedelta("1min")
            # 与实盘一样按十进制读数，避免恰好到撤下线时因浮点尾差误报漏开。也一样按平仓先后累加，同一刻平的按编号（读出来就是编号序）。
            # 几个币交错拿，先开的可能后平，照编号加会算出没到过的线，漏开了也不报，或漏掉到过的线，误报漏开。
            spent = pd.Series([10000 * F(str(t.profit_abs)) / spend[t.Index] for t in sorted(
                (t for t in trades if t.close_date <= edge and t.enter_tag.split(".")[0] == name and spend[t.Index]), key=lambda t: t.close_date)], dtype=object)
            return (rule and (not start or start <= at.timestamp() and edge.timestamp() < start + rule["天"] * 86400)
                    and len(spent) < rule.get("笔", len(spent) + 1) and not spent.cumsum().min() <= rule["基点"])

        def heard(what, at, ago):
            # 收线后一分钟内才开得了，所以全停和下架只看到那时为止；心跳一分钟一次，下架默认半小时记一次，各往前多看一倍。
            return [who for s, w, who in said if w == what and str(at - ago)[:19] <= s < str(at + pd.Timedelta("1min"))[:19]]

        def told(pair, at, start):
            # 日志怎么说这个币的这个小时：守护拒了没有，最后一次怎么了，看不看得到这一刻。先拒后放行，发单没成的，不算拒单。
            final = next((w for s, w, who in reversed(said) if w in ("拒", "发") and who == pair and s[:13] == f"{at:%F %H}"), None)
            paused = heard("态", at, pd.Timedelta("2min"))[-1:] == ["PAUSED"]
            # 读不到起算时间，策略会一直拒，那是要修的错，照报。
            return (start and (final == "拒" or final is None and paused), final == "发",
                    start and (log is None or head and not (head[:16] <= str(at)[:16] and tail >= str(at)[:19])))

        for t in scope:
            # 换版以前的成交仍占仓、占资金，但不拿新标签追判。
            name = t.enter_tag.split(".")[0]
            start, (number, origin, order) = KeyValueStore.get_int_value("trial." + name), sent[t.Index]
            older = origin and origin != strategy.config["strategy"]
            if t.open_date.timestamp() < max(start or 0, first_trial if older else 0):
                continue
            key, plan, unit = (t.pair, t.open_date.floor("h"), t.is_short, t.enter_tag), plans.get(t.enter_tag), exchange.get_precision_amount(t.pair)
            b, left = back.pop(key, None), now if t.is_open else t.close_date
            high_entry, unsure = plan and asks[t.Index] >= plan["头"], False
            # 回测末尾的 force_exit 是数据到头，不是平仓。
            out = b and (end if b.exit_reason == "force_exit" else b.close_date)
            # 哪里不符、看哪一刻：多开和数量看开仓，平仓看先平的那一头。换上一小时后还没平的，是现场这一版没平，照报。
            found = [("开平差超过 1 小时", left if left - max(out, swap) > hour else min(out, left))] * (abs(out - left) > hour) + [("数量差超过一个下单步长", t.open_date)] * (
                not plan and round(abs(b.amount - t.amount) / unit) > 1) if b else [("不该开开了", t.open_date)]
            over, poor, before, due, signals = False, False, 0, b.amount if b else 0, len(found)
            for f in deeds[t.Index]:
                if f.step is None:
                    continue
                want, minute, today = asked.get(key, {}).get(f.step, []), f.sent.floor("min"), since <= f.sent < until
                # 只报这一天的步子，免得一处不符天天再报。没列进「分步」的标签，加减都是不该做。
                if today and f.step and (high_entry or not plan or not any(minute - hour <= at <= minute for at, _ in want)):
                    found.append((f"不该做做了：{f.step}", f.sent))
                if high_entry and cut is not None and (order or t.open_date).timestamp() >= cut:
                    if not f.step:
                        marks = strategy.dp.historic_ohlcv(t.pair, "1m", "mark")
                        marks = marks[marks.date.between(minute - pd.Timedelta("1min"), minute)]  # 先取标记价，发到交易所可能已跨分钟
                        small, large, due = least(t.pair, asks[t.Index], (marks.high.max(), marks.low.min()))
                        unsure = today and due is None and small - unit / 2 <= f.left <= large + unit / 2
                    over |= f.left > large + unit / 2 or f.stake > plan["最多"]
                    if today and (f.stake > plan["最多"] or not f.step and (not large or max(f.left - large, small - f.left) > 1.5 * unit)):
                        found.append(("超过这一步的份数" if over else "不到这一步的份数", f.sent))
                elif plan:
                    part = 1 if high_entry else PARTS.get(f.step, 0) if f.step else 2
                    # 按投进去的本钱比。滑点留 1%，数量截断留一个步长；上头再不能过「最多」。
                    rate, due, fault = f.stake / f.left, f.left, False
                    if f.stake > min(part * plan["每份"] * 1.01 + unit * rate, plan["最多"]):
                        over = fault = True
                        today and found.append(("超过这一步的份数", f.sent))
                    # 打开开关前按最小仓开的，头仓不补。钱不够补满的，少加不算错。
                    elif today and f.stake < part * plan["每份"] * .99 - unit * rate and (not high_entry or not f.step) and (f.step or f.sent >= swap and not (high_entry and policy and cut is None) or f.left > least(t.pair, rate * .99) + unit / 2):
                        short = f.step not in ("减", "收") and purse(f.sent - pd.Timedelta("1ms"), min(f.sent, t.open_date) if not f.step else f.sent) < part * plan["每份"] - before
                        poor, fault = poor or short, True
                        short or found.append(("不到这一步的份数", f.sent))
                    due = exchange.amount_to_precision(t.pair, part * plan["每份"] / rate) if fault else due
                before = f.stake
            diff = "、".join(what for i, (what, at) in enumerate(found) if at >= swap or high_entry and i >= signals) or (BEFORE if found else "缺钱" if poor else "")
            if high_entry and policy and cut is None and since <= t.open_date < until and not diff: diff = "未知：缺高价最小仓启用时刻"
            if unsure and not diff: diff = "未知：发单分钟的标记价跨过补步线"
            # 「撤下」里已经没有的标签，现场这一版不会开，换版前开的又重放不出来。
            if diff and name and name not in strategy.config["撤下"] and (start or older):
                diff = "未知：换版前的标签"
            if not b and name == "D-01" and not ready:
                diff = "未知：盘口没备齐"
            # 差一个步长不算不符，但该开最小仓时，只有成交价低一点（留 1%）才说得通。说不通就是超过最小仓，另发 size 提醒。
            half = unit / 2
            over |= bool(not plan and b and b.amount < least(t.pair, b.open_rate) + half and t.amount > max(b.amount, least(t.pair, t.open_rate * .99)) + half)
            if over:
                oversize.append((number, "实开超过这一步的份数" if plan else "实开超过最小仓"))
            rows.append(dict(
                pair=t.pair, tag=t.enter_tag, over=over, open=str(t.open_date), close=None if t.is_open else str(left), want_close=str(out) if b and b.exit_reason != "force_exit" else None,
                want=due, got=t.amount, delay=(order - t.open_date.floor("h")).total_seconds()
                if order else None, diff=diff))
            for step, times in asked.get(key, {}).items() if plan and not high_entry else ():
                # 减和收头一分钟不算：回测看分钟开盘价，真钱看买一价，只碰一下的可能没到。之后分分钟都想做，只记一次。加仓一根线一次机会，各记各的。
                for at, rate in times[1:2] if step in ("减", "收") else times:
                    if not since <= at < until or at >= left or any(f.step == step and at <= f.sent <= at + hour for f in deeds[t.Index]):
                        continue
                    adds, (denied, failed, blind) = step in ("追", "满"), told(t.pair, at, start)
                    have = [f for f in deeds[t.Index] if f.sent < at][-1]
                    if adds and not allowed(name, at):
                        continue
                    if adds and denied:
                        diff = "denied"
                    elif adds and purse(at, at) < PARTS[step] * plan["每份"] - have.stake:
                        diff = "缺钱"
                    else:
                        diff = BEFORE if at < swap else "未知：没有这一刻的实盘日志" if blind and not failed else f"该做没做：{step}"
                    rows.append(dict(
                        pair=t.pair, tag=t.enter_tag, over=False, open=str(at), close=None, want_close=None, want=exchange.amount_to_precision(t.pair, PARTS[step] * plan["每份"] / rate), got=have.left, delay=None, diff=diff))
        for (pair, at, _, tag), k in wants.items():
            edge, name = at + pd.Timedelta("1min"), tag.split(".")[0]
            start = KeyValueStore.get_int_value("trial." + name)
            # 那一刻占着钱的仓：这个小时里开的都算，收线后一分钟内平掉的不算。
            held = [t for t in trades if t.open_date < at + hour and not t.close_date <= edge]
            # 只报这一天的、名单里的、同币没仓的、没撤下的。
            if since <= at < until and pair in whitelist and not any(t.pair == pair and t.open_date < at for t in held) and allowed(name, at):
                # 钱不够时策略自己返回 0，日志不留字，只能倒推。
                free = purse(edge, at + hour)
                need = max(exchange.get_min_pair_stake_amount(pair, k["rate"], strategy.stoploss), k["amount"] * k["rate"])
                if pair in leaving and pair in heard("剔", at, hour):
                    continue
                denied, failed, blind = told(pair, at, start)
                if denied:
                    diff = "denied"
                elif free < need:
                    diff = "缺钱"
                elif failed:
                    diff = "该开没开"
                elif sum(t.pair != pair and t.open_date < edge for t in held) >= strategy.config["max_open_trades"]:
                    diff = "仓满"
                elif pair in leaving and not head:
                    diff = "未知：下架，看不出当时在不在名单"
                elif blind:
                    diff = "未知：没有这一刻的实盘日志"
                else:
                    diff = "该开没开"
                if diff == "该开没开" and at < swap:
                    diff = BEFORE
                rows.append(dict(
                    pair=pair, tag=tag, over=False, open=str(at), close=None, want_close=None, want=k["amount"], got=0, delay=None, diff=diff))
        if not ready:  # 漏没漏开也看不出，留一行，让这次运行报失败
            rows.append(dict(pair="", tag="D-01", over=False, open=str(since), close=None, want_close=None, want=0, got=0, delay=None, diff="未知：盘口没备齐"))
    unknown = sum(r["diff"].startswith("未知") for r in rows)
    wrong = [r for r in rows if r["diff"] not in ("", "denied", "缺钱", "仓满") and not r["diff"].startswith("未知")]
    name, late = f"replay-{until:%F}", sum((r["delay"] or 0) > 30 and r["open"] >= str(since) for r in rows)
    # 策略凭这份提醒停开「量成本」（#284）。重跑成了未知或一致不等于核清，报过不符的原样留着；又有不符就接在 rows 后面，每次内容都不同，旧核清套不上。
    event = risk / "events" / f"{name}.json"
    old = json.loads(event.read_bytes()) if event.exists() else {}
    if wrong or late and old.get("reason", "不符 0 笔").startswith("不符 0 笔"):
        replace_file(event, encode(dict(
            id=name, ts=int(now.timestamp()), kind="replay", side="", quantity="", symbol="", rows=old.get("rows", []) + wrong,
            reason=f"不符 {len(wrong)} 笔，收线后超过 30 秒才发单 {late} 笔")))
    # 先提醒后报告。断在中间再重跑，不符也还在。
    replace_file(risk / f"{name}.json", b"[\n" + b",\n".join(map(encode, rows)) + b"\n]\n")
    for number, reason in oversize:
        replace_file(risk / "events" / f"size-{number}.json", encode(dict(
            id=f"size-{number}", ts=int(now.timestamp()), kind="size", side="", quantity="", symbol="", reason=reason)))
    return unknown


if __name__ == "__main__":
    # 看板的 replay 提醒写的是「不符」，未知不能借它发，只让这次运行报失败。
    if unknown := replay(Path("/opt/state"), Path("/freqtrade/user_data/risk"), "/opt/config.json", "/freqtrade/user_data/strategies", pd.Timestamp.now("UTC")):
        raise SystemExit(f"{unknown} 笔分不清，见当天的 replay 文件")
