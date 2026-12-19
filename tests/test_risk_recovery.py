"""用临时目录与合成读回核对退出、时间和划转边界。"""
from dataclasses import asdict, fields, replace
import json
from pathlib import Path
from secrets import token_hex
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from ops.reconcile.daily import Archive, Cash, Snapshot
from ops.risk import store
from ops.risk.guard import Guard
from ops.risk.nav import Nav, Policy, Sample, Transfer
from ops.risk.orders import Checks, Exposure, Minimum, Readback


POLICY = Policy(10, "0")
IN = Transfer(1, "flow1", 110, "50", "100", 110, "audit", "0", "before")
OUT = Transfer(2, "flow2", 115, "-40", "150", 115, "audit", "0", "before")
WAITING = replace(IN, observation="", evidence="", source="after")
PROVEN = replace(WAITING, observation="150", observed_at=111, evidence="post", unchanged_proof="same")
PART = Exposure("AAAUSDT", "long", "0.01", "0.02", "0", 0, True, True, True, True)
ZERO = replace(PART, position="0", increasing="0")


def sample(amount, at, *flows, through=None):
    return Sample(str(amount), at, "balance", at if through is None else through, flows, True)


def view(at, *rows):
    return Readback(rows, at, "source", True, True, True)


def reserve(g, now):
    rules = Minimum(PART.symbol, "market", "0.01", "0.01", "1", "5", "0.01", "240", "", now, "sim")
    checks = Checks(**{f.name: True for f in fields(Checks)})
    return g.reserve(request_id="probe", side="long", rules=rules, checks=checks,
                     confirm=lambda: True, size=lambda: "0.03", now=now, action="open")


class Recovery(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        self.local, self.peer = work / "local", work / "peer"

    def start(self):
        guard = self.enterContext(Guard(self.local))
        guard.provision(sample(100, 100), POLICY, 100)
        return guard

    def test_retained_stop_preserves_identity_and_only_restores_exit_duties(self):
        key = token_hex(16)
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100, scope=key)
            prior = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, prior, 101, scope=key)
            self.assertEqual(g.observe(sample(100, 101), 101), "ready")
            self.assertEqual(g.observe(sample(80, 102), 102), "halt")
            halt = json.loads((self.local / "halt").read_bytes())
            self.assertNotIn(key, json.dumps(halt))
        inbox = self.local.parent / "inbox"
        inbox.mkdir(mode=0o700)
        # 异机序列化会改变空白，但保留已核对的事件及其原始标识。
        (inbox / ("0" * 32 + ".json")).write_text("incomplete")
        (inbox / (halt["id"] + ".json")).write_text(json.dumps(halt, sort_keys=True))
        restored = self.local.parent / "restored"
        for now, source in ((103, inbox), (104, None)):
            with Guard(restored) as g:
                g.recover(self.peer, prior, now, scope=key, retained=source)
                self.assertEqual(g.observe(sample(120, now), now), "halt")
                self.assertEqual(json.loads((restored / "halt").read_bytes()), halt)
                self.assertIsNone(g.nav)
                self.assertIsNone(reserve(g, now))
                self.assertFalse(g.inspect(view(101, ZERO), now, 1).flat)
                report = g.inspect(view(now, PART), now, 1)
                self.assertFalse(report.flat)
                self.assertEqual(report.tasks, tuple((PART.symbol, action) for action in
                                 ("restore_protection", "cancel_increasing", "reduce_only_exit")))

    def test_retained_notice_requires_current_registration_and_exact_content(self):
        key = token_hex(16)
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100, scope=key)
            tip = g.store.replicate(self.peer)
            self.assertEqual(g.observe(sample(80, 101), 101), "halt")
            notice = json.loads((self.local / "halt").read_bytes())
        for i, (registration, ts) in enumerate(((None, 101), (token_hex(16), 101), (key, 100))):
            root = self.local.parent / str(i)
            inbox = root / "inbox"
            inbox.mkdir(mode=0o700, parents=True)
            (inbox / (notice["id"] + ".json")).write_text(json.dumps(dict(notice, ts=ts)))
            with self.subTest(i=i), Guard(root / "copy") as g:
                g.recover(self.peer, tip, 102, scope=registration, retained=inbox)
                self.assertEqual(g.status(102), "continuity")
                self.assertIsNone(g.nav)
                self.assertIsNone(reserve(g, 102))
                self.assertEqual(g.inspect(view(102, PART), 102, 1).tasks,
                                 ((PART.symbol, "restore_protection"),))

    def test_retained_stop_survives_failed_marker_and_directory_sync(self):
        key = token_hex(16)
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100, scope=key)
            tip = g.store.replicate(self.peer)
            self.assertEqual(g.observe(sample(80, 102), 102), "halt")
        payload = (self.local / "halt").read_bytes()
        write, sync = store._atomic, store._sync
        for stage in ("write", "sync", "offline"):
            dest = self.local.parent / stage
            failed = []

            def inject(path, *args):
                target = dest if stage == "sync" else dest / "halt"
                if stage == "offline" or path == target and not failed:
                    failed.append(path)
                    raise OSError("模拟写入失败")
                return (sync if stage == "sync" else write)(path, *args)

            with self.subTest(stage=stage), Guard(dest) as g:
                with patch.object(store, "_sync" if stage == "sync" else "_atomic", inject):
                    g.recover(self.peer, tip, 103, scope=key, retained=self.local / "events")
                    self.assertTrue(failed)
                    self.assertEqual(g.status(103), "halt")
                    self.assertIsNone(g.nav)
                    self.assertIsNone(reserve(g, 103))
                    self.assertFalse(g.inspect(view(101, ZERO), 103, 1).flat)
                    report = g.inspect(view(103, PART), 103, 1)
                    self.assertFalse(report.flat)
                    self.assertIn((PART.symbol, "cancel_increasing"), report.tasks)
                    self.assertIn((PART.symbol, "reduce_only_exit"), report.tasks)
                self.assertFalse(g.inspect(view(104, PART), 104, 1).flat)
                self.assertEqual((dest / "halt").read_bytes(), payload)
            with Guard(dest) as g:
                g.recover(self.peer, tip, 105, scope=key)
                self.assertEqual(g.status(105), "halt")
                self.assertIsNone(g.nav)

    def test_new_stop_keeps_exit_path_while_storage_unavailable(self):
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            tip = g.store.replicate(self.peer)
            with patch.object(store, "_atomic", side_effect=OSError):
                self.assertEqual(g.observe(sample(80, 102), 102), "halt")
                self.assertIsNone(reserve(g, 102))
                report = g.inspect(view(103, PART), 103, 1)
                self.assertIn((PART.symbol, "reduce_only_exit"), report.tasks)
                self.assertRaises(ValueError, g.store.replicate, self.peer)
            self.assertFalse(g.inspect(view(104, PART), 104, 1).flat)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 105)
            self.assertIsNone(g.nav)
            self.assertEqual(g.status(105), "halt")

    def test_stop_keeps_latest_position_time_across_write_error(self):
        for stage in ("pending", "halt"):
            folder = self.local / stage
            with self.subTest(stage=stage), Guard(folder) as g:
                g.provision(sample(100, 100), POLICY, 100)
                if stage == "pending":
                    self.assertEqual(g.observe(sample(80, 101), 101), "halt")
                    with patch.object(store, "_atomic", side_effect=OSError):
                        self.assertFalse(g.inspect(view(102, PART), 102, 1).flat)
                else:
                    with patch.object(store, "_atomic", side_effect=OSError):
                        self.assertEqual(g.observe(sample(80, 102), 102), "halt")
                self.assertFalse(g.inspect(view(104, PART), 104, 1).flat)
                self.assertEqual(g.status(104), "halt")
                self.assertFalse(g.store.deferred)
                stale = g.inspect(view(103, ZERO), 105, 1)
                self.assertFalse(stale.flat)
                self.assertIn(PART.symbol, stale.pending)
                self.assertEqual(g.store.pending(105)[PART.symbol]["readback_at"], 104)
                self.assertEqual(g.store.exit_readback_at, 104)
            with self.subTest(restarted=stage), Guard(folder) as g:
                g.recover(self.peer, "", 106)
                self.assertFalse(g.inspect(view(103, ZERO), 106, 1).flat)
                self.assertTrue(g.inspect(view(107, ZERO), 107, 1).flat)
                self.assertEqual(g.status(107), "halt")

    def test_deferred_notice_does_not_suspend_equity_sampling(self):
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            with patch.object(store, "_atomic", side_effect=OSError):
                g.inspect(view(101, replace(PART, manageable=False)), 101, 0)
                self.assertTrue(g.store.deferred)
                self.assertTrue(g.store.intact(101))
                self.assertIsNone(reserve(g, 101))
            self.assertEqual(g.observe(sample(80, 102), 102), "halt")
            self.assertTrue(g.nav.locked)
            report = g.inspect(view(102, PART), 102, 1)
            self.assertIn((PART.symbol, "cancel_increasing"), report.tasks)
            self.assertIn((PART.symbol, "reduce_only_exit"), report.tasks)
            self.assertTrue((self.local / "halt").exists())
            self.assertFalse(g.store.deferred)
            kinds = {json.loads(p.read_bytes())["kind"] for p in g.store.events.iterdir()}
            self.assertEqual(kinds, {"halt", "unresolved"})

    def test_writable_journal_remembers_position_time_without_pending_file(self):
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            self.assertEqual(g.observe(sample(80, 101), 101), "halt")
            with patch.object(store, "_atomic", side_effect=OSError):
                for at in (102, 104):
                    self.assertFalse(g.inspect(view(at, PART), at, 1).flat)
            self.assertFalse((self.local / "pending").exists())
        with Guard(self.local) as g:
            g.recover(self.peer, "", 106)
            self.assertEqual(g.status(106), "halt")
            self.assertFalse(g.inspect(view(103, ZERO), 106, 1).flat)
            self.assertTrue(g.inspect(view(107, ZERO), 107, 1).flat)

    def test_exit_readback_uses_registered_age_without_restoring_nav(self):
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            self.assertEqual(g.observe(sample(80, 101), 101), "halt")
            g.store.path.write_bytes(b"incomplete")
        with Guard(self.local) as g:
            g.recover(self.peer, "", 102)
            self.assertIsNone(g.nav)
            self.assertFalse(g.inspect(view(100, ZERO), 102, 1).flat)
            for now in (103, 112):
                result = g.inspect(view(102, PART), now, 1)
                for task in ("restore_protection", "cancel_increasing", "reduce_only_exit"):
                    self.assertIn((PART.symbol, task), result.tasks)
            self.assertFalse(g.inspect(view(102, ZERO), 113, 1).flat)
            self.assertFalse(g.inspect(view(102, PART), 113, 1).tasks)
            self.assertFalse(g.inspect(view(113, PART), 113, 1).flat)
            self.assertEqual(g.status(113), "halt")
        with Guard(self.local) as g:
            g.recover(self.peer, "", 114)
            self.assertFalse(g.inspect(view(112, ZERO), 114, 1).flat)
            self.assertTrue(g.inspect(view(114, ZERO), 115, 1).flat)
            self.assertEqual(g.status(115), "halt")
            self.assertIsNone(g.nav)

    def test_unconfirmed_lock_keeps_fresh_protection_without_opening(self):
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            tip = g.store.replicate(self.peer)
            g.store.path.write_bytes(b"incomplete")
            (self.local / "origin").write_bytes(b'{"started":100}')
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 102)
            report = g.inspect(view(102, PART), 103, 1)
            self.assertEqual(report.tasks, ((PART.symbol, "restore_protection"),))
            self.assertEqual(g.status(103), "continuity")
            self.assertIsNone(g.nav)

    def test_later_transfer_survives_restart_until_confirmed(self):
        deposit = replace(IN, at=111)
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            self.assertEqual(g.observe(sample(100, 110, deposit, through=112), 112), "hold")
            self.assertEqual(g.nav.shares, "100")
            self.assertFalse(g.store.unknown)
            tip = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 113)
            self.assertEqual(g.observe(sample(100, 110), 113), "hold")
            self.assertEqual(g.observe(sample(150, 113, deposit), 113), "ready")
            self.assertEqual((g.nav.shares, g.nav.value, len(g.nav.ledger)), ("150", "1", 1))

    def test_pending_transfer_cannot_disappear(self):
        g = self.start()
        self.assertEqual(g.observe(sample(125, 109, IN, through=110), 110), "hold")
        self.assertEqual(g.nav.peak, "5/4")
        self.assertEqual(g.observe(sample(100, 111), 111), "continuity")
        self.assertEqual(g.nav.peak, "5/4")

    def test_awaiting_proof_survives_restart_and_requires_full_confirmation(self):
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            self.assertEqual(g.observe(sample(100, 109, WAITING, through=110), 110), "hold")
            self.assertIsNone(reserve(g, 110))
            self.assertFalse(g.store.unknown)
            self.assertEqual((g.nav.shares, g.nav.ledger), ("100", ()))
            tip = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 111)
            self.assertEqual(g.observe(sample(100, 109), 111), "hold")
            self.assertIsNone(reserve(g, 111))
            self.assertEqual(g.observe(sample(150, 111, PROVEN), 111), "ready")
            self.assertEqual((g.nav.shares, g.nav.value, g.nav.peak), ("150", "1", "1"))
            self.assertEqual(g.nav.ledger[0]["flow"], asdict(PROVEN))
            self.assertEqual(reserve(g, 111), "0.03")
            self.assertFalse(list(g.store.events.iterdir()))

    def test_awaiting_proof_does_not_clear_halt(self):
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            self.assertEqual(g.observe(sample(80, 109, WAITING, through=110), 110), "halt")
            self.assertFalse(g.store.unknown)
            tip = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 111)
            proven = replace(PROVEN, observation="130")
            self.assertEqual(g.observe(sample(130, 111, proven), 111), "halt")
            self.assertTrue(g.nav.locked)
            self.assertIsNone(reserve(g, 111))
            self.assertIn((PART.symbol, "reduce_only_exit"), g.inspect(view(111, PART), 111, 1).tasks)

    def test_unconfirmed_or_changed_due_transfer_never_becomes_available(self):
        for index, flows in enumerate(((), (WAITING,), (replace(PROVEN, amount="45"),),
                                       (replace(PROVEN, txid="changed"),))):
            with self.subTest(index=index), Guard(self.local / str(index)) as g:
                g.provision(sample(100, 100), POLICY, 100)
                self.assertEqual(g.observe(sample(100, 109, WAITING, through=110), 110), "hold")
                self.assertEqual(g.observe(sample(150, 111, *flows), 111), "continuity")
                self.assertEqual(g.observe(sample(150, 112, PROVEN), 112), "continuity")
                self.assertIsNone(reserve(g, 112))
                self.assertEqual(g.nav.shares, "100")

    def test_invalid_evidence_is_not_a_placeholder(self):
        for index, flow in enumerate((replace(WAITING, amount="0"), replace(WAITING, amount="NaN"),
                                      replace(WAITING, observed_at=109), replace(WAITING, error_bound="1"),
                                      replace(WAITING, evidence="received"), replace(WAITING, source=""),
                                      replace(PROVEN, unchanged_proof=""))):
            with self.subTest(index=index), Guard(self.local / str(index)) as g:
                g.provision(sample(100, 100), POLICY, 100)
                self.assertEqual(g.observe(sample(125, 109, flow, through=111), 111), "continuity")
                self.assertEqual(g.nav.peak, "5/4")
                self.assertEqual(g.observe(sample(125, 109, WAITING, through=111), 111), "continuity")
                self.assertIsNone(reserve(g, 111))

    def test_later_transfer_does_not_mask_current_halt(self):
        g = self.start()
        flow = replace(IN, observation="80")
        self.assertEqual(g.observe(sample(80, 109, flow, through=110), 110), "halt")
        self.assertEqual(g.nav.value, "4/5")
        self.assertEqual(g.observe(sample(130, 111, flow), 111), "halt")
        self.assertEqual(g.nav.value, "4/5")

    def test_confirmed_equity_and_subsequent_flow_evidence_are_separate(self):
        first = replace(IN, observation="80")
        second = replace(OUT, at=111, observation="80", observed_at=109)
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            self.assertEqual(g.observe(sample(80, 109, first, second, through=111), 111), "halt")
            self.assertEqual((g.nav.value, g.nav.shares, g.nav.peak), ("4/5", "100", "1"))
            self.assertTrue(g.nav.locked and g.store.unknown)
            self.assertFalse(g.nav.ledger)
            self.assertTrue((self.local / "continuity").is_file())
            self.assertTrue((self.local / "halt").is_file())
            self.assertEqual(len(list(g.store.events.iterdir())), 2)
            self.assertEqual(g.observe(sample(130, 112, first), 112), "halt")
        with Guard(self.local) as g:
            g.recover(self.peer, "", 113)
            self.assertEqual(g.status(113), "halt")
            self.assertTrue(g.store.unknown)
            self.assertIn((PART.symbol, "reduce_only_exit"), g.inspect(view(112, PART), 113, 1).tasks)

    def test_confirmed_prefix_includes_prior_flows_and_peak(self):
        g = self.start()
        first = replace(IN, amount="25", observation="125")
        bad = replace(OUT, observed_at=109)
        self.assertEqual(g.observe(sample(120, 112, first, bad, through=115), 115), "halt")
        self.assertEqual((g.nav.shares, g.nav.value, g.nav.peak), ("120", "1", "5/4"))
        self.assertEqual(len(g.nav.ledger), 1)
        self.assertTrue(g.store.unknown)

    def test_new_peak_persisted_even_if_tail_cannot_be_verified(self):
        bad = replace(IN, evidence="")
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            self.assertEqual(g.observe(sample(125, 109, bad, through=110), 110), "continuity")
            self.assertEqual((g.nav.peak, g.nav.locked), ("5/4", False))
            self.assertEqual(g.observe(sample(100, 111, IN), 111), "continuity")
            tip = g.store.tip
            self.peer.mkdir()
            (self.peer / g.store.path.name).write_bytes(g.store.path.read_bytes())
        # 重建本机状态时日志记录本身亦能证明这一异常。
        (self.local / "continuity").unlink()
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 112)
            self.assertEqual(g.status(112), "continuity")
            self.assertTrue(g.store.unknown)
            self.assertIsNone(g.nav)

    def test_invalid_flow_at_or_before_equity_is_never_used(self):
        for at in (110, 111):
            with self.subTest(at=at), Guard(self.local / str(at)) as g:
                g.provision(sample(100, 100), POLICY, 100)
                bad = replace(IN, evidence="")
                self.assertEqual(g.observe(sample(75, at, bad, OUT, through=115), 115), "continuity")
                self.assertEqual((g.nav.at, g.nav.peak, g.nav.value, g.nav.locked), (100, "1", "1", False))

    def test_missing_sequence_does_not_establish_an_equity_checkpoint(self):
        g = self.start()
        self.assertEqual(g.observe(sample(75, 109, OUT, through=115), 115), "continuity")
        self.assertEqual((g.nav.at, g.nav.value, g.nav.locked), (100, "1", False))

    def test_partial_coverage_keeps_known_future_transfer_without_losing_peak(self):
        g = self.start()
        flow = replace(IN, observation="125")
        self.assertEqual(g.observe(sample(100, 107, flow, through=110), 110), "hold")
        self.assertEqual(g.observe(sample(125, 109), 111), "hold")
        self.assertEqual(g.nav.peak, "5/4")
        self.assertEqual(g.observe(sample(175, 112, flow), 112), "ready")
        self.assertEqual((g.nav.shares, g.nav.value), ("140", "5/4"))

    def test_only_prefix_is_booked_before_next_checkpoint(self):
        g = self.start()
        self.assertEqual(g.observe(sample(150, 112, IN, OUT, through=115), 115), "hold")
        self.assertEqual((g.nav.shares, len(g.nav.ledger)), ("150", 1))
        self.assertEqual(g.observe(sample(88, 116, IN, OUT), 116), "halt")
        self.assertEqual((g.nav.shares, g.nav.value), ("110", "4/5"))

    def test_transfer_evidence_must_stay_between_neighbours(self):
        after = replace(IN, source="after", observation="350", observed_at=116, unchanged_proof="same")
        cases = ((IN, replace(OUT, observed_at=109, observation="100"), 88),
                 (after, replace(OUT, amount="200"), 350))
        for first, second, amount in cases:
            with self.subTest(amount=amount), Guard(self.local / str(amount)) as g:
                g.provision(sample(100, 100), POLICY, 100)
                self.assertEqual(g.observe(sample(amount, 116, first, second), 116), "continuity")
                self.assertEqual((g.nav.shares, g.nav.peak, g.nav.locked), ("100", "1", False))

    def test_prior_booked_transfer_still_constrains_proof(self):
        g = self.start()
        self.assertEqual(g.observe(sample(150, 111, IN), 111), "ready")
        earlier = replace(OUT, observed_at=109, observation="100")
        self.assertEqual(g.observe(sample(88, 116, IN, earlier), 116), "continuity")
        self.assertEqual(g.nav.shares, "150")

    def test_same_second_confirmed_transfers_preserve_sequence(self):
        g = self.start()
        out = replace(OUT, at=110, observed_at=110)
        same = sample(110, 111, IN, out)
        self.assertEqual(g.observe(replace(same, confirmed=False), 111), "hold")
        self.assertEqual(g.observe(same, 111), "ready")
        self.assertEqual((g.nav.shares, g.nav.value), ("110", "1"))
        self.assertEqual([e["flow"]["seq"] for e in g.nav.ledger], [1, 2])

    def test_daily_after_proof_and_next_transfer(self):
        start = Nav.first(sample(100, 100), 100, POLICY)
        after = replace(IN, source="after", observation="150", observed_at=112, unchanged_proof="same")
        nav = start.update(sample(110, 116, after, OUT), 116, POLICY)
        first = Snapshot("sim", "100", "0", start, True)
        last = Snapshot("sim", "110", "0", nav, True)
        with Archive(self.local) as archive:
            for tx in (IN, OUT):
                archive.add(Cash("sim", "TRANSFER", tx.txid, tx.amount, "USDT", tx.at, "", "", ""))
            self.assertFalse(archive.daily(first, last).blocks_promotion)
            changed = dict(nav.ledger[0], flow=asdict(replace(after, observed_at=116)))
            inconsistent = replace(last, nav=replace(nav, ledger=(changed, nav.ledger[1])))
            self.assertTrue(archive.daily(first, inconsistent).blocks_promotion)

    def test_daily_rejects_inconsistent_proof_even_when_arithmetic_balances(self):
        start = Nav.first(sample(100, 100), 100, POLICY)
        earlier = replace(OUT, observation="100", observed_at=109)
        entries = (dict(flow=asdict(IN), shares_before="100", shares_after="150", equity_before="100"),
                   dict(flow=asdict(earlier), shares_before="150", shares_after="90", equity_before="100"))
        first = Snapshot("sim", "100", "0", start, True)
        last = Snapshot("sim", "88", "-22", Nav("90", "44/45", "1", False, 116, "end", entries), True)
        with Archive(self.local) as archive:
            for tx in (IN, OUT):
                archive.add(Cash("sim", "TRANSFER", tx.txid, tx.amount, "USDT", tx.at, "", "", ""))
            report = archive.daily(first, last)
            self.assertTrue(report.blocks_promotion)
            self.assertIsNone(report.nav_return)
            self.assertIsNone(report.drawdown)

    def test_clock_recovery_retains_queue_and_then_clears(self):
        with Guard(self.local) as g:
            g.provision(sample(100, 100), POLICY, 100)
            g.inspect(view(101, replace(PART, manageable=False)), 101, 0)
            self.assertFalse(g.inspect(view(100, ZERO), 100, 0).flat)
            self.assertEqual(g.status(100), "hold")
            self.assertFalse(g.store.unknown)
            self.assertEqual(g.store.pending(100)[PART.symbol]["since"], 101)
            tip = g.store.replicate(self.peer)
        with Guard(self.local) as g:
            g.recover(self.peer, tip, 100)
            self.assertFalse(g.store.unknown)
            self.assertEqual(g.observe(sample(100, 100), 100), "hold")
            self.assertTrue(g.inspect(view(102, ZERO), 102, 0).flat)
            self.assertEqual(g.store.pending(102), {})
            self.assertEqual(g.status(102), "ready")
