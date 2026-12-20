"""只使用人工合成回报，演练本机状态机。不发送委托。"""
from dataclasses import fields, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ops.risk.guard import Guard
from ops.risk.nav import Policy, Sample
from ops.risk.orders import Checks, FirstEntry, RuleControl, Exposure, Minimum, Readback, Receipt, reconcile


A, B = "AAAUSDT", "BBBUSDT"
RULE = Minimum(A, "market", "0.01", "0.01", "10", "5", "0.01", "240", "500", 10, "rules")
FIRST = FirstEntry(version="v", account="v", native="v", independent_net=("v", "0.0001"),
                   unbiased="v", loaded_minimum="v", halt_rehearsal="v", protection="v")
OK = Checks(candidate=FIRST, **{f.name: True for f in fields(Checks) if f.name != "candidate"})
ZERO = Exposure(A, "long", "0", "0", "0", 0, True, True, True, True)
PART = replace(ZERO, position="0.01", increasing="0.02")
FILL = Receipt("r1", "order-1", A, "0.03", "0.03", "0.03", "long", True, "0.01", "stop",
               "99.9", True, True, True, "fill", 11)


def sample(amount, at):
    return Sample(amount, at, "snapshot", at, (), True)


def reserve(g, request_id="r1", **kwargs):
    values = dict(side="long", rules=RULE, checks=OK, confirm=lambda: True,
                  size=lambda: "0.03", now=10, action="open")
    values.update(kwargs)
    return g.reserve(request_id=request_id, **values)


def view(*rows, now=11, **updates):
    return replace(Readback(rows, now, "readback", True, True, True), **updates)


def error():
    raise RuntimeError("演练回调报错")


class OrderTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.local, self.peer = Path(work.name) / "engine", Path(work.name) / "mirror"
        with Guard(self.local) as g:
            g.provision(sample("100", 10), Policy(10, "0"), 10)
            self.tip = g.store.replicate(self.peer)

    def start(self):
        g = self.enterContext(Guard(self.local))
        g.recover(self.peer, self.tip, 10)
        self.assertEqual(g.observe(sample("100", 10), 10), "ready")
        return g

    def events(self):
        return [json.loads(f.read_text()) for f in (self.local / "events").glob("*.json")]

    def test_retry_after_first_receipt_notice_fault(self):
        from unittest.mock import patch
        from ops.risk import store
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 10)
            g.observe(sample("100", 10), 10)
            reserve(g)
            before = g.store.tip
            with patch.object(store, "_atomic", side_effect=OSError):
                with self.assertRaises(OSError):
                    g.receipt(FILL, 11)
            self.assertEqual(before, g.store.tip)
            self.assertEqual(g.receipt(FILL, 11), "verified")
            self.assertTrue(g.first_complete)
            self.tip = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 11)
            entry, = g.active_entries(11)
            self.assertEqual((entry.order_id, entry.filled, entry.receipt_complete),
                             (FILL.order_id, FILL.filled, True))
            self.assertTrue(g.first_complete)
            self.assertEqual(len(self.events()), 2)

    def test_limit_notice_fault_then_observe_and_retry(self):
        from unittest.mock import patch
        from ops.risk import store
        g = self.start()
        receipt = self.limit_entry(g)
        order = self.limit_order()
        with patch.object(store, "_atomic", side_effect=OSError):
            with self.assertRaises(OSError):
                g.limit_receipt(receipt, order, 13)
        g.observe(sample("100", 13), 13)
        entry, = g.active_entries(13)
        self.assertEqual((entry.order_id, entry.filled), (None, "0"))
        self.assertEqual(g.limit_receipt(receipt, order, 13), "pending")
        tip = g.store.tip
        self.assertEqual(g.limit_receipt(receipt, order, 13), "pending")
        self.assertEqual(tip, g.store.tip)
        self.assertEqual(len(self.events()), 1)

    def limit_order(self, quantity="6.25", filled="2", order_id=21):
        left = float(quantity) - float(filled)
        info = dict(symbol=A, clientOrderId="live", orderId=order_id, type="LIMIT", side="BUY",
                    positionSide="BOTH", reduceOnly=False, status="PARTIALLY_FILLED", price="10",
                    origQty=quantity, executedQty=filled)
        return dict(symbol="AAA/USDT:USDT", clientOrderId="live", id=str(order_id), type="limit",
                    side="buy", reduceOnly=False, status="open", price=10., amount=float(quantity),
                    filled=float(filled), remaining=left, info=info)

    def limit_entry(self, g):
        rule = Minimum(A, "limit", ".25", ".25", "40", "60", "6.25", "", "10", 10, "sim")
        self.assertEqual(reserve(g, "live", now=12, rules=rule, size=lambda: "6.25"), "6.25")
        return replace(FILL, request_id="live", order_id="21", original="6.25", filled="2",
                       position="2", terminal=False, orders_clear=False, at=13)

    def test_active_entry_and_late_fill(self):
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 10)
            g.observe(sample("100", 10), 10)
            reserve(g, "closed")
            self.assertEqual(g.receipt(replace(FILL, request_id="closed", filled="0", position="0"),
                                       11), "verified")
            first = self.limit_entry(g)
            self.tip = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 13)
            entry, = g.active_entries(13)
            self.assertEqual((entry.request_id, entry.quantity, entry.order_id), ("live", "6.25", None))
            self.assertEqual(g.limit_receipt(first, self.limit_order(), 13), "pending")
            self.tip = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 13)
            self.assertEqual(g.limit_receipt(first, self.limit_order(), 13), "pending")
            self.assertEqual(g.store.tip, self.tip)
            self.assertEqual(g.observe(sample("80", 14), 14), "halt")
            late = replace(first, filled="4", at=14)
            self.assertEqual(g.limit_receipt(late, self.limit_order(filled="4"), 14), "pending")
            self.assertEqual(g.limit_receipt(replace(first, at=14), self.limit_order(), 14), "unknown")
            entry, = g.active_entries(14)
            self.assertEqual((entry.order_id, entry.filled), ("21", "4"))
            self.assertEqual(g.status(14), "halt")
            self.assertIsNone(reserve(g, "again", now=14))
            self.assertEqual(len([e for e in self.events() if e["kind"] == "first_fill"]), 1)

    def test_limit_order_requires_exchange_identity(self):
        g = self.start()
        first = self.limit_entry(g)
        order = self.limit_order()
        for change in (dict(clientOrderId="old"), dict(symbol="BBB/USDT:USDT"), dict(id="22"),
                       dict(side="sell"), dict(price=9), dict(amount=6.428), dict(filled=3),
                       dict(remaining=0), dict(reduceOnly=True), dict(status="closed"), dict(info={})):
            self.assertEqual(g.limit_receipt(first, dict(order, **change), 13), "unknown")
        for change in (dict(clientOrderId="old"), dict(symbol=B), dict(orderId=22), dict(side="SELL"),
                       dict(price="9"), dict(origQty="6"), dict(executedQty="1"), dict(type="MARKET"),
                       dict(positionSide="LONG"), dict(reduceOnly=True), dict(status="FILLED")):
            altered = dict(order, info=dict(order["info"], **change))
            self.assertEqual(g.limit_receipt(first, altered, 13), "unknown")
        self.assertIsNone(g.active_entries(13)[0].order_id)
        self.assertEqual(g.limit_receipt(first, order, 13), "pending")
        other = replace(first, order_id="22")
        self.assertEqual(g.limit_receipt(other, self.limit_order(order_id=22), 13), "mismatch")
        self.assertEqual(g.active_entries(13)[0].order_id, "21")

    def test_limit_order_preserves_oversize_exit(self):
        g = self.start()
        first = replace(self.limit_entry(g), original="6.5")
        self.assertEqual(g.limit_receipt(first, self.limit_order(quantity="6.5"), 13), "exit")
        self.assertIn((A, "reduce_only_exit"), g.inspect(view(replace(PART, position="2"), now=13),
                                                        13, 1).tasks)

    def test_lost_entry_history_is_not_empty(self):
        with Guard(self.local) as g:
            g.recover(self.peer, "wrong", 10)
            with self.assertRaises(ValueError):
                g.active_entries(10)

    def test_two_active_slots_and_terminal_partial(self):
        g = self.start()
        reserve(g)
        self.assertEqual(g.receipt(FILL, 11), "verified")
        rule = Minimum(B, "limit", ".25", ".25", "40", "60", "6.25", "", "10", 10, "sim")
        self.assertEqual(reserve(g, "live", now=12, rules=rule, size=lambda: "6.25", side="short"),
                         "6.25")
        self.assertEqual([e.request_id for e in g.active_entries(12)], ["r1", "live"])
        order = self.limit_order()
        order.update(symbol="BBB/USDT:USDT", side="sell", status="canceled")
        order["info"].update(symbol=B, side="SELL", status="CANCELED")
        result = replace(FILL, request_id="live", order_id="21", symbol=B, side="short", position="2",
                         filled="2", original="6.25", orders_clear=False, at=13)
        self.assertEqual(g.limit_receipt(replace(result, terminal=False), order, 13), "unknown")
        self.assertEqual(g.limit_receipt(result, order, 13), "verified")
        latest = g.active_entries(13)[1]
        self.assertEqual((latest.order_id, latest.filled, latest.receipt_complete), ("21", "2", True))
        self.assertIsNone(reserve(g, "extra", now=13, rules=rule, size=lambda: "6.25"))
        self.assertTrue(g.inspect(view(ZERO, replace(ZERO, symbol=B, side="short"), now=14), 14, 2).flat)
        self.assertEqual(g.active_entries(14), ())

    def test_lot_price_and_rounding(self):
        self.assertEqual(RULE.quantity(10, 1), "0.03")
        self.assertEqual(replace(RULE, kind="limit").quantity(10, 1), "0.01")
        self.assertEqual(replace(RULE, freqtrade_min_qty="0.031").quantity(10, 1), "0.04")
        self.assertEqual(replace(RULE, min_qty="0.035", step="0.025").quantity(10, 1), "0.05")
        self.assertEqual(replace(RULE, mark_price="250").quantity(10, 1), "0.02")
        self.assertEqual(replace(RULE, mark_price="249.9999999999999999999999999999")
                         .quantity(10, 1), "0.03")
        for updates in [dict(max_qty="0.02"), dict(at=8), dict(step="0"), dict(kind=""),
                        dict(rule_ref=""), dict(mark_price=""), dict(min_qty="NaN")]:
            with self.assertRaises(ValueError):
                replace(RULE, **updates).quantity(10, 1)

    def test_minimum_only_uses_verified_evidence_not_research_diagnostics(self):
        g = self.start()
        # 同一份已核净额。开发联合未过、收益集中、去最佳月为负、无排队实测
        # 均不改变核准输入。该模拟不构成实际成交，未取得增加仓位的资格。
        self.assertIsNone(reserve(g, checks=replace(OK, candidate=True)))
        for field in ("account", "native", "unbiased", "loaded_minimum", "halt_rehearsal", "protection"):
            for missing in (None, "old"):
                with self.subTest(field=field, value=missing):
                    proof = replace(FIRST, **{field: missing})
                    self.assertIsNone(reserve(g, checks=replace(OK, candidate=proof)))
        for net in (None, ("old", "1"), ("v", "0"), ("v", "-0.01"), ("v", "NaN")):
            proof = replace(FIRST, independent_net=net)
            self.assertIsNone(reserve(g, checks=replace(OK, candidate=proof)))
        self.assertEqual(reserve(g), "0.03")
        self.assertFalse(g.first_complete)

    def test_only_predeclared_rule_control_may_lack_positive_net(self):
        g = self.start()
        control = RuleControl("v", True, True, "对照完成", False)
        proof = replace(FIRST, independent_net=None, control=control)
        for invalid in (None, True, replace(control, baseline_version="other"),
                        replace(control, registered_before_results=False),
                        replace(control, worth_sampling=False), replace(control, end_condition=""),
                        replace(control, ended=True)):
            self.assertIsNone(reserve(g, checks=replace(OK, candidate=replace(proof, control=invalid))))
        stopped = replace(FIRST, control=replace(control, ended=True))
        self.assertIsNone(reserve(g, checks=replace(OK, candidate=stopped)))
        for key in ("account", "native", "unbiased", "loaded_minimum", "halt_rehearsal", "protection"):
            self.assertIsNone(reserve(g, checks=replace(OK, candidate=replace(proof, **{key: None}))))
        self.assertIsNone(reserve(g, checks=replace(OK, candidate=proof), size=lambda: "0.04"))
        self.assertEqual(reserve(g, checks=replace(OK, candidate=proof)), "0.03")
        self.assertFalse(g.first_complete)

    def test_callbacks_and_every_check_must_pass(self):
        g = self.start()
        for test in fields(Checks):
            self.assertIsNone(reserve(g, checks=replace(OK, **{test.name: False})))
        for kwargs in [dict(confirm=error), dict(size=error), dict(confirm=lambda: False),
                       dict(size=lambda: "0.030000000001"), dict(size=lambda: "0.02"),
                       dict(size=lambda: "NaN"), dict(size=lambda: None),
                       dict(action="add"), dict(action="reprice")]:
            self.assertIsNone(reserve(g, **kwargs))
        self.assertEqual(reserve(g), "0.03")

    def test_unknown_result_occupies_one_slot_across_restart(self):
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 10)
            g.observe(sample("100", 10), 10)
            self.assertEqual(reserve(g), "0.03")
            self.tip = g.store.replicate(self.peer)
        g = self.start()
        self.assertIsNone(reserve(g))
        self.assertIsNone(reserve(g, "r2", rules=replace(RULE, symbol=B)))
        self.assertFalse(g.inspect(view(ZERO), 11, 2).flat)
        self.assertEqual(g.receipt(replace(FILL, filled="0", position="0", terminal=False),
                                   11), "pending")
        self.assertIsNone(reserve(g, "r2"))
        self.assertEqual(g.receipt(replace(FILL, filled="0", position="0"), 11), "verified")
        self.assertFalse(g.first_complete)
        self.assertIsNone(reserve(g, "r1", now=11))
        self.assertEqual(reserve(g, "r2", now=11), "0.03")

    def test_verified_partial_final_fill_allows_concurrency(self):
        g = self.start()
        reserve(g)
        filled = replace(FILL, filled="0.01", position="0.01", orders_clear=False)
        self.assertEqual(g.receipt(replace(filled, terminal=False), 11), "pending")
        self.assertFalse(g.first_complete)
        self.assertEqual(g.receipt(filled, 11), "verified")
        self.assertTrue(g.first_complete)
        self.assertEqual(reserve(g, "r2", now=11, rules=replace(RULE, symbol=B)), "0.03")
        self.assertEqual(len(self.events()), 2)
        self.assertEqual(self.events()[0]["kind"], "first_fill")

    def test_missing_stop_can_be_supplemented_only_after_flat(self):
        g = self.start()
        reserve(g)
        result = replace(FILL, stop_ref=None)
        self.assertEqual(g.receipt(result, 11), "pending")
        self.assertIsNone(reserve(g, "r2", now=11))
        self.assertEqual(g.receipt(replace(result, position="0"), 11), "verified")
        self.assertFalse(g.first_complete)
        self.assertEqual(reserve(g, "r2", now=11), "0.03")
        self.assertIsNone(reserve(g, "r3", rules=replace(RULE, symbol=B), now=11))
        self.assertEqual(g.receipt(replace(FILL, request_id="r2", order_id="order-2", held_equity=None), 11),
                         "verified")
        self.assertTrue(g.first_complete)
        self.assertEqual(g.first_evidence["equity"], "r1")
        self.assertEqual(g.first_evidence["stop"], "r2")

    def test_contradictions_block_until_terminal_flat_and_repaired(self):
        g = self.start()
        reserve(g)
        bad = replace(FILL, isolated=False, position="0")
        self.assertEqual(g.receipt(bad, 11), "mismatch")
        self.assertEqual(g.receipt(replace(FILL, position="0"), 11), "mismatch")
        self.assertIsNone(reserve(g, "r2", now=11))
        self.assertEqual(g.receipt(replace(bad, repair_ref="fixed"), 11), "verified")
        self.assertFalse(g.first_complete)
        self.assertEqual(reserve(g, "r2", now=11), "0.03")

    def test_restoration_when_resuming_and_quote_is_missing(self):
        g = self.start()
        position = replace(PART, increasing="0")
        self.assertFalse(g.inspect(view(position, running=False), 11, 2).tasks)
        first = g.inspect(view(position, now=14), 14, 2)
        self.assertEqual(first.tasks, ((A, "restore_protection"),))
        missing = g.inspect(view(replace(position, quote=False), now=17), 17, 2)
        self.assertEqual(missing.tasks, ((A, "restore_protection"),))
        self.assertIn((A, "reduce_only_exit"), g.inspect(view(position, now=18), 18, 2).tasks)

    def test_oversize_requires_exit_even_without_cancellable_entry(self):
        g = self.start()
        reserve(g)
        bad = replace(FILL, original="0.04", filled="0.04", position="0.04")
        self.assertEqual(g.receipt(bad, 11), "exit")
        result = g.inspect(view(replace(ZERO, position="0.04")), 11, 2)
        self.assertEqual(result.tasks, ((A, "restore_protection"), (A, "reduce_only_exit")))
        self.assertFalse(result.flat)
        self.assertIsNone(reserve(g, "r2", now=11))
        g.receipt(replace(bad, position="0", repair_ref="fixed"), 11)
        self.assertTrue(g.inspect(view(ZERO), 11, 2).flat)
        self.assertEqual(reserve(g, "r2", now=11), "0.03")

    def test_partial_uncancellable_restart_then_halt_and_late_fills(self):
        partial = replace(FILL, filled="0.01", position="0.01", stop_ref=None,
                          terminal=False, orders_clear=False)
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 10)
            g.observe(sample("100", 10), 10)
            self.assertEqual(reserve(g), "0.03")
            self.assertEqual(g.receipt(partial, 11), "pending")
            first = g.inspect(view(PART), 11, 2)
            self.assertFalse(first.flat)
            self.assertIn((A, "restore_protection"), first.tasks)
            self.tip = g.store.replicate(self.peer)

        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 12)
            self.assertEqual(g.observe(sample("80", 12), 12), "halt")
            for action in ("open", "add", "reprice"):
                self.assertIsNone(reserve(g, "r2", now=12, action=action))
            unrelated = replace(PART, symbol=B, side="short")
            unresolved = replace(PART, quote=False, known=False)
            stopped = g.inspect(view(unresolved, unrelated, now=12, running=False), 12, 2)
            self.assertFalse(stopped.flat)
            self.assertEqual(stopped.tasks, ())
            active = g.inspect(view(unresolved, unrelated, now=13), 13, 2)
            self.assertIn((A, "cancel_increasing"), active.tasks)
            self.assertNotIn((A, "reduce_only_exit"), active.tasks)
            self.assertIn((B, "reduce_only_exit"), active.tasks)
            self.assertIn((B, "cancel_increasing"), active.tasks)
            late_fill = replace(PART, position="0.02", increasing="0.01")
            still_open = g.inspect(view(late_fill, replace(ZERO, symbol=B), now=14), 14, 2)
            self.assertFalse(still_open.flat)
            self.assertIn((A, "reduce_only_exit"), still_open.tasks)
            self.assertIn((A, "cancel_increasing"), still_open.tasks)
            self.assertIn((A, "restore_protection"), still_open.tasks)
            self.assertEqual(still_open.pending, (A,))
            # 脱机阶段只核对本地事件，不能用已产生的平仓意向冒充归零。
            alerts = self.events()
            self.assertEqual({e["kind"] for e in alerts}, {"first_fill", "halt", "unresolved"})
            self.assertEqual({e["quantity"] for e in alerts if e["kind"] == "unresolved"},
                             {"0.01", "0.02"})
            final = replace(FILL, filled="0.02", position="0", at=15, stop_ref=None)
            self.assertEqual(g.receipt(final, 15), "verified")
            self.assertFalse(g.inspect(view(replace(ZERO, other_orders=1), now=15), 15, 2).flat)
            self.assertFalse(g.inspect(view(ZERO, local_match=False, now=16), 16, 2).flat)
            self.assertTrue(g.inspect(view(ZERO, now=17), 17, 2).flat)
            self.tip = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 18)
            self.assertEqual(g.observe(sample("120", 18), 18), "halt")
            self.assertIsNone(reserve(g, "r3", now=18))

    def test_flat_requires_zero_readback_and_stop_restoration_is_independent(self):
        def plan(readback, halt=False):
            return reconcile(readback, halted=halt, forced=set(), expected={A}, now=11, max_age=1)

        for readback in (view(), view(ZERO, complete=False), view(ZERO, now=9),
                         view(replace(ZERO, known=False)), view(replace(ZERO, protective="0.1")),
                         view(replace(ZERO, local_match=False)), view(ZERO, exchange_ref="")):
            self.assertFalse(plan(readback, True).flat)
        self.assertTrue(plan(view(ZERO), True).flat)
        failed = replace(PART, protection_failed=True)
        self.assertIn((A, "reduce_only_exit"), plan(view(failed)).tasks)
        self.assertIn((A, "restore_protection"), plan(view(PART)).tasks)
        self.assertNotIn((A, "reduce_only_exit"), plan(view(PART)).tasks)
        # 退出路径独立，不依赖任何策略回调。
        self.assertIn((A, "reduce_only_exit"), plan(view(PART), True).tasks)

    def test_scoped_mismatch_keeps_other_verified_entries_independent(self):
        g = self.start()
        self.assertEqual(reserve(g), "0.03")
        self.assertEqual(g.receipt(FILL, 11), "verified")
        a = replace(ZERO, position="0.03", protective="0.03", local_match=False)
        b = replace(ZERO, symbol=B)
        self.assertEqual(g.inspect(view(a, b, now=12), 12, 2).pending, (A,))
        self.assertIsNone(reserve(g, "more", now=12))
        self.assertEqual(reserve(g, "other", rules=replace(RULE, symbol=B), now=12), "0.03")
        # 即使 A 已归零，也须等本地同步。B 的独立在途槽位不能丢。
        mismatch = replace(ZERO, local_match=False)
        self.assertEqual(g.inspect(view(mismatch, b, now=13), 13, 2).pending, (A, B))
        self.assertIsNone(reserve(g, "retry", now=13))
        self.assertIsNone(reserve(g, "again", rules=replace(RULE, symbol=B), now=13))
        self.assertEqual(g.inspect(view(ZERO, b, now=14), 14, 2).pending, (B,))
        self.assertEqual(reserve(g, "retry", now=14), "0.03")

    def test_scoped_difference_survives_recovery_without_an_active_order(self):
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 10)
            g.observe(sample("100", 10), 10)
            self.assertEqual(reserve(g), "0.03")
            self.assertEqual(g.receipt(FILL, 11), "verified")
            self.assertTrue(g.inspect(view(ZERO), 11, 2).flat)
            self.assertEqual(g.active_entries(11), ())
            self.assertEqual(g.inspect(view(replace(ZERO, local_match=False), now=12),
                                       12, 2).pending, (A,))
            tip = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 13)
            self.assertEqual(g.observe(sample("100", 13), 13), "ready")
            self.assertIsNone(reserve(g, "retry", now=13))
            self.assertEqual(reserve(g, "other", rules=replace(RULE, symbol=B), now=13), "0.03")

    def test_scoped_mismatch_requires_verified_first_and_independent_protection(self):
        g = self.start()
        self.assertEqual(reserve(g), "0.03")
        a = replace(ZERO, position="0.03", protective="0.03", local_match=False)
        b = replace(ZERO, symbol=B)
        g.inspect(view(a, b), 11, 2)
        self.assertFalse(g.first_complete)
        self.assertIsNone(reserve(g, "other", rules=replace(RULE, symbol=B), now=11))
        self.assertEqual(g.receipt(FILL, 11), "verified")
        for current in (
            view(a, b, complete=False), view(a, b, local_match=False),
            view(a, b, running=False), view(a, b, stopping=True), view(a, b, stopping=None),
            view(a, replace(b, protection_known=False)), view(a, replace(b, protection_failed=True)),
            view(replace(a, known=False), b), view(replace(a, manageable=False), b),
            view(replace(a, local_match=None), b), view(replace(a, protection_known=False), b),
            view(replace(a, protection_failed=True), b), view(replace(a, protective="0"), b),
        ):
            with self.subTest(view=current):
                g.inspect(current, 11, 2)
                self.assertEqual(g.status(11), "hold")
                self.assertIsNone(reserve(g, "other", rules=replace(RULE, symbol=B), now=11))
        self.assertEqual(g.observe(sample("80", 12), 12), "halt")
        self.assertIn((A, "reduce_only_exit"), g.inspect(view(a, b, now=12), 12, 2).tasks)
        self.assertIsNone(reserve(g, "other", rules=replace(RULE, symbol=B), now=12))

    def test_existing_position_is_not_an_available_slot_after_first_verification(self):
        g = self.start()
        reserve(g)
        self.assertEqual(g.receipt(FILL, 11), "verified")
        self.assertTrue(g.first_complete)
        self.assertIsNone(reserve(g, "r2", now=11))
        g.inspect(view(replace(ZERO, position="0.03", protective="0.03")), 11, 2)
        self.assertIsNone(reserve(g, "r2", now=11))
        self.assertTrue(g.inspect(view(ZERO, now=12), 12, 2).flat)
        self.assertEqual(reserve(g, "r2", now=12), "0.03")

    def test_changed_original_order_never_completes_first_slot(self):
        g = self.start()
        reserve(g)
        self.assertEqual(g.receipt(replace(FILL, order_id=""), 11), "unknown")
        self.assertEqual(g.receipt(replace(FILL, terminal=False), 11), "pending")
        self.assertEqual(g.receipt(replace(FILL, order_id="other"), 11), "mismatch")
        self.assertEqual(g.receipt(FILL, 11), "mismatch")
        self.assertFalse(g.first_complete)
        self.assertIsNone(reserve(g, "r2", now=11, rules=replace(RULE, symbol=B)))

    def test_readback_oversized_position_is_tracked_until_all_clear(self):
        g = self.start()
        reserve(g)
        g.receipt(FILL, 11)
        bigger = replace(ZERO, position="0.04", protective="0.04")
        self.assertIn((A, "reduce_only_exit"), g.inspect(view(bigger), 11, 2).tasks)
        # 后续读回只剩部分，仍须减仓退出，并且要继续查撤单。
        later = g.inspect(view(PART, now=12), 12, 2)
        self.assertIn((A, "cancel_increasing"), later.tasks)
        self.assertIn((A, "reduce_only_exit"), later.tasks)
        self.assertTrue(g.inspect(view(ZERO, now=13), 13, 2).flat)
        self.assertEqual(reserve(g, "r2", now=13), "0.03")

    def test_increasing_orders_expire_or_cancel_before_stop(self):
        g = self.start()
        reserve(g)
        self.assertNotIn((A, "cancel_increasing"), g.inspect(view(PART), 11, 2).tasks)
        self.assertIn((A, "cancel_increasing"), g.inspect(view(PART, stopping=True), 11, 2).tasks)
        self.assertIn((A, "cancel_increasing"), g.inspect(view(PART, now=12), 12, 2).tasks)
        self.assertNotIn((A, "reduce_only_exit"), g.inspect(view(PART, now=12), 12, 2).tasks)

    def test_damaged_journal_does_not_disable_emergency_tasks_or_alerts(self):
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 10)
            g.observe(sample("75", 11), 11)
            g.store.path.write_bytes(b"damaged")
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 12)
            self.assertEqual(g.status(12), "halt")
            result = g.inspect(view(PART, now=12), 12, 1)
            self.assertIn((A, "reduce_only_exit"), result.tasks)
            self.assertIn((A, "cancel_increasing"), result.tasks)
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 13)
            self.assertFalse(g.inspect(view(PART, now=13), 13, 1).flat)
            self.assertFalse(g.inspect(view(now=14), 14, 1).flat)
            self.assertTrue(g.inspect(view(ZERO, now=15), 15, 1).flat)
            self.assertEqual({e["kind"] for e in self.events()},
                             {"halt", "continuity", "unresolved"})

    def test_unmanageable_exposure_is_reported_without_forcing_ordinary_exits(self):
        g = self.start()
        other = replace(PART, symbol=B, manageable=False)
        result = g.inspect(view(other), 11, 0)
        self.assertFalse(result.flat)
        self.assertFalse(result.tasks)
        self.assertEqual(g.status(11), "hold")
        self.assertEqual({e["symbol"] for e in self.events()}, {B})

    def test_aggregate_position_and_entry_remainder_cannot_exceed_minimum(self):
        g = self.start()
        reserve(g)
        result = g.inspect(view(replace(PART, increasing="0.03")), 11, 2)
        self.assertIn((A, "cancel_increasing"), result.tasks)
        self.assertIn((A, "reduce_only_exit"), result.tasks)
        self.assertEqual(g.receipt(FILL, 11), "exit")
        self.assertFalse(g.first_complete)

    def test_exit_veto_and_one_failed_cancellation_do_not_block_the_other_symbol(self):
        g = self.start()
        g.observe(sample("80", 11), 11)
        portfolio = {A: PART, B: replace(PART, symbol=B)}
        vetoes = []

        def strategy_exit(symbol):
            vetoes.append(symbol)
            return False

        def simulate(tasks, unavailable):
            # 演练执行器只改变内存样本。成功与否仍由下一次独立读回裁决。
            for pair, action in tasks:
                row = portfolio[pair]
                if action == "restore_protection":
                    row = replace(row, protective=row.position)
                elif action == "cancel_increasing" and pair != unavailable:
                    row = replace(row, increasing="0")
                elif action == "reduce_only_exit" and pair != unavailable:
                    row = replace(row, position="0")
                elif action == "clear_residual_orders":
                    row = replace(row, protective="0", other_orders=0)
                portfolio[pair] = row

        for pair in portfolio:
            self.assertFalse(strategy_exit(pair))
        self.assertEqual(vetoes, [A, B])
        for now in (11, 12):
            pending = g.inspect(view(*portfolio.values(), now=now), now, 1)
            self.assertFalse(pending.flat)
            simulate(pending.tasks, A)
        recovered = g.inspect(view(*portfolio.values(), now=13), 13, 1)
        self.assertEqual(recovered.pending, (A,))
        self.assertEqual(portfolio[B].position, "0")
        self.assertEqual(portfolio[B].increasing, "0")
        simulate(recovered.tasks, None)
        cleanup = g.inspect(view(*portfolio.values(), now=14), 14, 1)
        self.assertFalse(cleanup.flat)
        simulate(cleanup.tasks, None)
        self.assertTrue(g.inspect(view(*portfolio.values(), now=15), 15, 1).flat)
        self.assertEqual(g.status(15), "halt")

    def test_exit_obligation_after_journal_sync_and_immediate_restart(self):
        import os
        from unittest.mock import patch

        bad = replace(FILL, original="0.04", filled="0.01", position="0.01")
        smaller = replace(ZERO, position="0.01", protective="0.01")
        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 10)
            g.observe(sample("100", 10), 10)
            reserve(g)
            tip = g.store.replicate(self.peer)
            sync = os.fsync

            def fail_journal(fd):
                if os.path.samestat(os.fstat(fd), g.store.path.stat()):
                    raise OSError("演练日志同步中断")
                sync(fd)

            with patch("ops.risk.store.os.fsync", side_effect=fail_journal):
                with self.assertRaises(OSError):
                    g.receipt(bad, 11)
            self.assertTrue(g.store.unknown)
            self.assertFalse(g.first_complete)
            self.assertEqual(g.receipt(bad, 11), "unknown")
            self.assertTrue(json.loads((self.local / "pending").read_text())[A]["forced"])
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 12)
            self.assertEqual(g.status(12), "continuity")
            self.assertFalse(g.inspect(view(ZERO, now=10), 12, 2).flat)
            self.assertFalse(g.inspect(view(now=12, complete=False), 12, 2).flat)
            self.assertIn((A, "reduce_only_exit"), g.inspect(view(smaller, now=13), 13, 2).tasks)
            self.assertTrue(g.store.pending(13)[A]["forced"])
            self.assertFalse(g.inspect(view(replace(ZERO, known=False), now=14), 14, 2).flat)
            self.assertEqual(g.store.pending(14)[A]["quantity"], "0.01")
            self.assertFalse(g.inspect(view(ZERO, now=14, complete=False), 14, 2).flat)
            self.assertTrue(g.inspect(view(ZERO, now=15), 15, 2).flat)
            self.assertEqual(g.store.pending(15), {})
            self.assertEqual(g.status(15), "continuity")

    def test_exit_preserves_failed_receipt_without_releasing_on_older_data(self):
        from unittest.mock import patch
        from ops.risk import store

        g = self.start()
        reserve(g)
        before = g.store.tip
        bad = replace(FILL, original="0.04", filled="0.01", position="0.01")
        with patch.object(store, "_atomic", side_effect=OSError):
            with self.assertRaises(OSError):
                g.receipt(bad, 11)
            self.assertTrue(g.store.deferred)
        self.assertEqual(g.store.tip, before)
        self.assertIsNone(g.active_entries(11)[0].order_id)
        row = replace(ZERO, position="0.01", protective="0.01")
        self.assertIn((A, "reduce_only_exit"), g.inspect(view(row, now=12), 12, 2).tasks)
        self.assertTrue(g.store.pending(12)[A]["forced"])
        self.assertFalse(g.store.deferred)
        self.assertEqual(g.receipt(replace(bad, position="0", repair_ref="new"), 12), "unknown")
        self.assertEqual(g.receipt(replace(bad, exchange_ref="later"), 12), "unknown")
        self.assertEqual(g.receipt(bad, 12), "exit")
        self.assertEqual(g.active_entries(12)[0].order_id, bad.order_id)
        self.assertEqual(len(self.events()), 1)
        self.assertFalse(g.first_complete)
        self.assertFalse(g.inspect(view(ZERO, now=11), 12, 2).flat)
        self.assertEqual(g.receipt(replace(bad, at=12, position="0", repair_ref="flat"), 12), "exit")
        self.assertTrue(g.inspect(view(ZERO, now=12), 12, 2).flat)
        self.assertEqual(reserve(g, "r2", now=12), "0.03")

    def test_pending_flush_on_close_and_limit_retry(self):
        from unittest.mock import patch
        from ops.risk import store

        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 10)
            g.observe(sample("100", 10), 10)
            bad = replace(self.limit_entry(g), original="6.5")
            order = self.limit_order(quantity="6.5")
            tip = g.store.replicate(self.peer)
            with patch.object(store, "_atomic", side_effect=OSError):
                with self.assertRaises(OSError):
                    g.limit_receipt(bad, order, 13)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 14)
            row = replace(ZERO, position="1", protective="1")
            self.assertIn((A, "reduce_only_exit"), g.inspect(view(row, now=14), 14, 2).tasks)
            self.assertEqual(g.limit_receipt(bad, order, 14), "exit")
            self.assertFalse(g.first_complete)
            self.assertEqual(g.active_entries(14)[0].filled, "2")
            self.assertIn((A, "reduce_only_exit"), g.inspect(view(row, now=15), 15, 2).tasks)

    def test_failed_oversize_notice_survives_before_first_inspection(self):
        from unittest.mock import patch

        with Guard(self.local) as g:
            g.recover(self.peer, self.tip, 10)
            g.observe(sample("100", 10), 10)
            reserve(g)
            tip = g.store.replicate(self.peer)
            bad = replace(FILL, original="0.04", filled="0.01", position="0.01")
            with patch.object(g.store, "event", side_effect=OSError):
                with self.assertRaises(OSError):
                    g.receipt(bad, 11)
                self.assertTrue(json.loads((self.local / "pending").read_text())[A]["forced"])
                self.assertEqual(g.first_evidence, {})
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 12)
            self.assertEqual(g.receipt(FILL, 12), "exit")
            self.assertFalse(g.first_complete)
            self.assertIn((A, "reduce_only_exit"), g.inspect(view(PART, now=12), 12, 2).tasks)

    def test_incomplete_read_does_not_overwrite_other_pending_symbols(self):
        from unittest.mock import patch

        g = self.start()
        reserve(g)
        g.store.save_pending({B: dict(since=10, side="short", quantity="3", forced=True)})
        bad = replace(FILL, original="0.04", filled="0.01", position="0.01")
        self.assertEqual(g.receipt(bad, 11), "exit")
        path = self.local / "pending"
        baseline = path.read_bytes()
        read = Path.read_bytes

        def temporary_unavailable(p):
            if p == path:
                raise OSError("短时不可读")
            return read(p)

        with patch.object(Path, "read_bytes", temporary_unavailable):
            self.assertIn((A, "reduce_only_exit"), g.inspect(view(PART, now=12), 12, 2).tasks)
        self.assertEqual(path.read_bytes(), baseline)
        self.assertEqual(set(g.store.pending(12)), {A, B})
        self.assertEqual(g.status(12), "continuity")
        self.assertFalse(g.inspect(view(ZERO, now=13, complete=False), 13, 2).flat)
        self.assertEqual(g.store.pending(13)[A]["quantity"], "0.01")
