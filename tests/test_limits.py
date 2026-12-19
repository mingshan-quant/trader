"""完全合成的量化限制边界，不代表任一真实合约的阈值或用户等级。"""
from dataclasses import replace
from fractions import Fraction
import unittest

from ops.risk.limits import Counts, Cycle, Order, preview

A, B = "AAAUSDT", "BBBUSDT"
EMPTY = Counts(0, "0", "0", 0, 0, 0, 0, 0, 0)
ORDER = Order(A, "long", "GTC", "0.1", "100")
CYCLE = Cycle(0, 602, 605, True, "synthetic", "0.01", {A: EMPTY, B: EMPTY},
              {A: "10", B: "11"}, frozenset(), frozenset(), frozenset(), True,
              ((2, 20), (5, 100)))


class LimitTests(unittest.TestCase):
    def test_dust_uses_strict_symbol_notional_and_no_fallback(self):
        result = preview(CYCLE, (ORDER, replace(ORDER, symbol=B)), 603)
        self.assertTrue(result.allowed)
        self.assertEqual(result.metrics[A]["DR"][1], 0)
        self.assertEqual(result.metrics[B]["DR"][1], 1)
        self.assertFalse(preview(replace(CYCLE, dust_limits={}), (ORDER,), 603).allowed)

    def test_n_reprices_every_symbol_even_without_new_order_on_that_symbol(self):
        old = replace(EMPTY, total=8500, quantity="12", executed="0")
        cycle = replace(CYCLE, counts={A: old, B: EMPTY}, working=frozenset({(A, "long")}))
        for level in range(9):
            result = preview(replace(cycle, vip=level), (replace(ORDER, symbol=B),), 603)
            self.assertEqual(result.n, 2)
            self.assertEqual(result.allowed, level >= 4)
            self.assertEqual(result.metrics[A]["UFR"][2],
                             Fraction(50000, 6) if level <= 3 else 10000)
        self.assertEqual(preview(cycle, (ORDER,), 603).n, 1)
        self.assertEqual(preview(cycle, (replace(ORDER, side="short"),), 603).n, 2)

    def test_aggregate_worst_case_for_all_four_ratios(self):
        old = Counts(5, "1", "0.6", 2, 1, 2, 0, 1, 0)
        result = preview(replace(CYCLE, counts={A: old}),
                         (ORDER, replace(ORDER, tif="FOK", price="90")), 603)
        self.assertTrue(result.allowed)
        self.assertEqual(result.metrics[A]["UFR"][1], Fraction(1, 2))
        self.assertEqual(result.metrics[A]["ICR"][1], Fraction(2, 3))
        self.assertEqual(result.metrics[A]["IFER"][1], Fraction(1, 3))
        self.assertEqual(result.metrics[A]["DR"][1], Fraction(2, 7))

    def test_reservation_crosses_recording_boundary_with_headroom(self):
        for tif, key in (("GTD", "ICR"), ("GTX", "ICR"), ("RPI", "ICR"),
                         ("IOC", "IFER"), ("FOK", "IFER"), ("GTC", "ICR")):
            rest = 4949 if key == "ICR" else 0
            fast = 4949 - rest
            old = Counts(4949, "10", "0", rest, rest, fast, fast, 0, 0)
            result = preview(replace(CYCLE, counts={A: old}), (replace(ORDER, tif=tif),), 603)
            self.assertFalse(result.allowed)
            self.assertIn(key, result.reason)
        old = replace(EMPTY, total=9899, quantity="1000", executed="990", dust=9899)
        result = preview(replace(CYCLE, counts={A: old}), (ORDER,), 603)
        self.assertFalse(result.allowed)
        self.assertIn("DR", result.reason)
        self.assertNotIn("UFR", result.reason)

    def test_order_rate_account_and_symbol_limits(self):
        for update in (dict(rate_windows=((0, 10), (98, 100))),
                       dict(restricted=frozenset({A})), dict(account_clear=False),
                       dict(counts={A: replace(EMPTY, bans_24h=10)})):
            self.assertFalse(preview(replace(CYCLE, **update), (ORDER,), 603).allowed)
        names = frozenset(f"S{i}USDT" for i in range(49))
        cycle = replace(CYCLE, positions=names, counts=dict.fromkeys(names | {A}, EMPTY))
        self.assertFalse(preview(cycle, (ORDER,), 603).allowed)
        self.assertFalse(preview(replace(CYCLE, rate_windows=((97, 100),)),
                                 (ORDER, ORDER), 603).allowed)

    def test_missing_invalid_stale_or_wrong_window_fails_closed(self):
        for update in (dict(vip=9), dict(vip=True), dict(verified=False), dict(source=""),
                       dict(as_of=599), dict(valid_until=602), dict(as_of=604),
                       dict(keep="0"), dict(rate_windows=()), dict(counts={}),
                       dict(counts={A: replace(EMPTY, executed="1")})):
            self.assertFalse(preview(replace(CYCLE, **update), (ORDER,), 603).allowed)
        self.assertFalse(preview(CYCLE, (), 603).allowed)
        self.assertFalse(preview(CYCLE, (replace(ORDER, tif="UNKNOWN"),), 603).allowed)
