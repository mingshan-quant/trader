"""FT 原生 Worker 构造与循环。只在隔离进程内使用公共配置、临时库和内存交易所。"""
import json
import logging
import os
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import fields, replace
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


if __name__ == "__main__":
    if not (__debug__ and sys.flags.isolated and sys.dont_write_bytecode and len(sys.argv) == 1):
        raise RuntimeError("请用 python -I -B 单独运行")
    if any(key.startswith("FREQTRADE__") for key in os.environ):
        raise RuntimeError("禁止外部配置")

    phase = os.getenv("FT_SYNTHETIC_PHASE")
    if phase is None:
        with TemporaryDirectory(prefix="worker-probe-") as folder:
            for mode in ("sample", "halt", "resume"):
                subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve())],
                               env=dict(PATH="/usr/bin:/bin", HOME=folder, TMPDIR=folder,
                                        FT_SYNTHETIC_PHASE=mode), cwd=folder, check=True, timeout=60)
        sys.exit(0)

    root = Path.cwd()
    assert phase in {"sample", "halt", "resume"} and root.name.startswith("worker-probe-")
    assert root == Path.home().resolve() == Path(os.environ["TMPDIR"]).resolve()

    def offline(event, args):
        if event.startswith(("socket.", "subprocess.", "os.system", "os.exec", "os.spawn",
                             "os.fork", "os.posix_spawn")):
            raise PermissionError(event)

    sys.addaudithook(offline)
    logging.disable(logging.CRITICAL)
    project = Path(__file__).resolve().parents[2]
    sys.path.insert(0, str(project))

    import ccxt
    import freqtrade
    from freqtrade.configuration import Configuration
    from freqtrade.enums import RunMode, State, TradingMode
    from freqtrade.exchange.binance import Binance
    from freqtrade.persistence import Trade
    from freqtrade.strategy import IStrategy
    from ops.decision import EntryChecks, Intent
    from ops.risk.ft_exit import GuardExits, ReservedOrders, active_checks
    from ops.risk.ft_worker import GuardedWorker
    from ops.risk.guard import Guard
    from ops.risk.nav import Policy, Sample
    from ops.risk.orders import Checks, Exposure, Minimum, Readback

    assert freqtrade.__version__ == "2026.11" and ccxt.__version__ == "4.5.98"
    exchanges, requests, ticks = [], [], []

    class CandleUnavailable(Exception):
        pass

    class Memory(ccxt.binance):
        def request(self, *args, **kw):
            raise AssertionError("禁止联网")

        def create_order(self, symbol, type, side, amount, price, params):
            requests.append((symbol, type, side, amount, params.get("reduceOnly")))
            raise ccxt.InvalidOrder("合成拒绝")

    def ccxt_client(ex, config, sync, options):
        if sync:
            exchanges.append(ex)
        client = Memory()
        client.has.update(watchOHLCV=False, watchOrderBook=False)
        return client

    def markets(ex, *args, **kw):
        ex._markets = {
            key: dict(id=key.split("/")[0]+"USDT", symbol=key, base=key.split("/")[0],
                      quote="USDT", settle="USDT", active=True, type="swap", swap=True, future=False,
                      spot=False, linear=True, inverse=False, option=False, contract=True, contractSize=1,
                      precision={"amount": .1, "price": .01}, limits={})
            for key in pairs
        }

    def sample(bot):
        ticks.append((bot, now))
        if broken:
            raise ValueError
        equity = Sample(value, now, "snapshot", now, (), True) if value else None
        return equity, Readback((row,), now, "view", True, True, True)

    def load():
        cfg = Configuration(dict(config=[str(public)], user_data_dir=str(user)), RunMode.LIVE).get_config()
        cfg["db_url"] = "sqlite:///" + str(root / "test.sqlite")
        cfg["internals"].update(process_throttle_secs=0, heartbeat_interval=0)
        return cfg

    def build(g, **kw):
        w = GuardedWorker({}, load(), guard=g, sample=sample, normal_interval=5,
                          clock=lambda: now, **kw)
        b = w.freqtrade
        assert isinstance(b, GuardExits) and isinstance(b.exchange, ReservedOrders)
        assert b is b.rpc._rpc._freqtrade and b._risk_guard is g and b._risk_worker is w
        assert b.exchange is exchanges[-1] is b.wallets._exchange is b.dataprovider._exchange
        assert b.strategy.dp is b.dataprovider and b.strategy.wallets is b.wallets
        assert type(b.strategy).__name__ == "Production" and set(b.active_pair_whitelist) == set(pairs)
        assert b.strategy.confirm_trade_entry() is False and active_checks(b.strategy) is None
        assert not b.strategy.confirm_trade_exit(exit_reason="roi")
        assert b.strategy.confirm_trade_exit(exit_reason="stop_loss")
        assert b.strategy.confirm_trade_exit(exit_reason="emergency_exit")
        return w

    with ExitStack() as stack:
        user = root / "user_data"
        (user / "strategies").mkdir(parents=True, exist_ok=True)
        public = user / "config-production.public.json"
        source = project / "user_data"
        copyfile(source / public.name, public)
        copyfile(source / "strategies/Production.py", user / "strategies/Production.py")
        assert sha256(public.read_bytes()).hexdigest() == (
            "58180a8893f0bad17fe3a65fd85e10236e3e8f9dba7404051a9cc26e8719974a")
        assert sha256((user / "strategies/Production.py").read_bytes()).hexdigest() == (
            "1e6a57f75b13ee2abc68289601583f27fd53e24ce56e95da6b9285da4b8e79e9")
        raw = json.loads(public.read_bytes())
        assert set(raw["exchange"]) == {"name", "pair_whitelist", "pair_blacklist"}
        assert raw["initial_state"] == "stopped" and raw["dry_run"] is False
        pairs = raw["exchange"]["pair_whitelist"]
        pair = pairs[0]
        symbol = pair.split("/")[0] + "USDT"
        for name, method in {
            "_init_ccxt": ccxt_client, "reload_markets": markets, "_init_async_loop": lambda ex: None,
            "check_time_offset": lambda ex: None, "fill_leverage_tiers": lambda ex: None,
            "ft_additional_exchange_init": lambda ex: None, "get_funding_fees": lambda *a, **k: 0.,
            "get_rate": lambda *a, **k: 10., "fetch_positions": lambda *a, **k: [],
            "get_balances": lambda ex: {"USDT": dict(free=100., used=0., total=100.)},
        }.items():
            stack.enter_context(patch.object(Binance, name, method))

        stack.enter_context(patch.object(IStrategy, "confirm_trade_exit", lambda *a, **k: False))
        now, value, broken = 100, "100", False
        empty = row = Exposure(symbol, "long", "0", "0", "0", 0, True, True, True, True)

        peer_ok = True

        def checkpoint(store):
            return store.replicate(root / "peer") if peer_ok else None

        def reload_config():
            cfg = load()
            cfg["initial_state"] = "running"  # 仅测试内存副本
            return cfg

        def prepare(key, side, tag):
            def confirm(**kw):
                checks = active_checks(w.freqtrade.strategy)
                assert active_checks(other) is None
                assert checks is not None and checks.intent is intent
                assert set(checks.record) == {"custom_entry_price", "leverage", "floor", "custom_stake_amount"}
                denied.append(checks)
                return False

            callbacks = SimpleNamespace(custom_entry_price=lambda **kw: 10., leverage=lambda **kw: 1.,
                                        custom_stake_amount=lambda **kw: 20., confirm_trade_entry=confirm)
            rule = Minimum(symbol, "limit", ".1", ".1", "100", "10", ".1", "", "10", now, "rule")
            flags = Checks(**{f.name: True for f in fields(Checks)})
            intent = Intent("ms" + "0"*32, key, side, rule, flags)
            return EntryChecks(intent, callbacks)

        def cycle(old):
            def no_candles(*args):
                assert ticks[-1] == (b, now)
                if exercise:
                    assert b.execute_entry(pair, 20., price=10.) is False
                    assert active_checks(b.strategy) is None
                raise CandleUnavailable

            with patch.object(b.dataprovider, "refresh", no_candles):
                try:
                    w._worker(old)
                except CandleUnavailable:
                    assert w.entry_thread is None and not b._allow_increase()
                else:
                    raise AssertionError("未运行原生循环")

        if phase == "sample":
            from ops.reconcile.ft_local import Checked, ft_positions
            from ops.reconcile.source import Current
            from ops.reconcile.sampling import make_sample

            calls, faults = [], []

            def request(client, path, api, method, params, config):
                assert method == "GET" and client is b.exchange._api
                calls.append(path)
                if path == "accountConfig":
                    return dict(dualSidePosition=False, multiAssetsMargin=False)
                if path == "account":
                    return dict(totalWalletBalance="100", totalUnrealizedProfit="-21", totalMarginBalance="79")
                if path == "income":
                    assert params == dict(startTime=g.nav.at*1000, endTime=now*1000, limit=3)
                    if now == 101:
                        raise ccxt.RateLimitExceeded()
                    return [] if now == 102 else {"code": -1}
                if path == "positionRisk":
                    if now == 102:
                        assert g.store.halted and g.nav.value == "79/100"  # 不等待本次仓单网络请求
                    broken_row = [dict(symbol="LOSTUSDT", positionAmt="bad", entryPrice="bad")] if now == 104 else []
                    if now in (105, 106):
                        broken_row = [dict(symbol="LOSTUSDC", positionAmt="1", entryPrice="10", positionSide="BOTH",
                                           isolatedMargin="10", notional="10", unRealizedProfit="0",
                                           initialMargin="10", maintMargin="1", markPrice="10")]
                    return broken_row + [dict(symbol=symbol, positionAmt="2", entryPrice="10", positionSide="BOTH",
                                 isolatedMargin="20", notional="20", unRealizedProfit="0",
                                 initialMargin="20", maintMargin="1", markPrice="10")]
                if path == "openOrders" and now == 107:
                    return {"hasMore": True}
                if path == "openOrders" and now in (108, 109):
                    raise ccxt.RateLimitExceeded()
                if path == "openAlgoOrders" and now == 102:
                    raise ccxt.RequestTimeout()
                assert path in ("openOrders", "openAlgoOrders", "allOrders")
                return []

            def position_evidence(bot, batch):
                assert batch.positions[0]["contracts"] == 2
                if now in (102, 107):
                    assert batch.conditional is None and (batch.ordinary is None) == (now == 107)
                    assert not batch.evidence(targets=frozenset({symbol}), reference="batch", coherent=True).coherent
                elif now >= 104:
                    assert batch.invalid == ({"LOSTUSDT"} if now == 104 else {"LOSTUSDC"})
                    assert not batch.evidence(targets=frozenset({symbol}), reference="batch", coherent=True).coherent
                return dict(now=now, max_age=5, stopping=False, reference="position",
                            checked={symbol: Checked(None, False, True, True, False)},
                            explicit=frozenset({symbol}) if now in (102, 104, 106, 107) else frozenset())

            def on_error(bot, kind, exc):
                faults.append((now, kind, type(exc)))
                if now == 109 and kind == "positions":
                    raise OSError
                return kind == "positions" and isinstance(exc, (ccxt.RequestTimeout, ValueError))

            sample = make_sample(max_window_ms=60000, limit=3, clock=lambda: now*10**9,
                                 equity_evidence=lambda *_: dict(at_ms=now*1000, through_ms=now*1000,
                                                                 reference="test", complete=True),
                                 position_evidence=position_evidence, fault=on_error,
                                 permit=lambda *_: not faults or faults[-1][0] != 101 or now > 101)
            with Guard(root / "sample") as g, patch.object(Memory, "request", request):
                g.provision(Sample("100", now, "start", now, (), True), Policy(60, "0"), now)
                w = build(g, reload_config=lambda: dict(load(), initial_state="paused"))
                w.freqtrade.state = State.RELOAD_CONFIG
                w._reconfigure()
                b = w.freqtrade
                b.exchange._api.markets_by_id = {m["id"]: [m] for m in b.exchange._markets.values()}
                b.exchange._api.markets = b.exchange._markets
                # 首次建账后 FT 账本有归属且无活动交易。报价与权益另验。
                empty = Current(now * 10**9, now * 10**9, (), (), (), ())
                args = dict(checked={}, reference="preflight", now=now, max_age=5, stopping=False,
                            complete=True, coherent=True)
                for bad in (dict(complete=False), dict(coherent=False), dict(now=now+6)):
                    assert not ft_positions(b, empty, **{**args, **bad}).complete
                assert not ft_positions(b, replace(empty, ordinary=({"id": "1"},)), **args).complete
                clear = ft_positions(b, empty, **args)
                assert clear.complete and clear.local_match and clear.running, "unresolved-empty-start"
                assert b.guard_readback(clear, 5)[0].flat and g.status(now) == "ready"
                trade = Trade(pair=pair, stake_amount=20., amount=2., open_rate=10., open_date=datetime.now(UTC),
                              exchange="binance", trading_mode=TradingMode.FUTURES, leverage=1., is_short=False,
                              fee_open=.0005, fee_close=.0005, fee_open_currency="USDT", is_open=True)
                Trade.session.add(trade)
                Trade.commit()
                for now in range(101, 110):
                    calls.clear()
                    with patch.object(b.dataprovider, "refresh", side_effect=CandleUnavailable):
                        try:
                            w._worker(State.PAUSED)
                        except CandleUnavailable:
                            pass
                        else:
                            raise AssertionError("未运行原生循环")
                    assert not w.last_result[0].flat and not b._allow_increase()
                    if now == 101:
                        assert faults == [(101, "equity", ccxt.RateLimitExceeded)]
                        assert "positionRisk" not in calls and not g.store.halted
                    else:
                        assert g.store.halted and g.nav.at == 102 and g.nav.value == "79/100"
                    # 102 条件单超时、107 普通单分页异常。独立核准的残仓仍须只减。
                    # 103 和 105 未核准。108 受限，不能发起下一次请求。
                    count = sum(t <= now for t in (102, 104, 106, 107))
                    assert requests == [(pair, "market", "sell", 2., True)] * count, (w.last_result, faults)
                    assert "未确认" in w.last_result[0].pending
                    if now >= 107:
                        assert "openAlgoOrders" not in calls
                assert [(t, err) for t, k, err in faults if k == "positions"] == [
                    (102, ccxt.RequestTimeout), (107, ValueError), (108, ccxt.RateLimitExceeded),
                    (109, ccxt.RateLimitExceeded)]
                assert symbol in g.store.pending(now)
                # 全停后，首约的保护详情和另一约的委托列表独立失联。
                from freqtrade.exceptions import ExchangeError
                second = pairs[1]
                second_symbol = second.split("/")[0] + "USDT"
                other = Trade(pair=second, stake_amount=20., amount=2., open_rate=10., open_date=datetime.now(UTC),
                              exchange="binance", trading_mode=TradingMode.FUTURES, leverage=1., is_short=False,
                              fee_open=.0005, fee_close=.0005, fee_open_currency="USDT", is_open=True)
                Trade.session.add(other)
                Trade.commit()
                def scoped(client, path, api, method, params, config):
                    key = params.get("symbol")
                    calls.append((path, key))
                    if path == "positionRisk":
                        if not key and scenario not in ("whole", "slow", "malformed", "expired", "flat", "blocked", "rate"):
                            raise ccxt.RequestTimeout()
                        if key == second_symbol:
                            if scenario == "flat":
                                return []
                            if scenario == "rate":
                                raise ccxt.RateLimitExceeded()
                        return [dict(symbol=k, positionAmt="2", entryPrice="10", positionSide="BOTH",
                                     isolatedMargin="20", notional="20", unRealizedProfit="0",
                                     initialMargin="20", maintMargin="1", markPrice="10")
                                for k in ([key] if key else [symbol, second_symbol])]
                    if path == "openOrders" and scenario == "malformed":
                        return [dict(symbol=second_symbol)]  # 归属可辨，委托号缺失
                    if path == "openOrders" and key == second_symbol and scenario == "list":
                        raise ccxt.RequestTimeout()
                    assert path in ("openOrders", "openAlgoOrders")
                    return []

                def partial(bot, batch):
                    global now
                    if scenario in ("slow", "flat", "blocked", "rate") and batch.symbol == symbol:
                        now += 10  # 第一约详情超时，原整户批次已过期。
                    if scenario == "expired":
                        proofs.append(batch.symbol)
                        if batch.symbol is None:
                            now += 10
                    elif batch.symbol != second_symbol:
                        if scenario == "limit":
                            raise ccxt.RateLimitExceeded()
                        raise ExchangeError("保护尚未取得执行号")
                    if not batch.raw_positions:
                        missed.append((scenario, "empty"))
                    if scenario == "list":
                        assert not batch.orders_read
                    key = batch.symbol or second_symbol
                    return dict(now=now, max_age=5, stopping=False, reference="explicit",
                                checked={key: Checked(None, True, True, True, False)},
                                explicit=frozenset({key}))

                def permit_scope(bot, kind):
                    if kind != "positions":
                        return False
                    permits.append(kind)
                    return scenario not in ("blocked", "expired") or len(permits) <= 3

                w.sample = make_sample(max_window_ms=60000, limit=3, clock=lambda: now*10**9,
                                       equity_evidence=lambda *_: None, position_evidence=partial,
                                       fault=lambda bot, kind, err: isinstance(err, (ccxt.RequestTimeout, ExchangeError)),
                                       permit=permit_scope)
                with patch.object(Memory, "request", scoped):
                    missed = []
                    for scenario in ("limit", "isolated", "list", "whole", "malformed", "slow",
                                     "expired", "blocked", "flat", "rate"):
                        permits, proofs = [], []
                        now += 1
                        calls.clear()
                        start = len(requests)
                        w._check()
                        assert not w.last_result[0].flat and "未确认" in w.last_result[0].pending
                        if scenario == "expired":
                            assert requests[start:] == [(k, "market", "sell", 2., True) for k in (pair, second)], (requests[start:], proofs)
                            assert len(permits) == 3 and proofs == [None, symbol, second_symbol]
                            assert [k for path, k in calls if path == "positionRisk"] == proofs
                        elif scenario in ("rate", "flat"):
                            assert len(requests) == start and calls.count(("positionRisk", second_symbol)) == 1
                        elif scenario in ("limit", "blocked"):
                            assert len(requests) == start and ("positionRisk", second_symbol) not in calls
                        else:
                            if requests[start:] != [(second, "market", "sell", 2., True)]:
                                missed.append((scenario, list(calls)))
                        if scenario in ("whole", "malformed", "slow"):
                            assert calls.count(("positionRisk", second_symbol)) == int(scenario == "slow")
                    assert not missed, missed
                Trade.session.delete(other)
                Trade.commit()
                Trade.session.delete(trade)
                Trade.commit()
                # 全停中本地没有 Trade，先有明示仓位，随后普通委托读回异常。
                from ops.reconcile.source import collect
                now += 1
                batch = collect(b.exchange._api, clock=lambda: now*10**9)
                bad = replace(batch, ordinary=None)
                args.update(now=now, checked={symbol: Checked(None, False, True, True, False)})
                assert not ft_positions(b, bad, **args).exposures
                orphan = ft_positions(b, bad, **args, explicit=frozenset({symbol}))
                assert not orphan.complete and not orphan.local_match
                position, = batch.positions
                def remaining(amount):
                    return b.exchange._api.parse_position_risk(dict(position["info"], positionAmt=amount,
                               notional=str(float(amount)*10), isolatedMargin=str(abs(float(amount))*10)))
                before = len(requests)
                short, partial = remaining("-1"), remaining("1.5")
                for repeat in ([], [dict(position, symbol="OTHER/USDT:USDT")], [short], [partial]):
                    with patch.object(b.exchange, "fetch_positions", return_value=repeat):
                        plan, attempted = b.guard_readback(orphan, 5)
                    assert not plan.flat and symbol in plan.pending and not Trade.get_open_trades()
                    assert len(requests) == before + int(repeat == [partial]), attempted
                    now += 1
                assert requests[-1] == (pair, "market", "sell", 1.5, True) and symbol in g.store.pending(now)
                reverse = replace(batch, positions=(short,), raw_positions=(short["info"],),
                                  start_ns=now*10**9, end_ns=now*10**9)
                orphan = ft_positions(b, reverse, **dict(args, now=now))
                with patch.object(b.exchange, "fetch_positions", return_value=[short]):
                    plan, attempted = b.guard_readback(orphan, 5)
                assert requests[-1] == (pair, "market", "buy", 1., True), attempted
                assert not plan.flat and not Trade.get_open_trades() and symbol in g.store.pending(now)
                # 即便交易服务回报已成交，也不能只凭回报报告全平。
                report = dict(id="exit", symbol=pair, type="market", side="buy", amount=1., filled=1.,
                              remaining=0., status="closed", average=10., reduceOnly=True, info={})
                with patch.object(b.exchange, "fetch_positions", return_value=[short]), \
                     patch.object(b.exchange._api, "create_order", return_value=report) as issued:
                    plan, attempted = b.guard_readback(orphan, 5)
                assert attempted == ((symbol, "reduce_only_exit", "requested"),), attempted
                assert issued.call_count == 1 and issued.call_args.args[-1]["reduceOnly"] is True
                assert symbol in plan.pending and symbol in g.store.pending(now) and not plan.flat
                assert not Trade.get_open_trades()
                w.exit()
                print("双路独立采样、平台受限、无整户凭据只减及拒绝留待办通过")
            sys.exit(0)

        if phase == "resume":
            now, exercise, value = 111, False, None
            row = replace(empty, position="2", protective="2")
            with Guard(root / "guard") as g:
                g.recover(root / "peer", (root / "tip").read_text(), now)
                assert g.status(now) == "halt" and symbol in g.store.pending(now)
                w = build(g, reload_config=lambda: dict(load(), initial_state="paused"))
                assert w._worker(None) == State.STOPPED and not requests
                assert w.last_result[0].pending == (symbol,) and not w.last_result[1]
                now += 1
                w.freqtrade.state = State.RELOAD_CONFIG
                assert w._worker(State.STOPPED) == State.RELOAD_CONFIG
                w._reconfigure()
                b = w.freqtrade
                assert b.state == State.PAUSED and b._entry_binding is None
                now += 1
                cycle(State.RELOAD_CONFIG)
                assert w.last_error == "equity" and w.last_result[0].pending == (symbol,)
                assert requests == [(pair, "market", "sell", 2., True)], w.last_result
                broken = True
                now += 1
                cycle(State.PAUSED)
                assert symbol in g.store.pending(now) and len(requests) == 1
                # 独立模拟稍后已读回零仓零单且本地已同步。不能用发单返回结清。
                trade, = Trade.get_open_trades()
                trade.is_open = False
                Trade.commit()
                broken, row, value = False, empty, "101"
                now += 1
                cycle(State.PAUSED)
                assert w.last_result[0].flat and not g.store.pending(now)
                assert g.status(now) == "halt" and len(requests) == 1
                w.exit()
                print("独立进程保锁恢复、停止后受控只减重试、归零不解锁通过")
            sys.exit(0)

        with Guard(root / "guard") as g:
            g.provision(Sample(value, now, "start", now, (), True), Policy(60, "0"), now)
            now += 1
            w = build(g)
            # 同步入场时保留原生结转，普通退出仍清理保护。
            from freqtrade.freqtradebot import FreqtradeBot
            from unittest.mock import Mock

            bot = w.freqtrade
            with (patch.object(FreqtradeBot, "cancel_stoploss_on_exchange",
                               side_effect=lambda trade, **kw: trade) as cancel,
                  patch("freqtrade.freqtradebot.update_liquidation_prices"),
                  patch.object(bot.wallets, "update")):
                for entry, exit_side in (("buy", "sell"), ("sell", "buy")):
                    saved = SimpleNamespace(pair=pair, entry_side=entry, open_sl_orders=[object()],
                                            nr_of_successful_entries=1, open_rate=10., amount=1.,
                                            is_open=True, adjust_stop_loss=Mock())
                    order = SimpleNamespace(status="canceled", ft_order_side=entry)
                    for opened in (True, False):
                        saved.is_open = opened
                        assert bot._update_trade_after_fill(saved, order, True) is saved
                        saved.adjust_stop_loss.assert_called_once_with(10., bot.strategy.stoploss, initial=True)
                        saved.adjust_stop_loss.reset_mock()
                    cancel.assert_not_called()
                    order.ft_order_side, order.status = exit_side, "closed"
                    assert bot._update_trade_after_fill(saved, order, True) is saved
                    cancel.assert_called_once_with(saved, allow_nonblocking=False)
                    cancel.reset_mock()

                # 一笔交易同步失败，其他交易和后续调用不受影响。
                sibling = object()

                def interrupt_sync(*args, **kwargs):
                    assert bot.cancel_stoploss_on_exchange(sibling) is sibling
                    raise RuntimeError("中断同步")

                saved.is_open = True
                saved.adjust_stop_loss.side_effect = interrupt_sync
                order.ft_order_side = saved.entry_side
                try:
                    bot._update_trade_after_fill(saved, order, True)
                except RuntimeError as exc:
                    assert str(exc) == "中断同步"
                else:
                    raise AssertionError("同步异常未传递")
                cancel.assert_called_once_with(sibling, allow_nonblocking=False)
                cancel.reset_mock()
                assert bot.cancel_stoploss_on_exchange(saved) is saved
                cancel.assert_called_once_with(saved, allow_nonblocking=False)
            try:
                build(g)
            except RuntimeError:
                assert len(exchanges) == 1
            else:
                raise AssertionError("重复 Worker")
            assert w._worker(None) == State.STOPPED and w.last_error is None
            assert ticks == [(w.freqtrade, now)] and not requests
            w.freqtrade.state = State.RUNNING
            now += 1
            assert w._worker(State.STOPPED) == State.STOPPED and not requests
            w.exit()
            print("停止态及同一实例核验通过")
            tip = g.store.replicate(root / "peer")

        now += 1
        exercise, denied = True, []
        with Guard(root / "guard") as g:
            g.recover(root / "peer", tip, now)
            assert g.status(now) == "hold"
            w = build(g, reload_config=reload_config, prepare=prepare, checkpoint=checkpoint, tif="PO")
            other = w.freqtrade.strategy
            w.freqtrade.state = State.RELOAD_CONFIG
            assert w._worker(State.STOPPED) == State.RELOAD_CONFIG
            w._reconfigure()
            b = w.freqtrade
            assert b.state == State.RUNNING and b is b.rpc._rpc._freqtrade
            assert b.exchange is exchanges[-1] is b.wallets._exchange and other is not b.strategy
            b.exchange.get_max_leverage = lambda *a: 1
            b.exchange.get_min_pair_stake_amount = lambda *a: 10.
            b.exchange.get_max_pair_stake_amount = lambda *a: 100.
            now += 1
            cycle(State.RELOAD_CONFIG)
            assert len(denied) == 1 and denied[0].closed and not requests
            broken = True
            now += 1
            cycle(State.RUNNING)
            assert w.last_error == "sample" and len(denied) == 1 and not requests
            peer_ok, broken = False, False
            now += 1
            cycle(State.RUNNING)
            assert w.last_error == "checkpoint" and len(denied) == 1 and not requests
            print("原生重载、四个回调及采样或留存失联拒绝核验通过")
            exercise, broken = False, False
            trade = Trade(pair=pair, stake_amount=20., amount=2., open_rate=10., open_date=datetime.now(UTC),
                          exchange="binance", trading_mode=TradingMode.FUTURES, leverage=1., is_short=False,
                          fee_open=.0005, fee_close=.0005, fee_open_currency="USDT", is_open=True)
            Trade.session.add(trade)
            Trade.commit()
            row = replace(empty, position="2", protective="2")
            value = "80"
            now += 1
            cycle(State.RUNNING)
            assert g.store.halted and w.last_result[0].pending == (symbol,), w.last_result
            assert requests == [(pair, "market", "sell", 2., True)], w.last_result
            assert w.last_error == "checkpoint"
            peer_ok = True
            (root / "tip").write_text(checkpoint(g.store))
            w.exit()
            print("全停触发及拒绝后保留待办通过")
