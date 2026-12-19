"""所有值均为演练用合成数据。没有交易所和实盘连接。"""
from dataclasses import replace
from fractions import Fraction
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

from ops.risk.guard import Guard
from ops.risk.nav import Policy, Sample, Transfer, Unavailable


def sample(amount, at=100, *transfers):
    return Sample(str(amount), at, f"source-{at}", at, transfers, True)


def transfer(delta="50", observed="100", at=110, seq=1):
    return Transfer(seq, f"tx-{seq}", at, delta, observed, at, "proof", "0", "before")


class NavTests(unittest.TestCase):
    def setUp(self):
        work = TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.local, self.peer = Path(work.name) / "engine", Path(work.name) / "mirror"
        self.policy = Policy(5, "0.01")

    def create(self, guard):
        guard.provision(sample("100"), self.policy, 100)

    def events(self):
        return [json.loads(f.read_text()) for f in (self.local / "events").glob("*.json")]

    def test_valid_instantaneous_equity_and_exact_boundary(self):
        with Guard(self.local) as guard:
            self.create(guard)
            self.assertEqual(guard.status(105), "ready")
            self.assertEqual(guard.status(106), "hold")
            self.assertEqual(guard.observe(sample("125", 106), 106), "ready")
            self.assertEqual(guard.observe(sample("100.00000000000000001", 107), 107), "ready")
            self.assertEqual(guard.observe(sample("100", 108), 108), "halt")
            self.assertEqual(guard.nav.peak, "5/4")
            self.assertEqual(guard.observe(sample("150", 109), 109), "halt")
            self.assertEqual(guard.nav.peak, "3/2")
            self.assertEqual([e["kind"] for e in self.events()], ["halt"])

    def test_transfer_then_loss_and_withdrawal(self):
        deposit = transfer()
        withdrawal = transfer("-25", "150", 115, 2)
        with Guard(self.local) as guard:
            self.create(guard)
            self.assertEqual(guard.observe(sample("125", 116, deposit, withdrawal), 116), "ready")
            self.assertEqual(guard.nav.shares, "125")
            self.assertEqual(guard.nav.value, "1")
            self.assertEqual(guard.nav.ledger[0]["shares_after"], "150")
            self.assertEqual(guard.nav.ledger[1]["shares_before"], "150")
            self.assertEqual(guard.observe(sample("100", 117, deposit, withdrawal), 117), "halt")
            self.assertEqual(guard.nav.shares, "125")

    def test_loss_then_deposit_while_offline_has_no_nav_effect(self):
        with Guard(self.local) as guard:
            self.create(guard)
            guard.observe(sample("90", 105), 105)
            tip = guard.store.replicate(self.peer)
        flow = replace(transfer("30", "120"), source="after", observed_at=111,
                       unchanged_proof="unchanged")
        with Guard(self.local) as guard:
            guard.recover(self.peer, tip, 113)
            self.assertEqual(guard.status(113), "hold")
            self.assertEqual(guard.observe(sample("120", 113, flow), 113), "ready")
            self.assertEqual(guard.nav.shares, "400/3")
            self.assertEqual(guard.nav.value, "9/10")
            self.assertEqual(guard.nav.ledger[0]["equity_before"], "90")
            self.assertEqual(guard.observe(sample("100", 114, flow), 114), "halt")

    def test_missing_old_flows_disagreement_or_bad_proof_is_sticky(self):
        flow = transfer()
        cases = [
            (), (replace(flow, amount="49"),), (flow, flow),
            (flow, transfer("20", "150", 115, 3)),
            (flow, replace(transfer("20", "170", 115, 2), source="after")),
            (flow, replace(transfer("20", "150", 115, 2), error_bound="0.011")),
            (flow, transfer("-150", "150", 115, 2)),
            (flow, transfer("20", "150", 109, 2)),
        ]
        for i, flows in enumerate(cases):
            with self.subTest(i=i), Guard(self.local / str(i)) as guard:
                self.create(guard)
                guard.observe(sample("150", 111, flow), 111)
                self.assertEqual(guard.observe(sample("170", 116, *flows), 116), "continuity")
                self.assertEqual(guard.observe(sample("150", 117, flow), 117), "continuity")
                self.assertEqual(guard.nav.shares, "150")
                self.assertEqual(guard.nav.peak, "1")

    def test_unavailable_reads_do_not_lock_or_raise_peak(self):
        with Guard(self.local) as guard:
            self.create(guard)
            for point in (sample("70", 103), sample("500", 111), sample("NaN", 110),
                          replace(sample("20", 110), through=109),
                          replace(sample("500", 110), confirmed=False)):
                self.assertEqual(guard.observe(point, 110), "hold")
                self.assertEqual(guard.nav.peak, "1")
                self.assertFalse(guard.nav.locked)
            self.assertEqual(guard.observe(sample("90", 110), 110), "ready")

    def test_rounding_never_release_at_exact_threshold(self):
        with Guard(self.local) as guard:
            self.create(guard)
            guard.observe(sample(101, 105), 105)
            flow = transfer("13", "101")
            guard.observe(sample("91.2", 112, flow), 112)
            self.assertEqual(Fraction(guard.nav.value) / Fraction(guard.nav.peak), Fraction(4, 5))
            self.assertTrue(guard.nav.locked)

    def test_incomplete_remote_proof_or_rollback_never_ready(self):
        with Guard(self.local) as guard:
            self.create(guard)
            old = guard.store.replicate(self.peer)
            guard.observe(sample("110", 105), 105)
            latest = guard.store.replicate(self.peer)
        with Guard(self.local) as guard:
            guard.recover(self.peer, old, 110)
            self.assertEqual(guard.observe(sample("100", 111), 111), "continuity")
        with Guard(self.local) as guard:
            guard.recover(self.peer, latest, 112)
            self.assertEqual(guard.status(112), "continuity")
        self.assertEqual([e["kind"] for e in self.events()], ["continuity"])

    def test_offline_lock_survives_missing_replica_and_corrupt_file(self):
        with Guard(self.local) as guard:
            self.create(guard)
            guard.observe(sample("79", 110), 110)
            path = guard.store.path
        path.write_bytes(b"corrupt")
        with Guard(self.local) as guard:
            guard.recover(self.peer, "", 120)
            self.assertEqual(guard.status(120), "halt")
            self.assertTrue(guard.store.unknown)
            with self.assertRaises(ValueError):
                self.create(guard)
        self.assertEqual({e["kind"] for e in self.events()}, {"halt", "continuity"})

    def test_only_mirror_retains_halt_when_local_history_lost(self):
        with Guard(self.local) as guard:
            self.create(guard)
            guard.observe(sample("75", 110), 110)
            tip = guard.store.replicate(self.peer)
        with Guard(self.local / "replacement") as guard:
            guard.recover(self.peer, tip, 115)
            self.assertEqual(guard.status(115), "halt")
            self.assertTrue(guard.store.unknown)

    def test_local_corruption_without_halt_does_not_assume_unlocked(self):
        with Guard(self.local) as guard:
            self.create(guard)
            tip = guard.store.replicate(self.peer)
            data = guard.store.path.read_bytes()
            guard.store.path.write_bytes(data[:-6])
        with Guard(self.local) as guard:
            guard.recover(self.peer, tip, 110)
            self.assertEqual(guard.status(110), "continuity")
            self.assertIsNone(guard.nav)
            with self.assertRaises(ValueError):
                self.create(guard)

    def test_must_not_reinitialize_or_double_open(self):
        with Guard(self.local) as guard:
            with self.assertRaises(Unavailable):
                guard.provision(sample("0"), self.policy, 100)
            self.create(guard)
            with self.assertRaises(BlockingIOError):
                with Guard(self.local):
                    pass
            with self.assertRaises(ValueError):
                guard.store.replicate(self.local)
        with Guard(self.local) as guard:
            with self.assertRaises(ValueError):
                self.create(guard)

    def test_fresh_exchange_read_at_transfer_can_raise_peak_or_trigger_halt(self):
        # 对账时，两份交易所权益采样都在时限内。划入后净值为 1，较此前 1.25 恰回撤 20%。
        with Guard(self.local) as guard:
            self.create(guard)
            flow = transfer("25", "125")
            self.assertEqual(guard.observe(sample("120", 111, flow), 111), "halt")
            self.assertEqual(guard.nav.peak, "5/4")
            self.assertEqual(guard.nav.value, "1")
        with Guard(self.local / "stale") as guard:
            self.create(guard)
            self.assertEqual(guard.observe(sample("120", 120, flow), 120), "ready")
            self.assertEqual(guard.nav.peak, "1")

    def test_runtime_file_loss_does_not_regenerate_or_reopen(self):
        with Guard(self.local) as guard:
            self.create(guard)
            guard.store.path.unlink()
            self.assertEqual(guard.status(101), "continuity")
            self.assertEqual(guard.observe(sample("110", 102), 102), "continuity")
            self.assertFalse(guard.store.path.exists())

    def test_abrupt_process_exit_releases_writer_but_preserves_halt(self):
        run = subprocess.run(
            [sys.executable, "-B", "-c", """
from ops.risk.guard import Guard
from ops.risk.nav import Policy, Sample
import os, sys
with Guard(sys.argv[1]) as g:
    g.provision(Sample("100", 10, "a", 10, (), True), Policy(5, "0"), 10)
    g.observe(Sample("80", 11, "b", 11, (), True), 11)
    print(g.store.replicate(sys.argv[2]), flush=True)
    os._exit(17)
""", str(self.local), str(self.peer)], capture_output=True, text=True, check=False)
        self.assertEqual(run.returncode, 17, run.stderr)
        with Guard(self.local) as guard:
            guard.recover(self.peer, run.stdout.strip(), 12)
            self.assertEqual(guard.status(12), "halt")
            self.assertFalse(guard.store.unknown)
            self.assertEqual(guard.nav.value, "4/5")
