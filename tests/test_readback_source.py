"""只向内存替身读取合成数据，不初始化交易客户端。"""
from dataclasses import replace
import unittest
from unittest.mock import Mock

from ops.reconcile.source import collect
from ops.reconcile.readback import project
from tests.test_readback import inputs, plan


def memory():
    c = Mock(spec=["fapiPrivateV3GetPositionRisk", "fapiPrivateGetOpenOrders",
                   "fapiPrivateGetOpenAlgoOrders", "parse_position_risk", "parse_order"])
    c.fapiPrivateV3GetPositionRisk.return_value = []
    c.fapiPrivateGetOpenOrders.return_value = []
    c.fapiPrivateGetOpenAlgoOrders.return_value = []
    return c


class CurrentTests(unittest.TestCase):
    def test_three_empty_arrays_do_not_prove_consistency(self):
        c = memory()
        batch = collect(c, clock=iter((50_000_000_000, 50_100_000_000)).__next__)
        self.assertEqual(batch.end_ns - batch.start_ns, 100_000_000)
        for getter in (c.fapiPrivateV3GetPositionRisk, c.fapiPrivateGetOpenOrders,
                       c.fapiPrivateGetOpenAlgoOrders):
            getter.assert_called_once_with({"maxRetriesOnFailure": 0})
        a = inputs()
        item = a["local"]["AAAUSDT"]
        cold = replace(item.protection, listed=(), local=(), details=())
        a.update(positions=batch.positions, ordinary=batch.ordinary, conditional=batch.conditional,
                 local={"AAAUSDT": replace(item, quantity="0", orders=(), protection=cold)})
        evidence = dict(targets=frozenset(a["local"]), reference=a["reference"])
        a["raw_positions"] = batch.evidence(**evidence)
        self.assertFalse(plan(project(**a)).flat)
        a["raw_positions"] = batch.evidence(**evidence, coherent=True)
        self.assertTrue(plan(project(**a)).flat)

    def test_filtered_empty_cannot_prove_whole_account(self):
        c = memory()
        batch = collect(c, symbol="AAAUSDT")
        v3 = batch.evidence(targets=frozenset(), reference="read", coherent=True)
        self.assertFalse(v3.unfiltered or v3.coherent)
        c.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="BBBUSDT")]
        with self.assertRaises(ValueError):
            collect(c, symbol="AAAUSDT")

    def test_unexpected_page_error_and_failure_do_not_become_zero(self):
        for bad in (None, {"code": -1}, {"orders": [], "total": 0},
                    [{"symbol": "AAAUSDT", "algoId": 2, "nextCursor": "more"}]):
            with self.subTest(response=bad):
                c = memory()
                c.fapiPrivateGetOpenAlgoOrders.return_value = bad
                with self.assertRaises(ValueError):
                    collect(c)
        c = memory()
        c.fapiPrivateGetOpenOrders.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            collect(c)
        c.fapiPrivateGetOpenOrders.assert_called_once_with({"maxRetriesOnFailure": 0})
        c.fapiPrivateGetOpenAlgoOrders.assert_not_called()

    def test_local_parse_failure_leaves_independent_positions(self):
        c = memory()
        a = dict(symbol="AAAUSDT", positionAmt="1", entryPrice="10")
        c.fapiPrivateV3GetPositionRisk.return_value = [dict(a, symbol="BBBUSDT", entryPrice="?"), a]
        c.parse_position_risk.side_effect = lambda x: dict(info=x, symbol="AAA/USDT:USDT")
        c.fapiPrivateGetOpenOrders.return_value = [dict(symbol="CCCUSDT")]
        c.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="DDDUSDT", algoId=9)]
        c.parse_order.side_effect = ValueError
        batch = collect(c)
        self.assertEqual(batch.invalid, {"BBBUSDT", "CCCUSDT", "DDDUSDT"})
        self.assertEqual([p["info"] for p in batch.positions], [a])
        evidence = batch.evidence(targets=frozenset({"AAAUSDT"}), reference="sample", coherent=True)
        self.assertFalse(evidence.coherent)

    def test_other_quote_never_authorizes_a_complete_account(self):
        c = memory()
        a = dict(symbol="AAAUSDT", positionAmt="2", entryPrice="10")
        b = dict(a, symbol="AAAUSDC")
        c.fapiPrivateV3GetPositionRisk.return_value = [b, a]
        c.fapiPrivateGetOpenOrders.return_value = [dict(symbol="BBBUSDC", orderId=1)]
        c.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="CCCUSDC", algoId=2)]
        batch = collect(c)
        self.assertEqual(batch.raw_positions, (b, a))
        c.parse_position_risk.assert_called_once_with(a)
        c.parse_order.assert_not_called()
        self.assertEqual(batch.invalid, {"AAAUSDC", "BBBUSDC", "CCCUSDC"})
        self.assertFalse(batch.evidence(targets=frozenset({"AAAUSDT"}), reference="sim", coherent=True).coherent)

    def test_unattributed_or_restricted_rows_still_abort_collection(self):
        for bad in ({}, {"symbol": "USDC"}, {"symbol": "?"}, {"symbol": "AAAUSDC", "code": -1003},
                    {"symbol": "AAAUSDT", "code": -1}, {"symbol": "AAAUSDC", "hasMore": True}):
            with self.subTest(row=bad):
                c = memory()
                c.fapiPrivateV3GetPositionRisk.return_value = [bad]
                with self.assertRaises(ValueError):
                    collect(c)
                c.fapiPrivateGetOpenOrders.assert_not_called()
