"""以太坊分步加减仓。单步用生产配置里的价位和真的交易库，整条走原生回测和原生模拟盘。行情全是现造的，不联网。"""
import fcntl, json, runpy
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


def hold(*fills, tag="ETHBreak", asked=None):
    """按成交先后造一笔仓：(价格, 数量)，负数是减。隔一小时一单，最后一单 11 点 05 秒成交。原生自己算均价、本钱和剩下的数量。"""
    first, *_ = fills
    trade = Trade(pair=ETH, base_currency="ETH", stake_currency="USDT", exchange="binance", strategy="BouncePair", enter_tag=tag, is_short=False, is_open=True, amount=first[1],
                  stake_amount=first[0] * first[1], open_rate=first[0], open_rate_requested=asked or first[0], trading_mode="futures", leverage=1, fee_open=.0005, fee_close=.0005,
                  open_date=NOON - HOUR * len(fills), amount_precision=.001, price_precision=.01, precision_mode=4, precision_mode_price=4, contract_size=1)
    trade.adjust_stop_loss(first[0], -.05, initial=True)
    for i, fill in enumerate(fills): done(trade, *fill, NOON - HOUR * (len(fills) - i) + timedelta(seconds=5))
    Trade.session.add(trade)
    Trade.commit()
    return trade


def done(trade, price, amount, at):
    trade.orders.append(Order(ft_order_side="buy" if amount > 0 else "sell", ft_pair=ETH, ft_is_open=False, ft_amount=abs(amount), ft_price=price, order_id=f"{next(NUMBER)}",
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
    native, _ = course(tmp_path, "ETH", path, ["点燃"])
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
    price, sent, native = {"now": 1600., "jump": 1}, [], Exchange.create_order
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


def test_stop_transport_timeout(desk, monkeypatch):
    # 交易所收了止损单，回执丢了。查清前不能再发同一单，仍由原生走 uncovered 平仓。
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
    assert ex.create_stoploss.call_count == (1 if case == "list" else 2)


@pytest.mark.parametrize("case", ["expired", "rejected", "-2022", "-1021", "exitlimit", "open", "badstop", "guard", "guard-later", "stale", "recovered", "partialstop", "loststop", "throttle", "readlimit", "walletlimit", "rounded", "child", "inflight", "retry", "nonstep", "lostrounded", "lostchild", "lostchild-open", "lostchild-both", "lostchild-live"])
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
        ex.fetch_order = lambda order_id, *_: (ex._api.fetch_open_orders if order_id == "777" else ex.fetch_orders).return_value[0]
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
    if case == "inflight": trade.enter_tag = "D-01.490"
    post.side_effect = ccxt.OperationRejected("-4131") if case in ("rejected", "inflight") else ccxt.RequestTimeout("超时")
    if case == "-2022": post.side_effect = ccxt.InvalidOrder('binanceusdm {"code":-2022,"msg":"ReduceOnly Order is rejected."}')
    if case == "-1021": post.side_effect = ccxt.InvalidNonce('binanceusdm {"code": -1021, "msg": "Outside recvWindow."}')
    if case == "exitlimit": post.side_effect = ccxt.RateLimitExceeded("-1003")
    if case.startswith("lostchild"):
        def timeout(q):
            with Trade.session.no_autoflush: parents.append(Order.order_by_id("777", ETH) is not None)
            raise ccxt.RequestTimeout("退出回执超时")
        parents, post.side_effect = [], timeout
    turn()
    if case in ("-2022", "-1021"):
        ex.get_rates = Mock(return_value=(1700., 1700.))
        bot.process_open_trade_positions()  # 同一拍紧急退出被拒，不得再按计划减仓
    if case == "loststop":
        post.assert_not_called()
        assert trade.is_open and any(o.safe_remaining >= trade.amount for o in trade.open_sl_orders)
        return
    post.assert_called_once()
    if case in ("badstop", "partialstop"): return
    post.side_effect = None
    if case in ("-2022", "-1021", "exitlimit"):
        ex.fetch_orders = Mock(return_value=[])
        for _ in range(4 if case == "exitlimit" else 1):
            if trade.is_open: turn()
        if case == "exitlimit": assert post.call_count == 1 and KeyValueStore.get_value(f"pending.exit.{trade.id}")
        else: assert not trade.is_open and post.call_count == 2 and post.call_args.args[0]["reduceOnly"]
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
    if case == "recovered": ex.create_stoploss, ex.get_rate.return_value, desk.price["now"] = create, 1755., 1755.
    ex.fetch_orders = Mock(return_value=receipts, side_effect=TemporaryError("历史中断") if case == "rejected" else None)
    bot.strategy.wallets = SimpleNamespace(update=lambda: None, get_owned=lambda *_: .077 if filled else .177)
    if case in ("retry", "nonstep", "lostrounded"):
        if case == "nonstep": trade.enter_tag = "D-01.490"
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
    trade.enter_tag = "D-01.490"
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
            stamp, client = pending.split(":")
            lost = dict(active, id="lost", clientOrderId=client, timestamp=int(stamp), filled=0., amount=.172, remaining=.172)
            ex.fetch_orders = Mock(side_effect=TemporaryError("退出历史未回"))
            if poll == "history-timeout-reject": ex.create_stoploss = Mock(side_effect=InvalidOrderException("-2021"))
            if poll in ("history-timeout-empty", "history-timeout-canceling"):
                ex._api.fetch_open_orders.side_effect = ccxt.RequestTimeout("止损列表超时")
                ex.fetch_orders = Mock(return_value=[] if poll.endswith("empty") else [dict(lost, status="canceling")])
            bot.process()
            assert ex.fetch_orders.called and (ex.create_order.call_count, KeyValueStore.get_value(key)) == (1, pending)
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
            stamp, client = pending.split(":")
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
        # 两轮旧父单回执后撤单超时。列表只剩新止损，仍不能忘记尚未终结的子单。
        frame.loc[:, ["open", "close"]] = [1990., 2000.]
        create = ex.create_stoploss
        def replace(*args, **kw):
            new = create(*args, **kw)
            ex._api.fetch_open_orders.return_value = [dict(new, symbol=ETH, reduceOnly=True, remaining=new["amount"],
                info=dict(workingType="MARK_PRICE", algoStatus="NEW", orderType="STOP_MARKET"))]
            return new
        ex.create_stoploss = Mock(side_effect=replace)
        ex.fetch_order.side_effect = lambda key, *a, **kw: dict(sl) if key == stop.order_id else fetch(key, *a, **kw)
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
    ex.fetch_order.side_effect = [sl] if poll == "stale" else [triggered, DDosProtection("429")]
    bot.process()
    ex.create_order.assert_not_called()
    assert stop.ft_is_open and trade.is_open
    ex.fetch_order.side_effect = [triggered, dict(active, status="expired")]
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


@pytest.mark.parametrize("child", [False, True, "partial", "timeout", "offline", "reload", "stale", "wallet", "cold", "delay", "cancel", "interrupted", "outdated", "expired", "stillopen", "expired-rest", "expired-part", "both-open", "wallet-rest", "add-interrupted", "add-now", "limit", "wrapped-limit", "add-throttle", "add-overlap", "add-overlap-limit", "wallet-match", "wallet-fresh", "wallet-real"])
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
                stamp, client = KeyValueStore.get_value(key).split(":")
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
                    with pytest.raises(InvalidOrderException): ex.fetch_stoploss_order(old.order_id, ETH)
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
                    stamp, client = KeyValueStore.get_value(f"pending.exit.{trade.id}").split(":")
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
                                  "running_exit", "startup_overlap", "running_wallet", "running_gap", "running_equal"])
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
        ex.fetch_order = Mock(side_effect=[trigger, dict(row, id="sale")])
        ex.get_liquidation_price = Mock(return_value=0.)
        later = -.5 if case.startswith("running") else 0.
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
            ex.fetch_order = Mock(side_effect=[extra, trigger, dict(row, id="sale"), trigger, stale])
            if case.endswith("_equal"):
                extra.update(timestamp=now+500, lastTradeTimestamp=now+1000)
                first = [[], [fill]]
                ex.get_trades_for_order.side_effect = lambda oid, *a, **k: first.pop(0) if oid == "sale" else []
                ex.fetch_order.side_effect = [extra, trigger, dict(row, id="sale"), trigger, dict(row, id="sale")]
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
            trade.funding_fee_running = -2.
            bot.update_trade_state(trade, "stop", row, stoploss_order=True, send_msg=False)
        else: bot.startup_update_open_orders()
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
        if case == "running":
            assert trade.funding_fees == -2.5
            ex.get_trades_for_order.return_value = [fill]
            bot.handle_onexchange_order(trade)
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
    after = case == "resume"
    when = NOW + timedelta(seconds=3 if after else 1)
    if after:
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
    if case != "direct":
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
        ex.fetch_order = Mock(side_effect=[dict(status="closed", info=dict(actualOrderId="last")), dict(rows[-1])])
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
        elif case == "full": assert not trade.is_open and trade.close_profit_abs == pytest.approx(8.61075)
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
        trade.set_funding_fees(0.)  # 原生资金费读取报错也会回 0，不能据此抹掉已记的 -2。
        assert trade.funding_fees == -2.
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
