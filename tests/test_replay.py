from types import SimpleNamespace
# 对答案。策略、配置、行情、交易库、日志和守护账都是现造的，不联网，换生产策略和名单不用改这里。只把下载换成造行情，回测和读库全走原生。
# 小策略每天 01:00 开空 0.1，拿 20 小时，21:00 平。价格一直是 90，两个币一样。
import json, subprocess
from contextlib import nullcontext
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse
from freqtrade.optimize.backtesting import Backtesting
from freqtrade.persistence import KeyValueStore, Order, Trade, init_db
import numpy as np, pandas as pd, pytest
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
BEAT = "Bot heartbeat. PID=1, version='2026.11', state='%s'"
GONE, SOON = "Removed AAVE/USDT:USDT from whitelist, because it will be delisted on 2026-05-06 09:00:00.", [
    MARKETS[0] | dict(info=dict(deliveryDate=1778058000000)), *MARKETS[1:]]
unsure = lambda why: ("未知：" + why, 0.1, 0, None)
LOST, FULL = unsure("没有这一刻的实盘日志"), ("仓满", 0.1, 0, None)
HELD = LIVE | dict(pair=LINK, strategy="Older", enter_tag="", open_date=-7200)  # 旧策略早就占着唯一的仓位
swap = lambda s: json.dumps(dict(commit="x", verified=int(DAY.timestamp()) + s))  # 换版记录，当天零点后几秒核过
dear = lambda usd: [m | dict(limits=m["limits"] | dict(cost=dict(min=usd, max=None))) for m in MARKETS]



# 小策略改成要有 20 根以上的日线才开。
DAILY = "self.startup_candle_count = 0", """plain = self.populate_entry_trend
        self.populate_entry_trend = lambda d, meta: plain(d, meta) if len(self.dp.get_pair_dataframe(meta["pair"], "1d")) > 20 else d"""


# 交易所止损。小策略的止损是空单开仓价往上 5%，94.5。真钱 05:00:20 被扫掉。
STOPPED = LIVE | dict(close_date=18020, exit_reason="stoploss_on_exchange", stop_loss=94.5)
EARLY = ("开平差超过 1 小时", 0.1, 0.1, 2)


def market(env, now):
    def download(config, _):
        Path(config["datadir"], "futures").mkdir(exist_ok=True)
        for coin, frame, kind in [(c, *config["timeframes"], k) for c in env["coins"] for k in config["candle_types"]]:
            step, bar = ("8h", dict(funding_rate=0.0)) if kind == "funding_rate" else (pd.Timedelta(frame), dict.fromkeys(["open", "high", "low", "close", "volume"], 90.0))
            if kind == "funding_rate" and env.get("dense"):
                step = "4h"
            times = pd.date_range(pd.Timestamp(int(config["timerange"][:-1]), unit="s", tz="UTC").ceil(step),
                                  now.floor("h") - pd.Timedelta(hours=9 if kind == env["short"] else 0), freq=step, inclusive="left")
            if env.get("gap") == frame and kind == env.get("gone", "futures"):
                times = times.delete(3)
            if kind == "funding_rate" and coin in env.get("switch", ()):
                # 照 INITUSDT 2026-12-22 的真样子：每 4 小时一次，08 点后改每小时，收两次，12 点回到 4 小时，一期不缺。
                cut = now.floor("D") - pd.Timedelta("40h")
                times = pd.date_range(times[0], now.floor("h"), freq="4h", inclusive="left").union([cut + pd.Timedelta(hours=h) for h in (1, 2)])
            if kind == "funding_rate" and "miss_fee" in env:
                times = times.delete(env["miss_fee"])
            bars = pd.DataFrame(dict(date=times, **bar))
            if "path" in env and kind != "funding_rate":  # 整点换价：(离当天零点几秒起, 价)
                for at, price in env["path"]: bars.loc[bars.date >= DAY + pd.Timedelta(seconds=at), ["open", "high", "low", "close"]] = float(price)
                for at, price in env["path"] if frame == "1d" else (): bars.loc[bars.date + pd.Timedelta(frame) > DAY + pd.Timedelta(seconds=at), "close"] = float(price)
                if kind == "futures" and frame == "1m":
                    for at, name, price in env.get("touch", ()): bars.loc[bars.date == DAY + pd.Timedelta(seconds=at), [*{name, "high"}]] = float(price)
            for at, price in env.get("spike", {}).get(kind, ()) if frame == "1m" else ():  # 这一分钟往上扎到 price 又回来
                bars.loc[bars.date == DAY + pd.Timedelta(seconds=at), "high"] = price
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


@pytest.mark.parametrize("fault,ok", [("", True), ("少尾", False), ("缺中", False), ("空", False)])
def test_taker(tmp_path, fault, ok):
    # 策略要看主动买成交额的，回放前补一份公开小时线，名单里每个币一份。缺一根就不比。不看的不问币安。
    toy = TOY.replace("        self.mark = ", "        self.seen = self._taker(meta['pair'])\n        self.mark = ") + """
    def _taker(self, pair):
        import pandas as pd
        from pathlib import Path
        bars = pd.read_feather(Path(self.config["datadir"]) / "taker" / f"{pair.split('/')[0]}USDT-1h.feather")
        assert list(bars.columns) == ["date", "close", "quote", "buy"] and tuple(bars.iloc[-1][1:]) == (4.0, 7.0, 10.0)
        return bars
"""
    (tmp_path / "toy.py").write_text(toy)
    (tmp_path / "config.json").write_text(json.dumps(CONFIG | dict(exchange=dict(name="binance", pair_whitelist=["AAVE/USDT:USDT", LINK]))))
    end, asked = DAY + pd.Timedelta("24h"), []
    def get(url, timeout):
        asked.append(url)
        times = pd.date_range(end=end - pd.Timedelta("1h"), periods=30, freq="h")
        times = {"少尾": times[:-1], "缺中": times.delete(3), "空": times[:0]}.get(fault, times)
        return nullcontext(BytesIO(json.dumps([[int(t.timestamp() * 1000), *map(str, range(1, 12))] for t in times]).encode()))
    with patch("ccxt.async_support.binance.binance.fetch_markets", return_value=MARKETS), market(dict(coins=["AAVE", "LINK"], short=""), end), patch.object(
            replay, "urlopen", get), nullcontext() if ok else pytest.raises(ValueError, match="行情没下全，不比"):
        back, wants, *_ = replay.simulate(tmp_path / "config.json", tmp_path, tmp_path, DAY - pd.Timedelta("1h"), end, [])
        assert len(wants) == 2 and [u.split("symbol=")[1] for u in asked] == [f"{c}USDT&interval=1h&limit=1000&endTime={end.timestamp() * 1000 - 1:.0f}" for c in ("AAVE", "LINK")]
    Backtesting.cleanup()


DEEP = """
    def _deep(self, last):
        import pandas as pd
        from pathlib import Path
        return {k: pd.read_feather(Path(self.config["datadir"]) / "D-01" / f"{k}.feather").set_index("date").loc[:last] for k in "cvbda"}
"""


@pytest.mark.parametrize("fault", ["", "没存", "过期", "撤了"])
def test_books(tmp_path, fault):
    # 策略要看盘口的：盘口用实盘存下的，小时线按同一段、同一批合约重取，名单外的也要。没存或过期就说没备齐，别的照比，不抛错。
    # 顺带把要的权重减半，和守护、实盘加起来不碰币安的上限。
    (tmp_path / "toy.py").write_text(TOY + DEEP)
    (tmp_path / "config.json").write_text(json.dumps(CONFIG | dict(撤下=CONFIG["撤下"] | dict.fromkeys(["D-01"] * (fault != "撤了"), {}))))
    end, asked, saved = DAY + pd.Timedelta("23h") + pd.Timedelta("1h"), [], tmp_path / "saved"
    hours = pd.date_range(end=end - pd.Timedelta(hours=8 if fault != "过期" else 16), periods=1200, freq="h", name="date")
    names = ["AAVEUSDT", "币安人生USDT", "新USDT"]  # 新的那个只有最后 10 根，另有一个 100 根前下架的
    if fault != "没存":
        saved.mkdir()
        for i, k in enumerate("da"): pd.DataFrame(i + 1.5, hours, [*names, "旧USDT", "空USDT"]).reset_index().to_feather(saved / f"{k}.feather")
    def get(url, timeout):
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        asked.append(q["symbol"])
        first, final = (pd.Timestamp(int(q[k]), unit="ms", tz="UTC") for k in ("startTime", "endTime"))
        have = hours[-10:] if q["symbol"] == "新USDT" else hours[:-100] if q["symbol"] == "旧USDT" else hours[:0] if q["symbol"] == "空USDT" else hours
        page = have[(have >= first) & (have <= final)][:int(q["limit"])]
        return nullcontext(BytesIO(json.dumps([[int(t.timestamp() * 1000), "0", "0", "0", str(t.day), "7", 0, "0", 0, "3", "0", "0"] for t in page]).encode()))
    with patch("ccxt.async_support.binance.binance.fetch_markets", return_value=MARKETS), market(dict(coins=["AAVE"], short=""), end), patch.object(replay, "urlopen", get), patch.object(replay.time, "sleep"):
        back, wants, _, strategy, exchange, _, ready = replay.simulate(tmp_path / "config.json", tmp_path, tmp_path, DAY - pd.Timedelta("1h"), end, [], saved)
    Backtesting.cleanup()
    assert len(wants) == 1 and ready is (fault in ("", "撤了")) and exchange._api_async.rateLimit == exchange._api.rateLimit == 100
    if fault:
        assert not asked and not (tmp_path / "D-01").exists()
        return
    assert {s: asked.count(s) for s in asked} == {names[0]: 3, names[1]: 3, names[2]: 1, "旧USDT": 4, "空USDT": 1}  # 下架的多问一次才知道没了
    tables = strategy._deep(end)
    assert all(t.index.equals(hours) and list(t) == [*names, "旧USDT", "空USDT"] and set(t.dtypes) == {np.dtype(float)} for t in tables.values())
    assert (tables["c"][names[1]] == hours.day).all() and (tables["v"][names[0]] == 7).all() and (tables["b"][names[0]] == 3).all() and (tables["d"] == 1.5).all(axis=None) and (tables["a"] == 2.5).all(axis=None)
    assert tables["c"][names[2]].notna().sum() == 10 and tables["c"].旧USDT.notna().sum() == 1100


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
        ft_is_open=False, status="closed", filled=abs(size)) for j, (at, price, size) in enumerate(env.get("fills") or [(env.get("sent", t["open_date"]), t["open_rate"], t["amount"])])]) | {
        k: t[k] and (DAY + pd.Timedelta(seconds=t[k])).to_pydatetime() for k in ("open_date", "close_date")}) for i,t in enumerate(live))
    Trade.commit()
    env["down"] and Trade.session.get_bind().dispose()
    subprocess.run(["chmod", "-R", "a-w", state], check=True)  # 丞相上是只读挂进来的
    return env, now


def run(tmp_path, env, now):
    try:
        with patch("ccxt.async_support.binance.binance.fetch_markets", return_value=env["markets"]), \
                patch("ccxt.binance.binance.fetch_time", return_value=int(now.timestamp() * 1000)), market(env, now):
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


@pytest.mark.parametrize("live,rows", [([LIVE], [""]), ([LIVE | dict(enter_tag="D-01.474", open_date=7202)], ["未知：盘口没备齐", "该开没开"])])
def test_books_lost(tmp_path, live, rows):
    # 盘口没备齐，D-01 的真单和漏单都分不清，记未知，这次运行报失败；别的标签照判，不因为它报不符。
    env, now = stage(tmp_path, live, dict(config=dict(撤下={k: dict(天=365, 基点=-1530, 笔=9) for k in ("A", "D-01")}, max_open_trades=-1)))
    (tmp_path / "toy.py").write_text(TOY + DEEP)
    unknown = run(tmp_path, env, now)
    report = json.loads((tmp_path / "risk/replay-2026-04-26.json").read_bytes())
    assert [r["diff"] for r in report] == [*rows, "未知：盘口没备齐"] and report[-1]["tag"] == "D-01" and unknown == rows.count("未知：盘口没备齐") + 1
    assert (tmp_path / "risk/events/replay-2026-04-26.json").exists() is ("该开没开" in rows)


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
    ([], [DENIED], False, dict(log="2026-04-26 01:00:41,007 - worker - INFO - Bot heartbeat. PID=1, version='2026.11', state='PAUSED'\n")),  # 全停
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
    # 信号要看前 20 根日线的，日线也要拉够。以前不拉，真单全报成不该开。
    pytest.param([LIVE], [SAME], False, dict(toy=DAILY), id="daily"),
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
    pytest.param([LIVE | dict(amount=0.3)], [("", 0.2, 0.3, 2)], False, dict(size=False, markets=dear(20)), id="size-one-more-step"),
    # 白天带仓换过版：现场这一版说不准换版前的事，那时对不上的写未知，不发提醒；换上以后的照判。读不到哪一刻换的，照旧全判。
    pytest.param([], [unsure("换版前")], False, dict(deploy=swap(7200)), id="swap-missed-before"),
    pytest.param([], [MISS], True, dict(deploy=swap(1800)), id="swap-missed-after"),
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
        assert run(tmp_path, env, now) == sum(r[0].startswith("未知") for r in rows)  # 未知只报笔数，行情没下全才报错
    risk, name = tmp_path / "risk", f"replay-{now - pd.Timedelta(days=1):%F}"
    report, items = ({p.stem: json.loads(p.read_bytes()) for p in folder.glob("replay-*")} for folder in (risk, risk / "events"))
    assert {k: [(r["diff"], r["want"], r["got"], r["delay"]) for r in v] for k, v in report.items()} == ({} if rows is None else {name: rows})
    if env["toy"][1] == "hours=200": assert report[name][0]["want_close"] is None
    assert {k: (v["id"], v["kind"]) for k, v in items.items()} == ({name: (name, "replay")} if event else {})
    if "size" in env: assert [json.loads(p.read_bytes())["kind"] for p in (risk / "events").glob("size-*")] == ["size"] * env["size"] and report[name][0]["over"] is env["size"]


# 分步：照「以太坊分步」令另写一份小策略，不借回放的份数表。每份 142，价格整点换：01:00 开仓 1600，05:00 到 1700，08:00 起 1751，12:00 起 1840，16:00 到 2000。
STEP = """
from datetime import timedelta
from freqtrade.strategy import IStrategy
class Toy(IStrategy):
    timeframe, can_short, stoploss, minimal_roi, startup_candle_count = "1h", True, -0.05, {}, 24
    def populate_indicators(self, d, _): return d
    def populate_entry_trend(self, d, _):
        d.loc[(d.date == "2026-04-26") & (d.close > 0), ["enter_long", "enter_tag"]] = 1, "ETHBreak"
        return d
    def populate_exit_trend(self, d, _): return d
    def custom_stake_amount(self, current_rate, min_stake, **_): return 142 * (2 if current_rate < 1650 else 1) if self.position_adjustment_enable else min_stake
    def adjust_trade_position(self, trade, current_time, current_exit_rate, max_stake, **_):
        if trade.open_rate_requested >= 1650: return None
        buys, sells, held = trade.nr_of_successful_entries, trade.nr_of_successful_exits, trade.stake_amount
        if buys == 1 and held > 213: return (142 - held, "减") if current_exit_rate >= 1700 else None
        if buys > 3 or buys > 1 and trade.orders[-1].ft_order_side == "sell": return None
        if buys > 1 and current_exit_rate >= 2000: return 426 - held, "收"
        bar = self.dp.get_analyzed_dataframe(trade.pair, "1h")[0].iloc[-1]
        if buys > 2 or not trade.orders[-1].order_filled_utc < bar.date + timedelta(hours=1) == current_time: return None
        if buys == 1 and bar.close > 1750: return min(568 - held, max_stake), "追"
        if buys == 2 and bar.close >= 1840: return min(994 - held, max_stake), "满"
"""
ON = dict(position_adjustment_enable=True, 分步=dict(ETHBreak=dict(每份=142, 最多=1000, 头=1650, 减=1700, 追=1750, 满=1840, 收=2000)), 撤下=dict(ETHBreak=dict(天=365, 基点=-2550, 笔=20)),
          exchange=dict(name="binance", pair_whitelist=["ETH/USDT:USDT"]))
ETHER = [m | dict(id="ETHUSDT", symbol="ETH/USDT:USDT", base="ETH", precision=dict(amount=.001, price=.01), limits=dict(amount=dict(min=.001, max=9000), cost=dict(min=20, max=None))) for m in MARKETS[:1]] + MARKETS[1:]
HEAD, CUT, CHASE, FULL, TAKE = STEPS = (3602, 1600, .177), (18003, 1700, -.088), (32405, 1751, .243), (46805, 1840, .231), (57603, 2000, -.321)
PATH = [(-10 ** 8, 1600), (18000, 1700), (28800, 1751), (43200, 1840), (57600, 2000)]
SMALL = (3602, 1600, .013)  # 开关打开前按最小仓开的
hours = lambda *at: "".join(said((f"26 {h:02}:00:03", "User denied entry for ETH/USDT:USDT.")) for h in at)


@pytest.mark.parametrize("fills,rows,env", [
    pytest.param(STEPS, [""], {}, id="all"),
    # 手上那笔最小仓：头仓不补，也没得减，后面照表加到 4 份、7 份。没换过版就该是两份，照报。
    pytest.param([SMALL, (32405, 1751, .312), FULL, (57603, 2000, -.317)], [""], dict(deploy=swap(3700)), id="old-head"),
    pytest.param([SMALL], ["不到这一步的份数"], dict(path=PATH[:1]), id="small-head"),
    pytest.param([(3602, 1650, .086)], [""], dict(path=[(-10 ** 8, 1650), *PATH[1:]]), id="high-head"),  # 不低于 1650 只开一份，不分步
    pytest.param([(3602, 1650, .172)], ["超过这一步的份数"], dict(path=[(-10 ** 8, 1650)], size=True), id="high-head-double"),
    # 同一根线开在 1649，实盘请求价 1650。旧策略回一份，新策略回最小仓，不能拿实开量判自己。
    pytest.param([(3602, 1649, .086)], [""], dict(path=[(-10 ** 8, 1649)], ask=1650, due=.086), id="receipt-old"),
    pytest.param([(3602, 1649, .013)], ["不到这一步的份数"], dict(path=[(-10 ** 8, 1649)], ask=1650, due=.086), id="receipt-old-small"),
    pytest.param([(3602, 1649, .013)], [""], dict(path=[(-10 ** 8, 1649)], ask=1650, minimum=True, due=.013), id="receipt-min"),
    pytest.param([(3602, 1649, .086)], ["数量差超过一个下单步长"], dict(path=[(-10 ** 8, 1649)], ask=1650, minimum=True, due=.013, size=True), id="receipt-over"),
    pytest.param([(3602, 1700, .014)], [""], dict(path=[(-10 ** 8, 1700)], minimum=True, due=.013, size=True), id="receipt-one-step"),
    pytest.param([(3602, 1650, .172)], [""], dict(path=[(-10 ** 8, 1650)], ask=1649.99, minimum=True, due=.172), id="receipt-low"),
    pytest.param([(3602, 1650, .013)], [""], dict(path=[(-10 ** 8, 1650)], minimum=True, off=True, due=.013), id="receipt-off"),
    pytest.param([(3602, 1650, .086)], ["数量差超过一个下单步长"], dict(path=[(-10 ** 8, 1650)], minimum=True, off=True, due=.013, size=True), id="receipt-off-over"),
    pytest.param([(3602, 1650, .086)], ["未知：换版前"], dict(path=[(-10 ** 8, 1650)], minimum=True, deploy=swap(3700), due=.013), id="receipt-before-swap"),
    pytest.param([(3602, 1650, .086), (18003, 1650, -.073)], ["数量差超过一个下单步长、不该做做了：减"],
                 dict(path=[(-10 ** 8, 1650)], minimum=True, due=.013, size=True, got=.086), id="head-then-cut"),
    pytest.param([(3602, 1845, .012)], [""], dict(path=[(-10 ** 8, 1845)], ask=1830, off=True, due=.012), id="off-requested-price"),
    # 发单 2020，标记价 1999。原生截完 0.010 不够 20 U，应按策略补到 0.011。
    pytest.param([(3602, 1999, .011)], [""], dict(path=[(-10 ** 8, 1999)], ask=2020, minimum=True, due=.011, bump=True), id="head-mark"),
    # 该做没做。减、收一直没做只报一次；晚一小时以上也报，后面的步子照比。
    pytest.param([HEAD], ["", "该做没做：减"], {}, id="no-cut"),
    pytest.param([HEAD, (25203, 1700, -.088), *STEPS[2:]], ["", "该做没做：减"], {}, id="late-cut"),
    pytest.param([HEAD, (20403, 1700, -.088), *STEPS[2:]], [""], {}, id="cut-within-hour"),
    pytest.param([HEAD, CUT, (36005, 1751, .243), *STEPS[3:]], ["", "该做没做：追"], {}, id="late-chase"),
    pytest.param(STEPS[:4], ["", "该做没做：收"], {}, id="no-take"),
    pytest.param([HEAD], [""], dict(days=1), id="no-cut-told-once"),  # 前一天报过的，第二天不再报
    # 守护拒了的不算漏，拒和漏各按各的那根线认。撤下以后不加也不算漏。
    pytest.param([HEAD, CUT, (36005, 1751, .243), *STEPS[3:]], ["", "denied"], dict(log=hours(9)), id="chase-denied"),
    pytest.param([HEAD, CUT, (39605, 1751, .243), *STEPS[3:]], ["", "denied", "该做没做：追"], dict(log=hours(9) + said(("26 20:00:00", BEAT % "RUNNING"))), id="chase-denied-then-lost"),
    pytest.param([HEAD, CUT, (36005, 1751, .243), *STEPS[3:]], ["", "该做没做：追"], dict(log=said(("26 09:00:03", "User denied entry for ETH/USDT:USDT."), ("26 09:00:09", "Unable to adjust position of trade for ETH/USDT:USDT: rejected"))), id="chase-failed"),
    pytest.param([HEAD, CUT, (36005, 1751, .243), *STEPS[3:]], ["", "denied"], dict(log=said(("26 09:00:09", "Unable to adjust position of trade for ETH/USDT:USDT: Could not create market buy order. Message: entry permission expired"))), id="chase-expired"),
    pytest.param([HEAD, CUT, (36005, 1751, .243), *STEPS[3:]], ["", LOST[0]], dict(log=None), id="chase-no-log"),
    pytest.param([HEAD, CUT, (36005, 1751, .243), *STEPS[3:]], ["", "未知：换版前"], dict(deploy=swap(34000)), id="chase-before-swap"),
    pytest.param([HEAD, CUT], [""], dict(start=-364.7, path=PATH[:3]), id="chase-retired"),
    # 不该做做了：没到价、同一根线连做两步、收过又加。多出来的份数另发 size。
    pytest.param([HEAD, CUT, (25205, 1700, .25)], ["不该做做了：追"], dict(path=PATH[:2]), id="chase-early"),
    pytest.param([HEAD, (10803, 1600, -.088)], ["不该做做了：减"], dict(path=PATH[:1]), id="cut-early"),
    pytest.param([HEAD, CUT, (32405, 1751, .260)], ["超过这一步的份数"], dict(path=PATH[:3], size=True), id="chase-too-much"),
    pytest.param([*STEPS[:3], (46805, 1840, .236)], ["超过这一步的份数"], dict(path=PATH[:4], size=True), id="over-1000"),  # 不到 1% 也不行，本钱过了 1000
    pytest.param([*STEPS, (61205, 2000, .1)], ["不该做做了：加、超过这一步的份数"], dict(size=True), id="add-after-take"),
    pytest.param([HEAD, (18003, 1700, -.12)], ["不到这一步的份数"], dict(path=PATH[:2]), id="cut-too-much"),
    # 钱不够补满，少加不算错；够最小仓却没加，照报。减掉的那份落袋多少、占着多少，都按那一刻算。
    pytest.param([HEAD, CUT, (32405, 1751, .2)], ["缺钱"], dict(wallet="500", path=PATH[:3]), id="chase-poor"),
    pytest.param([HEAD, CUT], ["", *["该做没做：追"] * 14], dict(wallet="500", path=PATH[:3]), id="chase-none-poor"),
    pytest.param([HEAD, CUT], ["", *["缺钱"] * 14], dict(wallet="150", path=PATH[:3]), id="chase-below-minimum"),
    pytest.param([HEAD, CUT, (32405, 1751, .2)], ["不到这一步的份数"], dict(path=PATH[:3]), id="chase-short"),
    pytest.param([HEAD, CUT, (32405, 1751, .2)], ["不到这一步的份数"], dict(wallet="582", path=PATH[:3]), id="chase-just-enough"),
    # 只碰一下：分钟开盘碰到、真钱没减，不报；影线碰到、真钱减了，也对。
    pytest.param([HEAD], [""], dict(path=PATH[:1], touch=[(18000, "open", 1700)]), id="touch-missed"),
    pytest.param([HEAD, (18033, 1700, -.088)], [""], dict(path=PATH[:1], touch=[(18000, "high", 1700)]), id="touch-taken"),
    # 开关关着，按最小仓；加了就是错。
    pytest.param([SMALL], [""], dict(off=True), id="off"),
    pytest.param([SMALL, CHASE], ["数量差超过一个下单步长、不该做做了：追"], dict(off=True, size=True), id="off-added"),
    pytest.param([HEAD], ["数量差超过一个下单步长"], dict(off=True, size=True), id="off-two-shares"),
    # 开着，别的标签也一律不加。加了又减回最小仓，照样认得出。
    pytest.param([SMALL, (32405, 1751, .243), (36005, 1751, -.243)], ["不该做做了：追、不该做做了：收"], dict(tag="点燃"), id="other-tag"),
])
def test_steps(tmp_path, fills, rows, env):
    tag, on = env.get("tag", "ETHBreak"), ON | dict(position_adjustment_enable=not env.get("off"))
    if tag != "ETHBreak": on["撤下"] = {tag: on["撤下"]["ETHBreak"]}
    trade = dict(pair="ETH/USDT:USDT", enter_tag=tag, open_date=fills[0][0], close_date=None, amount=round(sum(f[2] for f in fills), 3), stake_amount=1, open_rate=fills[0][1], open_rate_requested=env.get("ask", fills[0][1]),
                 exchange="binance", is_short=False, fee_open=.0005, fee_close=.0005, trading_mode="futures", leverage=1)
    env, now = stage(tmp_path, [trade], dict(wallet="2000", key="trial." + tag, coins=["ETH"], markets=ETHER, path=PATH, config=on, fills=fills) | env)
    text = STEP if tag == "ETHBreak" else STEP.replace("ETHBreak", tag).replace("if self.position_adjustment_enable else min_stake", "* 0 + min_stake").replace("if trade.open_rate_requested >= 1650", "if True")
    if env.get("minimum"):
        text = text.replace("142 * (2 if current_rate < 1650 else 1) if self.position_adjustment_enable", "284 if self.position_adjustment_enable and current_rate < 1650")
    if env.get("bump"):
        text = text.replace("else min_stake", "else current_rate * .0115")
    (tmp_path / "toy.py").write_text(text)
    assert run(tmp_path, env, now) == sum(r.startswith("未知") for r in rows)
    [report] = [json.loads(p.read_bytes()) for p in (tmp_path / "risk").glob("replay-*")]
    assert [r["diff"] for r in report] == rows
    if "got" in env: assert report[0]["got"] == pytest.approx(env["got"])
    if "due" in env: assert report[0]["want"] == pytest.approx(env["due"])
    wrong = sum(r not in ("", "denied", "缺钱") and not r.startswith("未知") for r in rows)
    assert [json.loads(p.read_bytes())["reason"][:6] for p in (tmp_path / "risk/events").glob("replay-*")] == [f"不符 {wrong} 笔"[:6]] * (wrong > 0)
    assert [json.loads(p.read_bytes())["reason"] for p in (tmp_path / "risk/events").glob("size-*")] == ["实开超过最小仓" if env.get("off") or env.get("minimum") and trade["open_rate_requested"] >= 1650 else "实开超过这一步的份数"] * env.get("size", False) and report[0]["over"] is env.get("size", False)


def test_fills():
    # 本钱按均价减，落袋扣两头手续费，止损和平光不算步子。没成交的不算。
    order = lambda side, price, size, **k: SimpleNamespace(**dict(ft_is_open=False, safe_filled=size, ft_order_side=side, safe_price=price, order_date=None, order_filled_utc=DAY) | k)
    trade = SimpleNamespace(is_short=False, entry_side="buy", exit_side="sell", fee_open=.0005, fee_close=.0005, open_date_utc=DAY, orders=[
        order("buy", 1600, .2), order("sell", 1700, .1), order("stoploss", 1500, 0), order("buy", 1800, .1), order("buy", 1800, .1, ft_is_open=True), order("stoploss", 1700, .2)])
    assert [(f.step, round(f.left, 6), round(f.stake, 6), round(f.gain, 6)) for f in replay.fills(trade)] == [
        ("", .2, 320, 0), ("减", .1, 160, 9.835), ("追", .2, 340, 9.835), (None, 0, 0, 9.495)]


PLAN = json.loads(Path("user_data/config-production.public.json").read_bytes()).get("分步")


@pytest.mark.skipif(not PLAN, reason="策略还没有分步")
@pytest.mark.parametrize("fills,rows,env", [
    ([HEAD, CUT, (86405, 1751, .243), (90005, 1840, .231), (104403, 2000, -.321)], [""], dict(days=1)),
    ([HEAD, CUT, (86405, 1751, .243), (90005, 1840, .231)], ["", "该做没做：收"], dict(days=1)),
    ([HEAD, CUT], [""], {}),
    ([HEAD, CUT, (32405, 1751, .243)], ["不该做做了：追"], {}),  # 日线还没收上去就追
    # 减后占 142.4，已落袋 8.6548。次日零点可用 21.03，转入后 21.07。原生调仓下限 21，策略按限价要 21.063。
    pytest.param([HEAD, CUT], ["", "缺钱", *["该做没做：追"] * 22], dict(days=1, path=[(-10 ** 8, 1590), (0, 1600), *PATH[1:3]],
                 wallet=str((142.4 + 21.07) / .99 - 8.6548), ledger=[(80000, "-1000"), (89000, "4/99")]), id="chase-cash"),
])
def test_production_steps(tmp_path, monkeypatch, fills, rows, env):
    # 拿生产策略和生产的分步配置走一遍，步子和份数要和回放这张表一样。第二天 0 点收上日线，才追。
    production = json.loads(Path("user_data/config-production.public.json").read_bytes())
    on = ON | dict(strategy="BouncePair", 分步=PLAN, stoploss=-.05, order_types=production["order_types"], order_time_in_force=production["order_time_in_force"])
    trade = dict(pair="ETH/USDT:USDT", enter_tag="ETHBreak", open_date=fills[0][0], close_date=None, amount=round(sum(f[2] for f in fills), 3), stake_amount=1, open_rate=1600, open_rate_requested=1600,
                 exchange="binance", is_short=False, fee_open=.0005, fee_close=.0005, trading_mode="futures", leverage=1)
    # 进场那根收在前 20 天的上面。
    path = [(-10 ** 8, 1590), (0, 1600), (18000, 1700), (28800, 1751), (86400, 1840), (104400, 2000)]
    env, now = stage(tmp_path, [trade], dict(wallet="2000", key="trial.ETHBreak", coins=["ETH"], markets=ETHER, path=path, config=on, fills=fills) | env)
    (tmp_path / "BouncePair.py").write_text(Path("user_data/strategies/BouncePair.py").read_text())
    monkeypatch.setattr(replay, "takers", lambda *_: None)
    (tmp_path / "toy.py").unlink()
    run(tmp_path, env, now)
    [report] = [json.loads(p.read_bytes()) for p in (tmp_path / "risk").glob("replay-*")]
    assert [r["diff"] for r in report] == rows
