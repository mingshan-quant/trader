"""R003 只用虚构费率测试事件供给，测试无需行情归档。"""

from datetime import date, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ops.host import research_signals
from ops.research.r003 import count


def rows():
    first = (date(2024, 11, 1) - date(1970, 1, 1)).days * 24
    return [[(first + i * 8) * 3_600_000 + 1, 8, "0.0001"] for i in range(61 * 3)]


class FundingPilot(unittest.TestCase):
    def test_frozen_budget_and_scope(self):
        plan = Path(count.__file__).with_name("registration.md")
        self.assertEqual(sha256(plan.read_bytes()).hexdigest(), count.REGISTERED)
        self.assertEqual(count.MONTHS, ("2024-11", "2024-12"))
        self.assertEqual(count.threshold(), 344)
        self.assertEqual((count.PILOT_DAYS, count.MAX_DAYS), (59, 729))

    def test_crossing_is_inclusive_and_persistence_is_not_another_event(self):
        series = rows()
        for i in (0, 3, 5, 6, 7, 8, 9, 11, -1):
            series[i][2] = "0.0032"
        self.assertEqual(count.event_days(series), {date(2024, 11, 2), date(2024, 11, 4)})

    def test_both_intervals_must_be_eight_hours(self):
        series = rows()
        series[3][1] = 4
        series[4][2] = "0.004"
        series.insert(3, [series[3][0] - 4 * count.HOUR_MS, 4, "0.001"])
        self.assertEqual(count.event_days(series), set())

    def test_same_market_day_is_one_and_planning_rounds_down(self):
        days = {date(2024, 11, 2) + timedelta(days=i) for i in range(27)}
        result = count.summary([days] * 30)
        self.assertEqual(result["active_days"], 27)
        self.assertEqual(result["projected_before_dependence"], 333)
        self.assertEqual(result["missing_before_dependence"], 11)
        self.assertEqual(result["status"], "供给不足，搁置")
        days.add(date(2024, 11, 29))
        self.assertEqual(count.summary([days])["missing_before_dependence"], 0)
        self.assertEqual(count.summary([set()])["missing_before_dependence"], 344)

    def test_gaps_duplicates_nonfinite_and_late_records_halt_count(self):
        original = rows()
        late = rows()
        late[3][0] += 15 * 60_000 - 1
        nonfinite = rows()
        nonfinite[4][2] = "NaN"
        for invalid in ([], original[1:], original[:-1], original[:3] + original[4:],
                        original[:4] + original[3:], late, nonfinite):
            with self.assertRaises(ValueError):
                count.event_days(invalid)


class ResearchSignals(unittest.TestCase):
    def test_evidence_changes_are_isolated_from_pilot_files(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            expected = {name: {} for name in ("r002", "r003", "r004", "r005", "r006")}
            self.assertEqual(research_signals(state), expected)
            folder = state / "research" / "r003"
            folder.mkdir(parents=True)
            previous = folder.with_name("r002")
            previous.mkdir()
            (previous / "registration.md").write_bytes(b"earlier")
            expected["r002"]["registration.md"] = sha256(b"earlier").hexdigest()
            for name in ("registration.md", "review.json", "archive-index.json"):
                for value in (b"one", b"two"):
                    (folder / name).write_bytes(value)
                    expected["r003"][name] = sha256(value).hexdigest()
                    self.assertEqual(research_signals(state), expected)
            (folder / "pilot-example.json").write_bytes(b"pilot")
            (folder / "inputs-example.json").write_bytes(b"inputs")
            self.assertEqual(research_signals(state), expected)
            (folder / "review.json").unlink()
            del expected["r003"]["review.json"]
            self.assertEqual(research_signals(state), expected)
            fourth = folder.with_name("r004")
            fourth.mkdir()
            for name in ("registration.md", "review.json", "archive-index.json"):
                (fourth / name).write_bytes(b"fourth")
                expected["r004"][name] = sha256(b"fourth").hexdigest()
                self.assertEqual(research_signals(state), expected)

    def test_evidence_links_are_rejected(self):
        with TemporaryDirectory() as tmp:
            state = Path(tmp)
            folder = state / "research" / "r003"
            folder.mkdir(parents=True)
            (folder / "archive-index.json").symlink_to(folder / "other.json")
            with self.assertRaises(ValueError):
                research_signals(state)
