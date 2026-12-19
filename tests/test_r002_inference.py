"""只有虚构日期和合成净损益，不读取任何行情或策略。"""

from datetime import date, timedelta
from math import sqrt
import unittest

from ops.research.r002.inference import evaluate


DATES = tuple(date(2001, 1, 3) + timedelta(days=i) for i in range(362))
ZERO = (0,) * 362
POSITIVE = (-1, 5) * 181
REVERSE = (1, -5) * 181


def screen(**changes):
    inputs = dict(days=DATES, long=POSITIVE, long_shadow=REVERSE,
                  short=REVERSE, short_shadow=POSITIVE)
    return evaluate(**(inputs | changes))


class Inference(unittest.TestCase):
    def test_four_distinct_comparisons_and_nonpositive_stop(self):
        result = screen()
        up, down = result["long"], result["short"]
        self.assertEqual(up.total_net, 724)
        self.assertEqual(up.against_zero.mean, 2)
        self.assertEqual(up.against_shadow.mean, 4)
        self.assertEqual(up.status, "进入独立前向验证")
        self.assertEqual(down.against_zero.mean, -2)
        self.assertEqual(down.against_shadow.mean, -4)
        self.assertEqual(down.status, "停止送审")
        self.assertEqual(screen(short=ZERO)["short"].status, "停止送审")

    def test_zero_days_stay_in_mean_and_variance_and_cutoff_is_inclusive(self):
        for count in (343, 344):
            with self.subTest(count=count):
                daily = POSITIVE[:count] + ZERO[count:]
                side = screen(short=daily, short_shadow=ZERO)["short"]
                contrast = side.against_zero
                self.assertEqual(contrast.mean, sum(daily) / 362)
                expected = sum(x*x for x in daily) / 362 - contrast.mean**2
                self.assertAlmostEqual(contrast.variance, expected)
                self.assertLess(contrast.bartlett_variance, contrast.variance)
                self.assertAlmostEqual(contrast.standard_error, sqrt(expected / 362))
                self.assertEqual(contrast.effective_days, count)
                self.assertEqual(contrast.missing_days, 344 - count)
                self.assertGreater(contrast.lower_bound, 0)
                self.assertEqual(side.status, "进入独立前向验证" if count == 344 else "未分辨")

    def test_nonzero_count_is_specific_to_paired_difference(self):
        side = screen(long_shadow=ZERO[:343] + POSITIVE[343:])["long"]
        self.assertTrue(side.against_zero.passes)
        self.assertEqual(side.against_shadow.nonzero_days, 343)
        self.assertEqual(side.against_shadow.missing_days, 1)
        self.assertEqual(side.status, "未分辨")

    def test_bartlett_seventh_lag_and_floor(self):
        # 两个脉冲的中心化值为 180，其余为 -1。相距 7 天和 8 天分别核算。
        for gap, numerator, effective in ((7, 288249 / 4, 327), (8, 63872, 362)):
            with self.subTest(gap=gap):
                daily = [19] * 362
                daily[0] = daily[gap] = 200
                side = screen(long=daily, long_shadow=ZERO)["long"]
                c = side.against_zero
                self.assertEqual(c.variance, 180)
                self.assertEqual(c.bartlett_variance, numerator / 362)
                self.assertEqual(c.effective_days, effective)
                self.assertEqual(c.missing_days, max(0, 344 - effective))
                se = sqrt(max(65160, numerator)) / 362
                self.assertAlmostEqual(c.lower_bound, 20 - 2.86526024 * se)
                self.assertGreater(c.lower_bound, 0)
                self.assertEqual(c.passes, gap == 8)

    def test_degenerate_variances_cannot_pass(self):
        side = screen(long=(1,) * 362, long_shadow=(1,) * 362)["long"]
        self.assertIsNone(side.against_zero.effective_days)
        self.assertIsNone(side.against_zero.lower_bound)
        self.assertEqual(side.against_shadow.effective_days, 0)
        self.assertEqual(side.against_shadow.missing_days, 344)
        self.assertEqual(side.status, "未分辨")

    def test_positive_total_needs_both_lower_bounds(self):
        noisy = (-99, 101) * 181
        for original, shadow in ((noisy, (-105, 99) * 181), (POSITIVE, (98, -96) * 181)):
            with self.subTest(first=original[0]):
                side = screen(long=original, long_shadow=shadow)["long"]
                weak = side.against_zero if original == noisy else side.against_shadow
                strong = side.against_shadow if original == noisy else side.against_zero
                self.assertTrue(strong.passes)
                self.assertEqual(weak.effective_days, 362)
                self.assertGreater(weak.mean, 0)
                self.assertLess(weak.lower_bound, 0)
                self.assertEqual(side.status, "未分辨")

    def test_underflow_cannot_erase_uncertainty(self):
        with self.assertRaises(ValueError):
            screen(long=(-99e-200, 101e-200) * 181, long_shadow=ZERO)

    def test_malformed_or_incomplete_inputs_are_rejected(self):
        for changes in (dict(days=DATES[1:]), dict(days=DATES[::-1]),
                        dict(days=DATES[:1] + DATES[:-1]),
                        dict(days=DATES[:-1] + (DATES[-1] + timedelta(days=1),)),
                        dict(short_shadow=ZERO[:-1]), dict(long=ZERO + (0,))):
            with self.assertRaises(ValueError):
                screen(**changes)
        for bad in (None, "0", False, float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                screen(long_shadow=ZERO[:-1] + (bad,))
