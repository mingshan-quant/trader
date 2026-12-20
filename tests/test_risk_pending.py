"""合成待办与独立读回。所有文件仅存在于本次临时目录。"""
from dataclasses import fields, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ops.risk.guard import Guard
from ops.risk_feed import REASONS, _export
from ops.risk.nav import Policy, Sample, Transfer
from ops.risk.orders import Checks, Exposure, Minimum, Readback, Receipt


A, B = "AAAUSDT", "BBBUSDT"
EMPTY = Exposure(A, "long", "0", "0", "0", 0, True, True, True, True)
SMALL = replace(EMPTY, position="0.01", protective="0.01")
LARGE = replace(EMPTY, position="0.04", protective="0.04")
EXIT = (A, "reduce_only_exit")
OK = Checks(**{f.name: True for f in fields(Checks)})
RULE = Minimum(A, "market", "0.01", "0.01", "10", "5", "0.01", "240", "", 10, "rules")


def read(g, at, *rows, interval=1, **changes):
    sample = Readback(rows, at, "synthetic", True, True, True)
    return g.inspect(replace(sample, **changes), at, interval)


class PendingReadback(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.local, self.peer = root / "one", root / "two"
        self.path = self.local / "pending"

    def start(self, g):
        g.provision(Sample("100", 10, "balance", 10, (), True), Policy(10, "0"), 10)
        q = g.reserve(request_id="r1", side="long", rules=RULE, checks=OK,
                      confirm=lambda: True, size=lambda: "0.03", now=10, action="open")
        self.assertEqual(q, "0.03")
        return g.store.replicate(self.peer)

    def test_unmatched_order_and_restored_protection(self):
        with Guard(self.local) as g:
            self.start(g)
            extra = replace(EMPTY, increasing="0.03", local_match=False)
            for now in (11, 13):
                read(g, now, extra, local_match=False)
            notices = [json.loads(p.read_bytes()) for p in g.store.events.iterdir()]
            self.assertTrue(any(e["kind"] == "unresolved" and e["symbol"] == A and
                                e["quantity"] == "0.03" for e in notices))
            self.assertFalse(read(g, 14, SMALL).flat)
            self.assertNotIn(A, g.store.pending(14))

    def test_protected_position_clears_nonforced_gap(self):
        with Guard(self.local) as g:
            self.start(g)
            exposed = replace(SMALL, protective="0", local_match=False, quote=False)
            for now in (11, 13):
                read(g, now, exposed, local_match=False)
            self.assertIn(A, g.store.pending(13))
            self.assertFalse(read(g, 14, SMALL).flat)
            self.assertNotIn(A, g.store.pending(14))

    def test_empty_exchange_after_unlinked_reduction_needs_original_receipt(self):
        with Guard(self.local) as g:
            self.start(g)
            exposed = replace(SMALL, protective="0", local_match=False)
            read(g, 11, exposed, local_match=False)
            self.assertIn(EXIT, read(g, 13, exposed, local_match=False).tasks)
            self.assertFalse(read(g, 14, EMPTY).flat)
            self.assertTrue(g.active_entries(14))
            self.assertIn(A, g.store.pending(14))
            exported = _export(g.store.events.resolve(), "check", REASONS, {})
            self.assertEqual(exported["invalid"], 0)
            self.assertTrue(any("原单" in n["reason"] and n["quantity"] == "0"
                                for n in exported["records"].values()))

    def halt(self):
        with Guard(self.local) as g:
            g.provision(Sample("100", 100, "balance", 100, (), True), Policy(10, "0"), 100)
            self.assertEqual(g.observe(Sample("80", 101, "balance", 101, (), True), 101), "halt")
            tip = g.store.replicate(self.peer)
        self.path.write_text(json.dumps({A: {"since": 101}}))
        return tip

    def notices(self):
        rows = [json.loads(p.read_bytes()) for p in (self.local / "events").glob("*.json")]
        return [r for r in rows if r["kind"] == "unresolved" and r["symbol"] == A]

    def test_partial_reduction(self):
        with Guard(self.local) as g:
            self.start(g)
            self.path.write_text("{bad")
            self.assertIn(EXIT, read(g, 11, LARGE, interval=2).tasks)
            self.assertIn(EXIT, read(g, 12, SMALL, interval=2).tasks)
            self.assertEqual(g.status(12), "continuity")

    def test_recovery_after_position_read(self):
        with Guard(self.local) as g:
            tip = self.start(g)
            self.path.write_text("{bad")
            self.assertIn(EXIT, read(g, 11, LARGE, interval=2).tasks)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 12)
            self.assertEqual(g.status(12), "continuity")
            self.assertIn(EXIT, read(g, 12, SMALL, interval=2).tasks)

    def test_recovery_after_order_read(self):
        with Guard(self.local) as g:
            tip = self.start(g)
            self.path.write_text("{bad")
            report = Receipt("r1", "order-1", A, "0.04", "0.01", "0.01", "long", True,
                             "0.01", "stop", "99.9", True, True, True, "fill", 11)
            g.receipt(report, 11)
            self.assertFalse(g.first_complete)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 12)
            self.assertEqual(g.status(12), "continuity")
            self.assertIn(EXIT, read(g, 12, SMALL, interval=2).tasks)

    def test_halt_notice_once(self):
        tip = self.halt()
        unavailable = replace(EMPTY, position="0.01", quote=False)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 102)
            for now in (102, 104, 110):
                plan = read(g, now, unavailable)
                self.assertEqual(g.status(now), "halt")
                self.assertIn(A, plan.pending)
                self.assertNotIn(EXIT, plan.tasks)
            self.assertEqual([(n["ts"], n["quantity"]) for n in self.notices()], [(104, "0.01")])
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 111)
            self.assertEqual(g.store.pending(111)[A]["since"], 102)
            self.assertIn(EXIT, read(g, 111, SMALL).tasks)
            self.assertEqual(g.status(111), "halt")

    def test_notice_across_restart(self):
        tip = self.halt()
        row = replace(SMALL, quote=False)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 102)
            self.assertIn(A, read(g, 102, row).pending)
            self.assertFalse(self.notices())
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 104)
            plan = read(g, 104, row)
            self.assertFalse(plan.flat)
            self.assertNotIn(EXIT, plan.tasks)
            self.assertEqual([n["quantity"] for n in self.notices()], ["0.01"])
            self.assertEqual(g.store.pending(104)[A]["since"], 102)
            self.assertIn(EXIT, read(g, 105, SMALL).tasks)
            self.assertEqual(g.status(105), "halt")

    def test_halt_readback_watermark(self):
        tip = self.halt()
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 102)
            self.assertIn(EXIT, read(g, 102, SMALL).tasks)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 103)
            plan = g.inspect(
                Readback((EMPTY,), 101, "earlier", True, True, True), 103, 1)
            self.assertFalse(plan.flat)
            self.assertIn(A, plan.pending)
            self.assertIn(EXIT, read(g, 104, SMALL).tasks)
            self.assertEqual(g.status(104), "halt")

    def test_last_confirmed_amount(self):
        with Guard(self.local) as g:
            self.start(g)
            read(g, 11, replace(LARGE, increasing="0.02"))
            plan = read(g, 12, replace(EMPTY, other_orders=1))
            self.assertIn((A, "clear_residual_orders"), plan.tasks)
            self.assertFalse(plan.flat)
            self.assertEqual([n["quantity"] for n in self.notices()], ["0"])
            pending = g.store.pending(12)[A]
            self.assertEqual(pending["quantity"], "0")
            self.assertFalse(pending.get("remainder"))

    def test_incomplete_read_keeps_previous_amount(self):
        with Guard(self.local) as g:
            self.start(g)
            read(g, 11, replace(LARGE, increasing="0.02"))
            for now, (row, changes) in enumerate((
                (replace(EMPTY, known=False), {}), (replace(EMPTY, local_match=False), {}),
                (EMPTY, {"complete": False}),
            ), start=12):
                self.assertFalse(read(g, now, row, **changes).flat)
                pending = g.store.pending(now)[A]
                self.assertEqual((pending["quantity"], pending["remainder"]), ("0.04", "0.02"))

    def test_other_symbol_survives_read_recovery(self):
        with Guard(self.local) as g:
            tip = self.start(g)
            g.store.save_pending({B: dict(since=10, side="short", quantity="3", forced=True)})
            original, raw = self.path.read_bytes(), Path.read_bytes

            def unavailable(path):
                if path == self.path:
                    raise OSError("临时不可读")
                return raw(path)

            with patch.object(Path, "read_bytes", unavailable):
                self.assertIn(EXIT, read(g, 11, LARGE, complete=False).tasks)
            self.assertEqual(self.path.read_bytes(), original)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 12)
            both = read(g, 12, SMALL, replace(SMALL, symbol=B, side="short"))
            self.assertIn((B, "reduce_only_exit"), both.tasks)
            self.assertIn(EXIT, both.tasks)
            self.assertEqual(g.status(12), "continuity")

    def entered(self, g):
        self.start(g)
        fill = Receipt("r1", "order-1", A, "0.03", "0.03", "0.03", "long", True,
                       "0.01", "stop", "99.9", True, True, True, "fill", 11)
        self.assertEqual(g.receipt(fill, 11), "verified")

    def test_retained_exit(self):
        with Guard(self.local) as g:
            self.entered(g)
            self.assertIn(EXIT, read(g, 12, LARGE).tasks)
            tip = g.store.replicate(self.peer)
        self.path.write_text("{bad")
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 13)
            self.assertNotEqual(g.status(13), "ready")
            self.assertIn(EXIT, read(g, 13, SMALL).tasks)

    def test_retained_expected_symbol(self):
        with Guard(self.local) as g:
            self.entered(g)
            self.assertIn(EXIT, read(g, 12, LARGE).tasks)
            tip = g.store.replicate(self.peer)
        self.path.write_text("{bad")
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 13)
            missing = read(g, 13)
            self.assertFalse(missing.flat)
            self.assertIn(A, missing.pending)

    def test_retained_entry_size(self):
        with Guard(self.local) as g:
            self.entered(g)
            self.assertNotIn(EXIT, read(g, 12, SMALL).tasks)
            tip = g.store.replicate(self.peer)
        self.path.write_text("{bad")
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 13)
            self.assertNotIn(EXIT, read(g, 13, SMALL).tasks)
            self.assertIn(EXIT, read(g, 14, LARGE).tasks)
            self.assertNotEqual(g.status(14), "ready")

    def test_latest_clearance_survives_file_recovery(self):
        before = Readback((replace(LARGE, increasing="0.02"),), 12, "old", True, True, True)
        with Guard(self.local) as g:
            self.entered(g)
            self.assertIn(EXIT, g.inspect(before, 12, 1).tasks)
            tip = g.store.replicate(self.peer)
            raw = Path.read_bytes

            def unavailable(path):
                if path == self.path:
                    raise OSError("临时不可读")
                return raw(path)

            with patch.object(Path, "read_bytes", unavailable):
                read(g, 13, EMPTY)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 15)
            self.assertFalse(g.inspect(before, 15, 1).tasks)
            self.assertNotIn("0.04", [n["quantity"] for n in self.notices()])
            self.assertNotIn("0.02", [n["quantity"] for n in self.notices()])

    def disconnect(self, g):
        flow = Transfer(2, "flow", 11, "1", "100", 11, "proof", "0", "before")
        self.assertEqual(g.observe(Sample("101", 11, "balance", 11, (flow,), True), 11),
                         "continuity")

    def check_clearance(self, cause):
        with Guard(self.local) as g:
            tip = self.start(g)
            if cause == "halt":
                self.assertEqual(g.observe(Sample("80", 11, "balance", 11, (), True), 11), "halt")
                tip = g.store.replicate(self.peer)
            if cause == "unproven":
                self.disconnect(g)
            else:
                self.path.write_text("{bad")
            self.assertIn(EXIT, read(g, 11, LARGE, interval=2).tasks)
        status = "halt" if cause == "halt" else "continuity"
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 12)
            self.assertIn(EXIT, read(g, 12, SMALL).tasks)
            self.assertFalse(read(g, 13, EMPTY, complete=False).flat)
            self.assertFalse(read(g, 13, replace(EMPTY, known=False)).flat)
            self.assertFalse(read(g, 13, replace(EMPTY, protection_known=False)).flat)
            self.assertFalse(read(g, 13, replace(EMPTY, other_orders=1)).flat)
            self.assertTrue(read(g, 14, EMPTY).flat)
            self.assertFalse(g.store.pending(14))
            self.assertEqual(g.status(14), status)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 15)
            self.assertEqual(g.status(15), status)
            self.assertIsNone(g.nav)
            old = Readback((LARGE,), 12, "old", True, True, True)
            self.assertFalse(g.inspect(old, 15, 1).tasks)
            self.assertTrue(read(g, 15, EMPTY).flat)
            self.assertFalse(g.store.pending(15))

    def test_close_only_with_intact_replicas(self):
        self.check_clearance("damage")

    def test_close_only_after_halt(self):
        self.check_clearance("halt")

    def test_close_only_after_continuity_stop(self):
        self.check_clearance("unproven")

    def test_corrupt_rescue_while_stopped(self):
        with Guard(self.local) as g:
            tip = self.start(g)
            self.disconnect(g)
            (self.local / "pending.rescue").write_text("{bad")
            self.assertIn(EXIT, read(g, 11, LARGE).tasks)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 12)
            self.assertEqual(g.status(12), "continuity")
            self.assertIn(EXIT, read(g, 12, SMALL).tasks)
            self.assertTrue(read(g, 13, EMPTY).flat)

    def interrupted_repair(self, rescue):
        with Guard(self.local) as g:
            tip = self.start(g)
            if rescue:
                self.disconnect(g)
            self.assertIn(EXIT, read(g, 11, LARGE, interval=2).tasks)
            bad = self.local / ("pending.rescue" if rescue else "pending")
            self.assertTrue(bad.is_file())
            bad.write_text("{bad")
            stale = Readback((), 5, "synthetic", False, True, True)
            self.assertFalse(g.inspect(stale, 12, 2).flat)
            self.assertEqual(g.status(12), "continuity")
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 12)
            self.assertIn(EXIT, read(g, 13, SMALL, interval=2).tasks)
            self.assertTrue(read(g, 14, EMPTY, interval=2).flat)
            self.assertEqual(g.status(14), "continuity")

    def test_restore_after_stale_input(self):
        self.interrupted_repair(False)

    def test_restore_interrupted_copy(self):
        self.interrupted_repair(True)

    def test_retain_clearance_after_damaged_rescue_and_stale_input(self):
        with Guard(self.local) as g:
            self.start(g)
            self.assertIn(EXIT, read(g, 11, LARGE).tasks)
            tip = g.store.replicate(self.peer)
            self.disconnect(g)
            self.assertTrue(read(g, 13, EMPTY).flat)
            (self.local / "pending.rescue").write_text("{bad")
            older = Readback((SMALL,), 12, "older", True, True, True)
            self.assertFalse(g.inspect(older, 14, 2).tasks)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 15)
            self.assertEqual(g.status(15), "continuity")
            self.assertFalse(g.inspect(older, 15, 2).tasks)
            self.assertNotIn(EXIT, read(g, 16, SMALL).tasks)
            self.assertIn(A, read(g, 17, LARGE).pending)

    def test_duplicate_clearance_does_not_rewrite_rescue(self):
        with Guard(self.local) as g:
            self.start(g)
            self.disconnect(g)
            self.assertIn(EXIT, read(g, 11, LARGE).tasks)
            self.assertTrue(read(g, 13, EMPTY).flat)
            with patch.object(g.store, "save_pending", wraps=g.store.save_pending) as save:
                self.assertTrue(read(g, 13, EMPTY).flat)
                save.assert_not_called()
                self.assertTrue(read(g, 14, EMPTY).flat)
                save.assert_called_once()

    def test_old_rescue_never_rolls_back_an_observed_clearance(self):
        with Guard(self.local) as g:
            self.start(g)
            self.assertIn(EXIT, read(g, 11, LARGE).tasks)
            tip = g.store.replicate(self.peer)
            self.disconnect(g)
            self.assertIn(EXIT, read(g, 12, SMALL).tasks)
            path = self.local / "pending.rescue"
            previous = path.read_bytes()
            self.assertTrue(read(g, 13, EMPTY).flat)
            self.path.write_text("{bad")
            path.write_bytes(previous)
            stale = Readback((), 5, "older", False, True, True)
            self.assertFalse(g.inspect(stale, 14, 2).tasks)
            self.assertTrue(g.store.settled(A, 13))
            path.unlink()
            self.assertFalse(g.inspect(stale, 14, 2).tasks)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 15)
            self.assertTrue(g.store.settled(A, 13))
            self.assertNotIn(EXIT, read(g, 16, SMALL).tasks)
            self.assertEqual(g.status(16), "continuity")

    def test_missing_rescue_while_only_exit_evidence_is_in_memory(self):
        with Guard(self.local) as g:
            tip = self.start(g)
            self.disconnect(g)
            self.assertIn(EXIT, read(g, 11, LARGE).tasks)
            (self.local / "pending.rescue").unlink()
            stale = Readback((), 5, "older", False, True, True)
            self.assertFalse(g.inspect(stale, 12, 2).flat)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 13)
            self.assertIn(EXIT, read(g, 13, SMALL).tasks)
            self.assertEqual(g.status(13), "continuity")
