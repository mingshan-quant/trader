"""隔离回流只用合成记录，全部临时文件在测试退出时清理。"""
from dataclasses import asdict, replace
from fractions import Fraction
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ops.reconcile.daily import Archive, Cash, Fill, Prediction, Snapshot
from ops.risk.nav import Nav, Policy, Sample, Transfer


FILL = Fill("test", "AAAUSDT", "deal", "order", "rule", "sell", "1", "10", "2",
            "0.1", "USDT", 130, 120, "")
FEE = Cash("test", "COMMISSION", "cash", "-0.1", "USDT", 130, "AAAUSDT", "deal", "")
REALIZED = replace(FEE, kind="REALIZED_PNL", amount="2")
FUNDING = replace(FEE, kind="FUNDING_FEE", amount="-0.3", candidate="rule", trade_id="")
DEPOSIT = Cash("test", "TRANSFER", "deposit", "10", "USDT", 110, "", "", "")
PREDICT = Prediction("test", "AAAUSDT", "prediction", "rule", "exp", 100, 119, 120, 135,
                     "0.002", 1, "forward")
DATA = (FILL, FEE, REALIZED, FUNDING, DEPOSIT)


def snapshots():
    # 100 起始权益，划入 10 后净值不变，期末毛利 2，费用 0.1，
    # 资金费支出 0.3，浮盈较起点减少 2.6，总净损益 -1。
    policy = Policy(5, "0")
    start = Nav.first(Sample("100", 100, "a", 100, (), True), 100, policy)
    flow = Transfer(1, "deposit", 110, "10", "100", 110, "ref", "0", "before")
    end = start.update(Sample("109", 140, "b", 140, (flow,), True), 140, policy)
    return Snapshot("test", "100", "3", start, True), Snapshot("test", "109", "0.4", end, True)


class Reconciliation(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.start, self.end = snapshots()
        self.store = self.enterContext(Archive(self.root))

    def daily(self):
        return self.store.daily(self.start, self.end)

    def test_replay_is_idempotent_and_costs_are_counted_once(self):
        for row in DATA:
            self.assertEqual(self.store.add(row), "added")
            self.assertEqual(self.store.add(row), "duplicate")
        result = self.daily()
        self.assertFalse(result.blocks_promotion)
        self.assertEqual(result.equity_net, -1)
        self.assertEqual(result.realized_net, Fraction(8, 5))
        self.assertEqual(result.candidate_realized, {"rule": Fraction(8, 5)})
        self.assertEqual(result.nav_return, Fraction(-1, 110))
        self.assertEqual(result.drawdown, Fraction(1, 110))

    def test_fill_key_scopes_and_persistent_conflicts(self):
        for row in DATA:
            self.store.add(row)
        self.assertEqual(self.store.add(replace(FILL, account="other")), "added")
        self.assertEqual(self.store.add(replace(FEE, account="other")), "added")
        another = replace(FILL, symbol="BBBUSDT", at=141)
        self.assertEqual(self.store.add(another), "added")
        self.assertFalse(self.daily().blocks_promotion)
        self.assertEqual(self.store.add(replace(FILL, price="11")), "conflict")
        self.assertEqual(self.store.add(replace(FEE, amount="-0.12")), "conflict")
        with Archive(self.root) as reopened:
            result = reopened.daily(self.start, self.end)
            self.assertEqual(result.realized_net, Fraction(8, 5))
            self.assertTrue(result.blocks_promotion)
            self.assertIn("同一去重键内容冲突", result.issues)

    def test_missing_or_offsetting_difference_still_blocks(self):
        for row in DATA:
            if row not in (FEE, REALIZED):
                self.store.add(row)
        self.store.add(replace(FEE, amount="-0.2"))
        self.store.add(replace(REALIZED, amount="2.1"))
        self.assertIn("逐笔成交与损益或手续费流水不符", self.daily().issues)

    def test_unknown_currency_unattributed_funding_and_unknown_kinds(self):
        for row in DATA:
            if row != FUNDING:
                self.store.add(row)
        self.store.add(replace(FUNDING, candidate=""))
        self.store.add(replace(FUNDING, txid="foreign", asset="OTHER"))
        self.store.add(replace(FEE, kind="UNKNOWN"))
        self.assertEqual(len(self.daily().issues), 3)

    def test_cannot_promote_without_transfer_or_verified_shares(self):
        for row in DATA:
            if row != DEPOSIT:
                self.store.add(row)
        self.assertTrue(self.daily().blocks_promotion)
        self.store.add(DEPOSIT)
        self.assertFalse(self.daily().blocks_promotion)
        wrong = replace(self.end.nav, shares="109")
        self.assertTrue(self.store.daily(self.start, replace(self.end, nav=wrong)).blocks_promotion)
        self.assertTrue(self.store.daily(self.start, replace(self.end, complete=False)).blocks_promotion)
        self.assertTrue(self.store.daily(self.start, replace(self.end, unrealized="0")).blocks_promotion)
        self.assertTrue(self.store.daily(self.start, replace(self.end, nav=replace(
            self.end.nav, locked=True))).blocks_promotion)

    def test_forward_prediction_timing_and_linkage(self):
        for i, variant in enumerate((PREDICT, replace(PREDICT, do_predict=-1),
                                      replace(PREDICT, available_at=121),
                                      replace(PREDICT, decision_at=119),
                                      replace(PREDICT, origin="backfill"),
                                      replace(PREDICT, expires_at=120),
                                      replace(PREDICT, trained_until=130), None)):
            with self.subTest(i=i), Archive(self.root / str(i)) as archive:
                for row in DATA:
                    if row == FILL:
                        row = replace(row, prediction_id=PREDICT.prediction_id)
                    archive.add(row)
                if variant is not None:
                    archive.add(variant)
                self.assertEqual(archive.daily(self.start, self.end).blocks_promotion, i != 0)

    def test_readonly_file_handling_and_rejection_are_atomic(self):
        file = self.root / "synthetic.jsonl"
        batch = [dict(type=type(row).__name__, data=asdict(row)) for row in DATA]
        valid = "\n".join(map(json.dumps, batch))
        batch[-1]["data"]["unregistered"] = "x"
        file.write_text("\n".join(map(json.dumps, batch)))
        with self.assertRaises(ValueError):
            self.store.receive(file)
        file.write_text(valid)
        self.assertEqual(self.store.receive(file), {"added": 5})
        self.assertEqual(self.store.receive(file), {"duplicate": 5})
        self.assertEqual(file.read_text(), valid)
        self.assertFalse(self.daily().blocks_promotion)

    def test_snapshot_boundaries_are_left_open_right_closed(self):
        for row in DATA:
            self.store.add(row)
        self.store.add(replace(FUNDING, txid="start", at=100))
        self.store.add(replace(FUNDING, txid="after", at=141))
        self.assertFalse(self.daily().blocks_promotion)
        self.store.add(replace(FUNDING, txid="end", at=140))
        self.assertTrue(self.daily().blocks_promotion)

    def test_repeated_fields_preserve_types_and_rollback_the_batch(self):
        file = self.root / "batch.jsonl"
        first = json.dumps(dict(type="Cash", data=asdict(FEE))) + "\n"
        for row, key, other in ((FILL, "price", "11"), (FILL, "fee", "0.2"),
                                (FILL, "candidate", "other"), (FEE, "amount", "-0.2"),
                                (FILL, "type", "Cash"), (PREDICT, "do_predict", True),
                                (PREDICT, "data", dict(asdict(PREDICT), do_predict=True))):
            original = dict(type=type(row).__name__, data=asdict(row))
            value = (original if key in original else original["data"])[key]
            field = json.dumps(key) + ": " + json.dumps(value)
            escaped = '"\\u%04x%s": ' % (ord(key[0]), key[1:])
            changed = escaped + json.dumps(other)
            for pair in ((field, changed), (changed, field)):
                with self.subTest(key=key, pair=pair), self.assertRaises(ValueError):
                    file.write_text(first + json.dumps(original).replace(field, ", ".join(pair)))
                    self.store.receive(file)

        data = asdict(FILL)
        reordered = dict(reversed(data.items()))
        file.write_text(first + '{"type":"Fill","data":%s,"data":%s}' %
                        (json.dumps(data), json.dumps(reordered)))
        with Archive(self.root) as reopened:
            self.assertEqual(reopened.receive(file), {"added": 2})
            self.assertEqual(reopened.receive(file), {"duplicate": 2})

    def test_concurrent_batch_cannot_mix_conflicts_and_records(self):
        for row in DATA:
            if row != FEE:
                self.store.add(row)
        self.assertTrue(self.daily().blocks_promotion)
        file = self.root / "correction.jsonl"
        file.write_text("\n".join(json.dumps(dict(type=type(r).__name__, data=asdict(r)))
                                  for r in (FEE, replace(FILL, price="11"))))
        commits = []
        with Archive(self.root) as writer:
            # 补齐手续费的同一批还含冲突。提交前后均须待核。
            def correct(sql):
                if "FROM records" in sql and not commits:
                    commits.append(writer.receive(file))

            self.store.db.set_trace_callback(correct)
            try:
                during = self.daily()
            finally:
                self.store.db.set_trace_callback(None)
        self.assertEqual(commits, [{"added": 1, "conflict": 1}])
        self.assertTrue(self.daily().blocks_promotion)
        self.assertTrue(during.blocks_promotion)
