"""合成机会和组合序列。无需读取本机历史资料。"""
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from ops.research import losses


def event(number=1, side=1, gross=.001, funding=.0001, **extra):
    ratio = 1 + side * gross
    fee, slip = .0006 * (1 + ratio), .001 * (1 + ratio)
    row = {
        "date": "2025-01-01 23:45:00+00:00", "symbol": f"S{number}", "event_id": number,
        "%-side": side, "gross": gross, "fee": fee, "slippage": slip, "funding_cost": funding,
        "counterfactual_net": gross - fee - slip - funding, "model_status": "pass",
    }
    for route in losses.ROUTES:
        row[route] = True
        row[route + "_action"] = "simulated"
    return {**row, **extra}


class Losses(unittest.TestCase):
    def test_exit_notional_depends_on_side_and_funding_keeps_sign(self):
        data = losses.ledger(pd.DataFrame([event(), event(2, -1, .02, -.001)]))
        self.assertAlmostEqual(data.exit_fee[0], .0006 * 1.001)
        self.assertAlmostEqual(data.exit_slip[1], .001 * .98)
        self.assertAlmostEqual(data.net[1], .02 - 1.98 * .0016 + .001)
        costs = losses.contribution(data)
        self.assertEqual(costs["gross_positive_net_nonpositive"], 1)
        self.assertAlmostEqual(costs["initial_capital"]["net"], data.net.sum() / 30)
        self.assertAlmostEqual(costs["mean_bp"]["entry_fee"], 6)

    def test_invalid_costs_timestamps_status_and_duplicates_fail_closed(self):
        for change in (dict(fee=.001), dict(slippage=np.nan), dict(counterfactual_net=0),
                       dict(date="2024-12-31 23:45:00+00:00"), dict(model_status="invalid"),
                       dict(date="2025-12-31 20:00:00+00:00"), dict(rule_action="filtered")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                losses.ledger(pd.DataFrame([event(**change)]))
        with self.assertRaises(ValueError):
            losses.ledger(pd.DataFrame([event(), event()]))
        with patch.object(losses.Path, "read_bytes", return_value=b"changed"):
            with self.assertRaises(ValueError):
                losses.frozen("returns.npz")

    def test_overlap_does_not_book_filtered_or_occupied_counterfactuals(self):
        rows = losses.ledger(pd.DataFrame([
            event(), event(2, simple_action="occupied:0"),
            event(3, model=False, model_action="filtered", model_status="unavailable"),
            event(4, model=False, model_action="filtered", model_status="reject"),
            event(5, rule_action="occupied:0", simple_action="occupied:0", model_action="occupied:0"),
        ]))
        stat = losses.overlap(rows)
        self.assertEqual(stat["model_simple_jaccard"], .25)
        self.assertEqual(stat["executed_by"]["none"], {"untraded_opportunities": 1})
        exclusive = stat["model_simple_exclusive"]
        self.assertEqual(exclusive["model"]["occupied"]["trades"], 1)
        self.assertEqual(exclusive["simple"]["reject"]["trades"], 1)
        self.assertEqual(exclusive["simple"]["unavailable"]["trades"], 1)

    def test_same_day_symbols_and_cross_midnight_marks_use_different_clocks(self):
        rows = losses.ledger(pd.DataFrame([event(), event(2)]))
        changes = np.zeros(365 * 96)
        changes[95:98] = [.001, .002, rows.net.sum() / 30 - .003]
        day = losses.calendar(rows, "model", changes)
        self.assertEqual(len(day), 365)
        self.assertEqual(day.trades.iloc[0], 2)
        self.assertEqual(day.net.iloc[1], 0)
        self.assertLess(day.marked_net.iloc[1], 0)
        self.assertEqual(losses.breadth(day)["marked_days_positive_to_loss"], 1)
        self.assertAlmostEqual(day.marked_giveback.iloc[1], -changes[97])
        with self.assertRaises(ValueError):
            losses.calendar(rows, "model", changes[:-1])
        changes[-1] = .01
        with self.assertRaises(ValueError):
            losses.calendar(rows, "model", changes)
