"""临时 SQLite 和内存终点，原生 FT 入口、止损执行号与逐笔费用。"""
import subprocess
import sys
import tempfile
import unittest
from dataclasses import fields, replace
from pathlib import Path
from threading import Lock
from types import SimpleNamespace


class AdapterTest(unittest.TestCase):
    def test_stop_execution(self):
        self.run_probe("stop")

    def test_regular_exit(self):
        self.run_probe("order")

    def run_probe(self, mode):
        with tempfile.TemporaryDirectory() as d:
            subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), mode],
                           cwd=d, env={"HOME": d, "TMPDIR": d, "PATH": "/usr/bin:/bin"}, check=True,
                           timeout=60, capture_output=True)


if __name__ == "__main__":
    if sys.argv[1:] not in (["order"], ["stop"]):
        unittest.main()
    if not __debug__:
        raise RuntimeError("需要启用断言")

    def offline(event, args):
        if event.startswith(("socket.", "subprocess.", "os.system")):
            raise PermissionError(event)

    sys.addaudithook(offline)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

    import ccxt
    from freqtrade.enums import MarginMode, PriceType, State, TradingMode
    from freqtrade.exceptions import ExchangeError
    from freqtrade.exchange import Exchange
    from freqtrade.exchange.binance import Binance
    from freqtrade.persistence import Order, Trade, init_db
    from freqtrade.wallets import Wallets
    from ops.decision import EntryChecks, Intent, limit_size
    from ops.risk.ft_exit import GuardExits, ReservedOrders
    from ops.risk.guard import Guard
    from ops.risk.nav import Policy, Sample
    from ops.risk.orders import Checks, Exposure, Minimum, Readback
    from ops.risk.precision_probe import Snapshot
    from ops.risk.protection import Snapshot as Protection, Stop, check_protection

    pair, symbol, cid = "AAA/USDT:USDT", "AAAUSDT", "ms" + "0" * 32
    common = dict(symbol=symbol, positionSide="BOTH")
    market = dict(id=symbol, symbol=pair, linear=True, inverse=False, option=False, spot=False,
                  contractSize=1, contract=True, base="AAA", quote="USDT", type="swap")

    class Interrupted(Exception):
        pass

    class Memory(ccxt.binance):
        def __init__(self):
            self.posts = []
            self.options = {}
            self.currencies_by_id = {}
            self.markets = {pair: market}

        def request(self, *args, **kw):
            raise AssertionError("禁用网络")

        def create_order(self, symbol, type, side, amount, price, params):
            self.posts.append((type, amount))
            if type == "limit":
                assert amount == 6.25 and side == "buy" and params["newClientOrderId"] == cid
                self.entry = dict(common, orderId=1, clientOrderId=cid, price="10", type="LIMIT",
                                  status="CANCELED", side="BUY", origQty="6.25", executedQty="2",
                                  reduceOnly=False, avgPrice="10", cumQuote="20", timeInForce="GTC",
                                  time=100000, updateTime=101000)
                raise Interrupted
            assert type == "stop_market" and amount == 2 and side == "sell"
            assert params["workingType"] == "MARK_PRICE" and params["reduceOnly"] is True
            assert params["stopPrice"] == 9.8
            self.stop = dict(common, algoId=2, clientAlgoId=params["clientAlgoId"], side="SELL",
                             algoType="CONDITIONAL", orderType="STOP_MARKET", triggerPrice="9.8",
                             quantity="2", workingType="MARK_PRICE", priceProtect=False, closePosition=False,
                             algoStatus="NEW", createTime=102000, updateTime=102000, reduceOnly=True)
            return self.parse_order(self.stop, market)

        def fetch_open_orders(self, key, params=None):
            stop = getattr(self, "stop", {})
            if params and params.get("stop") and stop.get("algoStatus") == "NEW":
                return [self.parse_order(stop.copy(), market)]
            return []

        def fetch_order(self, oid, key, params):
            if not oid:
                assert params["origClientOrderId"] == cid
            item = self.stop if params.get("stop") else self.exit if oid == "3" else self.entry
            return self.parse_order(item.copy(), market)

        def fetch_my_trades(self, key, since, params):
            return [self.parse_trade(dict(common, id=o["orderId"], orderId=o["orderId"], qty="2",
                        side=o["side"], time=o["updateTime"], price=o["avgPrice"], quoteQty=o["cumQuote"],
                        commissionAsset="USDT", commission=f), market)
                    for o, f in ((self.entry, "0.008"), (self.exit, "0.0078"))]

    class Boundary(Snapshot):
        margin_mode = MarginMode.ISOLATED
        name = id = "memory"
        precision_mode_price = ccxt.TICK_SIZE
        _ft_has = {**Binance._ft_has, **Binance._ft_has_futures}
        _params = Binance._params
        log_responses = False
        for name_ in """create_order _get_params _amount_to_contracts amount_to_precision _order_needs_price
                price_to_precision get_precision_price create_stoploss _get_stop_params _get_stop_order_type
                _order_contracts_to_amount _log_exchange_response get_option fetch_order fetch_stoploss_order
                get_order_id_conditional get_trades_for_order _trades_contracts_to_amount get_pair_base_currency
                check_order_canceled_empty get_pair_quote_currency extract_cost_curr_rate calculate_fee_rate""".split():
            locals()[name_] = getattr(Exchange, name_)
        order_has_fee = staticmethod(Exchange.order_has_fee)

        def __init__(self):
            super().__init__(pair, ".25", ".25", "60")
            self._config.update(dry_run=False, amount_reserve_percent=.05)
            self.markets[pair].update(market, precision={"amount": .25, "price": .01})
            self._api = Memory()

        def fetch_positions(self, key):
            raw = dict(common, positionAmt="2", updateTime=101000, entryPrice="10")
            return [dict(info=raw, timestamp=101000, symbol=key, side="long", contracts=2.,
                         entryPrice=10., marginMode="isolated", leverage=1, hedged=False, contractSize=1)]

        exchange_has = lambda *a: True
        get_max_leverage = lambda *a: 1
        get_max_pair_stake_amount = lambda *a: 100
        get_fee = lambda *a, **kw: .0005
        get_funding_fees = lambda *a, **kw: 0.
        get_liquidation_price = lambda *a, **kw: None
        _lev_prep = lambda *a, **kw: None

    class Adapter(ReservedOrders, Boundary):
        pass

    def exercise(g, root):
        now = 100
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

        def prepare(name, side, tag):
            cb = SimpleNamespace(custom_entry_price=lambda **kw: 10., leverage=lambda **kw: 1.,
                                 custom_stake_amount=lambda **kw: stake, confirm_trade_entry=lambda **kw: True)
            i = Intent(cid, name, side, replace(rules, freqtrade_min_qty=qty), checks)
            b.strategy = EntryChecks(i, cb)
            b.strategy.stoploss, b.strategy.position_adjustment_enable = -.02, False
            b.strategy.order_types = dict(entry="limit", stoploss_on_exchange=True,
                                          stoploss="market", stoploss_price_type=PriceType.MARK)
            b.strategy.order_time_in_force = {"entry": "GTC"}
            return b.strategy

        prepare(pair, "long", None)
        b.bind_entries(prepare, lambda store: store.replicate(root / "peer"), "GTC")
        assert qty == "6.25"
        stake = 60.
        assert not b.execute_entry(pair, stake, price=10.) and not g.active_entries(now)
        stake = minimum
        with unittest.TestCase().assertRaises(Interrupted):
            b.execute_entry(pair, stake, price=10.)
        assert not b.execute_entry(pair, stake, price=10.) and not Trade.get_open_trades()
        now = 102
        row = Exposure(symbol, "long", "2", "0", "0", 0, True, False, True, True)
        view = Readback((row,), now, "positions", True, False, True)
        _, result = b.guard_readback(view, 5)
        assert result[0][-1] == "requested", result
        t, = Trade.get_open_trades()
        sl, = t.open_sl_orders
        assert t.enter_tag == cid and t.amount == sl.amount == 2
        b.guard_readback(view, 5)
        api = b.exchange._api
        assert api.posts == [("limit", 6.25), ("stop_market", 2)]
        api.exit = dict(common, orderId=3, clientOrderId="exec", status="FILLED", type="MARKET",
                        side="SELL", reduceOnly=True, avgPrice="9.75", cumQuote="19.5", time=103000,
                        updateTime=104000, origQty="2", executedQty="2")
        b.strategy.order_filled = lambda **kw: None
        b.strategy.use_custom_stoploss = False
        b.handle_protections = lambda *a: None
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
        b.guard_readback(Readback((covered,), now, "covered", True, True, True), 5)
        triggered = sys.argv[1:] == ["stop"]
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
            api.stop.update(algoStatus="CANCELED")
            b.update_trade_state(t, "2", b.exchange.fetch_stoploss_order("2", pair), stoploss_order=True)
            report = b.exchange.fetch_order("3", pair)
            t.orders.append(Order.parse_from_ccxt_object(report, pair, "sell"))
            b.update_trade_state(t, "3", report, send_msg=False)
        assert not t.is_open and t.fee_close_currency == "USDT" and t.fee_close_cost == .0078
        now = 105
        zero = replace(row, position="0", local_match=True)
        final = Readback((zero,), now, "clear", True, True, True)
        if triggered:
            api.stop["actualOrderId"] = "4"
        else:
            api.exit["reduceOnly"] = False
        assert not b.guard_readback(final, 5)[0].flat and g.active_entries(now)
        api.stop["actualOrderId"] = "3"
        api.exit["reduceOnly"] = True
        assert b.guard_readback(final, 5)[1] == ((symbol, "confirm_empty", "verified"),)
        assert b.guard_readback(final, 5)[0].flat and not g.first_complete
        assert api.posts == [("limit", 6.25), ("stop_market", 2)]

    init_db("sqlite://")
    with tempfile.TemporaryDirectory() as work, Guard(Path(work) / "engine") as guard:
        exercise(guard, Path(work))
