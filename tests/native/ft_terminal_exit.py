"""原生 SQLite、未结退出与独立合约减险。交易所仅为内存截获。"""
if __name__ == "__main__":
    from dataclasses import replace
    from datetime import UTC, datetime
    from pathlib import Path
    import sys
    from tempfile import TemporaryDirectory
    from threading import Lock
    from types import SimpleNamespace as NS
    from unittest.mock import patch

    if not (__debug__ and sys.flags.isolated and sys.dont_write_bytecode):
        raise RuntimeError("需要 python -I -B")

    def offline(event, args):
        if event.startswith(("socket.", "subprocess.", "os.system")):
            raise PermissionError(event)

    sys.addaudithook(offline)
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    import ccxt
    from freqtrade.persistence import Trade, Order, init_db
    from freqtrade.enums import State, TradingMode, MarginMode
    from freqtrade.exceptions import ExchangeError
    from ops.risk.ft_exit import GuardExits
    from ops.risk.guard import Guard
    from ops.risk.nav import Sample, Policy
    from ops.risk.orders import Exposure, Readback

    init_db("sqlite://")
    trades, rows, posts = {}, [], []
    client = ccxt.binance()
    for i, code in enumerate(("PART", "MISS", "RATE", "SHORT", "OTHER"), 1):
        pair, key = code + "/USDT:USDT", code + "USDT"
        short = code == "SHORT"
        t = Trade(pair=pair, stake_amount=20., amount=2., open_rate=10., open_date=datetime.now(UTC),
                  exchange="binance", trading_mode=TradingMode.FUTURES, leverage=1., is_short=short,
                  fee_open=.0005, fee_close=.0005, fee_open_currency="USDT", is_open=True)
        market = dict(id=key, symbol=pair, linear=True, inverse=False, option=False, spot=False,
                      contractSize=1, contract=True, base=code, quote="USDT", type="swap")
        raw = dict(symbol=key, orderId=i, clientOrderId=str(i), status="NEW", type="MARKET",
                   positionSide="BOTH", side=t.exit_side.upper(), reduceOnly=True, avgPrice="0",
                   cumQuote="0", time=100000, updateTime=100000, origQty="2", executedQty="0")
        if code != "OTHER":
            t.orders.append(Order.parse_from_ccxt_object(client.parse_order(raw.copy(), market), pair, t.exit_side, 2., 10.))
        trades[code] = t
        Trade.session.add(t)
        rows.append(Exposure(key, t.trade_direction, "1.5" if code == "PART" else "2", "0", "0",
                             0, False, False, True, True, protection_known=False))
    Trade.commit()

    class Memory:
        id = "binance"
        get_funding_fees = lambda *a, **kw: 0.
        get_option = lambda *a: False

        def fetch_positions(self, pair, *, params, count):
            assert count == 0 and params == {"symbol": pair.split("/")[0]+"USDT", "maxRetriesOnFailure": 0}
            if pair.startswith("MISS/"):
                return []
            side = "short" if pair.startswith("SHORT/") else "long"
            qty = 1.5 if pair.startswith("PART/") else 2.
            info = dict(symbol=pair.split("/")[0]+"USDT", positionSide="BOTH", entryPrice="10",
                        positionAmt=str(-qty if side == "short" else qty), updateTime=101000)
            return [dict(info=info, symbol=pair, side=side, contracts=qty, contractSize=1,
                         hedged=False, marginMode="isolated", entryPrice=10., timestamp=101000)]

        def get_rate(self, pair, **kwargs):
            if pair.startswith("RATE/"):
                raise ExchangeError("合成报价失败")
            return 10.

        def create_order(self, **kw):
            posts.append((kw["pair"].split("/")[0], kw["side"], kw["amount"], kw["reduceOnly"]))
            raise ExchangeError("合成拒绝")

    def bot(g):
        b = GuardExits.__new__(GuardExits)
        b.state, b.trading_mode, b.margin_mode = State.PAUSED, TradingMode.FUTURES, MarginMode.ISOLATED
        b._exit_lock, b.exchange, b.config = Lock(), Memory(), {}
        b.strategy = NS(order_types={"exit":"market"}, order_time_in_force={"exit":"GTC"},
                        confirm_trade_exit=lambda **kw:False)
        b.rpc = NS(_rpc=NS(_freqtrade=b))
        b.bind_guard(NS(freqtrade=b),g,lambda:102)
        return b

    with TemporaryDirectory() as d, Guard(Path(d) / "guard") as g:
        g.provision(Sample("100", 100, "init", 100, (), True), Policy(60,"0"), 100)
        assert g.observe(Sample("80",102,"loss",102,(),True),102) == "halt"
        b = bot(g)
        plan, trace = b.guard_readback(Readback(tuple(rows),102,"positions",False,False,True),5)
        assert not plan.flat and all(row.symbol in plan.pending for row in rows)
        assert posts == [("PART", "sell", 1.5, True), ("SHORT", "buy", 2., True),
                         ("OTHER", "sell", 2., True)], (posts, trace)
        assert all(trades[k].open_orders for k in ("PART", "MISS", "RATE", "SHORT"))
        assert all(t.is_open and t.amount == 2 for t in trades.values())

    def check_gap(g):
        posts.clear()
        b = bot(g)
        short, other = (replace(r, known=True, local_match=True, protection_known=True)
                        for r in rows[-2:])
        view = Readback((rows[0], replace(short, protective="1"), other), 102, "gap", True, True, True)
        plan, trace = b.guard_readback(view, 5)
        assert g.status(102) == "continuity" and not g.store.halted
        assert plan.tasks == ((short.symbol, "reduce_only_exit"), (other.symbol, "reduce_only_exit")), trace
        assert posts == [("SHORT", "buy", 2., True), ("OTHER", "sell", 2., True)], (posts, trace)
        restored = replace(view, exposures=(replace(short, protective="2"), replace(other, quote=False)))
        assert not b.guard_readback(restored, 5)[0].tasks and len(posts) == 2

    with TemporaryDirectory() as d:
        root, peer = Path(d) / "guard", Path(d) / "peer"
        with Guard(root) as g:
            g.provision(Sample("100", 100, "init", 100, (), True), Policy(60,"0"), 100)
            tip = g.store.replicate(peer)
            with patch("ops.risk.store.os.fsync", side_effect=OSError("演练同步失败")):
                check_gap(g)
        with Guard(root) as g:
            g.recover(peer, tip, 102)
            assert g.nav is None
            check_gap(g)
    print("原生只减残仓，旧单保留待核")
