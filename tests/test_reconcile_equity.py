"""离线逐笔权益与划转核对。"""
from unittest import TestCase
from unittest.mock import Mock

from ops.reconcile.equity import collect_equity
from ops.risk.nav import Nav, Policy, Transfer, Unavailable, Unproven


class EquityTest(TestCase):
    def test_balance_before_continuity_is_observation_only(self):
        api = Mock()
        api.fapiPrivateGetAccountConfig.return_value = dict(multiAssetsMargin=False, dualSidePosition=False)
        api.fapiPrivateV3GetAccount.return_value = dict(totalWalletBalance="125",
                                                       totalUnrealizedProfit="-25", totalMarginBalance="100")
        frame = collect_equity(api, None, max_window_ms=3000, limit=3, clock=lambda: 100000000000)
        self.assertEqual((frame.total, frame.wallet, frame.unrealized), ("100", "125", "-25"))
        self.assertIsNone(frame.booked)
        self.assertIsNone(frame.sample(at_ms=100000, through_ms=100000, reference="now", complete=True))
        api.fapiPrivateGetIncome.assert_not_called()

    def test_sample_requires_time_and_full_ledger(self):
        api = Mock()
        api.fapiPrivateGetAccountConfig.return_value = dict(multiAssetsMargin=False, dualSidePosition=False)
        api.fapiPrivateV3GetAccount.return_value = dict(totalWalletBalance="125",
                                                       totalUnrealizedProfit="-25", totalMarginBalance="100")
        move = dict(incomeType="TRANSFER", income="25", tranId=7, time=99020, asset="USDT")
        fee = dict(incomeType="COMMISSION", income="-1", tranId=7, time=99050, asset="USDT")
        prior = Nav("100", "1", "1", False, 98, "prior", ())

        def collect(rows):
            api.fapiPrivateGetIncome.return_value = rows
            return collect_equity(api, prior, max_window_ms=3000, limit=3, clock=lambda: 100000000000)

        for bad in ([move, move], [move, fee, fee], [dict(move, asset="OTHER")], {"code": -1}):
            with self.assertRaises(Unavailable):
                collect(bad)
        evidence = dict(at_ms=100000, through_ms=100000, reference="now", complete=True)
        assert collect([dict(move, time=100000)]).sample(**evidence) is None
        frame = collect([move, fee])
        self.assertIsNone(frame.sample(**dict(evidence, complete=False)))
        self.assertIsNone(frame.sample(**dict(evidence, through_ms=99999)))
        with self.assertRaises(Unproven):
            prior.update(frame.sample(**evidence), 100, Policy(3, "0"))
        flow = Transfer(1, "7", 99, "25", "100", 99, "before", "0", "before")
        sample = frame.sample(proofs=(flow,), **evidence)
        self.assertEqual(sample.equity, "100")
        self.assertEqual(prior.update(sample, 100, Policy(3, "0")).value, "4/5")
