"""合成只读投影与既有撤平任务的组合测试。"""
from dataclasses import replace
import unittest

from ops.risk.orders import Exposure, Readback, reconcile
from ops.risk.protection import Snapshot, Stop, check_protection


def fixture():
    link = Stop("7", "synthetic", "1.25", "9.8", "MARK_PRICE")
    info = dict(symbol="AAAUSDT", algoId=7, clientAlgoId=link.client_id, algoType="CONDITIONAL",
                orderType="STOP_MARKET", algoStatus="NEW", positionSide="BOTH", side="SELL",
                workingType=link.source, reduceOnly=True, closePosition=False, priceProtect=False,
                quantity=link.quantity, triggerPrice=link.trigger)
    order = dict(info=info, id=link.order_id, clientOrderId=link.client_id, symbol="AAA/USDT:USDT",
                 side="sell", type="market", status="open", reduceOnly=True, filled=0,
                 amount=1.25, remaining=1.25, triggerPrice=9.8, stopPrice=9.8)
    margin = dict(info=dict(symbol=info["symbol"], marginType="ISOLATED"),
                  symbol=order["symbol"], marginMode="isolated")
    mode = dict(info=dict(dualSidePosition=False), hedged=False)
    snap = Snapshot(50, "sim", True, margin, mode, (link,), (order,), (dict(order, info=info.copy()),))
    exposure = Exposure(info["symbol"], "long", "1.25", "0", "90", 0, True, True, True, True)
    return exposure, snap


def verify(e, s):
    return check_protection(e, s, now=51, max_age=1)


def actions(e, halt):
    return reconcile(Readback((e,), 51, "sim", True, e.local_match, True), halted=halt,
                     forced=set(), expected={e.symbol}, now=51, max_age=1)


class TestProtection(unittest.TestCase):
    def test_known(self):
        e, s = fixture()
        self.assertEqual(verify(e, s), (replace(e, protective="1.25"), "covered"))
        more = replace(e, position="2", increasing="0.5")
        row, status = verify(more, s)
        self.assertEqual((status, row.protective), ("insufficient", "1.25"))
        self.assertIn((e.symbol, "restore_protection"), actions(row, False).tasks)
        self.assertIn((e.symbol, "cancel_increasing"), actions(row, True).tasks)

    def test_bad_reads_keep_exit(self):
        e, s = fixture()
        e = replace(e, protection_failed=True)
        for case in (None, replace(s, at=49), replace(s, at=52), replace(s, details=()),
                     replace(s, complete=1), replace(s, listed=s.listed * 2),
                     replace(s, listed=(dict(s.listed[0], status_stop="triggered"),)),
                     replace(s, local=(replace(s.local[0], client_id="foreign"),))):
            row, state = verify(e, case)
            self.assertEqual((state, row.protective, row.known), ("unconfirmed", "0", False))
            for halt in (True, False):
                self.assertIn((e.symbol, "reduce_only_exit"), actions(row, halt).tasks)

    def test_unique_residual_only(self):
        e, s = fixture()
        e = replace(e, position="0")
        row, state = verify(e, s)
        self.assertEqual((state, row.other_orders), ("residual", 1))
        self.assertIn((e.symbol, "clear_residual_orders"), actions(row, True).tasks)
        empty = replace(s, local=(), listed=(), details=())
        self.assertFalse(actions(verify(e, replace(empty, complete=False))[0], True).flat)
        self.assertTrue(actions(verify(e, empty)[0], True).flat)

    def test_raw_status_ambiguity(self):
        for name, value in dict(quantity="1.25000000000000001", algoId=True,
                                reduceOnly=1, actualQty="0.01", triggerTime=1,
                                workingType="CONTRACT_PRICE", priceProtect=True).items():
            e, s = fixture()
            s.details[0]["info"][name] = value
            self.assertEqual(verify(e, s)[1], "unconfirmed", name)


if __name__ == "__main__":
    unittest.main()
