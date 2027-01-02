from types import SimpleNamespace
# 对答案。策略、配置、行情、交易库、日志和守护账都是现造的，不联网，换生产策略和名单不用改这里。只把下载换成造行情，回测和读库全走原生。
# 小策略每天 01:00 开空 0.1，拿 20 小时，21:00 平。价格一直是 90，两个币一样。
import json, subprocess
from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from freqtrade.optimize.backtesting import Backtesting
from freqtrade.persistence import KeyValueStore, Order, Trade, init_db
import pandas as pd, pytest
from ops.risk import replay

TOY = """
from datetime import timedelta
from freqtrade.strategy import IStrategy
class Toy(IStrategy):
    timeframe, can_short, stoploss, minimal_roi, startup_candle_count = "1h", True, -0.05, {}, 24
    def __init__(self, config):
        super().__init__(config)
        self.startup_candle_count = 0  # 有的策略回测时这样置零，预热要拉几根得看类上写的
    def populate_indicators(self, d, meta):
        self.mark = self.dp.get_pair_dataframe(meta["pair"], "1m", "mark").date  # 生产策略也要读开仓那一分钟的标记价，读不到就不开
        return d
    def populate_entry_trend(self, d, _):
        d.loc[(d.date.dt.hour == 0) & d.close.shift(24).notna(), ["enter_short", "enter_tag"]] = 1, "A.1"
        return d
    def populate_exit_trend(self, d, _): return d
    def custom_stake_amount(self, current_time, min_stake, **_): return min_stake * (self.mark == current_time).any()
    def custom_exit(self, trade, current_time, **_): return current_time >= trade.open_date_utc + timedelta(hours=20)
    @staticmethod
    def stop_filled_at(trade):
        return max((o.order_filled_utc for o in trade.orders if o.ft_order_side == "stoploss" and o.filled), default=None)
"""
CONFIG = dict(strategy="Toy", trading_mode="futures", margin_mode="isolated", stake_currency="USDT", stake_amount=1, max_open_trades=1,
              **{k: dict(price_side="other", use_order_book=True, order_book_top=1) for k in ("entry_pricing", "exit_pricing")},
              pairlists=[dict(method="StaticPairList"), dict(method="DelistFilter", max_days_from_now=0)],
              exchange=dict(name="binance", pair_whitelist=["AAVE/USDT:USDT"]), 撤下=dict(A=dict(天=365, 基点=-1530, 笔=9)))
MARKETS = [dict(id=c + "USDT", symbol=c + "/USDT:USDT", base=c, quote="USDT", settle="USDT", type="swap", spot=False, swap=True,
                contract=True, linear=True, active=True, contractSize=1, precision=dict(amount=0.1, price=0.01),
                limits=dict(amount=dict(min=0.1, max=9000), cost=dict(min=5, max=None)),
                info=dict(deliveryDate=4133404800000)) for c in ("AAVE", "LINK", "BTC")]  # 原生拿 BTC 的交割日当「不下架」
DAY, LINK, DENY = pd.Timestamp("2026-04-26", tz="UTC"), "LINK/USDT:USDT", "2026-04-26 01:00:03,120 - bot - INFO - User denied entry for AAVE/USDT:USDT.\n"
# 时刻写成离当天 0 点的秒数。
LIVE = dict(pair="AAVE/USDT:USDT", enter_tag="A.1", open_date=3602, close_date=75602, close_profit_abs=-0.1, amount=0.1, stake_amount=9, open_rate=90,
            exchange="binance", is_short=True, fee_open=0.0005, fee_close=0.0005, trading_mode="futures", leverage=1)
# OLD 上周就平了，只用来算撤下线：亏 1540 基点，过了 -1530。后四个是报告里的一行：不符、该开、实开、收线几秒后发单。
OLD, SAME, MISS, DENIED, POOR = (LIVE | dict(open_date=-600000, close_date=-500000, close_profit_abs=-1.386),
                                 ("", 0.1, 0.1, 2), ("该开没开", 0.1, 0, None), ("denied", 0.1, 0, None), ("缺钱", 0.1, 0, None))
# 以下是实盘日志里的原生原文，前面补上时刻就是一行。
def said(*lines): return "".join(f"2026-04-{at},120 - freqtrade - INFO - {text}\n" for at, text in lines)
NO, TRY, FAIL = "User denied entry for AAVE/USDT:USDT.", "Short signal found: about create a new trade for AAVE/USDT:USDT with stake_amount: 9 and price: 90 ...", "Unable to create trade for AAVE/USDT:USDT: "
BEAT = "Bot heartbeat. PID=1, version='2026.12', state='%s'"
GONE, SOON = "Removed AAVE/USDT:USDT from whitelist, because it will be delisted on 2026-05-06 09:00:00.", [
    MARKETS[0] | dict(info=dict(deliveryDate=1778058000000)), *MARKETS[1:]]
unsure = lambda why: ("未知：" + why, 0.1, 0, None)
LOST, FULL = unsure("没有这一刻的实盘日志"), ("仓满", 0.1, 0, None)
HELD = LIVE | dict(pair=LINK, strategy="Older", enter_tag="", open_date=-7200)  # 旧策略早就占着唯一的仓位
swap = lambda s: json.dumps(dict(commit="x", verified=int(DAY.timestamp()) + s))  # 换版记录，当天零点后几秒核过
dear = lambda usd: [m | dict(limits=m["limits"] | dict(cost=dict(min=usd, max=None))) for m in MARKETS]



# 两个币独立读日线。23 点开盘的小时仍只认前一天，不能用刚收完的当日。
DAILY = TOY, (TOY.replace("{}, 24", "{}, 201").replace("self.startup_candle_count = 0", "pass")
              .replace("return d\n    def populate_entry", """daily = self.dp.get_pair_dataframe(meta["pair"], "1d").set_index("date")
        d["ready"] = (d.date.dt.floor("D") - timedelta(days=1)).map(daily.close.rolling(200).mean()).notna()
        return d
    def populate_entry""").replace("d.close.shift(24).notna()", "d.ready"))


# 交易所止损。小策略的止损是空单开仓价往上 5%，94.5。真钱 05:00:20 被扫掉。
STOPPED = LIVE | dict(close_date=18020, exit_reason="stoploss_on_exchange", stop_loss=94.5)
EARLY = ("开平差超过 1 小时", 0.1, 0.1, 2)


def market(env, now):
    def download(config, _):
        Path(config["datadir"], "futures").mkdir(exist_ok=True)
        for coin, frame, kind in [(c, *config["timeframes"], k) for c in env["coins"] for k in config["candle_types"]]:
            step, bar = ("8h", dict(funding_rate=0.0)) if kind == "funding_rate" else (pd.Timedelta("1D" if frame == "1d" else frame), dict.fromkeys(["open", "high", "low", "close", "volume"], 90.0))
            if kind == "funding_rate" and env.get("dense"):
                step = "4h"
            times = pd.date_range(pd.Timestamp(int(config["timerange"][:-1]), unit="s", tz="UTC").ceil(step),
                                  now.floor("h") - pd.Timedelta(hours=9 if kind == env["short"] else 0), freq=step, inclusive="left")
            if frame == "1d" and env.get("days_available"):
                times = times[-env["days_available"]:]
            if env.get("gap") == frame and kind == env.get("gone", "futures"):
                times = times.delete(3)
            if kind == "funding_rate" and coin in env.get("switch", ()):
                # 照 INITUSDT 2026-12-22 的真样子：每 4 小时一次，08 点后改每小时，收两次，12 点回到 4 小时，一期不缺。
                cut = now.floor("D") - pd.Timedelta("40h")
                times = pd.date_range(times[0], now.floor("h"), freq="4h", inclusive="left").union([cut + pd.Timedelta(hours=h) for h in (1, 2)])
            if kind == "funding_rate" and "miss_fee" in env:
                times = times.delete(env["miss_fee"])
            bars = pd.DataFrame(dict(date=times, **bar))
            for at, price in env.get("spike", {}).get(kind, ()) if frame == "1m" else ():  # 这一分钟往上扎到 price 又回来
                bars.loc[bars.date == DAY + pd.Timedelta(seconds=at), "high"] = price
            if frame == "1m" and kind == "mark" and env.get("dip"):
                bars.loc[bars.date == DAY + pd.Timedelta("5h"), "low"] = 89
            bars.to_feather(Path(config["datadir"], "futures", f"{coin}_USDT_USDT-{frame}-{kind}.feather"))
    return patch.object(replay, "download_data", download)


@pytest.mark.parametrize("opened", [False, True])
def test_simulate(tmp_path, opened):
    (tmp_path / "toy.py").write_text(TOY)
    (tmp_path / "config.json").write_text(json.dumps(CONFIG))
    scope = [SimpleNamespace(pair="AAVE/USDT:USDT", open_date=DAY + pd.Timedelta("1h"), is_short=True, enter_tag="A.1")] if opened else []
    end = DAY + pd.Timedelta("24h")
    with patch("ccxt.async_support.binance.binance.fetch_markets", return_value=MARKETS), market(dict(coins=["AAVE"], short=""), end):
        back, wants, *_ = replay.simulate(tmp_path / "config.json", tmp_path, tmp_path, DAY - pd.Timedelta("1h"), end, scope)
    Backtesting.cleanup()
    assert (len(back), len(wants)) == (int(opened), int(not opened))


@pytest.mark.parametrize("coin", ["LINK", "AAVE"])
def test_fee_period_moved(tmp_path, coin):
    # 币安临时调过资金费周期，一期不缺，照比。不管调的是有真单的币，还是名单里别的币。以前当天所有标签都没结果。
    env, now = stage(tmp_path, [LIVE], dict(switch=coin, config=dict(exchange=dict(name="binance", pair_whitelist=["AAVE/USDT:USDT", LINK]))))
    run(tmp_path, env, now)
    assert [(r["pair"], r["diff"]) for f in tmp_path.glob("risk/replay-*.json") for r in json.loads(f.read_bytes())] == [("AAVE/USDT:USDT", "")]


@pytest.mark.parametrize("gone", [None, 0, 1, 2, 5, 6, 7, 8])
def test_fees_settled(gone):
    # 周期切换和漏掉一期分得开：抽掉一期认得出。只有 9 点、10 点这两期临时的，漏了和改成两小时一次分不清，不在这里。整段一期都没有，也算缺。
    start = pd.Timestamp("2026-12-22", tz="UTC")
    paid = [start + pd.Timedelta(hours=h) for h in (0, 4, 8, 9, 10, 12, 16, 20, 24)]
    assert replay.settled([at for i, at in enumerate(paid) if i != gone], start, start + pd.Timedelta("27h")) is (gone is None)
    assert not replay.settled([], start, start + pd.Timedelta("27h"))


def stage(tmp_path, live, env):
    env = dict(log="", wallet="100", ledger=[], start=-9, days=0, toy=("", ""), down=False, short="", key="trial.A", coins=["AAVE", "LINK"], markets=MARKETS, config={}, rolled=None, old=None, deploy=None) | env
    state, now, zero = tmp_path / "state", DAY + pd.Timedelta(days=1 + env["days"], minutes=20), int(DAY.timestamp())
    book = dict(state=dict(sequence=1, nav=dict(locked=False, shares="1", peak="1", wallet=env["wallet"], ledger=[
        dict(id=str(s), ms=(zero + s) * 1000, amount=amount) for s, amount in env["ledger"]])))
    for path, text in {"toy.py": TOY.replace(*env["toy"]), "config.json": json.dumps(CONFIG | env["config"]), "state/logs/freqtrade.log": env["log"], "state/logs/freqtrade.log.1": env["rolled"], "risk/events/old.json": "", "risk/deploy.json": env["deploy"],
                       "risk/journal.ndjson": replay.encode(book | dict(digest=sha256(replay.encode(book)).hexdigest())).decode() + "\n"}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        text is None or (tmp_path / path).write_text(text)
    init_db(f"sqlite:///{state}/tradesv3.sqlite")
    KeyValueStore.store_value(env["key"], int(zero + env["start"] * 86400))
    env["old"] and KeyValueStore.store_value(env["old"], zero - 9 * 86400)
    Trade.session.add_all(Trade(**t | dict(is_open=not t["close_date"], orders=[Order(
        ft_pair=t["pair"], ft_order_side="sell" if t["is_short"] ^ (size < 0) else "buy", ft_amount=abs(size), ft_price=price, order_id=f"{i}.{j}", cost=price * abs(size),
        order_date=(DAY + pd.Timedelta(seconds=at)).to_pydatetime(), order_filled_date=(DAY + pd.Timedelta(seconds=at)).to_pydatetime(),
        ft_is_open=False, status="closed", filled=abs(size)) for j, (at, price, size) in enumerate(env.get("fills") or [(env.get("sent", t["open_date"]), t["open_rate"], t["amount"])])] + env.get("extra", {}).get(i, [])) | {
        k: t[k] and (DAY + pd.Timedelta(seconds=t[k])).to_pydatetime() for k in ("open_date", "close_date")}) for i,t in enumerate(live))
    if env.get("sigma"):
        for t in Trade.get_trades().all():
            t.set_custom_data("sigma", env["sigma"])
    Trade.commit()
    env["down"] and Trade.session.get_bind().dispose()
    subprocess.run(["chmod", "-R", "a-w", state], check=True)  # 丞相上是只读挂进来的
    return env, now


def run(tmp_path, env, now):
    try:
        with patch("ccxt.async_support.binance.binance.fetch_markets", return_value=env["markets"]), market(env, now):
            return replay.replay(tmp_path / "state", tmp_path / "risk", tmp_path / "config.json", tmp_path, now)
    finally:
        Backtesting.cleanup()


@pytest.mark.parametrize("sent", [2, 31])
def test_rerun(tmp_path, sent):
    # 01:00 的开了，前一天 23:00 的漏了。日志轮掉以后重跑，漏的那笔只能记未知，报过的不符要留着，发单慢也不能盖掉它。
    env, now = stage(tmp_path, [LIVE | dict(open_date=3600 + sent)], dict(toy=("dt.hour == 0", "dt.hour.isin([0, 22])")))
    full, cut = said(("25 22:00:00", BEAT % "RUNNING"), ("26 23:55:00", BEAT % "RUNNING")), said(("26 23:55:00", BEAT % "RUNNING"))
    log, folder = tmp_path / "state/logs/freqtrade.log", tmp_path / "risk"
    subprocess.run(["chmod", "u+w", log], check=True)
    report, event = folder / "replay-2026-04-26.json", folder / "events/replay-2026-04-26.json"
    def again(text):
        log.write_text(text)
        return run(tmp_path, env, now), [r["diff"] for r in json.loads(report.read_bytes())], event.exists() and event.read_bytes()
    assert again(cut)[:2] == (1, ["", LOST[0]]) and event.exists() is (sent > 30)  # 只有未知，照旧只报发单慢
    unknown, diffs, first = again(full)
    assert (unknown, diffs) == (0, ["", MISS[0]]) and json.loads(first)["reason"].startswith("不符 1 笔")
    assert again(cut) == (1, ["", LOST[0]], first)
    # 又报不符，哪怕同一笔、同一秒，提醒也要变，免得沿用旧核清。写完提醒就断电，重跑也不丢。
    def dies(path, text, write=replay.replace_file):
        if path == report: raise OSError
        write(path, text)
    with patch.object(replay, "replace_file", dies), pytest.raises(OSError):
        again(full)
    second = event.read_bytes()
    assert second != first and [r["diff"] for r in json.loads(second)["rows"]] == [MISS[0]] * 2
    assert again(cut) == (1, ["", LOST[0]], second)


@pytest.mark.parametrize("live,rows,event,env", [
    ([LIVE], [SAME], False, {}),
    # 已确认来自旧策略的无标签单，只有在本策略全部标签起算前才排除。仍占仓和占资金。
    pytest.param([LIVE | dict(strategy="Older", enter_tag="")], [], False, dict(start=0.1), id="legacy-before"),
    pytest.param([LIVE | dict(strategy="Older", enter_tag="")], [("不该开开了", 0, 0.1, 2), MISS], True, {}, id="legacy-after"),
    pytest.param([LIVE | dict(strategy="Toy", enter_tag="")], [("不该开开了", 0, 0.1, 2)], True, dict(start=0.1), id="legacy-same"),
    pytest.param([LIVE | dict(strategy="Older", enter_tag="")], [("不该开开了", 0, 0.1, 2), MISS], True, dict(key="trial.Z"), id="legacy-no-start"),
    pytest.param([LIVE | dict(strategy="Older", enter_tag="", open_date=-100)], [], False, dict(start=0.01), id="legacy-held"),
    pytest.param([LIVE | dict(open_date=3630.006)], [("", 0.1, 0.1, 29.999)], False, dict(sent=3629.999), id="entry-order-clock"),
    *[pytest.param([LIVE | dict(open_date=3600, close_date=3601) | wrong, LIVE],
                   [("不该开开了", 0, 0.1, 0), SAME], True, {}, id="same-hour-" + next(iter(wrong)))
      for wrong in (dict(enter_tag="A.2"), dict(is_short=False))],
    pytest.param([LIVE], [("不该开开了", 0, 0.1, 2)], True, dict(toy=("def custom_exit", "def confirm_trade_entry(self, **kw): return False\n    def custom_exit")), id="strategy-denied"),
    ([LIVE], [SAME], False, dict(down=True)),  # 实盘停着，没有 -wal
    ([LIVE | dict(close_date=79190)], [SAME], False, {}),  # 晚平 59 分 50 秒
    ([LIVE | dict(close_date=79210)], [("开平差超过 1 小时", 0.1, 0.1, 2)], True, {}),  # 验收：改掉一笔的平仓时间，报出这一笔
    ([LIVE | dict(close_date=None)], [("开平差超过 1 小时", 0.1, 0.1, 2)], True, {}),  # 该平没平
    # 止损两头都看标记价。标记价扎到，两头同一分钟止损；只有成交价扎到，两头都不止损，到点平。
    pytest.param([STOPPED], [SAME], False, dict(spike=dict(mark=[(18000, 95.)])), id="stop-mark"),
    pytest.param([LIVE], [SAME], False, dict(spike=dict(futures=[(18000, 95.)])), id="stop-last-only"),
    pytest.param([STOPPED], [EARLY], True, {}, id="stop-neither"),
    # 真钱先平：止损价挂错，还没到该止损的价就被扫掉。标记价扎到，和两种价都扎到，都要报。
    *[pytest.param([STOPPED | dict(stop_loss=92.)], [EARLY], True, dict(spike={kind: [(18000, 93.)] for kind in kinds}), id="stop-wrong-price-" + str(len(kinds)))
      for kinds in (["mark"], ["mark", "futures"])],
    # 只有成交价扎到，真钱没止损是对的，但到点还得平：拖了、一直没平、提前平了，都要报。
    *[pytest.param([LIVE | dict(close_date=at)], [EARLY], True, dict(spike=dict(futures=[(18000, 95.)])), id=f"stop-last-then-{at}") for at in (85200, 97200, None, 36000)],
    # 标记价扎到了，真钱的止损没管用。
    *[pytest.param([LIVE | dict(close_date=at)], [EARLY], True, dict(spike=dict(mark=[(18000, 95.)], futures=[(18000, 95.)])), id=f"stop-ignored-{at}") for at in (75602, None)],
    # 标记价中间缺一根，判不了，不出结果，不当一致。
    pytest.param([LIVE], None, False, dict(gap="1m", gone="mark"), id="gap-mark"),
    ([LIVE | dict(amount=0.3)], [("数量差超过一个下单步长", 0.1, 0.3, 2)], True, {}),
    *[pytest.param([LIVE | dict(open_date=3600+ms/1000)], [("", 0.1, 0.1, ms/1000)], ms>30000, {}, id=f"delay-{ms}")
      for ms in (30000, 30001, 30040)],
    ([LIVE | dict(open_date=3631)], [("", 0.1, 0.1, 31)], True, {}),  # 没有不符，发单慢了也报
    # 改成拿 200 小时，隔两天还没平。回测末尾的 force_exit 算没平；发单慢、AAVE 没开，都只在当天报一次。
    ([LIVE | dict(pair=LINK, open_date=3631, close_date=None)], [("", 0.1, 0.1, 31)], False, dict(days=2, toy=("hours=20", "hours=200"))),
    ([], [MISS], True, {}),
    # 改成 23:00 开仓。前一天 23:00 的归这一天，当天 23:00 的归第二天，不漏也不重。
    ([], [MISS], True, dict(toy=("hour == 0", "hour == 22"))),
    ([LIVE | dict(open_date=-3598, close_date=68402), LIVE | dict(open_date=82802, close_date=None)], [SAME], False, dict(toy=("hour == 0", "hour == 22"))),
    ([], [DENIED], False, dict(log=DENY)),
    ([], [DENIED], False, dict(log="2026-04-26 01:00:41,007 - worker - INFO - Bot heartbeat. PID=1, version='2026.12', state='PAUSED'\n")),  # 全停
    ([], [MISS], True, dict(log=DENY.replace(" 01:", " 02:") + DENY.replace("AAVE", "LINK"))),  # 别的小时、别的币
    ([], [POOR], False, dict(wallet="17/2")),
    ([], [POOR], False, dict(wallet="217/2", ledger=[(7200, "100")])),  # 01:00 以后才转进来
    ([], [MISS], True, dict(wallet="17/2", ledger=[(-7200, "100"), (7200, "-100")])),  # 早转进来，01:00 以后才转走
    ([LIVE | dict(pair=LINK, close_profit_abs=9)], [SAME, POOR], False, dict(wallet="26")),  # 那一刻 LINK 占着钱，也还没赚到
    # 只有一个仓位，AAVE 被拒，LINK 照开。回测不跟着实盘走，AAVE 会占掉仓位，LINK 就成了不该开。
    ([LIVE | dict(pair=LINK)], [SAME, DENIED], False, dict(log=DENY)),
    ([LIVE | dict(enter_tag="A.2")], [("不该开开了", 0, 0.1, 2), MISS], True, {}),
    ([LIVE | dict(open_date=18012, close_profit_abs=-2)], [("不该开开了", 0, 0.1, 12), MISS], True, {}),  # 后来才亏到线，01:00 还没撤下
    ([LIVE | dict(open_date=-79198, close_date=None)], [("不该开开了", 0, 0.1, 2)], True, {}),  # 前一天多开的还拿着，同币不再算没开
    # LINK 不在名单，只因为有仓才拉行情，它自己的信号不算。
    ([LIVE | dict(pair=LINK, open_date=-79198, close_date=1800)], [("不该开开了", 0, 0.1, 2), DENIED], True, dict(log=DENY)),
    *[pytest.param([OLD | dict(open_rate=90.12, close_profit_abs=pnl)], rows, bool(rows), {}, id=f"threshold-{i}")
      for i, (pnl, rows) in enumerate([(-1.378836, []), (-1.37883599, [MISS])])],
    ([OLD, OLD | dict(close_profit_abs=9)], [], False, {}),  # 亏到过线，赚回来也不再开
    # 交错拿仓，先开的后平。撤下按平仓先后累加：先赚后亏没到过线，漏开要报；先亏到线再赚回来，停了就不报。标签按候选号合着算。
    pytest.param([OLD | dict(pair=LINK, open_date=-700000, close_date=-400000), OLD | dict(enter_tag="A.2", close_profit_abs=1)], [MISS], True, {}, id="closed-gain-first"),
    pytest.param([OLD | dict(pair=LINK, open_date=-700000, close_date=-400000, close_profit_abs=1), OLD | dict(enter_tag="A.2")], [], False, {}, id="closed-loss-first"),
    # 同一刻平的按编号。那一刻还没平的不算，哪怕它编号在前、后来亏到线。
    pytest.param([OLD, OLD | dict(close_profit_abs=1)], [], False, {}, id="closed-together"),
    pytest.param([OLD | dict(pair=LINK, close_date=9000, close_profit_abs=-3), OLD | dict(close_profit_abs=1)], [MISS], True, dict(start=0.01, config=dict(max_open_trades=2)), id="closed-later"),
    ([OLD | dict(close_profit_abs=1)] * 9, [], False, {}),  # 满九笔
    ([OLD | dict(close_profit_abs=1)] * 8 + [OLD | dict(enter_tag="AB")], [MISS], True, {}),  # 差一笔，别的标签不合着算
    ([], [], False, dict(start=-365)),  # 到期
    ([], [], False, dict(start=3630/86400)),  # 01:00 收线时标签尚未起算，不能报漏开
    ([], [MISS], True, dict(start=1/24)),  # 起算的那根要比
    ([LIVE], [], False, dict(start=0.1)),  # 早于标签起算的历史成交不比
    ([], [], False, dict(start=0.1)),  # 那一刻还没上线
    ([], [MISS], True, dict(key="trial.Z")),  # 读不到哪天起算，照报，不能悄悄漏掉
    ([LIVE | dict(enter_tag=None), OLD | dict(close_profit_abs=1)], [("不该开开了", 0, 0.1, 2), MISS], True, {}),  # 混进一笔没标签的，报告也要写得出
    ([], [], False, dict(toy=("A.1", "B"))),  # 「撤下」里没有的标签，策略本来就不开
    *[pytest.param([LIVE], None, False, dict(gap=frame), id="gap-"+frame) for frame in ("1m","1h","1d")],
    # 两个币同一标签同一刻都能开。少拉 200 日中的任何一根，不能重放。
    pytest.param([LIVE, LIVE | dict(pair=LINK)], [SAME, SAME], False, dict(toy=DAILY, config=dict(
        exchange=dict(name="binance", pair_whitelist=[LIVE["pair"], LINK]), max_open_trades=-1)), id="daily"),
    # 进场当分钟就平，信号还在。回测下一分钟会再进，拿 20 小时，实盘不会，比的是头一笔。
    pytest.param([LIVE | dict(close_date=3640)], [SAME], False, dict(toy=("return current_time >=", "return trade.open_date_utc.minute == 0 or current_time >=")), id="same-minute-again"),
    # 只有资金费的首项或中段缺失，尾项仍然新鲜，不能给出完整对账结果。
    pytest.param([LIVE], None, False, dict(miss_fee=0), id="fee-first"),
    pytest.param([LIVE], None, False, dict(miss_fee=3), id="fee-middle"),
    pytest.param([LIVE], [SAME], False, dict(dense=True), id="fee-four-hour"),
    *[pytest.param([LIVE], None, False, dict(dense=True, miss_fee=i), id=f"fee-four-hour-gap-{i}") for i in (0, 3, -1)],
    *[([LIVE], None, False, dict(short=kind)) for kind in ("futures", "mark", "funding_rate")],  # 行情缺一截就报错，不出结果
    ([LIVE | dict(pair=LINK)], None, False, dict(coins=["AAVE"])),
    # 拒单和全停只有日志说得清。没有日志，或日志没盖到那一刻，记未知，不当成漏开。
    pytest.param([], [LOST], False, dict(log=None), id="log-none"),
    pytest.param([LIVE], [SAME], False, dict(log=None), id="log-none-same"),
    pytest.param([], [LOST], False, dict(log=said(("26 05:00:00", BEAT % "RUNNING"))), id="log-starts-late"),
    pytest.param([], [LOST], False, dict(log=said(("25 05:00:00", BEAT % "RUNNING"))), id="log-ends-early"),
    pytest.param([], [MISS], True, dict(log=said(("25 05:00:00", BEAT % "RUNNING"), ("26 05:00:00", BEAT % "RUNNING"))), id="log-bot-down"),
    pytest.param([], [DENIED], False, dict(log=said(("26 05:00:00", BEAT % "RUNNING")), rolled=said(("26 01:00:03", NO))), id="log-rolled"),
    # 全停只看到能开仓的那一分钟为止，后来才停的不能替前面漏的开脱。
    pytest.param([], [DENIED], False, dict(log=said(("26 00:59:30", BEAT % "PAUSED"), ("26 01:01:01", BEAT % "PAUSED"))), id="paused-before"),
    pytest.param([], [MISS], True, dict(log=said(("26 01:00:10", BEAT % "RUNNING"), ("26 01:30:00", BEAT % "PAUSED"))), id="paused-after"),
    # 先拒后放行，发单没成，是真漏。最后还是拒的才算拒单，临发单时守护收回许可也算。
    pytest.param([], [MISS], True, dict(log=said(("26 01:00:03", NO), ("26 01:00:08", FAIL + "rejected"))), id="denied-then-failed"),
    pytest.param([], [MISS], True, dict(log=said(("26 01:00:03", TRY), ("26 01:00:03", NO), ("26 01:00:08", TRY))), id="denied-then-lost"),
    pytest.param([], [DENIED], False, dict(log=said(("26 01:00:03", FAIL + "rejected"), ("26 01:00:08", TRY), ("26 01:00:08", NO))), id="failed-then-denied"),
    pytest.param([], [DENIED], False, dict(log=said(("26 01:00:03", TRY), ("26 01:00:03", FAIL + "Could not create market sell order. Message: entry permission expired"))), id="permission-expired"),
    # 读不到起算时间，策略会一直拒单，照报。
    pytest.param([], [MISS], True, dict(key="trial.Z", log=DENY), id="no-start-denied"),
    pytest.param([], [MISS], True, dict(key="trial.Z", log=DENY, toy=("A.1", "RangeShort"),
        config=dict(撤下=dict(RangeShort=dict(天=30, 基点=-1000, 笔=20)))), id="range-no-start"),
    # 下架：当时已剔除的不写，后来才剔的照报，没日志的记未知。
    pytest.param([], [], False, dict(markets=SOON, log=said(("26 00:40:00", GONE), ("26 01:10:00", GONE))), id="delist-before"),
    pytest.param([], [MISS], True, dict(markets=SOON, log=said(("26 00:40:00", BEAT % "RUNNING"), ("26 10:00:00", GONE))), id="delist-after"),
    pytest.param([], [unsure("下架，看不出当时在不在名单")], False, dict(markets=SOON), id="delist-unknown"),
    # 现场名单筛掉的币不算：配置里两个币，筛完只剩头一个。
    pytest.param([], [MISS], True, dict(config=dict(pairlists=[dict(method="StaticPairList"), dict(method="OffsetFilter", number_assets=1)],
                                                    exchange=dict(name="binance", pair_whitelist=["AAVE/USDT:USDT", LINK]))), id="list-filtered"),
    # 没标签的原生存 NULL，和有标签的读在一列会变成 NaN。
    pytest.param([LIVE | dict(strategy="Older", enter_tag=None), OLD], [], False, dict(start=0.1), id="legacy-null"),
    # 换版日，旧策略有标签的单：新标签起算前的不判；之后的，标签已撤，重放不出来，记未知。标签还在的照判。
    pytest.param([LIVE | dict(strategy="Older", enter_tag="B.1")], [], False, dict(start=0.1, old="trial.B"), id="retired-before"),
    pytest.param([LIVE | dict(strategy="Toy", enter_tag="B.1", open_date=9002, close_date=9900)], [("未知：换版前的标签", 0, 0.1, 1802)], True, dict(start=0.1, old="trial.B"), id="retired-after"),
    pytest.param([LIVE | dict(strategy="Older", open_date=9002)], [("不该开开了", 0, 0.1, 1802)], True, dict(start=0.1), id="older-same-tag"),
    pytest.param([LIVE | dict(strategy="Toy", enter_tag="B.1", open_date=7202)], [("不该开开了", 0, 0.1, 2)], True, dict(start=0.1), id="never-listed-tag"),
    # 唯一的仓位被别的币占着，原生不会再开。收线后一分钟内让出来的、还有空位的、先试过这个币才被占的，照报。
    pytest.param([HELD], [FULL], False, dict(start=0.01), id="slot-older"),
    pytest.param([LIVE | dict(pair=LINK)], [SAME, FULL], False, {}, id="slot-same-minute"),
    pytest.param([HELD | dict(close_date=3650)], [MISS], True, dict(start=0.01), id="slot-freed"),
    pytest.param([HELD], [MISS], True, dict(start=0.01, config=dict(max_open_trades=2)), id="slot-spare"),
    pytest.param([HELD], [MISS], True, dict(start=0.01, config=dict(max_open_trades=-1)), id="slot-endless"),
    pytest.param([LIVE | dict(pair=LINK)], [SAME, MISS], True, dict(log=said(("26 01:00:01", TRY), ("26 01:00:01", FAIL + "rejected"))), id="slot-after-failure"),
    # 差一个步长不算不符，但超过最小仓另发 size 提醒，除非成交价低，说得通。
    pytest.param([LIVE | dict(amount=0.2)], [("", 0.1, 0.2, 2)], False, dict(size=True), id="size-double"),
    pytest.param([LIVE | dict(amount=0.4)], [("", 0.3, 0.4, 2)], False, dict(size=True, markets=dear(25)), id="size-over"),
    pytest.param([LIVE | dict(amount=0.4, open_rate=68)], [("", 0.3, 0.4, 2)], False, dict(size=False, markets=dear(25)), id="size-cheaper"),
    # 2026.12 取整后再核最低成交额。0.2 × 90 只有 18，低于 20，须升到 0.3。
    pytest.param([LIVE | dict(amount=0.3)], [("", 0.3, 0.3, 2)], False, dict(size=False, markets=dear(20)), id="size-one-more-step"),
    # 白天带仓换过版：现场这一版说不准换版前的事，那时对不上的写未知，不发提醒；换上以后的照判。读不到哪一刻换的，照旧全判。
    pytest.param([], [unsure("换版前")], False, dict(deploy=swap(7200)), id="swap-missed-before"),
    pytest.param([], [MISS], True, dict(deploy=swap(1800)), id="swap-missed-after"),
    pytest.param([], [MISS], True, dict(deploy=swap(80000)[:-1] + f', "same": {int(DAY.timestamp())}}}'), id="swap-guard-only"),
    pytest.param([LIVE], [SAME], False, dict(deploy=swap(80000)), id="swap-same"),
    pytest.param([LIVE | dict(open_date=18012)], [("未知：换版前", 0, 0.1, 12), unsure("换版前")], False, dict(deploy=swap(20000)), id="swap-extra-before"),
    pytest.param([LIVE | dict(open_date=18012)], [("不该开开了", 0, 0.1, 12), unsure("换版前")], True, dict(deploy=swap(10000)), id="swap-between"),
    pytest.param([LIVE | dict(close_date=30000)], [("未知：换版前", 0.1, 0.1, 2)], False, dict(deploy=swap(40000)), id="swap-closed-early-before"),
    pytest.param([LIVE | dict(close_date=30000)], [("开平差超过 1 小时", 0.1, 0.1, 2)], True, dict(deploy=swap(20000)), id="swap-closed-early-after"),
    # 21:00 该平。换版后新版也一直没平的照报，隔两天还没平也报。新版一起来就平掉的，分不清，写未知。
    pytest.param([LIVE | dict(close_date=None)], [("开平差超过 1 小时", 0.1, 0.1, 2)], True, dict(deploy=swap(77400)), id="swap-overdue-held"),
    pytest.param([LIVE | dict(close_date=None)], [("开平差超过 1 小时", 0.1, 0.1, 2)], True, dict(deploy=swap(77400), days=2), id="swap-overdue-days"),
    pytest.param([LIVE | dict(close_date=80400)], [("未知：换版前", 0.1, 0.1, 2)], False, dict(deploy=swap(79800)), id="swap-overdue-closed"),
    pytest.param([LIVE | dict(amount=0.3)], [("未知：换版前", 0.1, 0.3, 2)], False, dict(deploy=swap(7200)), id="swap-size-before"),
    pytest.param([], [MISS], True, dict(deploy='{"commit": "x"}'), id="swap-unwritten"),
    pytest.param([], [MISS], True, dict(deploy="{坏"), id="swap-broken"),
])
def test_replay(tmp_path, live, rows, event, env):
    env, now = stage(tmp_path, live, env)
    with pytest.raises((ValueError, KeyError)) if rows is None else nullcontext():
        assert run(tmp_path, env, now) == sum(r[0].startswith("未知") for r in rows)  # 有未知，这次运行要报失败
    risk, name = tmp_path / "risk", f"replay-{now - pd.Timedelta(days=1):%F}"
    report, items = ({p.stem: json.loads(p.read_bytes()) for p in folder.glob("replay-*")} for folder in (risk, risk / "events"))
    assert {k: [(r["diff"], r["want"], r["got"], r["delay"]) for r in v] for k, v in report.items()} == ({} if rows is None else {name: rows})
    if env["toy"][1] == "hours=200": assert report[name][0]["want_close"] is None
    assert {k: (v["id"], v["kind"]) for k, v in items.items()} == ({name: (name, "replay")} if event else {})
    if "size" in env: assert [json.loads(p.read_bytes())["kind"] for p in (risk / "events").glob("size-*")] == ["size"] * env["size"] and report[name][0]["over"] is env["size"]


def test_fills():
    # 历史成交仍影响可用余额。按均价结转本钱，落袋扣两头手续费，没成交的不算。
    order = lambda side, price, size, **k: SimpleNamespace(**dict(ft_is_open=False, safe_filled=size, ft_order_side=side, safe_price=price, order_date=None, order_filled_utc=DAY) | k)
    trade = SimpleNamespace(is_short=False, entry_side="buy", exit_side="sell", fee_open=.0005, fee_close=.0005, open_date_utc=DAY, orders=[
        order("buy", 1600, .2), order("sell", 1700, .1), order("stoploss", 1500, 0), order("buy", 1800, .1), order("buy", 1800, .1, ft_is_open=True), order("stoploss", 1700, .2)])
    assert [(round(f.left, 6), round(f.stake, 6), round(f.gain, 6)) for f in replay.fills(trade)] == [
        (.2, 320, 0), (.1, 160, 9.835), (.2, 340, 9.835), (0, 0, 9.495)]


@pytest.mark.parametrize("changes,amount,diff", [
    ([(3603, .1), (6002, -.1)], .1, "重复入场、提前部分平仓"),  # 最后回到最小仓
    ([(6002, -.01)], .09, "提前部分平仓"),
    ([(75600, -.05)], .05, ""),  # 同次平仓拆成两张
])
def test_whole_position(tmp_path, changes, amount, diff):
    trade = LIVE | dict(enter_tag="RangeShort", amount=amount, exit_reason="custom_exit")
    fills = [(3602, 90, .1), *((at, 90, qty) for at, qty in changes), (75602, 90, -amount)]
    markets = [m | dict(precision=dict(amount=.01, price=.01)) for m in MARKETS]
    env, now = stage(tmp_path, [trade], dict(toy=("A.1", "RangeShort"), key="trial.RangeShort", fills=fills,
        markets=markets, config=dict(撤下=dict(RangeShort=dict(天=30, 基点=-1000, 笔=20)))))
    assert run(tmp_path, env, now) == 0
    row, = json.loads((tmp_path / "risk/replay-2026-04-26.json").read_bytes())
    assert row["diff"] == diff
    assert (tmp_path / "risk/events/replay-2026-04-26.json").exists() == bool(diff)


@pytest.mark.parametrize("rate,opened,end,stop,reason,expected,added", [
    (87, 3602, 7203, 84, "range_target", 7200, 0),  # 接手时 01:59:30，整点才看见第一根合格收盘
    (90, 3602 - 3 * 86400, 7180, 86, "range_timeout", 7170, 0),  # 原仓已过期，不重新起算
    (90, 3602, 18002, 89, "stop_loss", 18000, 0),  # 已收紧到 89，不能退回 85.5
    (90, 3602, None, 86, None, None, 0),
    pytest.param(90, 3602, None, 86, None, None, .2, id="added-after-deploy"),
    (87, 3602, 7210, 84, "range_target", 7200, 0),  # 时间对上，退出理由不同
    (87, 3602, None, 84, "range_target", 7200, 0),  # 该退未退
])
def test_handover(tmp_path, rate, opened, end, stop, reason, expected, added):
    pair = "ETH/USDT:USDT"
    rules = {tag: dict(天=days, 基点=-1000, 笔=20) for tag, days in (("RangeLong", 30), ("RangeShort", 30))}
    toy = TOY + """
    @staticmethod
    def range_exit(trade, current_time, bars):
        if current_time >= trade.date_entry_fill_utc + timedelta(hours=72): return "range_timeout"
        if bars is not None and bars.date.iloc[-1] + timedelta(hours=1) > trade.date_entry_fill_utc and bars.close.iloc[-1] >= trade.open_rate * 1.03:
            return "range_target"
"""
    actual = {7210: "range_timeout", 18002: "stoploss_on_exchange", None: None}.get(end, reason)
    trade = LIVE | dict(pair=pair, is_short=False, enter_tag="ETHBreak", open_rate=rate, open_date=opened, close_date=end,
                        exit_reason=actual, stop_loss=stop)
    markets = [*MARKETS, MARKETS[0] | dict(id="ETHUSDT", symbol=pair, base="ETH")]
    if added:
        trade["amount"] = round(trade["amount"] + added, 3)
    env, now = stage(tmp_path, [trade], dict(toy=(TOY, toy), coins=["ETH"], markets=markets, key="trial.RangeLong", old="trial.ETHBreak", start=7170/86400,
                                              deploy=swap(7190), fills=[(opened, rate, .1), (7200, rate, added)] if added else None,
                                              dip=True, config=dict(exchange=dict(name="binance", pair_whitelist=[pair]), 撤下=rules)))
    assert run(tmp_path, env, now) == 0
    row, = json.loads((tmp_path / "risk/replay-2026-04-26.json").read_bytes())
    assert row["want_close"] == (str(DAY + pd.Timedelta(seconds=expected)) if expected else None)
    assert (row["side"], row["exit"], row["want_exit"]) == ("long", trade["exit_reason"], reason)
    if added:
        assert row["diff"] == "重复入场、数量差超过一个下单步长"
        assert row["over"] and (tmp_path / "risk/events/size-1.json").exists()
        assert (tmp_path / "risk/events/replay-2026-04-26.json").exists()
    else:
        assert row["diff"] == ("开平差超过 1 小时" if reason and not end else "平仓理由不符" if end == 7210 else "")


def test_rollback_keeps_old_position(tmp_path):
    # 换回原策略只退代码，库里还留着区间启用时刻。原策略不应调用区间的退出方法。
    pair = "ETH/USDT:USDT"
    old = TOY.replace("enter_short", "enter_long").replace("A.1", "ETHBreak").replace("hours=20", "hours=100")
    markets = [*MARKETS, MARKETS[0] | dict(id="ETHUSDT", symbol=pair, base="ETH")]
    config = dict(exchange=dict(name="binance", pair_whitelist=[pair]), position_adjustment_enable=False,
                  撤下=dict(ETHBreak=dict(天=0, 基点=-2550, 笔=20)))
    trade = LIVE | dict(pair=pair, is_short=False, enter_tag="ETHBreak", close_date=None, stop_loss=86)
    env, now = stage(tmp_path, [trade], dict(toy=(TOY, old), coins=["ETH"], markets=markets, key="trial.ETHBreak",
                                              deploy=swap(7200), config=config))
    KeyValueStore.store_value("trial.RangeLong", int(DAY.timestamp()) + 7170)
    assert run(tmp_path, env, now) == 0
    row, = json.loads((tmp_path / "risk/replay-2026-04-26.json").read_bytes())
    assert row["diff"] == "" and row["want"] == row["got"] == .1 and row["want_exit"] is None


RANGES = {tag: dict(天=30, 基点=-1000, 笔=20) for tag in ("RangeLong", "RangeShort")}


@pytest.mark.parametrize("tag", RANGES)
@pytest.mark.parametrize("days,n,opposite,expected", [
    (-30, 0, False, []), (-9, 20, False, []), (-9, 1, False, ["未知：实付未核"]), (-9, 20, True, ["该开没开"]),
])
def test_two_trials(tmp_path, tag, days, n, opposite, expected):
    # 只下得到预热起点前 3 个完整日。对面的起算、笔数和未核实付不能拦住本边。
    other, = RANGES.keys() - {tag}
    past = other if opposite else tag
    old = OLD | dict(pair=LINK, enter_tag=past, is_short=past == "RangeShort")
    toy = DAILY[1].replace("{}, 201", "{}, 4").replace("rolling(200).mean()", "rolling(3).min()").replace("A.1", tag)
    if tag == "RangeLong": toy = toy.replace("enter_short", "enter_long")
    env, now = stage(tmp_path, [old] * n, dict(toy=(TOY, toy), days_available=5, key="trial." + tag, start=days, config=dict(撤下=RANGES)))
    KeyValueStore.store_value("trial." + other, int(DAY.timestamp()) - 31 * 86400)
    run(tmp_path, env, now)
    assert [r["diff"] for r in json.loads((tmp_path / "risk/replay-2026-04-26.json").read_bytes())] == expected


@pytest.mark.parametrize("at,short,pair,opened,expected", [
    (0, False, LIVE["pair"], False, ["该开没开"]), (1, False, LIVE["pair"], False, []),
    (1, False, LIVE["pair"], True, ["不该开开了"]), (1, True, LIVE["pair"], False, ["该开没开"]),
    (1, False, LINK, False, ["该开没开"]),
])
def test_retouch_after_stop(tmp_path, at, short, pair, opened, expected):
    # 00:00 开盘的信号到 01:00 才用。00:00:01 成交就不能沿用，哪怕止损的是交接前的旧标签。
    old = OLD | dict(open_date=-7200, close_date=at+6, pair=pair, is_short=short, enter_tag="ETHBreak", exit_reason="stoploss_on_exchange")
    stop = Order(ft_pair=pair, ft_order_side="stoploss", ft_amount=.1, ft_price=89, filled=.1, status="closed", ft_is_open=False,
                 order_id="old-stop", order_filled_date=(DAY + pd.Timedelta(seconds=at)).to_pydatetime())
    live = [old]
    if opened: live.append(LIVE | dict(enter_tag="RangeLong", is_short=False, exit_reason="custom_exit"))
    toy = TOY.replace("enter_short", "enter_long").replace("A.1", "RangeLong")
    env, now = stage(tmp_path, live, dict(extra={0: [stop]}, toy=(TOY, toy), key="trial.RangeLong", config=dict(撤下=RANGES)))
    run(tmp_path, env, now)
    assert [r["diff"] for r in json.loads((tmp_path / "risk/replay-2026-04-26.json").read_bytes()) if r["tag"] == "RangeLong"] == expected


@pytest.mark.parametrize("native,net,checked,log,opened,expected", [
    (-.89972959, "-0.90040505", 0, "", False, []),  # 漏末笔负资金费，实付已过线
    (-.90000000, "-0.89959497", 0, "", False, ["该开没开"]),  # 漏正资金费，原生提前停
    (-.89999999, "-0.90000000", 0, "", False, []),  # 一格尾差恰到线
    (-.89999999, "-0.90000000", 0, "", True, ["不该开开了"]),
    (-.90000000, "-0.89999999", 0, "", True, [""]),
    (-.1, "-0.1", 3604, DENY, False, ["denied"]),  # 01:00:03.120 拒，04 秒才核平
    (-.1, "-0.1", 3604, DENY + said(("26 01:00:05", FAIL + "rejected")), False, ["该开没开"]),
    (-.1, "-0.1", 3604, "", False, ["未知：实付未核"]),
    (-.1, "-0.1", 3604, "", True, ["未知：实付未核"]),
    (-.1, "-0.1", None, "", False, ["未知：实付未核"]),
    (-.1, "-0.1", None, DENY, False, ["denied"]),
    (-.1, "-0.1", None, "", True, ["未知：实付未核"]),
    (-.1, "-0.1", "错单", "", False, ["未知：实付未核"]),
])
def test_paid_trial(tmp_path, native, net, checked, log, opened, expected):
    from ops.research.流水 import order_digest
    tag = "RangeShort"
    live = [OLD | dict(enter_tag=tag, pair=LINK, close_profit_abs=native)]
    if opened: live.append(LIVE | dict(enter_tag=tag, exit_reason="custom_exit"))
    stop = Order(ft_pair=LINK, ft_order_side="stoploss", ft_amount=.1, ft_price=99, filled=.1, status="closed", ft_is_open=False,
                 order_id="old-stop", order_filled_date=(DAY - pd.Timedelta(seconds=500000)).to_pydatetime())
    env, now = stage(tmp_path, live, dict(extra={0: [stop]}, log=log, toy=("A.1", tag), key="trial." + tag,
                      config=dict(撤下={tag: dict(天=30, 基点=-1000, 笔=20)}, max_open_trades=-1)))
    if checked is not None:
        orders = [dict(order_id="0.0", ft_order_side="sell", filled=.1)]
        if checked != "错单": orders.append(dict(order_id="old-stop", ft_order_side="stoploss", filled=.1))
        proof = dict(version=1, trade_id=1, pair=LINK, is_short=True, enter_tag=tag,
                     checked_ms=int(DAY.timestamp() + (checked if type(checked) is int else 0))*1000,
                     orders=order_digest(dict(orders=orders)), quote="9", net=net)
        (tmp_path / "risk/trial-1.json").write_text(json.dumps(proof))
    unknown = run(tmp_path, env, now)
    assert [r["diff"] for r in json.loads((tmp_path / "risk/replay-2026-04-26.json").read_bytes())] == expected
    assert unknown == sum(s.startswith("未知") for s in expected)
    assert (tmp_path / "risk/events/replay-2026-04-26.json").exists() == bool(set(expected) & {"该开没开", "不该开开了"})


@pytest.mark.parametrize("kind", ["sync", "async", "归档"])
@pytest.mark.parametrize("status", [418, 429])
def test_read_limit(tmp_path, monkeypatch, kind, status):
    # 首次拒绝就停，不试下一币。十分钟后定时重启也不再发，到期才重新查。
    import asyncio, time
    from freqtrade.exchange import binance_public_data as archive
    env, now = stage(tmp_path, [], dict(config=dict(exchange=dict(name="binance", pair_whitelist=[LIVE["pair"], LINK]))))
    risk, seen, start = tmp_path / "risk", [], int(now.timestamp())
    clock = [start]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    delay = 300 if kind == "async" else 3600
    headers = {"Retry-After": str(delay) if kind == "async" or status == 429 else "4"}
    body = f"IP banned until {(start+3600)*1000}" if status == 418 and kind != "async" else ""
    async def read(**kw): return body
    def next_page(config, exchange):
        for _ in range(2):
            seen.append((clock[0], config.get("no_parallel_download")))
            if kind == "归档":
                async def get():
                    async with archive.aiohttp.ClientSession() as s:
                        if callable(s.raise_for_status):
                            await s.raise_for_status(SimpleNamespace(status=status, headers=headers, text=read))
                asyncio.run(get())
            else:
                ex = exchange._api_async if kind == "async" else exchange._api
                ex.on_rest_response(status, "", "", "GET", headers, body, {}, None)
        raise AssertionError("重复读取")
    original = archive.aiohttp
    with (patch("ccxt.async_support.binance.binance.fetch_markets", return_value=env["markets"]),
          patch("ccxt.binance.binance.fetch_time", return_value=start*1000),
          patch.object(replay, "download_data", next_page)):
        for backup in (".look-after", ".read-after"):
            (risk / backup).write_text(str(start+1200))
            with pytest.raises(SystemExit, match="退避"):
                replay.replay(tmp_path / "state", risk, tmp_path / "config.json", tmp_path, now)
            assert not seen
            (risk / backup).unlink()
        for elapsed in [0, min(delay//2, 600), delay-1, delay]:
            clock[0] = start + elapsed
            try:
                with pytest.raises(SystemExit, match="退避"):
                    replay.replay(tmp_path / "state", risk, tmp_path / "config.json", tmp_path, now)
            finally: Backtesting.cleanup()
            assert archive.aiohttp is original and not list(risk.glob("replay-*.json"))
    assert seen == [(start, True), (start+delay, True)]


@pytest.mark.parametrize("case,diff", [
    ("两单", ""), ("打分未发", "未知"), ("错号", "未知"), ("重号", "未知"), ("缺参数", "未知"),
    ("委托早于收线", "不该开开了"), ("数量变了", "委托数量不符"), ("止盈变了", "止盈价不符"),
    ("原生止损", ""), ("成交时间不明", "未知"), ("没有留档", "未知"),
    ("未收完", "不该开开了"), ("价格变了", "不该开开了"), ("止损变了", "止损价不符"),
])
def test_minute_orders(tmp_path, case, diff):
    # 同一小时两笔，按委托号分别对。挂单第 48 秒发出，旧版的整点后 30 秒提醒不适用。
    toy = TOY.replace('"1h"', '"1m"') + """
    @staticmethod
    def replay_quote(mean, sigma, change, previous, tick): return -1, mean + 3
    @staticmethod
    def replay_exits(side, entry, sigma, liquidation, tick): return entry - 2, entry + 5
"""
    live, extra, records = [], {}, []
    for i, at in enumerate([4668, 5268]):
        stopped = i == 0 and case == "原生止损"
        live.append(LIVE | dict(enter_tag="LeadLimit", open_date=at, close_date=at+300, leverage=10,
                                exit_reason="stoploss_on_exchange" if stopped else "target",
                                liquidation_price=98, close_rate=95 if stopped else 88))
        def child(side, price, fill):
            return Order(ft_pair=LIVE["pair"], ft_order_side=side, ft_amount=.1, ft_price=price, filled=fill,
                         status="closed" if fill else "canceled", ft_is_open=False, order_id=f"{i}.{side}",
                         stop_price=price if side == "stoploss" else None, order_filled_date=None if i == 0 and case == "成交时间不明" else (DAY + pd.Timedelta(seconds=at+300)).to_pydatetime())
        extra[i] = [child("buy", 89 if i == 0 and case == "止盈变了" else 88, 0 if stopped else .1),
                    child("stoploss", 94 if i == 0 and case == "止损变了" else 95, .1 if stopped else 0)]
        stamp = DAY + pd.Timedelta(seconds=at)
        records.append(dict(time=stamp.isoformat(), pair=LIVE["pair"], side="short", price=90, native_price=90,
                            decision=(stamp.floor("min") - pd.Timedelta("1min")).isoformat(), tick=.01, step=.1,
                            mean=87, sigma=.02, change=.01, amount=.1, trade_id=i+1, order_id=f"{i}.0"))
    if case == "委托早于收线":
        records[0].update({k: (pd.Timestamp(records[0][k]) + pd.Timedelta("1min")).isoformat() for k in ("time", "decision")})
    if case == "数量变了": records[0]["amount"] = .2
    if case == "未收完": records[0]["decision"] = records[0]["time"]
    if case == "错号": records[0]["trade_id"] = 2
    if case == "价格变了": records[0]["mean"] = 90
    if case == "重号": records.append(records[0])
    if case == "缺参数": del records[0]["sigma"]
    (tmp_path / "state").mkdir()
    if case == "打分未发":
        (tmp_path / "state/lead_scores.jsonl").write_text(json.dumps(records.pop(0)))
    if case != "没有留档":
        (tmp_path / "state/lead_orders.jsonl").write_text("".join(json.dumps(r)+"\n" for r in reversed(records)))
    env, now = stage(tmp_path, live, dict(extra=extra, sigma=.02, toy=(TOY, toy), config=dict(timeframe="1m")))
    assert run(tmp_path, env, now) == int(diff == "未知") + (case == "没有留档")
    rows = json.loads((tmp_path / "risk/replay-2026-04-26.json").read_bytes())
    assert len(rows) == 2 and (rows[0]["diff"].startswith("未知") if diff == "未知" else rows[0]["diff"] == diff)
    if case == "没有留档":
        assert rows[1]["diff"].startswith("未知")
    else:
        assert rows[1]["diff"] == "" and rows[1]["delay"] == 48 and rows[1]["want"] == rows[1]["got"] == .1
    assert (tmp_path / "risk/events/replay-2026-04-26.json").exists() == (diff not in ("", "未知"))
