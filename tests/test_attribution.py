"""只用合成回流，独立构造清单与资金账。"""
from dataclasses import replace
from fractions import Fraction
from tempfile import TemporaryDirectory
import unittest

from ops.reconcile.attribution import Attribution, Plan, Receipt, Signal, ZeroFill, fingerprint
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


def receipt(key, rows=DATA, orders=("in", "out"), zero_fills=()):
    return Receipt(125, "exchange", True, orders, fingerprint(key, 125, orders, rows, zero_fills),
                   zero_fills)


STOP = ZeroFill("test", "AAAUSDT", "stop", "rule", "CANCELED", "0.00", 121, "report1")
ORDERS = ("in", "out", "stop")
REVERSE = replace(S, at=119, side="short", model=None, prediction_id="")
SECOND = (
    replace(OPEN, trade_id="s1", order_id="in2", side="sell", price="8", at=121, decision_at=119),
    replace(OPEN, trade_id="s2", order_id="out2", price="8", at=123, decision_at=122),
    replace(FEE, txid="sf1", trade_id="s1", at=121),
    replace(FEE, txid="sf2", trade_id="s2", at=123),
)
BOTH_END = replace(END, equity="97.3", nav=replace(END.nav, value="0.973"))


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

    def test_reverse_direction_starts_new_series(self):
        first = self.book.mark(S, 111)
        short = replace(S, at=113, side="short", model=None, prediction_id="")
        second = self.book.mark(short, 114)
        self.assertNotEqual(first, second)
        self.assertEqual(self.book.read(first)["signal"]["side"], "long")
        self.assertEqual(self.book.read(second)["signal"]["side"], "short")
        with Archive(self.path) as reopened:
            other = Attribution(reopened, PLAN)
            self.assertEqual(other.mark(replace(short, at=115, simple=False), 116), second)
            third = other.mark(replace(short, at=117, side="long"), 118)
            self.assertNotIn(third, (first, second))
            self.assertEqual(other.read(third)["signal"]["at"], 117)

    def reversal(self, signal=REVERSE, later=SECOND):
        first = self.book.mark(S, 111)
        self.archive.add(OPEN)
        second = self.book.mark(signal, 119)
        for row in (*DATA[1:], *later):
            self.archive.add(row)
        return first, second

    def test_settle_reversal_after_verified_exit_and_restart(self):
        first, second = self.reversal()
        valid = receipt(second, SECOND, ("in2", "out2"))
        with self.assertRaises(ValueError):
            self.book.settle(second, valid, START, BOTH_END)
        self.assertEqual(self.book.settle(first, receipt(first), START, BOTH_END).net, Fraction(-5, 2))
        with Archive(self.path) as reopened:
            book = Attribution(reopened, PLAN)
            for orders in (("out", "in2", "out2"), ("out2",), ("in2",)):
                with self.subTest(orders=orders), self.assertRaises(ValueError):
                    book.settle(second, receipt(second, SECOND, orders), START, BOTH_END)
            self.assertEqual(book.settle(second, valid, START, BOTH_END).net, Fraction(-1, 5))

    def test_blocked_reversal_without_replacement(self):
        first, second = self.reversal(replace(REVERSE, blocked="position", occupant="old"), ())
        empty = receipt(second, (), ())
        with self.assertRaises(ValueError):
            self.book.settle(second, empty, START, END)
        self.book.settle(first, receipt(first), START, END)
        result = self.book.settle(second, empty, START, END)
        self.assertEqual(result.action, "blocked")
        self.assertIsNone(result.net)

    def test_reversal_requires_every_same_decision_fill(self):
        first, second = self.reversal()
        self.book.settle(first, receipt(first), START, BOTH_END)
        self.archive.add(replace(SECOND[0], order_id="other", trade_id="s3", fee="0"))
        self.assertFalse(self.archive.daily(START, BOTH_END).blocks_promotion)
        with self.assertRaisesRegex(ValueError, "委托与成交未闭合"):
            self.book.settle(second, receipt(second, SECOND, ("in2", "out2")), START, BOTH_END)

    def test_blocked_reversal_rejects_another_fill_on_any_route(self):
        for owner, order_id in (("rule", "in2"), ("simple", "in2"), ("rule", "out")):
            with self.subTest(owner=owner, order=order_id), TemporaryDirectory() as directory, \
                    Archive(directory) as archive:
                book = Attribution(archive, PLAN)
                archive.add(PRED)
                first = book.mark(S, 111)
                second = book.mark(replace(REVERSE, blocked="position", occupant="old"), 119)
                for row in DATA:
                    archive.add(row)
                book.settle(first, receipt(first), START, END)
                archive.add(replace(SECOND[0], candidate=owner, order_id=order_id))
                for row in SECOND[1:]:
                    archive.add(row)
                self.assertFalse(archive.daily(START, BOTH_END).blocks_promotion)
                with self.assertRaisesRegex(ValueError, "不得补做"):
                    book.settle(second, receipt(second, (), ()), START, BOTH_END)

    def test_model_veto_at_previous_model_exit(self):
        plan = replace(PLAN, mode="split", experiment="reverse-model")
        plan = next(replace(plan, seed=str(i)) for i in range(1000) if all(
            replace(plan, seed=str(i)).owner(S.symbol, at) == plan.model for at in (110, 119)))
        book = Attribution(self.archive, plan)
        first = book.mark(replace(S, model=True), 111)
        self.archive.add(replace(PRED, prediction_id="next", decision_at=119, expires_at=125))
        second = book.mark(replace(REVERSE, model=False, prediction_id="next"), 119)
        rows = (replace(OPEN, candidate=plan.model, prediction_id=S.prediction_id),
                replace(CLOSE, candidate=plan.model), *DATA[2:4],
                replace(FUNDING, candidate=plan.model), DATA[-1])
        for row in rows:
            self.archive.add(row)
        book.settle(first, receipt(first, rows), START, END)
        result = book.settle(second, receipt(second, (), ()), START, END)
        self.assertTrue(result.veto_confirmed)
        self.assertIsNone(result.net)

    def test_clear_then_reverse_on_same_candle(self):
        first = self.book.mark(S, 111)
        self.book.clear(S.symbol, 113)
        self.book.clear(S.symbol, 113)
        with Archive(self.path) as reopened:
            other = Attribution(reopened, PLAN)
            same = replace(S, at=113, model=None, prediction_id="")
            with self.assertRaises(ValueError):
                other.mark(same, 114)
            second = other.mark(replace(same, side="short"), 114)
            self.assertNotEqual(second, first)
            self.assertEqual(other.read(second)["signal"]["side"], "short")
            with self.assertRaises(ValueError):
                other.mark(same, 114)
            with self.assertRaises(ValueError):
                other.mark(S, 114)

    def test_empty_candle_does_not_authorize_same_time_backfill(self):
        self.book.mark(S, 111)
        self.book.clear(S.symbol, 112)
        self.book.clear(S.symbol, 113)
        with self.assertRaises(ValueError):
            self.book.mark(replace(S, at=113, side="short", model=None, prediction_id=""), 114)

    def test_reverse_checks_prediction_assignment_and_chronology(self):
        split = replace(PLAN, mode="split", experiment="reverse", seed="C")
        book = Attribution(self.archive, split)
        first = book.mark(S, 111)
        reverse = replace(S, at=113, side="short")
        with self.assertRaises(ValueError):
            book.mark(reverse, 114)
        self.assertEqual(book.mark(S, 111), first)
        self.archive.add(replace(PRED, prediction_id="new", decision_at=113))
        second = book.mark(replace(reverse, prediction_id="new"), 114)
        self.assertNotEqual(book.read(first)["owner"], book.read(second)["owner"])
        self.assertEqual(book.read(second)["owner"], split.owner(S.symbol, 113))
        self.assertEqual(book.read(second)["prediction"]["prediction_id"], "new")
        self.fill()
        with self.assertRaises(ValueError):
            book.mark(replace(S, at=115, model=None, prediction_id=""), 120)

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

    def test_closed_trade_with_zero_fill_stop(self):
        key = self.book.mark(S, 111)
        self.fill()
        valid = receipt(key, DATA, ORDERS, (STOP,))
        result = self.book.settle(key, valid, START, END)
        self.assertEqual(result.net, Fraction(-5, 2))
        self.assertEqual(result.avoided_model, Fraction(5, 2))
        with Archive(self.path) as reopened, self.assertRaises(ValueError):
            Attribution(reopened, PLAN).settle(key, valid, START, END)

    def test_terminal_order_evidence_and_fingerprint_required(self):
        key = self.book.mark(S, 111)
        self.fill()
        valid = receipt(key, DATA, ORDERS, (STOP,))
        invalid = [
            receipt(key, DATA, ORDERS), receipt(key, DATA, ORDERS, (STOP, STOP)),
            receipt(key, DATA, ("in", "out"), (STOP,)),
            receipt(key, DATA, ("in", "out"), (replace(STOP, order_id="out"),)),
            replace(valid, zero_fills=(replace(STOP, evidence="changed"),)),
            replace(valid, complete=False), replace(valid, origin="simulated"),
            replace(valid, zero_fills=[STOP]), replace(valid, zero_fills=(None,)),
        ]
        for changes in (dict(status="NEW"), dict(status="PARTIALLY_FILLED"), dict(status="FILLED"),
                        dict(status="unknown"), dict(filled="0.001"), dict(filled="NaN"),
                        dict(filled=False), dict(at=111), dict(at=126), dict(at=True),
                        dict(account="other"), dict(symbol="BBBUSDT"), dict(candidate="simple"),
                        dict(order_id="other"), dict(evidence=" ")):
            invalid.append(receipt(key, DATA, ORDERS, (replace(STOP, **changes),)))
        for i, proof in enumerate(invalid):
            with self.subTest(i=i), self.assertRaises(ValueError):
                self.book.settle(key, proof, START, END)
        self.assertEqual(self.book.settle(key, valid, START, END).net, Fraction(-5, 2))

    def test_zero_fill_order_requires_a_closed_trade_and_executable_route(self):
        key = self.book.mark(S, 111)
        with self.assertRaises(ValueError):
            self.book.settle(key, receipt(key, (), ("stop",), (STOP,)), START, EMPTY)
        other = Attribution(self.archive, replace(PLAN, experiment="blocked"))
        blocked = other.mark(replace(S, blocked="slot", occupant="taken"), 111)
        with self.assertRaises(ValueError):
            other.settle(blocked, receipt(blocked, (), (), (STOP,)), START, EMPTY)
        self.assertIsNone(other.settle(blocked, receipt(blocked, (), ()), START, EMPTY).net)

    def test_order_identity_is_unique_across_opportunities(self):
        first = self.book.mark(S, 111)
        self.fill()
        self.book.settle(first, receipt(first, DATA, ORDERS, (STOP,)), START, END)
        self.book.clear(S.symbol, 131)
        second = self.book.mark(replace(S, at=140, model=None, prediction_id=""), 141)
        rows = []
        for row in DATA:
            fields = dict(at=row.at + 30, trade_id=row.trade_id + "b" if row.trade_id else "")
            if isinstance(row, Fill):
                fields.update(order_id=row.order_id + "b", decision_at=row.decision_at + 30)
            else:
                fields.update(txid=row.txid + "b")
            rows.append(replace(row, **fields))
            self.archive.add(rows[-1])
        end = replace(END, equity="95", nav=replace(END.nav, value="0.95", at=160, evidence="end2"))
        for order_id in ("stop", "stopb"):
            orders = ("inb", "outb", order_id)
            proof = (replace(STOP, order_id=order_id, at=151, evidence="report2"),)
            readback = Receipt(155, "exchange", True, orders,
                               fingerprint(second, 155, orders, rows, proof), proof)
            if order_id == "stop":
                with self.assertRaisesRegex(ValueError, "已归属其他机会"):
                    self.book.settle(second, readback, END, end)
            else:
                self.assertEqual(self.book.settle(second, readback, END, end).net, Fraction(-5, 2))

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
