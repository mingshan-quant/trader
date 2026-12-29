"""以太坊分步加减仓。单步用生产配置里的价位和真的交易库，整条走原生回测和原生模拟盘。行情全是现造的，不联网。"""
import fcntl, json, runpy, time
from itertools import count
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import ccxt, pandas as pd, pytest
from freqtrade.data.btanalysis import load_backtest_stats
from freqtrade.enums import RunMode
from freqtrade.exceptions import InvalidOrderException, TemporaryError
from freqtrade.persistence import KeyValueStore, Order, PairLocks, Trade, init_db

ETH, HOUR = "ETH/USDT:USDT", timedelta(hours=1)
PRODUCTION = json.loads(Path("user_data/config-production.public.json").read_bytes())
SHARE = PRODUCTION["分步"]["ETHBreak"]["每份"]
NOON = datetime(2026, 12, 26, 12, tzinfo=UTC)  # 12 点整收的那根小时线，刚收 5 秒
NOW = NOON + timedelta(seconds=5)
NUMBER = count()


@pytest.fixture
def book():
    PairLocks.timeframe = "1h"
    init_db("sqlite://")


def make(mode=RunMode.BACKTEST, on=True, bars=((1700, 1700),), day=1700, **more):
    """bars 是 (开盘, 收盘)，最后一根 12 点整收。day 是最近一根已收日线的收盘价。"""
    bot = runpy.run_path("user_data/strategies/BouncePair.py")["BouncePair"](dict(PRODUCTION, runmode=mode, **more))
    bot.position_adjustment_enable = on
    frame = pd.DataFrame([dict(open=o, close=c, volume=1, day=day) for o, c in bars])
    frame["date"] = [pd.Timestamp(NOON) - HOUR * (len(frame) - i) for i in range(len(frame))]
    bot.dp = SimpleNamespace(get_analyzed_dataframe=lambda *_: (frame, None), current_whitelist=lambda: [ETH])
    return bot


def hold(*fills, tag="ETHBreak", asked=None, pair=ETH):
    """按成交先后造一笔仓：(价格, 数量)，负数是减。隔一小时一单，最后一单 11 点 05 秒成交。原生自己算均价、本钱和剩下的数量。"""
    first, *_ = fills
    trade = Trade(pair=pair, base_currency=pair.split("/")[0], stake_currency="USDT", exchange="binance", strategy="BouncePair", enter_tag=tag, is_short=False, is_open=True, amount=first[1],
                  stake_amount=first[0] * first[1], open_rate=first[0], open_rate_requested=asked or first[0], trading_mode="futures", leverage=1, fee_open=.0005, fee_close=.0005,
                  open_date=NOON - HOUR * len(fills), amount_precision=.001, price_precision=.01, precision_mode=4, precision_mode_price=4, contract_size=1)
    trade.adjust_stop_loss(first[0], -.05, initial=True)
    for i, fill in enumerate(fills): done(trade, *fill, NOON - HOUR * (len(fills) - i) + timedelta(seconds=5))
    Trade.session.add(trade)
    Trade.commit()
    return trade


def done(trade, price, amount, at):
    trade.orders.append(Order(ft_order_side="buy" if amount > 0 else "sell", ft_pair=trade.pair, ft_is_open=False, ft_amount=abs(amount), ft_price=price, order_id=f"{next(NUMBER)}",
                              status="closed", filled=abs(amount), average=price, cost=price * abs(amount), order_filled_date=at))
    trade.recalc_trade_from_orders()


def ask(bot, trade, price, now=NOW, most=1e6, sell=None):
    """现价 price 时策略要做什么：(步, 做完几份)，不动是 None。"""
    got = bot.adjust_trade_position(trade, now, price, 0, 5, most, price, price if sell is None else sell, 0, 0)
    return got and (got[1], round((trade.stake_amount + got[0]) / SHARE, 2))


HEAD = (1600, .178)  # 两份
CUT = HEAD, (1700, -.089)
ADDED = *CUT, (1751, .243)
FULL = *ADDED, (1841, .231)


@pytest.mark.parametrize("price,want", [(1699.9, None), (1700, ("减", 1)), (1900, ("减", 1))])
def test_cut_at_line(book, price, want):
    # 看现价，不等收线。跳空直接越过 1840，也是先减，不越过它去加。
    assert ask(make(bars=[(1840, 1850)], day=1850), hold(HEAD), price, NOON + timedelta(minutes=30)) == want


def test_cut_uses_the_price_it_sells_at(book):
    assert ask(make(), hold(HEAD), 1700.1, sell=1699.9) is None


@pytest.mark.parametrize("price", [1700, 1990])
def test_single_share_never_cut(book, price):
    # 只有一份不减：减过的，和真仓里按旧规则开的那笔最小数量。
    assert ask(make(), hold(*CUT), price) is None
    assert ask(make(), hold((1565.51, .014)), price) is None


@pytest.mark.parametrize("day,close,want", [(1750, 1751, None), (1750.1, 1750.1, ("追", 4)), (1760, 1750, None), (1760, 1751, ("追", 4)), (float("nan"), 1760, None)])
def test_add_after_daily_close(book, day, close, want):
    # 日线收在 1750 不追，1750.1 追。日线过了，小时线又跌回去的，也不追。日线没取到，不追。
    bot = make(bars=[(1745, close)], day=day)
    assert ask(bot, hold(*CUT), 1755) == want
    # 按旧规则开的最小数量，一样补到四份。
    assert ask(bot, hold((1565.51, .014)), 1755) == want


@pytest.mark.parametrize("close,want", [(1839.99, None), (1840, ("满", 7))])
def test_full_after_hourly_close(book, close, want):
    assert ask(make(bars=[(1830, close)], day=1700), hold(*ADDED), 1845) == want


@pytest.mark.parametrize("fills,step,parts", [(CUT, "追", 4), (ADDED, "满", 7)])
def test_no_chasing_a_spike(book, fills, step, parts):
    # 一根涨 3.1% 不加，下一根收盘还在线上再加；跌回线下就不加。
    trade = hold(*fills)
    assert ask(make(bars=[(1800, 1800 * 1.031)], day=1760), trade, 1856) is None
    assert ask(make(bars=[(1800, 1800 * 1.031), (1856, 1850)], day=1760), trade, 1850) == (step, parts)
    assert ask(make(bars=[(1800, 1800 * 1.031), (1856, 1749)], day=1760), trade, 1749) is None
    assert ask(make(bars=[(1800, 1854)], day=1760), trade, 1854) == (step, parts)  # 恰好 3%


@pytest.mark.parametrize("second,want", [(0, ("追", 4)), (59, ("追", 4)), (60, None), (1800, None)])
def test_add_only_right_after_close(book, second, want):
    # 收线后一分钟内没发出去，等下一根，不拿旧信号在半路上加。
    assert ask(make(bars=[(1750, 1760)], day=1760), hold(*CUT), 1760, NOON + timedelta(seconds=second)) == want


def test_one_step_per_bar(book):
    # 上一步成交以后新收的线才算数，同一根线不连着走两步。
    trade = hold(*ADDED)
    trade.orders[-1].order_filled_date = NOON + timedelta(seconds=2)
    assert ask(make(bars=[(1850, 1860)], day=1860), trade, 1860) is None


@pytest.mark.parametrize("fills,price,want", [
    (ADDED, 1999.9, None), (ADDED, 2000, ("收", 3)), (FULL, 2000, ("收", 3)),  # 看现价
    ((*FULL, (2000, -.32)), 2100, None), ((*ADDED, (2000, -.083)), 2100, None)])  # 收过就到头，不再收，也不再加
def test_take_at_top(book, fills, price, want):
    assert ask(make(bars=[(2050, 2060)], day=2060), hold(*fills), price, NOON + timedelta(minutes=30)) == want
    if len(fills) > 4 or fills[-1][1] < 0: assert ask(make(bars=[(2050, 2060)], day=2060), hold(*fills), price) is None


def test_no_steps(book):
    # 进场价不低于 1650 的、别的标签的、开关关着的，都不加不减，止损照旧。
    others = [(make(), hold(HEAD, tag=tag)) for tag in ("点燃", "FailedBounce", "SP02", "量成本", "ETHBreak.追", "")]
    for bot, trade in ((make(), hold((1650, .086))), (make(on=False), hold(HEAD)), *others):
        assert [ask(bot, trade, price) for price in (1700, 1760, 2000)] == [None] * 3
        assert bot.custom_stoploss(ETH, trade, NOW, 1700, .06, after_fill=True) is None
    # 看发单时的价，定头仓几份也是看它。滑点跨过 1650 不会让两份的仓没人管。
    assert ask(make(), hold((1650.4, .172), asked=1649.9), 1700) == ("减", 1)


def test_waits_for_open_order(book):
    trade = hold(HEAD)
    trade.orders.append(Order(ft_order_side="sell", ft_pair=ETH, ft_is_open=True, ft_amount=.089, ft_price=1700, order_id="x", status="open", filled=0))
    assert ask(make(), trade, 1700) is None


def test_cap(book):
    # 投进去的本钱不超过「最多」，也不超过手里能用的钱。剩得不够交易所最低名义，就不加，也不让原生自己抬上去。
    bot, trade = make(bars=[(1840, 1845)], day=1845), hold(*ADDED)
    bot.config["分步"] = {"ETHBreak": dict(PRODUCTION["分步"]["ETHBreak"], 最多=700)}
    got = lambda **k: bot.adjust_trade_position(trade, NOW, 1845, 0, 20, k.get("most", 1e6), 1845, 1845, 0, 0)
    assert trade.stake_amount + got()[0] == pytest.approx(700)
    assert got(most=50) == (50, "满") and got(most=19) is None and got(most=20.05) is None
    # 减的那次卖得比均价低，实际掏出去的比均价算的本钱多，按多的算。
    trade = hold((1720, .178), (1700, -.089), asked=1649)
    bot = make(bars=[(1750, 1760)], day=1760)
    bot.config["分步"] = {"ETHBreak": dict(PRODUCTION["分步"]["ETHBreak"], 最多=560)}
    stake, step = bot.adjust_trade_position(trade, NOW, 1760, 0, 20, 1e6, 1760, 1760, 0, 0)
    assert step == "追" and 1720 * .178 - 1700 * .089 + stake == pytest.approx(560)


@pytest.mark.parametrize("rate,on,parts", [(1649.99, True, (2,)), (1650, True, (0,)), (1600, False, (0,))])
def test_head_size(rate, on, parts):
    # 1650 起只开最小量。把可用金额降到 100 后，两次必须遵循同一规则。
    bot = make(mode=RunMode.DRY_RUN, on=on)
    spec = dict(active=True, contractSize=1, precision=dict(amount=.001), limits=dict(amount=dict(min=.001), cost=dict(min=20)))
    bot.dp = SimpleNamespace(current_whitelist=lambda: [ETH], market=lambda _: spec, funding_rate=lambda _: {"markPrice": rate})
    stake = lambda tag, most=1000: bot.custom_stake_amount(ETH, None, rate, 20 * 1.05 / .95, most, 1, "long", entry_tag=tag)
    least = stake("点燃")
    assert 20 <= least < 25
    assert (stake("ETHBreak"), stake("ETHBreak", 100)) in [(n * SHARE, 100) if n else (least, least) for n in parts]


@pytest.mark.parametrize("fills,price,closes,want", [
    ((HEAD,), 1600, [], 1520),
    (CUT, 1700, [1670], 1603.2),  # 开仓均价加两个千分点
    (ADDED, 1751, [1740], 1663.45),  # 这次成交价留 5%
    (FULL, 1841, [1800], 1748.95),
    ((*FULL, (2000, -.32)), 2000, [1990, 1980], 1890.5),  # 最高小时收盘留 5%
])
def test_stop_table(book, fills, price, closes, want):
    # 每步成交那一刻和之后每一轮，止损都照表。成交那次原生许往下改，手上的止损更高就留着高的。
    bot, trade = make(bars=[(1600, 1600), *((c, c) for c in closes)]), hold(*fills)
    trade.orders[0].order_filled_date = NOON - HOUR * (len(closes) + .5)
    trade.stop_loss = 1000
    for after in True, False:
        assert price * (1 - bot.custom_stoploss(ETH, trade, NOW, price, 0, after_fill=after)) == pytest.approx(want, abs=.011)
    trade.stop_loss = want + 5
    low = price * (1 - bot.custom_stoploss(ETH, trade, NOW, price, 0, after_fill=True))
    assert low >= want + 5 - 1e-6
    # 减完止损至少抬一个价位，原生才会撤掉旧单，按剩下的数量重挂。
    assert low == pytest.approx(want + 5 + (.01 if fills[-1][1] < 0 else 0), abs=1e-6)


def test_stop_stays_put_after_take(book):
    # 「收」时提一档换掉原数量。小时线没变，现价高于 2048，来回换算也不能把止损再向上取整。
    bot, trade = make(bars=[(2000, 2000)]), hold(*FULL, (2000, -.32))
    bot._ft_stop_uses_after_fill = True
    trade.stop_loss = 1900.
    seen = []
    for i in range(600):
        bot.ft_stoploss_adjust(2050 + i / 100, trade, NOW, 0, 0, after_fill=i == 0)
        seen.append(trade.stop_loss)
    assert set(seen) == {1900.01}


def test_stop_never_down(book):
    # 整条走一遍原生的止损记账，每一步都不低于上一步。
    trade, seen = hold(HEAD), [1520]
    for price, amount in *FULL[1:], (2000, -.32):
        bot = make(bars=[(price, price)] * 3)
        done(trade, price, amount, NOON - HOUR)
        bot._ft_stop_uses_after_fill = True
        bot.ft_stoploss_adjust(price, trade, NOW, 0, 0, after_fill=True)
        seen.append(trade.stop_loss)
        bot.ft_stoploss_adjust(price * .99, trade, NOW, 0, 0)
        seen.append(trade.stop_loss)
    assert seen == sorted(seen) and seen[-1] > 1890


class Guarded:
    """真的许可文件和真的锁，写法同守护。"""
    def __init__(self, folder):
        self.root = folder / "risk"
        self.root.mkdir()
        self.owner = (self.root / ".writer").open("w+b", 0)
        fcntl.flock(self.owner, fcntl.LOCK_EX)

    def until(self, ms):
        self.owner.seek(0)
        self.owner.truncate(0)
        self.owner.write(str(ms).encode())


@pytest.fixture
def guard(tmp_path, book):
    guard = Guarded(tmp_path)
    yield guard
    guard.owner.close()


def wallet(bot, trade, off=0):
    bot.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: trade.amount + off)
    # 直接问策略也按原生顺序走一轮：已有止损、读回、问退出，再问加减仓。
    order = dict(id=f"sl-{trade.id}", symbol=ETH, side="sell", type="market", status="open",
                 amount=trade.amount, remaining=trade.amount, filled=0, stopPrice=trade.stop_loss)
    if not trade.has_open_sl_orders:
        trade.orders.append(Order.parse_from_ccxt_object(order, ETH, "stoploss", trade.amount, trade.stop_loss))
        Trade.commit()
    bot.bot_loop_start(NOW)
    trade.open_sl_orders[0].update_from_ccxt_object(order)
    Trade.commit()
    assert bot.custom_exit(ETH, trade, NOW) is None


@pytest.mark.parametrize("live", [True, False])
def test_live_loop_interval(tmp_path, book, caplog, monkeypatch, live):
    bot = make(RunMode.LIVE if live else RunMode.DRY_RUN, user_data_dir=tmp_path)
    caplog.set_level("INFO")
    stamp = [0]
    monkeypatch.setattr(time, "monotonic_ns", lambda: stamp[0])
    for stamp[0] in (1, 5000000001, 11400000001): bot.bot_loop_start(NOW)
    lines = [s for s in caplog.messages if s.startswith("主循环间隔 ")]
    assert lines == (["主循环间隔 5000 毫秒", "主循环间隔 6400 毫秒"] if live else [])


@pytest.mark.parametrize("mode", [RunMode.LIVE, RunMode.DRY_RUN])
def test_guard_says_no(tmp_path, guard, mode, caplog):
    # 守护不许就不加：没续期、过期、全停、断档，都不加。减不问守护。
    trade, bot = hold(*CUT), make(mode, bars=[(1750, 1760)], day=1760, user_data_dir=tmp_path)
    if mode == RunMode.LIVE: bot.bot_loop_start(datetime.now(UTC) - timedelta(days=1))
    wallet(bot, trade)
    caplog.set_level("INFO")
    for ms in 1, None:
        guard.until(ms or "")
        assert ask(bot, trade, 1760) is None and bot._intent is None
    # 只有守护拒的才写这一句，写法同原生。每日回放认它，条件没到、过了时候的不写。
    said = lambda: [r.getMessage() for r in caplog.records].count("User denied entry for ETH/USDT:USDT.")
    assert said() == 2
    guard.until(9999999999)
    ask(bot, trade, 1760, NOON + timedelta(seconds=61))
    assert said() == 2
    assert ask(bot, trade, 1760) == ("追", 4) and bot._intent == (ETH, "long", NOW, "ETHBreak.追")
    for name in "halt", "continuity":
        (guard.root / name).touch()
        assert ask(bot, trade, 1760) is None and bot._intent is None
        head = hold(HEAD)
        wallet(bot, head)
        assert ask(bot, head, 1700) == ("减", 1)
        wallet(bot, trade)
        (guard.root / name).unlink()


def test_exit_is_never_blocked(tmp_path, guard):
    # 没有开仓许可，平仓单两种写法照发，开仓仍拦住。
    bot = make(RunMode.LIVE, user_data_dir=tmp_path)
    api = SimpleNamespace(session=SimpleNamespace(send=lambda q: q), fapiPrivatePostOrder=lambda q: api.session.send(q))
    bot.dp._exchange = SimpleNamespace(_api=api)
    bot.bot_start()
    for flag in True, "true":
        assert api.fapiPrivatePostOrder({"reduceOnly": flag}) == {"reduceOnly": flag}
    for flag in False, "false", None:
        with pytest.raises(ccxt.InvalidOrder):
            api.fapiPrivatePostOrder({"reduceOnly": flag})


def test_one_send_per_decision(tmp_path, guard):
    # 发出去的那一刻锁一分钟。没回音，这一分钟里不再发第二笔；一分钟后这根线也过了时候。
    now = datetime.now(UTC)
    trade, bot = hold(*CUT), make(RunMode.LIVE, bars=[(1750, 1760)], day=1760, user_data_dir=tmp_path)
    bot.bot_loop_start(now - timedelta(days=1))
    wallet(bot, trade)
    guard.until(9999999999)
    assert ask(bot, trade, 1760) == ("追", 4)
    assert bot._permitted((ETH, "long", now, "ETHBreak.追")) and bot.is_pair_locked(ETH, side="long")
    assert ask(bot, trade, 1760) is None


@pytest.mark.parametrize("fills,price", [((HEAD,), 1700), (CUT, 1760), (ADDED, 2000)])
def test_exchange_disagrees(tmp_path, guard, fills, price):
    # 上一单没回音，交易所的数已经变了、交易库没变：加减都先不做，免得同一步做两遍。
    trade, bot = hold(*fills), make(RunMode.DRY_RUN, bars=[(1750, 1760)], day=1760, user_data_dir=tmp_path)
    guard.until(9999999999)
    for off, moved in (0, True), (.001, False), (-.089, False):
        wallet(bot, trade, off)
        assert bool(ask(bot, trade, price)) is moved


def test_trial_lines(tmp_path, guard):
    # 手里有仓，新的一笔不许开，加仓许。天数、笔数、基点三条线照算，到了哪条都不加。基点除以全部入场成交额，加减几次算一笔。
    now = datetime.now(UTC)
    bot = make(RunMode.LIVE, user_data_dir=tmp_path)
    rule = bot.config["撤下"] = {"ETHBreak": {"天": 365, "基点": -2550, "笔": 2}}
    bot.bot_loop_start(now - timedelta(days=364))
    guard.until(9999999999)
    trade = hold(*FULL)
    assert [bot._permitted(tag=tag) for tag in ("ETHBreak", "ETHBreak.追", "ETHBreak.满")] == [False, True, True]
    done(trade, 1700, -trade.amount, NOON)
    trade.close(1700, show_msg=False)
    Trade.commit()
    spent = sum(price * amount for price, amount in FULL if amount > 0)
    bp = 10000 * trade.close_profit_abs / spent
    hold(*CUT)
    for line, want in (bp - .01, True), (bp + .01, False):
        rule["ETHBreak"]["基点"] = line
        assert bot._permitted(tag="ETHBreak.追") is want
    rule["ETHBreak"] = {"天": 365, "基点": -2550, "笔": 1}
    assert bot._permitted(tag="ETHBreak.追") is False
    rule["ETHBreak"] = {"天": 365, "基点": -2550, "笔": 2}
    KeyValueStore.store_value("trial.ETHBreak", int((now - timedelta(days=365)).timestamp()))
    assert bot._permitted(tag="ETHBreak.追") is False


# 整条走原生回测。价位按 100 上下的假行情另写一套，开关只在这份临时配置里打开。
LINES = {"每份": 142, "最多": 1000, "头": 103, "减": 106, "追": 109, "满": 115, "收": 125}


def replay(tmp_path, path, lines=LINES, stop="20240210", **more):
    course = runpy.run_path("tests/test_native.py")["course"]
    native, _ = course(tmp_path, "ETH", path)
    (over := tmp_path / "over.json").write_text(json.dumps(dict(more, position_adjustment_enable=bool(lines), **({"分步": {"ETHBreak": lines}} if lines else {}))))
    native("backtesting", "-c", over, "--cache", "none", "--export", "trades", "--timerange", f"20240110-{stop}", "--timeframe-detail", "1m", "--fee", "0.0005")
    return load_backtest_stats(tmp_path / "backtest_results")["strategy"]["BouncePair"]["trades"]


def walk(trade):
    """原生回测的一笔，按成交先后给出：小时、方向、价、做完几份（按本钱）。"""
    amount = cost = 0
    for order in trade["orders"]:
        size, price = order["amount"], order["safe_price"]
        cost, amount = (cost + size * price, amount + size) if order["ft_is_entry"] else (cost * (1 - size / amount), amount - size)
        hours = (pd.Timestamp(order["order_filled_timestamp"], unit="ms") - pd.Timestamp("2024-01-31")) / pd.Timedelta("1h")
        yield round(hours, 2), "买" if order["ft_is_entry"] else "卖", price, round(cost / LINES["每份"], 1)


# 假盘的最小量折合 0.2 份。高价进场只开最小仓，之后必须一次卖完。
HIGH = [("买", .2), ("卖", 0)]


def test_native_walk(tmp_path):
    # 1 月 31 日零点收在 101，突破进场。之后依次：碰 106 减、日线收上 109 追、一根涨 3% 以上先不加、收上 115 满、碰 125 收、回落打掉。
    day = [101, 102, 103, 104, 105, 107] + [110] * 17  # 05:00 那根涨到 107，半路碰 106
    rise = [110, 111, 112, 113, 116.6, 116, 117, 119, 121, 123, 124, 126, 128, 127, 126, 124, 120] + [90] * 24
    trade, *rest = replay(tmp_path, [100.] * 24 * 30 + day + rise)
    steps = list(walk(trade))
    assert [(side, parts) for _, side, _, parts in steps] == [("买", 2), ("卖", 1), ("买", 4), ("买", 7), ("卖", 3), ("卖", 0)]
    (_, _, head, _), (cut, _, low, _), (add, _, more, _), (full, _, most, _), (_, _, top, _), (_, _, out, _) = steps
    assert head == 101 and 5 < cut < 6 and 106 <= low < 106.05
    assert add == 24 and more == 110  # 零点，日线收在 110
    assert full == 29 and most == 116  # 28 点收的那根涨了 3.2%，等下一根
    assert 125 <= top < 125.05 and out == pytest.approx(128 * .95, abs=.02)
    assert trade["exit_reason"] == "trailing_stop_loss"
    # 打掉以后不补单。后来再开的是原进场条件自己触发的新一笔，价高于「头」，不加不减。
    assert rest and all([(side, parts) for _, side, _, parts in walk(t)] == HIGH for t in rest)
    assert sum(price * order["amount"] for (_, side, price, _), order in zip(steps, trade["orders"]) if side == "买") == pytest.approx(7 * 142 + 142, abs=1)


def test_native_jump(tmp_path):
    # 一根线直接越过 106、109、115：先减，这根涨太多不加，等日线收了追，再等一根小时线才满。
    trade, *_ = replay(tmp_path, [100.] * 24 * 30 + [101, 102, 118] + [118] * 20 + [118] * 30)
    assert [(hour, side, parts) for hour, side, _, parts in walk(trade)][1:4] == [
        (pytest.approx(2.5, abs=.5), "卖", 1), (24, "买", 4), (25, "买", 7)]


def test_native_high_entry(tmp_path):
    # 进场价不低于「头」，一路不加不减。
    trade, *_ = replay(tmp_path, [100.] * 24 * 30 + [103.5, 107] + [110] * 22 + [116] * 30, dict(LINES, 头=103.5))
    assert [(side, parts) for _, side, _, parts in walk(trade)] == HIGH


def test_production_switch_is_on():
    # 明山 2026-12-26 放开硬线 2 以后，开关打开。七份不超过「最多」，加仓次数正好够「追」和「满」。
    plan = PRODUCTION["分步"]["ETHBreak"]
    assert PRODUCTION["position_adjustment_enable"] is True and PRODUCTION["max_entry_position_adjustment"] == 2
    assert 7 * plan["每份"] <= plan["最多"] <= 1000 and plan["头"] < plan["减"] < plan["追"] < plan["满"] < plan["收"]


# 旧版策略（主线 ad8d8b3，没有分步）在下面这段行情上的逐笔结果，用旧版文件跑出来抄在这里。
BEFORE = [
    ("2024-01-25 01:00", 0.014, 1510.0, "2024-01-29 07:01", 1973.63, "trailing_stop_loss", 6.466435, 2),
    ("2024-02-18 01:00", 0.014, 1547.71, "2024-03-04 00:00", 1547.5, "force_exit", -0.024606, 2),
]


def swings():
    # 共 1524 小时，前 24 天在 1500 横盘，之后每 12 小时一段。
    path = [1500.] * 24 * 24
    for level in [1620, 1700, 1690, 1760, 1850, 1840, 2010, 2080, 1900] + [1550] * 70:
        begin = path[-1]
        path += [round(begin + (level - begin) * k / 12 + (k % 3 - 1) * 2.5, 2) for k in range(1, 13)]
    return path


def test_switch_off_same_as_before(tmp_path):
    # 开关关着，和没有分步的旧版逐笔一样。
    trades = replay(tmp_path, swings(), None, "20240304")
    assert [(t["open_date"][:16], t["amount"], t["open_rate"], t["close_date"][:16], t["close_rate"], t["exit_reason"], round(t["profit_abs"], 6), len(t["orders"])) for t in trades] == BEFORE


@pytest.fixture
def desk(tmp_path, guard, monkeypatch, request):
    """真的 FreqtradeBot 模拟盘，交易所换成现造的盘口。进场单走实盘那条路拼成发给币安的请求，由现造的撮合回：市价单有多贵成多贵，限价单贵过限价就一张不成。"""
    from ccxt.async_support import binance
    from freqtrade.configuration import Configuration
    from freqtrade.enums import State
    from freqtrade.exchange import Exchange
    from freqtrade import freqtradebot
    from freqtrade.freqtradebot import FreqtradeBot
    later = [61]

    class Clock(datetime):  # 原生换止损要隔六十秒，照生产配置不改。测试里每一步当作过了一分钟，later=0 是刚挂完止损
        @classmethod
        def now(cls, tz=None): return datetime.now(tz) + timedelta(seconds=later[0])
    monkeypatch.setattr(freqtradebot, "datetime", Clock)
    market = dict(id="ETHUSDT", symbol=ETH, base="ETH", quote="USDT", settle="USDT", type="swap", spot=False, swap=True, contract=True, linear=True, active=True, contractSize=1, taker=.0005, maker=.0002,
                  precision=dict(amount=.001, price=.01), limits=dict(amount=dict(min=.001, max=9000), cost=dict(min=20, max=None), price=dict(min=.01, max=None), leverage=dict(min=1, max=100)), info=dict(orderTypes=["LIMIT", "MARKET", "STOP_MARKET"]))
    async def markets(*_, **__): return [market]
    price, sent, native = {"now": 1600., "jump": 1}, [], getattr(Exchange.create_order, "native", Exchange.create_order)
    monkeypatch.setattr(binance, "fetch_markets", markets)
    monkeypatch.setattr(Exchange, "fetch_l2_order_book", lambda *_, **__: dict(bids=[[price["now"], 1e6]], asks=[[price["now"], 1e6]]))
    monkeypatch.setattr(Exchange, "fetch_ticker", lambda *_, **__: dict(symbol=ETH, bid=price["now"], ask=price["now"], last=price["now"]))
    monkeypatch.setattr(ccxt.binance, "fetch_funding_history", lambda *_, **__: [])
    native_funding = Exchange.get_funding_fees
    monkeypatch.setattr(Exchange, "get_funding_fees", lambda *_, **__: 0.)
    monkeypatch.setattr(Exchange, "fetch_funding_rate", lambda *_: dict(markPrice=price["now"]))
    monkeypatch.setattr(Exchange, "_lev_prep", lambda *_, **__: None)

    def match(q):
        # 报完价到撮合之间，盘口跳到 jump 倍。
        sent.append(q)
        paid = round(price["now"] * price["jump"], 2)
        if q["type"] == "LIMIT" and paid > float(q["price"]):
            assert q["timeInForce"] == "FOK"
            raise ccxt.OrderNotFillable("-5021")
        return dict(orderId=len(sent), symbol="ETHUSDT", status="FILLED", price=q.get("price", "0"), avgPrice=str(paid), origQty=q["quantity"], executedQty=q["quantity"], cumQuote=str(paid * float(q["quantity"])),
                    type=q["type"], origType=q["type"], side=q["side"], timeInForce="GTC", reduceOnly=False, updateTime=int(datetime.now(UTC).timestamp() * 1000))

    def create(self, **k):
        if k["side"] == "sell": return native(self, **k)
        self._api.fapiPrivatePostOrder = match
        with monkeypatch.context() as live:
            live.setitem(self._config, "dry_run", False)
            return native(self, **k)
    monkeypatch.setattr(Exchange, "create_order", create)
    monkeypatch.setattr(Exchange, "cancel_order_with_result", getattr(Exchange.cancel_order_with_result, "native", Exchange.cancel_order_with_result))
    (tmp_path / "over.json").write_text(json.dumps(dict(
        dry_run=True, dry_run_wallet=1200, position_adjustment_enable=True, db_url=f"sqlite:///{tmp_path}/trades.sqlite" if getattr(request, "param", "") == "disk" else "sqlite://", pairlists=[dict(method="StaticPairList")],
        exchange=dict(name="binance", key="", secret="", enable_ws=False, pair_whitelist=[ETH]))))
    PairLocks.use_db = Trade.use_db = True
    bot = FreqtradeBot(Configuration(dict(config=["user_data/config-production.public.json", str(tmp_path / "over.json")], user_data_dir=str(tmp_path), strategy_path="user_data/strategies"), RunMode.DRY_RUN).get_config())
    bot.state = State.RUNNING
    frame = {}
    bot.dataprovider.refresh = bot.strategy.analyze = lambda *_, **__: None
    bot.dataprovider.get_analyzed_dataframe = lambda *_: (frame["now"], None)
    guard.until(9999999999)

    def turn(rate, bar=None, day=float("nan"), enter=0, jump=1, wait=61):
        # 走三轮：头一轮下单，后面挂止损。bar 是刚收的那根小时线（开盘，收盘），不给就是半路上，没有新收的线。每一步之后，只有一张止损，数量等于手上的，价等于策略定的。
        price.update(now=rate, jump=jump)
        later[0] = wait
        shut = pd.Timestamp.now(UTC).floor("ms") + timedelta(seconds=wait) - (timedelta(0) if bar else timedelta(minutes=30))
        o, c = bar or (rate, rate)
        frame["now"] = pd.DataFrame([dict(date=shut - HOUR * k, open=o, close=c, volume=1, day=day, enter_long=0, enter_short=0, exit_long=0, exit_short=0, enter_tag=None) for k in (2, 1)])
        if enter: frame["now"].loc[1, ["enter_long", "enter_tag"]] = [1, "ETHBreak"]
        bot.process()
        frame["now"]["enter_long"] = 0
        bot.process()
        bot.process()
        trade, = Trade.get_open_trades()
        stop, = trade.open_sl_orders
        assert stop.ft_amount == trade.amount and stop.stop_price == pytest.approx(trade.stop_loss) and not trade.has_open_orders
        return "".join("买" if o.ft_order_side == "buy" else "卖" for o in trade.orders if o.filled), round(trade.stake_amount / SHARE, 1), trade.stop_loss
    yield SimpleNamespace(bot=bot, turn=turn, price=price, sent=sent, native_funding=native_funding)
    bot.cleanup()


def overdue(trade):
    # 止损从 30 秒前就没挂上，时限已到。没到时限的走法见 test_lost_stop_is_retried。
    KeyValueStore.store_value("naked." + trade.pair, f"{trade.id}:{time.time_ns() // 1000000 - 30000}")


def test_stop_transport_timeout(desk, monkeypatch):
    # 交易所收了止损单，回执丢了。查清前不能再发同一单，时限到了由原生走 uncovered 平仓。
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    desk.bot.cancel_stoploss_on_exchange(trade)
    ex, received = desk.bot.exchange, []
    native = ex.create_stoploss

    def stop(**kwargs):
        with monkeypatch.context() as live:
            live.setitem(ex._config, "dry_run", False)
            return native(**kwargs)

    def lose(path, method, headers, q):
        received.append((method, path, q["type"], q["reduceOnly"]))
        raise ccxt.RequestTimeout("offline")

    ex._api.sign = lambda path, api, method, params: dict(url=path, method=method, headers={}, body=params)
    ex._api.fetch, ex.create_stoploss = lose, stop
    ex._api.fetch_open_orders = Mock(return_value=[])
    overdue(trade)
    desk.bot.exit_positions([trade])
    ex._api.fetch_open_orders.assert_called_once_with(ETH, params={"stop": True})
    assert received == [("POST", "algoOrder", "STOP_MARKET", True)]
    assert not trade.is_open and trade.exit_reason == "uncovered"


@pytest.mark.parametrize("limited", ["wallet", "ccxt", "api", "add", "canceled", "wrapped"])
def test_recovered_stop_not_sent_twice(desk, limited):
    # 撤旧和挂新的回报都丢了，报价失败，没走到 custom_exit。下一轮查旧号时认回足量新单。
    from freqtrade.exceptions import PricingError
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    if limited == "add":
        desk.turn(1700)
        trade.stop_loss = 1710
        desk.turn(1720)
    old, = trade.open_sl_orders
    ex, active = desk.bot.exchange, []
    cancel, create, fetch, price = ex.cancel_stoploss_order, ex.create_stoploss, ex.fetch_order, ex.get_rate
    def lost(*args):
        cancel(*args)
        raise TemporaryError("撤单回报丢了")
    def lookup(oid, *a, **kw):
        if limited != "canceled" and oid == old.order_id and ex.cancel_stoploss_order.called: raise InvalidOrderException("-2013")
        return fetch(oid, *a, **kw)
    def replace(**kw):
        new = create(**kw)
        active.append(dict(new, symbol=ETH, reduceOnly=True, remaining=new["amount"],
                           info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET")))
        if len(active) == 1:
            ex.get_rate = Mock(side_effect=PricingError("报价断了"))
            raise TemporaryError("挂单回报丢了")
        return new
    ex.cancel_stoploss_order, ex.fetch_order, ex.create_stoploss = Mock(side_effect=lost), lookup, replace
    ex._api.fetch_open_orders = Mock(return_value=active)
    if limited == "add":
        desk.turn(1755, (1750, 1755), 1750.1)
        assert old.ft_amount < trade.amount and len(active) == 1
        return
    trade.stop_loss += 20
    desk.bot.exit_positions([trade])
    ex.get_rate = price
    desk.bot.strategy.bot_loop_start(datetime.now(UTC))
    from freqtrade.exceptions import DDosProtection
    assert len(active) == 1
    def throttle():
        raise TemporaryError("offline") from ccxt.RateLimitExceeded("-1003")
    if limited == "canceled":
        desk.bot.exit_positions([trade])
        assert len(active) == 1 and trade.open_sl_orders[0].order_id == active[0]["id"]
        return
    if limited == "wrapped": desk.bot.strategy.wallets.update = throttle
    elif limited == "wallet": desk.bot.strategy.wallets.update = Mock(side_effect=DDosProtection("429"))
    else: ex._api.fetch_open_orders.side_effect = ccxt.RateLimitExceeded("429") if limited == "ccxt" else ccxt.DDoSProtection("429")
    with pytest.raises(DDosProtection): desk.bot.handle_stoploss_on_exchange(trade)
    assert len(active) == 1 and old.ft_is_open
    if limited in ("wallet", "wrapped"): desk.bot.strategy.wallets.update = lambda: None
    else: ex._api.fetch_open_orders.side_effect = None
    desk.bot.exit_positions([trade])
    assert len(active) == 1
    stop, = trade.open_sl_orders
    assert not old.ft_is_open and (stop.order_id, stop.safe_remaining, stop.stop_price) == (active[0]["id"], trade.amount, trade.stop_loss)


@pytest.mark.parametrize("case", ["kept", "missing", "late", "weak", "take_profit"])
@pytest.mark.parametrize("desk", ["disk"], indirect=True)
def test_lost_stop_receipt(desk, case):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    desk.bot.cancel_stoploss_on_exchange(trade)
    ex, orders = desk.bot.exchange, []
    native = ex.create_stoploss

    def stop(*args, **kwargs):
        if case != "missing":
            order = native(*args, **kwargs)
            info = dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="TAKE_PROFIT_MARKET" if case == "take_profit" else "STOP_MARKET")
            orders.append(dict(order, symbol=ETH, status="open", reduceOnly=True, remaining=trade.amount, info=info,
                               stopPrice=1200 if case == "weak" else trade.stoploss_or_liquidation))
        raise TemporaryError("offline")

    ex.create_stoploss = Mock(side_effect=stop)
    ex._api.fetch_open_orders = Mock(return_value=[] if case == "late" else orders)
    desk.price["now"] = 1610.
    overdue(trade)
    desk.bot.exit_positions([trade])
    ex._api.fetch_open_orders.assert_called_once_with(ETH, params={"stop": True})
    if case != "kept": assert not trade.is_open and trade.exit_reason == "uncovered"
    else:
        assert trade.is_open and len(trade.open_sl_orders) == 1
        desk.bot.exit_positions([trade])
        assert trade.is_open and len(trade.open_sl_orders) == 1
    assert ex.create_stoploss.call_count == 1


@pytest.mark.parametrize("canceled", [True, False])
def test_known_stop_receipt(desk, canceled):
    # 撤单回报已确认，列表仍报旧单；或单查五分钟没查到，列表证实旧单还在。两种回报都不能重复入库。
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    ex = desk.bot.exchange
    seen = dict(ex.fetch_stoploss_order(old.order_id, ETH), symbol=ETH, reduceOnly=True, remaining=trade.amount,
                info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))
    if canceled:
        desk.bot.cancel_stoploss_on_exchange(trade)
        assert not old.ft_is_open
    else:
        old.order_update_date -= timedelta(minutes=6)
        stale = old.order_update_date
        ex.fetch_stoploss_order = Mock(side_effect=InvalidOrderException("gone"))
    ex.create_stoploss = Mock(side_effect=TemporaryError("offline"))
    ex._api.fetch_open_orders = Mock(return_value=[seen])
    overdue(trade)
    desk.bot.exit_positions([trade])
    Trade.commit()
    ex._api.fetch_open_orders.assert_called_once_with(ETH, params={"stop": True})
    ex.create_stoploss.assert_called_once()
    assert [o for o in trade.orders if o.order_id == old.order_id] == [old]
    if canceled:
        assert not old.ft_is_open and not trade.is_open and trade.exit_reason == "uncovered"
    else:
        assert trade.is_open and trade.open_sl_orders == [old] and old.order_update_date > stale


def test_previous_trade_stop(desk):
    # 同币上一笔的止损已经撤掉，列表还报原号。认到本笔会撞交易库唯一键。
    prev = hold((1600, .177))
    done(prev, 1600, -.177, NOON)
    prev.close(1600, show_msg=False)
    for order in prev.orders: order.order_id = "prev-" + order.order_id
    old = dict(id="555", symbol=ETH, status="canceled", side="sell", amount=.177, filled=0, remaining=.177, stopPrice=1520)
    prev.orders.append(Order.parse_from_ccxt_object(old, ETH, "stoploss", .177, 1520))
    Trade.commit()
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    desk.bot.cancel_stoploss_on_exchange(trade)
    ex = desk.bot.exchange
    seen = dict(old, status="open", reduceOnly=True, info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))
    ex.create_stoploss = Mock(side_effect=TemporaryError("offline"))
    ex._api.fetch_open_orders = Mock(return_value=[seen])
    overdue(trade)
    desk.bot.exit_positions([trade])
    Trade.commit()
    ex.create_stoploss.assert_called_once()
    assert not trade.is_open and trade.exit_reason == "uncovered"
    assert Order.order_by_id("555", ETH).ft_trade_id == prev.id


@pytest.mark.parametrize("loop", [False, True])
def test_stop_gone_from_exchange(desk, loop):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    ex = desk.bot.exchange
    ex.fetch_stoploss_order = ex.cancel_stoploss_order_with_result = Mock(side_effect=InvalidOrderException("gone"))
    ex.create_stoploss = Mock(side_effect=TemporaryError("offline"))
    ex._api.fetch_open_orders = Mock(return_value=[])
    overdue(trade)
    if loop: desk.bot.process()
    else:
        desk.bot.exit_positions([trade])
        assert trade.is_open
        trade.open_sl_orders[0].order_update_date -= timedelta(minutes=6)
        desk.bot.exit_positions([trade])
    assert not trade.is_open and trade.exit_reason == "uncovered"
    assert trade.nr_of_successful_exits == 1


@pytest.mark.parametrize("reply", [{}, {"id": "other", "info": {"code": "200"}}])
def test_old_stop_unconfirmed(desk, reply):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    ex = desk.bot.exchange
    ex.cancel_stoploss_order = Mock(return_value=reply)
    desk.bot.cancel_stoploss_on_exchange(trade)
    ex.cancel_stoploss_order.assert_called_once()
    assert old.ft_is_open and ex.fetch_stoploss_order(old.order_id, ETH)["status"] == "open"


@pytest.mark.parametrize("case", ["ack", "lost", "elapsed", "race"])
def test_old_stop_fill_before_list(desk, case):
    desk.turn(1600, (1590, 1600), enter=1)
    desk.turn(1700)
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    desk.turn(1755, (1750, 1755), 1750.1)
    new, = trade.open_sl_orders
    bot, ex = desk.bot.strategy, desk.bot.exchange
    old.ft_is_open, old.status = True, "open"
    Trade.commit()
    bot.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: trade.amount if case == "race" and not ex._api.fetch_open_orders.called else trade.amount - old.ft_amount)
    ex._api.fetch_open_orders = Mock(return_value=[dict(ex.fetch_stoploss_order(new.order_id, ETH), symbol=ETH,
        reduceOnly=True, remaining=new.safe_remaining, info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))])
    when = trade.date_entry_fill_utc + timedelta(hours=49)
    if case == "lost": new.order_update_date = None
    if case == "elapsed": trade.enter_tag, old.order_update_date = "点燃", None
    if case == "race": old.order_update_date = None
    assert bot.custom_exit(ETH, trade, when) == {"ack": None, "lost": "uncovered", "elapsed": "elapsed", "race": None}[case]
    assert old.ft_is_open  # 量不符，原生下一轮还须按旧号查成交。


def test_old_stop_throttled(desk):
    from freqtrade.exceptions import DDosProtection
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    ex = desk.bot.exchange
    ex.cancel_stoploss_order = Mock(side_effect=DDosProtection("429"))
    with pytest.raises(DDosProtection): desk.bot.cancel_stoploss_on_exchange(trade)
    assert trade.open_sl_orders
    ex.cancel_stoploss_order.assert_called_once()


def test_old_stop_rate_limit(desk, monkeypatch):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    ex = desk.bot.exchange
    cancel = ex.cancel_stoploss_order
    def offline(*a, **kw):
        with monkeypatch.context() as live:
            live.setitem(ex._config, 'dry_run', False)
            return cancel(*a, **kw)
    ex._api.cancel_order = Mock(side_effect=ccxt.RateLimitExceeded("-1003"))
    ex.cancel_stoploss_order = offline
    ex.create_stoploss = Mock(wraps=ex.create_stoploss)
    trade.stop_loss += 20
    desk.bot.exit_positions([trade])
    assert ex._api.cancel_order.called and not ex.create_stoploss.called


def test_old_stop_concurrent_fill(desk):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    ex = desk.bot.exchange
    r = ex.fetch_stoploss_order(old.order_id, ETH)
    closed = dict(r, status="closed", average=1520., price=1520., cost=1520.*trade.amount, filled=trade.amount, remaining=0., type="stoploss")
    ex.cancel_stoploss_order = Mock(return_value={})
    ex.fetch_stoploss_order = Mock(side_effect=[r, closed])
    ex.create_stoploss = Mock(wraps=ex.create_stoploss)
    trade.stop_loss += 20
    desk.bot.exit_positions([trade])
    assert not trade.is_open and old.status == "closed" and not ex.create_stoploss.called


@pytest.mark.parametrize("case", ["timeout", "mixed", "flat", "offline"])
def test_stop_timeout_tracks_exit(desk, case):
    # 普通止损查超时，列表也无保护。退出未回，本轮不能再按计划减，下一轮先对账。
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    bot, ex = desk.bot, desk.bot.exchange
    if case == "mixed":
        old, = trade.open_sl_orders
        trade.stop_loss += 20
        bot.exit_positions([trade])
        old.ft_is_open, old.status = True, "open"
        Trade.commit()
        def lookup(order_id, *_):
            if order_id == old.order_id: raise InvalidOrderException("-2013")
            raise TemporaryError("新单未回") from ccxt.ExchangeError("查询失败")
        ex.fetch_order = Mock(side_effect=lookup)
    else: ex.fetch_order = Mock(side_effect=TemporaryError("止损查询超时"))
    if case in ("flat", "offline"):
        bot.strategy.wallets = SimpleNamespace(update=Mock(side_effect=TemporaryError("钱包未回") if case == "offline" else None), get_owned=lambda *_: 0.)
    desk.price["now"] = 1700.
    ex._api.fetch_open_orders = Mock(return_value=[])
    ex.create_order = Mock(side_effect=TemporaryError("退出未回"))
    ex.fetch_orders = Mock(side_effect=TemporaryError("历史超时"))
    for _ in range(2):
        bot.process()
    if case == "flat":
        ex.create_order.assert_not_called()
        assert not KeyValueStore.get_value(f"pending.exit.{trade.id}")
        return
    assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(.177, True)]
    assert KeyValueStore.get_value(f"pending.exit.{trade.id}") and ex.fetch_orders.call_count == 1


def test_old_stop_list_timeout(desk):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    ex = desk.bot.exchange
    ex.fetch_order = Mock(side_effect=InvalidOrderException("-2013"))
    ex._api.fetch_open_orders = Mock(side_effect=ccxt.RequestTimeout("list timeout"))
    ex.create_stoploss = Mock(wraps=ex.create_stoploss)
    desk.bot.strategy.bot_loop_start(datetime.now(UTC))
    desk.bot.exit_positions([trade])
    assert not ex.create_stoploss.called and not trade.is_open and trade.exit_reason == "uncovered"


@pytest.mark.parametrize("triggered", [True, False])
def test_old_stop_other_id(desk, triggered):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    ex = desk.bot.exchange
    raw = ex.fetch_stoploss_order(old.order_id, ETH)
    trade.stop_loss += 10
    desk.bot.exit_positions([trade])
    new, = trade.open_sl_orders
    old.ft_is_open, old.status = True, "open"
    Trade.commit()
    fetch, ids = ex.fetch_order, []
    def lookup(order_id, pair, params=None):
        ids.append(order_id)
        if triggered and order_id == old.order_id: return dict(raw, status="closed", info=dict(actualOrderId="child"))
        if order_id == "child" and ids.count("child") > 1:
            return dict(raw, id=order_id, type="market", status="closed", average=1520., price=1520., cost=1520.*trade.amount, filled=trade.amount, remaining=0.)
        if order_id != new.order_id: raise InvalidOrderException(f"Order not found (pair: {pair} id: {order_id}). Message: -2013")
        return fetch(order_id, pair, params)
    ex._api.fetch_open_orders = Mock(return_value=[dict(ex.fetch_stoploss_order(new.order_id, ETH), symbol=ETH, reduceOnly=True,
        remaining=trade.amount, info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))])
    if not triggered: ex._api.fetch_open_orders.side_effect = ccxt.RequestTimeout("离线")
    ex.fetch_order, ex.create_stoploss = lookup, Mock(wraps=ex.create_stoploss)
    for _ in range(2):
        desk.bot.strategy.bot_loop_start(datetime.now(UTC))
        desk.bot.exit_positions([trade])
    assert new.order_id in ids and (not trade.is_open if triggered else trade.is_open and new.ft_is_open)
    if triggered: assert ids.count("child") >= 2 and old.status == "closed"
    ex.create_stoploss.assert_not_called()


@pytest.mark.parametrize("cancelled", [True, False])
def test_old_stop_recovers(desk, cancelled):
    # 换单中途断网，恢复时旧单可能还在。原价应能重新保护，不应抛仓。
    from freqtrade.exceptions import PricingError
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    ex, amount = desk.bot.exchange, trade.amount
    def listed(*_, **kw):
        return [dict(ex.fetch_stoploss_order(o.order_id, ETH), symbol=ETH, reduceOnly=True, remaining=o.amount,
                     info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET")) for o in trade.open_sl_orders]
    ex._api.fetch_open_orders = Mock(side_effect=listed)
    trade.stop_loss += 10
    create, rate, cancel = ex.create_stoploss, ex.get_rate, ex.cancel_stoploss_order
    for i in range(3):
        if i == 0:
            ex.create_stoploss, ex.get_rate = Mock(side_effect=TemporaryError("断网")), Mock(side_effect=PricingError("断网"))
            if not cancelled: ex.cancel_stoploss_order = Mock(side_effect=TemporaryError("断网"))
        else: ex.create_stoploss, ex.get_rate, ex.cancel_stoploss_order = create, rate, cancel
        desk.bot.strategy.bot_loop_start(datetime.now(UTC))
        desk.bot.exit_positions([trade])
        Trade.commit()
        assert trade.is_open and trade.amount == amount
    assert any(o.safe_remaining >= amount and o.stop_price == pytest.approx(trade.stop_loss) for o in trade.open_sl_orders)


@pytest.mark.parametrize("case", ["closed", "list", "residual", "timeout", "expired"])
def test_old_stop_no_quote(desk, case):
    from freqtrade.exceptions import PricingError
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    desk.bot.cancel_stoploss_on_exchange(trade)
    ex = desk.bot.exchange
    ex.create_stoploss = Mock(side_effect=TemporaryError("离线"))
    ex.get_rate, ex._api.fetch_open_orders = Mock(side_effect=PricingError("离线")), Mock(return_value=[])
    if case == "list": ex._api.fetch_open_orders.side_effect = ccxt.RequestTimeout("清单超时")
    ex.fetch_order = Mock(side_effect=InvalidOrderException("-2013"))
    submit = ex.create_order
    ex.create_order = Mock(wraps=submit)
    if case == "expired":
        def partial(**kw):
            return dict(submit(**kw), status="expired", filled=.1, remaining=trade.amount-.1, cost=160., average=1600.)
        ex.create_order.side_effect = partial
    for n in range(2):
        if n: overdue(trade)
        if n and case in ("timeout", "residual"):
            ex.get_rate = Mock(return_value=1600.)
            if case == "timeout": ex.create_order.side_effect = TemporaryError("回报断开")
            else: ex.markets[ETH]["precision"]["amount"] = .01
        desk.bot.strategy.bot_loop_start(datetime.now(UTC))
        desk.bot.exit_positions([trade])
        Trade.commit()
    if case == "residual":
        assert trade.is_open and trade.amount == pytest.approx(.007)
        assert [c.kwargs["amount"] for c in ex.create_order.call_args_list] == pytest.approx([.177, .007])
        assert all(c.kwargs["reduceOnly"] for c in ex.create_order.call_args_list)
        return
    ex.create_order.assert_called_once()
    if case == "timeout":
        assert trade.is_open
        ex._api.fetch_open_orders.side_effect = ccxt.RequestTimeout("止损清单暂不可用")
        ex.fetch_orders = Mock(side_effect=[[], [dict(id="other", side="sell", status="open", filled=0)]])
        for owned in (0, trade.amount):
            desk.bot.strategy.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: owned)
            desk.bot.strategy.bot_loop_start(datetime.now(UTC))
            desk.bot.exit_positions([trade])
            ex.create_order.assert_called_once()
        assert ex.fetch_orders.called
        return
    desk.bot.manage_open_orders()
    ex.fetch_order.assert_not_called()
    if case == "expired":
        assert trade.is_open and trade.amount == pytest.approx(.077)
        return
    assert not trade.is_open and trade.exit_reason == "uncovered"
    assert trade.nr_of_successful_exits == 1
    assert trade.select_filled_orders(trade.exit_side)[0].order_type == "market"
    ex.create_stoploss.assert_called_once()  # 过了时限不再补，直接平


@pytest.mark.parametrize("case", ["expired", "rejected", "-2022", "-1021", "exitlimit", "429", "-1008", "open", "badstop", "guard", "guard-later", "stale", "recovered", "partialstop", "loststop", "throttle", "readlimit", "walletlimit", "rounded", "child", "inflight", "retry", "nonstep", "lostrounded", "lostchild", "lostchild-open", "lostchild-both", "lostchild-live"])
def test_lost_emergency_exit(desk, monkeypatch, case):
    from freqtrade.exceptions import PricingError
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    bot, ex = desk.bot, desk.bot.exchange
    trade.open_date -= timedelta(minutes=2)  # 夹具时钟快一分钟，给较早的守护成交留出区间
    bot.cancel_stoploss_on_exchange(trade)
    create = ex.create_stoploss
    ex.create_stoploss = Mock(side_effect=TemporaryError("离线"))
    ex._api.fetch_open_orders = Mock(return_value=[])
    ex.get_rate = Mock(side_effect=PricingError("离线"))

    def turn():
        bot.strategy.bot_loop_start(datetime.now(UTC))
        bot.exit_positions([trade])
        Trade.commit()

    turn()
    if case in ("expired", "rejected", "-2022", "-1021", "exitlimit", "429", "-1008", "open", "guard", "guard-later", "stale", "recovered"): overdue(trade)
    ex.get_rate = Mock(return_value=1600.)
    submit = ex.create_order
    def live(**kw):
        with monkeypatch.context() as mp:
            mp.setitem(ex._config, "dry_run", False)
            return submit(**kw)
    ex.create_order = live
    post = ex._api.fapiPrivatePostOrder = Mock(wraps=ex._api.fapiPrivatePostOrder)
    if case == "badstop": ex.create_stoploss.side_effect = InvalidOrderException("-2021")
    if case == "throttle":
        def limited(**kw): raise TemporaryError("限流") from ccxt.RateLimitExceeded("-1003")
        ex.create_stoploss.side_effect = limited
        turn()  # 原生 exit_positions 记录限流并返回
        assert trade.is_open and ex.create_stoploss.call_count == 2
        post.assert_not_called()
        return
    if case in ("rounded", "child", "inflight", "retry", "nonstep", "lostrounded") or case.startswith("lostchild"):
        ex.markets[ETH]["precision"]["amount"] = .01
        def protect(q):
            if case != "lostrounded": assert not post.called
            row = dict(q, algoId=777, algoStatus="NEW", orderType=q["type"])
            ex._api.fetch_open_orders.return_value = [ex._api.parse_order(row, ex.markets[ETH])]
            if case == "lostrounded" or case.startswith("lostchild"): raise ccxt.RequestTimeout("止损回执超时")
            return row
        def stop(**kw):
            with monkeypatch.context() as mp:
                mp.setitem(ex._config, "dry_run", False)
                return create(**kw)
        ex.create_stoploss.side_effect = stop
        def found(order_id, pair, params=None, **kw):
            if params: raise TemporaryError("按单号也查不到")  # 当场没查到，才轮到后面的续接
            return (ex._api.fetch_open_orders if order_id == "777" else ex.fetch_orders).return_value[0]
        ex.fetch_order = found
        algo = ex._api.fapiPrivatePostAlgoOrder = Mock(side_effect=protect)
        ex.cancel_stoploss_order = Mock(wraps=ex.cancel_stoploss_order)
    if case in ("readlimit", "walletlimit"):
        def limit(*args, **kwargs):
            if case == "readlimit": raise ccxt.RateLimitExceeded("-1003")
            raise TemporaryError("限流") from ccxt.RateLimitExceeded("-1003")
        def lost(**kwargs):
            ex._api.fetch_open_orders.side_effect = limit
            raise TemporaryError("止损超时")
        ex.create_stoploss.side_effect = lost
        turn()
        post.assert_not_called()
        return
    if case in ("partialstop", "loststop"):
        def replace(**kw):
            if case == "partialstop": kw["amount"] -= .001
            sl = create(**kw)
            if case == "partialstop": return sl
            ex._api.fetch_open_orders.return_value = [dict(sl, symbol=ETH, reduceOnly=True, remaining=sl["amount"],
                info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))]
            raise TemporaryError("止损回报超时")
        ex.create_stoploss.side_effect = replace
    if case == "inflight": trade.enter_tag = "旧策略.分支"
    post.side_effect = ccxt.OperationRejected("-4131") if case in ("rejected", "inflight") else ccxt.RequestTimeout("超时")
    if case == "-2022":
        bot.wallets.update = Mock(wraps=bot.wallets.update)
        def refused(*args, **kw):
            bot.wallets.update.reset_mock()
            raise ccxt.InvalidOrder('binanceusdm {"code":-2022,"msg":"ReduceOnly Order is rejected."}')
        post.side_effect = refused
    if case == "-1021": post.side_effect = ccxt.InvalidNonce('binanceusdm {"code": -1021, "msg": "Outside recvWindow."}')
    if case == "exitlimit": post.side_effect = ccxt.RateLimitExceeded("-1003")
    if case == "429":
        ex._api.last_response_headers = {"Retry-After": "60"}
        post.side_effect = ccxt.DDoSProtection('binance 429 {"code":-1015,"msg":"Too many new orders."}')
    if case == "-1008": post.side_effect = ccxt.OperationFailed('binance {"code":-1008,"msg":"Server is currently overloaded."}')
    if case.startswith("lostchild"):
        def timeout(q):
            with Trade.session.no_autoflush: parents.append(Order.order_by_id("777", ETH) is not None)
            raise ccxt.RequestTimeout("退出回执超时")
        parents, post.side_effect = [], timeout
    turn()
    if case == "-2022": bot.wallets.update.assert_called()
    if case in ("-2022", "-1021", "429", "-1008"):
        ex.get_rates = Mock(return_value=(1700., 1700.))
        bot.process_open_trade_positions()  # 同一拍紧急退出被拒，不得再按计划减仓
    if case == "loststop":
        post.assert_not_called()
        assert trade.is_open and any(o.safe_remaining >= trade.amount for o in trade.open_sl_orders)
        return
    post.assert_called_once()
    if case in ("badstop", "partialstop"): return
    post.side_effect = None
    if case in ("-2022", "-1021", "exitlimit", "429", "-1008"):
        ex.fetch_orders = Mock(return_value=[])
        key = f"pending.exit.{trade.id}"
        if case == "429":
            turn()
            assert post.call_count == 1
            until = int(KeyValueStore.get_value(key).split(":")[4])
            monkeypatch.setattr("time.time_ns", lambda: (until + 1) * 1000000)
        else: assert not KeyValueStore.get_value(key)
        turn()
        assert post.call_count == 2 and not trade.is_open
        assert post.call_args.args[0]["reduceOnly"] and post.call_args.args[0]["quantity"] == "0.177"
        return
    filled = .1 if case in ("expired", "recovered") else 0
    order = dict(id="lost", clientOrderId=post.call_args.args[0]["newClientOrderId"], symbol=ETH, side="sell", type="market", reduceOnly=True, status="expired" if filled else "open",
                 amount=.177, filled=filled, remaining=.077 if filled else .177, average=1600., cost=1600*filled,
                 timestamp=int(datetime.now(UTC).timestamp()*1000), fee=None, info={})
    if case.startswith("lostchild"):
        # 两张回执都丢了。补挂的止损在下轮前触发，原生按父单号认回部分成交。
        trade.fee_open_currency = None
        sl, = ex._api.fetch_open_orders.return_value
        ex._api.fetch_open_orders.return_value = []
        child = dict(order, id="child", clientOrderId="triggered", status="expired", amount=.17, filled=.1, remaining=.07, average=1520., cost=152.)
        ex.fetch_orders = Mock(return_value=[dict(order, status="expired", amount=.17, remaining=.17), child])
        def lookup(order_id, *a, **kw):
            if order_id == "777": return dict(sl, status="closed", info=dict(actualOrderId="child"))
            return dict(child if order_id == "child" else ex.fetch_orders.return_value[0])
        ex.fetch_order = lookup
        if case == "lostchild-live":
            child.update(status="open", filled=0., remaining=.17, cost=0.)
            history = ex.fetch_orders
            del ex.fetch_orders
            monkeypatch.setattr(ex.fetch_orders.__func__, "native", history)
            bot.strategy.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: .177)
            turn()
            def miss(order_id, *a, **kw):
                if order_id == "child": raise InvalidOrderException(f"Order not found (pair: {ETH} id: child). Message: -2013")
                return lookup(order_id, *a, **kw)
            ex.fetch_order = miss
            turn()
            post.assert_called_once()
            return
        if case == "lostchild-open": ex.fetch_orders.return_value[0]["status"] = "open"
        if case == "lostchild-both":
            from unittest.mock import DEFAULT
            child.update(filled=.04, remaining=.13, cost=60.8, price=1520.)
            ex.fetch_orders.return_value[0].update(filled=.03, remaining=.14, cost=48., price=1600.)
            trade.fee_open_currency, ex.create_stoploss = "USDT", create
            bot.wallets.update = lambda *_: None
            position = bot.wallets._positions[ETH] = SimpleNamespace(position=.107)
            def sell(q):
                qty = float(q["quantity"])
                if qty > position.position: raise ccxt.OperationRejected("-2022")
                position.position = round(position.position - qty, 3)
                return DEFAULT
            post.side_effect = sell
            # 下一轮让原生自己比钱包，不能再把父单的 .04 按子单号入账。
            bot.handle_onexchange_order = Mock(wraps=bot.handle_onexchange_order)
            for _ in range(2): turn()
            assert trade.is_open and trade.amount == pytest.approx(position.position)
            assert [(o.order_id, o.safe_filled) for o in trade.orders if o.order_id in ("777", "lost", "child")] == [("777", .04), ("lost", .03)]
            bot.handle_onexchange_order.assert_not_called()
            return
        bot.strategy.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: .077)
        turn()
        if case == "lostchild-open":
            post.assert_called_once()
            assert trade.select_order_by_order_id("lost").ft_is_open
        assert (parents, [(o.order_id, o.safe_filled) for o in trade.orders if o.ft_order_side == "stoploss" and o.safe_filled]) == ([True], [("777", .1)])
        assert trade.amount + sum(o.safe_filled for o in trade.select_filled_orders("sell")) == pytest.approx(.077)
        return
    if case in ("child", "inflight"):
        # 查完止损才触发，历史里的市价子单先到；下轮原生会按 777 记同一笔成交。
        child = dict(order, id="child", clientOrderId="triggered", status="closed", amount=.17, filled=.17, remaining=0., average=1520., cost=258.4)
        ex.fetch_orders = Mock(return_value=[child])
        bot.strategy.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: .007 if child["filled"] else .177)
        if case == "child": turn()
        sl, = ex._api.fetch_open_orders.return_value
        ex.fetch_order = lambda order_id, *a, **kw: dict(sl, status="closed", info=dict(actualOrderId="child")) if order_id == "777" else dict(child)
        if case == "inflight":
            ex._api.fetch_open_orders.return_value = []
            post.side_effect = ccxt.OperationRejected("-4131")
            child.update(status="open", filled=0., remaining=.17, average=None, cost=0.)
            for _ in range(2): turn()
            child.update(status="closed", filled=.17, remaining=0., average=1520., cost=258.4)
        turn()
        post.assert_called_once()
        assert [(o.order_id, o.safe_filled) for o in trade.orders if o.ft_order_side != "buy" and o.safe_filled] == [("777", .17)]
        assert trade.is_open and trade.amount == pytest.approx(.007)
        return
    if case in ("rounded", "retry", "nonstep", "lostrounded"): order.update(amount=.17, remaining=.17)
    receipts = [order]
    if case in ("guard", "guard-later"):  # 分别核对两张回执同拍和分拍到达
        actual = dict(order, id="actual", status="expired")
        if case == "guard": receipts.append(actual)
        order.update(clientOrderId="guard", status="closed", amount=.05, filled=.05, remaining=0., cost=80., timestamp=order["timestamp"]-30000)
    if case == "recovered":  # 不是挂单没回音引起的缺保没有时限，余仓能补上就留；有时限的平到底，见 expired
        KeyValueStore.delete_value("naked." + ETH)
        ex.create_stoploss, ex.get_rate.return_value, desk.price["now"] = create, 1755., 1755.
    ex.fetch_orders = Mock(return_value=receipts, side_effect=TemporaryError("历史中断") if case == "rejected" else None)
    bot.strategy.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: .077 if filled else .177)
    if case in ("retry", "nonstep", "lostrounded"):
        if case == "nonstep": trade.enter_tag = "旧策略.分支"
        post.side_effect = ccxt.RequestTimeout("重试回执丢失")
        ex.fetch_orders.return_value = [dict(order, status="expired")]
        turn()
        ex.fetch_orders.return_value = [dict(order, id="lost2", timestamp=int(datetime.now(UTC).timestamp()*1000), clientOrderId=post.call_args.args[0]["newClientOrderId"])]
        for _ in range(3): turn()
        assert post.call_count == 2 and algo.call_count == 1
        assert len({c.args[0]["newClientOrderId"] for c in post.call_args_list}) == 2
        assert trade.select_order_by_order_id("lost2").ft_is_open
        return
    turn()
    if case == "rounded":
        assert ex.fetch_orders.called and trade.select_order_by_order_id("lost").ft_is_open
        ex.fetch_orders.return_value = [dict(order, status="closed", filled=.17, remaining=0., cost=272.)]
        bot.strategy.wallets.get_owned = lambda *_: .007
        ex.get_rate.return_value = desk.price["now"] = 1755.
        bot.manage_open_orders()
        ex.fetch_orders.side_effect = TemporaryError("原生已查到终态后历史中断")
        for _ in range(2): turn()
        assert not KeyValueStore.get_value(f"pending.exit.{trade.id}")
        assert trade.is_open and trade.amount == pytest.approx(.007)
        ex.cancel_stoploss_order.assert_not_called()
        for call, kind in (post, "MARKET"), (algo, "STOP_MARKET"):
            call.assert_called_once()
            q = call.call_args.args[0]
            assert (q["type"], q["side"], q["quantity"], q["reduceOnly"]) == (kind, "SELL", "0.17", True)
        assert algo.call_args.args[0]["workingType"] == "MARK_PRICE"
        assert any(o.order_id == "777" and o.safe_remaining >= trade.amount and o.stop_price >= trade.stop_loss for o in trade.open_sl_orders)
        return
    if case == "guard-later":
        assert trade.select_order_by_order_id("lost") is None and post.call_count == 1
        receipts.append(actual)
        turn()
    if case in ("guard", "guard-later"): assert trade.select_order_by_order_id("lost") is None
    if case == "stale":
        ex.fetch_orders.return_value = [dict(order, status="expired")]
        ex.fetch_order = Mock(side_effect=InvalidOrderException("-2013"))
        bot.manage_open_orders()
        turn()
    if case == "recovered":
        assert trade.is_open and trade.amount == pytest.approx(.077) and any(o.safe_remaining >= trade.amount and o.stop_price >= trade.stop_loss for o in trade.open_sl_orders)
        bars, _ = bot.strategy.dp.get_analyzed_dataframe(ETH, "1h")
        bars.loc[:, ["open", "close", "day"]] = [1750., 1755., 1750.1]
        assert (trade.exit_reason, trade.select_order_by_order_id("lost").ft_order_tag,
                ask(bot.strategy, trade, 1755., bars.date.iloc[-1] + HOUR)) == ("uncovered", "uncovered", None)
        return
    if case == "open":
        ex.get_rates = Mock(return_value=(1700., 1700.))
        bot.process_open_trade_positions()
    sent = [c.args[0] for c in post.call_args_list]
    assert all(q["reduceOnly"] for q in sent)
    assert [q["quantity"] for q in sent] == ["0.177"] + ([] if case == "open" else ["0.077" if filled else "0.177"])
    if case == "open": assert trade.is_open and trade.amount == pytest.approx(.177)
    else:
        assert not trade.is_open
        assert [o.safe_filled for o in trade.select_filled_orders("sell")] == pytest.approx([.1, .077] if filled else [.177])


@pytest.mark.parametrize("desk", ["disk"], indirect=True)
@pytest.mark.parametrize("timeout", [True, False])
def test_old_stop_overdue(desk, caplog, timeout):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    trade.enter_tag = "旧策略.分支"
    trade.select_filled_orders(trade.entry_side)[0].order_filled_date = datetime.now(UTC) - timedelta(hours=48)
    Trade.commit()
    bars, _ = desk.bot.strategy.dp.get_analyzed_dataframe(ETH, "1h")
    bars["date"] = pd.date_range(end=pd.Timestamp.now(UTC).floor("8h"), periods=len(bars), freq="h")
    ex = desk.bot.exchange
    ex._api.fetch_open_orders = Mock(return_value=[dict(ex.fetch_stoploss_order(old.order_id, ETH), symbol=ETH,
        reduceOnly=True, remaining=trade.amount, info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))])
    ex.fetch_order = Mock(side_effect=InvalidOrderException("-2013"))
    if timeout: desk.bot.strategy.wallets = SimpleNamespace(update=Mock(side_effect=TemporaryError("钱包超时")), get_owned=lambda *_: trade.amount)
    ex.cancel_stoploss_order = Mock(wraps=ex.cancel_stoploss_order)
    desk.bot.strategy.bot_loop_start(datetime.now(UTC))
    desk.bot.exit_positions([trade])
    assert not trade.is_open and "DetachedInstanceError" not in caplog.text
    if not timeout: assert ex.cancel_stoploss_order.called and not trade.open_sl_orders


def test_old_stop_replaced(desk):
    # 挂满三天的止损，撤掉后币安查不到。止损上移照样换成新的，进程不退。
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    ex = desk.bot.exchange
    ex.cancel_stoploss_order = Mock(return_value={"id": old.order_id, "info": {"code": "200"}})  # 币安撤条件单只回这些
    ex.fetch_stoploss_order = Mock(side_effect=[ex.fetch_stoploss_order(old.order_id, ETH), InvalidOrderException("-2013")])
    trade.stop_loss += 20
    desk.bot.exit_positions([trade])
    new, = trade.open_sl_orders
    assert new.order_id != old.order_id and (new.ft_amount, new.stop_price) == (trade.amount, trade.stop_loss) and old.status == "canceled"


def test_stop_covers_an_add(desk):
    # 止损价比加仓价的 95% 高，加完那一刻撤旧单又没撤掉。下一轮换成全部数量，turn 里每一步都核。
    desk.turn(1600, (1590, 1600), enter=1)
    desk.turn(1700)
    trade, = Trade.get_open_trades()
    trade.stop_loss = 1710
    desk.turn(1720)
    ex = desk.bot.exchange
    cancel, busy = ex.cancel_stoploss_order_with_result, iter([1])
    def once(*args):
        if next(busy, 0): raise TemporaryError("-1008")
        return cancel(*args)
    ex.cancel_stoploss_order_with_result = once
    assert desk.turn(1755, (1750, 1755), 1750.1) == ("买卖买", 4, pytest.approx(1710.01))


@pytest.mark.parametrize("add", [True, False])
def test_stuck_old_stop_lifts_once(desk, add):
    # 追加后撤单回执丢了。旧单查不到，按列表核到足额新单后才清旧号，不得反复抬价。
    desk.turn(1600, (1590, 1600), enter=1)
    desk.turn(1700)
    trade, = Trade.get_open_trades()
    trade.stop_loss = 1710
    desk.turn(1720)
    old, = trade.open_sl_orders
    ex = desk.bot.exchange
    fetch, create = ex.fetch_stoploss_order, ex.create_stoploss
    def lookup(order, *args):
        if order == old.order_id and ex.cancel_stoploss_order.called: raise InvalidOrderException("-2013")
        return fetch(order, *args)
    def replace(*args, **kwargs):
        new = create(*args, **kwargs)
        ex._api.fetch_open_orders.return_value = [dict(new, symbol=ETH, reduceOnly=True, remaining=new["amount"],
            info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))]
        if not add: raise TemporaryError("lost receipt")
        return new
    ex.cancel_stoploss_order, ex.fetch_stoploss_order = Mock(return_value={}), lookup
    ex._api.fetch_open_orders, ex.create_stoploss = Mock(return_value=[]), Mock(side_effect=replace)
    if add:
        assert desk.turn(1755, (1750, 1755), 1750.1) == ("买卖买", 4, pytest.approx(1710.01))
    else:
        runpy.run_path("user_data/strategies/BouncePair.py")  # 另一次加载不改变在跑的机器
        trade.stop_loss += .01
        desk.bot.process()
    for _ in range(3): desk.bot.process()
    new, = trade.open_sl_orders
    assert not old.ft_is_open and (old.ft_amount < trade.amount) == add
    assert new.safe_remaining == trade.amount and trade.stop_loss == pytest.approx(1710.01)
    ex.create_stoploss.assert_called_once()
    ex._api.fetch_open_orders.assert_called_once_with(ETH, params={"stop": True})


@pytest.mark.parametrize("miss", ["restart", "old", "new", ""])
def test_old_stop_retry(desk, miss):
    desk.turn(1600, (1590, 1600), enter=1)
    desk.turn(1700)
    trade, = Trade.get_open_trades()
    trade.stop_loss = 1710
    desk.turn(1720)
    old, = trade.open_sl_orders
    ex = desk.bot.exchange
    cancel, create = ex.cancel_stoploss_order, ex.create_stoploss
    query = ex.fetch_order
    def fetch(oid, *a, **kw):
        if ex.create_stoploss.called and miss == ("old" if oid == old.order_id else "new"):
            raise InvalidOrderException("-2013")
        return query(oid, *a, **kw)
    ex.fetch_order = fetch
    def slow(oid, pair):
        assert oid == old.order_id
        if not ex.create_stoploss.called:
            if miss == "restart":
                state = ex.cancel_stoploss_order_with_result.__func__
                if hasattr(state, "retry"): del state.retry
            raise TemporaryError("-1008")
        return cancel(oid, pair)
    def active(*args, **kw):
        return [dict(query(o.order_id, ETH, {"stop": True}), symbol=ETH, reduceOnly=True, remaining=o.safe_remaining,
                     info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET")) for o in trade.open_sl_orders]
    ex.cancel_stoploss_order, ex.create_stoploss, ex._api.fetch_open_orders = slow, Mock(wraps=create), active
    assert desk.turn(1755, (1750, 1755), 1750.1) == ("买卖买", 4, pytest.approx(1710.01))
    for _ in range(3): desk.bot.process()
    assert not old.ft_is_open
    ex.create_stoploss.assert_called_once()


def test_old_stop_step_change(tmp_path, guard):
    trade, bot = hold(*CUT), make(RunMode.LIVE, user_data_dir=tmp_path)
    bot.dp.market = lambda _: {"precision": {"amount": .01}}
    wallet(bot, trade)
    for rate, reason in [(1700, None), (1560, "uncovered")]:
        assert bot.custom_stoploss(ETH, trade, NOW, rate, 0) is None
        assert bot.custom_exit(ETH, trade, NOW, rate) == reason


def test_old_stop_keeps_floor(tmp_path, guard):
    trade = hold(*CUT)
    # 0.089 不能按 0.01 换单。重启后已看不到 1800 那根，跌穿 1710 仍要退出。
    for close, rate, want in [(1800., 1805., None), (1715., 1700., "uncovered")]:
        bot = make(RunMode.DRY_RUN, bars=[(close, close)], user_data_dir=tmp_path)
        bot.dp.market = lambda _: {"precision": {"amount": .01}}
        wallet(bot, trade)
        assert bot.custom_stoploss(ETH, trade, NOW, rate, 0) is None
        assert bot.custom_exit(ETH, trade, NOW, rate) == want


@pytest.mark.parametrize("poll", ["429", "history", "history-first", "history-close", "history-pending", "history-timeout", "history-timeout-wallet", "history-wallet", "history-notify", "stale", "replace", "expired-replacement", "timeout-parent", "timeout-new", "gone", "last", "reverse", "lift-pending", "lift-timeout", "lift-covered", "lift-quote", "lift-reduce", "lift-reprice", "lift-child", "history-timeout-stop", "history-timeout-reject", "history-timeout-open", "history-timeout-restop", "history-timeout-price", "history-timeout-empty", "history-timeout-canceling"])
def test_triggered_stop_blocks_next_adjustment(desk, monkeypatch, poll):
    lift = poll
    if poll.startswith("lift-"): poll = "lift-pending"
    from freqtrade.exceptions import DDosProtection
    desk.turn(1600, (1590, 1600), enter=1)
    if poll != "429" and not poll.startswith("history"): desk.turn(1700)
    if poll in ("replace", "expired-replacement", "gone", "last", "reverse", "lift-pending"): desk.turn(1755, (1750, 1755), 1750.1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    stop, = trade.open_sl_orders
    qty = trade.amount
    sl = ex.fetch_stoploss_order(stop.order_id, ETH)
    triggered = dict(sl, status="closed", info=dict(actualOrderId="child"))
    active = dict(sl, id="child", type="market", status="open", reduceOnly=True)
    ex.cancel_stoploss_order = Mock(side_effect=TemporaryError("撤单超时"))
    fetch = ex.fetch_order
    ex.fetch_order = Mock(side_effect=[triggered, dict(active)])
    ex.create_order = Mock(wraps=ex.create_order)
    ex._api.fetch_open_orders = Mock(return_value=[])
    monkeypatch.setattr(ex.fetch_orders.__func__, "native", lambda *_: [])
    bot.wallets.update = lambda *_: None
    if poll.startswith("history"):
        working = dict(active, filled=.005, remaining=.172, cost=8., average=1600.)
        history = Mock(return_value=[working])
        monkeypatch.setattr(ex.fetch_orders.__func__, "native", history)
        bot.wallets.get_owned = lambda *_: qty
        first = dict(working, filled=0., remaining=qty, cost=0.) if poll == "history-first" else working
        error = TemporaryError("子单超时")
        if poll == "history-first": error.__cause__ = ccxt.ExchangeError("子单查询失败")
        ex.fetch_order.side_effect = [triggered, dict(first), triggered, error]
        bot.process()
        assert (stop.safe_filled, stop.safe_remaining) == (first["filled"], first["remaining"])
        def check_close():
            frame, _ = bot.strategy.dp.get_analyzed_dataframe(ETH, "1h")
            frame.loc[1, ["enter_long", "enter_tag"]] = [1, "ETHBreak"]
            bot.wallets.get_owned = lambda *_: 0.
            bot._notify_exit = Mock(wraps=bot._notify_exit)
            bot.handle_protections = Mock(wraps=bot.handle_protections)
            if poll.endswith("-wallet"):
                def refresh(*_):
                    if not trade.is_open:
                        bot.wallets.update = lambda *_: None
                        raise TemporaryError("平仓后余额刷新失败")
                bot.wallets.update = refresh
            if poll == "history-notify": bot._notify_exit.side_effect = TemporaryError("通知失败")
            bot.process()
            assert not trade.is_open
            if poll.endswith("-wallet"): assert bot.wallets.update is not refresh
            assert not [c for c in ex.create_order.call_args_list if c.kwargs["side"] == "buy"]
            bot.handle_protections.assert_called_once_with(ETH, trade.trade_direction)
            assert not Trade.get_open_trades() and bot.strategy.is_pair_locked(ETH, side="long")
        if poll in ("history-close", "history-pending", "history-wallet", "history-notify"):
            if poll == "history-pending": KeyValueStore.store_value(f"pending.exit.{trade.id}", "1767229440000:test")
            history.return_value = [dict(working, status="closed", filled=qty, remaining=0., cost=1600*qty)]
            check_close()
            bot._notify_exit.assert_called_once_with(trade, "stoploss", True)
            return
        bot.process()
        assert [c.kwargs["amount"] for c in ex.create_order.call_args_list] == []
        assert history.called and trade.is_open and stop.ft_is_open
        assert stop.safe_filled == .005 and stop.safe_remaining == .172
        history.return_value = [dict(working, status="expired")]
        ex.fetch_order.side_effect = [triggered, TemporaryError("子单超时")]
        bot.wallets.get_owned = lambda *_: .172
        if poll.startswith("history-timeout"):
            desk.price["now"] = 1700.
            ex.create_order.side_effect = TemporaryError("退出未回")
        bot.process()
        assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(.172, True)]
        if poll in ("history-timeout-stop", "history-timeout-reject", "history-timeout-empty", "history-timeout-canceling"):
            key = f"pending.exit.{trade.id}"
            pending = KeyValueStore.get_value(key)
            assert not trade.open_sl_orders and pending and not KeyValueStore.get_value("pending.stop." + ETH)
            stamp, client = pending.split(":")[:2]
            lost = dict(active, id="lost", clientOrderId=client, timestamp=int(stamp), filled=0., amount=.172, remaining=.172)
            ex.fetch_orders = Mock(side_effect=TemporaryError("退出历史未回"))
            if poll == "history-timeout-reject": ex.create_stoploss = Mock(side_effect=InvalidOrderException("-2021"))
            if poll in ("history-timeout-empty", "history-timeout-canceling"):
                ex._api.fetch_open_orders.side_effect = ccxt.RequestTimeout("止损列表超时")
                ex.fetch_orders = Mock(return_value=[] if poll.endswith("empty") else [dict(lost, status="canceling")])
            bot.process()
            if poll == "history-timeout-canceling": pending = pending.replace(f"{client}::", f"{client}:lost:")
            assert ex.fetch_orders.called and (ex.create_order.call_count, KeyValueStore.get_value(key)) == (1, pending)
            if poll == "history-timeout-empty":
                ex._api.fetch_open_orders.side_effect = None
                ex.create_stoploss = Mock(side_effect=InvalidOrderException("-2021"))
                ex.create_order.side_effect = None
                bot.process()  # 历史和在途都空，但原请求仍在有效期内。
                assert ex.create_order.call_count == 1 and KeyValueStore.get_value(key) == pending
                end = int(pending.split(":")[4])
                monkeypatch.setattr("time.time_ns", lambda: (end + 1001) * 1000000)
                absent = InvalidOrderException("查无此单")
                absent.__cause__ = ccxt.OrderNotFound("-2013")
                ex.fetch_order = Mock(side_effect=[TemporaryError("查询超时"), absent, absent, absent])
                ex.fetch_orders.side_effect = [[], [], [dict(lost, clientOrderId="other", status="open")], []]
                ex._api.fetch_open_orders.side_effect = lambda *a, **kw: [] if kw or ex.fetch_order.call_count != 2 else [dict(lost, clientOrderId="older")]
                for _ in range(3):
                    bot.process()
                    assert ex.create_order.call_count == 1 and KeyValueStore.get_value(key) == pending
                assert ex.fetch_order.call_args.args[-1] == {"origClientOrderId": client}
                bot.process()
                assert not trade.is_open and ex.create_order.call_count == 2
                assert ex.create_order.call_args.kwargs["reduceOnly"] and ex.create_order.call_args.kwargs["amount"] == .172
                return
            if poll == "history-timeout-stop":
                assert trade.open_sl_orders[0].safe_remaining == .172
                return
            ex.fetch_orders = Mock(return_value=[dict(lost, status="expired")])
            bot.process()
            assert ex.create_order.call_count == 2 and KeyValueStore.get_value(key) != pending
            return
        if poll.startswith("history-timeout"):
            pending = KeyValueStore.get_value(f"pending.exit.{trade.id}")
            assert not trade.open_sl_orders and pending
            stamp, client = pending.split(":")[:2]
            if poll in ("history-timeout-open", "history-timeout-restop", "history-timeout-price"):
                assert not KeyValueStore.get_value("pending.stop." + ETH)
                fill, left = (.1, .072) if poll.endswith("-price") else (0., .172)
                history.return_value = [dict(working, id="lost", clientOrderId=client, timestamp=int(stamp),
                    status="open" if poll.endswith("-open") else "expired", amount=.172, filled=fill, remaining=left, cost=1600*fill)]
                bot.wallets.get_owned = lambda *_: left
                if fill:
                    from freqtrade.exceptions import PricingError
                    quote = ex.get_rate
                    def fail(*a, **kw):
                        ex.get_rate = quote
                        raise PricingError("成交后补价失败")
                    ex.get_rate = fail
                if poll.endswith("-restop"):
                    desk.price["now"] = 1600.  # 排除独立的分步减仓信号，只核超时的补单
                    create, accepted = ex.create_stoploss, []
                    def lose(**kw):
                        o = create(**kw)
                        accepted.append(dict(o, symbol=ETH, reduceOnly=True, remaining=o["amount"],
                            info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET")))
                        raise TemporaryError("补单回执未回")
                    ex.create_stoploss = lose
                    ex._api.fetch_open_orders.side_effect = [[], ccxt.RateLimitExceeded("429"), accepted]
                    bot.process()
                bot.process()
                if fill: assert ex.get_rate == quote
                if poll.endswith("-restop"): assert len(accepted) == 1 and [o.order_id for o in trade.open_sl_orders] == [accepted[0]["id"]]
                if poll.endswith("-open"): assert trade.select_order_by_order_id("lost").ft_is_open
                assert trade.amount == left and ex.create_order.call_count == 1
                assert [o.safe_remaining for o in trade.open_sl_orders] == [left]
                return
            history.return_value = [dict(working, id="lost", clientOrderId=client, timestamp=int(stamp),
                                         status="closed", amount=.172, filled=.172, remaining=0., cost=1600*.172)]
            ex.create_order.side_effect = None
            check_close()
            assert trade.exit_reason == "uncovered" and ex.create_order.call_count == 1
            bot._notify_exit.assert_called_once_with(trade, "market", fill=True, sub_trade=False, order=trade.select_order_by_order_id("lost"))
        return
    bot.wallets.get_owned = lambda *_: round(qty - .001, 3)
    bot.handle_onexchange_order(trade)
    assert trade.amount == round(qty - .001, 3)
    bot.wallets.get_owned = lambda *_: qty
    bot.process()
    Trade.session.expire_all()
    assert (trade.amount, stop.ft_order_tag) == (qty, "child:child")
    # 止损仍在执行。下一轮限流不能按计划减，旧父单看似在挂也不能追。
    desk.price["now"] = 1755.
    frame, _ = bot.strategy.dp.get_analyzed_dataframe(ETH, "1h")
    frame["date"] = [pd.Timestamp.now(UTC) - HOUR * n + timedelta(seconds=30) for n in (2, 1)]
    frame.loc[:, ["open", "close", "day"]] = [1750., 1755., 1750.1]
    if poll in ("replace", "expired-replacement", "timeout-parent", "timeout-new", "gone", "last", "reverse", "lift-pending"):
        # 重放旧版撤单超时后已有新止损的状态。旧父单快照不能再用来触发换单。
        frame.loc[:, ["open", "close"]] = [1990., 2000.]
        create = ex.create_stoploss
        def replace(*args, **kw):
            new = create(*args, **kw)
            ex._api.fetch_open_orders.return_value = [dict(new, symbol=ETH, reduceOnly=True, remaining=new["amount"],
                info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))]
            return new
        ex.create_stoploss = Mock(side_effect=replace)
        desk.price["now"] = 2000.
        bot.strategy.bot_loop_start(datetime.now(UTC))
        assert bot.create_stoploss_order(trade, 1900.)
        ex.fetch_order.side_effect = lambda key, *a, **kw: dict(active) if key == "child" else fetch(key, *a, **kw)
        for rate in (2000., 1999., 1999.):
            desk.price["now"] = rate
            bot.process()
        ex.create_stoploss.assert_called_once()
        assert trade.amount == qty == (.089 if poll in ("timeout-parent", "timeout-new") else .33) and stop.ft_is_open
        ex.create_order.assert_not_called()
        if poll == "replace": return
        new, = [o for o in trade.open_sl_orders if o is not stop]
        def lookup(key, *a, **kw):
            if poll in ("last", "reverse", "lift-pending"):
                if key == stop.order_id: raise TemporaryError("旧父单不回")
                if key == "child":
                    if poll == "lift-pending" and not terminal: raise TemporaryError("子单未回")
                    return dict(active, status="expired" if terminal else "open", filled=0. if terminal or poll=="last" else .005)
            if poll == "gone":
                if key == stop.order_id: raise InvalidOrderException("-2013")
                if key == "child": return dict(active, status="expired")
            if key == new.order_id and poll == "timeout-new": raise TemporaryError("新止损超时") from ccxt.RequestTimeout("offline")
            if key in (stop.order_id, "child") and poll == "timeout-parent": raise TemporaryError("旧止损超时")
            if key == stop.order_id: return dict(sl)
            if key == new.order_id and poll in ("expired-replacement", "last"):
                return dict(triggered, id=key, info=dict(actualOrderId="replacement"))
            if key == "replacement": return dict(active, id=key, status="expired", filled=0., remaining=qty)
            if key == "child": raise InvalidOrderException("-2013 id: child)")
            return fetch(key, *a, **kw)
        ex.fetch_order.side_effect = lookup
        if poll == "lift-pending":
            terminal = False
            frame.loc[:, ["open", "close"]] = [2000., 2050.]
            desk.price["now"] = 2050.
            ex.cancel_stoploss_order.reset_mock()
            bot.process()
            bot.process()
            assert trade.is_open and not any(c.args[0] == new.order_id for c in ex.cancel_stoploss_order.call_args_list)
            # 只让策略走实盘的止损判断，Bot 和交易所仍是隔离模拟盘。
            bot.strategy.config = dict(bot.strategy.config, dry_run=False)
            desk.price["now"] = 1925.
            assert new.stop_price < desk.price["now"] < trade.stop_loss
            ex.cancel_stoploss_order.side_effect = lambda oid, pair: dict(id=oid, status="canceled", filled=0., fee={}, info={})
            if lift == "lift-quote":
                with monkeypatch.context() as read:
                    read.setattr(ex, "get_rate", Mock(side_effect=[1950., 1925.]))
                    bot.handle_trade(trade)
                    assert ex.get_rate.call_count == 1 and trade.is_open
            if lift in ("lift-reduce", "lift-reprice", "lift-child"):
                planned = dict(active, id="cut", price=2000., amount=.08, filled=0., remaining=.08, stopPrice=None, fee={})
                trade.orders.append(Order.parse_from_ccxt_object(planned, ETH, "sell"))
                Trade.commit()
                ex.fetch_order.side_effect = lambda key, *a, **kw: dict(planned) if key == "cut" else lookup(key, *a, **kw)
                ex.cancel_order_with_result = Mock(return_value=dict(planned, status="canceled", filled=.02, remaining=.06, cost=40., average=2000.))
            if lift == "lift-child":
                bot.update_trade_state(trade, stop.order_id, dict(active, id=stop.order_id, id_stop="child", type="stoploss",
                    status_stop="triggered", filled=.005, remaining=.325, average=1900., cost=9.5), stoploss_order=True)
                assert stop.ft_is_open and stop.safe_filled == .005
                bot.wallets.get_owned = lambda *_: .305 if ex.cancel_order_with_result.called else .325
            if lift in ("lift-reprice", "lift-child"):
                from freqtrade.exceptions import PricingError
                rate = ex.get_rate
                def price(*a, **kw):
                    if not ex.cancel_order_with_result.called: return rate(*a, **kw)
                    ex.get_rate, desk.price["now"] = rate, 1950.
                    raise PricingError("撤单记账后补价失败")
                ex.get_rate = price
                bot.process()
                bot.process()
                assert ex.get_rate == rate and (lift == "lift-child" or not trade.is_open)
                want = .305 if lift == "lift-child" else .31
                assert [(c.kwargs["amount"], c.kwargs["reduceOnly"], c.kwargs["rate"]) for c in ex.create_order.call_args_list] == [(want, True, 1925.)]
                return
            if lift in ("lift-timeout", "lift-reduce"):
                history = Mock(return_value=[])
                monkeypatch.setattr(ex.fetch_orders.__func__, "native", history)
                ex.create_order.side_effect = TemporaryError("回报丢失")
                bot.process()
                bot.process()
                assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(.31 if lift == "lift-reduce" else qty, True)]
                assert history.called and KeyValueStore.get_value(f"pending.exit.{trade.id}")
                return
            if lift == "lift-covered":
                terminal = True
                frame["open"] = 1900.  # 不追涨，单测替换完成后的保护
                desk.price["now"] = 1950.
                bot.process()
                full, = trade.open_sl_orders
                assert full.stop_price == 1947.50 and full.safe_remaining == trade.amount
                desk.price["now"] = 1947.49
                ex.fetch_funding_rate = lambda *_: dict(markPrice=1948.)
                ex.fetch_order.side_effect = [dict(ex._api.fetch_open_orders.return_value[0])]
                bot.process()
                assert trade.is_open and not ex.create_order.called and not trade.get_custom_data("deferred_floor", 0)
                return
            bot.process()
            assert not trade.is_open and not new.ft_is_open and trade.exit_reason == "uncovered"
            assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(qty, True)]
            ex.create_stoploss.assert_called_once()
            return
        if poll in ("last", "reverse"):
            if poll == "last": ex._api.fetch_open_orders.return_value = []
            terminal = False
            bot.process()
            assert stop.ft_is_open and trade.is_open
            terminal = True
            bot.process()
            if poll == "last":
                assert not stop.ft_is_open
                assert not trade.is_open or any(o is not stop for o in trade.open_sl_orders)
            else:
                assert stop.ft_is_open and stop.safe_filled == .005
                assert not any(not c.kwargs["reduceOnly"] for c in ex.create_order.call_args_list)
            return
        if poll == "gone":
            bot.process()
            assert not stop.ft_is_open and new.ft_is_open
            return
        if poll in ("timeout-parent", "timeout-new"):
            trade.set_custom_data("tail_floor", 1995.)
            desk.price["now"] = 1950.
        else: ex._api.fetch_open_orders.return_value = []
        bot.process()
        if poll in ("timeout-parent", "timeout-new") and trade.is_open: bot.process()
        ex.create_stoploss.assert_called_once()
        assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(qty, True)]
        assert not trade.is_open and trade.exit_reason == "uncovered"
        return
    ex.fetch_order.side_effect = (lambda oid, *a: dict(sl if oid == stop.order_id else active)) if poll == "stale" else DDosProtection("429")
    bot.process()
    ex.create_order.assert_not_called()
    assert stop.ft_is_open and trade.is_open
    ex.fetch_order.side_effect = [dict(active, status="expired")]
    bot.process()
    assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(qty, True)]
    assert not trade.is_open and trade.exit_reason == "uncovered"


def test_expired_child_closes_residual(desk, monkeypatch):
    test_triggered_stop_blocks_next_adjustment(desk, monkeypatch, "lift-child")
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    stop, = [o for o in trade.open_sl_orders if o.ft_order_tag == "child:child"]
    assert trade.amount == stop.safe_filled == .005
    child = dict(stop.to_ccxt_object(), id="child", type="market", side="sell", status="expired", reduceOnly=True)
    lookup = ex.fetch_order.side_effect
    ex.fetch_order.side_effect = lambda key, *a, **kw: dict(child) if key == "child" else lookup(key, *a, **kw)
    bot.wallets.get_owned = lambda *_: 0.
    frame, _ = bot.strategy.dp.get_analyzed_dataframe(ETH, "1h")
    frame.loc[1, ["enter_long", "enter_tag"]] = [1, "ETHBreak"]
    bot.handle_protections = Mock(wraps=bot.handle_protections)
    bot._notify_exit = Mock(wraps=bot._notify_exit)
    bot.process()
    assert not trade.is_open and trade.exit_reason == "stoploss_on_exchange"
    assert [c.kwargs["side"] for c in ex.create_order.call_args_list] == ["sell"]
    assert bot.strategy.is_pair_locked(ETH, side="long")
    bot.handle_protections.assert_called_once_with(ETH, trade.trade_direction)
    bot._notify_exit.assert_called_once_with(trade, "stoploss", True)


@pytest.mark.parametrize("child", [False, True, "partial", "timeout", "offline", "reload", "stale", "wallet", "cold", "delay", "cancel", "interrupted", "outdated", "expired", "stillopen", "expired-rest", "expired-part", "both-open", "wallet-rest", "partial-rest", "partial-polled", "partial-both", "add-interrupted", "add-now", "limit", "wrapped-limit", "add-throttle", "add-overlap", "add-overlap-limit", "wallet-match", "wallet-fresh", "wallet-real"])
def test_old_stop_only_one_lift(desk, child, monkeypatch):
    desk.turn(1600, (1590, 1600), enter=1)
    desk.turn(1700)
    trade, = Trade.get_open_trades()
    ex = desk.bot.exchange
    if not child: ex.markets[ETH]["precision"]["amount"] = .01
    frame, _ = desk.bot.strategy.dp.get_analyzed_dataframe(ETH, "1h")
    frame["date"] = [pd.Timestamp.now(UTC) - HOUR * n + timedelta(seconds=2) for n in (2, 1)]
    frame.loc[:, ["open", "close", "day"]] = [1750., 1755., 1750.1]
    desk.price["now"] = 1755.
    ex._api.fetch_open_orders = Mock(return_value=[])
    ex.create_stoploss = Mock(wraps=ex.create_stoploss)
    if child:
        adding = child in ("add-interrupted", "add-now", "add-throttle", "add-overlap", "add-overlap-limit")
        if child in ("add-interrupted", "add-throttle"): desk.turn(1755, (1750, 1755), 1750.1)
        old, = trade.open_sl_orders
        sl = ex.fetch_stoploss_order(old.order_id, ETH)
        ex.cancel_stoploss_order = Mock(side_effect=TemporaryError("撤单超时"))
        if not adding:
            desk.bot.process()
            assert (trade.amount, old.safe_remaining) == (.33, .089)
        part = .005 if child in ("wallet", "outdated", "wallet-match", "wallet-real") else .053 if child in ("partial", "reload", "stale") else 0.
        active = dict(sl, id="child", type="market", status="open", reduceOnly=True, filled=part,
                      remaining=old.safe_remaining-part, average=1700., cost=1700*part)
        ex.fetch_order = lambda order_id, *a, **kw: dict(sl, status="closed", info=dict(actualOrderId="child")) if order_id == old.order_id else dict(active)
        bot = desk.bot
        def turn():
            bot.strategy.bot_loop_start(datetime.now(UTC))
            bot.exit_positions([trade])
            Trade.commit()
        ex.create_order = Mock(wraps=ex.create_order)
        if adding:
            # 加仓成交已写进委托，持仓汇总未更新就中断。退出当场成交或查回，都应留下旧止损覆盖的量。
            held, qty, price = (.089, .241, 1755.) if child == "add-now" else (.33, .23, 1841.)
            if child in ("add-overlap", "add-overlap-limit"): held, qty, price = .089, .202, 2100.
            add = dict(trade.select_filled_orders("buy")[-1].to_ccxt_object(), id="add", amount=qty, average=price, cost=price*qty)
            trade.orders.append(Order.parse_from_ccxt_object(dict(add, status="open", filled=0., remaining=qty), ETH, "buy"))
            trade.update_order(dict(add, status="closed", filled=qty, remaining=0.))
            Trade.session.expire_all()
            assert trade.amount == old.safe_remaining == held and trade.select_order_by_order_id("add").safe_filled == qty
            bot.wallets.update = lambda *_: None
            bot.wallets.get_owned = lambda *_: held if child == "add-now" and ex.create_order.called else round(held+qty, 3)
            if child == "add-throttle":
                from freqtrade.exceptions import DDosProtection
                bot.wallets.update = Mock(side_effect=DDosProtection("429"))
                turn()
                ex.create_order.assert_not_called()
                Trade.session.expire_all()
                active.update(status="expired")
                bot.wallets.update = lambda *_: None
                before = {o.order_id for o in trade.orders}
                def sold(): return sum(o.safe_filled for o in trade.orders if o.order_id not in before and o.ft_order_side == "sell")
                bot.wallets.get_owned = lambda *_: round(.56 - sold(), 3)
                turn()  # 旧止损零成过期，按实成合计验余仓，不限退出笔数。
                assert all(c.kwargs["reduceOnly"] for c in ex.create_order.call_args_list)
                assert sold() == pytest.approx(.56) and not trade.is_open
                return
            if child in ("add-overlap", "add-overlap-limit"):
                desk.price["now"] = 2000.
                ex.create_order.side_effect = TemporaryError("退出未回")
                if child == "add-overlap-limit":
                    from freqtrade.exceptions import DDosProtection
                    refresh = Mock(side_effect=[DDosProtection("429"), None])
                    bot.wallets.update = lambda require_update=True: refresh() if require_update else None
                    bot.process()  # 限流当轮不因计划收仓再查、再卖。下一轮仍能正常紧急退出。
                    assert (refresh.call_count, [c.kwargs["amount"] for c in ex.create_order.call_args_list]) == (1, [])
                    assert not KeyValueStore.get_value(f"pending.exit.{trade.id}")
                bot.process()  # 紧急退出未回，收仓回调不能再卖一笔。
                assert KeyValueStore.get_value(f"pending.exit.{trade.id}")
                assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(qty, True)]
                return
            if child == "add-interrupted": ex.create_order.side_effect = TemporaryError("退出未回")
            turn()
            key = f"pending.exit.{trade.id}"
            if child == "add-interrupted":
                stamp, client = KeyValueStore.get_value(key).split(":")[:2]
                active.update(status="expired")
                sale = dict(active, id="lost", clientOrderId=client, timestamp=int(stamp), status="closed", amount=qty, filled=qty, remaining=0., cost=1700.*qty)
                monkeypatch.setattr(ex.fetch_orders.__func__, "native", lambda *_: [dict(active), sale])
                bot.wallets.get_owned = lambda *_: held if ex.create_order.call_count == 1 else 0.
                ex.create_order.side_effect = None  # 原退出已入账，失去止损的余仓走原生退出。
                turn()
            Trade.session.expire_all()
            requests = [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list]
            assert not KeyValueStore.get_value(key)
            if child == "add-interrupted":
                assert trade.select_order_by_order_id("lost").safe_filled == qty
                assert requests == [(qty, True), (held, True)]
                assert not trade.is_open and bot.wallets.get_owned(ETH, "ETH") == 0.
            else:
                assert requests == [(qty, True)]
                assert trade.is_open and trade.amount == bot.wallets.get_owned(ETH, "ETH") == held
            return
        if child == "partial":
            from freqtrade.rpc.rpc import RPC
            RPC._rpc_plot_config_with_strategy(dict(bot.config))
        if child not in (True, "partial"):
            history = Mock()
            if hasattr(ex.fetch_orders, "native"): monkeypatch.setattr(ex.fetch_orders.__func__, "native", history)
            else: monkeypatch.setattr(ex, "fetch_orders", history)
            if child in ("cold", "delay", "cancel", "interrupted"):
                active.update(status="closed", filled=.089, remaining=0., cost=151.3)
                bot.wallets.update = lambda *_: None
                bot.wallets.get_owned = lambda *_: .241
                history.return_value = [dict(active)]
                if child == "cold":
                    from freqtrade.exchange import Exchange
                    active.update(lastTradeTimestamp=None, trades=[])
                    with monkeypatch.context() as cold:
                        cold.setattr(Exchange, "fetch_stoploss_order", Exchange.fetch_stoploss_order.native)
                        cold.setattr(bot, "config", dict(bot.config, dry_run=False, runmode=RunMode.LIVE))
                        fresh = type(bot.strategy)(bot.config)
                        fresh.dp, fresh.wallets = SimpleNamespace(_exchange=SimpleNamespace(_api=Mock())), bot.wallets
                        fresh.ft_bot_start()
                        bot.startup_update_open_orders()
                    assert old.safe_filled == .089 and not old.ft_is_open and old.order_filled_utc is None
                elif child == "interrupted":
                    trade.update_order(ex.fetch_stoploss_order(old.order_id, ETH))
                    assert not old.ft_is_open and trade.amount == .33
                else:
                    ex.fetch_order = Mock(side_effect=[dict(sl, status="closed", info=dict(actualOrderId="child")),
                        InvalidOrderException(f"Order not found (pair: {ETH} id: child). Message: -2013")])
                    with pytest.raises(TemporaryError): ex.fetch_stoploss_order(old.order_id, ETH)
                    assert not Trade.session().in_transaction()
                    if child == "cancel": trade.update_order(dict(sl, status="canceled", filled=0.))
                    assert [r["id"] for r in ex.fetch_orders(ETH, NOW)] == [old.order_id]
                Trade.commit()
                Trade.session.expire_all()
                for _ in range(2):
                    bot.handle_onexchange_order(trade)
                    assert trade.amount == pytest.approx(.241) and old.safe_filled == .089
                    assert not trade.select_order_by_order_id("child")
                return
            if child in ("wallet", "outdated", "wallet-match"):
                bot.wallets.update = lambda *_: None
                bot.wallets.get_owned = lambda *_: .325
                active["timestamp"] = int(datetime.now(UTC).timestamp()*1000)
                bot.strategy.bot_loop_start(datetime.now(UTC))
                bot.update_trade_state(trade, old.order_id, ex.fetch_stoploss_order(old.order_id, ETH), stoploss_order=True)
                Trade.commit()
                history.return_value = [dict(active)]
                bot.handle_onexchange_order(trade)
                assert trade.amount == .325 and old.safe_filled == .005
                if child == "wallet-match":
                    ex.create_order.side_effect = TemporaryError("退出未回")
                    turn()
                    stamp, client = KeyValueStore.get_value(f"pending.exit.{trade.id}").split(":")[:2]
                    history.return_value.append(dict(active, id="lost", clientOrderId=client, timestamp=int(stamp),
                        status="closed", amount=.241, filled=.241, remaining=0., cost=1700.*.241))
                    bot.wallets.get_owned = lambda *_: .084
                    turn()
                    lost = trade.select_order_by_order_id("lost")
                    assert lost and lost.safe_filled == .241 and trade.is_open
                elif child == "outdated":
                    history.return_value = [dict(active, filled=0., remaining=.089)]
                    ex.create_order.side_effect = TemporaryError("退出未回")
                    for _ in range(3): turn()
                else: turn()
                assert [c.kwargs["amount"] for c in ex.create_order.call_args_list] == [.241]
                return
            if child in ("wallet-fresh", "wallet-real"):
                # 原生先按钱包调低 0.005。下一拍分清旧读数和真实成交，两张单过期后只平实仓。
                bot.wallets.update = lambda *_: None
                bot.wallets.get_owned = lambda *_: .325
                history.return_value = []
                bot.handle_onexchange_order(trade)
                assert trade.amount == .325 and not old.safe_filled
                owned = .33 - part
                bot.wallets.get_owned = lambda *_: owned
                ex.create_order.side_effect = lambda **kw: dict(active, id="expired", filled=0., cost=0., amount=kw["amount"], remaining=kw["amount"], status="expired")
                turn()
                if part: assert trade.amount == owned
                active.update(status="expired")
                ex.create_order.side_effect = None
                turn()
                assert not trade.is_open and not old.ft_is_open
                assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(.241, True), (owned, True)]
                assert trade.select_filled_orders("sell")[-1].safe_filled == owned
                return
            def lost(**kw):
                history.return_value = [dict(active), dict(active, id="lost", clientOrderId=ex._params["newClientOrderId"],
                    status="closed", amount=.241, filled=.241, remaining=0., average=1700., cost=.241*1700.)]
                raise TemporaryError("退出未回")
            ex.create_order.side_effect = lost
            turn()
            ex.create_order.assert_called_once()
            if child in ("partial-rest", "partial-polled", "partial-both"):
                # 止损子单仍覆盖 .089，紧急退出 .241 只成交 .100。收到终态后只能再退 .141。
                receipt = history.return_value[1]
                bot.wallets.update = lambda *_: None
                if child == "partial-polled":
                    receipt.update(status="open", filled=0., remaining=.241, cost=0.)
                    bot.wallets.get_owned = lambda *_: .33
                    turn()
                    assert trade.select_order_by_order_id("lost").ft_is_open
                receipt.update(status="expired", filled=.100, remaining=.141, cost=170.,
                               lastTradeTimestamp=int(datetime.now(UTC).timestamp()*1000))
                if child == "partial-both":
                    # 同时止损已成 .005，钱包剩 .225，止损还覆盖 .084，仍只退 .141。
                    active.update(filled=.005, remaining=.084, cost=8.5)
                    history.return_value[0] = dict(active)
                bot.wallets.get_owned = lambda *_: .225 if child == "partial-both" else .230
                if child == "partial-polled":
                    lookup = ex.fetch_order
                    ex.fetch_order = lambda oid, *a, **kw: dict(receipt) if oid == "lost" else lookup(oid, *a, **kw)
                    bot.manage_open_orders()
                ex.create_order.side_effect = TemporaryError("余仓退出未回")
                for _ in range(3): turn()
                assert trade.amount == .230 and old.ft_is_open and old.safe_remaining == pytest.approx(active["remaining"])
                assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(.241, True), (.141, True)]
                return
            if child in ("expired-rest", "expired-part", "both-open", "wallet-rest", "limit", "wrapped-limit"):
                # 止损子单继续成交，另一张只减仓委托以客户单号分别认回。
                history.return_value[1].update(status="open" if child == "both-open" else "expired", filled=0., remaining=.241, cost=0.)
                bot.wallets.update = lambda *_: None
                bot.wallets.get_owned = lambda *_: .325 if child == "wallet-rest" else .33
                if child == "wallet-rest": bot.handle_onexchange_order(trade)
                if child in ("limit", "wrapped-limit"):
                    from freqtrade.exceptions import DDosProtection
                    def limited():
                        if child == "limit": raise DDosProtection("429")
                        raise TemporaryError("限流") from ccxt.RateLimitExceeded("429")
                    bot.wallets.update = Mock(side_effect=limited)
                    turn()
                    assert bot.wallets.update.called
                    ex.create_order.assert_called_once()
                    return
                first = history.return_value[1]
                turn()
                calls = ex.create_order.call_args_list
                extra = [] if child == "both-open" else [.236 if child == "wallet-rest" else .241]
                if child == "expired-part":
                    # 两张退出都零成交过期，旧止损子单部分成交 0.005，仍须只减未覆盖的 0.241。
                    active.update(filled=.005, remaining=.084, cost=.005*1700.)
                    history.return_value[0] = dict(active)
                    history.return_value[1].update(id="retry", status="expired", filled=0., remaining=.241, cost=0.)
                    history.return_value.append(first)
                    bot.wallets.get_owned = lambda *_: .325
                    turn()
                    extra.append(.241)
                assert [c.kwargs["amount"] for c in calls] == [.241] + extra
                assert all(c.kwargs["reduceOnly"] for c in calls)
                return
            if child in ("expired", "stillopen"):
                key = f"pending.exit.{trade.id}"
                assert KeyValueStore.get_value(key) and old.ft_is_open
                for item in history.return_value:
                    item.update(status="expired", filled=0., remaining=item["amount"], cost=0.)
                if child == "stillopen": history.return_value[0]["status"] = "open"
                bot.wallets.update = lambda *_: None
                bot.wallets.get_owned = lambda *_: .33
                ex.fetch_order = Mock(side_effect=InvalidOrderException(f"Order not found (pair: {ETH} id: child). Message: -2013"))
                ex.create_order.side_effect = None
                turn()
                assert old.ft_is_open == bool(KeyValueStore.get_value(key)) == (child == "stillopen")
                assert [c.kwargs["amount"] for c in ex.create_order.call_args_list] == ([.241] if child == "stillopen" else [.241, .33])
                return
            active.update(status="closed", filled=.089, remaining=0., cost=.089*1700., timestamp=int(datetime.now(UTC).timestamp()*1000))
            if child != "stale": history.return_value[0] = dict(active)
            trade.fee_open_currency = "USDT"
            bot.wallets.update = lambda *_: None
            bot.wallets.get_owned = lambda *_: 0.
            bot.wallets.check_exit_amount = lambda *_: False
            if child == "reload":
                assert old.ft_is_open and old.safe_filled == .053
                ex.fetch_order = Mock(side_effect=InvalidOrderException("-2013"))
                turn()
                bot.handle_onexchange_order(trade)
                assert not trade.is_open and not old.ft_is_open and old.safe_filled == .089
                ex.create_order.assert_called_once()
                return
            turn()
            assert trade.is_open and trade.amount == pytest.approx(.241)
            ex.create_stoploss.reset_mock()
            if child == "offline":
                bot.wallets.get_owned = lambda *_: .241
                bot.wallets.check_exit_amount = lambda *_: True
                history.side_effect = TemporaryError("历史暂时不可用")
                turn()
                assert any(o.safe_remaining == .241 for o in trade.open_sl_orders)
                ex.create_order.assert_called_once()
                return
            if child == "stale":
                for _ in range(2):
                    bot.handle_onexchange_order(trade)
                    assert not old.ft_is_open and old.safe_filled == .089
                    assert trade.close_profit_abs == pytest.approx(3.948469)
            else: turn()
            ex.create_stoploss.assert_not_called()
            ex.create_order.assert_called_once()
            assert not trade.is_open
            assert not trade.select_order_by_order_id("child")
            assert trade.select_order_by_order_id("lost").safe_filled == .241
            assert trade.close_profit_abs == pytest.approx(3.948469)
            return
        for _ in range(3): turn()
        assert [c.kwargs["amount"] for c in ex.create_order.call_args_list] == [.241]
        assert ex.create_order.call_args.kwargs["reduceOnly"]
        assert trade.amount == pytest.approx(.089) and trade.is_open
        return
    trade.stop_loss += .01
    for _ in range(3):
        desk.bot.process()
        if trade.exit_reason == "uncovered": break
    assert ex.create_stoploss.call_count <= 2 and ex._api.fetch_open_orders.called
    assert trade.exit_reason == "uncovered" and trade.amount < .089  # 原生减仓已成交，不把尾量当平仓
    frame["date"] = [pd.Timestamp.now(UTC) - HOUR * n + timedelta(seconds=10) for n in (2, 1)]
    for _ in range(3): desk.bot.process()
    assert trade.amount == pytest.approx(.009) and trade.is_open
    assert any(o.safe_remaining >= trade.amount for o in trade.open_sl_orders)
    assert trade.nr_of_successful_entries == 1


def test_dry_run_walk(desk):
    # 走完五步，止损只升不降。
    turn = desk.turn
    seen = [turn(1600, (1590, 1600), enter=1), turn(1699.9), turn(1700), turn(1760, (1750, 1760), 1750), turn(1760, (1750, 1760), 1750.1), turn(1850, (1790, 1850)), turn(1845, (1840, 1845)), turn(2000), turn(2050, (2040, 2050), 2050)]
    assert [(done, parts) for done, parts, _ in seen] == [("买", 2), ("买", 2), ("买卖", 1), ("买卖", 1), ("买卖买", 4), ("买卖买", 4), ("买卖买买", 7), ("买卖买买卖", 3), ("买卖买买卖", 3)]
    stops = [stop for *_, stop in seen]
    assert stops == sorted(stops) and stops[0] == 1520 and stops[2] == pytest.approx(1603.2, abs=.02) and stops[4] == pytest.approx(1672, abs=.02) and stops[6] >= 1752.75
    # 价跌到止损，整笔平光，一单不留。
    desk.price["now"] = stops[-1] - 5
    desk.bot.process()
    assert not Trade.get_open_trades() and not [o for t in Trade.get_trades([]) for o in t.orders if o.ft_is_open]


@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("error", [ccxt.RequestTimeout("没回音"), ccxt.ExchangeNotAvailable("503"), ccxt.OperationFailed("-1006"), ccxt.RateLimitExceeded("-1015"), ccxt.OperationRejected("-4131")])
@pytest.mark.parametrize("found", ["filled", "absent", "blind"])
def test_lost_reply_is_looked_up(desk, monkeypatch, side, error, found, caplog):
    caplog.set_level("INFO")
    # 发单没回音，先按这张的单号查。查到就当回执用，查不到照旧报错，都只发过一张。明说没收的不查。
    ex, waits, row = desk.bot.exchange, [], dict(id="7", status="closed")
    desk.bot.strategy.bot_loop_start(datetime.now(UTC))
    monkeypatch.setitem(ex._config, "dry_run", False)
    monkeypatch.setattr("time.sleep", waits.append)
    ex._api.create_order = Mock(side_effect=error)
    gone = InvalidOrderException("-2013")
    ex.fetch_order = Mock(side_effect=dict(filled=[gone, row], absent=[gone] * 3, blind=[TemporaryError("查也没回音")] * 3)[found])  # 头一次常常还没查到
    send = lambda: ex.create_order(pair=ETH, ordertype="market", side=side, amount=.1, rate=1600., leverage=1, reduceOnly=side == "sell")
    asked = isinstance(error, ccxt.OperationFailed) and not isinstance(error, ccxt.RateLimitExceeded)
    if asked and found == "filled": assert send() is row
    else:
        with pytest.raises(TemporaryError): send()
    client = ex._api.create_order.call_args.args[-1]["newClientOrderId"]
    looks = dict(filled=2, absent=3, blind=3)[found] * asked
    ex._api.create_order.assert_called_once()
    assert [(c.args, c.kwargs) for c in ex.fetch_order.call_args_list] == [((client, ETH, {"origClientOrderId": client}), {"count": 0})] * looks and waits == [0, 1, 2][:looks]
    assert caplog.messages.count("按单号查回发单") == int(asked and found == "filled")
    assert "newClientOrderId" not in ex._params


@pytest.mark.parametrize("filled", [0., .04])
def test_late_entry_stop(desk, monkeypatch, filled):
    bot, ex = desk.bot, desk.bot.exchange
    bot.strategy.bot_loop_start(datetime.now(UTC))
    monkeypatch.setattr("time.sleep", lambda _: None)
    def lost(*a, **kw):
        raise TemporaryError("没回音") from ccxt.RequestTimeout()
    monkeypatch.setattr(type(ex).create_order, "native", lost)
    row = dict(id="123", symbol=ETH, status="open", side="buy", amount=.1, filled=filled, remaining=.1-filled,
               average=1600., price=1600., type="market", cost=filled*1600., fee={}, timestamp=int(datetime.now(UTC).timestamp()*1000))
    monkeypatch.setattr(ex, "fetch_order", Mock(side_effect=[InvalidOrderException("gone"), row]))
    monkeypatch.setattr(bot, "get_valid_enter_price_and_stake", lambda *a, **kw: (1600., 160., 1.))
    monkeypatch.setattr(bot.strategy, "confirm_trade_entry", lambda *a, **kw: True)
    monkeypatch.setattr(bot.wallets, "get_owned", Mock(return_value=filled))
    assert bot.execute_entry(ETH, 160., ordertype="market", enter_tag="ETHBreak")
    trade, = Trade.get_open_trades()
    original = trade.orders[0]
    assert (original.order_id, original.filled, original.ft_is_open, ex.fetch_order.call_count) == ("123", filled, True, 2)
    assert [o.safe_remaining for o in trade.open_sl_orders] == ([filled] if filled else [])
    row.update(status="closed", filled=.1, remaining=0., cost=160., lastTradeTimestamp=row["timestamp"]+500)
    bot.wallets.get_owned.return_value = .1
    bot.update_trade_state(trade, "123", row)
    assert trade.amount == .1 and not original.ft_is_open and len(trade.select_filled_orders("buy")) == 1
    bot.handle_stoploss_on_exchange(trade)
    assert [o.safe_remaining for o in trade.open_sl_orders] == [.1]


@pytest.mark.parametrize("reject", [ccxt.RateLimitExceeded, ccxt.DDoSProtection])
def test_lost_reply_limit(desk, monkeypatch, reject):
    bot, ex = desk.bot, desk.bot.exchange
    bot.strategy.bot_loop_start(datetime.now(UTC))
    monkeypatch.setitem(ex._config, "dry_run", False)
    monkeypatch.setattr("time.sleep", lambda _: None)
    ex._api.create_order = Mock(side_effect=ccxt.RequestTimeout())
    ex._api.fetch_order = Mock(side_effect=reject("429" if reject is ccxt.RateLimitExceeded else "418"))
    ex._api.last_response_headers = {"Retry-After": "120"}
    started = time.monotonic()
    with pytest.raises(TemporaryError) as error:
        ex.create_order(pair=ETH, ordertype="market", side="sell", amount=.1, rate=1600., leverage=1, reduceOnly=True)
    assert isinstance(error.value.__cause__, ccxt.RequestTimeout)
    assert ex._api.fetch_order.call_count == ex._api.create_order.call_count == 1
    assert ex.receipt_after >= started + 120


@pytest.mark.parametrize("delay", [0, 9])
def test_stop_remaining_after_read(desk, monkeypatch, delay):
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex, clock, actions = desk.bot, desk.bot.exchange, [20], []
    trade, = Trade.get_open_trades()
    bot.cancel_stoploss_on_exchange(trade)
    monkeypatch.setattr("time.time_ns", lambda: clock[0]*10**9)
    KeyValueStore.store_value("naked." + ETH, f"{trade.id}:0")
    KeyValueStore.store_value("pending.stop." + ETH, trade.id)
    def read(*a):
        actions.append(("查", clock[0]))
        clock[0] += delay
        raise StopIteration
    def replace(**kw):
        actions.append(("挂", clock[0]))
        clock[0] += 10
        raise TemporaryError()
    monkeypatch.setattr(bot.strategy, "_checked", read)
    monkeypatch.setattr(ex, "create_stoploss", replace)
    monkeypatch.setattr(bot, "execute_trade_exit", lambda *a, **kw: actions.append(("退", clock[0])))
    bot.create_stoploss_order(trade, trade.stop_loss)
    assert actions == ([("查", 20), ("退", 29)] if delay else [("查", 20), ("挂", 20), ("退", 30)])


@pytest.mark.parametrize("lost", [False, True])
def test_stop_in_the_same_loop(desk, lost):
    # 开仓、加仓成交的那一轮就挂上足量止损。那一张没回音，也没挂上，下一轮照旧核对后补一张，仓还在。
    ex, process, seen = desk.bot.exchange, desk.bot.process, []
    create, fail = ex.create_stoploss, [lost]
    def place(**kw):
        if fail.pop() if fail else False: raise TemporaryError("没回音")
        return create(**kw)
    ex.create_stoploss, ex._api.fetch_open_orders = Mock(side_effect=place), Mock(return_value=[])
    def once():
        process()
        trade, = Trade.get_open_trades()
        seen.append(any(o.safe_remaining >= trade.amount for o in trade.open_sl_orders))
    desk.bot.process = once
    assert desk.turn(1600, (1590, 1600), enter=1)[:2] == ("买", 2)
    desk.turn(1700)
    assert desk.turn(1755, (1750, 1755), 1750.1)[:2] == ("买卖买", 4)
    assert seen == [not lost] + [True] * 8 and ex.create_stoploss.call_count == 3 + lost


@pytest.mark.parametrize("raised", [True, False])
@pytest.mark.parametrize("case,sent,end,reason", [
    ("丢一张", [0, 5], None, None), ("一直丢", [0, 5, 10, 15, 20], 25, "uncovered"), ("一直卡满", [0, 12], 26, "uncovered"),
    ("一直限流", [0, 5, 10, 15, 20], 25, "uncovered"), ("清单也断", [0], 25, "uncovered"),
    ("限流跌穿", [0, 5], 5, "uncovered"), ("限流到期", [0, 5], 5, "elapsed"), ("限流下架", [0, 5], 5, "delisted"),
    ("跌穿", [0, 5], 5, "uncovered"), ("明说不收", [0], 0, "emergency_exit"), ("到期", [0], 0, "elapsed"),
])
def test_lost_stop_is_retried(desk, monkeypatch, raised, case, sent, end, reason, caplog):
    caplog.set_level("INFO")
    # 换止损、补止损那张没回音，清单里也没有：不当场平，下一轮再补。从头一张算起最多裸 30 秒，限流、清单读不到、请求卡满都不推后。
    # 价格已到线的当轮平，明说不收的当场平，别的退出照走。原来丢一张就把整仓市价平掉。
    from freqtrade.exceptions import DDosProtection
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex, clock, placed = desk.bot, desk.bot.exchange, [0], []
    trade, = Trade.get_open_trades()
    stamp = time.time_ns() // 10**9
    monkeypatch.setattr("time.time_ns", lambda: (stamp + clock[0]) * 10**9)
    if case == "到期": trade.enter_tag, trade.select_filled_orders("buy")[0].order_filled_date = "旧标签", datetime.now(UTC) - timedelta(hours=21)
    if raised: trade.stop_loss += 20
    else: bot.cancel_stoploss_on_exchange(trade)
    Trade.commit()
    create, ex._api.fetch_open_orders = ex.create_stoploss, Mock(return_value=[])
    if case == "清单也断": ex._api.fetch_open_orders.side_effect = ccxt.RequestTimeout("清单断了")
    def place(**kw):
        placed.append(clock[0])
        if case == "丢一张" and len(placed) > 1: return create(**kw)
        if case == "明说不收": raise InvalidOrderException("-4120")
        if "限流" in case: raise DDosProtection("429") from ccxt.RateLimitExceeded("-1003")
        if case == "一直卡满": clock[0] += ex._api.timeout // 1000  # 10 秒
        raise TemporaryError("没回音")
    ex.create_stoploss = place
    for _ in range(9):
        bot.process()
        if not trade.is_open or trade.open_sl_orders: break
        assert KeyValueStore.get_value("naked." + ETH) == f"{trade.id}:{stamp * 1000}"  # 记在库里，重启不重数
        if case.endswith("跌穿"): desk.price["now"] = 1500.
        if case == "限流到期":
            trade.enter_tag = "旧标签"
            trade.select_filled_orders("buy")[0].order_filled_date = datetime.now(UTC) - timedelta(hours=21)
        if case == "限流下架":
            ex.markets[ETH]["info"]["deliveryDate"] = int((datetime.now(UTC) + timedelta(days=5)).timestamp() * 1000)
            ex.markets["BTC/USDT:USDT"] = dict(ex.markets[ETH], info=dict(deliveryDate=4133404800000))
        clock[0] += 2 if case == "一直卡满" else 5
    assert placed == sent and (None if trade.is_open else clock[0], trade.exit_reason) == (end, reason)
    assert caplog.messages.count("止损补挂已确认") == int(case == "丢一张")
    if case == "丢一张":
        assert [(o.safe_remaining, o.stop_price) for o in trade.open_sl_orders] == [(trade.amount, trade.stop_loss)]
        assert KeyValueStore.get_value("naked." + ETH) is KeyValueStore.get_value("pending.stop." + ETH) is None


@pytest.mark.parametrize("tag,day,btc,want", [
    ("ETHBreak", 5, True, "delisted"), ("旧策略.分支", 5, True, "delisted"), ("旧标签", 300, True, "delisted"),
    ("旧标签", None, True, "elapsed"), ("旧标签", None, False, "elapsed"),  # 没有下架日；BTC 那行没取到，不能把统一的 2100 年当下架日
    ("旧标签", "报错", True, "elapsed"), ("ETHBreak", None, True, None), ("ETHBreak", None, False, None), ("ETHBreak", "报错", True, None),
])
def test_delisted_position_is_closed(desk, tag, day, btc, want):
    # 在手的合约公告了下架日就平，止损一起撤掉。没有下架日不动，查询出错当没有，满时长照平。原来拿到交割，库里那笔永远开着，整个账户停开。
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    trade.enter_tag, forever = tag, 4133404800000
    if want != "delisted": trade.select_filled_orders("buy")[0].order_filled_date = datetime.now(UTC) - timedelta(hours=21)
    Trade.commit()
    ex = desk.bot.exchange
    ex.markets[ETH]["info"]["deliveryDate"] = int((datetime.now(UTC) + timedelta(days=day)).timestamp() * 1000) if type(day) is int else forever
    if btc: ex.markets["BTC/USDT:USDT"] = dict(ex.markets[ETH], info=dict(deliveryDate=forever))
    if day == "报错": ex.check_delisting_time = Mock(side_effect=ValueError("读不出"))
    ex._api.publicGetExchangeInfo = ex._api.fapiPublicGetExchangeInfo = Mock(side_effect=AssertionError("不许另打接口"))
    desk.price["now"] = 1601.
    desk.bot.process()
    assert (trade.is_open, trade.exit_reason) == (want is None, want) and len(trade.open_sl_orders) == (want is None)


@pytest.mark.parametrize("arrived", [True, False])
def test_lost_cut_is_checked_first(desk, monkeypatch, arrived, caplog):
    caplog.set_level("INFO")
    # 止损读得到、减仓单没回音。查清以前不再发第二张。到了的认回来，过了签名有效期还查无此单，才重发。
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex, sent = desk.bot, desk.bot.exchange, []
    trade, = Trade.get_open_trades()
    submit = ex.create_order
    def lose(**kw):
        sent.append((kw["amount"], ex._params.get("newClientOrderId")))
        if len(sent) == 1: raise TemporaryError("没回音") from ccxt.RequestTimeout("超时")
        return submit(**kw)
    ex.create_order, fetch = lose, ex.fetch_order
    ex._api.fetch_open_orders = Mock(return_value=[])
    def look(oid, *args, **kw):
        if sent and oid == sent[0][1]: raise InvalidOrderException("查无此单") from ccxt.OrderNotFound("-2013")
        return fetch(oid, *args, **kw)
    ex.fetch_order = look
    desk.price["now"] = 1700.
    for _ in range(3): bot.process()
    assert [amount for amount, _ in sent] == [.088] and trade.amount == .177
    stamp = datetime.now(UTC)
    if arrived:
        ex.fetch_orders = Mock(return_value=[dict(id="cut", clientOrderId=sent[0][1], symbol=ETH, side="sell", type="market", reduceOnly=True, status="closed", amount=.088, filled=.088, remaining=0.,
                                                 price=1700., average=1700., cost=149.6, timestamp=int(stamp.timestamp()*1000), lastTradeTimestamp=int(stamp.timestamp()*1000), fee=None, info={})])
        bot.wallets.get_owned = lambda *_: .089
    else: monkeypatch.setattr("time.time_ns", lambda: int((stamp + timedelta(seconds=30)).timestamp()) * 10**9)
    for _ in range(2): bot.process()
    assert caplog.messages.count("按单号查回发单") == int(arrived)
    assert len(sent) == 2 - arrived and (trade.is_open, trade.amount, trade.exit_reason) == (True, .089, "减")
    assert [(o.safe_remaining, o.stop_price) for o in trade.open_sl_orders] == [(.089, pytest.approx(1603.2, abs=.02))]


def test_stop_follows_a_cut_at_once(desk):
    # 刚挂过止损就减、就收，下一轮就换成新价新数量，不等原生那六十秒。turn 里每一步都核。换完别的止损照旧六十秒。
    turn, every = desk.turn, lambda: desk.bot.strategy.order_types.get("stoploss_on_exchange_interval", 60)
    turn(1649, (1640, 1649), enter=1)
    assert turn(1700, wait=0) == ("买卖", 1, pytest.approx(1652.3, abs=.02)) and every() == 60
    turn(1760, (1750, 1760), 1750.1)
    turn(1850, (1840, 1850))
    assert turn(2000, wait=0)[:2] == ("买卖买买卖", 3) and every() == 60
    trade, = Trade.get_open_trades()
    trade.stop_loss += 5  # 只是价往上挪，数量没变的，刚换过就不急着再换
    old = trade.open_sl_orders[0].stop_price
    desk.bot.process()
    assert trade.open_sl_orders[0].stop_price == old < trade.stop_loss and every() == 60


@pytest.mark.parametrize("where,jump", [("追满", 1.0029), ("满", 1.02), ("满", 1.04), ("追", 1.04)])
@pytest.mark.parametrize("small", [False, True])  # 减过再加，和按旧规则开的最小头仓直接加
def test_filled_cost_never_over_cap(desk, small, where, jump):
    # 报完价盘口跳贵了，按真成交的价算，投进去的钱也不过「最多」。没成的那次数量不变、止损还在，下一根再加。
    trade = lambda: Trade.get_open_trades()[0]

    def spent():
        fills = trade().select_filled_orders()
        return max(trade().stake_amount, sum(o.safe_price * o.safe_filled * (1 if o.ft_order_side == "buy" else -1) for o in fills))
    strategy, most = desk.bot.strategy, PRODUCTION["分步"]["ETHBreak"]["最多"]
    strategy.position_adjustment_enable = not small
    desk.turn(1600, (1590, 1600), enter=1)
    strategy.position_adjustment_enable = True
    assert (desk.sent[0]["type"], desk.sent[0].get("timeInForce")) == ("MARKET", None) and (trade().amount < .02) is small
    if not small: desk.turn(1700)
    for step, bar, parts in ("追", (1750, 1760), 4), ("满", (1840, 1845), 7):
        before, low = (trade().amount, trade().nr_of_successful_entries), trade().stop_loss
        _, got, stop = desk.turn(bar[1], bar, 1750.1, jump=jump if step in where else 1)
        assert spent() <= most
        if step in where and jump > 1.003:
            assert (trade().amount, trade().nr_of_successful_entries) == before and stop >= low
            _, got, _ = desk.turn(bar[1], bar, 1750.1)
        assert got == parts and spent() <= most
        assert trade().stake_amount >= parts * SHARE * .99 - .001 * bar[1]  # 每日回放认的下限，低于它会报「不到这一步的份数」
    for q in desk.sent[1:]: assert (q["type"], q.get("timeInForce"), q["side"]) == ("LIMIT", "FOK", "BUY")
    assert spent() > most * .98


def test_only_adds_are_limited(tmp_path, guard):
    # 只有加仓带限价。减仓、开新仓、出场和止损都照配置，配置本身不改。
    kinds = lambda bot: (bot.order_types["entry"], bot.order_time_in_force["entry"])
    bot = make(RunMode.DRY_RUN, bars=[(1750, 1760)], day=1760, user_data_dir=tmp_path)
    guard.until(9999999999)
    added, head = hold(*CUT), hold(HEAD)
    price = lambda trade: bot.custom_entry_price(ETH, trade, NOW, 1760, "追" if trade else "SP02", "long")
    for reset in (lambda: price(None) == 1760), (lambda: wallet(bot, head) or ask(bot, head, 1700) == ("减", 1)):
        wallet(bot, added)
        assert ask(bot, added, 1760) == ("追", 4) and kinds(bot) == ("limit", "FOK") and price(added) == 1765.27  # 向下取到价位
        assert {k: v for k, v in bot.order_types.items() if k != "entry"} == {k: v for k, v in PRODUCTION["order_types"].items() if k != "entry"} and bot.order_time_in_force["exit"] == "GTC"
        assert reset() and kinds(bot) == ("market", "GTC")
    assert bot.config["order_types"] == PRODUCTION["order_types"] and bot.config["order_time_in_force"] == PRODUCTION["order_time_in_force"]


@pytest.mark.parametrize("qty,status", [(.089, "expired"), (.055, "open")])
def test_reload_recorded_stop(desk, monkeypatch, qty, status):
    bot, trade = desk.bot, hold(HEAD)
    entry, = trade.orders
    row = dict(id="parent", symbol=ETH, side="sell", type="market", status="expired", reduceOnly=True, amount=.178,
               timestamp=int(NOW.timestamp()*1000), filled=qty, remaining=.178-qty, price=1520., average=1520., cost=1520*qty, fee=None, info={})
    stop = Order.parse_from_ccxt_object(row, ETH, "stoploss", .178, 1520.)
    stop.ft_order_tag = "child:child"
    trade.orders.append(stop)
    Trade.commit()  # 委托已保存，持仓未更新。历史先返回入场，再返回同量的子单。
    history = [dict(entry.to_ccxt_object(), type="market", amount=.178, price=1600.), dict(row, id="child", status=status)]
    monkeypatch.setattr(bot.exchange.fetch_orders.__func__, "native", lambda *_: history)
    bot.wallets.get_owned = lambda *_: .178-qty
    for _ in range(2):
        bot.handle_onexchange_order(trade)
        assert trade.is_open and trade.amount == pytest.approx(.178-qty)
        assert not stop.ft_is_open and stop.status == "expired" and trade.realized_profit < 0


@pytest.mark.parametrize("case", ["direct", "late", "resume", "fee", "feeonly", "startup_old", "startup_twice", "startup_twice_hot",
                                  "receipt", "running", "recorded", "startup_twice_equal", "late_receipt", "startup_booked",
                                  "running_exit", "startup_overlap", "running_wallet", "running_gap", "running_equal", "running_late", "startup_clock", "startup_hot", "known-close-fee", "late-close-time", "retry-funding", "retry-detail"])
def test_child_clock(desk, monkeypatch, case):
    bot, now = desk.bot, int(NOW.timestamp()*1000)
    ex = bot.exchange
    head, sold, left = (.177, .050, .127) if case in ("running_gap", "running_equal") else (.332, .19, .142)
    trade = hold((1600., head))
    trade.orders[0].funding_fee = 0.
    trade.orders[0].order_filled_date = trade.open_date = NOW-5*HOUR
    row = dict(id="stop", symbol=ETH, side="sell", type="stoploss", status="open", reduceOnly=True, amount=head,
               timestamp=now, filled=0., remaining=head, price=1520., average=1520., cost=0., fee=None, info={})
    stop = Order.parse_from_ccxt_object(row, ETH, "stoploss")
    stop.ft_order_tag = "child:sale"
    if case.startswith("startup_twice"):
        extra = dict(row, id="extra", side="buy", type="limit", price=1800., timestamp=now-1500, amount=.02, remaining=.02)
        trade.orders.append(Order.parse_from_ccxt_object(extra, ETH, "buy"))
    trade.orders.append(stop)
    Trade.commit()
    row.update(status="expired", id_stop="sale", filled=sold, remaining=left, cost=sold*1520.)
    fill = dict(order="sale", amount=sold, symbol=ETH, timestamp=now+2000, cost=sold*1520.,
                fee=dict(cost=sold*1520.*.0005, rate=.0005, currency="USDT"))
    ex.get_trades_for_order = Mock(return_value=[fill])
    bot.wallets.update = lambda *_: None
    if case in ("known-close-fee", "late-close-time"):
        # 之前减仓时已记平仓币种，过期止损仍须按子号取末次成交时间。
        done(trade, 1700., -left, NOW-4*HOUR)
        trade.fee_close_currency = "USDT"
        Trade.commit()
        ex.fetch_order = Mock(return_value=dict(row, id="sale"))
        bot.wallets.get_owned = lambda *_: 0.
        if case == "late-close-time": ex.get_trades_for_order.side_effect = TemporaryError("明细暂缺")
        bot.strategy.bot_loop_start(NOW)
        bot.handle_stoploss_on_exchange(trade)
        if case == "late-close-time":
            assert not trade.is_open and not stop.order_filled_utc and trade.fee_close_currency == "USDT"
            Trade.session.expire_all()
            ex.get_trades_for_order = Mock(return_value=[fill])
            bot.config = dict(bot.config, dry_run=False)
            bot.startup()
            for _ in range(2):
                for job in bot._schedule.get_jobs("closed-stop"): job.run()
            Trade.session.refresh(trade)
        assert not trade.is_open and trade.close_date_utc == stop.order_filled_utc == NOW + timedelta(seconds=2)
        ex.get_trades_for_order.assert_called_once_with("sale", ETH, NOW, count=0)
        return
    if case == "startup_booked":
        trade.funding_fee_running = -2.  # 原生已经取回这一期，不靠两次合计之差猜测。
        row.update(status="closed", filled=.332, remaining=0., cost=.332*1520.)
        fill.update(amount=head, cost=row["cost"])
    expired = dict(id="exit", clientOrderId="lost", timestamp=now, type="market", side="sell", reduceOnly=True, status="expired", filled=0.)
    if case.startswith("running") or case in ("receipt", "startup_overlap", "recorded"):
        bot.wallets.get_owned = lambda *_: left
        hist = dict(row, id="sale")
        del hist["id_stop"]
        monkeypatch.setattr(ex.fetch_orders.__func__, "native", lambda *_: [hist, expired] if case == "receipt" else [hist])
    if case == "recorded":
        Order.update_orders(trade.orders, dict(row, lastTradeTimestamp=now+2000))
        ex.get_trades_for_order.return_value = []
        bot.handle_onexchange_order(trade)
        assert stop.order_filled_utc == NOW + timedelta(seconds=2) and trade.amount == .142
        return
    if case == "receipt":
        trade.fee_close = .0002
        key = f"pending.exit.{trade.id}"
        KeyValueStore.store_value(key, f"{now}:lost")
        runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"](bot, trade, key, trade.stop_loss)
        assert not KeyValueStore.get_value(key) and stop.order_filled_utc == NOW + timedelta(seconds=2)
        assert trade.fee_close == .0005
        ex.get_trades_for_order.assert_called_once()
        return
    if case.startswith(("startup", "running")):
        monkeypatch.setitem(bot.config, "dry_run", False)
        monkeypatch.setitem(ex._config, "dry_run", False)
        trigger = dict(status="closed", info=dict(actualOrderId="sale"))
        ex.fetch_order = Mock(side_effect=[dict(row, id="sale")])
        ex.get_liquidation_price = Mock(return_value=0.)
        if case == "startup_hot": trade.funding_fee_running = -2.5
        later = -.5 if case.startswith("running") or case in ("startup_clock", "startup_hot") else 0.
        def snapshot(symbol, since, limit):
            entries = [(now-4*3600000, -2.), (now+4*3600000, later)]
            return [dict(timestamp=ts, amount=n) for ts, n in entries if ts >= since and n]
        ex._api.fetch_funding_history = Mock(side_effect=snapshot)
        ex.get_funding_fees = desk.native_funding.__get__(ex)
        if case.startswith("startup_twice"):
            if case.endswith(("_hot", "_equal")): bot.strategy.bot_loop_start(NOW)
            extra.update(status="closed", filled=.02, remaining=0., cost=36., average=1800., lastTradeTimestamp=now-1000)
            ex.get_trades_for_order = Mock(side_effect=lambda oid, *a, **kw: [fill] if oid == "sale" else [])
            ex.cancel_stoploss_order = Mock(return_value={})
            stale = dict(row, id="sale", status="open", filled=.05, cost=76., remaining=.282)
            ex.fetch_order = Mock(side_effect=[extra, dict(row, id="sale"), stale])
            if case.endswith("_equal"):
                extra.update(timestamp=now+500, lastTradeTimestamp=now+1000)
                first = [[], [fill]]
                ex.get_trades_for_order.side_effect = lambda oid, *a, **k: first.pop(0) if oid == "sale" else []
                ex.fetch_order.side_effect = [extra, dict(row, id="sale"), dict(row, id="sale")]
            bot.startup_update_open_orders()
            if case.endswith("_equal"):
                assert trade.open_rate == 1611.36 and trade.fee_close_currency == "USDT"
                assert stop.order_filled_utc == NOW + timedelta(seconds=2)
            assert trade.is_open and trade.amount == .162 and stop.safe_filled == .19
            return
        if case == "startup_old":
            ex.fetch_order = Mock(side_effect=lambda oid, *a, **kw: {"stop":trigger, "sale":dict(row, id="sale")}[oid])
            prev = dict(row, id="prev", id_stop="other", filled=.03, amount=.03, cost=45.6, timestamp=now-120000)
            early = Order.parse_from_ccxt_object(prev, ETH, "stoploss")
            early.ft_order_tag = "child:other"
            trade.orders.append(early)
            trade.funding_fee_running = -2.
            trade.update_trade(early)
            trade.set_funding_fees(-2.)
            Trade.commit()
        if case.startswith("running") or case == "startup_overlap": ex.get_trades_for_order.return_value = []
        if case.startswith("running"):
            trade.funding_fee_running = -2.5 if case == "running_late" else -2.
            bot.update_trade_state(trade, "stop", row, stoploss_order=True, send_msg=False)
        else: bot.startup_update_open_orders()
        if case in ("startup_clock", "startup_hot"):
            ex.get_trades_for_order.assert_called_once()
            assert (stop.funding_fee, trade.funding_fee_running, trade.funding_fees) == (-2., -.5, -2.5)
        bot.update_funding_fees()
        if case == "startup_overlap":
            other = dict(hist, id="other", timestamp=now+3600000, amount=.142, filled=0., status="open")
            sl = Order.parse_from_ccxt_object(other, ETH, "stoploss")
            sl.ft_order_tag = "child:second"
            trade.orders.append(sl)
            Trade.commit()
            other.update(status="expired", filled=.02, remaining=.122, cost=31., average=1550.)
            bot.update_trade_state(trade, sl.order_id, dict(other, id_stop="second"), stoploss_order=True, send_msg=False)
            monkeypatch.setattr(ex.fetch_orders.__func__, "native", lambda *_: [hist, dict(other, id="second")])
            bot.wallets.get_owned = lambda *_: .122
            ex.get_trades_for_order.side_effect = lambda oid, *a, **kw: [fill] if oid == "sale" else []
            bot.handle_onexchange_order(trade)
            bot.update_funding_fees()
            assert trade.funding_fees == -2. and trade.amount == .122 and not sl.order_filled_utc
            return
        if case == "startup_booked":
            assert not trade.is_open and trade.close_profit_abs == pytest.approx(-29.07792)
            return
        if case in ("running_wallet", "running_gap", "running_equal"):
            owned = {"running_wallet": .141, "running_gap": .126, "running_equal": .127}[case]
            trade.fee_open_currency = "USDT"
            Trade.commit()
            ex.get_trades_for_order.return_value = [fill]
            bot.wallets.get_owned = lambda *_: owned
            bot.wallets.check_exit_amount = lambda t: False
            ex.create_stoploss = Mock(side_effect=lambda **kw: dict(hist, id="next", status="open", filled=0., cost=0.,
                                            amount=kw["amount"], remaining=kw["amount"], stopPrice=kw["stop_price"]))
            bot.handle_trade = Mock(return_value=False)
            bot.exit_positions([trade])
            assert trade.amount == ex.create_stoploss.call_args.kwargs["amount"] == owned
            # 原生按钱包量补挂。成交账若还差一手，减仓照做，不能追买。
            strategy = bot.strategy
            monkeypatch.setitem(strategy.config, "runmode", RunMode.LIVE)
            strategy.dp.get_analyzed_dataframe = make(bars=[(1750, 1760)], day=1760).dp.get_analyzed_dataframe
            strategy.bot_loop_start(datetime.now(UTC)-HOUR)
            sl, = trade.open_sl_orders
            sl.update_from_ccxt_object(sl.to_ccxt_object())
            assert strategy.custom_exit(ETH, trade, NOW) is None and strategy._covered == trade.id
            assert strategy._permitted(tag="ETHBreak.追")
            result = ask(strategy, trade, 1760)
            if case == "running_wallet": assert result and result[0] == "减"
            else: assert result == (("追", 4.) if owned == left else None)
            return
        if case == "running_exit":
            other = dict(hist, id="market", type="market", status="closed", amount=.02, filled=.02, remaining=0.,
                         average=1550., price=1550., cost=31., timestamp=now+3600000, lastTradeTimestamp=now+3600000)
            monkeypatch.setattr(ex.fetch_orders.__func__, "native", lambda *_: [hist, other])
            bot.wallets.get_owned = lambda *_: .122
            ex.get_trades_for_order.side_effect = lambda oid, *a, **kw: [fill] if oid == "sale" else []
            bot.handle_onexchange_order(trade)
            # 此处只验退出量和已记交收；跨两笔的实付额由流水与整圈对账。
            assert trade.amount == .122 and stop.funding_fee == -2. and stop.order_filled_utc == NOW + timedelta(seconds=2)
            return
        if case in ("running", "running_late"):
            assert trade.funding_fees == -2.5
            ex.get_trades_for_order.return_value = [fill]
            bot.handle_onexchange_order(trade)
            bot.update_funding_fees()
            assert trade.funding_fees == -2.5 and trade.funding_fee_running == -.5
        assert stop.funding_fee == (0. if case == "startup_old" else -2.) and trade.funding_fees == -2. + later
        return
    if case in ("fee", "feeonly"):
        del row["timestamp"]
        trade.fee_close = .0002
        if case == "feeonly": del fill["timestamp"]
        bot.update_trade_state(trade, "stop", row, stoploss_order=True, send_msg=False)
        assert trade.fee_close == .0005 and trade.fee_close_currency == "USDT"
        assert stop.order_filled_utc == (NOW + timedelta(seconds=2) if case == "fee" else None)
        return
    bot.wallets.get_owned = lambda *_: .362
    after = case in ("resume", "retry-detail")
    when = NOW + timedelta(seconds=3 if after else 1)
    if case.startswith("retry-"):
        # 先后成交的加仓和止损，持仓保护正常，不靠钱包差额触发历史回读。
        done(trade, 1800., .22, when)
        trade.fee_open_currency = trade.fee_close_currency = "USDT"
        Trade.commit()
        ex._get_funding_fees_from_exchange = Mock(side_effect=TemporaryError("交收暂缺"))
        if after: ex.get_trades_for_order.return_value = []
        monkeypatch.setitem(ex._config, "dry_run", False)
        bot.update_trade_state(trade, "stop", row, stoploss_order=True, send_msg=False)
        assert not stop.order_filled_utc
        ex._get_funding_fees_from_exchange = Mock(return_value=0.)
        guard = dict(id="new", symbol=ETH, type="stoploss", side="sell", status="open", amount=.362, filled=0.,
                     remaining=.362, stopPrice=1750., price=1750., timestamp=now+3000, info={})
        ex.create_stoploss = ex.fetch_order = Mock(return_value=guard)
        ex.get_trades_for_order = Mock(return_value=[fill])
        bot.dataprovider.get_analyzed_dataframe = make().dp.get_analyzed_dataframe
        bot.strategy.config = dict(bot.strategy.config, dry_run=False)
        desk.price["now"] = 1850.
        for _ in range(3):
            bot.strategy.bot_loop_start(NOW)
            bot.exit_positions([trade])
        Trade.session.refresh(trade)
        assert trade.is_open and len(trade.open_sl_orders) == 1
        ex.get_trades_for_order.assert_called_once_with("sale", ETH, NOW, count=0)
        assert ex._get_funding_fees_from_exchange.call_count == (0 if after else 3)
    elif after:
        Order.update_orders(trade.orders, row)  # 第一次提交后中断；回来的历史是旧快照。
        stamp = int(when.timestamp()*1000)
        extra = dict(trade.orders[0].to_ccxt_object(), id="extra", type="market", amount=.22, filled=.22, price=1800.,
                     average=1800., cost=396., timestamp=stamp, lastTradeTimestamp=stamp)
        history = [dict(row, id="sale", status="open", filled=0.), extra]
    else:
        done(trade, 1800., .22, when)
        Trade.commit()
        if case.startswith("late"): ex.get_trades_for_order.return_value = []
        bot.update_trade_state(trade, "stop", row, stoploss_order=True, send_msg=False)
        history = [dict(row, id="sale")]
        ex.get_trades_for_order.return_value = [fill]
    if case != "direct" and not case.startswith("retry-"):
        monkeypatch.setattr(ex.fetch_orders.__func__, "native", lambda *_: history)
        if case == "late_receipt":
            history[0].update(lastTradeTimestamp=now+2000)
            history.append(expired)
            key = f"pending.exit.{trade.id}"
            KeyValueStore.store_value(key, f"{now}:lost")
            bot.strategy.ft_bot_start.__func__.__globals__["_recover_exit"](bot, trade, key, trade.stop_loss)
            assert not KeyValueStore.get_value(key)
        else: bot.handle_onexchange_order(trade)
    assert stop.order_filled_utc == NOW + timedelta(seconds=2)
    assert (trade.amount, trade.open_rate) == (.362, 1721.55 if after else 1679.71)
    assert trade.realized_profit == pytest.approx(-15.4964 if after else -30.6489087, abs=.001)


@pytest.mark.parametrize("case", ["add", "full", "funding", "wallet", "earlier", "receipt", "lock", "siblings", "later", "before", "after", "undated",
                                  "stale", "older", "income", "missing", "offline", "refresh", "unsorted", "reopened", "unclocked", "nodate"])
def test_reload_stop_history(desk, monkeypatch, case):
    fills = ((1600, .332),) if case in ("add", "before", "after", "older") else ADDED if case == "later" else CUT if case in ("full", "wallet", "earlier", "siblings", "undated") else (HEAD,)
    bot, trade = desk.bot, hold(*fills)
    rows, now = [], int(NOW.timestamp()*1000)
    for o in trade.orders:
        o.funding_fee = 0.
        rows.append(dict(o.to_ccxt_object(), type="market", amount=o.safe_filled, price=o.average))
    def child(tag, qty, status="expired", price=1600.):
        r = dict(id=tag + "-parent", symbol=ETH, side="sell", type="market", status=status, reduceOnly=True, amount=trade.amount,
                 timestamp=now, filled=qty, remaining=trade.amount-qty, price=price, average=price, cost=price*qty, fee=None, info={})
        o = Order.parse_from_ccxt_object(r, ETH, "stoploss")
        o.ft_order_tag = "child:" + tag
        trade.orders.append(o)
        rows.append(dict(r, id=tag))
        return o
    if case == "funding":
        trade.update_trade(child("first", .05), recalculating=True)
        trade.funding_fee_running = -2.
    if case == "undated":
        last = child("last", .03)
        del rows[-1]["timestamp"]
    elif case in ("income", "missing", "offline"):
        last = child("last", 0., "open", 1520.)
        rows[-1].update(status="expired", filled=.07, remaining=.108, cost=106.4)
        details = [dict(order="last", amount=q, timestamp=now+i*1000, cost=q*1520.) for i, q in enumerate((.05, .02), 1)]
        bot.exchange.get_trades_for_order = Mock(return_value=details if case == "income" else details[:1])
        if case == "offline": bot.exchange.get_trades_for_order.side_effect = TemporaryError("明细暂缺")
        trade.funding_fee_running = -2.
    elif case in ("unsorted", "refresh", "reopened", "unclocked", "nodate"):
        if case == "unsorted":
            child("empty", 0., "open")
            rows[-1].update(status="expired", timestamp=None)
        for tag, qty, px, when in (("a", .078, 1510., now+1000), ("b", .1, 1520., now)):
            sl = child(tag, 0., "open", px)
            rows[-1].update(status="closed", filled=qty, amount=qty, remaining=0., cost=px*qty, lastTradeTimestamp=when)
            if case == "nodate" and tag == "a":
                sl.order_date = NOW + timedelta(seconds=2)
                rows[-1].update(timestamp=None, lastTradeTimestamp=None, status="expired")
            if case == "unclocked" and tag == "b": rows[-1].update(lastTradeTimestamp=None, status="expired")
    elif case in ("receipt", "lock", "stale"):
        child("last", .05 if case == "lock" else 0., price=1520.)
        sale, price = (.128, 1490.) if case == "lock" else (.1, 1520.)
        rows.append(dict(rows[-1], id="missed", timestamp=now+1000, clientOrderId="lost", amount=sale if case == "lock" else .178,
                         price=price, average=price, filled=sale, cost=price*sale, remaining=0 if case == "lock" else .078))
    elif case == "siblings":
        child("first", 0., "open", 1590.)
        rows[-1].update(status="expired", filled=.001, remaining=.088, cost=1.59)
        child("second", .088, price=1580.)
        trade.funding_fee_running = -2.
    elif case in ("before", "after", "later", "older"):
        qty, px, add = (.3, 1660., 1662.) if case == "later" else (.19, 1520., 1800.)
        last = child("last", qty, price=px)
        rows[-1]["lastTradeTimestamp"] = now
        if case == "older":
            last.order_filled_date = NOW
            rows[-1].update(status="open", filled=.01, timestamp=now-2000, lastTradeTimestamp=now-2000)
        when = now + (-1000 if case in ("before", "older") else 1000)
        rows.append(dict(rows[0], id="added", amount=.22, filled=.22, cost=.22*add, price=add, average=add, remaining=0.,
                         timestamp=when, lastTradeTimestamp=when))
        if case == "later": trade.funding_fee_running = -2.
    elif case == "earlier":
        child("last", 0., "open")
        rows[-1]["status"] = "expired"
    elif case == "wallet":
        child("last", .001, "open")
        trade.amount = .088  # 钱包已先扣过部分成交
        rows[-1].update(status="expired", filled=.088, remaining=.001, cost=1600*.088)
    else:
        last = child("last", .055 if case == "funding" else trade.amount)
        if case == "add": rows.append(dict(rows[0], id="added", amount=.22, filled=.22, cost=352., remaining=0.))
    Trade.commit()
    history = lambda _ex, pair, since, params: [r for r in rows if not r.get("timestamp") or r["timestamp"] >= since.timestamp()*1000-10000]
    monkeypatch.setattr(bot.exchange.fetch_orders.__func__, "native", history)
    bot.wallets.update = lambda *_: None
    owned = {"stale": .078, "older": .362, "income": .108, "missing": .108, "offline": .108, "refresh": 0., "unsorted": 0., "reopened": 0., "unclocked": 0., "nodate": 0.,
             "add": .22, "full": 0., "funding": .073, "wallet": .001, "earlier": .089, "receipt": .078,
             "lock": 0., "siblings": 0., "later": .252, "before": .362, "after": .362, "undated": .059}[case]
    bot.wallets.get_owned = lambda *_: owned
    if case == "offline":
        ex = bot.exchange
        ex.fetch_order = Mock(return_value=dict(rows[-1]))
        bot.update_trade_state(trade, last.order_id, ex.fetch_stoploss_order(last.order_id, ETH), stoploss_order=True, send_msg=False)
        ex.get_trades_for_order.assert_called_once_with("last", ETH, NOW, count=0)
        assert trade.is_open and trade.amount == .108 and last.order_filled_utc is None
        return
    if case in ("wallet", "earlier"):
        key = f"pending.exit.{trade.id}"
        start = now + (30000 if case == "earlier" else 0)
        rows.append(dict(rows[-1], id="lost", timestamp=start, clientOrderId="missed", filled=0., remaining=.089, cost=0.))
        KeyValueStore.store_value(key, f"{start}:missed")
        runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"](bot, trade, key, trade.stop_loss)
        assert not KeyValueStore.get_value(key) and trade.is_open and trade.amount == owned
        return
    if case == "full":
        bot._notify_exit = Mock(wraps=bot._notify_exit)
        bot.handle_protections = Mock(wraps=bot.handle_protections)
    for _ in range(2):
        bot.handle_onexchange_order(trade)
        if case in ("unsorted", "refresh", "reopened", "unclocked", "nodate"):
            if case in ("refresh", "reopened", "unclocked"):
                if case == "reopened": rows[-1].update(status="open", filled=.05, remaining=.05, cost=76., lastTradeTimestamp=now-1000)
                monkeypatch.setitem(bot.config, "dry_run", False)
                bot.exchange.fetch_order_or_stoploss_order = Mock(return_value=dict(rows[-1], id="b-parent", id_stop="b", type="stoploss"))
                bot.update_trades_without_assigned_fees()
                assert sl.safe_filled == .1 and not sl.ft_is_open
                if case == "unclocked": assert sl.order_filled_utc is None
            assert not trade.is_open and (trade.amount, trade.close_rate) == (.078, 1510.)
            assert trade.close_profit_abs == pytest.approx(-15.29729)
            return
        if case == "lock": assert not trade.is_open and trade.close_rate == 1490. and bot.strategy.is_pair_locked(ETH, side="long")
        elif case == "siblings": assert not trade.is_open and trade.close_profit_abs == pytest.approx(4.841635)
        elif case == "full":
            assert not trade.is_open and trade.close_profit_abs == pytest.approx(8.61075)
            bot.handle_protections.assert_called_once_with(ETH, trade.trade_direction)
            bot._notify_exit.assert_called_once_with(trade, "stoploss", True)
            assert bot.strategy.is_pair_locked(ETH, side="long")
        else: assert trade.is_open and trade.amount == pytest.approx(owned)
        if case == "funding": assert last.funding_fee == -2. and trade.realized_profit == pytest.approx(-2.168)
        if case in ("income", "missing"):
            assert last.order_filled_utc == (NOW + timedelta(seconds=2) if case == "income" else None)
            for newer in (0., -.5):
                bot.exchange.get_funding_fees = lambda **kw: newer + (-2. if kw["open_date"] < NOW else 0.)
                bot.update_funding_fees()
                assert trade.funding_fees == -2. + newer
        if case == "undated": assert last.order_filled_utc is None
        if case == "older": assert last.order_filled_utc == NOW
        if case == "later": assert last.funding_fee == -2. and trade.realized_profit == pytest.approx(-8.90875346)
        if case in ("before", "after"):
            basis = (1600*.332 + 1800*.22)/.552 if case == "before" else 1600.
            assert trade.open_rate == pytest.approx((1600*.332 + 1800*.22 - qty*basis)/owned, abs=.011)
            assert trade.realized_profit == pytest.approx(qty*(px*.9995-basis*1.0005))
    if case == "missing":
        trade.set_funding_fees(0.)  # 原生资金费读取报错也会回 0，不能据此抹掉已记的 -2 和本段的 -0.5。
        assert trade.funding_fees == -2.5
        bot.exchange.get_trades_for_order.return_value = details
        bot.handle_onexchange_order(trade)
        Trade.commit()
        assert last.order_filled_utc == NOW + timedelta(seconds=2) and trade.amount == .108 and last.funding_fee == -2.
    if case == "before":
        # 再走一次普通减仓。会话刷新后也不能退回按插入顺序算。
        cut = dict(rows[-1], id="cut", side="sell", price=1720., average=1720., amount=.01, filled=.01,
                   cost=17.2, timestamp=now+60000, lastTradeTimestamp=now+60000)
        trade.orders.append(Order.parse_from_ccxt_object(cut, ETH, "sell"))
        Trade.commit()
        bot.update_trade_state(trade, "cut", cut, send_msg=False)
        assert trade.is_open and trade.open_rate == pytest.approx(basis, abs=.011)
    if case in ("receipt", "stale"):
        if case == "stale": rows[-1].update(status="open", filled=.03)
        key = f"pending.exit.{trade.id}"
        KeyValueStore.store_value(key, f"{now+500}:lost")
        runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"](bot, trade, key, trade.stop_loss)
        assert trade.exit_reason == trade.select_order_by_order_id("missed").ft_order_tag == "uncovered"


@pytest.mark.parametrize("imported", [False, True])
def test_recover_exit_amount(desk, imported):
    # 同一笔紧急退出，交易所按步长截断后成交，或被原生先认回部分成交。
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    bot, ex = desk.bot, desk.bot.exchange
    bot.cancel_stoploss_on_exchange(trade)
    key, now = f"pending.exit.{trade.id}", int(datetime.now(UTC).timestamp()*1000)
    KeyValueStore.store_value(key, now)
    if not imported: ex.markets[ETH]["precision"]["amount"] = .01
    amount, filled = ex.amount_to_contract_precision(ETH, trade.amount), .1 if imported else .17
    ex.fetch_orders = Mock(return_value=[dict(id="lost", symbol=ETH, type="market", side="sell", reduceOnly=True,
        status="expired" if imported else "closed", timestamp=now, price=1600., average=1600., amount=amount,
        filled=filled, remaining=amount-filled, cost=filled*1600., fee=None, info={})])
    bot.wallets.get_owned = lambda *_: .077 if imported else .007
    if imported: bot.handle_onexchange_order(trade)
    runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"](bot, trade, key, trade.stop_loss)
    assert trade.is_open and trade.amount == pytest.approx(bot.wallets.get_owned(ETH, "ETH"))
    if imported:
        wallet(bot.strategy, trade)
        bars, _ = bot.strategy.dp.get_analyzed_dataframe(ETH, "1h")
        bars.loc[:, ["open", "close", "day"]] = [1750., 1755., 1750.1]
        assert ask(bot.strategy, trade, 1755., bars.date.iloc[-1] + HOUR) is None
    assert trade.exit_reason == trade.select_order_by_order_id("lost").ft_order_tag == "uncovered"


@pytest.mark.parametrize("child", [False, True])
def test_old_stop_restart_timeout(desk, monkeypatch, child):
    # 停后再启动，原生会将超过五天的 InvalidOrder 当成已撤，普通超时不能走这条路。
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    stop, = trade.open_sl_orders
    if child:
        desk.turn(1700)
        stop.ft_is_open, stop.status, stop.ft_order_tag = True, "open", "child:old"
    stop.order_date = datetime.now(UTC) - timedelta(days=7)
    Trade.commit()
    monkeypatch.setitem(desk.bot.config, "dry_run", False)
    desk.bot.exchange.fetch_order = Mock(side_effect=TemporaryError("查询超时"))
    desk.bot.startup_update_open_orders()
    if child: assert any(c.args[0] == "old" for c in desk.bot.exchange.fetch_order.call_args_list)
    assert stop.ft_is_open


def test_cleanup_after_replacement_closed(desk, monkeypatch):
    test_triggered_stop_blocks_next_adjustment(desk, monkeypatch, "replace")
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    old, new = sorted(trade.open_sl_orders, key=lambda o: o.id)
    row = ex.fetch_order(new.order_id, ETH)
    old.ft_order_tag = None
    Trade.commit()
    def lookup(key, *args, **kw):
        if key == old.order_id: raise TemporaryError("旧止损读超时")
        if key == new.order_id: return dict(row, status="closed", info={"actualOrderId": "replacement"})
        assert key == "replacement"
        return dict(row, id=key, status="closed", amount=.33, filled=.33, remaining=0., average=1900., cost=627., type="market", reduceOnly=True)
    ex.cancel_stoploss_order.reset_mock()
    ex.cancel_stoploss_order.side_effect = lambda key, pair: dict(status="canceled", id=key, filled=0., fee={}, info={})
    ex.fetch_order.side_effect = lookup
    bot.process()
    assert not trade.is_open
    assert not trade.open_sl_orders
    ex.cancel_stoploss_order.assert_called_once_with(old.order_id, ETH)


@pytest.mark.parametrize("case", ["list", "wallet", "confirmed", "empty"])
def test_stop_read_glitch(desk, monkeypatch, case):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    bot, ex = desk.bot, desk.bot.exchange
    row = dict(ex.fetch_stoploss_order(old.order_id, ETH), symbol=ETH, reduceOnly=True, remaining=trade.amount,
               info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))
    with monkeypatch.context() as mp:
        mp.setattr(ex, "fetch_order", Mock(side_effect=TemporaryError("止损查询超时")))
        mp.setattr(ex._api, "fetch_open_orders", Mock(side_effect=ccxt.RequestTimeout() if case == "list" else None,
                   return_value=[] if case == "empty" else [row]))
        if case == "wallet": mp.setattr(bot.strategy, "wallets", SimpleNamespace(update=Mock(side_effect=TemporaryError("持仓超时"))))
        bot.process()
    if case == "empty":
        assert not trade.is_open and trade.exit_reason == "uncovered"
        return
    assert trade.is_open and old.ft_is_open and not trade.nr_of_successful_exits
    bot.process()
    assert trade.open_sl_orders == [old]


@pytest.mark.parametrize("desk", ["disk"], indirect=True)
def test_pending_exit_with_dirty_trade(desk, monkeypatch):
    monkeypatch.setitem(globals(), "NUMBER", count(1))  # 两种合约可以各有编号 1。
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    bot, ex = desk.bot, desk.bot.exchange
    prior = hold((1600., .01), pair="ZEC/USDT:USDT")
    assert prior.orders[0].ft_pair == prior.pair and prior.orders[0].order_id == "1"
    ex.fetch_order = Mock(side_effect=TemporaryError("止损查询超时"))
    ex._api.fetch_open_orders = Mock(return_value=[])
    ex.create_order = Mock(side_effect=TemporaryError("退出未回"))
    bot.strategy.bot_loop_start(datetime.now(UTC))
    key = f"pending.exit.{trade.id}"
    prior.max_rate = 1700.  # 上一仓刚更新高点，下一仓核止损时会先写这笔账。
    bot.exit_positions([trade])
    ex.create_order.assert_called_once()
    Trade.session.remove()
    assert KeyValueStore.get_value(key)


@pytest.mark.parametrize("case", [
    "raised", "above", "above-listed", "raised-listed", "short-listed", "current-listed", "short-once",
    "cut", "due", "cut-lost", "cut-incomplete-lost", "due-lost", "raised-lost",
])
def test_unread_stop_exit(desk, case):
    # 只在策略打开实盘的交易所止损判法，订单和钱包仍用原生模拟盘。
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    bot.strategy.config = dict(bot.strategy.config, dry_run=False)
    assert bot.strategy.order_types["stoploss_on_exchange"] and ex._config["dry_run"]
    if case.startswith(("raised", "above", "short", "current")):
        desk.price["now"] = 1700.
        bot.process()
        assert trade.amount == .089 and trade.stop_loss == pytest.approx(1603.2)
        assert old.ft_is_open and old.stop_price == 1520. and old.safe_remaining >= trade.amount
        desk.price["now"] = 1590. if case.startswith("raised") or case == "current-listed" else 1610.
        if case.endswith(("-listed", "-once")):
            row = dict(ex.fetch_stoploss_order(old.order_id, ETH), symbol=ETH, reduceOnly=True,
                       remaining=.088 if case.startswith("short") else .177,
                       info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))
            if case == "current-listed":
                row.update(id="new", stopPrice=1603.2)  # 新单已生效，仍用标记价。
    elif case.startswith("due"):
        trade.enter_tag = "旧策略.分支"
        trade.select_filled_orders(trade.entry_side)[0].order_filled_date = datetime.now(UTC) - timedelta(hours=60)
        Trade.commit()
    else: desk.price["now"] = 1700.
    ex.fetch_order = Mock(side_effect=TemporaryError("单查超时"))
    if case == "short-once": ex._api.fetch_open_orders = Mock(side_effect=[[row], ccxt.RequestTimeout("复核超时")])
    elif case.endswith("-listed"): ex._api.fetch_open_orders = Mock(return_value=[row])
    else: ex._api.fetch_open_orders = Mock(side_effect=ccxt.RequestTimeout("列表超时"))
    ex.create_order = Mock(wraps=ex.create_order)
    if case.endswith("-lost"):
        ex.create_order.side_effect = TemporaryError("卖出回执超时")
        ex.fetch_orders = Mock(side_effect=TemporaryError("历史暂不可用"))
    bot.process()
    if case == "current-listed":
        assert trade.is_open and trade.select_order_by_order_id("new").stop_price == 1603.2
        ex.create_order.assert_not_called()
        return
    if case.startswith("above"):
        assert trade.is_open and old.ft_is_open and trade.amount == .089 and trade.stop_loss == pytest.approx(1603.2)
        ex.create_order.assert_not_called()
        return
    amount = .088 if case.startswith("cut") else .177 if case.startswith("due") else .089
    if case.endswith("-lost"):
        bot.process()
        calls = [c.kwargs["amount"] for c in ex.create_order.call_args_list]
        assert (calls, ex.fetch_orders.called, bool(KeyValueStore.get_value(f"pending.exit.{trade.id}"))) == ([amount], True, True)
        assert trade.is_open
        if case == "cut-incomplete-lost":
            stamp, client, *_ = KeyValueStore.get_value(f"pending.exit.{trade.id}").split(":")
            row = dict(id="lost", clientOrderId=client, timestamp=int(stamp), symbol=ETH, side="sell", type="market",
                       reduceOnly=True, amount=amount, status="open", filled=0., remaining=amount, price=1700.)
            ex.fetch_orders = Mock(return_value=[row])
            bot.process()
            ex.fetch_orders.return_value = [dict(row, status="expired", filled=None)]
            for _ in range(2): bot.process()
            assert trade.select_order_by_order_id("lost").ft_is_open and KeyValueStore.get_value(f"pending.exit.{trade.id}")
    else:
        assert trade.exit_reason == {"cut": "减", "due": "elapsed"}.get(case, "uncovered")
        assert trade.is_open == (case == "cut")
    ex.create_order.assert_called_once()
    sent = ex.create_order.call_args.kwargs
    assert sent["reduceOnly"] and sent["side"] == "sell"
    assert sent["amount"] == amount

@pytest.mark.parametrize("kind", ["known", "working", "legacy"])
def test_exit_ack_does_not_disappear(desk, monkeypatch, kind):
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    bot, ex = desk.bot, desk.bot.exchange
    fn = runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"]
    key, oid = f"pending.exit.{trade.id}", "waiting"
    start = int(datetime.now(UTC).timestamp()*1000)-15000
    KeyValueStore.store_value(key, f"{start}:mine")
    ex.fetch_orders = Mock(return_value=[])
    row = dict(id=oid, clientOrderId="mine", side="sell", status="open")
    gone = InvalidOrderException("查无此单")
    gone.__cause__ = ccxt.OrderNotFound("-2013")
    ex.fetch_order = Mock(side_effect=[row, gone] if kind == "known" else [gone, gone])
    ex._api.fetch_open_orders = Mock(side_effect=[[row], []] if kind == "working" else [[], []])
    if kind == "legacy": monkeypatch.setitem(ex._api.options, "recvWindow", 60000)
    for _ in range(2):
        with pytest.raises(TemporaryError): fn(bot, trade, key, trade.stop_loss)
    if kind == "legacy": ex.fetch_order.assert_not_called()
    else: assert KeyValueStore.get_value(key).split(":")[2] == oid


@pytest.mark.parametrize("error", [ccxt.DDoSProtection('binance 429 {"code":-1015}'), ccxt.DDoSProtection("HTTP 418"), ccxt.RateLimitExceeded("HTTP 429")])
def test_throttled_exit_keeps_stop(desk, monkeypatch, error):
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    bot.strategy.config = dict(bot.strategy.config, dry_run=False)
    desk.price["now"] = 1700.
    bot.process()
    assert (trade.amount, old.stop_price, trade.stop_loss) == (.089, 1520., pytest.approx(1603.2))
    desk.price["now"] = 1590.
    def rejected(**kw):
        ex._api.last_response_headers = {"Retry-After": "60"}
        raise TemporaryError("退出受限") from error
    ex.create_order = Mock(side_effect=rejected)
    with monkeypatch.context() as mp:
        mp.setattr(ex, "fetch_order", Mock(side_effect=TemporaryError("单查超时")))
        mp.setattr(ex._api, "fetch_open_orders", Mock(side_effect=ccxt.RequestTimeout("列表超时")))
        bot.process()
    key = f"pending.exit.{trade.id}"
    start, _, _, _, until, *_ = KeyValueStore.get_value(key).split(":")
    until = int(until)
    assert until >= int(start) + 60000
    desk.price["now"] = 1610.
    ex._api.fetch_open_orders = Mock(return_value=[])
    ex.cancel_stoploss_order = Mock(wraps=ex.cancel_stoploss_order)
    ex.create_stoploss = Mock(wraps=ex.create_stoploss)
    monkeypatch.setattr("time.time_ns", lambda: (until - 1) * 1000000)
    bot.process()
    assert old.ft_is_open and ex.fetch_stoploss_order(old.order_id, ETH)["status"] == "open"
    ex.cancel_stoploss_order.assert_not_called()
    ex.create_stoploss.assert_not_called()
    ex.create_order.assert_called_once()
    monkeypatch.setattr("time.time_ns", lambda: until * 1000000)
    bot.process()
    new, = trade.open_sl_orders
    assert (new.ft_amount, new.stop_price) == (.089, pytest.approx(1603.2))
    assert not old.ft_is_open and not KeyValueStore.get_value(key)
    ex.cancel_stoploss_order.assert_called_once()
    ex.create_stoploss.assert_called_once()
    ex.create_order.assert_called_once()


@pytest.mark.parametrize("case", ["confirmed", "legacy", "undated", "mismatch", "stale"])
def test_lost_cut_intervening_stop(desk, monkeypatch, case):
    # 减仓回执丢失后，交易所止损只成交 .010 就过期。原单核清前不重发，核清后只退余仓。
    test_unread_stop_exit(desk, "cut-lost")
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    stop, = trade.open_sl_orders
    key = f"pending.exit.{trade.id}"
    start, client, _, size, end, *_ = KeyValueStore.get_value(key).split(":")
    assert float(size) == trade.amount == .177
    child = dict(id="child", clientOrderId="sl", symbol=ETH, side="sell", type="market", reduceOnly=True,
                 status="expired", amount=.177, filled=.010, remaining=.167, price=1520., average=1520.,
                 cost=15.2, timestamp=int(start)+2, lastTradeTimestamp=int(start)+2, fee=None, info={})
    if case == "legacy": KeyValueStore.store_value(key, f"{start}:{client}::{size}:{end}:减")
    if case == "undated": child["lastTradeTimestamp"] = None
    def lookup(oid, pair, params=None, **kw):
        if oid == stop.order_id: return dict(status="closed", info=dict(actualOrderId="child"))
        if oid == "child": return dict(child)
        assert oid == client and params == {"origClientOrderId": client}
        raise InvalidOrderException("查无此单") from ccxt.OrderNotFound("-2013")
    ex.fetch_order = Mock(side_effect=lookup)
    ex.fetch_orders = Mock(return_value=[])
    ex._api.fetch_open_orders = Mock(return_value=[])
    ex.create_stoploss = Mock(side_effect=InvalidOrderException("止损被拒"))
    ex.create_order.side_effect = None
    bot.wallets.get_owned = lambda *_: .167
    for _ in range(2): bot.process()
    assert trade.is_open and trade.amount == .167 and stop.safe_filled == .010 and not stop.ft_is_open
    ex.create_order.assert_called_once()
    if case == "mismatch":  # 原生先调小钱包，已记止损解释不了全部差额。
        trade.amount = .166
        Trade.commit()
    if case in ("stale", "mismatch"): bot.wallets.get_owned = lambda *_: .166
    monkeypatch.setattr("time.time_ns", lambda: (int(end)+1001)*1000000)
    for _ in range(3): bot.process()
    calls = [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list]
    if case in ("stale", "mismatch"):
        assert calls == [(.088, True)] and trade.is_open and KeyValueStore.get_value(key)
        return
    assert ([c.args[0] for c in ex.fetch_order.call_args_list if c.args[0] == client], calls, trade.is_open) == (
        [client], [(.088, True), (.167, True)], False)
    assert trade.exit_reason == "uncovered" and not KeyValueStore.get_value(key)


@pytest.mark.parametrize("tag", ["减", "收"])
@pytest.mark.parametrize("remembered", [False, True])
@pytest.mark.parametrize("desk", ["disk"], indirect=True)
def test_recover_imported_partial_exit(desk, tag, remembered, monkeypatch):
    # 原生先导入减仓，恢复时只能补标签，不能按全仓校验委托量或重复扣仓。
    desk.turn(1600, (1590, 1600), enter=1)
    if tag == "收":
        desk.turn(1700)
        desk.turn(1755, (1750, 1755), 1750.1)
    trade, = Trade.get_open_trades()
    bot, ex = desk.bot, desk.bot.exchange
    key, n = f"pending.exit.{trade.id}", trade.nr_of_successful_exits
    desk.price["now"] = px = 1700. if tag == "减" else 2000.
    bot.strategy.config = dict(bot.strategy.config, dry_run=False)
    with monkeypatch.context() as mp:
        mp.setattr(ex, "fetch_order", Mock(side_effect=TemporaryError("单查超时")))
        mp.setattr(ex._api, "fetch_open_orders", Mock(side_effect=ccxt.RequestTimeout("列表超时")))
        mp.setattr(ex, "create_order", Mock(side_effect=TemporaryError("回执超时")))
        bot.process()
        ex.create_order.assert_called_once()
        amt = ex.create_order.call_args.kwargs["amount"]
    saved = KeyValueStore.get_value(key).split(":")
    now, client = int(saved[0]), saved[1]
    assert saved[5] == tag and 0 < amt < trade.amount
    if remembered:
        saved[2] = "lost"
        KeyValueStore.store_value(key, ":".join(saved))
    left = round(trade.amount - amt, 3)
    ex.fetch_orders = Mock(return_value=[dict(id="lost", clientOrderId=client, symbol=ETH, type="market", side="sell", reduceOnly=True,
        status="closed", timestamp=now, price=px, average=px, amount=amt, filled=amt, remaining=0., cost=px*amt, fee=None, info={})])
    bot.wallets.get_owned = lambda *_: left
    bot.handle_onexchange_order(trade)
    imported = trade.select_order_by_order_id("lost")
    assert trade.amount == left and not imported.ft_order_tag
    runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"](bot, trade, key, trade.stop_loss)
    Trade.session.remove()
    trade, = Trade.get_open_trades()
    assert not KeyValueStore.get_value(key) and trade.amount == left and trade.nr_of_successful_exits == n + 1
    assert trade.exit_reason == trade.select_order_by_order_id("lost").ft_order_tag == tag


@pytest.mark.parametrize("case", ["stale-wallet", "canceling", "expired", "open-expired"])
def test_exit_receipt_gap(desk, monkeypatch, case):
    # 止损单查和列表超时。减仓或上调退出线后卖出，回执丢失。
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    bot.strategy.config = dict(bot.strategy.config, dry_run=False)
    desk.price["now"] = 1700.
    cut = case in ("stale-wallet", "canceling")
    if not cut:
        bot.process()
        assert trade.amount == .089 and trade.stop_loss == pytest.approx(1603.2)
        desk.price["now"] = 1590.
    def active(pair, params=None):
        if params and params.get("stop"): raise ccxt.RequestTimeout("止损列表超时")
        return []
    ex.fetch_order = Mock(side_effect=TemporaryError("止损单查超时"))
    ex._api.fetch_open_orders = active
    ex.create_order = Mock(side_effect=TemporaryError("卖出回执超时"))
    ex.fetch_orders = Mock(return_value=[])
    bot.process()
    ex.create_order.assert_called_once()
    key = f"pending.exit.{trade.id}"
    start, client, _, _, end, *_ = KeyValueStore.get_value(key).split(":")
    monkeypatch.setattr("time.time_ns", lambda: (int(end) + 1001) * 1000000)
    amount = .088 if cut else .089
    row = dict(id="lost", clientOrderId=client, symbol=ETH, timestamp=int(start), side="sell", type="market",
               reduceOnly=True, amount=amount, status="expired", filled=0., remaining=amount, average=None, cost=0., fee=None, info={})
    single = Mock()
    def query(oid, pair, params=None, **kw):
        if oid not in (client, row["id"]): raise TemporaryError("止损单查超时")
        return single()
    ex.fetch_order = query
    if cut:
        # 先见成交，钱包尚未扣仓。下一轮历史、单查和在途都缺这条记录。
        ex.fetch_orders.return_value = [dict(row, status="closed", filled=amount, remaining=0., average=1700., cost=amount*1700.)]
        if case == "canceling": ex.fetch_orders.return_value = [dict(row, status="canceling")]
        missing = InvalidOrderException("单查无单")
        missing.__cause__ = ccxt.OrderNotFound("-2013")
        single.side_effect = missing
        bot.process()
        ex.fetch_orders.return_value = []
    else:
        single.side_effect = [dict(row, status="open"), row] if case == "open-expired" else [row]
    for _ in range(3): bot.process()
    calls = [c.kwargs["amount"] for c in ex.create_order.call_args_list]
    if cut:
        assert calls == [.088]
        assert KeyValueStore.get_value(key).split(":")[2] == row["id"]
    else:
        assert (calls, single.call_count) == ([.089, .089], 1 if case == "expired" else 2)


@pytest.mark.parametrize("case", ["partial", "closed", "wrong-client", "wrong-id", "wrong-symbol", "wrong-side", "wrong-kind", "not-reduce", "fill-unknown", "price-unknown"])
def test_single_receipt_booking(desk, case):
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    fn = runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"]
    key = f"pending.exit.{trade.id}"
    start = int(datetime.now(UTC).timestamp()*1000)-15000
    known = "lost" if case == "wrong-id" else ""
    KeyValueStore.store_value(key, f"{start}:mine:{known}:.177:{start + 10000}:减")
    ex.fetch_orders = Mock(return_value=[])
    row = dict(id="lost", clientOrderId="mine", symbol=ETH, timestamp=start, side="sell", type="market",
               reduceOnly=True, status="expired", amount=.088, filled=0., remaining=.088, average=None, cost=0., fee=None, info={})
    if case in ("partial", "closed"):
        filled = .088 if case == "closed" else .05
        row.update(status="closed" if case == "closed" else "expired", filled=filled, average=1700., remaining=.088-filled, cost=filled*1700.)
        ex.fetch_order = Mock(return_value=row)
        bot.strategy.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: .177-filled)
        for _ in range(2): fn(bot, trade, key, trade.stop_loss)
        assert trade.amount == pytest.approx(.177-filled)
        assert trade.nr_of_successful_exits == 1 and trade.select_order_by_order_id("lost").ft_order_tag == "减"
        assert not KeyValueStore.get_value(key)
        return
    row.update({"wrong-client": dict(clientOrderId="other"), "wrong-id": dict(id="other"), "wrong-symbol":dict(symbol="BTC/USDT:USDT"),
                "wrong-side":dict(side="buy"), "wrong-kind":dict(type="limit"), "not-reduce":dict(reduceOnly=False),
                "fill-unknown":dict(filled=None), "price-unknown":dict(filled=.088, remaining=0.)}[case])
    ex.fetch_order = Mock(return_value=row)
    with pytest.raises(TemporaryError): fn(bot, trade, key, trade.stop_loss)
    assert KeyValueStore.get_value(key)
    assert trade.amount == .177 and trade.nr_of_successful_exits == 0


@pytest.mark.parametrize("desk", ["disk"], indirect=True)
@pytest.mark.parametrize("wallet", [.089, .090, .177])
def test_interrupted_cut_receipt(desk, monkeypatch, wallet):
    # 原生先提交终态订单，更新持仓前中断。重启后须按成交账和钱包认回一次。
    test_unread_stop_exit(desk, "cut-lost")
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    key = f"pending.exit.{trade.id}"
    start, client, *_ = KeyValueStore.get_value(key).split(":")
    ex.fetch_orders = Mock(return_value=[dict(id="lost", clientOrderId=client, symbol=ETH, timestamp=int(start),
        side="sell", type="market", reduceOnly=True, status="closed", amount=.088, filled=.088, remaining=0.,
        lastTradeTimestamp=int(start)+1, average=1700., cost=149.6, fee=None, info={})])
    bot.wallets.get_owned = lambda *_: .089
    fn = runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"]
    with monkeypatch.context() as mp:
        mp.setattr(bot, "handle_order_fee", Mock(side_effect=RuntimeError("模拟中断")))
        with pytest.raises(RuntimeError, match="模拟中断"): fn(bot, trade, key, trade.stop_loss)
    Trade.session.remove()
    trade, = Trade.get_open_trades()
    assert trade.amount == .177 and trade.select_order_by_order_id("lost").safe_filled == .088
    if wallet != .089:
        bot.wallets.get_owned = lambda *_: wallet
        with pytest.raises(TemporaryError): fn(bot, trade, key, trade.stop_loss)
        assert KeyValueStore.get_value(key) and trade.amount == .177
    bot.wallets.get_owned = lambda *_: .089
    for _ in range(2): fn(bot, trade, key, trade.stop_loss)
    Trade.session.remove()
    trade, = Trade.get_open_trades()
    assert (trade.amount, trade.nr_of_successful_exits, trade.select_order_by_order_id("lost").ft_order_tag) == (.089, 1, "减")
    assert trade.stake_amount == pytest.approx(.089*1600.) and not KeyValueStore.get_value(key)
    ex.create_order.assert_called_once()


@pytest.mark.parametrize("desk", ["disk"], indirect=True)
def test_interrupted_full_receipt(desk, monkeypatch):
    # 余仓全部成交，委托已提交而整仓未更新。钱包归零才认回，保护和通知各一次。
    test_unread_stop_exit(desk, "raised-lost")
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    key = f"pending.exit.{trade.id}"
    start, client, *_ = KeyValueStore.get_value(key).split(":")
    ex.fetch_orders = Mock(return_value=[dict(id="lost", clientOrderId=client, symbol=ETH, timestamp=int(start),
        side="sell", type="market", reduceOnly=True, status="closed", amount=.089, filled=.089, remaining=0.,
        lastTradeTimestamp=int(start)+1, average=1600., cost=.089*1600., fee=None, info={})])
    bot.wallets.get_owned = lambda *_: 0.
    fn = runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"]
    with monkeypatch.context() as mp:
        mp.setattr(bot, "handle_order_fee", Mock(side_effect=RuntimeError("模拟中断")))
        with pytest.raises(RuntimeError, match="模拟中断"): fn(bot, trade, key, trade.stop_loss)
    Trade.session.remove()
    trade, = Trade.get_open_trades()
    assert trade.amount == trade.select_order_by_order_id("lost").safe_filled == .089
    bot.handle_protections = Mock(wraps=bot.handle_protections)
    bot._notify_exit = Mock(wraps=bot._notify_exit)
    bot.wallets.get_owned = lambda *_: .001
    with pytest.raises(TemporaryError): fn(bot, trade, key, trade.stop_loss)
    assert trade.is_open and KeyValueStore.get_value(key)
    bot.wallets.get_owned = lambda *_: 0.
    for _ in range(2): fn(bot, trade, key, trade.stop_loss)
    assert not trade.is_open and not KeyValueStore.get_value(key)
    bot.handle_protections.assert_called_once_with(ETH, "long")
    bot._notify_exit.assert_called_once()
    ex.create_order.assert_called_once()


@pytest.mark.parametrize("desk", ["disk"], indirect=True)
def test_missing_stop_survives_timeouts(desk):
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    ex.cancel_stoploss_order(old.order_id, ETH)
    assert old.ft_is_open and ex.fetch_stoploss_order(old.order_id, ETH)["status"] == "canceled"
    ex.fetch_order = Mock(side_effect=TemporaryError("单查超时"))
    ex._api.fetch_open_orders = Mock(return_value=[])
    def rejected(**kw):
        raise InvalidOrderException("退出被拒") from ccxt.InvalidOrder("-2022")
    ex.create_order = Mock(wraps=ex.create_order, side_effect=rejected)
    bot.process()
    assert trade.is_open and old.ft_is_open
    ex.create_order.assert_called_once()
    Trade.session.remove()
    ex._api.fetch_open_orders.side_effect = ccxt.RequestTimeout("列表超时")
    ex.create_order.side_effect = None
    bot.process()
    assert not Trade.get_open_trades() and ex.create_order.call_count == 2
    assert all(c.kwargs["reduceOnly"] for c in ex.create_order.call_args_list)


@pytest.mark.parametrize("case", ["corrected", "wrong-fill", "wrong-size", "stale-wallet"])
def test_single_receipt_after_wallet_correction(desk, monkeypatch, case):
    # 原生先按钱包扣掉小额成交并撤止损，减仓回执随后才从单查返回。
    test_unread_stop_exit(desk, "cut-lost")
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    key = f"pending.exit.{trade.id}"
    saved = KeyValueStore.get_value(key).split(":")
    start, client, _, size, end, *_ = saved
    assert trade.amount == float(size) == .177
    ex.fetch_orders = Mock(return_value=[])
    ex._api.fetch_open_orders = Mock(return_value=[])
    del ex.fetch_order
    bot.strategy.bot_loop_start(datetime.now(UTC))
    bot.wallets.get_owned = lambda *_: .176
    bot.handle_onexchange_order(trade)
    assert trade.amount == .176 and not trade.open_sl_orders and not trade.nr_of_successful_exits
    if case == "wrong-size":
        saved[3] = ".178"
        KeyValueStore.store_value(key, ":".join(saved))
    if case == "stale-wallet": bot.wallets.get_owned = lambda *_: .175
    filled = .002 if case == "wrong-fill" else .001
    row = dict(id="lost", clientOrderId=client, symbol=ETH, timestamp=int(start), side="sell", type="market",
               reduceOnly=True, status="expired", amount=.088, filled=filled, remaining=.088-filled, average=1700.,
               lastTradeTimestamp=int(start)+1, cost=filled*1700., fee=None, info={})
    ex.fetch_order = Mock(return_value=row)
    ex.create_stoploss = Mock(side_effect=InvalidOrderException("补挂被拒"))
    ex.create_order.side_effect = None
    monkeypatch.setattr("time.time_ns", lambda: (int(end)+1001)*1000000)
    for _ in range(3): bot.process()
    assert ex.create_stoploss.called
    calls = [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list]
    if case != "corrected":
        assert trade.is_open and calls == [(.088, True)] and KeyValueStore.get_value(key)
        assert not trade.select_order_by_order_id("lost")
        return
    assert calls == [(.088, True), (.176, True)] and not trade.is_open and not KeyValueStore.get_value(key)
    ex.fetch_order.assert_called_once_with(client, ETH, {"origClientOrderId": client}, count=0)
    assert [(o.safe_filled, o.ft_order_tag) for o in trade.select_filled_orders("sell")] == [(.001, "减"), (.176, "uncovered")]


@pytest.mark.parametrize("source", ["single", "history", "native", "late", "mismatch", "query1", "query2", "settle", "poll"])
@pytest.mark.parametrize("status,prior,refreshed", [("expired", 0., False), ("closed", 0., True), ("closed", -2., True), ("expired", -2., True)])
def test_delayed_cut_funding(desk, monkeypatch, status, prior, refreshed, source):
    # 先成交，后交收，再找回回执。过期部分成交没有最后成交时间，明细里才有。
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    trade.open_date = trade.orders[0].order_filled_date = NOW - 5*HOUR
    trade.orders[0].funding_fee = 0.
    Trade.commit()
    now = int(NOW.timestamp()*1000)
    key = f"pending.exit.{trade.id}"
    KeyValueStore.store_value(key, f"{now}:mine::.177:{now + 10000}:减:0")
    amount = .05 if status == "expired" else .088
    row = ex._api.parse_order(dict(orderId=731, clientOrderId="mine", symbol="ETHUSDT", type="MARKET", origType="MARKET",
        side="SELL", status=status.upper() if status == "expired" else "FILLED", reduceOnly=True, origQty=".088",
        executedQty=str(amount), avgPrice="1700", price="0", cumQuote=str(amount*1700), time=now, updateTime=now+2000), ex.markets[ETH])
    assert row["lastTradeTimestamp"] == (None if status == "expired" else now+2000)
    ex.fetch_orders, ex.fetch_order = Mock(return_value=[]), Mock(return_value=row)
    ex.get_trades_for_order = Mock(return_value=[dict(order="731", amount=amount, symbol=ETH, timestamp=now+2000, cost=1700.*amount,
        fee=dict(cost=1700.*amount*.0005, rate=.0005, currency="USDT"))])
    bot.wallets.get_owned = lambda *_: .177 - amount
    bot.wallets.update = lambda *_: None
    ex.get_liquidation_price = Mock(return_value=0.)
    monkeypatch.setitem(ex._config, "dry_run", False)
    def history(symbol, since, limit):
        return [dict(timestamp=t, amount=n) for t, n in [(now-3600000, prior), (now+3600000, -.5)] if n and t >= since]
    ex._api.fetch_funding_history = Mock(side_effect=history)
    ex.get_funding_fees = desk.native_funding.__get__(ex)
    if refreshed: bot.update_funding_fees()
    if source.startswith("query") or source == "settle":
        read, calls = ex._get_funding_fees_from_exchange, 0
        def delayed_read(*args, **kw):
            nonlocal calls
            calls += 1
            if source == f"query{calls}": raise TemporaryError("账单暂缺")
            amount = read(*args, **kw)
            return amount + .5 if source == "settle" and calls == 1 else amount
        monkeypatch.setattr(ex, "_get_funding_fees_from_exchange", delayed_read)
    if source in ("history", "native"): ex.fetch_orders.return_value = [row]
    if source == "native": bot.handle_onexchange_order(trade)
    if source == "poll":
        ex.fetch_orders.return_value = [dict(row, status="open", filled=0., cost=0., remaining=.088, lastTradeTimestamp=None)]
        with pytest.raises(TemporaryError):
            runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"](bot, trade, key, trade.stop_loss)
        assert trade.select_order_by_order_id("731").ft_is_open
        bot.manage_open_orders()
        ex.fetch_orders.return_value = [row]
    delayed = source in ("late", "mismatch") and status == "expired"
    if delayed:
        saved = ex.get_trades_for_order.return_value
        ex.get_trades_for_order.return_value = [] if source == "late" else [dict(saved[0], order="other")]
    runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"](bot, trade, key, trade.stop_loss)
    order = trade.select_order_by_order_id("731")
    assert trade.amount == pytest.approx(.177-amount) and order.ft_order_tag == "减"
    if source.startswith("query") or source == "settle":
        runpy.run_path("user_data/strategies/BouncePair.py")["_retry_receipt"](bot, trade)
    if delayed:
        assert order.order_filled_utc is None
        bot.update_funding_fees()
        assert trade.funding_fees == prior-.5
        ex.get_trades_for_order.return_value = saved
        ex.get_trades_for_order.reset_mock()
        runpy.run_path("user_data/strategies/BouncePair.py")["_retry_receipt"](bot, trade)
    for _ in range(2): bot.update_funding_fees()
    assert (order.order_filled_utc, order.funding_fee, trade.funding_fee_running, trade.funding_fees) == (NOW+timedelta(seconds=2), prior, -.5, prior-.5)
    if (source.startswith("query") or source == "settle") and status == "expired":
        assert ex.get_trades_for_order.call_count == 2
    else: ex.get_trades_for_order.assert_called_once()


def test_triggered_child_timeout_tracks_exit(desk, monkeypatch):
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    stop, = trade.open_sl_orders
    sl = ex.fetch_stoploss_order(stop.order_id, ETH)
    active, create = [], ex.create_stoploss
    def replace(**kw):
        order = create(**kw)
        active.append(dict(order, symbol=ETH, reduceOnly=True, remaining=order["amount"],
                           info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET")))
        return order
    ex.create_stoploss = Mock(side_effect=replace)
    def lookup(oid, *a, **kw):
        if oid == stop.order_id: return dict(sl, status="closed", info=dict(actualOrderId="child"))
        if active and oid == active[0]["id"]: raise TemporaryError("新止损单查超时")
        assert oid == "child"
        raise TemporaryError("子单超时")
    ex.fetch_order = Mock(side_effect=lookup)
    monkeypatch.setattr(ex.fetch_orders.__func__, "native", Mock(return_value=[]))
    ex._api.fetch_open_orders = Mock(return_value=active)
    ex.create_order = Mock(side_effect=TemporaryError("退出未回"))
    bot.strategy.config = dict(bot.strategy.config, dry_run=False)
    for _ in range(3): bot.process()
    assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(.177, True)]
    assert KeyValueStore.get_value(f"pending.exit.{trade.id}").split(":")[1]
    ex.create_stoploss.assert_called_once()
    assert trade.select_order_by_order_id(active[0]["id"]).safe_remaining == trade.amount


@pytest.mark.parametrize("case", ["missing", "lost", "kept", "rejected"])
def test_pending_cut_still_checks_protection(desk, case):
    test_unread_stop_exit(desk, "cut-lost")
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    key = f"pending.exit.{trade.id}"
    pending = KeyValueStore.get_value(key)
    active, create = [], ex.create_stoploss
    ex._api.fetch_open_orders = Mock(return_value=active)
    def replace(**kw):
        if case == "rejected": raise InvalidOrderException("补挂被拒")
        order = create(**kw)
        active.append(dict(order, symbol=ETH, reduceOnly=True, remaining=order["amount"],
                           info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET")))
        if case == "lost": raise TemporaryError("补挂回报丢了")
        return order
    if case == "kept": active.append(dict(old.to_ccxt_object(), symbol=ETH, status="open", side="sell", stopPrice=old.stop_price,
        reduceOnly=True, remaining=trade.amount, info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET")))
    ex.create_stoploss = Mock(side_effect=replace)
    desk.price["now"] = 1510. if case == "rejected" else 1610.
    for _ in range(3): bot.process()
    assert ex._api.fetch_open_orders.called and KeyValueStore.get_value(key) == pending
    ex.create_order.assert_called_once()
    if case == "rejected": assert ex.create_stoploss.called
    else:
        assert ex.create_stoploss.call_count == (0 if case == "kept" else 1)
        assert trade.select_order_by_order_id(active[0]["id"]).safe_remaining == trade.amount


def test_lone_child_cannot_revert_to_parent(desk):
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    sl = ex.fetch_stoploss_order(old.order_id, ETH)
    bot.strategy.config = dict(bot.strategy.config, dry_run=False)
    bot.wallets.update = lambda *_: None
    bot.wallets.get_owned = lambda *_: .172
    active = dict(sl, id="child", type="market", status="open", reduceOnly=True,
                  filled=.005, remaining=.172, average=1515., cost=.005*1515.)
    ex.fetch_order = Mock(side_effect=[dict(sl, status="closed", info=dict(actualOrderId="child")), dict(active)])
    ex._api.fetch_open_orders = Mock(return_value=[])
    ex.fetch_orders = Mock(return_value=[dict(active, status="expired")])
    bot.process()
    assert old.safe_filled == .005
    def lookup(oid, *a, **kw):
        if oid == old.order_id: return dict(sl)
        if oid == "child": return dict(active, status="expired")
        raise TemporaryError("新单待核")
    ex.fetch_order = Mock(side_effect=lookup)
    bot.process()
    assert (old.status, old.safe_filled, old.ft_is_open) == ("expired", .005, False)
    assert trade.amount == pytest.approx(.172) and bot.strategy._covered is None
    assert ex.fetch_order.call_args_list[0].args[0] == "child"


@pytest.mark.parametrize("status", ["closed", "expired"])
def test_startup_closed_known_child(desk, monkeypatch, status):
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    sl = ex.fetch_stoploss_order(old.order_id, ETH)
    old.ft_order_tag = "child:actual"
    trade.orders.append(Order.parse_from_ccxt_object(dict(sl, id="replacement", status="canceled"), ETH, "stoploss"))
    Trade.commit()
    def lookup(oid, *a, **kw):
        if oid != "actual": raise InvalidOrderException("-2013")
        return dict(sl, id=oid, status=status, type="market", reduceOnly=True, filled=.177, remaining=0.,
                    price=1520., average=1520., cost=269.04, lastTradeTimestamp=int(datetime.now(UTC).timestamp()*1000))
    ex.fetch_order = Mock(side_effect=lookup)
    bot.handle_protections = Mock(wraps=bot.handle_protections)
    bot._notify_exit = Mock(wraps=bot._notify_exit)
    with monkeypatch.context() as startup:
        startup.setattr(bot, "config", dict(bot.config, dry_run=False))
        bot.startup_update_open_orders()
    assert not trade.is_open and trade.exit_reason == "stoploss_on_exchange"
    frame, _ = bot.strategy.dp.get_analyzed_dataframe(ETH, "1h")
    frame.loc[1, ["enter_long", "enter_tag"]] = [1, "ETHBreak"]
    bot.process()
    assert not Trade.get_open_trades() and bot.strategy.is_pair_locked(ETH, side="long")
    bot.handle_protections.assert_called_once_with(ETH, trade.trade_direction)
    bot._notify_exit.assert_called_once_with(trade, "stoploss", True)


@pytest.mark.parametrize("kind", ["fill", "funding"])
def test_receipt_retry_deadline(desk, monkeypatch, kind):
    import time
    from freqtrade.exceptions import DDosProtection
    desk.turn(1600, (1590, 1600), enter=1)
    trade, = Trade.get_open_trades()
    ex = desk.bot.exchange
    api = ex._api
    stamp = int(trade.date_last_filled_utc.timestamp() * 1000) + 1000
    row = dict(id="7", filled=.01, timestamp=stamp)
    ex.get_trades_for_order = Mock(return_value=[dict(order="7", amount=.01, timestamp=stamp)])
    monkeypatch.setitem(ex._config, "dry_run", False)
    api.fetch_funding_history = Mock(return_value=[])
    api.last_response_headers = {"Retry-After": "60"}
    query = ex.get_trades_for_order if kind == "fill" else api.fetch_funding_history
    query.side_effect = DDosProtection("429")
    fee = runpy.run_path("user_data/strategies/BouncePair.py")["_receipt_fee"]
    clock = time.monotonic()
    for sec in (0, 1, 59):
        monkeypatch.setattr(time, "monotonic", lambda: clock+sec)
        fee(ex, trade, Mock(funding_fee=None), row.copy())
    assert (ex.get_trades_for_order.call_count, api.fetch_funding_history.call_count) == (1, int(kind == "funding"))
    query.side_effect = None
    monkeypatch.setattr(time, "monotonic", lambda: clock+60)
    fee(ex, trade, Mock(funding_fee=None), row.copy())
    assert (ex.get_trades_for_order.call_count, api.fetch_funding_history.call_count) == (2, 3+int(kind == "funding"))


def test_pending_cut_keeps_old_stop(desk):
    bot, ex = desk.bot, desk.bot.exchange
    fetch = ex.fetch_order
    test_unread_stop_exit(desk, "cut-lost")
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    trade.adjust_stop_loss(1700., -.05)
    ex.fetch_order = fetch
    ex.cancel_stoploss_order = Mock(wraps=ex.cancel_stoploss_order)
    for _ in range(3): bot.process()
    assert trade.stop_loss == pytest.approx(1615.)
    assert old.ft_is_open and ex.fetch_stoploss_order(old.order_id, ETH)["status"] == "open"
    assert trade.get_custom_data("deferred_floor") == pytest.approx(1615.)
    ex.cancel_stoploss_order.assert_not_called()
    ex.create_order.assert_called_once()


def test_pending_cut_before_first_loop(desk):
    bot, ex, trade = desk.bot, desk.bot.exchange, hold((1600., .177))
    row = dict(id="cut", timestamp=int(datetime.now(UTC).timestamp()*1000), symbol=ETH, side="sell", type="market",
               amount=.088, price=1700., filled=.02, remaining=.068, reduceOnly=True, status="open")
    cut = Order.parse_from_ccxt_object(row, ETH, "sell")
    cut.ft_order_tag = trade.exit_reason = "减"
    trade.orders.append(cut)
    Trade.commit()
    ex.cancel_order = Mock(side_effect=InvalidOrderException("-2011"))
    ex.fetch_order = Mock(side_effect=[row, InvalidOrderException("-2013")])
    bot._notify_exit_cancel = Mock(wraps=bot._notify_exit_cancel)
    bot.cancel_all_open_orders()
    Trade.session.expire_all()
    assert cut.ft_is_open and cut.safe_filled == .02 and cut.safe_amount == .088
    bot._notify_exit_cancel.assert_not_called()


@pytest.mark.parametrize("sold,case", [(0., ""), (.02, ""), (0., "missing"), (0., "known"), (.02, "lost"), (.02, "late"), (0., "absent"), (0., "expired"), (.088, "stale"), (0., "timeout"), (.02, "empty"), (.02, "regress"), (.02, "null")])
def test_pending_cut_crosses_floor(desk, sold, case):
    bot, ex = desk.bot, desk.bot.exchange
    fetch = ex.fetch_order
    if case in ("stale", "timeout", "empty"): test_unread_stop_exit(desk, "cut-lost")
    else: test_pending_cut_keeps_old_stop(desk)
    trade, = Trade.get_open_trades()
    key = f"pending.exit.{trade.id}"
    stamp, client, *_ = KeyValueStore.get_value(key).split(":")
    row = dict(id="cut", clientOrderId=client, timestamp=int(stamp), symbol=ETH, side="sell", type="market",
               reduceOnly=True, amount=.088, status="open", filled=0., remaining=.088, price=1700., fee={}, info={})
    ex.fetch_orders = Mock(return_value=[row])
    ex.fetch_order = lambda oid, *a, **kw: dict(row) if oid == "cut" else fetch(oid, *a, **kw)
    if case == "stale":
        # 单查仍报 open，历史和实仓已确认减仓。先按终态收紧止损，不能被本地更新时间挡住。
        ex._api.fetch_open_orders, ex.create_order.side_effect = Mock(return_value=[]), None
        bot.process()
        ex.fetch_orders.return_value = [dict(row, status="closed", filled=sold, remaining=0., average=1700.,
                                            cost=sold*1700., lastTradeTimestamp=int(stamp)+200)]
        bot.wallets.get_owned = lambda *_: .089
        for _ in range(2): bot.process()
        assert (trade.amount, trade.stop_loss, KeyValueStore.get_value(key)) == (.089, 1603.2, None)
        assert [(o.safe_remaining, o.stop_price) for o in trade.open_sl_orders] == [(.089, 1603.2)]
        desk.price["now"] = 1590.
        bot.process()
        assert not trade.is_open
        ex.create_order.assert_called_once()
        return
    if case in ("missing", "known", "absent", "expired"):
        if case == "known": bot.process()
        if case == "expired":
            second = dict(trade.open_sl_orders[0].to_ccxt_object(), id="second", side="sell", stopPrice=1615., status="open")
            trade.orders.append(Order.parse_from_ccxt_object(second, ETH, "stoploss"))
            Trade.commit()
        def query(oid, *a, **kw):
            if oid == "cut": return dict(row)
            if case == "expired" and oid == second["id"]: return dict(second, status="closed", info=dict(actualOrderId="child-" + oid))
            if oid.startswith("child-"): return dict(second, id=oid, status="expired", type="market", reduceOnly=True, filled=0.)
            if case in ("absent", "expired"): raise InvalidOrderException("-2013")
            raise TemporaryError("旧止损查询超时")
        ex.fetch_order, ex._api.fetch_open_orders = query, Mock(return_value=[])
        ex.create_stoploss = Mock(wraps=ex.create_stoploss)
        if case == "absent": ex.create_stoploss.side_effect = TemporaryError("补挂未回")
        bot.process()
        assert ex._api.fetch_open_orders.called and ex.create_stoploss.call_count == 1
        if case == "absent": assert KeyValueStore.get_int_value("pending.stop." + ETH) == trade.id
        else: assert any(o.safe_remaining == trade.amount and o.stop_price >= 1615 for o in trade.open_sl_orders)
        ex.create_order.assert_called_once()
        if case != "expired": return
        assert not trade.get_custom_data("deferred_floor", 0)
        second = dict(trade.open_sl_orders[-1].to_ccxt_object(), side="sell", stopPrice=1615.)
        ex.create_stoploss.side_effect = InvalidOrderException("已穿线")
    if case in ("late", "lost"):
        row.update(filled=sold, remaining=.088-sold, average=1700., cost=sold*1700.)
        bot.wallets.get_owned = lambda *_: .157
        cancel, lose = ex.cancel_order, Mock(side_effect=InvalidOrderException("撤单无回执"))
        ex.cancel_order = lambda oid, *a, **kw: lose() if oid == "cut" else cancel(oid, *a, **kw)
        ex.cancel_order_with_result = Mock(wraps=ex.cancel_order_with_result)
        def lookup(oid, *a, **kw):
            if oid != "cut": return fetch(oid, *a, **kw)
            if lose.called:
                if case == "late":
                    ex._exit_rate_cache.clear()
                    ex.fetch_l2_order_book = Mock(return_value=dict(bids=[], asks=[]))
                raise InvalidOrderException("撤后单查无回执")
            return dict(row)
        ex.fetch_order = lookup
    else:
        ex.cancel_order_with_result = Mock(return_value=dict(row, status="canceled", filled=sold, remaining=.088-sold, average=1600., cost=sold*1600.))
    ex.create_order.side_effect = None
    if case != "expired": bot.process()
    cut = trade.select_order_by_order_id("cut")
    assert cut.ft_is_open and KeyValueStore.get_value(key)
    ex.cancel_order_with_result.assert_not_called()
    if case == "late":
        row["timestamp"] -= 3600000
        bot.exit_positions = Mock(wraps=bot.exit_positions)
        bot._notify_exit_cancel = Mock(wraps=bot._notify_exit_cancel)
        bot.process()
        assert cut.ft_is_open and cut.safe_filled == sold and KeyValueStore.get_value(key)
        ex.cancel_order_with_result.assert_called_once()
        bot.exit_positions.assert_called_once()
        bot._notify_exit_cancel.assert_not_called()
        return
    desk.price["now"] = 1600.
    if case in ("timeout", "empty", "regress", "null"):
        # 本轮单查确认减仓在途。历史超时或未收录，旧保护已失效，仍要当轮撤小单并退余仓。
        def read(oid, *a, **kw):
            if oid == "cut": return dict(row)
            raise InvalidOrderException("-2013")
        ex.fetch_order, ex._api.fetch_open_orders = read, Mock(return_value=[])
        ex.create_stoploss = Mock(side_effect=InvalidOrderException("已穿线"))
        ex.fetch_orders = Mock(side_effect=TemporaryError("历史超时")) if case == "timeout" else Mock(return_value=[])
        if case in ("regress", "null"):
            assert trade.get_custom_data("deferred_floor") == pytest.approx(1615.)
            row.update(filled=sold, remaining=.088-sold, average=1700., cost=sold*1700.)
            bot.wallets.get_owned = lambda *_: .157
            ex.fetch_orders.return_value = [dict(row, status="expired", filled=0. if case == "regress" else None,
                                                 remaining=.088, average=None, cost=0.)]
        desk.price["now"] = 1510.
        bot.process()
        assert not trade.is_open
        ex.create_stoploss.assert_called_once()
    if case == "lost":
        bot.process()
        assert cut.ft_is_open and cut.safe_filled == sold and KeyValueStore.get_value(key)
        ex.create_order.assert_called_once()
        ex.fetch_orders.return_value = [dict(row, status="expired")]
    for _ in range(3): bot.process()
    ex.cancel_order_with_result.assert_called_once()
    assert not trade.is_open and not KeyValueStore.get_value(key)
    assert [(c.kwargs["amount"],c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(.088,True), (round(.177-sold,3),True)]


def test_polled_expiry_tracks_uncovered(desk):
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    stop, = trade.open_sl_orders
    sl = ex.fetch_stoploss_order(stop.order_id, ETH)
    child = dict(sl, id="child", type="market", side="sell", status="expired", reduceOnly=True,
                 filled=.005, remaining=.172, cost=8., average=1600., lastTradeTimestamp=int(datetime.now(UTC).timestamp()*1000))
    ex.fetch_order = Mock(side_effect=[dict(sl, status="closed", info=dict(actualOrderId="child")), child])
    ex._api.fetch_open_orders = Mock(return_value=[])
    ex.create_order = Mock(side_effect=TemporaryError("卖出未回"))
    bot.strategy.config = dict(bot.strategy.config, dry_run=False)
    bot.wallets.get_owned = lambda *_: .172
    desk.price["now"] = 1700.
    bot.process()
    assert not stop.ft_is_open and trade.amount == .172
    assert [(c.kwargs["amount"], c.kwargs["reduceOnly"]) for c in ex.create_order.call_args_list] == [(.172, True)]
    assert KeyValueStore.get_value(f"pending.exit.{trade.id}").split(":")[5] == "uncovered"


@pytest.mark.parametrize("stale", [False, True])
def test_missing_child_after_exit(desk, stale):
    # 已平仓补手续费查不到子单或成交量倒退，不得挡住原生处理别的持仓。
    old = hold((1600., .177))
    old.orders[0].order_id = "prior"
    row = dict(id="retired", type="stoploss", status="closed", side="sell", symbol=ETH, amount=.177,
               filled=.177, remaining=0., price=1520., average=1520., info=dict(actualOrderId="missing"))
    old.orders.append(Order.parse_from_ccxt_object(row, ETH, "stoploss"))
    if stale: old.orders[-1].ft_order_tag = "child:missing"
    old.close(1520.)
    Trade.commit()
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    live, = Trade.get_open_trades()
    native, missing = ex.fetch_order, Mock(side_effect=InvalidOrderException("-2013"))
    if stale: missing = Mock(return_value=dict(row, id="missing", filled=.100, remaining=.077))
    def lookup(order_id, pair, params=None):
        if order_id == "missing": return missing()
        return row if order_id == "retired" else native(order_id, pair, params)
    ex.fetch_order = lookup
    bot.config = dict(bot.config, dry_run=False)
    bot.exit_positions = Mock(wraps=bot.exit_positions)
    for _ in range(2): bot.process()
    assert missing.call_count == bot.exit_positions.call_count == 2 and old.fee_close_currency is None
    assert all(c.args[0] == [live] for c in bot.exit_positions.call_args_list)
    assert not old.is_open and old.orders[-1].safe_filled == .177


@pytest.mark.parametrize("known", [True, False])
def test_missing_child_at_startup(desk, monkeypatch, known):
    from freqtrade.exceptions import RetryableOrderError
    desk.turn(1600, (1590, 1600), enter=1)
    desk.turn(1700)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    stop, = trade.open_sl_orders
    sl = ex.fetch_stoploss_order(stop.order_id, ETH)
    stop.order_date = datetime.now(UTC) - timedelta(days=7)
    if known: stop.ft_order_tag = "child:child"
    Trade.commit()
    def lookup(oid, *a, **kw):
        if oid == "child": raise RetryableOrderError("-2013") from ccxt.OrderNotFound("-2013")
        return dict(sl, status="closed", info=dict(actualOrderId="child"))
    with monkeypatch.context() as startup:
        startup.setattr(bot, "config", dict(bot.config, dry_run=False))
        startup.setattr(ex, "fetch_order", Mock(side_effect=lookup))
        bot.startup_update_open_orders()
    Trade.session.expire_all()
    assert stop.ft_is_open and stop.ft_order_tag == "child:child"
    ex.fetch_order = Mock(return_value=dict(sl, id="child", type="market", status="open", reduceOnly=True))
    desk.turn(1755, (1750, 1755), 1750.1)
    assert trade.amount == .089 and trade.nr_of_successful_entries == 1


@pytest.mark.parametrize("case", ["stale", "replacement", "rounded"])
def test_stop_list_cannot_reopen_parent(desk, case):
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    stop, = trade.open_sl_orders
    sl = ex.fetch_stoploss_order(stop.order_id, ETH)
    trade.enter_tag = "旧策略.分支"
    bot.strategy.config = dict(bot.strategy.config, dry_run=False)
    bot.wallets.update = lambda *_: None
    bot.wallets.get_owned = lambda *_: .177
    active = dict(sl, id="child", type="market", status="open", reduceOnly=True, filled=.005, remaining=.172, average=1515., cost=.005*1515.)
    ex.fetch_order = Mock(side_effect=[dict(sl, status="closed", info=dict(actualOrderId="child")), active])
    ex.fetch_orders = Mock(return_value=[])
    ex.create_order = Mock(side_effect=TemporaryError("退出未回"))
    bot.process()
    assert stop.safe_filled == .005 and stop.order_type == "stoploss"
    ex.fetch_order = Mock(side_effect=TemporaryError("子单未回"))
    stale = dict(sl, symbol=ETH, reduceOnly=True, remaining=.177, info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))
    ex._api.fetch_open_orders = Mock(return_value=[stale])
    if case == "replacement": ex._api.fetch_open_orders.return_value.append(dict(stale, id="new"))
    if case == "rounded":
        ex.markets[ETH]["precision"]["amount"] = .01
        assert not runpy.run_path("user_data/strategies/BouncePair.py")["_rounded_stop"](bot, trade, trade.stop_loss)
    else: bot.process()
    assert stop.ft_is_open and stop.safe_filled == .005 and stop.order_type == "stoploss"
    if case == "stale":
        ex.create_order.assert_called_once()
        assert ex.create_order.call_args.kwargs["reduceOnly"]
    if case == "replacement":
        assert trade.select_order_by_order_id("new").ft_is_open
        ex.create_order.assert_not_called()


@pytest.mark.parametrize("path", ["history", "poll", "cut-last", "late-stop-last", "late-cut-last"])
def test_cut_and_stop_close_order(desk, monkeypatch, path):
    # 减仓和止损合计平光，按最后一笔实成量、价格和原因通知，不能取最后收到的回报。
    test_unread_stop_exit(desk, "cut-lost")
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    stop, = trade.open_sl_orders
    start, client, *_ = KeyValueStore.get_value(f"pending.exit.{trade.id}").split(":")
    start = max(int(start), int(trade.open_date_utc.timestamp()*1000))  # 模拟盘开仓时钟快 61 秒。
    common = dict(symbol=ETH, type="market", side="sell", reduceOnly=True, info={}, fee=None)
    cut = dict(common, id="cut", clientOrderId=client, timestamp=start, status="closed", amount=.088, filled=.088,
               remaining=0., average=1700., cost=149.6, lastTradeTimestamp=start+(800 if path.endswith("cut-last") else 200))
    child = dict(common, id="child", clientOrderId="other", timestamp=start+500, status="expired", amount=.177,
                 filled=.089, remaining=.088, average=1515., cost=.089*1515., lastTradeTimestamp=start+501)
    if path.startswith("late-"):
        child["lastTradeTimestamp"] = None
        ex.get_trades_for_order = Mock(return_value=[])
    ex._api.fetch_open_orders = Mock(return_value=[])
    del ex.fetch_orders
    monkeypatch.setattr(ex.fetch_orders.__func__, "native", lambda *_: [child, cut])
    bot.wallets.update = lambda *_: None
    bot.wallets.get_owned = lambda *_: 0.
    bot._notify_exit = Mock(wraps=bot._notify_exit)
    bot.handle_protections = Mock(wraps=bot.handle_protections)
    if path == "poll":
        ex.fetch_order = Mock(side_effect=[dict(status="closed", info=dict(actualOrderId="child")), dict(child)])
    else:
        stop.ft_order_tag = "child:child"
        Trade.commit()
    bot.process()
    Trade.session.refresh(trade)
    if path.startswith("late-"):
        assert not trade.is_open and not stop.order_filled_utc
        ex.get_trades_for_order = Mock(return_value=[dict(order="child", amount=.089, timestamp=start+501, cost=child["cost"])])
        for _ in range(2): bot.strategy.ft_bot_start.__func__.__globals__["_closed_times"](ex)
        Trade.session.refresh(trade)
        ex.get_trades_for_order.assert_called_once()
        assert stop.order_filled_utc == datetime.fromtimestamp((start+501)/1000, UTC)
    assert not trade.is_open and trade.close_profit_abs == pytest.approx(1.121473)
    bot.handle_protections.assert_called_once_with(ETH, "long")
    bot._notify_exit.assert_called_once()
    if path.endswith("cut-last"):
        assert (trade.amount, trade.close_rate, trade.exit_reason) == (.088, 1700., "减")
        assert bot._notify_exit.call_args.args[1] == "market"
    else:
        assert (trade.amount, trade.close_rate, trade.exit_reason) == (.089, 1515., "stoploss_on_exchange")
        if path != "late-stop-last": bot._notify_exit.assert_called_once_with(trade, "stoploss", True)
    assert trade.close_date_utc == datetime.fromtimestamp(max(cut["lastTradeTimestamp"], start+501)/1000, UTC)
    if path == "poll":
        # 原生补费优先查普通卖单。实付费晚到也只能重算整仓。
        bot.config = dict(bot.config, dry_run=False)
        ex.fetch_order = Mock(side_effect=[cut, dict(cut, fee=dict(cost=.0748, rate=.0005, currency="USDT"))])
        for net in (1.121473, 1.0361425):
            bot.update_trades_without_assigned_fees()
            Trade.session.refresh(trade)
            assert trade.close_profit_abs == trade.realized_profit == pytest.approx(net)
            assert (trade.amount, trade.close_rate, trade.exit_reason) == (.089, 1515., "stoploss_on_exchange")


@pytest.mark.parametrize("rejected", [True, False])
def test_partial_child_missing_wallet(desk, monkeypatch, rejected):
    # 合约模式用原生钱包读实仓，原生不会在发单前自动缩量。只替换交易所响应。
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    old, = trade.open_sl_orders
    sl = ex.fetch_stoploss_order(old.order_id, ETH)
    trade.fee_open_currency = "USDT"
    Trade.commit()
    bot.strategy.config = dict(bot.strategy.config, dry_run=False)
    monkeypatch.setattr(bot.wallets, "_config", dict(bot.wallets._config, dry_run=False))
    monkeypatch.setitem(ex._config, "dry_run", False)
    ex._api.fetch_balance = Mock(return_value={"USDT": dict(free=924.8, used=275.2, total=1200.)})
    ex._api.fetch_positions = Mock(return_value=[dict(symbol=ETH, side="long", contracts=.172, initialMargin=275.2, leverage=1.)])
    ex._api.fetch_open_orders = Mock(return_value=[])
    ex.fetch_orders = Mock(return_value=[])
    active = dict(sl, id="child", type="market", status="open", reduceOnly=True, filled=.005,
                  remaining=.172, average=1515., cost=.005*1515.)
    ex.fetch_order = Mock(side_effect=[dict(sl, status="closed", info=dict(actualOrderId="child")), active])
    def sale(q):
        if float(q["quantity"]) > .172 or rejected: raise ccxt.InvalidOrder("-2022")
        raise ccxt.RequestTimeout("退出回执未回")
    post = ex._api.fapiPrivatePostOrder = Mock(side_effect=sale)
    bot.process()
    assert old.safe_filled == .005 and bot.wallets.get_owned(ETH, "ETH") == .172
    post.assert_not_called()
    ex.fetch_order = Mock(side_effect=TemporaryError("子单单查超时"))
    for _ in range(3): bot.process()
    assert [(c.args[0]["quantity"], c.args[0]["reduceOnly"]) for c in post.call_args_list] == [("0.172", True)] * (3 if rejected else 1)
    assert bool(KeyValueStore.get_value(f"pending.exit.{trade.id}")) == (not rejected)


@pytest.mark.parametrize("desk", ["disk"], indirect=True)
def test_add_interrupted_before_stop_receipt(desk, monkeypatch):
    # 子单先扣量后补时间。加仓订单已提交、持仓未汇总，旧数量不能当成钱包下修。
    bot, ex, now = desk.bot, desk.bot.exchange, int(NOW.timestamp()*1000)
    trade = hold((1600., .177), (1700., -.088), (1520., -.02))
    stop = trade.orders[-1]
    stop.ft_order_side, stop.order_type, stop.ft_order_tag = "stoploss", "stoploss", "child:sale"
    stop.order_date, stop.order_filled_date, stop.funding_fee = NOW-HOUR, None, 0.
    trade.fee_open_currency = trade.fee_close_currency = "USDT"
    row = dict(id="extra", symbol=ETH, side="buy", type="limit", status="open", amount=.243,
               filled=0., remaining=.243, price=1755., timestamp=now, info={})
    trade.orders.append(Order.parse_from_ccxt_object(row, ETH, "buy"))
    Trade.commit()
    row.update(status="closed", filled=.243, remaining=0., average=1755., cost=.243*1755., lastTradeTimestamp=now+1000)
    with monkeypatch.context() as mp:
        mp.setattr(bot, "handle_order_fee", Mock(side_effect=RuntimeError("中断")))
        with pytest.raises(RuntimeError, match="中断"): bot.update_trade_state(trade, "extra", row)
    Trade.session.remove()
    trade, = Trade.get_open_trades()
    assert trade.amount == .069 and trade.select_order_by_order_id("extra").safe_filled == .243
    ex.get_trades_for_order = Mock(return_value=[dict(order="sale", amount=.02, timestamp=now-1000)])
    bot.wallets.get_owned = lambda *_: .312
    bot.dataprovider.get_analyzed_dataframe = make().dp.get_analyzed_dataframe
    desk.price["now"] = 1800.
    for turn in range(3):
        bot.strategy.bot_loop_start(NOW)
        bot.exit_positions([trade])
        Trade.commit()
        assert trade.amount == .312
        assert [o.safe_remaining for o in trade.open_sl_orders] == [.312]


@pytest.mark.parametrize("case", ["wallet", "long", "short", "early", "same", "late", "overlap", "prior", "covered", "old", "old-add",
                                  "cut", "cut-paid", "first-add", "old-refresh", "old-gap", "old-roll", "recent-gap",
                                  "recent-more", "old-part", "old-part-short", "old-part-now", "cut-paid-late",
                                  "later-only", "two-hours", "long-gap", "offset-net", "seven-hours"])
def test_retry_stop_receipt(desk, monkeypatch, case):
    # 子单已扣量，先缺成交时间。后来读到明细不能撤销钱包的下修，也不能漏收或重收已记的交收。
    NOW = datetime.now(UTC).replace(microsecond=0)-timedelta(seconds=5)
    bot, ex, now = desk.bot, desk.bot.exchange, int(NOW.timestamp()*1000)
    add = case in ("early", "same", "late", "overlap", "prior", "old-add", "first-add")
    cut, partial = case.startswith("cut"), case.startswith("old-part")
    roll, recent = case == "old-roll", case.startswith("recent")
    if case == "first-add": trade = hold((1565.51, .014))
    else: trade = hold((1600., .177), (1700., -.088)) if add or recent or case.startswith("old") else hold((1600., .177))
    trade.is_short = case == "short"
    trade.orders[0].ft_order_side = trade.entry_side
    trade.orders[0].order_filled_date = trade.open_date = NOW-7*HOUR
    for order in trade.orders: order.funding_fee = 0.
    trade.fee_open_currency = "USDT"
    if case in ("long", "short"): trade.fee_close = .0002
    else: trade.fee_close_currency = "USDT"
    sold, held = (.05, .282) if add else (.02, .069 if recent or case.startswith("old") else .157)
    if cut: sold, held = .005, .084
    if case == "first-add": sold, held = .005, .319
    row = dict(id="stop", symbol=ETH, side=trade.exit_side, type="stoploss", status="open", reduceOnly=True,
               amount=trade.amount, timestamp=now, filled=0., remaining=trade.amount, price=1520., average=1520., cost=0., fee=None, info={})
    stop = Order.parse_from_ccxt_object(row, ETH, "stoploss")
    stop.ft_order_tag = "child:sale"
    trade.orders.append(stop)
    if add:
        if case != "first-add": trade.orders[1].order_filled_date = NOW-5*HOUR
        size, price = (.31, 1755.) if case == "first-add" else (.243, 1800.)
        extra = dict(row, id="extra", side="buy", type="limit", price=price, timestamp=now-1500, amount=size, remaining=size)
        trade.orders.append(Order.parse_from_ccxt_object(extra, ETH, "buy"))
        when = {"same": 2000, "late": 3000, "first-add": -1000}.get(case, 1000)
        extra.update(status="closed", filled=size, remaining=0., cost=size*price, average=price, lastTradeTimestamp=now+when)
    events = [(now-3600000, -2.), (now+4000, -.25)] if add or case == "covered" else []
    if case == "prior":
        trade.orders[1].funding_fee = -.25
        events = [(now-6*3600000, -.25), (now-3600000, -2.)]
    if case.startswith("old"):
        # 早期减仓的交收已不在交易所可回读范围，补时间不能冲销它。
        trade.orders[0].order_filled_date = trade.open_date = NOW-timedelta(days=110)
        trade.orders[1].order_filled_date = NOW-timedelta(days=88)
        trade.orders[1].funding_fee = -1.25
        events = [(now-100*86400000, -1.25), (now-3600000, -2.), (now+(500 if add else 4000), -.25)]
        if case == "old-refresh":
            events.pop()
            for o in trade.orders[:2]:
                o.order_date = o.order_update_date = o.order_filled_utc
                o.order_type = "market"
    if roll or partial:
        trade.orders[1].order_filled_date = NOW-timedelta(days=89)
        age = 16 if case == "old-part-short" else 88*24+12
        events = [events[0], (now-age*3600000, -1.), (now-8*3600000, -1.)]
    if recent:
        trade.orders[0].order_filled_date = trade.open_date = NOW-timedelta(days=6)
        trade.orders[1].order_filled_date = NOW-timedelta(days=2)
        trade.orders[1].funding_fee = -1.25
        events = [(now-4*86400000, -1.25), (now-8*3600000, -2.)]
        if case == "recent-more": events[1:] = [(now-8*3600000-1000, -2.), (now-1000, -.25)]
    if case in ("early", "overlap"): events.extend([(now+1000, -.5), (now+2000, .125)])
    if case == "first-add": events = [(now-4*3600000, -.01), (now+4*3600000, -.25)]
    if cut:  # 实际先成交的减仓晚入账，原生只记子单尚未承担的那份交收。
        key = f"pending.exit.{trade.id}"
        KeyValueStore.store_value(key, f"{now-1500}:mine::.177:{now+1000}:减:0")
        ex.fetch_orders = Mock(return_value=[dict(row, id="cut", clientOrderId="mine", type="market", status="closed",
            amount=.088, remaining=0., filled=.088, cost=.088*1700., average=1700., price=1700.,
            timestamp=now-1500, lastTradeTimestamp=now-1000)])
        trade.orders[0].order_filled_date = trade.open_date = NOW-10*HOUR
        events = [(now-4*3600000-5000, -.125)]
        if case.startswith("cut-paid"): events = [(now-8*3600000-5000, -.125), (now-4*3600000-5000, -.25)]
    late = case in ("later-only", "two-hours", "long-gap", "offset-net", "seven-hours")
    if case == "later-only": events = [(now+4000, -.02)]
    elif late:
        # 原先只记了第一期，第二期在成交前才补到。持仓越久也不能多算或漏算。
        trade.orders[0].order_filled_date = trade.open_date = NOW-(12 if case == "two-hours" else 72)*HOUR
        last = now - (7 if case == "seven-hours" else 2)*3600000
        events = [(last-8*3600000, -.02), (last, .02 if case == "offset-net" else -.0025)]
    if events:
        paid = events[0][1] if late or cut or case == "first-add" else -2.
        trade.set_funding_fees(-2.5 if case == "overlap" else paid)
    Trade.commit()
    row.update(status="expired", id_stop="sale", filled=sold, remaining=row["amount"]-sold, cost=sold*1520.)
    ex.get_trades_for_order = Mock(return_value=[])
    bot.wallets.update = lambda *_: None
    bot.wallets.get_owned = lambda *_: held
    monkeypatch.setitem(ex._config, "dry_run", False)
    monkeypatch.setitem(bot.config, "dry_run", False)
    ex.get_liquidation_price = Mock(return_value=0.)
    bot.dataprovider.get_analyzed_dataframe = make().dp.get_analyzed_dataframe
    ex._api.fetch_funding_history = lambda symbol, since, limit: [dict(timestamp=t, amount=v) for t, v in events if t >= max(now-90*86400000, since)]
    ex.get_funding_fees = desk.native_funding.__get__(ex)
    if add:
        ex.fetch_order = Mock(side_effect=lambda oid, *a, **kw: dict(row, id="sale") if oid == "sale" else dict(extra))
        if case == "old-add":  # 子单先记，原生刷新交收后才导入加仓。
            bot.update_trade_state(trade, "stop", row, stoploss_order=True, send_msg=False)
            bot.update_funding_fees()
            Trade.commit()
        bot.startup_update_open_orders()
    else: bot.update_trade_state(trade, "stop", row, stoploss_order=True, send_msg=False)
    if cut: bot.strategy.ft_bot_start.__func__.__globals__["_recover_exit"](bot, trade, key, trade.stop_loss)
    if case == "cut-paid-late": events.append((now+3000, -.5))
    if partial:  # 原生刷新和补时间都只读回第二笔；反算的余额不能为残缺流水作证。
        saved = ex._api.fetch_funding_history
        window = 12 if case == "old-part-short" else 88*24
        ex._api.fetch_funding_history = lambda symbol, since, limit: saved(symbol, max(since, now-window*3600000), limit)
    if case != "recent-more": bot.update_funding_fees()
    Trade.commit()
    assert not stop.order_filled_utc and trade.amount == held
    if case == "wallet":
        held = .156
        bot.wallets._positions[ETH] = SimpleNamespace(position=held)
        monkeypatch.setattr(ex.fetch_orders.__func__, "native", lambda *_: [dict(row, id="sale")])
        bot.handle_onexchange_order(trade)
        assert trade.amount == held
    if case == "recent-gap":  # 本轮流水恰缺此前减仓承担的那一期。
        saved = ex._api.fetch_funding_history
        ex._api.fetch_funding_history = lambda symbol, since, limit: saved(symbol, max(since, now-2*86400000), limit)
    if case == "old-gap":
        saved = ex._api.fetch_funding_history
        ex._api.fetch_funding_history = Mock(return_value=[])
    if case == "old-refresh":  # 钱包下修时原生会重读早已结算的减仓，刷新其更新时间。
        held = .068
        bot.wallets._positions[ETH] = SimpleNamespace(position=held)
        old = dict(trade.orders[1].to_ccxt_object(), reduceOnly=True, fee={}, info={})
        monkeypatch.setattr(ex.fetch_orders.__func__, "native", lambda *_a, **_kw: [old])
    ex.get_trades_for_order.return_value = [dict(order="sale", amount=sold, symbol=ETH, timestamp=now+2000, cost=sold*1520.,
                                                fee=dict(cost=sold*1520.*.0005, rate=.0005, currency="USDT"))]
    if case in ("long", "short"):
        for _ in range(2): bot.strategy.ft_bot_start.__func__.__globals__["_retry_receipt"](bot, trade)
    else:
        price = 1800. if add else 1615. if roll or recent or partial or case in ("old-refresh", "old-gap") else 1520.
        guard = dict(id="new", symbol=ETH, type="stoploss", side="sell", status="open", amount=held, filled=0.,
                     remaining=held, stopPrice=price, price=price, timestamp=now+3000, info={})
        ex.create_stoploss = ex.fetch_order = Mock(return_value=guard)
        ex._api.fetch_open_orders = Mock(return_value=[guard])
        bot.strategy.config = dict(bot.strategy.config, dry_run=False)
        desk.price["now"] = 1850. if add else 1700.
        bot.strategy.bot_loop_start(NOW)
        bot.exit_positions([trade])
    Trade.commit()
    Trade.session.refresh(trade)
    if roll or recent or partial or late:
        if roll:  # 两天后，88.5 天前的交收刚滚出 90 天流水。
            monkeypatch.setitem(bot.strategy.ft_bot_start.__func__.__globals__, "datetime",
                                SimpleNamespace(now=lambda tz: datetime.now(tz)+timedelta(days=2), fromtimestamp=datetime.fromtimestamp))
            events.append((now+8*3600000, -.125))
            ex._api.fetch_funding_history = lambda symbol, since, limit: [dict(timestamp=t, amount=v) for t, v in events if t >= max(now-88*86400000, since)]
            bot.update_funding_fees()
            bot.strategy.bot_loop_start(NOW)
            bot.exit_positions([trade])
        elif partial:
            assert stop.funding_fee == -2. and not stop.order_filled_utc
            assert trade.open_sl_orders[0].safe_remaining == held
            if case != "old-part-now":  # 流水未恢复就平仓，也不能把反算的 +1 当作实收。
                ex._api.fetch_funding_history = saved
                bot.update_funding_fees()
            if case == "old-part-short":
                bot.strategy.bot_loop_start(NOW)
                bot.exit_positions([trade])
                assert stop.order_filled_utc == NOW+timedelta(seconds=2)
        elif case == "recent-gap": ex._api.fetch_funding_history = saved
        trade.open_sl_orders[0].ft_order_tag = "child:sold"
        bot.wallets.get_owned = lambda *_: 0.
        sale = dict(guard, id_stop="sold", status="closed", filled=held, remaining=0., cost=held*1519.,
                    average=1519., lastTradeTimestamp=now+(172800000 if roll else 5000), fee=None)
        bot.update_trade_state(trade, "new", sale, stoploss_order=True, send_msg=False)
        Trade.commit()
        if late:
            bill = sum(v for _, v in events)
            assert not trade.is_open and trade.funding_fees == pytest.approx(bill)
            assert stop.funding_fee == pytest.approx(0. if case == "later-only" else bill)
            assert stop.order_filled_utc == NOW+timedelta(seconds=2)
            sold_net = sold*1520. + held*1519.
            assert trade.close_profit_abs == pytest.approx(sold_net*.9995 - .177*1600.*1.0005 + bill)
            return
        assert not trade.is_open and trade.funding_fees == sum(v for _, v in events)
        assert stop.funding_fee == (-2.25 if case == "recent-more" else -2.)
        if not partial: assert stop.order_filled_utc == NOW+timedelta(seconds=2)
        net = -2.1730055 if case == "recent-more" else -2.0480055 if roll else -1.9230055
        assert trade.close_profit_abs == pytest.approx(net)
        return
    if case == "old-gap":  # 流水暂不完整，保留原账，余量照常补挂。恢复后再核。
        assert not stop.order_filled_utc and stop.funding_fee == -2. and trade.funding_fees == -3.5
        assert trade.open_sl_orders[0].safe_remaining == held
        ex._api.fetch_funding_history = saved
        bot.strategy.bot_loop_start(NOW)
        bot.exit_positions([trade])
    bot.update_funding_fees()
    assert trade.amount == held
    if case == "wallet":
        assert trade.open_sl_orders[0].safe_remaining == held and ask(bot.strategy, trade, 1700.) == ("减", 1.)
    if events:
        if case == "old-refresh":
            assert trade.realized_profit == pytest.approx(3.7736)
            assert trade.open_sl_orders[0].safe_remaining == held
        if cut: assert trade.realized_profit == pytest.approx(8.122 if case == "cut" else 7.872)
        assert stop.funding_fee == pytest.approx(-2.5 if case in ("early", "overlap") else paid)
        assert trade.funding_fees == sum(v for _, v in events)
    assert (trade.fee_close_currency, trade.fee_close) == ("USDT", .0005)
    assert stop.order_filled_utc == NOW+timedelta(seconds=2)

@pytest.mark.parametrize("cooling", [False, True, "history", "short"])
def test_stop_returns_before_exit_receipt(desk, monkeypatch, cooling):
    # 第 25 秒发出退出，回执未明。第 30 秒通了，有缺口就补挂，不重发平仓，不提前查受限接口。
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    bot.cancel_stoploss_on_exchange(trade)
    Trade.commit()
    start, sent, place = time.time_ns(), [], ex.create_stoploss
    monkeypatch.setattr("time.time_ns", lambda: start + elapsed * 10**9)
    ex._api.fetch_open_orders = Mock(return_value=[])
    def offline(**kw):
        sent.append(elapsed)
        if elapsed < 30: raise TemporaryError("无回音")
        return place(**kw)
    def lose(**kw): raise TemporaryError("无回音") from ccxt.RequestTimeout()
    ex.create_stoploss, ex.create_order = offline, Mock(side_effect=lose)
    for elapsed in range(0, 30, 5): bot.process()
    assert sent == [0, 5, 10, 15, 20] and not trade.open_sl_orders
    key = f"pending.exit.{trade.id}"
    pending = KeyValueStore.get_value(key)
    assert pending and ex.create_order.call_count == 1
    ex.fetch_orders = Mock(return_value=[])
    if cooling == "history":
        from freqtrade.exceptions import DDosProtection
        ex._api.last_response_headers = {"Retry-After": "120"}
        ex.fetch_orders.side_effect = DDosProtection("429")
        # 查回时受限，不能再查同一接口。下一拍发单已通，补挂仍要做。
        elapsed = 26
        before = time.monotonic()
        bot.process()
        assert ex.receipt_after >= before + 120
    elif cooling:
        ex.receipt_after = time.monotonic() + 60
        if cooling == "short":
            row = place(pair=ETH, amount=.07, stop_price=trade.stop_loss, side=trade.exit_side,
                        order_types=bot.strategy.order_types, leverage=trade.leverage)
            trade.orders.append(Order.parse_from_ccxt_object(row, ETH, "stoploss", .07, trade.stop_loss))
            ex._api.fetch_open_orders.return_value = [dict(row, symbol=ETH, reduceOnly=True, remaining=.07,
                info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))]
            Trade.commit()
    elapsed = 30
    bot.process()
    if cooling == "history": ex.fetch_orders.assert_called_once()
    elif cooling: ex.fetch_orders.assert_not_called()
    assert sent[-1] == 30 and len(sent) == 6
    assert [(o.safe_remaining, o.stop_price) for o in trade.open_sl_orders if o.safe_remaining >= trade.amount] == [(trade.amount, trade.stop_loss)]
    assert KeyValueStore.get_value(key) == pending
    ex.create_order.assert_called_once()

@pytest.mark.parametrize("status,header,protection,after", [
    ("429", None, "半仓", 10), ("429", "75", "半仓", 75), ("418", None, "半仓", 120),
    ("429", None, "穿线", 10), ("429", None, "缺单", 60), ("429", None, "足额", 60),
    ("429", None, "两张足额", 60), ("429", None, "部分成交", 10),
    ("429", "75", "穿线", 75), ("418", None, "穿线", 120), ("418", "300", "穿线", 300),
    ("418 banned until 1800000300000", "30", "穿线", 300)])
def test_exit_history_wait(desk, monkeypatch, status, header, protection, after):
    # 未决退出只核单不重发。明确期限一秒不提前，只有穿线补挂被拒时无期限的首次 429 让过两轮，连续拒绝加长间隔。
    from freqtrade.exceptions import DDosProtection
    desk.turn(1600, (1590, 1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    if protection != "足额": bot.cancel_stoploss_on_exchange(trade)
    Trade.commit()
    key = f"pending.exit.{trade.id}"
    stamp = int(time.time()*1000)
    KeyValueStore.store_value(key, f"{stamp}:client::{trade.amount}:{stamp+600000}:uncovered:0")
    recover = runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"]
    ex._api.last_response_headers = {"Retry-After": header} if header else {}
    def refuse(*a, **kw):
        raise DDosProtection("查单受限") from ccxt.DDoSProtection(status)
    ex.fetch_orders = Mock(side_effect=refuse)
    ex.create_order = Mock()
    clock = [0]
    monkeypatch.setattr(time, "time", lambda: 1800000000 + clock[0])
    monkeypatch.setattr(time, "monotonic", lambda: 1000 + clock[0])
    def lookup(sec, count):
        clock[0] = sec
        with pytest.raises(TemporaryError): recover(bot, trade, key, trade.stop_loss)
        assert ex.fetch_orders.call_count == count and KeyValueStore.get_value(key)
        ex.create_order.assert_not_called()
    def hit(**kw):
        raise InvalidOrderException("已到触发价") from ccxt.OrderImmediatelyFillable("-2021")
    listed = []
    if protection in ("半仓", "两张足额", "部分成交"):
        portions = {"半仓": [.07], "两张足额": [.07, round(trade.amount-.07, 3)], "部分成交": [trade.amount]}
        for qty in portions[protection]:
            row = ex.create_stoploss(pair=ETH, amount=qty, stop_price=trade.stop_loss, side=trade.exit_side,
                                     order_types=bot.strategy.order_types, leverage=trade.leverage)
            if protection == "部分成交":
                row.update(filled=.03, remaining=round(qty-.03, 3))
            trade.orders.append(Order.parse_from_ccxt_object(row, ETH, "stoploss", qty, trade.stop_loss))
            listed.append(dict(row, symbol=ETH, reduceOnly=True, remaining=row.get("remaining", qty),
                               info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET")))
        Trade.commit()
        assert 0 < trade.open_sl_orders[0].safe_remaining < trade.amount
        if protection == "两张足额": assert sum(o.safe_remaining for o in trade.open_sl_orders) == trade.amount
    ex.create_stoploss = hit
    ex._api.fetch_open_orders = Mock(return_value=listed)
    bot.strategy._stop_attempted.clear()
    def line():
        with pytest.raises(TemporaryError):
            bot.create_stoploss_order(trade, trade.stop_loss, uncertain=TemporaryError("待核"))
    lookup(0, 1)
    if protection != "缺单": line()
    lookup(after-.001, 1)
    lookup(after, 2)
    if after == 10:
        line()
        lookup(29.999, 2)
        # 再次明确拒绝或给出时限时要按新期限等，不复用前一次的例外。
        if protection == "半仓": ex._api.last_response_headers = {"Retry-After": "100"}
        if protection == "部分成交": status = "418"
        lookup(30, 3)
        line()
        end = {"穿线": 70, "半仓": 130, "部分成交": 150}[protection]
        lookup(end-.001, 3)
        lookup(end, 4)


@pytest.mark.parametrize("stage", ["history", "one", "open"])
@pytest.mark.parametrize("limit,header", [("429", "300"), ("418 banned until 1800000300000", "30")])
def test_exit_receipt_deadline_on_each_lookup(desk, monkeypatch, stage, limit, header):
    from freqtrade.exceptions import DDosProtection
    desk.turn(1600, (1590,1600), enter=1)
    bot, ex = desk.bot, desk.bot.exchange
    trade, = Trade.get_open_trades()
    key = f"pending.exit.{trade.id}"
    at = 1800000000
    clock = [0.]
    monkeypatch.setattr(time, "time", lambda: at + clock[0])
    monkeypatch.setattr(time, "time_ns", lambda: int((at + clock[0])*10**9))
    monkeypatch.setattr(time, "monotonic", lambda: 1000 + clock[0])
    stamp = (at-60)*1000
    pending = f"{stamp}:client::{trade.amount}:{stamp+1000}:uncovered:0"
    KeyValueStore.store_value(key, pending)
    recover = runpy.run_path("user_data/strategies/BouncePair.py")["_recover_exit"]
    def refused(*a, **kw):
        raise DDosProtection("查询受限") from ccxt.RateLimitExceeded(limit)
    def absent(*a, **kw):
        raise InvalidOrderException("查无") from ccxt.OrderNotFound("-2013")
    ex._api.last_response_headers = {"retry-after":header}
    assert type(bot.strategy._exit_read()[1]) is int  # 发单的退避时刻会存进交易库，重启用整数读
    ex.fetch_orders = Mock(side_effect=refused if stage=="history" else None, return_value=[])
    ex.fetch_order = Mock(side_effect=refused if stage=="one" else absent)
    ex._api.fetch_open_orders = Mock(side_effect=ccxt.RateLimitExceeded(limit))
    ex.create_order = Mock()
    for sec, queries in ((0,1),(60,1),(299.999,1),(300,2)):
        clock[0] = sec
        with pytest.raises(TemporaryError): recover(bot, trade, key, trade.stop_loss)
        assert ex.fetch_orders.call_count == queries
        assert ex.fetch_order.call_count == queries*(stage!="history")
        assert ex._api.fetch_open_orders.call_count == queries*(stage=="open")
        assert KeyValueStore.get_value(key) == pending
        ex.create_order.assert_not_called()


@pytest.mark.parametrize("code,wait", [(429, 300), (418, 3600)])
def test_live_candles_wait(desk, tmp_path, monkeypatch, code, wait):
    # 真正的异步整点刷新，只有 HTTP 回执是假的。已经收到拒绝的请求不能由下一币、下一轮或重启提前重试。
    from freqtrade.enums import CandleType
    ex = desk.bot.exchange
    client = ex._api_async
    calls, now = [], int(time.time())
    cls = type(client)
    response = cls.on_rest_response
    async def wire(client, url, method="GET", *args, **kwargs):
        calls.append((time.time(), url.split("?")[0].split("/")[-1]))
        client.on_rest_response(code, "", url, method, {"Retry-After": str(wait)}, "{}", {}, None)
        raise RuntimeError("假交易所")
    def start():
        monkeypatch.setattr(cls, "fetch", wire)
        monkeypatch.setattr(cls, "on_rest_response", response)
        api = SimpleNamespace(session=SimpleNamespace(send=lambda q: q), fapiPrivatePostOrder=lambda q: api.session.send(q))
        bot = make(RunMode.LIVE, user_data_dir=tmp_path)
        bot.dp._exchange = SimpleNamespace(_api=api)
        bot.wallets = None
        bot.ft_bot_start()
        bot._trial = lambda tag: True
        return bot, api
    def refresh(elapsed):
        monkeypatch.setattr(time, "time", lambda: now+elapsed)
        assert ex.refresh_latest_ohlcv([(ETH, frame, CandleType.FUTURES) for frame in ("1d", "1h")], cache=False) == {}
    bot, api = start()
    assert bot._permitted(tag="ETHBreak")
    refresh(0)
    refresh(5)
    assert not bot._permitted(tag="ETHBreak")
    assert api.fapiPrivatePostOrder({"reduceOnly": True}) == {"reduceOnly": True}
    bot, api = start()
    refresh(wait-1)
    assert not bot._permitted(tag="ETHBreak")
    monkeypatch.setattr(time, "time", lambda: now+wait)
    assert bot._permitted(tag="ETHBreak")
    assert api.fapiPrivatePostOrder({"reduceOnly": "true"}) == {"reduceOnly": "true"}
    refresh(wait)
    assert calls == [(now, "klines"), (now+wait, "klines")]


def test_cut_stop_during_market_wait_after_restart(desk, tmp_path, monkeypatch):
    # 持仓重启时还没有收线，已有的减仓成交照样决定余仓保护。
    from ccxt.pro import binance
    bot = desk.bot
    desk.turn(1600, (1590, 1600), enter=1)
    make(RunMode.LIVE, user_data_dir=tmp_path)._market_wait({}, "")
    for name in ("fetch", "on_rest_response"):
        monkeypatch.setattr(binance, name, getattr(binance, name))
    bot.strategy._market_start()
    bot.dataprovider.__dict__.pop("get_analyzed_dataframe")
    assert not bot.strategy._permitted(tag="ETHBreak")
    assert desk.turn(1701) == ("买卖", 1, pytest.approx(1603.2, abs=.02))
    assert not bot.strategy._permitted(tag="ETHBreak")
    desk.price["now"] = 1590.
    for _ in range(3): bot.process()
    assert not Trade.get_open_trades()
