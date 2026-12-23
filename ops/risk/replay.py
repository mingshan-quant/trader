"""原生缺口：Freqtrade 不拿实盘逐笔去对回测。每天用现场的策略和配置重跑昨天，和交易库副本一笔一笔比。没有密钥，不下单，不写交易库。
币、方向、标签、收线的那个小时都一样才算同一笔。开仓差出一小时，就是该开没开加不该开开了两行。行情没下全就报错退出，不出结果。
文件名里是被重放的那一天，不是跑的那一天。"""
import re, sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
import pandas as pd
from freqtrade.configuration import setup_utils_configuration
from freqtrade.data.btanalysis import load_trades
from freqtrade.data.history.history_utils import download_data, load_data, validate_backtest_data
from freqtrade.enums import CandleType, RunMode
from freqtrade.optimize.backtesting import Backtesting
from freqtrade.persistence import KeyValueStore, Trade
from freqtrade.plugins.pairlistmanager import PairListManager
from freqtrade.resolvers import ExchangeResolver, StrategyResolver
from .nav import F, encode, replace_file, snapshot


def simulate(setup, strategies, home, first, end, scope):
    """用现场名单和持仓回测。没在实盘开的只记信号，避免占掉后面实盘的仓位。"""
    wants = {}
    config = setup_utils_configuration(dict(
        config=[str(setup)], strategy_path=str(strategies), user_data_dir=str(home), datadir=str(home),
        timeframe_detail="1m", backtest_cache="none", export="trades"), RunMode.BACKTEST)
    # 预热根数读类上写的，有的策略回测时把实例上的置零。预热完的头一根原生不开仓，多拉一根。
    begin = first - (type(StrategyResolver.load_strategy(config)).startup_candle_count + 1) * pd.Timedelta("1h")
    exchange = ExchangeResolver.load_exchange(config, load_leverage_tiers=True)
    listed = PairListManager(exchange, {**config, "runmode": RunMode.UTIL_EXCHANGE})
    listed.refresh_pairlist()
    pairs = list(dict.fromkeys([*listed.whitelist, *(t.pair for t in scope)]))
    config.update(timerange=f"{begin.timestamp():.0f}-{end.timestamp() - 1:.0f}", pairlists=[{"method": "StaticPairList"}],
                  exchange={**config["exchange"], "pair_whitelist": pairs})
    # 预热只用 1h，1m 从最早那笔拉起，免得占满实盘同一个 IP 的请求额度。终点放开：原生会丢掉最后一根，写死可能丢掉要用的。
    for frame, start, kinds in (("1h", begin, [CandleType.FUTURES, CandleType.MARK, CandleType.FUNDING_RATE]),
                                ("1m", first, [CandleType.FUTURES, CandleType.MARK])):
        download_data({**config, "pairs": pairs, "timeframes": [frame], "candle_types": kinds,
                       "timerange": f"{start.timestamp():.0f}-"}, exchange)
        # 原生回测会补空柱，先验原始数据。资金费尾项新鲜也可能漏掉前面的交收。
        for kind in kinds:
            data = load_data(home, frame, pairs, candle_type=kind, fill_up_missing=False)
            for pair in pairs:
                bars = data[pair].loc[data[pair].date.between(start, end, inclusive="left")]
                if kind == CandleType.FUNDING_RATE:
                    # 短周期漏一期，间隔仍可能不超过八小时。逐个核对整点，周期切换与缺期分不清时不出结论。
                    paid = list(bars.date.dt.floor("s"))
                    missing = not any(paid == list(pd.date_range(start.ceil(step), end, freq=step, inclusive="left"))
                                      for step in ("8h", "4h", "2h", "1h"))
                else:
                    missing = validate_backtest_data(bars, pair, start, end, 60 if frame == "1h" else 1)
                if missing:
                    raise ValueError("行情没下全，不比")
    test = Backtesting(config, exchange)
    strategy, real = test.strategylist[0], {(t.pair, t.open_date.floor("h"), t.is_short, t.enter_tag) for t in scope}

    def confirm(allow=strategy.confirm_trade_entry, **k):
        # 回测跟着实盘走：实盘开了才开，没开的记下来，免得一笔没开，后面全错位。
        key = k["pair"], pd.Timestamp(k["current_time"]).floor("h"), k["side"] == "short", k["entry_tag"]
        if not allow(**k):
            return False
        if key not in real:
            wants.setdefault(key, k)
        return key in real
    strategy.confirm_trade_entry = confirm
    test.start()
    back = {(b.pair, b.open_date.floor("h"), b.is_short, b.enter_tag): b for b in
            load_trades("file", "", home / "backtest_results", strategy=config["strategy"]).itertuples()}
    return back, wants, listed.whitelist, strategy, exchange


def replay(state, risk, setup, strategies, now):
    # 回测最后一根不开仓，所以一天从前一天 23 点切到当天 23 点，天天首尾相接，哪一根都不漏。
    hour, end, since, until = pd.Timedelta("1h"), now.floor("h"), now.floor("D") - pd.Timedelta("25h"), now.floor("D") - pd.Timedelta("1h")
    with TemporaryDirectory() as tmp:
        home, source, rows = Path(tmp), state / "tradesv3.sqlite", []
        # 原生一打开库就要写，所以只读地抄一份给它。没有 -wal，说明实盘停着，没人在写。
        sqlite3.connect(f"file:{source}?{'mode=ro' if Path(f'{source}-wal').exists() else 'immutable=1'}", uri=True).execute(
            "VACUUM INTO ?", [f"{home}/trades.sqlite"])
        trades, nav = list(load_trades("DB", f"sqlite:///{home}/trades.sqlite", None).itertuples()), snapshot(risk / "journal.ndjson")[1]["nav"]
        # 原生 load_trades 精简了订单，只保留成交时间。用同一副本的原生订单读取第一张入场单时间。
        sent = {(t.pair, pd.Timestamp(t.open_date_utc).floor("ms"), t.is_short):
                (t.strategy, min((o.order_date_utc for o in t.orders if o.ft_order_side == t.entry_side and o.order_date), default=None))
                for t in Trade.get_trades([Trade.open_date < until, Trade.close_date.is_(None) | (Trade.close_date >= since)])}
        # 哪个小时拒过哪个币。全停时机器人停着，不进场也不写拒单，那个小时记成空币名，算全拒。
        refused = {hit for log in (state / "logs").glob("freqtrade.log*") for hit in re.findall(
            r"^(\S+ \d\d):.*(?:User denied entry for (\S+)\.|state='PAUSED')$", log.read_text(errors="replace"), re.M)}
        scope = [t for t in trades if t.open_date < until and not t.close_date < since]
        first = min([since, *(t.open_date.floor("h") for t in scope)])
        back, wants, whitelist, strategy, exchange = simulate(setup, strategies, home, first, end, scope)
        first_trial = min((KeyValueStore.get_int_value("trial." + name) or 0 for name in strategy.config["撤下"]), default=0)
        for t in scope:
            # 换版以前的成交仍占仓、占资金，但不拿新标签追判。
            start = KeyValueStore.get_int_value("trial." + str(t.enter_tag).split(".")[0])
            origin, order = sent[t.pair, t.open_date, t.is_short]
            if not t.enter_tag and origin and origin != strategy.config["strategy"]:
                start = first_trial
            if start and t.open_date.timestamp() < start:
                continue
            b, left = back.pop((t.pair, t.open_date.floor("h"), t.is_short, t.enter_tag), None), now if t.is_open else t.close_date
            # 回测末尾的 force_exit 是数据到头，不是平仓。
            out = b and (end if b.exit_reason == "force_exit" else b.close_date)
            rows.append(dict(
                pair=t.pair, tag=str(t.enter_tag), open=str(t.open_date), close=None if t.is_open else str(left), want_close=str(out) if b and b.exit_reason != "force_exit" else None,
                want=b.amount if b else 0, got=t.amount, delay=(order - t.open_date.floor("h")).total_seconds()
                if order else None,
                diff="、".join(["开平差超过 1 小时"] * (abs(out - left) > hour) + ["数量差超过一个下单步长"] * (
                    round(abs(b.amount - t.amount) / exchange.get_precision_amount(t.pair)) > 1)) if b else "不该开开了"))
        for (pair, at, _, tag), k in wants.items():
            edge, name = at + pd.Timedelta("1min"), tag.split(".")[0]
            rule, start = strategy.config["撤下"].get(name), KeyValueStore.get_int_value("trial." + name)
            # 与实盘一样按十进制读数，避免恰好到撤下线时因浮点尾差误报漏开。
            spent = pd.Series([10000 * F(str(t.profit_abs)) / (F(str(t.open_rate)) * F(str(t.amount))) for t in trades
                               if t.close_date <= edge and str(t.enter_tag).split(".")[0] == name], dtype=object)
            # 那一刻占着钱的仓：这个小时里开的都算，收线后一分钟内平掉的不算。
            held = [t for t in trades if t.open_date < at + hour and not t.close_date <= edge]
            # 只报这一天的、名单里的、同币没仓的。标签照策略 _trial 的三条撤下线按那一刻算，撤下的不写；读不到哪天起算，照报。
            if (since <= at < until and pair in whitelist and not any(t.pair == pair and t.open_date < at for t in held)
                    and rule and (not start or start <= at.timestamp() and edge.timestamp() < start + rule["天"] * 86400)
                    and len(spent) < rule.get("笔", len(spent) + 1) and not spent.cumsum().min() <= rule["基点"]):
                # 钱不够时策略自己返回 0，日志不留字，只能倒推：守护账里现在的钱包，减掉那以后的划转和盈亏。
                wallet = (float(F(nav["wallet"]) - sum(F(r["amount"]) for r in nav["ledger"] if r["ms"] > edge.timestamp() * 1000))
                          - sum(t.profit_abs for t in trades if t.close_date > edge))
                free = wallet * strategy.config["tradable_balance_ratio"] - sum(t.stake_amount for t in held)
                need = max(exchange.get_min_pair_stake_amount(pair, k["rate"], strategy.stoploss), k["amount"] * k["rate"])
                rows.append(dict(
                    pair=pair, tag=tag, open=str(at), close=None, want_close=None, want=k["amount"], got=0, delay=None,
                    diff="denied" if {(f"{at:%F %H}", pair), (f"{at:%F %H}", "")} & refused else "缺钱" if free < need else "该开没开"))
    name, wrong, late = (f"replay-{until:%F}", sum(r["diff"] not in ("", "denied", "缺钱") for r in rows),
                         sum((r["delay"] or 0) > 30 and r["open"] >= str(since) for r in rows))
    replace_file(risk / f"{name}.json", b"[\n" + b",\n".join(map(encode, rows)) + b"\n]\n")
    if wrong or late:
        replace_file(risk / "events" / f"{name}.json", encode(dict(
            id=name, ts=int(now.timestamp()), kind="replay", side="", quantity="", symbol="",
            reason=f"不符 {wrong} 笔，收线后超过 30 秒才发单 {late} 笔")))


if __name__ == "__main__":
    replay(Path("/opt/state"), Path("/freqtrade/user_data/risk"), "/opt/config.json", "/freqtrade/user_data/strategies", pd.Timestamp.now("UTC"))
