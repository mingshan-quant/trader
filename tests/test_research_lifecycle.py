"""No model files, market data or processes are needed by these checks."""

import unittest

from ops.research.lifecycle.probe import BATCHES, STAGES, SYMBOLS, verify_cycle


def receipts():
    rows = []
    for index, (_, batch) in enumerate(STAGES):
        start = index * 10
        rows.append(dict(pid=index+1, month=batch, start_ns=start, ready_ns=start+5,
                         stop_ns=start+6, end_ns=start+8, rows=BATCHES[batch][1],
                         models=len(SYMBOLS), max_abs_error=0, digest=batch, exit_code=0))
    return rows


class Lifecycle(unittest.TestCase):
    def test_rollback_spans_stop_and_verified_start(self):
        self.assertEqual(verify_cycle(receipts()), 9e-9)

    def test_reused_or_overlapping_processes_rejected(self):
        for key, value in (("pid", 1), ("start_ns", 7)):
            with self.subTest(key=key):
                rows = receipts()
                rows[1][key] = value
                with self.assertRaises(ValueError):
                    verify_cycle(rows)

    def test_incomplete_or_changed_predictions_rejected(self):
        for key, value in (("month", "other"), ("models", 29), ("rows", 0), ("digest", "changed"),
                           ("exit_code", 1), ("max_abs_error", float("nan")), ("max_abs_error", 1e-8)):
            with self.subTest(key=key):
                rows = receipts()
                rows[2][key] = value
                with self.assertRaises(ValueError):
                    verify_cycle(rows)
