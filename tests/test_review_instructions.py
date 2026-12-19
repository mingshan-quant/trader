"""临时仓库中的文件预检，不启动任一 CLI，也不推断会话实际加载结果。"""
import hashlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from ops.review import instructions


class InstructionTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.base / "parent" / "project"
        self.root.mkdir(parents=True)
        source = Path(__file__).resolve().parents[1]
        self.files = {name: (source / name).read_bytes() for name in ("Dajiangjun.md", "AGENTS.md")}
        for name, data in self.files.items():
            (self.root / name).write_bytes(data)
        self.agents = self.root / "AGENTS.md"
        self.text = self.files["AGENTS.md"].decode()
        # 上级目录探测也只在临时目录内执行。
        present = instructions._present
        self.enterContext(patch.object(instructions, "_present",
            lambda p: p.is_relative_to(self.base) and present(p)))

    def verify(self):
        return instructions.verify_instructions(self.root)

    def test_both_raw_digests_and_unrelated_conclusions(self):
        digests = self.verify()
        self.assertEqual(digests, {k: hashlib.sha256(v).hexdigest() for k, v in self.files.items()})
        self.agents.write_text(self.text + "\n其他已核准的结论。\n")
        changed = self.verify()
        self.assertNotEqual(changed["AGENTS.md"], digests["AGENTS.md"])
        self.assertEqual(changed["Dajiangjun.md"], digests["Dajiangjun.md"])

    def test_both_files_changed_together_cannot_replace_original(self):
        for name, data in self.files.items():
            (self.root / name).write_bytes(data.replace(b"20%", b"21%"))
        with self.assertRaises(ValueError):
            self.verify()

    def test_exact_section_and_unique_heading(self):
        for text in (self.text.replace("20%", "21%", 1),
                     self.text.replace("如实说明", "如实说明 "),
                     self.text.replace("## 续做依据", "附加指令\n\n## 续做依据"),
                     self.text.replace("\n", "\r\n"),
                     self.text + "\n  ## 硬约束 ###   \n",
                     self.text + "\n### 异常处置与恢复\n",
                     self.text + "\n硬约束\n---\n"):
            self.agents.write_bytes(text.encode())
            with self.assertRaises(ValueError):
                self.verify()

    def test_copies_hidden_in_code_or_comment_are_not_sections(self):
        for start, end in (("```md", "```"), ("~~~~", "~~~~"), ("<!--", "-->"), ("<pre>", "</pre>")):
            self.agents.write_text(start + "\n" + self.text + "\n" + end + "\n")
            with self.assertRaises(ValueError):
                self.verify()
        self.agents.write_text(self.text + "\n```\n## 硬约束\n```\n")
        self.verify()

    def test_project_and_parent_overrides_are_never_opened(self):
        for directory, name in ((self.root, "CLAUDE.local.md"),
                                (self.root / "ops", "AGENTS.md"),
                                (self.root / "tests", "AGENTS.override.md"),
                                (self.root / ".claude", "CLAUDE.md"),
                                (self.root.parent, "CLAUDE.md"),
                                (self.base, "AGENTS.md"),
                                (self.base / ".claude", "CLAUDE.local.md"),
                                (self.base / ".claude" / "rules", "other.md"),
                                (self.root / ".claude" / "rules", "extra.md")):
            directory.mkdir(exist_ok=True, parents=True)
            file = directory / name
            file.write_bytes(b"\xff")
            with patch.object(instructions, "_read", side_effect=AssertionError("不应打开")):
                with self.assertRaises(ValueError):
                    self.verify()
            file.unlink()
        self.verify()

    def test_missing_or_linked_instructions_are_rejected(self):
        self.agents.unlink()
        with self.assertRaises(ValueError):
            self.verify()
        target = self.base / "fixture"
        target.write_text(self.text)
        self.agents.symlink_to(target)
        with self.assertRaises(ValueError):
            self.verify()
        self.agents.unlink()
        self.agents.write_text(self.text)
        (self.root / "CLAUDE.md").symlink_to(self.base / "missing")
        with self.assertRaises(ValueError):
            self.verify()
