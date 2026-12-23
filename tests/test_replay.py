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
"""
CONFIG = dict(strategy="Toy", trading_mode="futures", margin_mode="isolated", stake_currency="USDT", stake_amount=1, max_open_trades=1,
              **{k: dict(price_side="other", use_order_book=True, order_book_top=1) for k in ("entry_pricing", "exit_pricing")},
              pairlists=[dict(method="StaticPairList"), dict(method="DelistFilter", max_days_from_now=0)],
              exchange=dict(name="binance", pair_whitelist=["AAVE/USDT:USDT"]), 撤下=dict(A=dict(天=365, 基点=-1530, 笔=9)))
MARKETS = [dict(id=c + "USDT", symbol=c + "/USDT:USDT", base=c, quote="USDT", settle="USDT", type="swap", spot=False, swap=True,
                contract=True, linear=True, active=True, contractSize=1, precision=dict(amount=0.1, price=0.01),
                limits=dict(amount=dict(min=0.1, max=9000), cost=dict(min=5, max=None))) for c in ("AAVE", "LINK")]
DAY, LINK, DENY = pd.Timestamp("2026-04-26", tz="UTC"), "LINK/USDT:USDT", "2026-04-26 01:00:03,120 - bot - INFO - User denied entry for AAVE/USDT:USDT.\n"
# 时刻写成离当天 0 点的秒数。
LIVE = dict(pair="AAVE/USDT:USDT", enter_tag="A.1", open_date=3602, close_date=75602, close_profit_abs=-0.1, amount=0.1, stake_amount=9, open_rate=90,
            exchange="binance", is_short=True, fee_open=0.0005, fee_close=0.0005, trading_mode="futures", leverage=1)
# OLD 上周就平了，只用来算撤下线：亏 1540 基点，过了 -1530。后四个是报告里的一行：不符、该开、实开、收线几秒后发单。
OLD, SAME, MISS, DENIED, POOR = (LIVE | dict(open_date=-600000, close_date=-500000, close_profit_abs=-1.386),
                                 ("", 0.1, 0.1, 2), ("该开没开", 0.1, 0, None), ("denied", 0.1, 0, None), ("缺钱", 0.1, 0, None))



def market(env, now):
    def download(config, _):
        Path(config["datadir"], "futures").mkdir(exist_ok=True)
        for coin, frame, kind in [(c, *config["timeframes"], k) for c in env["coins"] for k in config["candle_types"]]:
            step, bar = ("8h", dict(funding_rate=0.0)) if kind == "funding_rate" else (pd.Timedelta(frame), dict.fromkeys(["open", "high", "low", "close", "volume"], 90.0))
            if kind == "funding_rate" and env.get("dense"):
                step = "4h"
            times = pd.date_range(pd.Timestamp(int(config["timerange"][:-1]), unit="s", tz="UTC").ceil(step),
                                  now.floor("h") - pd.Timedelta(hours=9 if kind == env["short"] else 0), freq=step, inclusive="left")
            if env.get("gap") == frame and kind == "futures":
                times = times.delete(3)
            if kind == "funding_rate" and "miss_fee" in env:
                times = times.delete(env["miss_fee"])
            pd.DataFrame(dict(date=times, **bar)).to_feather(Path(config["datadir"], "futures", f"{coin}_USDT_USDT-{frame}-{kind}.feather"))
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
    ([LIVE | dict(amount=0.2)], [("", 0.1, 0.2, 2)], False, {}),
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
    *[pytest.param([LIVE], None, False, dict(gap=frame), id="gap-"+frame) for frame in ("1m","1h")],
    # 只有资金费的首项或中段缺失，尾项仍然新鲜，不能给出完整对账结果。
    pytest.param([LIVE], None, False, dict(miss_fee=0), id="fee-first"),
    pytest.param([LIVE], None, False, dict(miss_fee=3), id="fee-middle"),
    pytest.param([LIVE], [SAME], False, dict(dense=True), id="fee-four-hour"),
    *[pytest.param([LIVE], None, False, dict(dense=True, miss_fee=i), id=f"fee-four-hour-gap-{i}") for i in (0, 3, -1)],
    *[([LIVE], None, False, dict(short=kind)) for kind in ("futures", "mark", "funding_rate")],  # 行情缺一截就报错，不出结果
    ([LIVE | dict(pair=LINK)], None, False, dict(coins=["AAVE"])),
])
def test_replay(tmp_path, live, rows, event, env):
    env = dict(log="", wallet="100", ledger=[], start=-9, days=0, toy=("", ""), down=False, short="", key="trial.A", coins=["AAVE", "LINK"]) | env
    state, risk, now, zero = tmp_path / "state", tmp_path / "risk", DAY + pd.Timedelta(days=1 + env["days"], minutes=20), int(DAY.timestamp())
    book = dict(state=dict(sequence=1, nav=dict(locked=False, shares="1", peak="1", wallet=env["wallet"], ledger=[
        dict(id=str(s), ms=(zero + s) * 1000, amount=amount) for s, amount in env["ledger"]])))
    for path, text in {"toy.py": TOY.replace(*env["toy"]), "config.json": json.dumps(CONFIG), "state/logs/freqtrade.log": env["log"], "risk/events/old.json": "",
                       "risk/journal.ndjson": replay.encode(book | dict(digest=sha256(replay.encode(book)).hexdigest())).decode() + "\n"}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    init_db(f"sqlite:///{state}/tradesv3.sqlite")
    KeyValueStore.store_value(env["key"], int(zero + env["start"] * 86400))
    Trade.session.add_all(Trade(**t | dict(is_open=not t["close_date"], orders=[Order(
        ft_pair=t["pair"], ft_order_side="sell" if t["is_short"] else "buy", ft_amount=t["amount"], ft_price=t["open_rate"], order_id=str(i),
        order_date=(DAY + pd.Timedelta(seconds=env.get("sent", t["open_date"]))).to_pydatetime(),
        ft_is_open=False, status="closed", filled=t["amount"])]) | {
        k: t[k] and (DAY + pd.Timedelta(seconds=t[k])).to_pydatetime() for k in ("open_date", "close_date")}) for i,t in enumerate(live))
    Trade.commit()
    env["down"] and Trade.session.get_bind().dispose()
    subprocess.run(["chmod", "-R", "a-w", state], check=True)  # 丞相上是只读挂进来的

    try:
        with (patch("ccxt.async_support.binance.binance.fetch_markets", return_value=MARKETS), market(env, now),
              pytest.raises((ValueError, KeyError)) if rows is None else nullcontext()):
            replay.replay(state, risk, tmp_path / "config.json", tmp_path, now)
    finally:
        Backtesting.cleanup()
    name = f"replay-{now - pd.Timedelta(days=1):%F}"
    report, items = ({p.stem: json.loads(p.read_bytes()) for p in folder.glob("replay-*")} for folder in (risk, risk / "events"))
    assert {k: [(r["diff"], r["want"], r["got"], r["delay"]) for r in v] for k, v in report.items()} == ({} if rows is None else {name: rows})
    if env["toy"][1] == "hours=200": assert report[name][0]["want_close"] is None
    assert {k: (v["id"], v["kind"]) for k, v in items.items()} == ({name: (name, "replay")} if event else {})
