"""临时 SQLite 和内存终点，原生 FT 入口、止损执行号与逐笔费用。"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import fields, replace
from decimal import Decimal
from pathlib import Path
from threading import Lock
from types import SimpleNamespace
from unittest.mock import patch


ENTRY_ERRORS = {"po": -5022, "other": -5021, "retry": -5022, "margin": -2019, "clock": -1021,
                "missing": -2013, "unknown": -1007, "notional": -4164, "step": -4023, "tick": -4014,
                "duplicate": -4116, "unspecified": -2010, "disk_reject": -2019}
STOP_ERRORS = {"trigger": -2021, "stop_unsent": None, "stop_retry": -2021, "stop_missing": -2013}
STOP_ERRORS.update(lost_ack=None, lost_filled=None, repeated=-2021)
HELD = ("retry", "uncertain", "missing", "unknown", "duplicate", "unspecified")


class AdapterTest(unittest.TestCase):
    def test_stop_execution(self):
        self.run_probe("stop")
        self.run_probe("stop-clock")
        self.run_probe("stop-lag")

    def test_partial_sample_recovery(self):
        self.run_probe("partial-scoped")
        self.run_probe("order-scoped")

    def test_regular_exit(self):
        self.run_probe("order")
        self.run_probe("trigger-recover")
        self.run_probe("trigger-open")
        self.run_probe("trigger-gap")
        self.run_probe("trigger-gapopen")
        self.run_probe("trigger-gaphalt")
        self.run_probe("trigger-orphan")
        self.run_probe("trigger-orphanhalt")

    def test_stop_before_coverage(self):
        self.run_probe("immediate")

    def test_residual_after_close(self):
        with tempfile.TemporaryDirectory(prefix="late-probe-") as d:
            subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "late1-residual"],
                           cwd=d, env={"HOME": d, "TMPDIR": d, "PATH": "/usr/bin:/bin"},
                           check=True, timeout=60, capture_output=True)
        for tail in ("", "-lag", "-error", "-unknown", "-normal"):
            with self.subTest(tail=tail):
                self.run_probe("residual" + tail)

    def test_remaining_after_stop(self):
        self.run_probe("partial")
        self.run_probe("partial-early")

    def test_reopened_stop(self):
        for state in ("active", "gone", "earlyactive", "earlygone"):
            self.run_probe("partial-" + state)

    def test_insufficient_stop(self):
        self.run_probe("growth")

    def test_canceled_before_coverage(self):
        self.run_probe("detached")

    def test_stop_response(self):
        for mode in STOP_ERRORS:
            with self.subTest(mode=mode):
                self.run_probe(mode)

    def test_unbound_entry(self):
        for mode in ("new", "halt", "checkpoint", "checkpoint_error", "preflight", "uncertain", "disk"):
            with self.subTest(mode=mode):
                self.run_probe(mode)

    def test_entry_errors(self):
        for mode in ENTRY_ERRORS:
            with self.subTest(mode=mode):
                self.run_probe(mode)

    def test_late_after_close(self):
        self._late_cases(("fill", "combined", "startup", "open"))

    def test_late_after_missing(self):
        self._late_cases(("empty", "omitted", "grown", "rush", "cut"))

    def test_late_after_fee(self):
        self._late_cases(("fee", "blend", "again"))

    def test_unequal_after_close(self):
        self._late_cases(("smaller", "smalleropen", "larger"))

    def _late_cases(self, tails):
        for tail in tails:
            with self.subTest(tail=tail), tempfile.TemporaryDirectory(prefix="late-probe-") as d:
                for phase in ("late1", "late2", "late3"):
                    if tail in ("grown", "rush", "cut") and phase == "late3":
                        continue
                    subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), phase + "-" + tail],
                                   cwd=d, env={"HOME": d, "TMPDIR": d, "PATH": "/usr/bin:/bin"},
                                   check=True, timeout=60, capture_output=True)

    def run_probe(self, mode):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), mode],
                           cwd=d, env={"HOME": d, "TMPDIR": d, "PATH": "/usr/bin:/bin"}, check=True,
                           timeout=60, capture_output=True)


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) == 2 else None
    mode, _, tail = (mode or "").partition("-")
    scoped = tail == "scoped"
    if scoped:
        tail = ""
    early = mode == "partial" and tail.startswith("early")
    if early:
        tail = tail.removeprefix("early")
    late = mode in ("late1", "late2", "late3")
    normal = mode == "residual" and tail == "normal"
    if normal:
        tail = ""
    startup = tail == "startup"
    open_entry = tail == "smalleropen"
    residual = {"smaller": 1, "smalleropen": 1, "larger": 4.25}.get(tail, 2)
    terminal = "FILLED" if tail == "larger" else "CANCELED"
    if startup or residual != 2:
        tail = "combined"
    again = tail == "again"
    blend = tail == "blend"
    if blend or again:
        tail = "fee"
    if not late and mode not in (*STOP_ERRORS, "order", "stop", "immediate", "residual", "partial", "growth", "detached", "new", "halt", "checkpoint", "checkpoint_error", "preflight", "uncertain", "disk", *ENTRY_ERRORS):
        if len(sys.argv) != 1:
            sys.exit(2)
        from concurrent.futures import ThreadPoolExecutor

        suite = unittest.defaultTestLoader.loadTestsFromTestCase(AdapterTest)
        cases = sorted(suite, key=lambda case: case._testMethodName not in
                       ("test_late_after_close", "test_late_after_missing", "test_late_after_fee",
                        "test_entry_errors", "test_unequal_after_close", "test_regular_exit"))
        # 只并行独立方法。同一个临时库的所有阶段仍由原方法逐次运行。
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(unittest.TestCase.run, cases))
        if not cases or len(results) != suite.countTestCases() or any(
            r.testsRun != 1 or r.skipped or r.expectedFailures or not r.wasSuccessful()
            for r in results
        ):
            sys.exit(1)
        print("all native order scenarios passed")
        sys.exit(0)
    if not __debug__:
        raise RuntimeError("需要启用断言")

    def offline(event, args):
        if event.startswith(("socket.", "subprocess.", "os.system")):
            raise PermissionError(event)

    sys.addaudithook(offline)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

    import ccxt
    from freqtrade.enums import MarginMode, PriceType, State, TradingMode
    from freqtrade.exceptions import ExchangeError, InvalidOrderException
    from freqtrade.exchange import Exchange
    from freqtrade.exchange.binance import Binance
    from freqtrade.persistence import Order, PairLocks, Trade, init_db
    from freqtrade.wallets import Wallets
    from ops.decision import EntryChecks, Intent, limit_size
    from ops.reconcile.readback import Local, project
    from ops.risk.ft_exit import GuardExits, ReservedOrders
    from ops.risk.guard import Guard
    from ops.risk.nav import Policy, Sample
    from ops.risk.orders import Checks, Exposure, Minimum, Readback
    from ops.risk.precision_probe import Snapshot
    from ops.risk.protection import Snapshot as Protection, Stop, check_protection

    pair, symbol, cid = "AAA/USDT:USDT", "AAAUSDT", "ms" + "0" * 32
    common = dict(symbol=symbol, positionSide="BOTH")
    def with_peer(view, *, cleared=False):
        # 另一合约有未能和本地记录对应的交易所止损。先按原生投影核查该行。
        key, name = "BBBUSDT", "BBB/USDT:USDT"
        stops = () if cleared else (dict(id="9", symbol=name, info=dict(symbol=key)),)
        snap = Protection(view.at, view.exchange_ref, True,
                          dict(symbol=name, marginMode="isolated", info=dict(symbol=key, marginType="ISOLATED")),
                          dict(hedged=False, info=dict(dualSidePosition=False)), (), stops, stops)
        extra = project(raw_positions=(dict(symbol=key, positionSide="BOTH", positionAmt="0", entryPrice="0"),),
                        positions=(), ordinary=(), conditional=stops,
                        local={key: Local("long", "0", (), snap, True, True, True, False)},
                        at=view.at, reference=view.exchange_ref, complete=True,
                        running=True, stopping=False, now=view.at, max_age=5)
        assert extra.complete is cleared and extra.exposures[0].protection_known is cleared
        return replace(view, exposures=view.exposures + extra.exposures,
                       complete=view.complete and cleared, local_match=view.local_match and cleared)

    market = dict(id=symbol, symbol=pair, linear=True, inverse=False, option=False, spot=False,
                  contractSize=1, contract=True, base="AAA", quote="USDT", type="swap")

    class Interrupted(Exception):
        pass

    class Memory(ccxt.binance):
        def __init__(self):
            self.id = "binance"
            self.posts = []
            self.stop_cancels = []
            self.options = {}
            self.currencies_by_id = {}
            self.markets = {pair: market}

        def request(self, *args, **kw):
            raise AssertionError("禁用网络")

        def reject(self, code, path):
            if mode in ("retry", "stop_retry"):
                self.options[path] = {"maxRetriesOnFailure": 1}
            client = ccxt.binance()
            body = dict(code=code, msg="synthetic")
            client.handle_errors(400, "", client.urls["api"]["fapiPrivate"] + "/" + path,
                                 "POST", {}, json.dumps(body), body, {}, None)

        def create_order(self, symbol, type, side, amount, price, params):
            self.posts.append((type, amount))
            if type == "limit":
                assert amount == 6.25 and side == "buy" and params["newClientOrderId"] == cid
                if mode in ENTRY_ERRORS:
                    self.reject(ENTRY_ERRORS[mode], "order")
                if mode == "uncertain":
                    raise Interrupted
                self.entry = dict(common, orderId=1, clientOrderId=cid, price="10", type="LIMIT",
                                  status="CANCELED", side="BUY", origQty="6.25", executedQty="2",
                                  reduceOnly=False, avgPrice="10", cumQuote="20", timeInForce="GTC",
                                  time=100000, updateTime=101000)
                if late or mode in ("partial", "growth", "detached") or tail in ("open", "gapopen", "gaphalt", "orphan", "orphanhalt") and mode == "trigger":
                    self.entry["status"] = "PARTIALLY_FILLED"
                if mode in ("new", "halt"):
                    self.entry.update(status="NEW", executedQty="0", avgPrice="0", cumQuote="0")
                if scoped:
                    return self.parse_order(dict(self.entry, status="NEW", executedQty="0", avgPrice="0", cumQuote="0"), market)
                raise Interrupted
            if mode in STOP_ERRORS and type == "market":
                assert params["reduceOnly"] is True and side == "sell" and amount == 2.
                self.reduced = True
                raise Interrupted
            if late and type == "market":
                assert params["reduceOnly"] is True and side == "sell"
                oid = len(self.posts)
                expected = 4 if tail == "cut" else 6.25 if tail in ("grown", "rush") else 4.25 if tail == "fee" and oid > 3 else 2
                if tail == "combined" and oid > 3:
                    expected = residual
                assert amount == expected and (oid in (3, 5) or tail == "fee" and oid == 6
                                               or tail == "combined" and oid == 4)
                ts = 103000 if oid == 3 else 105000 if tail == "combined" else 109000 if tail == "fee" else 108000
                if open_entry and oid == 4:
                    ts = 106000
                qty = Decimal(str(amount)).normalize()
                report = dict(common, orderId=oid, clientOrderId="close" + str(oid), side="SELL",
                              type="MARKET", status="FILLED", reduceOnly=True, avgPrice="9.75",
                              cumQuote=str(qty * Decimal("9.75")), origQty=str(qty), executedQty=str(qty),
                              time=ts, updateTime=ts)
                self.reductions[str(oid)] = report
                return self.parse_order(report.copy(), market)
            assert type == "stop_market" and amount in (2, 3, 4, 4.25, 6.25) and side == "sell"
            assert params["workingType"] == "MARK_PRICE" and params["reduceOnly"] is True
            assert params["stopPrice"] == 9.8
            if mode in STOP_ERRORS and STOP_ERRORS[mode] and (len(self.posts) == 2 or mode == "repeated"):
                self.rejected = params["clientAlgoId"]
                self.reject(STOP_ERRORS[mode], "algoOrder")
            self.stop = dict(common, algoId=len(self.posts), clientAlgoId=params["clientAlgoId"], side="SELL",
                             algoType="CONDITIONAL", orderType="STOP_MARKET", triggerPrice="9.8",
                             quantity=str(amount), workingType="MARK_PRICE", priceProtect=False, closePosition=False,
                             algoStatus="NEW", createTime=102000, updateTime=102000, reduceOnly=True)
            if mode in ("lost_ack", "lost_filled"):
                self.rejected = params["clientAlgoId"]
                raise Interrupted
            if tail == "combined" and len(self.posts) > 2:
                self.stop.update(createTime=105000, updateTime=105000)
            if mode == "partial" and tail and len(self.posts)>2:
                self.stop.update(algoId=len(self.posts)+10,createTime=105000,updateTime=105000)
            return self.parse_order(self.stop, market)

        cancels = 0

        def cancel_order(self, oid, key, params=None):
            if params and params.get("stop"):
                assert params.get("stop") and oid == str(self.stop["algoId"]) and key == pair
                self.stop_cancels.append(oid)
                if len(self.stop_cancels) == 1 and (mode == "residual" or tail in ("residual", "combined")):
                    if tail == "unknown":
                        self.stop["algoStatus"] = "CANCELED"
                    raise ccxt.InvalidOrder("未撤")
                if len(self.stop_cancels) == 1 and (mode == "growth" or tail == "grown"):
                    return {}  # 未核准终态，原止损仍开
                self.stop["algoStatus"] = "CANCELED"
                if mode == "residual":
                    self.delay = tail
                return self.parse_order(self.stop.copy(), market)
            if late:
                assert oid == "1" and key == pair and self.entry["status"] == "PARTIALLY_FILLED"
                self.cancels += 1
                if tail == "combined":
                    if open_entry and self.cancels == 1:
                        raise Interrupted
                    self.entry.update(executedQty=str(2 + residual), cumQuote=str(20 + 10 * residual),
                                      updateTime=105000 if open_entry else 103000, status=terminal)
                    return self.parse_order(self.entry.copy(), market)
                if tail in ("cut", "residual"):
                    self.entry.update(status="CANCELED")
                    return self.parse_order(self.entry.copy(), market)
                if self.cancels == 1 or tail == "fee" and self.cancels > 2:
                    raise Interrupted
                if tail not in ("empty", "omitted"):
                    self.entry.update(executedQty="4", cumQuote="40", updateTime=105000)
                if tail not in ("open", "fee") or self.cancels > 2:
                    self.entry.update(status="CANCELED")
                return self.parse_order(self.entry.copy(), market)
            status = "PARTIALLY_FILLED" if mode == "trigger" and tail in ("open", "gapopen", "gaphalt", "orphan", "orphanhalt") else "NEW"
            assert oid == "1" and key == pair and self.entry["status"] == status
            self.cancels += 1
            if self.cancels == 1:
                raise Interrupted
            self.entry.update(status="CANCELED")
            return self.parse_order(self.entry.copy(), market)

        def fapiPrivateGetSymbolConfig(self, params):
            assert params == {"symbol": symbol}
            return [dict(symbol=symbol, marginType="ISOLATED", leverage=getattr(self, "level", 1))]

        def fetch_margin_mode(self, key):
            return dict(symbol=key, marginMode="isolated", info=dict(common, marginType="ISOLATED"))

        def fetch_position_mode(self, key):
            return dict(hedged=False, info=dict(dualSidePosition=False))

        def fetch_open_orders(self, key, params=None):
            if params in (None, {}, {"maxRetriesOnFailure": 0}) and getattr(self, "entry", {}).get("status") in ("NEW", "PARTIALLY_FILLED"):
                return [self.parse_order(self.entry.copy(), market)]
            stop = getattr(self, "stop", {})
            if params and params.get("stop") and stop.get("algoStatus") == "NEW":
                return [self.parse_order(stop.copy(), market)]
            return []

        def fetch_order(self, oid, key, params):
            if params.get("stop") and not oid:
                assert key == pair and params["clientAlgoId"] == self.rejected
                if not hasattr(self, "stop"):
                    raise ccxt.OrderNotFound("synthetic")
                return self.parse_order(self.stop.copy(), market)
            if not oid:
                assert params["origClientOrderId"] == cid
                if not hasattr(self, "entry"):
                    raise InvalidOrderException("synthetic")
            if params.get("stop") and getattr(self, "delay", None):
                self.delay = None
                if tail == "error":
                    raise ExchangeError("详情暂不可用")
                return self.parse_order(dict(self.stop, algoStatus="NEW"), market)
            if late and oid in self.reductions and not params.get("stop"):
                return self.parse_order(self.reductions[oid].copy(), market)
            if mode == "partial" and tail and oid == "2" and params.get("stop") and hasattr(self, "finished"):
                return self.parse_order(self.finished.copy(), market)
            item = self.stop if params.get("stop") else self.exit if oid == "3" else self.entry
            return self.parse_order(item.copy(), market)

        def fetch_my_trades(self, key, since, params):
            if mode == "partial" and tail:
                fills = [(1, 1, 101000, "BUY", "10", "2", "20", "0.008"),
                         (3, 3, 104000, "SELL", "9.75", "2", "19.5", "0.0078")]
                if self.entry["executedQty"] in ("4","5"):
                    fills.append((4, 1, 105000, "BUY", "10", "2", "20", "0.008"))
                if self.entry["executedQty"] == "5":
                    fills.append((5, 1, 106000, "BUY", "10", "1", "10", "0.004"))
                return [self.parse_trade(dict(common, id=i, orderId=oid, time=ts, side=side,
                            price=px, qty=q, quoteQty=cost, commissionAsset="USDT", commission=f), market)
                        for i, oid, ts, side, px, q, cost, f in fills]
            if mode == "partial":
                fills = [(1, 1, 101000, "BUY", "10", "2", "20", "0.008"),
                         (2, 1, 103000, "BUY", "10", "4.25", "42.5", "0.017")]
                if not getattr(self, "missing", False):
                    fills.append((3, 3, 104000, "SELL", "9.75", "2", "19.5", "0.0078"))
                return [self.parse_trade(dict(common, id=i, orderId=oid, time=ts, side=side,
                            price=px, qty=q, quoteQty=cost, commissionAsset="USDT", commission=f), market)
                        for i, oid, ts, side, px, q, cost, f in fills]
            if late:
                fills = [(1, 1, 101000, "BUY", "10", "2")]
                if tail == "combined" and self.entry["executedQty"] != "2":
                    fills.append((4, 1, 104000 if open_entry else 103000, "BUY", "10", str(residual)))
                elif tail not in ("grown", "rush") and self.entry["executedQty"] in ("4", "5", "6.25"):
                    fills.append((4, 1, 103000 if tail in ("cut", "combined") else 105000, "BUY", "10", "2"))
                if self.entry["executedQty"] == "5":
                    fills.append((5, 1, 109000, "BUY", "10", "1"))
                if tail != "combined" and self.entry["executedQty"] == "6.25":
                    fills.append((7, 1, self.entry["updateTime"], "BUY", "10", "4.25" if tail in ("grown", "rush") else "2.25"))
                for close in self.reductions.values():
                    oid = close["orderId"]
                    fills.append((10 + oid, oid, close["time"], "SELL", "9.75", close["executedQty"]))
                return [self.parse_trade(dict(common, id=i, orderId=oid, time=ts, side=side,
                            price=px, qty=q, quoteQty=str(cost), commissionAsset="USDT",
                            commission=str(cost * rate)), market)
                        for i, oid, ts, side, px, q in sorted(fills, key=lambda f: f[2])
                        for cost in [Decimal(px) * Decimal(q)]
                        for rate in [Decimal((".0005" if i == 1 else ".0002") if blend and oid == 1 else ".0004")]]
            return [self.parse_trade(dict(common, id=i, orderId=o["orderId"], qty=q,
                        side=o["side"], time=o["updateTime"], price=o["avgPrice"], quoteQty=c,
                        commissionAsset="USDT", commission=f), market)
                    for o, i, q, c, f in ((self.entry, 1, self.entry["executedQty"], self.entry["cumQuote"],
                                          str(float(self.entry["executedQty"]) * .004)),
                                         (self.exit, 2, "1", "9.75", "0.0037"),
                                         (self.exit, 3, "1", "9.75", "0.0041"))]

    class Boundary(Snapshot):
        margin_mode = MarginMode.ISOLATED
        name = id = "memory"
        precision_mode_price = ccxt.TICK_SIZE
        _ft_has = {**Binance._ft_has, **Binance._ft_has_futures}
        _params = Binance._params
        log_responses = False
        for name_ in """cancel_order create_order _get_params _amount_to_contracts amount_to_precision _order_needs_price
                price_to_precision get_precision_price create_stoploss _get_stop_params _get_stop_order_type
                _order_contracts_to_amount _log_exchange_response get_option fetch_order fetch_stoploss_order
                cancel_stoploss_order cancel_stoploss_order_with_result is_cancel_order_result_suitable
                get_order_id_conditional get_trades_for_order _trades_contracts_to_amount get_pair_base_currency
                check_order_canceled_empty get_pair_quote_currency extract_cost_curr_rate calculate_fee_rate""".split():
            locals()[name_] = getattr(Exchange, name_)
        order_has_fee = staticmethod(Exchange.order_has_fee)

        def __init__(self):
            super().__init__(pair, ".25", ".25", "60")
            self._config.update(dry_run=False, amount_reserve_percent=.05)
            self.markets[pair].update(market, precision={"amount": .25, "price": .01})
            self._api = Memory()

        def fetch_positions(self, key, **kwargs):
            if kwargs:
                assert kwargs == dict(count=0, params={"symbol": symbol, "maxRetriesOnFailure": 0})
            if late:
                qty = Decimal(self._api.entry["executedQty"]) - sum(
                    Decimal(o["executedQty"]) for o in self._api.reductions.values())
                if not qty:
                    return []
                ts = self._api.entry["updateTime"]
                raw = dict(common, positionAmt=str(qty), updateTime=ts, entryPrice="10")
                return [dict(info=raw, timestamp=ts, symbol=key, side="long", contracts=float(qty),
                             entryPrice=10., marginMode="isolated", leverage=None, hedged=False, contractSize=1)]
            if mode not in (*STOP_ERRORS, "stop", "order", "immediate", "residual", "partial", "growth", "detached"):
                return []
            qty, ts = self._api.entry["executedQty"], 101000
            if mode == "partial" and tail and hasattr(self._api, "finished"):
                qty, ts = str(int(qty)-2), self._api.entry["updateTime"]
            elif mode == "partial" and self._api.posts and getattr(self._api, "stop", {}).get("algoStatus") == "FINISHED":
                qty, ts = "4.25", 104000
            raw = dict(common, positionAmt=qty, updateTime=ts, entryPrice="10")
            return [dict(info=raw, timestamp=ts, symbol=key, side="long", contracts=float(qty),
                         entryPrice=10., marginMode="isolated", leverage=None, hedged=False, contractSize=1)]

        exchange_has = lambda *a: True
        get_max_leverage = lambda *a: 1
        get_max_pair_stake_amount = lambda *a: 100
        get_fee = lambda *a, **kw: .0005
        get_funding_fees = lambda *a, **kw: 0.
        get_liquidation_price = lambda *a, **kw: None
        def _lev_prep(self, *a, **kw):
            if mode == "stop_unsent" and kw.get("accept_fail") and not hasattr(self, "blocked"):
                self.blocked = True
                raise Interrupted
            if mode == "preflight":
                raise Interrupted

    class Adapter(ReservedOrders, Boundary):
        pass

    def exercise(g, root):
        now = 100
        if mode in ("late2", "late3"):
            now = 104 if mode == "late2" else 107
            g.recover(root / "peer", (root / "tip").read_text(), now)
            assert g.status(now) == "halt"
        else:
            g.provision(Sample("100", now, "start", now, (), True), Policy(60, "0"), now)
        b = GuardExits.__new__(GuardExits)
        b.state, b.trading_mode, b.margin_mode = State.RUNNING, TradingMode.FUTURES, MarginMode.ISOLATED
        b._exit_lock, b.exchange = Lock(), Adapter()
        b.config = dict(dry_run=False, timeframe="15m", stake_currency="USDT")
        b.rpc = SimpleNamespace(_rpc=SimpleNamespace(_freqtrade=b))
        b.bind_guard(SimpleNamespace(freqtrade=b), g, lambda: now)
        b.wallets = SimpleNamespace(get_available_stake_amount=lambda: 100, update=lambda: None,
                                      _local_log=lambda *args, **kw: None)
        b.wallets.validate_stake_amount = lambda **kw: Wallets.validate_stake_amount(b.wallets, **kw)
        rules = Minimum(symbol, "limit", ".25", ".25", "40", "60", ".25", "", "10", now, "sim")
        floor = b.exchange.get_min_pair_stake_amount(pair, 10, -.02, 1)
        qty, minimum = limit_size(rules, 10, 1, floor, b.exchange.amount_to_contract_precision)
        checks = Checks(**{f.name: True for f in fields(Checks)})

        tif = "PO" if mode in ("po", "other", "retry") else "GTC"

        def prepare(name, side, tag):
            cb = SimpleNamespace(custom_entry_price=lambda **kw: 10., leverage=lambda **kw: 1.,
                                 custom_stake_amount=lambda **kw: stake, confirm_trade_entry=lambda **kw: True)
            i = Intent(cid, name, side, replace(rules, freqtrade_min_qty=qty), checks)
            b.strategy = EntryChecks(i, cb)
            b.strategy.stoploss, b.strategy.position_adjustment_enable = -.02, False
            b.strategy.order_types = dict(entry="limit", stoploss_on_exchange=True,
                                          stoploss="market", stoploss_price_type=PriceType.MARK)
            b.strategy.order_time_in_force = {"entry": tif}
            if scoped:
                b.strategy.get_strategy_name = lambda: type(b.strategy).__name__
                b.strategy.order_filled = lambda **kw: None
                b.strategy.ft_check_timed_out = lambda *a: False
                b.strategy.use_custom_stoploss = False
            if late or mode in STOP_ERRORS:
                b.strategy.order_time_in_force["exit"] = "GTC"
                b.strategy.order_types["exit"] = "market"
                b.strategy.order_filled = b.strategy.lock_pair = lambda *a, **kw: None
                b.strategy.confirm_trade_exit = lambda **kw: False
                b.strategy.use_custom_stoploss = False
            return b.strategy

        prepare(pair, "long", None)
        def checkpoint(store):
            if mode == "checkpoint_error":
                raise Interrupted
            return None if mode == "checkpoint" else store.replicate(root / "peer")
        b.bind_entries(prepare, checkpoint, tif)
        from ops.reconcile.ft_local import Checked, ft_positions, read_protection
        from ops.reconcile.source import Current
        from ops.risk.nav import Unproven

        def projected(raw, positions=(), ordinary=(), stops=(), prior=None, details=(), coherent=True, known=True):
            if mode == "late2" and tail == "combined":
                stops = (*stops, dict(symbol="CCC/USDT:USDT", id="11", info=dict(symbol="CCCUSDT")))
            batch = Current(now*10**9, now*10**9, raw, positions, tuple(ordinary), tuple(stops))
            if prior is None:
                snap = read_protection(b, batch, symbol, reference="sim", complete=True)
            else:
                snap = Protection(now, "sim", True, api.fetch_margin_mode(pair), api.fetch_position_mode(pair),
                                  prior, tuple(stops), details)
            return ft_positions(b, batch, checked={symbol: Checked(snap, known, True, True, False)},
                                reference="sim", now=now, max_age=5, stopping=False,
                                coherent=coherent, complete=True)

        if late or mode in STOP_ERRORS:
            api = b.exchange._api
            api.reductions = {}
            b._exit_reason_cache = {}
            b._notify_exit = b.handle_protections = lambda *a, **kw: None
            b.exchange.get_rate = lambda *a, **kw: 9.75

            def save():
                Trade.commit()
                keys = ("entry", "stop", "posts", "reductions", "cancels", "stop_cancels")
                (root / "exchange").write_text(json.dumps({k: getattr(api, k) for k in keys}))
                (root / "tip").write_text(g.store.replicate(root / "peer"))

            def combined_view():
                positions = tuple(b.exchange.fetch_positions(pair))
                return projected(tuple(p["info"] for p in positions), positions, api.fetch_open_orders(pair),
                                 api.fetch_open_orders(pair, {"stop": True}))

            def refuse_exit(view):
                # 原单信息异常仍须按独立仓量只减。拒单后待办与原保护必须保留。
                with patch.object(api, "create_order", side_effect=ccxt.InvalidOrder("模拟拒绝")) as attempt:
                    plan, trace = b.guard_readback(view, 5)
                assert not plan.flat and symbol in plan.pending and attempt.call_count == 1, trace
                args = attempt.call_args.args
                assert args[:4] == (pair, "market", "sell", residual) and args[-1]["reduceOnly"] is True
                return plan, trace

            if late and mode != "late1":
                vars(api).update(json.loads((root / "exchange").read_text()))
                t = Order.order_by_id("1", pair).trade
                if tail == "combined":
                    # 撤入场前又成交，第一次退出后本地已平，交易所还有原止损和残仓。
                    assert not t.is_open and g.status(now) == "halt"
                    if mode == "late2":
                        assert t.open_orders_ids == ["1"] and t.open_sl_orders and api.stop_cancels == ["2"]
                        assert b.exchange.fetch_positions(pair)[0]["contracts"] == residual
                        if startup:
                            # 首次读回失败。原生启动先按号同步迟到成交，不能误撤残仓保护。
                            b.config["exchange"] = {}
                            Boundary.fetch_order_or_stoploss_order = Exchange.fetch_order_or_stoploss_order
                            b._notify_enter = b._notify_exit = lambda *a, **kw: None
                            b.strategy.order_filled = lambda **kw: None
                            plan, trace = b.guard_readback(Readback((), 0, "", False, False, False), 5)
                            assert not plan.flat and not trace
                            b.startup_update_open_orders()
                            Trade.commit()
                            assert not t.is_open and t.orders[0].filled == 4
                            assert api.stop["algoStatus"] == "NEW" and api.stop_cancels == ["2"]
                            assert len(t.open_sl_orders) == 1 and not Trade.get_open_trades()
                        now = 105
                        previous = combined_view()
                        tag = api.stop["clientAlgoId"]
                        api.stop["clientAlgoId"] = "wrong"
                        refuse_exit(combined_view() if open_entry else previous)
                        assert api.stop["algoStatus"] == "NEW" and api.stop_cancels == ["2"]
                        # 保护标识异常和退出拒绝都不能延后已独立核准的原单撤余量。
                        assert not t.is_open and len(api.posts) == 3 and api.cancels == (2 if open_entry else 1)
                        assert api.entry["status"] == terminal
                        api.stop["clientAlgoId"] = tag
                        live = combined_view()
                        left, = live.exposures
                        assert left.position == str(residual) and left.increasing == "0", left
                        plan, trace = (refuse_exit(with_peer(live)) if open_entry
                                       else b.guard_readback(with_peer(live), 5))
                        assert "未确认" in plan.pending and "BBBUSDT" in plan.pending
                        if open_entry:
                            assert not plan.flat and api.cancels == 2 and api.entry["status"] == "CANCELED", (live, trace)
                            assert len(api.posts) == 3 and api.stop["algoStatus"] == "NEW", (api.posts, trace)
                            now += 1
                            live = combined_view()
                            assert live.exposures[0].increasing == "0"
                            plan, trace = b.guard_readback(with_peer(live), 5)
                        restored = [("stop_market", residual)] if residual > 2 else []
                        assert not plan.flat and api.posts[3:] == restored + [("market", residual)], (live, trace, api.posts)
                        assert left.protective == "2" and left.known and not left.local_match
                        assert not t.is_open and t.orders[0].filled == 2 + residual
                        assert api.cancels == (2 if open_entry else 1) and api.entry["status"] == terminal
                        save()
                        return
                    assert not b.exchange.fetch_positions(pair) and not api.fetch_open_orders(pair)
                    assert not api.fetch_open_orders(pair, {"stop": True}) and not Order.get_open_orders()
                    now = 110
                    assert not b.guard_readback(with_peer(combined_view()), 5)[0].flat
                    b.guard_readback(with_peer(combined_view(), cleared=True), 5)
                    assert b.guard_readback(with_peer(combined_view(), cleared=True), 5)[0].flat and not g.active_entries(now)
                    assert g.status(now) == "halt" and not g.first_complete and len(api.posts) == (5 if residual > 2 else 4)
                    return
                if tail == "grown":
                    assert not t.is_open and not Order.get_open_orders() and t.orders[0].filled == 6.25
                    assert g.active_entries(now)[0].filled == "2"
                    row = Exposure(symbol, "long", "0", "0", "0", 0, True, True, True, True)
                    done = Readback((row,), now, "empty", True, True, True)
                    api.reductions["3"]["reduceOnly"] = False
                    assert not b.guard_readback(done, 5)[0].flat and g.active_entries(now)[0].filled == "2"
                    api.reductions["3"]["reduceOnly"] = True
                    _, trace = b.guard_readback(done, 5)
                    assert b.guard_readback(done, 5)[0].flat and not g.active_entries(now), trace
                    assert t.get_custom_data(key="ms-verified-fees")["entry"] == "0.025"
                    assert g.status(now) == "halt" and not g.first_complete and len(api.posts) == 3
                    return
                assert not t.is_open and t.open_orders_ids == ["1"] and not t.open_sl_orders
                zero = Exposure(symbol, "long", "0", "4.25", "0", 0, True, True, True, True)
                view = Readback((zero,), now, "remaining", True, True, True)
                if mode == "late2" and tail not in ("cut", "rush"):
                    assert not Trade.get_open_trades() and len(Order.get_open_orders()) == 1
                    raw = (dict(common, positionAmt="0", entryPrice="0"),)
                    view = projected(raw, ordinary=api.fetch_open_orders(pair))
                    assert view.exposures == (zero,), view
                    api.entry["clientOrderId"] = "foreign"
                    b.guard_readback(view, 5)
                    assert api.cancels == 1
                    api.entry["clientOrderId"] = cid
                    plan, trace = b.guard_readback(view, 5)
                    assert not plan.flat and trace == ((symbol, "cancel_increasing", "requested"),), trace
                    assert api.cancels == 2 and t.open_orders_ids == ["1"] and len(api.posts) == 3
                    save()
                    return
                if tail in ("empty", "omitted", "rush", "cut"):
                    def current_batch():
                        raw = () if tail in ("omitted", "cut") else (dict(common, positionAmt="0", entryPrice="0"),)
                        return projected(raw)

                    api.entry["clientOrderId"] = "foreign"
                    assert not b.guard_readback(current_batch(), 5)[0].flat and t.open_orders_ids == ["1"]
                    api.entry["clientOrderId"] = cid
                    stale = current_batch()
                    assert stale.complete and not stale.exposures[0].local_match
                    api.reductions["3"]["reduceOnly"] = False
                    assert not b.guard_readback(stale, 5)[0].flat and t.open_orders_ids == ["1"]
                    api.reductions["3"]["reduceOnly"] = True
                    assert not b.guard_readback(stale, 5)[0].flat and g.active_entries(now)
                    assert not t.open_orders_ids, "terminal-account-local-still-open"
                    now += 1
                    b.guard_readback(current_batch(), 5)
                    assert b.guard_readback(current_batch(), 5)[0].flat and not Order.get_open_orders()
                    assert g.status(now) == "halt" and len(api.posts) == 3
                    return
                current = replace(zero, position="2", increasing="2.25" if tail in ("open", "fee") else "0", local_match=False)
                view = replace(view, exposures=(current,), local_match=False)
                if tail == "fee":
                    b.exchange.get_rate = lambda *a, **kw: 0.
                    _, trace = b.guard_readback(view, 5)
                    assert t.is_open and t.amount == 2 and t.open_orders_ids == ["1"], trace
                    assert api.posts[3:] == [("stop_market", 2)] and g.active_entries(now)[0].filled == "4"
                    assert t.fee_open_currency is None
                    if again:
                        now = 109
                        api.entry.update(executedQty="5", cumQuote="50", updateTime=109000)
                        b.update_trade_state(t, "1", api.parse_order(api.entry, market), send_msg=False)
                        assert t.amount == 2 and t.open_orders[0].filled == 5
                        live = replace(current, position="3", increasing="1.25", protective="2")
                        positions = tuple(b.exchange.fetch_positions(pair))
                        grown = projected(tuple(p["info"] for p in positions), positions,
                                          api.fetch_open_orders(pair), api.fetch_open_orders(pair, {"stop": True}))
                        assert grown.exposures == (live,), grown
                        api.reductions["3"]["reduceOnly"] = False
                        b.guard_readback(grown, 5)
                        assert t.amount == 2 and [o.amount for o in t.open_sl_orders] == [2]
                        api.reductions["3"]["reduceOnly"] = True
                        plan, trace = b.guard_readback(grown, 5)
                        assert [o.amount for o in t.open_sl_orders] == [3], (trace, t.amount, api.posts)
                        assert t.amount == 3 and g.active_entries(now)[0].filled == "5"
                        assert not plan.flat and symbol in plan.pending and t.open_orders_ids == ["1"]
                        assert not t.fee_open_currency and g.pending_stop(symbol)["qty"] == "3"
                        assert api.posts[4:] == [("stop_market", 3)]
                        return
                    now = 109
                    api.entry.update(status="FILLED", executedQty="6.25", cumQuote="62.5", updateTime=108000)
                    b.update_trade_state(t, "1", api.parse_order(api.entry, market), send_msg=False)
                    assert t.is_open and t.amount == 4.25 and t.orders[0].filled == 6.25
                    b.exchange.get_rate = lambda *a, **kw: 9.75
                    full = replace(zero, position="4.25", increasing="0", protective="2")
                    _, trace = b.guard_readback(Readback((full,), now, "full", True, True, True), 5)
                    assert not t.is_open and api.posts[-1] == ("market", 4.25), trace
                    cached = .01875 if blend else .025
                    assert t.fee_open_cost == cached and t.fee_open_currency == "USDT"
                    now = 110
                    done = Readback((replace(zero, increasing="0"),), now, "empty", True, True, True)
                    t.fee_open_cost = cached + .00000001
                    assert not b.guard_readback(done, 5)[0].flat and g.active_entries(now)
                    assert t.fee_open_cost == cached + .00000001 and t.get_custom_data(key="ms-verified-fees") is None
                    t.fee_open_cost = cached
                    _, trace = b.guard_readback(done, 5)
                    assert b.guard_readback(done, 5)[0].flat and not g.active_entries(now), trace
                    record = t.get_custom_data(key="ms-verified-fees")
                    assert record["entry"] == ("0.0185" if blend else "0.025") and record["exit"] == "0.024375"
                    assert g.status(now) == "halt" and not g.first_complete
                    return
                if tail == "fill":
                    view = with_peer(view)
                    api.reductions["3"]["reduceOnly"] = False
                    refuse_exit(view)
                    assert len(api.posts) == 3 and not t.is_open
                    api.reductions["3"]["reduceOnly"] = True
                plan, trace = b.guard_readback(view, 5)
                assert not plan.flat and api.posts[3:] == [("stop_market", 2), ("market", 2)], trace
                assert not t.is_open and not Trade.get_open_trades()
                if tail == "open":
                    assert t.open_orders_ids == ["1"] and api.cancels == 3
                    now = 109
                    done = replace(view, at=now, local_match=True, exposures=(replace(zero, increasing="0"),))
                    b.guard_readback(done, 5)
                assert not Order.get_open_orders()
                assert [o.order_id for o in t.orders] == ["1", "2", "3", "4", "5"]
                assert t.orders[0].filled == 4
                assert not g.active_entries(now) or g.active_entries(now)[0].filled == "4"
                now = 110
                done = Readback((replace(zero, increasing="0"),), now, "clear", True, True, True)
                if tail == "fill":
                    done = with_peer(done, cleared=True)
                b.guard_readback(done, 5)
                assert b.guard_readback(done, 5)[0].flat and not g.active_entries(now)
                record = t.get_custom_data(key="ms-verified-fees")
                assert record["entry"] == "0.016" and record["exit"] == "0.0156"
                assert record["orders"] == {"1": "0.016", "3": "0.0078", "5": "0.0078"}
                assert g.status(now) == "halt" and not g.first_complete
                return
        assert qty == "6.25"
        stake = 60.
        assert not b.execute_entry(pair, stake, price=10.) and not g.active_entries(now)
        stake = minimum
        if scoped:
            from ops.risk.ft_worker import GuardedWorker
            from ops.reconcile.sampling import make_sample
            b._notify_enter = b.handle_order_fee = lambda *a, **kw: None
            b.wallets.check_exit_amount = lambda *a, **kw: True
            b.handle_trade = lambda *a, **kw: False
            api = b.exchange._api
            assert b.execute_entry(pair, stake, price=10.)
            tr, = Trade.get_open_trades()
            orig, = tr.open_orders
            assert tr.amount == orig.filled == 0
            now = 102
            worker = b._risk_worker
            worker.guard, worker.clock, worker.interval = g, lambda: now, 5
            worker.checkpoint = worker.entries = None
            worker._owner = lambda: None
            b.wallets._exchange = b.exchange
            b.dataprovider = SimpleNamespace(_exchange=b.exchange)
            calls = []
            problem = ccxt.RateLimitExceeded
            native = b.exchange.fetch_positions
            def scoped_read(key, *, params=None, count=None):
                if not params or params.get("symbol") != symbol:
                    raise ccxt.RequestTimeout()
                assert count == 0 and params["maxRetriesOnFailure"] == 0
                return native(key)
            def request(path, api_name, method, params, config):
                calls.append((path, dict(params)))
                if not params.get("symbol"):
                    raise problem()
                assert params == dict(symbol=symbol, maxRetriesOnFailure=0)
                if path == "positionRisk":
                    return [native(pair)[0]["info"]]
                assert path in ("openOrders", "openAlgoOrders")
                return [o["info"] for o in api.fetch_open_orders(pair, {"stop": True} if path == "openAlgoOrders" else None)]
            api.request = request
            api.markets_by_id = {symbol: [market]}
            api.parse_position_risk = lambda _: native(pair)[0]
            def evidence(bot, batch):
                snap = read_protection(bot, batch, symbol, reference="sim", complete=True)
                return dict(reference="sim", now=now, max_age=5, stopping=False, coherent=True, complete=True,
                            explicit=frozenset({symbol}), checked={symbol: Checked(snap, True, True, True, False)})
            worker.sample = make_sample(max_window_ms=5000, limit=3, clock=lambda: now*10**9,
                equity_evidence=lambda *_: None, position_evidence=evidence,
                permit=lambda bot, kind: kind != "equity", fault=lambda bot, kind, exc: isinstance(exc, ccxt.RequestTimeout))
            GuardedWorker._check(worker)
            assert len(calls) == 1 and not worker.last_result[0].flat
            b.manage_open_orders()
            b.exit_positions(Trade.get_open_trades())
            assert orig.filled == 2 and not tr.open_sl_orders and not g.pending_stop(symbol)
            now += 1
            problem = ccxt.RequestTimeout
            with patch.object(b.exchange, "fetch_positions", side_effect=scoped_read):
                GuardedWorker._check(worker)
            plan, attempts = worker.last_result
            assert [path for path, _ in calls[1:]] == ["positionRisk", "positionRisk", "openOrders", "openAlgoOrders"], calls
            assert "未确认" in plan.pending and not plan.flat and g.status(now) != "ready"
            assert attempts == ((symbol, "restore_protection", "requested"),), attempts
            assert Trade.get_open_trades() == [tr] and tr.amount == 2 and len(tr.open_sl_orders) == 1
            assert g.pending_stop(symbol) and api.posts == [("limit", 6.25), ("stop_market", 2)]
            return
        if not late and mode not in (*STOP_ERRORS, "stop", "order", "immediate", "residual", "partial", "growth", "detached"):
            api = b.exchange._api
            if mode in ("disk", "disk_reject"):
                from freqtrade.worker import Worker
                original, writes, replies = Path.open, [], []
                fail_at = 2 if mode == "disk" else 3

                def fault(path, *args, **kwargs):
                    if path == g.store.path and args == ("r+b",):
                        writes.append(True)
                        if len(writes) >= fail_at:
                            raise OSError(28, "synthetic")
                    return original(path, *args, **kwargs)

                b.process = lambda: replies.append(b.execute_entry(pair, stake, price=10.))
                worker = SimpleNamespace(freqtrade=b)
                with patch.object(Path, "open", fault):
                    Worker._process_running(worker)
                    Worker._process_running(worker)
                assert replies == [False, False] and b.state == State.RUNNING
                assert g.store.unknown and g.status(now) == "continuity"
                assert api.posts == ([] if mode == "disk" else [("limit", 6.25)])
                return
            try:
                assert not b.execute_entry(pair, stake, price=10.)
            except (Interrupted, ExchangeError):
                assert mode not in ("checkpoint", "checkpoint_error")
            posts = [] if mode in ("checkpoint", "checkpoint_error", "preflight") else [("limit", 6.25)]
            assert api.posts == posts and g.active_entries(now) and not Trade.get_open_trades()
            assert not b.execute_entry(pair, stake, price=10.) and api.posts == posts
            now = 102
            row = Exposure(symbol, "long", "0", "0", "0", 0, True, True, True, True)
            if mode in ("new", "halt"):
                live = replace(row, increasing="6.25", local_match=False)
                view = Readback((live,), now, "live", True, False, True)
                assert not b.guard_readback(view, 5)[1] and not api.cancels
                if mode == "halt":
                    assert g.observe(Sample("79", now, "lock", now, (), True), now) == "halt"
                    # 另一合约的条件单不能绑定。只撤回已独立核对的本合约入场。
                    other = "BBBUSDT"
                    stop = dict(symbol="BBB/USDT:USDT", id="9", info=dict(symbol=other))
                    mode_info = api.fetch_position_mode(pair)
                    snapshot = Protection(now, "live", True, api.fetch_margin_mode(pair),
                                          mode_info, (), (), ())
                    local = Local("long", "0", (), snapshot, True, True, True, False)
                    margin = dict(symbol=stop["symbol"], marginMode="isolated",
                                  info=dict(symbol=other, marginType="ISOLATED"))
                    foreign = replace(snapshot, margin=margin, listed=(stop,))
                    zero = dict(common, positionAmt="0", entryPrice="0")
                    view = project(raw_positions=(zero, dict(zero, symbol=other)), positions=(),
                                   ordinary=api.fetch_open_orders(pair), conditional=(stop,),
                                   local={symbol: local, other: replace(local, protection=foreign)},
                                   at=now, reference="live", complete=True, running=True,
                                   stopping=False, now=now, max_age=1)
                    a, b_other = view.exposures
                    assert not view.complete and a == live and not b_other.protection_known
                    for bad in (replace(a, known=False), replace(a, protection_known=False)):
                        # 普通单信息不符不撤。另一条保护信息缺失不能挡住已核实的增险余单。
                        with patch.dict(api.entry, reduceOnly=True):
                            plan, _ = b.guard_readback(replace(view, exposures=(bad, b_other)), 5)
                        assert not plan.flat and not api.cancels
                        assert not b.execute_entry(pair, stake, price=10.) and api.posts == posts
                else:
                    now += 5
                    view = replace(view, at=now)
                    # 未成交原单的撤销只认原号和原条款，不要求新策略已绑定。
                    b._entry_binding = None
                    b.strategy.stoploss = -.05
                api.entry["clientOrderId"] = "misbound"
                b.guard_readback(view, 5)
                assert not api.cancels
                api.entry["clientOrderId"] = cid
                if mode == "halt":
                    view = replace(view, exposures=(replace(a, protection_known=False), b_other))
                plan, attempts = b.guard_readback(view, 5)
                assert not plan.flat and api.cancels == 1 and g.active_entries(now), attempts
                assert b.guard_readback(view, 5)[1] == ((symbol, "cancel_increasing", "requested"),)
                assert api.cancels == 2 and g.active_entries(now)
                if mode == "halt":
                    pending = replace(view, exposures=(row, b_other))
                    plan, attempts = b.guard_readback(pending, 5)
                    assert not plan.flat and "未确认" in plan.pending and not attempts
                    assert g.active_entries(now) and not g.first_complete
                    assert not b.execute_entry(pair, stake, price=10.) and api.posts == posts
            now += 1
            cleared = (row, replace(row, symbol=other)) if mode == "halt" else (row,)
            view = Readback(cleared, now, "clear", True, True, True)
            if mode == "new":
                # 原生 FT 已经移除零成交交易。完整 V3 空表或明示零仓都应允许按原号核终态。
                for raw in ((), (dict(common, positionAmt="0", entryPrice="0"),)):
                    with patch.dict(api.entry, clientOrderId="different"):
                        pending = projected(raw)
                        assert not b.guard_readback(pending, 5)[0].flat and g.active_entries(now)
                view = projected(())
                assert view.complete and view.exposures == (row,), view
            if mode not in ("new", "halt"):
                assert not projected((), coherent=False).complete
                current = projected(())
                if mode in HELD:
                    unknown = projected((), known=False)
                    assert not unknown.complete and not unknown.exposures
                    for snapshot in (unknown, current):
                        assert not b.guard_readback(snapshot, 5)[0].flat and g.active_entries(now)
                        assert not b.execute_entry(pair, stake, price=10.) and api.posts == posts
                else:
                    assert current.complete and current.exposures == (row,), current
                    view = current
            # 从持久记录重开，验证仅有明确终态者可释放。
            anchor = g.store.replicate(root / "peer")
            shutil.copytree(root / "engine", root / "restored")
            with Guard(root / "restored") as restored:
                restored.recover(root / "peer", anchor, now)
                assert restored.active_entries(now)
                restored.inspect(view, now, 5)
                assert bool(restored.active_entries(now)) == (mode not in
                    ("checkpoint", "checkpoint_error", "preflight", "margin", "clock", "po", "other",
                     "notional", "step", "tick"))
            b.guard_readback(replace(view, complete=False), 5)
            assert g.active_entries(now)
            b.guard_readback(replace(view, exposures=(replace(row, known=False),)), 5)
            assert g.active_entries(now)
            plan, attempts = b.guard_readback(view, 5)
            if mode in HELD:
                assert g.active_entries(now) and not plan.flat
            else:
                assert not g.active_entries(now) and b.guard_readback(view, 5)[0].flat, attempts
            assert api.posts == posts and not Trade.get_open_trades() and not g.first_complete
            if mode == "halt":
                assert g.status(now) == "halt"
            if mode != "halt" and mode not in HELD:
                assert g.status(now) == "ready"
            return
        with unittest.TestCase().assertRaises(Interrupted):
            b.execute_entry(pair, stake, price=10.)
        assert not b.execute_entry(pair, stake, price=10.) and not Trade.get_open_trades()
        now = 102
        row = Exposure(symbol, "long", "2", "0", "0", 0, True, False, True, True)
        if late or mode in ("partial", "growth", "detached"):
            row = replace(row, increasing="4.25")
        view = Readback((row,), now, "positions", True, False, True)
        if tail == "combined":
            view = combined_view()
        if mode == "trigger" and tail in ("gap", "gapopen", "gaphalt"):
            # 已发出、未落 Trade。权益更新后崩溃，异机留存落后一笔。
            anchor = g.store.replicate(root / "peer")
            stopped = tail == "gaphalt"
            g.observe(Sample("80" if stopped else "99", now, "balance", now, (), True), now)
            shutil.copytree(root / "engine", root / "restored")
            with Guard(root / "restored") as restored:
                restored.recover(root / "peer", anchor, now)
                b._risk_guard = restored
                assert restored.store.unknown and not b._allow_increase()
                assert restored.store.halted is stopped
                if tail != "gap":
                    row = replace(row, increasing="4.25")
                    view = replace(view, exposures=(row,))
                plan, trace = b.guard_readback(view, 5)
                assert not plan.flat and not Trade.get_open_trades()
                assert getattr(api, "reduced", False) and api.posts[-1] == ("market", 2.), trace
                assert symbol in restored.store.pending(now) and not b._allow_increase()
                if tail != "gap":
                    assert api.cancels == 1 and api.entry["status"] == "PARTIALLY_FILLED", trace
                    # 撤单回报未明，后续读回仓位已空但尚有原单余量。
                    now += 1
                    view = replace(view, at=now, exposures=(replace(row, position="0"),))
                    for bad in (dict(clientOrderId="foreign"), dict(reduceOnly=True), dict(side="SELL")):
                        with patch.dict(api.entry, bad):
                            assert not b.guard_readback(view, 5)[0].flat and api.cancels == 1
                    plan, trace = b.guard_readback(view, 5)
                    assert not plan.flat and api.cancels == 2 and api.entry["status"] == "CANCELED", trace
                    assert symbol in restored.store.pending(now) and not b._allow_increase()
                    now += 1
                    end = replace(view, at=now, local_match=True,
                                  exposures=(replace(row, position="0", increasing="0", local_match=True),))
                    assert b.guard_readback(end, 5)[0].flat and not restored.store.pending(now)
                    assert restored.store.halted is stopped and not b._allow_increase()
            return
        if mode == "trigger" and tail in ("orphan", "orphanhalt"):
            # 账本连续但策略已换版，原仓未能接管。退出后余单已经部分成交。
            b.strategy.stoploss = -.05
            if tail == "orphanhalt":
                assert g.observe(Sample("80", now, "halt", now, (), True), now) == "halt"
            row = replace(row, increasing="4.25")
            view = replace(view, exposures=(row,))
            if tail == "orphan":
                assert not b.guard_readback(view, 5)[0].flat
                now += 6
            plan, trace = b.guard_readback(replace(view, at=now), 5)
            assert not g.store.unknown and not Trade.get_open_trades() and not plan.flat
            assert api.reduced and api.posts[-1] == ("market", 2.), trace
            assert api.cancels == 1 and api.entry["status"] == "PARTIALLY_FILLED", trace
            now += 1
            flat = replace(row, position="0")
            view = replace(view, exposures=(flat,), at=now)
            for bad in (dict(clientOrderId="ms" + "1"*32), dict(reduceOnly=True), dict(side="SELL"),
                        dict(executedQty="6.25"), dict(symbol="BBBUSDT")):
                with patch.dict(api.entry, bad):
                    assert not b.guard_readback(view, 5)[0].flat and api.cancels == 1
            plan, trace = b.guard_readback(view, 5)
            assert api.cancels == 2 and api.entry["status"] == "CANCELED", trace
            assert not plan.flat and g.active_entries(now)
            return
        if mode == "trigger" and tail in ("recover", "open"):
            # 首次未能接管。逾期后的明示残仓仍须认领并只减，未成交余单独立撤销。
            api = b.exchange._api
            if tail == "open":
                row = replace(row, increasing="4.25")
                view = replace(view, exposures=(row,))
            api.level = 2
            first, trace = b.guard_readback(view, 5)
            assert not first.flat and not Trade.get_open_trades() and not api.cancels
            api.level = 1
            now = 108
            plan, trace = b.guard_readback(replace(view, at=now), 5)
            trade, = Trade.get_open_trades()
            assert trade.enter_tag == cid and trade.amount == 2, trace
            assert getattr(api, "reduced", False) and api.posts[-1] == ("market", 2.), trace
            assert api.cancels == int(tail == "open") and not plan.flat and symbol in plan.pending, trace
            assert symbol in g.store.pending(now)
            return
        partial = replace(view, complete=False) if mode == "order" else view
        if mode == "growth":
            api = b.exchange._api
            positions = tuple(b.exchange.fetch_positions(pair))
            raw = tuple(p["info"] for p in positions)
            # 空表只能投影本机零仓。原单实有部分成交，不能核销或重开。
            empty = projected(())
            assert not b.guard_readback(empty, 5)[0].flat and g.active_entries(now)
            assert not b.execute_entry(pair, stake, price=10.) and len(api.posts) == 1
            assert not projected(raw, positions, coherent=False).exposures
            partial = projected(raw, positions, api.fetch_open_orders(pair))
            assert partial.exposures == (row,), partial
        plan, result = b.guard_readback(partial, 5)
        assert not plan.flat
        if mode in STOP_ERRORS:
            t, = Trade.get_open_trades()
            api = b.exchange._api
            first = g.pending_stop(symbol)["cid"]
            before = len(api.posts)
            assert before == (1 if mode == "stop_unsent" else 2)
            assert not t.open_sl_orders and not b.create_stoploss_order(t, 9.8)
            if before == 2:
                assert first == api.rejected
            verified = replace(row, local_match=True)
            checked = Readback((verified,), now, "after", True, True, True)
            if mode == "lost_filled":
                now = 104
                api.stop.update(algoStatus="FINISHED", triggerTime=103000, updateTime=104000,
                                actualQty="2", actualOrderId="3")
                api.exit = dict(common, orderId=3, clientOrderId="exec", status="FILLED", type="MARKET",
                                side="SELL", reduceOnly=True, avgPrice="9.75", cumQuote="19.5", time=103000,
                                updateTime=104000, origQty="2", executedQty="2")
                empty = Readback((), now, "gap", False, False, True)
                api.exit["reduceOnly"] = False
                b.guard_readback(empty, 5)
                assert t.is_open and not Order.order_by_id("2", pair)
                api.exit["reduceOnly"] = True
                _, trace = b.guard_readback(empty, 5)
                assert not t.is_open and t.get_custom_data(key="ms-stop:2") == "3", trace
                assert len(api.posts) == before and g.pending_stop(symbol)
                return
            if mode == "lost_ack":
                now += 1
                missing = combined_view()
                assert not missing.exposures[0].protection_known
                api.stop["clientAlgoId"] = "foreign"
                b.guard_readback(with_peer(missing), 5)
                assert not t.open_sl_orders
                api.stop["clientAlgoId"] = first
                b.guard_readback(with_peer(missing), 5)
                sl, = t.open_sl_orders
                assert sl.ft_order_tag == first and sl.order_id == "2" and g.pending_stop(symbol)
                now += 1
                fresh = combined_view()
                assert fresh.exposures[0].protective == "2"
                b.guard_readback(fresh, 5)
                assert not g.pending_stop(symbol) and len(api.posts) == before
                return
            b.guard_readback(checked, 5)
            now += 1
            checked = replace(checked, at=now)
            for bad in (replace(checked, exposures=(replace(verified, local_match=False),)),
                        replace(checked, exposures=(replace(verified, protection_known=False),)),
                        replace(checked, exposures=(replace(verified, known=False),))):
                b.guard_readback(bad, 5)
            assert g.pending_stop(symbol)["cid"] == first and len(api.posts) == before
            plan, result = b.guard_readback(with_peer(checked), 5)
            assert not plan.flat and "未确认" in plan.pending
            b.guard_readback(with_peer(checked), 5)
            if mode in ("stop_retry", "stop_missing", "repeated"):
                if mode != "repeated":
                    assert g.pending_stop(symbol)["cid"] == first and len(api.posts) == before
                else:
                    assert g.pending_stop(symbol)["cid"] != first and len(api.posts) == before + 1
                now = 108
                assert not b.guard_readback(checked, 5)[0].flat and not hasattr(api, "reduced")
                plan, trace = b.guard_readback(with_peer(replace(checked, at=now)), 5)
                assert getattr(api, "reduced", False) and api.posts[-1] == ("market", 2.), (plan, trace)
                assert not plan.flat and g.pending_stop(symbol)
                return
            assert result[0][-1] == "requested", result
            assert len(api.posts) == before + 1 and api.posts[-1] == ("stop_market", 2.)
            assert first != g.pending_stop(symbol)["cid"] == api.stop["clientAlgoId"]
            assert len(t.open_sl_orders) == 1 and t.open_sl_orders[0].amount == 2
            return
        assert result[0][-1] == "requested", result
        t, = Trade.get_open_trades()
        sl, = t.open_sl_orders
        assert t.enter_tag == cid and t.amount == sl.amount == 2
        b.guard_readback(combined_view() if tail == "combined" else view, 5)
        api = b.exchange._api
        assert api.posts == [("limit", 6.25), ("stop_market", 2)]
        if mode == "growth":
            stops = api.fetch_open_orders(pair, {"stop": True})
            link = Stop(sl.order_id, sl.ft_order_tag, "2", "9.8", "MARK_PRICE")
            detail = (b.exchange.fetch_stoploss_order(sl.order_id, pair),)

            def after(saved=link):
                return projected(raw, positions, api.fetch_open_orders(pair), stops, (saved,), detail).exposures[0]

            assert after() == replace(row, local_match=True, protective="2")
            for key, wrong in (("clientOrderId", "other"), ("price", "11"), ("executedQty", "1")):
                correct = api.entry[key]
                api.entry[key] = wrong
                assert not after().local_match
                api.entry[key] = correct
            assert not after(replace(link, client_id="other")).protection_known
        if late:
            now = 103
            assert g.observe(Sample("80", now, "halt", now, (), True), now) == "halt"
            if tail in ("rush", "cut"):
                # 独立读回先于 FT 轮询。原单累计增加，同一轮全停撤平。
                q, remaining = ("6.25", "0") if tail == "rush" else ("4", "2.25")
                api.entry.update(status="FILLED" if tail == "rush" else "PARTIALLY_FILLED",
                                 executedQty=q, cumQuote=str(Decimal(q)*10), updateTime=103000)
                full = replace(row, local_match=False, position=q, increasing=remaining, protective="2")
                _, trace = b.guard_readback(Readback((full,), now, "before-poll", True, True, True), 5)
                assert not t.is_open and api.posts[-1] == ("market", float(q)), (trace, api.posts)
                assert t.open_orders_ids == ["1"] and t.orders[0].filled == 2
                assert api.entry["status"] in ("FILLED", "CANCELED")
                save()
                return
            if tail == "grown":
                api.entry.update(status="FILLED", executedQty="6.25", cumQuote="62.5", updateTime=103000)
                b.update_trade_state(t, "1", api.parse_order(api.entry, market), send_msg=False)
                assert t.amount == 6.25 and sl.ft_is_open and g.active_entries(now)[0].filled == "2"
                full = replace(row, local_match=True, position="6.25", increasing="0", protective="2")
                _, trace = b.guard_readback(Readback((full,), now, "full", True, True, True), 5)
                assert not t.is_open and api.posts[-1] == ("market", 6.25), trace
                assert g.active_entries(now)[0].filled == "2" and not Order.get_open_orders()
                save()
                return
            covered = (combined_view() if tail == "combined" else
                       Readback((replace(row, local_match=True, protective="2"),), now, "covered", True, True, True))
            assert covered.complete and covered.exposures[0].protective == "2"
            plan, trace = b.guard_readback(covered, 5)
            assert not plan.flat and api.cancels == 1 and not t.is_open and t.open_orders_ids == ["1"], trace
            assert api.posts[-1] == ("market", 2)
            if tail == "combined":
                assert t.open_sl_orders == [sl] and api.stop_cancels == ["2"] and api.stop["algoStatus"] == "NEW"
                if open_entry:
                    assert api.entry["status"] == "PARTIALLY_FILLED" and api.entry["executedQty"] == "2"
                    api.entry.update(executedQty="3", cumQuote="30", updateTime=104000)
                else:
                    assert api.entry["status"] == terminal
                assert api.entry["executedQty"] == str(2 + residual) and t.orders[0].filled == 2
                save()
                return
            if tail == "residual":
                assert t.open_sl_orders == [sl] and api.entry["status"] == "CANCELED"

                def after_exit(omitted=False):
                    rows = () if omitted else (dict(common, positionAmt="0", entryPrice="0"),)
                    listed = tuple(api.fetch_open_orders(pair, {"stop": True}))
                    return projected(rows, stops=listed)

                now += 1
                view = after_exit()
                assert after_exit(omitted=True) == view
                assert view.complete and not view.exposures[0].local_match
                assert view.exposures[0].other_orders == 1
                client = api.stop["clientAlgoId"]
                api.stop["clientAlgoId"] = "foreign"
                assert not b.guard_readback(view, 5)[0].flat and api.stop_cancels == ["2"]
                api.stop["clientAlgoId"] = client
                plan, trace = b.guard_readback(view, 5)
                assert not plan.flat and not t.open_sl_orders and api.stop_cancels == ["2", "2"], trace
                assert t.open_orders_ids == ["1"]
                now += 1
                assert not b.guard_readback(after_exit(), 5)[0].flat and not t.open_orders_ids
                now += 1
                b.guard_readback(after_exit(), 5)
                assert b.guard_readback(after_exit(), 5)[0].flat and g.status(now) == "halt"
                assert len(api.posts) == 3
                return
            assert not t.open_sl_orders
            save()
            return
        api.exit = dict(common, orderId=3, clientOrderId="exec", status="FILLED", type="MARKET",
                        side="SELL", reduceOnly=True, avgPrice="9.75", cumQuote="19.5", time=103000,
                        updateTime=104000, origQty="2", executedQty="2")
        b.strategy.order_filled = lambda **kw: None
        b.strategy.use_custom_stoploss = False
        b.handle_protections = lambda *a: None
        if mode in ("growth", "detached"):
            now = 103
            api.entry.update(executedQty="4", cumQuote="40", updateTime=103000)
            b.update_trade_state(t, "1", api.parse_order(api.entry, market), send_msg=False)
            assert sl.ft_is_open and g.pending_stop(symbol)
            assert t.amount == 2 and t.open_orders[0].filled == 4
            inc = replace(row, position="4", increasing="2.25", local_match=False, protective="2")
            other = Readback((inc,), now, "increase", True, True, True)
            if mode == "detached":
                api.stop.update(algoStatus="CANCELED")
                b.update_trade_state(t, "2", b.exchange.fetch_stoploss_order("2", pair), stoploss_order=True)
                other = replace(other, exposures=(replace(inc, protective="0"),))
            tag = api.stop["clientAlgoId"]
            api.stop["clientAlgoId"] = "wrong"
            other = with_peer(other)
            b.guard_readback(other, 5)
            assert not api.stop_cancels and len(api.posts) == 2 and g.pending_stop(symbol)
            api.stop["clientAlgoId"] = tag
            if mode == "growth":
                b.guard_readback(other, 5)
                assert api.stop_cancels == ["2"] and sl.ft_is_open and len(api.posts) == 2 and g.pending_stop(symbol)
            _, first = b.guard_readback(other, 5)
            assert api.posts[-1] == ("stop_market", 4), (first, t.amount, api.posts)
            assert [o.amount for o in t.open_sl_orders] == [4]
            assert t.amount == 4 and g.active_entries(now)[0].filled == "4"
            now = 104
            api.entry.update(status="FILLED", executedQty="6.25", cumQuote="62.5", updateTime=104000)
            b.update_trade_state(t, "1", api.parse_order(api.entry, market), send_msg=False)
            full = replace(inc, increasing="0", position="6.25", protective="4", local_match=True)
            _, second = b.guard_readback(Readback((full,), now, "full", True, True, True), 5)
            assert [o.amount for o in t.open_sl_orders] == [6.25], (second, api.posts)
            assert g.pending_stop(symbol)["qty"] == "6.25" and g.active_entries(now)[0].filled == "6.25"
            assert api.posts == [("limit", 6.25), ("stop_market", 2), ("stop_market", 4), ("stop_market", 6.25)]
            return
        if mode == "partial" and tail:
            now = 103
            prior = replace(row,local_match=True,protective="2")
            if not early:
                b.guard_readback(Readback((prior,),now,"cover",True,True,True),60)
            assert bool(g.pending_stop(symbol)) == early
            now = 104
            api.stop.update(algoStatus="FINISHED", triggerTime=103000, updateTime=104000,
                            actualQty="2", actualOrderId="3")
            b.update_trade_state(t, "2", b.exchange.fetch_stoploss_order("2", pair),
                                 stoploss_order=True, send_msg=False)
            api.finished = api.stop.copy()
            assert not t.is_open and t.open_orders_ids == ["1"]
            assert t.fee_close_currency == "USDT" and t.fee_close_cost == .0078
            now = 105
            api.entry.update(executedQty="4", cumQuote="40", updateTime=105000)
            second = replace(row, increasing="2.25")
            _, trace = b.guard_readback(Readback((second,),now,"reopen",True,False,True),60)
            assert t.is_open and t.amount == 2 and len(t.open_sl_orders) == 1, (trace, t.amount, api.posts)
            assert t.fee_open_currency is None and g.active_entries(now)[0].filled == "4"
            now = 106
            api.entry.update(executedQty="5", cumQuote="50", updateTime=106000)
            b.update_trade_state(t, "1", api.parse_order(api.entry, market), send_msg=False)
            assert t.amount == 2 and t.open_orders[0].filled == 5
            protective="2"
            if tail == "gone":
                api.stop["algoStatus"]="CANCELED"
                b.update_trade_state(t,"13",b.exchange.fetch_stoploss_order("13",pair),
                                     stoploss_order=True,send_msg=False)
                protective="0"
            live = replace(row,position="3",increasing="1.25",protective=protective)
            updated = Readback((live,),now,"growth",True,False,True)
            api.exit["reduceOnly"] = False
            b.guard_readback(updated,60)
            assert not api.stop_cancels and t.amount == 2 and g.active_entries(now)[0].filled=="4"
            api.exit["reduceOnly"] = True
            _, trace = b.guard_readback(updated,60)
            assert [o.amount for o in t.open_sl_orders]==[3], (trace, t.amount,api.posts)
            assert t.amount==3 and g.active_entries(now)[0].filled=="5" and t.open_orders_ids==["1"]
            assert g.pending_stop(symbol)["qty"]=="3" and t.fee_close_cost==.0078 and not t.fee_open_currency
            assert api.stop_cancels == (["13"] if tail=="active" else [])
            now = 107
            pending = g.pending_stop(symbol)
            third, = t.open_sl_orders
            snapshot = Protection(now, "confirmed", True, api.fetch_margin_mode(pair), api.fetch_position_mode(pair),
                                  (Stop(third.order_id,pending["cid"],pending["qty"],pending["price"],"MARK_PRICE"),),
                                  tuple(api.fetch_open_orders(pair, {"stop": True})),
                                  (b.exchange.fetch_stoploss_order(third.order_id, pair),))
            confirmed, state = check_protection(replace(live,local_match=True), snapshot, now=now,max_age=1)
            assert state=="covered" and confirmed.protective=="3"
            plan, _ = b.guard_readback(Readback((confirmed,),now,"confirmed",True,True,True),60)
            assert not plan.flat and not g.pending_stop(symbol) and not g.first_complete
            assert api.posts == [("limit",6.25),("stop_market",2),("stop_market",2),("stop_market",3)]
            print("止损执行后重开，入场 5 减止损 2，原生保护 3 已复核，原单余 1.25，原止损费 0.0078 保留，入场费未提前结转",tail)
            return
        if mode == "partial":
            # 先核准首次保护，原单后续成交和旧止损执行都由原生 FT 更新。
            now = 103
            covered = replace(row, local_match=True, protective="2")
            if not early:
                b.guard_readback(Readback((covered,), now, "covered", True, True, True), 5)
            assert bool(g.pending_stop(symbol)) == early
            api.entry.update(status="FILLED", executedQty="6.25", cumQuote="62.5", updateTime=103000)
            b.update_trade_state(t, "1", api.parse_order(api.entry, market), send_msg=False)
            assert t.amount == 6.25 and sl.ft_is_open
            now = 104
            api.stop.update(algoStatus="FINISHED", triggerTime=103000, updateTime=104000,
                            actualQty="2", actualOrderId="3")
            b.update_trade_state(t, "2", b.exchange.fetch_stoploss_order("2", pair),
                                 stoploss_order=True, send_msg=False)
            assert t.is_open and t.amount == 4.25 and not t.open_sl_orders
            assert g.active_entries(now)[0].filled == "2" and not b.create_stoploss_order(t, 9.8)
            gap = replace(row, position="4.25", increasing="0", local_match=True)
            current = Readback((gap,), now, "remaining", True, True, True)
            if early:
                # 覆盖回执尚未到达。只从持久层重读执行号和原请求。
                Trade.commit()
                Trade.session.remove()
                t = Order.order_by_id("1", pair).trade
                assert t.get_custom_data(key="ms-stop:2") == "3"
                anchor = g.store.replicate(root / "peer")
                shutil.copytree(root / "engine", root / "restored")
                with Guard(root / "restored") as restored:
                    restored.recover(root / "peer", anchor, now)
                    assert restored.pending_stop(symbol) == g.pending_stop(symbol)
                current = with_peer(current)
            api.missing = True
            b.guard_readback(current, 5)
            api.missing = False
            b.guard_readback(replace(current, exposures=(replace(gap, local_match=False),)), 5)
            for key, wrong in (("reduceOnly", False), ("cumQuote", "18")):
                old = api.exit[key]
                api.exit[key] = wrong
                b.guard_readback(current, 5)
                api.exit[key] = old
                assert not t.open_sl_orders and bool(g.pending_stop(symbol)) == early and len(api.posts) == 2
            assert g.active_entries(now)[0].filled == "2"
            plan, attempts = b.guard_readback(current, 5)
            assert attempts == ((symbol, "restore_protection", "requested"),), (attempts, t.amount, api.posts)
            if early:
                assert "未确认" in plan.pending
            assert not plan.flat and g.active_entries(now)[0].filled == "6.25" and not g.first_complete
            b.guard_readback(current, 5)
            assert g.pending_stop(symbol)["qty"] == "4.25" and t.amount == 4.25
            assert [o.amount for o in t.open_sl_orders] == [4.25]
            assert api.posts == [("limit", 6.25), ("stop_market", 2), ("stop_market", 4.25)]
            return
        if mode == "immediate":
            # 接管和退出间没有原生补费轮次。
            assert t.fee_open_currency is None
        else:
            b.update_trade_state(t, "1", api.parse_order(api.entry, market), send_msg=False)
            assert t.fee_open_currency == "USDT" and t.fee_open_cost == .008
        now = 103
        proof = Protection(now, "covered", True,
                           dict(symbol=pair, marginMode="isolated", info=dict(common, marginType="ISOLATED")),
                           dict(hedged=False, info=dict(dualSidePosition=False)),
                           (Stop(sl.order_id, sl.ft_order_tag, "2", "9.8", "MARK_PRICE"),),
                           tuple(api.fetch_open_orders(pair, {"stop": True})),
                           (b.exchange.fetch_stoploss_order(sl.order_id, pair),))
        covered, state = check_protection(replace(row, local_match=True), proof, now=now, max_age=1)
        assert state == "covered"
        if mode in ("order", "stop") or normal:
            b.guard_readback(Readback((covered,), now, "covered", True, True, True), 5)
        else:
            assert g.observe(Sample("80", now, "halt", now, (), True), now) == "halt"
        triggered = mode in ("stop", "immediate")
        if tail == "clock":
            po = dict(common, orderId=90, clientOrderId="clock90", price="10.2", type="LIMIT",
                      status="NEW", side="SELL", origQty="2", executedQty="0", reduceOnly=True,
                      avgPrice="0", cumQuote="0", timeInForce="GTX", time=102000, updateTime=103000)
            active = api.parse_order(po.copy(), market)
            exit_order = Order.parse_from_ccxt_object(active, pair, "sell")
            t.orders.append(exit_order)
            Trade.commit()
        if triggered:
            api.stop.update(algoStatus="FINISHED", triggerTime=103000, updateTime=104000, actualQty="2")
            with unittest.TestCase().assertRaises(ExchangeError):
                b.exchange.fetch_stoploss_order(sl.order_id, pair)
            assert sl.ft_is_open and t.is_open
            api.stop["actualOrderId"] = "3"
            report = b.exchange.fetch_stoploss_order(sl.order_id, pair)
            assert report["id"] == "2" and report["id_stop"] == "3"
            b.update_trade_state(t, "2", report, stoploss_order=True, send_msg=False)
        else:
            if mode != "residual":
                api.stop.update(algoStatus="CANCELED")
                b.update_trade_state(t, "2", b.exchange.fetch_stoploss_order("2", pair), stoploss_order=True)
            report = b.exchange.fetch_order("3", pair)
            t.orders.append(Order.parse_from_ccxt_object(report, pair, "sell"))
            b.update_trade_state(t, "3", report, send_msg=False)
        assert not t.is_open and t.fee_close_currency == "USDT" and t.fee_close_cost == .0037 + .0041 != .0078
        if tail == "clock":
            # 定时只减单仍挂，保护先成交。原生主循环不再轮询已平 Trade。
            assert t.open_orders_ids == ["90"] and not Trade.get_open_trades()
            now = 105
            raw = (dict(common, positionAmt="0", entryPrice="0"),)
            with patch.object(g, "active_entries", side_effect=Unproven("暂不可用")):
                limited = projected(raw, ordinary=(active,))
            assert not limited.complete and limited.exposures[0].other_orders == 1
            stale = projected(raw, ordinary=(active,))
            assert stale.exposures[0].other_orders == 1
            with patch.object(api, "fetch_order", return_value=active), \
                    patch.object(api, "cancel_order", side_effect=Interrupted) as cancel:
                assert not b.guard_readback(stale, 5)[0].flat and exit_order.ft_is_open
                assert cancel.call_count == 1 and cancel.call_args.args[:2] == ("90", pair)
            now += 1
            # 原号消失，错误方向、非只减、错误原号、额外成交等均不能据以清账。
            for bad in (dict(side="BUY"), dict(reduceOnly=False), dict(orderId=99),
                        dict(price="10.1"), dict(executedQty="1", avgPrice="10.2", cumQuote="10.2"),
                        dict(origQty="3")):
                detail = api.parse_order(dict(po, status="CANCELED", **bad), market)
                with patch.object(api, "fetch_order", return_value=detail):
                    assert not b.guard_readback(projected(()), 5)[0].flat and exit_order.ft_is_open
            now += 1
            detail = api.parse_order(dict(po, status="EXPIRED", updateTime=106000), market)
            with patch.object(api, "fetch_order", return_value=detail):
                assert not b.guard_readback(projected(()), 5)[0].flat
            Trade.session.expire_all()
            assert not Order.get_open_orders() and not t.is_open and exit_order.status == "expired"
            now += 1
            assert not b.guard_readback(projected(()), 5)[0].flat
            now += 1
            assert b.guard_readback(projected(()), 5)[0].flat and not g.first_complete
            return
        now = 105
        if mode == "stop" and tail == "lag":
            assert symbol not in g.store.pending(now)
            assert g.observe(Sample("80", now, "halt", now, (), True), now) == "halt"
            before = projected(())
            now += 1  # 读回跨秒，持久待办登记晚于仓单采样。
            pending, outcome = b.guard_readback(before, 5)
            assert not pending.flat and outcome == ((symbol, "confirm_empty", "verified"),), outcome
            assert not g.active_entries(now) and symbol in g.store.pending(now)
            now += 1
            after = projected(())
            assert b.guard_readback(after, 5)[0].flat and g.store.halted, after
            assert not g.store.pending(now) and not g.first_complete
            return
        zero = replace(row, position="0", local_match=True)
        final = Readback((zero,), now, "clear", True, True, True)
        if mode == "residual":
            assert sl.ft_is_open and api.stop_cancels == ["2"]
            raw = (dict(common, positionAmt="0", entryPrice="0"),)
            assert not Trade.get_open_trades() and Order.get_open_orders() == [sl]
            if tail != "unknown":
                with patch.object(g, "active_entries", side_effect=Unproven("合成暂不可用")):
                    limited = projected(raw, stops=proof.listed, prior=proof.local, details=proof.details)
                assert limited.running and not limited.complete and limited.exposures[0].other_orders == 1, limited
                leftover = projected(raw, stops=proof.listed, prior=proof.local, details=proof.details)
                assert leftover.exposures[0].other_orders == 1 and leftover.exposures[0].local_match, leftover
            if tail == "unknown":
                assert api.stop["algoStatus"] == "CANCELED"
            tag = api.stop["clientAlgoId"]
            if tail != "unknown":
                api.stop["clientAlgoId"] = "wrong"
                assert not b.guard_readback(leftover, 5)[0].flat and api.stop_cancels == ["2"]
                api.stop["clientAlgoId"] = tag
                plan, sent = b.guard_readback(leftover, 5)
                assert not plan.flat and sent[0][:2] == (symbol, "clear_residual_orders"), sent
                assert sent[0][2] == ("ExchangeError" if tail == "error" else "requested"), sent
            if tail:
                assert sl.ft_is_open and api.stop["algoStatus"] == "CANCELED"
                now += 1
                with patch.object(g, "active_entries", side_effect=Unproven("合成暂不可用")):
                    stale = projected((), prior=proof.local)
                assert stale.running and not stale.exposures, stale
                assert not stale.complete
                api.stop["clientAlgoId"] = "wrong"
                assert not b.guard_readback(stale, 5)[0].flat and sl.ft_is_open
                api.stop["clientAlgoId"] = tag
                assert not b.guard_readback(stale, 5)[0].flat and not sl.ft_is_open
            assert api.stop_cancels == ["2"] * (1 if tail == "unknown" else 2) and not sl.ft_is_open
            if normal:
                assert not g.store.halted and not Order.get_open_orders()
                return
            now += 1
            final = projected(())
            assert final.complete and final.exposures[0].local_match
        if mode in ("immediate", "residual"):
            for bad in (replace(final, complete=False), replace(final, local_match=False),
                        replace(final, exposures=(replace(zero, known=False),)),
                        replace(final, exposures=(replace(zero, protection_known=False),))):
                assert not b.guard_readback(bad, 5)[0].flat and g.pending_stop(symbol)
        if triggered:
            api.stop["actualOrderId"] = "4"
        else:
            api.exit["reduceOnly"] = False
        assert not b.guard_readback(final, 5)[0].flat and g.active_entries(now)
        api.stop["actualOrderId"] = "3"
        api.exit["reduceOnly"] = True
        expected = t.fee_close_cost
        t.fee_close_cost = expected + .00000001
        assert not b.guard_readback(final, 5)[0].flat and g.active_entries(now)
        t.fee_close_cost = expected
        assert b.guard_readback(final, 5)[1] == ((symbol, "confirm_empty", "verified"),)
        if mode == "residual":
            now += 1
            final = projected(())
        assert b.guard_readback(final, 5)[0].flat and not g.first_complete, final
        assert not g.pending_stop(symbol)
        if mode in ("immediate", "residual"):
            assert g.status(now) == "halt"
        assert api.posts == [("limit", 6.25), ("stop_market", 2)]

    PairLocks.timeframe = "15m"
    if late:
        root = Path.cwd()
        assert root == Path.home().resolve() and root.name.startswith("late-probe-")
        init_db("sqlite:///" + str(root / "native.sqlite"))
        with Guard(root / "engine") as guard:
            exercise(guard, root)
        sys.exit(0)
    init_db("sqlite://")
    with tempfile.TemporaryDirectory() as work, Guard(Path(work) / "engine") as guard:
        exercise(guard, Path(work))
