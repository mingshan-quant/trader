"""使用临时 SQLite、一次性测试密钥和进程替身演练。没有交易所或生产服务连接。"""

from contextlib import closing
from dataclasses import asdict, replace
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest

from cryptography.exceptions import InvalidTag

from ops.release import Hold, Manifest, Observation, Rehearsal, declared
from ops.release.book import Book, Order, Position, compare
from ops.release.resources import HistoryProbe, Usage, alerts, unreferenced
from ops.release.snapshot import digest, restore, seal, snapshot


EMPTY = Book((), (), True, 100)
HELD = Book(
    (Position("holding", "SIMUSDT", "long", "2", "9.8", True),),
    (Order("entry", "holding", "SIMUSDT", "buy", "entry", "3", "2", False),
     Order("protect", "holding", "SIMUSDT", "sell", "stop", "2", "0", True, "9.8")),
    True, 100,
)


class Sandbox:
    isolated_simulation = True

    def __init__(self, database):
        self.database = database
        self.state = Observation((), True, True, False, {}, EMPTY, EMPTY)
        self.actions = []
        self.probes = []
        self.fail = None
        self.on_start = None
        self.on_stop = None

    def read(self):
        return self.state

    def freeze(self):
        self.state = replace(self.state, frozen=True)

    def load_copy(self, version, copy):
        assert copy.resolve() != self.database.resolve()
        self.probes.append(version.key)
        with closing(sqlite3.connect(copy)) as conn, conn:
            if (version.commit == "a"*40 and
                    conn.execute("SELECT count(*) FROM changes WHERE mark='future'").fetchone()[0]):
                return {}
            conn.execute("INSERT INTO changes VALUES ('probe')")
        return version.loaded

    def stop(self, process):
        assert self.state.processes == (process,) and self.state.frozen
        self.actions.append("stop")
        if self.on_stop:
            self.on_stop(self)
        else:
            self.state = replace(self.state, processes=(), exits_ready=False)

    def start_frozen(self, version):
        assert not self.state.processes and self.state.frozen
        self.actions.append("start")
        loaded = dict(version.loaded)
        if version == self.fail:
            loaded["config"] = "bad"
        self.state = replace(self.state, processes=(f"sim-{len(self.actions)}",),
                             loaded=loaded, exits_ready=True)
        # 仅模拟唯一交易进程自查后的终态，仍需用两侧独立读回确认。
        for source in ("exchange", "local"):
            book = getattr(self.state, source)
            remaining = tuple(o for o in book.orders if o.kind != "entry")
            self.state = replace(self.state, **{source: replace(book, orders=remaining)})
        if self.on_start:
            self.on_start(self, version)


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.base = Path(folder.name).resolve()
        self.db = self.base / "source.sqlite3"
        self.conn = sqlite3.connect(self.db)
        self.addCleanup(self.conn.close)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("CREATE TABLE changes(mark TEXT)")
        self.conn.execute("INSERT INTO changes VALUES ('committed')")
        self.conn.commit()
        self.runtime = Sandbox(self.db)
        self.engine = self.restart()
        self.v1 = Manifest("a"*40, "sha256:" + "1"*64,
                           *(self.engine.archive(name.encode()) for name in (
                               "config", "stop", "exit", "data", "ci", "review", "model")))
        self.v2 = replace(self.v1, commit="b"*40, exit_rule=self.engine.archive(b"exit-v2"))

    def restart(self, database=None):
        return Rehearsal(self.base / "records", database or self.db, self.runtime,
                         max_age=5, clock=lambda: 100)

    def deployed(self):
        self.engine.switch(self.v1, round_id="r1")
        self.runtime.state = replace(self.runtime.state, local=HELD, exchange=HELD)
        self.runtime.actions.clear()
        self.runtime.probes.clear()

    def test_wal_committed_only_authenticated_restore_no_overwrite(self):
        self.deployed()
        self.conn.execute("INSERT INTO changes VALUES ('uncommitted')")
        local = self.base / "copy"
        checksum = snapshot(self.db, local)
        key = os.urandom(32)
        peer = self.base / "test.enc"
        self.assertEqual(seal(local, peer, key=key, expected=checksum), digest(peer))
        self.assertNotIn(b"committed", peer.read_bytes())
        with self.assertRaises(FileExistsError):
            restore(peer, self.db, key=key, expected=checksum)
        recovered = self.base / "staged"
        with self.assertRaises(InvalidTag):
            restore(peer, recovered, key=os.urandom(32), expected=checksum)
        self.assertFalse(recovered.exists())
        self.assertEqual(restore(peer, recovered, key=key, expected=checksum), checksum)
        with closing(sqlite3.connect(recovered)) as db:
            self.assertEqual(db.execute("SELECT * FROM changes").fetchall(), [("committed",)])
        self.assertEqual(self.restart(recovered).switch(self.v2, round_id="restore")["exclude"], ["holding"])
        blob = bytearray(peer.read_bytes())
        blob[-1] ^= 1
        peer.write_bytes(blob)
        with self.assertRaises(InvalidTag):
            restore(peer, self.base / "bad", key=key, expected=checksum)
        self.assertFalse((self.base / "bad").exists())

    def test_only_isolated_and_pinned_artifacts(self):
        with self.assertRaises(ValueError):
            Rehearsal(self.base / "bad", self.db, object(), max_age=10)
        with self.assertRaises(ValueError):
            replace(self.v1, image="latest")
        with self.assertRaises(ValueError):
            replace(self.v1, commit="main")
        self.deployed()
        (self.engine.root / self.v2.exit_rule).write_bytes(b"modified")
        with self.assertRaises(Hold):
            self.engine.switch(self.v2, round_id="r2")
        self.assertEqual(self.runtime.actions, [])

    def test_upgrade_while_holding_and_cross_version_exclusion(self):
        self.deployed()
        proof = self.engine.switch(self.v2, round_id="r2")
        self.assertEqual(self.runtime.probes, [self.v1.key, self.v2.key, self.v1.key])
        self.assertEqual(self.runtime.actions, ["stop", "start"])
        self.assertEqual(proof["exclude"], ["holding"])
        self.assertEqual(proof["loaded"], self.runtime.state.loaded)
        self.assertEqual(proof["mode"], "isolated")
        self.assertTrue(self.runtime.state.frozen)
        self.assertEqual(self.restart().switch(self.v2, round_id="later"), proof)
        self.assertEqual(self.runtime.actions, ["stop", "start"])
        self.assertEqual(self.conn.execute("SELECT * FROM changes").fetchall(), [("committed",)])

    def test_published_target_and_disabled_state_do_not_start_or_stop(self):
        current = (Path(__file__).resolve().parents[1] / "ops/release/desired.json").read_bytes()
        declared.decode(current)
        self.deployed()
        disabled = b'{"schema":1,"enabled":false,"release":null}'
        self.assertIsNone(declared.decode(disabled))
        with self.assertRaises(declared.Disabled):
            declared.audit_main(disabled, self.engine)
        self.assertEqual(self.runtime.actions, [])
        self.assertEqual(self.runtime.state.local, HELD)

    def test_declared_manifest_rejects_ambiguous_and_incomplete_versions(self):
        initial = dict(schema=1, enabled=True, release=asdict(self.v1))
        for raw in (b'{"schema":1,"enabled":true,"enabled":false,"release":null}',
                    b'{"schema":1,"enabled":true,"release":{"ci":"a","ci":"b"}}',
                    *[json.dumps(initial | delta).encode() for delta in (
                        {"enabled": False}, {"enabled": 1}, {"schema": True},
                        {"schema": 2}, {"unknown": None}, {"release": None},
                        {"release": asdict(self.v1) | {"config": 0}},
                        {"release": asdict(self.v1) | {"image": "moving-tag"}},
                        {"release": asdict(self.v1) | {"model": ""}},
                        {"release": {k:v for k,v in asdict(self.v1).items() if k != "ci"}},
                    )]):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                declared.decode(raw)

    def test_main_audit_requires_matching_loaded_configuration_and_receipt(self):
        def raw(version):
            return json.dumps(dict(schema=1, enabled=True, release=asdict(version))).encode()
        model_free = replace(self.v1, model=None)
        with self.assertRaises(Hold):
            declared.audit_main(raw(model_free))
        proof = self.engine.switch(model_free, round_id="model-free")
        self.assertEqual(declared.audit_main(raw(model_free), self.restart()), proof)
        changed = replace(model_free, config=self.engine.archive(b"changed"))
        with self.assertRaises(Hold):
            declared.audit_main(raw(changed), self.restart())
        self.runtime.state = replace(self.runtime.state, loaded=changed.loaded)
        with self.assertRaises(ValueError):
            declared.audit_main(raw(model_free), self.restart())

    def test_configuration_alone_invalidates_receipt_and_audit_detects_drift(self):
        self.deployed()
        changed = replace(self.v1, config=self.engine.archive(b"config-v2"))
        proof = self.engine.switch(changed, round_id="r2")
        self.assertEqual(self.runtime.actions, ["stop", "start"])
        self.assertFalse(proof["exclude"])
        self.assertEqual(self.restart().audit(changed), proof)
        with self.assertRaises(Hold):
            self.engine.audit(self.v1)
        self.runtime.state = replace(self.runtime.state, loaded=self.v1.loaded)
        with self.assertRaises(ValueError):
            self.engine.audit(changed)

    def test_after_failed_switch_rollback_keeps_database_and_risk(self):
        self.deployed()
        self.runtime.fail = self.v2
        guard = self.base / "guard"
        guard.write_text("locked")
        def record_during_switch(runtime, version):
            if version == self.v2:
                self.conn.execute("INSERT INTO changes VALUES ('new_state')")
                self.conn.commit()
        self.runtime.on_start = record_during_switch
        proof = self.engine.switch(self.v2, round_id="r2")
        self.assertEqual(proof["outcome"], "rolled-back")
        self.assertEqual(self.runtime.actions, ["stop", "start", "stop", "start"])
        self.assertEqual(proof["loaded"], self.v1.loaded)
        self.assertEqual(len(proof["copies"]), 2)
        self.assertNotEqual(*proof["copies"])
        self.assertEqual(self.restart().audit(self.v1), proof)
        self.assertEqual(self.conn.execute("SELECT * FROM changes").fetchall(),
                         [("committed",), ("new_state",)])
        self.assertEqual(guard.read_text(), "locked")
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="r3")

    def incompatible_old_version(self):
        self.deployed()
        self.runtime.fail = self.v2
        def migrate(runtime, version):
            self.conn.execute("INSERT INTO changes VALUES ('future')")
            self.conn.commit()
        self.runtime.on_start = migrate
        with self.assertRaises(Hold):
            self.engine.switch(self.v2, round_id="r2")
        self.runtime.on_start = None
        self.assertEqual(self.engine.state["intent"]["phase"], "repair-needed")

    def test_incompatible_old_version_preserves_exit_process(self):
        self.incompatible_old_version()
        self.assertEqual(self.runtime.actions, ["stop", "start"])
        self.assertTrue(self.runtime.state.exits_ready)
        self.assertTrue(self.runtime.state.frozen)
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="r3")
        repaired = replace(self.v2, commit="c"*40)
        proof = self.restart().switch(repaired, round_id="r4")
        self.assertEqual(proof["loaded"], repaired.loaded)
        self.assertEqual(proof["exclude"], ["holding"])
        self.assertEqual(self.runtime.actions, ["stop", "start", "stop", "start"])
        self.assertEqual(self.conn.execute("SELECT mark FROM changes ORDER BY rowid DESC").fetchone(),
                         ("future",))

    def test_repair_after_failed_instance_disappears(self):
        self.incompatible_old_version()
        repaired = replace(self.v2, commit="c"*40)
        self.runtime.state = replace(self.runtime.state, processes=(), exits_ready=False)
        proof = self.restart().switch(repaired, round_id="repair")
        self.assertEqual(proof["loaded"], repaired.loaded)
        self.assertEqual(proof["exclude"], ["holding"])
        self.assertTrue(self.runtime.state.frozen and self.runtime.state.exits_ready)
        self.assertEqual(len(self.runtime.state.processes), 1)
        self.assertEqual(self.restart().audit(repaired), proof)
        self.assertEqual(self.restart().switch(repaired, round_id="again"), proof)
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="failed")
        with self.assertRaises(Hold):
            self.restart().recover(self.v1, round_id="stale")
        self.assertEqual(self.runtime.actions, ["stop", "start", "start"])
        self.assertEqual(self.conn.execute("SELECT * FROM changes").fetchall(),
                         [("committed",), ("future",)])

    def test_repair_checks_identity_settlement_and_current_book(self):
        self.incompatible_old_version()
        known = self.runtime.state
        missing = replace(known, processes=(), exits_ready=False)
        repaired = replace(self.v2, commit="c"*40)
        for obs in (replace(known, processes=("different",)), replace(known, loaded={}),
                    replace(missing, settled=False)):
            self.runtime.state = obs
            with self.assertRaises(Hold):
                self.restart().switch(repaired, round_id="unverified")
        for book in (EMPTY, replace(missing.exchange, orders=()), replace(missing.exchange, at=90)):
            self.runtime.state = replace(missing, exchange=book)
            with self.assertRaises(ValueError):
                self.restart().switch(repaired, round_id="mismatch")
        self.runtime.state = missing
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="failed")
        self.assertEqual(self.runtime.actions, ["stop", "start"])

    def test_repair_confirms_empty_after_compatibility_probe(self):
        self.incompatible_old_version()
        missing = replace(self.runtime.state, processes=(), exits_ready=False)
        load = self.runtime.load_copy
        def appeared(version, copy):
            result = load(version, copy)
            self.runtime.state = replace(missing, processes=("unexpected",))
            return result
        self.runtime.state = missing
        self.runtime.load_copy = appeared
        with self.assertRaises(Hold):
            self.restart().switch(replace(self.v2, commit="c"*40), round_id="probe")
        self.assertEqual(self.runtime.state.processes, ("unexpected",))
        self.assertEqual(self.runtime.actions, ["stop", "start"])

    def test_cold_recovery_checks_current_book_and_reissues_receipt_once(self):
        self.deployed()
        self.runtime.state = replace(self.runtime.state, processes=(), exchange=EMPTY)
        with self.assertRaises(ValueError):
            self.restart().recover(self.v1, round_id="old-copy")
        self.assertFalse(self.runtime.actions)
        self.runtime.state = replace(self.runtime.state, exchange=HELD)
        def lose_reply(runtime, version):
            raise ConnectionError
        self.runtime.on_start = lose_reply
        with self.assertRaises(ConnectionError):
            self.restart().recover(self.v1, round_id="recover")
        proof = self.restart().recover(self.v1, round_id="verify")
        self.assertEqual(proof["outcome"], "recovered")
        self.assertEqual(proof["round"], "recover")
        self.assertEqual(self.restart().audit(self.v1), proof)
        self.assertEqual(self.runtime.actions, ["start"])
        with self.assertRaises(Hold):
            self.restart().recover(self.v2, round_id="wrong")

    def test_recovery_resumes_when_start_was_not_applied(self):
        self.deployed()
        self.runtime.state = replace(self.runtime.state, processes=(), exits_ready=False)
        initial = self.runtime.start_frozen
        def disconnected(version):
            raise ConnectionError
        self.runtime.start_frozen = disconnected
        with self.assertRaises(ConnectionError):
            self.restart().recover(self.v1, round_id="recovery")
        self.runtime.start_frozen = initial
        self.runtime.state = replace(self.runtime.state, settled=False)
        with self.assertRaises(Hold):
            self.restart().recover(self.v1, round_id="uncertain")
        self.assertFalse(self.runtime.actions)
        self.runtime.state = replace(self.runtime.state, settled=True)
        proof = self.restart().recover(self.v1, round_id="retry")
        self.assertEqual(proof["outcome"], "recovered")
        self.assertEqual(self.restart().audit(self.v1), proof)
        self.assertEqual(self.runtime.actions, ["start"])

    def interrupted_rollback(self):
        self.deployed()
        self.runtime.fail = self.v2
        initial = self.runtime.start_frozen
        def disconnected(version):
            if version == self.v1:
                raise ConnectionError
            return initial(version)
        self.runtime.start_frozen = disconnected
        with self.assertRaises(ConnectionError):
            self.restart().switch(self.v2, round_id="switch")
        self.runtime.start_frozen = initial

    def test_rollback_resumes_only_after_settled_empty_readback(self):
        self.interrupted_rollback()
        self.runtime.state = replace(self.runtime.state, settled=False)
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="verify")
        self.assertEqual(self.runtime.actions, ["stop", "start", "stop"])
        self.runtime.state = replace(self.runtime.state, settled=True)
        proof = self.restart().switch(self.v2, round_id="resume")
        self.assertEqual(proof["outcome"], "rolled-back")
        self.assertEqual(self.restart().audit(self.v1), proof)
        self.assertEqual(self.runtime.actions, ["stop", "start", "stop", "start"])
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="refuse")

    def test_rollback_recheck_allows_only_verified_forward_repair(self):
        self.interrupted_rollback()
        self.conn.execute("INSERT INTO changes VALUES ('future')")
        self.conn.commit()
        self.runtime.state = replace(self.runtime.state, settled=False)
        count = len(self.runtime.probes)
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="pending")
        self.assertEqual(len(self.runtime.probes), count)
        self.runtime.state = replace(self.runtime.state, settled=True)
        check = self.restart()
        with self.assertRaises(Hold):
            check.switch(self.v2, round_id="verify")
        self.assertEqual(check.state["intent"]["phase"], "repair-needed")
        repair = replace(self.v2, commit="c"*40)
        empty = self.runtime.state
        for changed in (replace(empty, settled=False), replace(empty, processes=("other",))):
            self.runtime.state = changed
            with self.assertRaises(Hold):
                self.restart().switch(repair, round_id="uncertain")
        self.runtime.state = empty
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="failed")
        self.assertEqual(self.runtime.actions, ["stop", "start", "stop"])
        proof = self.restart().switch(repair, round_id="fix")
        self.assertEqual(self.restart().audit(repair), proof)
        self.assertEqual(proof["exclude"], ["holding"])
        self.assertTrue(self.runtime.state.frozen and self.runtime.state.exits_ready)
        self.assertEqual(self.conn.execute("SELECT * FROM changes").fetchall(),
                         [("committed",), ("future",)])
        with self.assertRaises(Hold):
            self.restart().recover(self.v1, round_id="stale")
        self.assertEqual(self.runtime.actions, ["stop", "start", "stop", "start"])

    def test_recheck_after_failed_process_final_write(self):
        self.deployed()
        self.runtime.fail = self.v2
        def stop(runtime):
            if len(runtime.actions) == 3:
                self.conn.execute("INSERT INTO changes VALUES ('future')")
                self.conn.commit()
            runtime.state = replace(runtime.state, processes=(), exits_ready=False)
        self.runtime.on_stop = stop
        with self.assertRaises(Hold):
            self.engine.switch(self.v2, round_id="switch")
        self.assertEqual(self.runtime.actions, ["stop", "start", "stop"])
        self.assertEqual(self.engine.state["intent"]["phase"], "repair-needed")
        self.restart().switch(replace(self.v2, commit="c"*40), round_id="fix")
        self.assertEqual(self.runtime.actions, ["stop", "start", "stop", "start"])

    def test_unknown_stop_and_concurrency_never_start_twice(self):
        self.deployed()
        def unknown(runtime):
            with self.assertRaises(BlockingIOError):
                self.restart().switch(self.v2, round_id="other")
            runtime.state = replace(runtime.state, settled=False)
        self.runtime.on_stop = unknown
        with self.assertRaises(Hold):
            self.engine.switch(self.v2, round_id="r2")
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="r3")
        self.assertEqual(self.runtime.actions, ["stop"])
        self.runtime.state = replace(self.runtime.state, settled=True, processes=())
        proof = self.restart().switch(self.v2, round_id="r4")
        self.assertEqual(proof["round"], "r2")
        self.assertEqual(self.runtime.actions, ["stop", "start"])

    def test_process_started_but_reply_lost(self):
        self.deployed()
        def interrupt(runtime, version):
            raise ConnectionError
        self.runtime.on_start = interrupt
        with self.assertRaises(ConnectionError):
            self.engine.switch(self.v2, round_id="r2")
        proof = self.restart().switch(self.v2, round_id="restart")
        self.assertEqual(proof["outcome"], "loaded")
        self.assertEqual(self.runtime.actions, ["stop", "start"])

    def test_disagreement_partial_fills_stop_and_coverage_prohibit_adoption(self):
        self.deployed()
        position = HELD.positions[0]
        entry, stop = HELD.orders
        for book in (
            replace(HELD, positions=(replace(position, amount="1"),)),
            replace(HELD, orders=(replace(entry, filled="1"), stop)),
            replace(HELD, orders=(entry, replace(stop, trigger="9.9"))),
            replace(HELD, orders=(entry, replace(stop, filled="1"))),
            replace(HELD, orders=(entry, replace(stop, reduce_only=False))),
            replace(HELD, orders=(entry, stop, stop)),
            replace(HELD, positions=(replace(position, isolated=False),)),
            replace(HELD, complete=False), replace(HELD, at=90),
        ):
            with self.subTest(book=book), self.assertRaises(ValueError):
                compare(HELD, book, 100, 5)
        self.runtime.state = replace(self.runtime.state, exchange=EMPTY)
        with self.assertRaises(ValueError):
            self.engine.switch(self.v2, round_id="upgrade")
        self.assertEqual(self.runtime.actions, [])

    def test_equal_books_cannot_confirm_ambiguous_protection(self):
        stop = HELD.orders[1]
        half = replace(stop, original="1")
        for orders in (
            (half, replace(half, order="second")),
            (stop, replace(stop, order="second")),
            (replace(stop, original="3"),),
            (replace(stop, original="3", filled="1"),),
        ):
            book = replace(HELD, orders=orders)
            with self.subTest(orders=orders), self.assertRaises(ValueError):
                compare(book, book, 100, 5)

    def test_cold_recovery_starts_exits_before_coverage_is_confirmed(self):
        self.deployed()
        stop = HELD.orders[1]
        half = replace(stop, original="1")
        for orders in ((replace(stop, original="3"),), (half, replace(half, order="second")),
                       (half,), (), (replace(stop, original="3", filled="1"),)):
            with self.subTest(orders=orders):
                book = replace(HELD, orders=orders)
                self.runtime.state = replace(self.runtime.state, processes=(), exits_ready=False,
                                             local=book, exchange=book)
                actions = list(self.runtime.actions)
                for tag in ("recover", "retry"):
                    with self.assertRaises(Hold):
                        self.restart().recover(self.v1, round_id=tag)
                    self.assertEqual(self.runtime.actions, actions + ["start"])
                    self.assertTrue(self.runtime.state.frozen and self.runtime.state.exits_ready)
                    self.assertEqual(len(self.runtime.state.processes), 1)
                clean = replace(HELD, orders=(stop,))
                self.runtime.state = replace(self.runtime.state, local=clean, exchange=clean)
                proof = self.restart().recover(self.v1, round_id="ok")
                self.assertEqual((proof["round"], proof["outcome"]), ("recover", "recovered"))

    def test_repair_with_no_exit_process_waits_frozen_for_protection(self):
        self.incompatible_old_version()
        target = replace(self.v2, commit="c"*40)
        book = replace(HELD, orders=(replace(HELD.orders[1], original="3"),))
        self.runtime.state = replace(self.runtime.state, processes=(), exits_ready=False, local=book, exchange=book)
        for tag in ("repair", "retry"):
            with self.assertRaises(Hold):
                self.restart().switch(target, round_id=tag)
            self.assertTrue(self.runtime.state.frozen and self.runtime.state.exits_ready)
            self.assertEqual(self.runtime.actions, ["stop", "start", "start"])
        clean = replace(HELD, orders=(HELD.orders[1],))
        self.runtime.state = replace(self.runtime.state, local=clean, exchange=clean)
        proof = self.restart().switch(target, round_id="ok")
        self.assertEqual((proof["round"], proof["outcome"]), ("repair", "loaded"))

    def _disagreement_rolls_back_while_coverage_is_uncertain(self, missing_trade):
        self.deployed()
        clean = replace(HELD, orders=(HELD.orders[1],))
        bare = replace(HELD, orders=())

        def after_start(runtime, version):
            local = exchange = clean
            if version == self.v2:
                local, exchange = (EMPTY, bare) if missing_trade else (bare, clean)
            runtime.state = replace(runtime.state, local=local, exchange=exchange)

        self.runtime.on_start = after_start
        proof = self.engine.switch(self.v2, round_id="mismatch")
        self.assertEqual(proof["outcome"], "rolled-back")
        self.assertEqual(proof["loaded"], self.v1.loaded)
        self.assertIn(self.v2.key, self.engine.state["failed"])
        self.assertEqual(self.runtime.actions, ["stop", "start", "stop", "start"])
        self.assertTrue(self.runtime.state.frozen and self.runtime.state.exits_ready)

    def test_new_version_lost_order(self):
        self._disagreement_rolls_back_while_coverage_is_uncertain(False)

    def test_new_version_lost_position(self):
        self._disagreement_rolls_back_while_coverage_is_uncertain(True)

    def test_uncertain_protection_waits_without_restarting_or_issuing_receipt(self):
        self.deployed()
        stop = HELD.orders[1]
        split = replace(stop, original="1")
        unclear = replace(HELD, orders=(split, replace(split, order="second")))

        def readback(runtime, version):
            runtime.state = replace(runtime.state, local=unclear, exchange=unclear)

        self.runtime.on_start = readback
        for attempt in ("two", "retry"):
            with self.assertRaises(Hold):
                self.restart().switch(self.v2, round_id=attempt)
            self.assertTrue(self.runtime.state.exits_ready and self.runtime.state.frozen)
            self.assertEqual(self.runtime.actions, ["stop", "start"])
        clean = replace(HELD, orders=(replace(stop, original="2.00"),))
        self.runtime.state = replace(self.runtime.state, local=clean, exchange=clean)
        engine = self.restart()
        proof = engine.switch(self.v2, round_id="resume")
        self.assertEqual((proof["round"], proof["outcome"]), ("two", "loaded"))
        self.assertEqual(len(engine.state["receipts"]), 2)
        self.assertNotIn(self.v2.key, engine.state["failed"])
        self.assertEqual(self.runtime.actions, ["stop", "start"])

    def test_holding_identity_is_checked_across_restart(self):
        self.deployed()
        held = HELD.positions[0]
        stop = HELD.orders[1]
        target = replace(self.v1, commit="d" * 40)

        def readback(p, o):
            book = replace(HELD, positions=(p,), orders=(o,))
            self.runtime.state = replace(self.runtime.state, local=book, exchange=book)

        def changed(runtime, version):
            readback(replace(held, symbol="ALTUSDT"), replace(stop, symbol="ALTUSDT"))

        self.runtime.on_start = changed
        with self.assertRaises(Hold):
            self.engine.switch(target, round_id="switch")
        readback(replace(held, side="short"), replace(stop, side="buy"))
        with self.assertRaises(Hold):
            self.restart().switch(target, round_id="retry")
        self.assertTrue(self.runtime.state.frozen and self.runtime.state.exits_ready)
        readback(replace(held, amount="1"), replace(stop, original="1"))
        proof = self.restart().switch(target, round_id="resume")
        self.assertEqual((proof["round"], proof["exclude"]), ("switch", []))
        self.assertEqual(self.runtime.actions, ["stop", "start"])

    def test_recovery_without_old_holding_identity_cannot_assume_a_match(self):
        self.deployed()
        self.runtime.state = replace(self.runtime.state, processes=(), exits_ready=False)

        def lost(runtime, version):
            raise TimeoutError

        self.runtime.on_start = lost
        with self.assertRaises(TimeoutError):
            self.engine.recover(self.v1, round_id="recover")
        saved = json.loads(self.engine.path.read_text())
        saved["intent"].pop("identity", None)
        self.engine.path.write_text(json.dumps(saved))
        with self.assertRaises(Hold):
            self.restart().recover(self.v1, round_id="retry")
        self.runtime.state = replace(self.runtime.state, exchange=EMPTY, local=EMPTY)
        proof = self.restart().recover(self.v1, round_id="retry")
        self.assertEqual((proof["round"], proof["outcome"]), ("recover", "recovered"))
        self.assertEqual(self.runtime.actions, ["start"])

    def test_remaining_entry_prevents_completion_and_replay(self):
        self.deployed()
        def still_open(runtime, version):
            runtime.state = replace(runtime.state, exchange=HELD, local=HELD)
        self.runtime.on_start = still_open
        with self.assertRaises(Hold):
            self.engine.switch(self.v2, round_id="r2")
        with self.assertRaises(Hold):
            self.restart().switch(self.v2, round_id="r3")
        cleared = replace(HELD, orders=(HELD.orders[1],))
        self.runtime.state = replace(self.runtime.state, exchange=cleared, local=cleared)
        proof = self.restart().switch(self.v2, round_id="r4")
        self.assertEqual(proof["round"], "r2")
        self.assertEqual(self.runtime.actions, ["stop", "start"])

    def test_order_identifiers_scoped_to_symbol(self):
        held = replace(HELD.positions[0], symbol="ALTUSDT", trade="holding-2")
        orders = tuple(replace(o, symbol=held.symbol, trade=held.trade) for o in HELD.orders)
        combined = replace(HELD, positions=HELD.positions + (held,), orders=HELD.orders + orders)
        self.assertEqual(len(compare(combined, combined, 100, 5)), 2)

    def test_simultaneous_resource_peaks_and_reference_closure(self):
        params = dict(upgrade=Usage(10, 20), retrain=Usage(20, 30), backup=Usage(30, 40),
                      projected_history=80, probe=HistoryProbe(70, Usage(10, 10), 9))
        self.assertEqual(len(alerts(available=Usage(70, 100), restart_window=9, **params)), 4)
        params["probe"] = HistoryProbe(80, Usage(12, 12), 10)
        self.assertEqual(alerts(available=Usage(73, 103), restart_window=11, **params), ())
        roots = {n: [n] for n in ("manifest", "schedule", "ci", "positions", "rollback", "research")}
        graph = {n: [] for n in roots}
        graph.update(research=["dataset"], dataset=["prediction"], prediction=["dataset"], stale=[])
        self.assertEqual(unreferenced(graph, roots), {"stale"})
        del roots["ci"]
        with self.assertRaises(ValueError):
            unreferenced(graph, roots)
