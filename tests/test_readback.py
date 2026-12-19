"""纯合成的单向逐仓只读投影，与换版订单、止损和退出核对共用结构。"""
from dataclasses import replace
import unittest

from ops.reconcile.readback import Local, V3Positions, project
from ops.release.book import Order
from ops.risk.orders import reconcile
from tests.test_protection import fixture


def inputs():
    row, snap = fixture()
    key, pair = row.symbol, snap.margin["symbol"]
    raw = dict(symbol=key, positionSide="BOTH", positionAmt="1.25", entryPrice="10")
    position = dict(info=raw, symbol=pair, hedged=False, side="long", contracts=1.25,
                    contractSize=1, marginMode="isolated")
    info = dict(symbol=key, positionSide="BOTH", orderId=9, clientOrderId="entry", side="BUY",
                reduceOnly=False, type="LIMIT", status="PARTIALLY_FILLED", origQty="2", executedQty="1.25")
    order = dict(info=info, symbol=pair, id="9", clientOrderId="entry", side="buy", type="limit",
                 status="open", reduceOnly=False, amount=2, filled=1.25, remaining=.75)
    entry = Order("9", "t", key, "buy", "entry", "2", "1.25", False)
    local = Local("long", "1.25", (entry,), snap, True, True, True, False)
    return dict(raw_positions=(raw,), positions=(position,), ordinary=(order,), conditional=snap.listed,
                local={key: local}, at=50, reference="sim", complete=True,
                running=True, stopping=False, now=51, max_age=1)


def plan(view):
    return reconcile(view, halted=True, forced=set(), expected={"AAAUSDT"}, now=51, max_age=1)


class TestReadback(unittest.TestCase):
    def test_only_explicit_flat_with_both_complete_order_lists(self):
        a = inputs()
        item = a["local"]["AAAUSDT"]
        cold = replace(item.protection, listed=(), local=(), details=())
        zero = dict(a["raw_positions"][0], positionAmt="0", entryPrice="0")
        a.update(raw_positions=(zero,), positions=(), ordinary=(), conditional=(),
                 local={"AAAUSDT": replace(item, quantity="0", orders=(), protection=cold)})
        self.assertTrue(plan(project(**a)).flat)
        for bad in (dict(raw_positions=()), dict(raw_positions=(zero, zero)), dict(ordinary=None),
                    dict(conditional=None), dict(positions=None), dict(complete=False),
                    dict(conditional=({"info": {"symbol": "OTHERUSDT"}},)), dict(at=49)):
            with self.subTest(bad=bad):
                view = project(**{**a, **bad})
                self.assertFalse(view.complete)
                self.assertFalse(plan(view).flat)

    def test_v3_omission_requires_the_complete_account_and_local_zero(self):
        a = inputs()
        item = a["local"]["AAAUSDT"]
        cold = replace(item.protection, listed=(), local=(), details=())
        snapshot = V3Positions([], 50, "sim", frozenset({"AAAUSDT"}), True, True, True, True)
        empty = replace(item, quantity="0", orders=(), protection=cold)
        a.update(raw_positions=snapshot, positions=(), ordinary=(), conditional=(),
                 local={"AAAUSDT": empty})
        self.assertTrue(plan(project(**a)).flat)
        failed = {"AAAUSDT": replace(empty, protection_failed=True)}
        implicit = project(**{**a, "local": failed})
        explicit = project(**{**a, "local": failed, "raw_positions":
                              (dict(symbol="AAAUSDT", positionSide="BOTH", positionAmt="0", entryPrice="0"),)})
        self.assertEqual(implicit, explicit)
        self.assertTrue(plan(implicit).flat)
        for raw in ([], (), None, {"code": -1}, replace(snapshot, rows={"code": -1}),
                    replace(snapshot, success=False), replace(snapshot, unfiltered=False),
                    replace(snapshot, all_pages=False), replace(snapshot, coherent=False),
                    replace(snapshot, targets=frozenset({"BBBUSDT"})), replace(snapshot, at=49),
                    replace(snapshot, reference="other"), replace(snapshot, success=1)):
            with self.subTest(raw=raw):
                v = project(**{**a, "raw_positions": raw})
                self.assertFalse(v.complete or v.exposures or plan(v).flat)
        for update in (dict(complete=False), dict(positions=None), dict(ordinary=None),
                       dict(conditional=None), dict(ordinary=inputs()["ordinary"]),
                       dict(conditional=item.protection.listed), dict(positions=inputs()["positions"])):
            with self.subTest(update=update):
                v = project(**{**a, **update})
                self.assertFalse(v.complete or v.exposures or plan(v).flat)
        pending = project(**{**a, "local": {"AAAUSDT": replace(empty, orders=item.orders)}})
        self.assertTrue(pending.complete)
        self.assertFalse(pending.exposures[0].local_match)
        self.assertFalse(plan(pending).flat)
        self.assertIn("AAAUSDT", plan(pending).pending)
        for row in (item, replace(empty, known=False),
                    replace(empty, quantity="0.01"), replace(empty, protection=item.protection),
                    replace(empty, protection=replace(cold, complete=False))):
            with self.subTest(row=row):
                v = project(**{**a, "local": {"AAAUSDT": row}})
                self.assertFalse(v.complete or v.exposures or plan(v).flat)

    def test_v3_omission_never_hides_real_exposure_or_survives_a_later_batch_error(self):
        a = inputs()
        item = a["local"]["AAAUSDT"]
        margin = dict(symbol="BBB/USDT:USDT", marginMode="isolated",
                      info=dict(symbol="BBBUSDT", marginType="ISOLATED"))
        cold = replace(item.protection, margin=margin, listed=(), local=(), details=())
        b = replace(item, side="short", quantity="0", orders=(), protection=cold)
        a["local"] = {"BBBUSDT": b, "AAAUSDT": item}
        a["raw_positions"] = V3Positions(a["raw_positions"], 50, "sim", frozenset(a["local"]),
                                         True, True, True, True)
        view = project(**a)
        self.assertTrue(view.complete)
        self.assertEqual({r.symbol: r.position for r in view.exposures}, {"AAAUSDT": "1.25", "BBBUSDT": "0"})
        self.assertIn(("AAAUSDT", "reduce_only_exit"), plan(view).tasks)
        a["conditional"] = ()
        view = project(**a)
        self.assertFalse(view.complete)
        self.assertEqual([r.symbol for r in view.exposures], ["AAAUSDT"])
        self.assertIn(("AAAUSDT", "reduce_only_exit"), plan(view).tasks)

    def test_v3_zero_does_not_depend_on_or_release_the_first_slot(self):
        from tempfile import TemporaryDirectory
        from ops.risk.guard import Guard
        from ops.risk.nav import Policy
        from tests.test_risk_orders import FILL, RULE, reserve, sample

        a = inputs()
        item = a["local"]["AAAUSDT"]
        snap = replace(item.protection, listed=(), local=(), details=())
        a.update(raw_positions=V3Positions((), 50, "sim", frozenset(a["local"]), True, True, True, True),
                 positions=(), ordinary=(), conditional=(),
                 local={"AAAUSDT": replace(item, quantity="0", orders=(), protection=snap)})
        with TemporaryDirectory() as directory, Guard(directory) as g:
            g.provision(sample("100", 49), Policy(5, "0"), 49)
            self.assertEqual(reserve(g, rules=replace(RULE, at=49), now=49), "0.03")
            view = project(**a)
            self.assertEqual(view.exposures[0].position, "0")
            self.assertFalse(g.inspect(view, 51, 2).flat)
            self.assertEqual(len(g.active_entries(51)), 1)
            terminal = replace(FILL, filled="0", position="0", at=50, fee=None,
                               stop_ref=None, held_equity=None)
            self.assertEqual(g.receipt(terminal, 51), "verified")
            self.assertTrue(g.inspect(view, 51, 2).flat)
            self.assertFalse(g.first_complete)

    def test_local_identity_or_quantity_diff_is_scoped(self):
        a = inputs()
        item = a["local"]["AAAUSDT"]
        view = project(**a)
        row, = view.exposures
        self.assertTrue(view.complete and row.local_match and row.protection_known)
        self.assertEqual((row.increasing, row.protective), ("0.75", "1.25"))
        for changed in (replace(item, quantity="1.24"),
                        replace(item, orders=(replace(item.orders[0], order="10"),))):
            a["local"]["AAAUSDT"] = changed
            view = project(**a)
            self.assertTrue(view.complete and view.local_match)
            self.assertFalse(view.exposures[0].local_match)
            self.assertIn(("AAAUSDT", "cancel_increasing"), plan(view).tasks)

    def test_stop_and_ordinary_order_must_each_be_checked(self):
        a = inputs()
        stop, = a["conditional"]
        order, = a["ordinary"]
        for bad in (dict(conditional=None), dict(conditional=()), dict(conditional=(stop, stop)),
                    dict(conditional=(dict(stop, reduceOnly=False),)),
                    dict(ordinary=(dict(order, remaining=1),)), dict(ordinary=(order, order)),
                    dict(ordinary=(dict(order, info=dict(order["info"], reduceOnly=True)),))):
            with self.subTest(bad=bad):
                view = project(**{**a, **bad})
                self.assertFalse(view.complete)
                self.assertFalse(view.exposures[0].known)
                self.assertIn(("AAAUSDT", "reduce_only_exit"), plan(view).tasks)
                self.assertFalse(plan(view).flat)

    def test_ambiguous_position_does_not_create_an_exit_or_flat_confirmation(self):
        a = inputs()
        p, = a["positions"]
        for bad in ((), (p, p), (dict(p, contracts=2),), (dict(p, side="short"),),
                    (dict(p, marginMode="cross"),), (dict(p, contractSize=2),)):
            with self.subTest(positions=bad):
                view = project(**{**a, "positions": bad})
                self.assertFalse(view.complete)
                self.assertFalse(plan(view).tasks)
                self.assertFalse(plan(view).flat)

    def test_independent_exit_survives_order_or_protection_read_failure(self):
        a = inputs()
        key = "AAAUSDT"
        original = a["local"][key]
        for item, changes in ((original, {"conditional": None}), (original, {"ordinary": None}),
                              (replace(original, protection=replace(original.protection, details=())), {})):
            for failed in (True, False):
                with self.subTest(orders=changes, failed=failed, details=len(item.protection.details)):
                    v = project(**{**a, **changes, "local": {key: replace(item, protection_failed=failed)}})
                    self.assertFalse(v.complete)
                    task = reconcile(v, halted=False, forced=set(), expected={key}, now=51, max_age=1)
                    self.assertEqual((key, "reduce_only_exit") in task.tasks, failed)
                    self.assertNotIn((key, "restore_protection"), task.tasks)
                    self.assertFalse(task.flat)

    def test_fresh_coverage_conflicts_with_reported_failure(self):
        a = inputs()
        key = "AAAUSDT"
        a["local"][key] = replace(a["local"][key], protection_failed=True)
        v = project(**a)
        self.assertFalse(v.complete)
        task = reconcile(v, halted=False, forced=set(), expected={key}, now=51, max_age=1)
        self.assertFalse(task.tasks)
        self.assertIn((key, "reduce_only_exit"), plan(v).tasks)

    def test_prior_protection_failure_does_not_block_residual_cleanup(self):
        a = inputs()
        key = "AAAUSDT"
        a["local"][key] = replace(a["local"][key], quantity="0", orders=(), protection_failed=True)
        zero = dict(a["raw_positions"][0], positionAmt="0", entryPrice="0")
        a.update(raw_positions=(zero,), positions=(), ordinary=())
        resolution = plan(project(**a))
        self.assertFalse(resolution.flat)
        self.assertEqual(resolution.tasks, ((key, "clear_residual_orders"),))
        a["raw_positions"] = V3Positions((), 50, "sim", frozenset({key}), True, True, True, True)
        self.assertEqual(plan(project(**a)), resolution)
        self.assertFalse(project(**{**a, "complete": False}).exposures)
