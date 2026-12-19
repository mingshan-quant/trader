"""只用合成回流，独立构造清单与资金账。"""
from dataclasses import replace
from fractions import Fraction
from tempfile import TemporaryDirectory
import unittest

from ops.reconcile.attribution import Attribution, Plan, Receipt, Signal, fingerprint
from ops.reconcile.daily import Archive, Cash, Fill, Prediction, Snapshot
from ops.risk.nav import Nav


PLAN = Plan("test", "trial", 100, "paired", "seed", "rule", "simple", "model", "v1")
S = Signal("AAAUSDT", 110, "long", True, False, "pred")
PRED = Prediction("test", "AAAUSDT", "pred", "model", "v1", 102, 108, 110, 116, "-1", 1, "forward")
OPEN = Fill("test", "AAAUSDT", "t1", "in", "rule", "buy", "1", "10", "0", "0.1",
            "USDT", 112, 110, "")
CLOSE = replace(OPEN, trade_id="t2", order_id="out", side="sell", price="8", realized="-2",
                at=120, decision_at=119)
FEE = Cash("test", "COMMISSION", "fee1", "-0.1", "USDT", 112, "AAAUSDT", "t1", "")
FUNDING = Cash("test", "FUNDING_FEE", "fund", "-0.3", "USDT", 115, "AAAUSDT", "", "rule")
DATA = (OPEN, CLOSE, FEE, replace(FEE, txid="fee2", trade_id="t2", at=120), FUNDING,
        replace(FEE, txid="real", kind="REALIZED_PNL", amount="-2", trade_id="t2", at=120))
START = Snapshot("test", "100", "0", Nav("100", "1", "1", False, 100, "start", ()), True)
EMPTY = replace(START, nav=replace(START.nav, at=130, evidence="end"))
END = replace(EMPTY, equity="97.5", nav=replace(EMPTY.nav, value="0.975"))


def receipt(key, rows=DATA, orders=("in", "out")):
    return Receipt(125, "exchange", True, orders, fingerprint(key, 125, orders, rows))


class Opportunity(unittest.TestCase):
    def setUp(self):
        self.path = self.enterContext(TemporaryDirectory())
        self.archive = self.enterContext(Archive(self.path))
        self.book = Attribution(self.archive, PLAN)
        self.archive.add(PRED)

    def fill(self):
        for row in DATA:
            self.archive.add(row)

    def test_fixed_assignment_survives_signals_and_restart(self):
        self.book.clear(S.symbol, 109)
        with self.assertRaises(ValueError):
            self.book.mark(replace(S, at=108, model=None, prediction_id=""), 110)
        key = self.book.mark(S, 111)
        with Archive(self.path) as reopened:
            other = Attribution(reopened, PLAN)
            self.assertEqual(other.mark(replace(S, at=113, simple=False), 114), key)
            self.assertTrue(other.read(key)["signal"]["simple"])
            with self.assertRaises(ValueError):
                Attribution(reopened, replace(PLAN, seed="changed"))
            other.clear(S.symbol, 115)
            self.assertNotEqual(other.mark(replace(S, at=116, model=None, prediction_id=""), 116), key)
            with self.assertRaises(ValueError):
                other.mark(S, 116)

    def test_closed_loss_fee_and_funding_count_once(self):
        key = self.book.mark(S, 111)
        self.fill()
        result = self.book.settle(key, receipt(key), START, END)
        self.assertEqual(result.net, Fraction(-5, 2))
        self.assertEqual(result.avoided_simple, 0)
        self.assertEqual(result.avoided_model, Fraction(5, 2))
        self.assertEqual(result.model_minus_simple, Fraction(5, 2))
        self.assertIsNone(result.portfolio_increment)
        self.assertFalse(result.veto_confirmed)
        with self.assertRaises(ValueError):
            self.book.settle(key, receipt(key), START, END)

    def test_agreement_has_zero_difference(self):
        key = self.book.mark(replace(S, simple=False), 111)
        self.fill()
        result = self.book.settle(key, receipt(key), START, END)
        self.assertEqual(result.avoided_simple, result.avoided_model)
        self.assertEqual(result.model_minus_simple, 0)

    def test_filtering_a_winner_is_negative_contribution(self):
        key = self.book.mark(S, 111)
        wins = (OPEN, replace(CLOSE, price="12", realized="2"), *DATA[2:-1],
                replace(DATA[-1], amount="2"))
        for row in wins:
            self.archive.add(row)
        end = replace(EMPTY, equity="101.5", nav=replace(EMPTY.nav, peak="1.015", value="1.015"))
        result = self.book.settle(key, receipt(key, wins), START, end)
        self.assertEqual(result.avoided_model, Fraction(-3, 2))
        self.assertEqual(result.model_minus_simple, Fraction(-3, 2))
        self.assertIsNone(result.portfolio_increment)

    def test_blocked_cannot_be_filled_by_another_route(self):
        key = self.book.mark(replace(S, blocked="position", occupant="existing"), 111)
        self.fill()
        with self.assertRaises(ValueError):
            self.book.settle(key, receipt(key, (), ()), START, END)

    def test_first_fill_before_seal_and_open_position_rejected(self):
        key = self.book.mark(S, 113)
        self.fill()
        with self.assertRaises(ValueError):
            self.book.settle(key, receipt(key), START, END)
        with TemporaryDirectory() as directory, Archive(directory) as archive:
            base = Attribution(archive, PLAN)
            archive.add(PRED)
            opening = base.mark(S, 111)
            archive.add(OPEN)
            archive.add(FEE)
            end = replace(EMPTY, equity="99.9", nav=replace(EMPTY.nav, value="0.999"))
            with self.assertRaises(ValueError):
                base.settle(opening, receipt(opening, (OPEN, FEE), ("in",)), START, end)

    def test_other_symbol_independent_and_same_key_mutation_detected(self):
        key = self.book.mark(S, 111)
        other = self.book.mark(replace(S, symbol="BBBUSDT", model=None, prediction_id=""), 111)
        self.assertNotEqual(key, other)
        with self.archive.db:
            self.archive.db.execute("UPDATE opportunity SET body='{}' WHERE id=?", (key,))
        with self.assertRaises(ValueError):
            self.book.read(key)
        self.assertEqual(self.book.read(other)["owner"], PLAN.rule)

    def test_true_veto_requires_preassigned_model_and_complete_empty_readback(self):
        split = replace(PLAN, mode="split", experiment="allocated")
        seed = next(str(i) for i in range(100) if
                    replace(split, seed=str(i)).owner(S.symbol, S.at) == split.model)
        book = Attribution(self.archive, replace(split, seed=seed))
        key = book.mark(S, 111)
        self.assertEqual(book.read(key)["owner"], split.model)
        empty = receipt(key, (), ())
        for invalid in [replace(empty, complete=False), replace(empty, origin="simulated"),
                        receipt(key, (), ("order",))]:
            with self.assertRaises(ValueError):
                book.settle(key, invalid, START, EMPTY)
        result = book.settle(key, empty, START, EMPTY)
        self.assertTrue(result.veto_confirmed)
        self.assertIsNone(result.net)
        self.assertIsNone(result.avoided_model)
        self.assertIsNone(result.portfolio_increment)

    def test_capacity_exclusion_records_occupant_and_never_estimates(self):
        with self.assertRaises(ValueError):
            self.book.mark(replace(S, blocked="margin"), 111)
        for i, reason in enumerate(("slot", "margin", "position", "platform")):
            book = Attribution(self.archive, replace(PLAN, experiment=f"capacity{i}"))
            key = book.mark(replace(S, blocked=reason, occupant="occupied"), 111)
            self.assertEqual(book.read(key)["signal"]["occupant"], "occupied")
            result = book.settle(key, receipt(key, (), ()), START, EMPTY)
            self.assertEqual(result.action, "blocked")
            self.assertIsNone(result.net)
            self.assertIsNone(result.avoided_model)
            self.assertIsNone(result.avoided_simple)

    def test_posthoc_or_unobserved_prediction_not_admitted(self):
        self.archive.add(replace(PRED, prediction_id="bad", origin="backfill"))
        with self.assertRaises(ValueError):
            self.book.mark(replace(S, prediction_id="bad"), 111)
        with self.assertRaises(ValueError):
            self.book.mark(replace(S, at=100), 111)
        self.fill()
        with self.assertRaises(ValueError):
            self.book.mark(S, 121)

    def test_cash_or_exit_arriving_first_prevents_backdating(self):
        for first in (DATA[2:], (DATA[-1],), (FEE,), (FUNDING,), (CLOSE,),
                      (replace(FEE, at=S.at),), (replace(CLOSE, candidate="other"),)):
            with self.subTest(first=first), TemporaryDirectory() as path, Archive(path) as archive:
                book = Attribution(archive, PLAN)
                archive.add(PRED)
                for row in first:
                    archive.add(row)
                for verdict in (True, False):
                    with self.assertRaises(ValueError):
                        book.mark(replace(S, model=verdict), 111)

    def test_prior_results_and_unrelated_streams_do_not_block_new_signal(self):
        for row in (CLOSE, DATA[-1]):
            self.archive.add(replace(row, account="other"))
            self.archive.add(replace(row, symbol="BBBUSDT"))
        self.archive.add(replace(OPEN, decision_at=108, at=109))
        self.archive.add(replace(FEE, at=109))
        key = self.book.mark(S, 111)
        self.assertEqual(self.book.read(key)["sealed_at"], 111)

    def test_frozen_decision_survives_out_of_order_results_and_restart(self):
        key = self.book.mark(S, 111)
        for row in reversed(DATA):
            self.archive.add(row)
        with Archive(self.path) as reopened:
            book = Attribution(reopened, PLAN)
            self.assertEqual(book.mark(S, 111), key)
            self.assertEqual(book.mark(replace(S, model=True), 111), key)
            self.assertFalse(book.read(key)["signal"]["model"])
            result = book.settle(key, receipt(key), START, END)
            self.assertEqual(result.model_minus_simple, Fraction(5, 2))

    def test_readback_tampering_and_reconciliation_gate(self):
        key = self.book.mark(S, 111)
        self.fill()
        valid = receipt(key)
        for invalid in [replace(valid, at=121), receipt(key, DATA[:-1]),
                        receipt(key, [replace(OPEN, price="11"), *DATA[1:]]),
                        replace(valid, orders=("out",)), replace(valid, origin="backtest")]:
            with self.assertRaises(ValueError):
                self.book.settle(key, invalid, START, END)
        with self.assertRaises(ValueError):
            self.book.settle(key, valid, START, replace(END, complete=False))
        self.assertEqual(self.book.settle(key, valid, START, END).net, Fraction(-5, 2))

    def test_one_fill_cannot_be_claimed_twice(self):
        second = Attribution(self.archive, replace(PLAN, experiment="other"))
        key = self.book.mark(S, 111)
        other = second.mark(S, 111)
        self.fill()
        self.book.settle(key, receipt(key), START, END)
        with self.assertRaises(ValueError):
            second.settle(other, receipt(other), START, END)

    def test_missing_model_not_miscounted_as_veto(self):
        key = self.book.mark(replace(S, model=None, prediction_id=""), 111)
        self.fill()
        result = self.book.settle(key, receipt(key), START, END)
        self.assertIsNone(result.avoided_model)
        self.assertIsNone(result.model_minus_simple)
