"""同一笔部分成交跨独立进程演练。所有余额、委托与回报均为合成样本。"""
from dataclasses import asdict, fields, replace
import json
from pathlib import Path
import select
import signal
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from ops.risk.guard import Guard
from ops.risk.nav import Policy, Sample, Transfer
from ops.risk.orders import Checks, Exposure, Minimum, Readback, Receipt


A, B = "AAAUSDT", "BBBUSDT"
EMPTY = Exposure(A, "long", "0", "0", "0", 0, True, True, True, True)
ALL_CHECKS = Checks(**{f.name: True for f in fields(Checks)})
FLOW = Transfer(1, "cash-in", 104, "25", "125", 104, "pre-transfer", "0", "before")


def _balance(at, total, wallet, floating, **overrides):
    row = dict(totalMarginBalance=total, totalWalletBalance=wallet,
               totalUnrealizedProfit=floating, multiAssetsMargin=False)
    row.update(overrides)
    return Sample.from_balance(row, at=at, through=at, evidence=f"equity-{at}",
                               transfers=(FLOW,) if at >= 104 else (), confirmed=True)


def _reserve(guard, at, action="open", symbol=A):
    rules = Minimum(symbol, "market", "0.01", "0.01", "1", "5", "0.01", "240", "", at, "rule")
    return guard.reserve(request_id=f"entry-{at}-{symbol}", side="long", rules=rules,
                         checks=ALL_CHECKS, confirm=lambda: True, size=lambda: "0.03",
                         now=at, action=action)


def _order(guard, at, original, filled, remaining, status, protection):
    # 仅实例化 Freqtrade 离线持久层对象。没有交易进程、网络客户端或账户配置。
    from freqtrade.persistence import Order
    raw = dict(id="entry-1", symbol="AAA/USDT:USDT", side="buy", type="market",
               amount=float(original), filled=float(filled), remaining=float(remaining),
               status=status, timestamp=101000, average=240.0)
    order = Order.parse_from_ccxt_object(raw, raw["symbol"], raw["side"])
    active = order.ft_is_open
    result = Receipt("entry-101-AAAUSDT", order.order_id, A, str(order.amount),
                     str(order.filled), str(order.filled), "long", True, "0.01",
                     "stop" if protection != "0" else None, "120" if not active else "125",
                     not active, False, True, f"order-{at}", at)
    state = guard.receipt(result, at)
    row = replace(EMPTY, position=str(order.filled),
                  increasing=str(order.remaining) if active else "0", protective=protection)
    return state, row


def _read(guard, rows, now, **overrides):
    view = Readback(tuple(rows.values()), now, f"positions-{now}", True, True, True)
    return guard.inspect(replace(view, **overrides), now, normal_interval=1)


def _apply(rows, tasks, blocked):
    # 只修改内存中的模拟交易所。每项实际结果均需再次独立核对。
    for symbol, action in tasks:
        row = rows[symbol]
        if action == "restore_protection":
            row = replace(row, protective=row.position)
        elif symbol in blocked:
            continue
        elif action == "cancel_increasing":
            row = replace(row, increasing="0")
        elif action == "reduce_only_exit":
            row = replace(row, position="0")
        elif action == "clear_residual_orders":
            row = replace(row, protective="0", other_orders=0)
        rows[symbol] = row


def _stage(root, phase, prior):
    with Guard(root / "engine") as g:
        peer = root / "replica"
        rows = {s: Exposure(**data) for s, data in prior.get("rows", {}).items()}
        evidence = {}
        if phase == "entry":
            g.provision(_balance(100, "100", "100", "0"), Policy(10, "0"), 100)
            g.observe(_balance(101, "125", "100", "25"), 101)
            size = _reserve(g, 101)
            state, rows[A] = _order(g, 102, size, "0.01", "0.02", "open", "0")
            first = _read(g, rows, 102)
            _apply(rows, first.tasks, blocked={A})
            still_open = _read(g, rows, 103)
            evidence.update(size=size, receipt=state, pending=still_open.pending,
                            attempted=first.tasks, peak=g.nav.peak)
        elif phase == "lock":
            g.recover(peer, prior["tip"], 105)
            evidence["before"] = g.observe(_balance(105, "150", "125", "25"), 105)
            evidence["slot"] = _reserve(g, 105, symbol=B)
            # 停机期间入金按 1.25 的单位净值增发 20 份。120 / 120 恰好等于峰值的 80%。
            evidence["after"] = g.observe(_balance(106, "120", "125", "-5"), 106)
            evidence.update(shares=g.nav.shares, peak=g.nav.peak, value=g.nav.value)
            _, rows[A] = _order(g, 106, prior["size"], "0.02", "0.01", "open", "0.01")
            rows[A] = replace(rows[A], quote=False, known=False)
            rows[B] = replace(EMPTY, symbol=B, side="short", position="0.02", increasing="0.01")
            evidence["stopped"] = _read(g, rows, 106, running=False).tasks
            active = _read(g, rows, 107)
            evidence["retried"] = active.tasks
            _apply(rows, active.tasks, blocked={A})
            cleanup = _read(g, rows, 108)
            _apply(rows, cleanup.tasks, blocked={A})
            still_open = _read(g, rows, 109)
            evidence.update(pending=still_open.pending, flat=still_open.flat,
                            denied=[_reserve(g, 109, a, B) for a in ("open", "add", "reprice")])
        else:
            g.recover(peer, prior["tip"], 110)
            evidence.update(locked=g.status(110), peak=g.nav.peak, shares=g.nav.shares)
            evidence["rebound"] = g.observe(_balance(110, "150", "125", "25"), 110)
            # 先模拟读回早于全停的空仓快照，即使仍在时限内也不能据此结清。
            evidence["old_flat"] = _read(g, {A: EMPTY}, 110, at=105).flat
            rows[A] = replace(rows[A], known=True, quote=True)
            retry = _read(g, rows, 111)
            evidence["retry"] = retry.tasks
            # 原始委托只部分成交，剩余量在撤单终态回报中仍非零，但已无活跃余单。
            state, rows[A] = _order(g, 111, "0.03", "0.02", "0.01", "canceled", "0.02")
            evidence["terminal"] = state
            _apply(rows, retry.tasks, blocked=set())
            residual = _read(g, rows, 112)
            evidence["residual"] = residual.flat
            _apply(rows, residual.tasks, blocked=set())
            evidence["local_mismatch"] = _read(g, rows, 113, local_match=False).flat
            final = _read(g, rows, 114)
            evidence.update(flat=final.flat, pending=final.pending, complete=g.first_complete,
                            denied=[_reserve(g, 114, a, B) for a in ("open", "add", "reprice")])
        evidence.update(rows={s: asdict(row) for s, row in rows.items()},
                        tip=g.store.replicate(peer))
        print(json.dumps(evidence), flush=True)
        if phase != "flat":
            signal.pause()  # 父测试只终止本次启动的隔离子进程


class RestartChain(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.local = self.root / "engine"

    def worker(self, phase, previous):
        command = [sys.executable, "-B", "-c",
                   'import json, pathlib, runpy, sys; '
                   'runpy.run_path("tests/test_risk_chain.py")["_stage"]('
                   'pathlib.Path(sys.argv[1]), sys.argv[2], json.loads(sys.stdin.readline()))',
                   str(self.root), phase]
        with subprocess.Popen(command, text=True, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as child:
            try:
                child.stdin.write(json.dumps(previous) + "\n")
                child.stdin.flush()
                self.assertTrue(select.select([child.stdout], [], [], 30)[0], "隔离子进程超时")
                raw = child.stdout.readline()
                if not raw:
                    self.fail(child.stderr.read())
                result = json.loads(raw)
                if phase != "flat":
                    with self.assertRaises(BlockingIOError):
                        with Guard(self.local):
                            pass
                    child.kill()
                    self.assertEqual(child.wait(timeout=10), -signal.SIGKILL)
                else:
                    self.assertEqual(child.wait(timeout=10), 0)
                return result
            finally:
                if child.poll() is None:
                    child.kill()
                    child.wait(timeout=10)

    def test_partial_fill_kill_recover_halt_kill_recover_and_verify(self):
        entry = self.worker("entry", {})
        self.assertEqual(entry["size"], "0.03")
        self.assertEqual(entry["peak"], "5/4")
        self.assertEqual(entry["receipt"], "pending")
        self.assertEqual(entry["rows"][A]["increasing"], "0.02")
        self.assertIn([A, "cancel_increasing"], entry["attempted"])
        self.assertIn([A, "restore_protection"], entry["attempted"])
        locked = self.worker("lock", entry)
        self.assertEqual(locked["before"], "ready")
        self.assertIsNone(locked["slot"])
        self.assertEqual(locked["after"], "halt")
        self.assertEqual((locked["shares"], locked["value"], locked["peak"]), ("120", "1", "5/4"))
        self.assertEqual(locked["denied"], [None] * 3)
        self.assertEqual(locked["stopped"], [])
        self.assertIn([B, "reduce_only_exit"], locked["retried"])
        self.assertNotIn([A, "reduce_only_exit"], locked["retried"])
        self.assertEqual(locked["rows"][B]["position"], "0")
        self.assertEqual(locked["rows"][B]["increasing"], "0")
        self.assertEqual(locked["rows"][A]["protective"], "0.02")
        self.assertEqual(locked["pending"], [A])
        self.assertFalse(locked["flat"])
        events = [json.loads(p.read_text()) for p in (self.local / "events").glob("*.json")]
        self.assertEqual(sum(e["kind"] == "halt" for e in events), 1)
        self.assertEqual({e["quantity"] for e in events if e["kind"] == "unresolved"
                          and e["symbol"] == A}, {"0.01", "0.02"})
        final = self.worker("flat", locked)
        self.assertEqual(final["locked"], "halt")
        self.assertEqual(final["rebound"], "halt")
        self.assertEqual((final["shares"], final["peak"]), ("120", "5/4"))
        self.assertIn([A, "cancel_increasing"], final["retry"])
        self.assertIn([A, "reduce_only_exit"], final["retry"])
        self.assertEqual(final["terminal"], "verified")
        self.assertTrue(final["complete"])
        self.assertFalse(final["old_flat"] or final["residual"] or final["local_mismatch"])
        self.assertTrue(final["flat"])
        self.assertFalse(final["pending"])
        self.assertEqual(final["denied"], [None] * 3)
        self.assertFalse(json.loads((self.local / "pending").read_text()))

    def test_balance_disagreement_suspends_without_counting_floating_twice(self):
        with Guard(self.local) as g:
            g.provision(_balance(100, "100", "100", "0"), Policy(10, "0"), 100)
            self.assertEqual(g.observe(_balance(101, "90", "100", "-10"), 101), "ready")
            self.assertEqual(g.nav.value, "9/10")
            for row in (_balance(102, "79", "100", "-2"),
                        _balance(102, "79", "100", "-21", multiAssetsMargin=True)):
                self.assertEqual(g.observe(row, 102), "hold")
                self.assertIsNone(_reserve(g, 102))
                self.assertFalse(g.nav.locked)
            self.assertEqual(g.observe(_balance(103, "80", "100", "-20"), 103), "halt")

    def test_damaged_queue_and_journal_never_reset_or_block_other_symbols(self):
        with Guard(self.local) as g:
            g.provision(_balance(100, "100", "100", "0"), Policy(10, "0"), 100)
            g.observe(_balance(101, "80", "100", "-20"), 101)
            tip = g.store.replicate(self.root / "replica")
        (self.local / "pending").write_text(json.dumps({A: {"since": 101}}))
        (self.local / "journal.ndjson").write_bytes(b"broken")
        with Guard(self.local) as g:
            g.recover(self.root / "replica", tip, 102)
            self.assertEqual(g.status(102), "halt")
            self.assertTrue(g.store.unknown)
            self.assertIsNone(g.nav)
            self.assertIsNone(_reserve(g, 102))
            with self.assertRaises(ValueError):
                g.provision(_balance(102, "125", "125", "0"), Policy(10, "0"), 102)
            rows = {A: replace(EMPTY, position="0.01", quote=False),
                    B: replace(EMPTY, symbol=B, position="0.01")}
            result = _read(g, rows, 102)
            self.assertFalse(result.flat)
            self.assertIn((B, "reduce_only_exit"), result.tasks)
            self.assertNotIn((A, "reduce_only_exit"), result.tasks)

    def test_older_response_cannot_clear_fresher_exposure_after_restart(self):
        with Guard(self.local) as g:
            g.provision(_balance(100, "100", "100", "0"), Policy(10, "0"), 100)
            g.observe(_balance(101, "80", "100", "-20"), 101)
            prior = _read(g, {A: replace(EMPTY, position="0.01")}, 103)
            self.assertEqual(prior.pending, (A,))
            tip = g.store.replicate(self.root / "replica")
        with Guard(self.local) as g:
            g.recover(self.root / "replica", tip, 104)
            old = _read(g, {A: EMPTY}, 104, at=102)
            self.assertFalse(old.flat)
            self.assertIn(A, old.pending)
            self.assertFalse(old.tasks)
            self.assertIn(A, g.store.pending(104))
            self.assertTrue(_read(g, {A: EMPTY}, 105).flat)

    def test_damaged_pending_shape_is_sticky_even_with_intact_balances(self):
        with Guard(self.local) as g:
            g.provision(_balance(100, "100", "100", "0"), Policy(10, "0"), 100)
            tip = g.store.replicate(self.root / "replica")
        (self.local / "pending").write_text(json.dumps({A: {"since": 100}}))
        with Guard(self.local) as g:
            g.recover(self.root / "replica", tip, 101)
            self.assertEqual(g.observe(_balance(101, "101", "100", "1"), 101), "continuity")
            self.assertEqual(g.status(101), "continuity")
            self.assertIsNone(_reserve(g, 101))
        (self.local / "pending").write_text("{}")
        with Guard(self.local) as g:
            g.recover(self.root / "replica", tip, 102)
            self.assertEqual(g.status(102), "continuity")
            self.assertIsNone(_reserve(g, 102))
