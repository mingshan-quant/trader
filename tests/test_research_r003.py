"""保留研究登记和唤醒的测试。"""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from ops.host import research_signals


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
