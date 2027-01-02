"""原生缺口：Freqtrade 不拿实盘逐笔去对回测。每天用现场的策略和配置重跑昨天，和交易库副本一笔一笔比。没有密钥，不下单，不写交易库。
分钟限价单按交易号和委托号核已发单。小时策略的币、方向、标签、收线的那个小时都一样才算同一笔。开仓差出一小时，就是该开没开加不该开开了两行。行情没下全就报错退出，不出结果。
文件名里是被重放的那一天，不是跑的那一天。分不清是不是实盘的错，`diff` 写「未知：原因」，不算不符也不算一致。"""
import json, re, sqlite3, time
from collections import namedtuple
from decimal import Decimal
from email.utils import parsedate_to_datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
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
    ("拒", r"User denied entry for (\S+)\.$"), ("拒", r"Unable to create trade for (\S+): .*entry permission expired"),
    ("发", r"(?:signal found: about create a new trade|Unable to create trade) for (\S+?):? "),
    ("剔", r"Removed (\S+) from whitelist, because it will be delisted"), ("态", r"(?:state='|Changing state.* to: )(\w+)'?$"))]

DIRECTIONS = {"RangeLong", "RangeShort"}
RANGES = DIRECTIONS | {"RangeRevert"}  # 兼容原单标签的回放配置
Fill = namedtuple("Fill", "done left stake gain")


def fills(trade):
    """从实际成交还原当时占用和落袋。历史仓可能有多张成交单，不能用当前仓量代替。"""
    rows, left, stake, gain, way = [], 0.0, 0.0, 0.0, -1 if trade.is_short else 1
    for o in trade.orders:
        if o.ft_is_open or not (size := o.safe_filled):
            continue
        if o.ft_order_side == trade.entry_side:
            left, stake = left + size, stake + size * o.safe_price
        else:
            cost = stake * min(size / left, 1) if left else 0
            gain += (size * o.safe_price - cost) * way - size * o.safe_price * trade.fee_close - cost * trade.fee_open
            left, stake = max(left - size, 0), stake - cost
        done = o.order_filled_utc or o.order_date_utc or trade.open_date_utc
        rows.append(Fill(pd.Timestamp(done), left, stake, gain))
    return rows


def paid_return(risk, trade):
    """回放容器只挂 risk 和当前策略，不挂研究包。摘要与流水.order_digest 同口径，含成交的止损单。"""
    try:
        r = json.loads((risk / f"trial-{trade.id}.json").read_bytes())
        orders = sorted((o.order_id, o.ft_order_side, str(Decimal(str(o.filled)).normalize())) for o in trade.orders if o.filled)
        if (type(r["version"]) is not int or r["version"] != 1 or type(r["trade_id"]) is not int or r["trade_id"] != trade.id
                or r["pair"] != trade.pair or r["is_short"] is not trade.is_short or r["enter_tag"] != trade.enter_tag
                or type(r["checked_ms"]) is not int or r["checked_ms"] < int(trade.close_date_utc.timestamp() * 1000)
                or r["orders"] != sha256(json.dumps(orders).encode()).hexdigest()
                or not all(re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", r[k]) for k in ("net", "quote"))):
            return None
        quote = F(r["quote"])
        if quote > 0:
            return r["checked_ms"], 10000 * F(r["net"]) / quote
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError):
        return None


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


def settled(paid, start, end):
    """资金费一期不缺。币安会临时调短周期再调回，每一期都得落在 1、2、4、8 小时某一档的下一个整点；比前后两档都长的，是中间缺了。临时调短的那几期里漏一期，和换成下一档分不清，放过：漏的只是一期费，不影响开平。"""
    steps = [next((h for h in (1, 2, 4, 8) if (due := a.floor(f"{h}h") + pd.Timedelta(hours=h)) == b or b is None and due >= end), 0)
             for a, b in zip([start - pd.Timedelta("1s"), *paid], [*paid, None])]
    return all(h and h <= max(steps[max(i - 1, 0):i] + steps[i + 1:i + 2], default=0) for i, h in enumerate(steps))


def simulate(setup, strategies, home, first, end, scope, response=None):
    """用现场名单和持仓回测。没在实盘开的只记信号，避免占掉后面实盘的仓位。"""
    wants, opened = {}, set()
    config = setup_utils_configuration(dict(
        config=[str(setup)], strategy_path=str(strategies), user_data_dir=str(home), datadir=str(home),
        timeframe_detail="1m", backtest_cache="none", export="trades"), RunMode.BACKTEST)
    # 名单长了，要下的分钟线多。原生默认一分钟最多 1200 权重，和守护、实盘加起来贴着币安的 2400，这里减半。
    config["exchange"]["ccxt_config"] = {**config["exchange"].get("ccxt_config", {}), "rateLimit": 100}
    if response:
        config["exchange"]["ccxt_config"]["on_rest_response"] = response
        config["no_parallel_download"] = True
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
    # 1m 从最早那笔拉起，免得占满实盘同一个 IP 的请求额度。终点放开：原生会丢掉最后一根，写死可能丢掉要用的。
    # 双向区间只需预热起点前 3 个完整日，旧配置保留原窗口。
    days = 3 if DIRECTIONS.intersection(config["撤下"]) else 200
    for frame, start, until, kinds in (("1h", begin, end, [CandleType.FUTURES, CandleType.MARK, CandleType.FUNDING_RATE]),
                                       ("1m", first, end, [CandleType.FUTURES, CandleType.MARK]),
                                       ("1d", begin.floor("D") - pd.Timedelta(days=days), end.floor("D"), [CandleType.FUTURES])):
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
    marked(home, pairs)
    config["dry_run_wallet"] = 10 ** 6  # 钱够不够照守护账倒推，回测这边不拦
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
    test.start()
    back = {(b.pair, b.open_date.floor("h"), b.is_short, b.enter_tag): b for b in
            load_trades("file", "", home / "backtest_results", strategy=config["strategy"]).fillna({"enter_tag": ""}).itertuples()}
    return back, wants, listed.whitelist, strategy, exchange, set(listed.whitelist) - set(kept.whitelist)


def marked(home, pairs):
    """交易所的止损看标记价，回测看分钟线的最高最低。把最高最低换成标记价的，两头一个口径，不用事后解释。
    开盘价留在区间里，原生按它开平仓。"""
    handler = get_datahandler(home, "feather")
    for pair in pairs:
        last, mark = (load_data(home, "1m", [pair], candle_type=candle, fill_up_missing=False)[pair] for candle in (CandleType.FUTURES, CandleType.MARK))
        mark = mark.set_index("date").reindex(last.date).reset_index()
        handler.ohlcv_store(pair, "1m", last.assign(high=pd.concat([last.open, mark.high], axis=1).max(axis=1), low=pd.concat([last.open, mark.low], axis=1).min(axis=1)), CandleType.FUTURES)


def handover(home, strategy, trade, start, end):
    """旧仓不重造入场。首笔成交和原价交给同一退出规则，原来更紧的交易所止损照比。"""
    def bars(frame, kind):
        return load_data(home, frame, [trade.pair], candle_type=kind, fill_up_missing=False)[trade.pair]

    hours = bars("1h", CandleType.FUTURES)
    marks = bars("1m", CandleType.MARK)
    floor = max(trade.stop_loss or 0, trade.open_rate * (1 + strategy.stoploss), *(o.stop_price or 0 for o in trade.open_sl_orders))
    hit = marks.date[(marks.date >= start) & (marks.date < end) & (marks.low <= floor)].min()
    # 接手当刻和整点核收线，其余分钟只核是否超时。不能追判换版前的信号。
    for at in pd.date_range(start.ceil("min"), end, freq="min", inclusive="left").union([start]):
        if at >= hit:
            return SimpleNamespace(exit_reason="stop_loss", close_date=hit)
        seen = hours[hours.date < at.floor("h")] if at == start or at.minute == 0 else None
        if reason := strategy.range_exit(trade, at, seen):
            return SimpleNamespace(exit_reason=reason, close_date=at)
    return SimpleNamespace(exit_reason="force_exit")


def swapped(risk):
    """现场这套策略、配置和镜像是哪一刻换上、核过的，只换守护不算。没有记录或读不出，当一直是这一版，照旧全判。"""
    try:
        book = json.loads((risk / "deploy.json").read_bytes())
        return pd.Timestamp(float(book.get("same", book["verified"])), unit="s", tz="UTC")
    except (OSError, ValueError, KeyError, TypeError):
        return pd.Timestamp(0, tz="UTC")


def compare(risk, *args):
    # 回放和实盘共用出口。收到拒绝立即退出这一轮，不让原生按币重试，也不写成功报告。
    # 服务失败十分钟后自起，退避没到仍不请求。普通读让路给守护，退出和全停不读这份文件。
    from freqtrade.exchange import binance_public_data as archive
    stamp = risk / ".replay-after"
    for path in (stamp, risk / ".read-after", risk / ".look-after"):
        try:
            if time.time() < float(path.read_text()): raise SystemExit("对账取数退避，稍后再核")
        except FileNotFoundError: pass

    def response(code, reason, url, method, headers, body, *request):
        if code in (418, 429):
            at = time.time()
            value = next((v.strip() for k, v in headers.items() if k.lower() == "retry-after"), "")
            try: until = at + int(value) if value.isdecimal() else parsedate_to_datetime(value).timestamp()
            except (ValueError, TypeError, OverflowError, OSError): until = 0
            if ban := re.search(r"banned until ([0-9]{13})", body): until = max(until, int(ban[1])/1000)
            if until <= at: until = at + (120 if code == 418 else 60)
            try: replace_file(stamp, str(until))
            finally: raise SystemExit("对账取数退避，稍后再核")
        return body.strip()

    async def check(reply):
        if reply.status in (418, 429):
            try: detail = await reply.text(errors="replace")
            except Exception: detail = ""
            response(reply.status, "", "", "", reply.headers, detail)

    # 分钟归档直接用 aiohttp。只改回放模块这次用的会话。
    native = archive.aiohttp
    archive.aiohttp = SimpleNamespace(TCPConnector=native.TCPConnector,
        ClientSession=lambda **kw: native.ClientSession(raise_for_status=check, **kw))
    try:
        return simulate(*args, response=response)
    finally:
        archive.aiohttp = native


def minute_rows(state, scope, strategy):
    """只核实际委托，不拿确认前的打分当发单，也不能从分钟高低推断漏单或排队成交。"""
    keys = {(t.id, o.order_id) for t in scope for o in t.orders if o.ft_order_side == t.entry_side}
    records = {}
    try:
        with (state / "lead_orders.jsonl").open("rb") as stream:
            for line in stream:
                try:
                    item = json.loads(line)
                    key = item["trade_id"], item["order_id"]
                    if key in keys:
                        records[key] = item if key not in records else None
                except (ValueError, KeyError, TypeError):
                    continue
    except OSError:
        records.clear()
    for t in scope:
        side = -1 if t.is_short else 1
        row = dict(pair=t.pair, tag=t.enter_tag, side="short" if t.is_short else "long", over=False,
                   open=str(t.open_date_utc), close=None if t.is_open else str(t.close_date_utc),
                   exit=t.exit_reason, want_exit=None, want_close=None, want=None, got=0, delay=None,
                   scope="已发委托", trade_id=t.id, diff="未知：缺逐笔委托")
        orders = [o for o in t.orders if o.ft_order_side == t.entry_side and (o.safe_filled or o.ft_is_open)]
        row["got"] = sum(o.safe_filled for o in orders)
        if t.enter_tag == "LeadLimit" and len(orders) == 1:
            order, = orders
            row["order_id"] = order.order_id
            item = records.get((t.id, order.order_id))
            if item:
                try:
                    row["diff"] = minute_diff(t, order, row, item, strategy, side)
                except (AttributeError, KeyError, ValueError, TypeError, ArithmeticError):
                    row["diff"] = "未知：缺逐笔参数"
        elif sum(bool(o.safe_filled) for o in orders) > 1:
            row["diff"] = "重复入场"
        yield row


def minute_diff(t, order, row, item, strategy, side):
    tick = item["tick"]
    close = pd.Timestamp(item["decision"]) + pd.Timedelta("1min")
    sent = pd.Timestamp(item["time"])
    if pd.isna(close) or pd.isna(sent) or close.tz is None or sent.tz is None:
        return "未知：缺委托时间"
    if not order.order_date or not 0 < item["amount"] < float("inf") or not tick > 0:
        return "未知：缺逐笔参数"
    row.update(delay=(sent - close).total_seconds(), want=item["amount"])
    direction, price = strategy.replay_quote(item["mean"], item["sigma"], item["change"], None, tick)
    if (item["pair"] != t.pair or item["side"] != row["side"] or direction != side or t.leverage != 10
            or order.order_date_utc < close or not 0 <= row["delay"] < 60 or close != close.floor("min")
            or not price == item["price"] == item["native_price"] == order.safe_placement_price):
        return "不该开开了"
    if order.safe_amount != row["want"] or order.safe_filled > row["want"]:
        return "委托数量不符"
    if not order.safe_filled:
        return "未知：挂单未成交"
    # 退出按成交时的波动率，可能和确认时不同。没有当时的交易所委托，不能按当前仓上的止损倒推。
    target, stop = strategy.replay_exits(side, t.open_rate, t.get_custom_data("sigma"), t.liquidation_price, tick)
    stops = [o for o in t.orders if o.ft_order_side == "stoploss" and o.stop_price]
    if not stops:
        return "未知：缺止损委托"
    if any(o.stop_price != stop for o in stops):
        return "止损价不符"
    if t.is_open:
        return "未知：未平仓"
    exits = [o for o in t.orders if o.ft_order_side != t.entry_side and o.safe_filled]
    if len(exits) != 1 or exits[0].safe_filled != order.safe_filled:
        return "未知：缺完整平仓记录"
    out, = exits
    if not order.order_filled_utc or not out.order_filled_utc or out.order_filled_utc < order.order_filled_utc:
        return "未知：缺成交时间"
    if out.order_filled_utc >= order.order_filled_utc + pd.Timedelta("4h"):
        return "未知：到期撤单时序未核"
    if out.ft_order_side == "stoploss" and out.stop_price == stop:
        row["want_exit"] = "stoploss_on_exchange"
    elif out.ft_order_side == t.exit_side and t.exit_reason == "target":
        if out.safe_placement_price != target:
            return "止盈价不符"
        row["want_exit"] = "target"
    else:
        return "未知：缺退出依据"
    return "" if t.exit_reason == row["want_exit"] else "平仓理由不符"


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
        if json.loads(Path(setup).read_bytes()).get("timeframe") == "1m":
            scope = [t for t in natives if t.open_date_utc < until and (t.is_open or t.close_date_utc >= since)]
            if scope:
                config = setup_utils_configuration(dict(config=[str(setup)], strategy_path=str(strategies),
                                                        user_data_dir=str(home), datadir=str(home)), RunMode.BACKTEST)
                rows = list(minute_rows(state, scope, StrategyResolver.load_strategy(config)))
            return report(risk, rows, oversize, now, since, until)
        sent = [(t.id, t.strategy, min((o.order_date_utc for o in t.orders if o.ft_order_side == t.entry_side and o.order_date), default=None)) for t in natives]
        deeds = [fills(t) for t in natives]
        banked = [(t.realized_profit if t.is_open else t.close_profit_abs) or 0 for t in natives]
        spend = [sum(F(str(o.cost)) if o.cost else F(str(o.safe_price)) * F(str(o.safe_filled)) for o in t.orders if o.ft_order_side == t.entry_side and not o.ft_is_open and o.safe_filled) for t in natives]
        paid = sorted((t.close_date_utc, t.id, t.enter_tag, paid_return(risk, t)) for t in natives
                      if t.enter_tag in RANGES and not t.is_open and t.nr_of_successful_entries)
        log = read_log(state / "logs")
        head, tail, said = log or ("", "", [])
        scope = [t for t in trades if t.open_date < until and not t.close_date < since]
        first = min([since, *(t.open_date.floor("h") for t in scope)])
        back, wants, whitelist, strategy, exchange, leaving = compare(risk, setup, strategies, home, first, end, scope)
        takeover = "RangeLong" if "RangeLong" in strategy.config["撤下"] else "RangeRevert"
        launched = pd.Timestamp(KeyValueStore.get_int_value("trial." + takeover) or 0, unit="s", tz="UTC")
        first_trial = min((KeyValueStore.get_int_value("trial." + name) or 0 for name in strategy.config["撤下"]), default=0)

        def least(pair, rate):
            # 这个价上原生能发的最小数量。截断到步长后不够最低名义的，多要一个步长。
            lot, step = (exchange.amount_to_precision(pair, exchange.get_min_pair_stake_amount(pair, rate, strategy.stoploss) / rate),
                         exchange.get_precision_amount(pair))
            floor = exchange.markets[pair]["limits"]["cost"]["min"] or 0
            return lot + step * (lot * rate < floor)

        def purse(edge, late):
            # 那一刻手上能用的钱。守护账里现在的钱包，减掉那以后的划转和落袋的盈亏，再减 late 以前开的仓占着的本钱。
            wallet, tied = float(F(nav["wallet"]) - sum(F(r["amount"]) for r in nav["ledger"] if r["ms"] > edge.timestamp() * 1000)), 0
            for t in trades:
                if not t.close_date <= edge:
                    past = [f for f in deeds[t.Index] if f.done <= edge]
                    wallet -= banked[t.Index] - (past[-1].gain if past else 0)
                    tied += (past[-1].stake if past else t.stake_amount) if t.open_date < late else 0
            return wallet * strategy.config["tradable_balance_ratio"] - tied

        def allowed(name, pair, at, decision=None, number=None):
            rule = strategy.config["撤下"].get(name)
            start = KeyValueStore.get_int_value("trial." + name)
            edge = at + pd.Timedelta("1min")
            if not rule or rule["天"] <= 0:
                return False
            if name in RANGES:
                # 有发单或拒单日志时按实际决定时刻。否则整分钟都允许才报漏开，不能拿后来的核准追判。
                stamp = decision or at
                end = decision or edge
                # 起算缺失会让实盘一直拒单，漏开的信号仍须照报；已经开的也没有许可。
                if not start:
                    if number is not None: return False
                elif stamp.timestamp() < start or end.timestamp() >= start + rule["天"] * 86400:
                    return False
                # 同币同向的止损成交后，必须有一根从头走完的信号小时。交接前的旧仓也算。
                if name in DIRECTIONS:
                    signal = pd.Timestamp(stamp).floor("h") - hour
                    if any(t.pair == pair and t.is_short == (name == "RangeShort") and t.id != number
                           and (stop := strategy.stop_filled_at(t)) and signal < stop <= end for t in natives):
                        return False
                past = [proof for closed, i, tag, proof in paid if tag == name and closed <= end and i != number]
                if len(past) >= rule["笔"]:
                    return False
                total = 0
                for proof in past:
                    if proof is None or proof[0] > int(stamp.timestamp() * 1000):
                        return None
                    total += proof[1]
                    if total <= rule["基点"]:
                        return False
                return True
            # 与实盘一样按十进制读数，避免恰好到撤下线时因浮点尾差误报漏开。也一样按平仓先后累加，同一刻平的按编号（读出来就是编号序）。
            # 几个币交错拿，先开的可能后平，照编号加会算出没到过的线，漏开了也不报，或漏掉到过的线，误报漏开。
            spent = pd.Series([10000 * F(str(t.profit_abs)) / spend[t.Index] for t in sorted(
                (t for t in trades if t.close_date <= edge and t.enter_tag.split(".")[0] == name and spend[t.Index]), key=lambda t: t.close_date)], dtype=object)
            return ((not start or start <= at.timestamp() and edge.timestamp() < start + rule["天"] * 86400)
                    and len(spent) < rule.get("笔", len(spent) + 1) and not spent.cumsum().min() <= rule["基点"])

        def heard(what, at, ago):
            # 收线后一分钟内才开得了，所以全停和下架只看到那时为止；心跳一分钟一次，下架默认半小时记一次，各往前多看一倍。
            return [who for s, w, who in said if w == what and str(at - ago)[:19] <= s < str(at + pd.Timedelta("1min"))[:19]]

        def told(pair, at, start, name):
            # 日志怎么说这个币的这个小时：守护拒了没有，最后一次怎么了，看不看得到这一刻。先拒后放行，发单没成的，不算拒单。
            prefix = f"{at:%F %H:%M}" if name in RANGES else f"{at:%F %H}"
            final, when = next(((w, s) for s, w, who in reversed(said) if w in ("拒", "发") and who == pair and s.startswith(prefix)), (None, None))
            decision = pd.Timestamp(when.replace(",", "."), tz="UTC") if when and name in RANGES else None
            paused = heard("态", at, pd.Timedelta("2min"))[-1:] == ["PAUSED"]
            # 读不到起算时间，策略会一直拒，那是要修的错，照报。
            return (start and (final == "拒" or final is None and paused), final == "发",
                    start and (log is None or head and not (head[:16] <= str(at)[:16] and tail >= str(at)[:19])), decision)

        for t in scope:
            # 换版以前的成交仍占仓、占资金，但不拿新标签追判。
            name = t.enter_tag.split(".")[0]
            start, (number, origin, order) = KeyValueStore.get_int_value("trial." + name), sent[t.Index]
            older = origin and origin != strategy.config["strategy"]
            if t.open_date.timestamp() < max(start or 0, first_trial if older else 0):
                continue
            unit = exchange.get_precision_amount(t.pair)
            b = back.pop((t.pair, t.open_date.floor("h"), t.is_short, t.enter_tag), None)
            # 只接换版前已经在手的那一笔，退役后新开、反向、错币都照报。
            prior = (takeover in strategy.config["撤下"] and t.open_date < launched < end
                     and (t.is_open or t.close_date >= launched)
                     and t.enter_tag == "ETHBreak" and t.pair == "ETH/USDT:USDT" and not t.is_short)
            if prior:
                b = handover(home, strategy, natives[t.Index], launched, end)
            left = now if t.is_open else t.close_date
            actual = None if t.is_open or pd.isna(t.exit_reason) else t.exit_reason
            expected = b.exit_reason if b and b.exit_reason != "force_exit" else None
            history, half = deeds[t.Index], unit / 2
            due = next((f.left for f in reversed(history) if f.done < launched), t.amount) if prior else b.amount if b else 0
            got, changed = t.amount, history[0].done if history else t.open_date
            found = []
            permission = allowed(name, t.pair, t.open_date, order or t.open_date, number) if b and t.enter_tag in RANGES else True
            if not b or permission is False:
                found.append(("不该开开了", t.open_date))
            if b:
                # 回测末尾的 force_exit 是数据到头。换上一小时后还没平的，是现场这一版没平，照报。
                out = b.close_date if expected else end
                if abs(out - left) > hour:
                    found.append(("开平差超过 1 小时", left if left - max(out, swap) > hour else min(out, left)))
                if (prior or name in RANGES) and expected and not t.is_open:
                    # 实盘由交易所执行同一条止损。止盈和超时即使在同一小时也不能混认。
                    if expected != ("stop_loss" if actual == "stoploss_on_exchange" else actual):
                        found.append(("平仓理由不符", min(out, left)))
            # 逐单看成交时刻，不能用最后的仓量掩掉中途多开的单。交接前的旧仓只继承当时的余量。
            for before, fill in zip(history, history[1:]):
                if (prior and fill.done < launched) or fill.left < half:
                    continue
                if fill.left > before.left:
                    found.append(("重复入场", fill.done))
                elif not t.is_open and left - fill.done <= hour and history[-1].left < half:
                    # 同次平仓分几张成交，原生 amount 可能只记末张。
                    got = max(got, before.left)
                    continue
                else:
                    found.append(("提前部分平仓", fill.done))
                changed = fill.done
            if b and round(abs(due - got) / unit) > 1:
                found.append(("数量差超过一个下单步长", changed))
            diff = "、".join(what for what, at in found if at >= swap) or (BEFORE if found else "")
            # 已知退役标签仍能核对交接和违规新开，不能因撤下配置清理而漏报。
            if diff and name and name != "ETHBreak" and name not in strategy.config["撤下"] and (start or older):
                diff = "未知：换版前的标签"
            if not diff and permission is None:
                diff = "未知：实付未核"
            # 差一个步长不算不符，但该开最小仓时，只有成交价低一点（留 1%）才说得通。
            over = got > due + half if prior else bool(
                b and due < least(t.pair, b.open_rate) + half and got > max(due, least(t.pair, t.open_rate * .99)) + half)
            if over:
                oversize.append((number, "实开超过最小仓"))
            rows.append(dict(
                pair=t.pair, tag=t.enter_tag, side="short" if t.is_short else "long", over=over, open=str(t.open_date),
                close=None if t.is_open else str(left), want_close=str(b.close_date) if expected else None,
                exit=actual, want_exit=expected, want=due, got=got,
                delay=(order - t.open_date.floor("h")).total_seconds() if order else None, diff=diff))
        for (pair, at, short, tag), k in wants.items():
            edge, name = at + pd.Timedelta("1min"), tag.split(".")[0]
            start = KeyValueStore.get_int_value("trial." + name)
            # 那一刻占着钱的仓：这个小时里开的都算，收线后一分钟内平掉的不算。
            held = [t for t in trades if t.open_date < at + hour and not t.close_date <= edge]
            # 只报这一天的、名单里的、同币没仓的、没撤下的。
            if since <= at < until and pair in whitelist and not any(t.pair == pair and t.open_date < at for t in held):
                denied, failed, blind, decision = told(pair, at, start, name)
                permission = allowed(name, pair, at, decision)
                if permission is False:
                    continue
                # 钱不够时策略自己返回 0，日志不留字，只能倒推。
                free = purse(edge, at + hour)
                need = max(exchange.get_min_pair_stake_amount(pair, k["rate"], strategy.stoploss), k["amount"] * k["rate"])
                if pair in leaving and pair in heard("剔", at, hour):
                    continue
                if denied:
                    diff = "denied"
                elif permission is None:
                    diff = "未知：实付未核"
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
                    pair=pair, tag=tag, side="short" if short else "long", over=False, open=str(at), close=None, want_close=None, want=k["amount"], got=0, delay=None, diff=diff))
    return report(risk, rows, oversize, now, since, until)


def report(risk, rows, oversize, now, since, until):
    unknown = sum(r["diff"].startswith("未知") for r in rows)
    wrong = [r for r in rows if r["diff"] not in ("", "denied", "缺钱", "仓满") and not r["diff"].startswith("未知")]
    name, late = f"replay-{until:%F}", sum(not r.get("scope") and (r["delay"] or 0) > 30 and r["open"] >= str(since) for r in rows)
    # 重跑成了未知或一致不等于核清，报过不符的原样留着；又有不符就接在 rows 后面，每次内容都不同，旧核清套不上。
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
    print(replay(Path("/opt/state"), Path("/freqtrade/user_data/risk"), "/opt/config.json", "/freqtrade/user_data/strategies", pd.Timestamp.now("UTC")), "笔分不清，见当天的 replay 文件")
