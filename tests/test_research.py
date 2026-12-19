"""Synthetic data only. No archives, account or network access required."""

from hashlib import sha256
from io import BytesIO
from pathlib import Path
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import numpy as np
import pandas as pd

from ops.research import archive, market, model, replay


def bars():
    frame = pd.DataFrame({"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0,
                          "volume": 10.0}, index=range(220))
    frame.loc[98, ["high", "close", "volume"]] = [105, 104, 15]
    frame.loc[99, ["high", "close", "volume"]] = [109, 108, 16]
    frame.loc[105, ["low", "close", "volume"]] = [97, 98, 20]
    frame.loc[205, ["high", "close", "volume"]] = [104, 103, 20]
    return frame


class FrozenResearch(unittest.TestCase):
    def test_data_snapshot_integrity(self):
        data = BytesIO()
        with ZipFile(data, "w") as bundle:
            bundle.writestr("a.csv", b"col1,col2")
        payload = data.getvalue()
        digest = sha256(payload).hexdigest()
        self.assertEqual(archive.checked("a.zip", payload, digest), b"col1,col2")
        with self.assertRaises(ValueError):
            archive.checked("a.zip", payload + b"x", digest)
        with self.assertRaises(ValueError):
            archive.checked("b.zip", payload, digest)

    def test_rule_alignment_consecutive_and_no_future(self):
        data = bars()
        signals = market.breakout(data)
        self.assertEqual(signals.loc[98, "%-side"], 1)
        self.assertEqual(signals.loc[99, "%-side"], 0)
        self.assertEqual(signals.loc[105, "%-side"], -1)
        self.assertEqual(signals.loc[205, "%-side"], 1)
        self.assertEqual(int(signals["%-side"].abs().sum()), 3)
        for end in [98, 99, 105, 205]:
            prefix = market.breakout(data.iloc[:end+1])
            truncated = market.breakout(data.iloc[end-97:end+1])
            pd.testing.assert_series_equal(prefix.iloc[-1], signals.loc[end])
            pd.testing.assert_series_equal(truncated.iloc[-1], signals.loc[end])

    def test_incomplete_training_label_is_excluded(self):
        when = market.EVALUATE
        dates = pd.date_range(when - 20*market.STEP, periods=26, freq=market.STEP)
        source = pd.DataFrame(0.0, index=range(len(dates)), columns=[*market.FEATURES, market.LABEL])
        source["date"], source["exit"] = dates, dates + 16*market.STEP
        train, test = model.split(source, when)
        self.assertEqual(len(train), 4)
        self.assertEqual(len(test), 6)
        self.assertNotIn(market.LABEL, test)
        self.assertNotIn("exit", test)

    def test_rolling_features_survive_restarting_with_97_warmup_bars(self):
        data = bars()
        data["close"] = 100 + np.sin(np.arange(len(data)))
        full = market.breakout(data)
        for stop in (98, 102, 138, 220):
            restarted = market.breakout(data.iloc[stop - 98:stop])
            pd.testing.assert_series_equal(
                full.iloc[stop-1], restarted.iloc[-1], check_exact=True)

    def test_costs_funding_collisions_and_drawdown(self):
        prices = np.array([100, 105, 110])
        marks = np.array([101, 95, 112])
        funding = np.array([-0.5, 0.2, 0.1])
        costs = 2.1 * (market.FEE + market.SLIPPAGE)
        long = market.pnl_path(prices, marks, funding, 1)
        short = market.pnl_path(prices, marks, funding, -1)
        self.assertAlmostEqual(long.sum(), .10 - costs - .003)
        self.assertAlmostEqual(short.sum(), -.10 - costs - .003)
        self.assertLess(long[1], 0)
        self.assertGreater(short[1], 0)
        result = replay.describe(np.r_[.1, -.11, .2, np.zeros(93)])
        self.assertAlmostEqual(result["drawdown"], .1)

    def test_funding_feature_waits_for_actual_publication_and_gap_blocks_replay(self):
        window = market.WINDOW[:40]
        mark = pd.Series(100., index=window)
        fees = pd.DataFrame({
            "calc_time": [int(window[i].timestamp()*1000)+15 for i in (0, 16, 32)],
            "funding_interval_hours": 4,
            "last_funding_rate": [.0001, -.001, .0002],
        })
        with patch.object(market, "WINDOW", window), patch.object(market, "monthly") as read:
            read.return_value = fees
            known, paid = market.funding({}, "SYNTH", mark)
            self.assertTrue(np.isnan(known.iloc[1]))
            self.assertAlmostEqual(known.iloc[17], .0001)
            self.assertAlmostEqual(known.iloc[18], -.001)
            self.assertAlmostEqual(paid.iloc[16], -.1)
            read.return_value = fees.drop(index=1)
            with self.assertRaises(ValueError):
                market.funding({}, "SYNTH", mark)

    def test_only_the_prediction_changes(self):
        now = market.EVALUATE
        args = [0, 1, now, now, now, now + market.STEP]
        self.assertEqual(model.decision(.01, *args), "pass")
        self.assertEqual(model.decision(-.01, *args), "reject")
        for i, override in ((0, None), (1, -1), (1, 2), (1, 0), (2, now - market.STEP),
                            (4, now + market.STEP), (5, now)):
            modified = args.copy()
            modified[i] = override
            self.assertNotEqual(model.decision(.01, *modified), "pass")
        self.assertNotEqual(model.decision(np.nan, *args), "pass")

    def test_independent_capacity_and_rejection(self):
        events = pd.DataFrame({
            "date": replay.OOS[[0, 1, 16]], "%-side": [1, 1, -1],
            market.LABEL: [1, 1, 1],
        })
        events[replay.COMPONENTS] = [1., 0., 0., 0.]
        sample = market.Sample("SYNTH", events, np.ones((3, 17))/17, 0)
        rows = events.assign(rule=True, simple=[False, True, True], model=False)
        totals = {(r, d): np.zeros(len(replay.OOS)) for r in replay.ROUTES for d in replay.SIDES}
        ledger = replay.portfolio(sample, rows, totals)
        self.assertEqual(ledger.rule_action.tolist(), ["simulated", "occupied:0", "simulated"])
        self.assertEqual(ledger.simple_action.tolist(), ["filtered", "simulated", "occupied:1"])
        self.assertEqual(ledger.model_action.tolist(), ["filtered"] * 3)
        self.assertAlmostEqual(totals["rule", -1].sum(), 1 / 30)
        self.assertAlmostEqual(totals["simple", -1].sum(), 0)

    def test_queue_delay_and_missing_feature_override_validity_flag(self):
        cutoff = market.EVALUATE
        dates = pd.date_range(cutoff - pd.Timedelta(days=2), periods=196, freq=market.STEP)
        frame = pd.DataFrame(1., index=range(len(dates)), columns=[*market.FEATURES, market.LABEL])
        frame["date"], frame["exit"] = dates, dates + market.HOLD * market.STEP
        frame.loc[194, "%-oi"] = np.nan
        sample = market.Sample("SYNTH", frame, np.zeros((len(frame), 17)), 0)
        scores = (np.ones(4), np.ones(4), pd.Series({1.: .1}), {})
        with patch.object(model, "_fit", return_value=scores) as fit:
            rows, _ = model.score_month(object(), sample, cutoff, 0, Path("."))
        self.assertNotIn(market.LABEL, fit.call_args.args[-1])
        self.assertEqual(rows.model_status.tolist(), ["unavailable", "pass", "invalid", "pass"])
        self.assertTrue(rows.rule.all())

    def test_unavailable_model_preserves_rule(self):
        dates = pd.date_range("2024-12-01", "2025-01-02", freq="6h", tz="UTC")
        frame = pd.DataFrame(1., index=range(len(dates)), columns=[*market.FEATURES, market.LABEL])
        frame["date"], frame["exit"] = dates, dates + market.HOLD * market.STEP
        frame[replay.COMPONENTS] = 0.0
        sample = market.Sample("SYNTH", frame, np.zeros((len(frame), 17)), 0)
        rows, receipt = model.score_month(None, sample, market.EVALUATE, 0, Path("."))
        self.assertTrue(receipt["error"])
        self.assertTrue(rows.rule.all())
        self.assertFalse(rows.model.any())
        totals = {(r, d): np.zeros(len(replay.OOS)) for r in replay.ROUTES for d in replay.SIDES}
        report = replay.summary(totals, replay.portfolio(sample, rows, totals))
        self.assertIsNone(report["long"]["model_minus_rule"])
        self.assertIsNone(report["long"]["model"])
        self.assertFalse(report["long"]["pass_rates_close"])

    def test_same_day_events_are_not_independent_samples(self):
        changes = np.zeros(len(replay.OOS))
        changes[:96] = .0001
        stats = replay.describe(changes)
        self.assertEqual(stats["nonzero_days"], 1)
        self.assertGreaterEqual(stats["missing_days"], 292)
