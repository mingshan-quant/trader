import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from ops.board import HEADER, add, ingest


class LocalReport(unittest.TestCase):
    def test_concurrent(self):
        with tempfile.TemporaryDirectory() as p:
            f = Path(p)/'明山看板.md'
            f.write_text('已有记录\n')
            with ThreadPoolExecutor(8) as workers:
                inserted = list(workers.map(lambda n: add("进度", f"事项{n%13}。", str(n%13), root=p),range(52)))
            self.assertEqual(sum(inserted),13)
            text=f.read_text()
            self.assertIn("已有记录",text)
            for n in range(13):
                self.assertEqual(text.count(f"事项{n}。"),1)
            self.assertEqual(f.stat().st_mode & 0o077, 0)

    def test_local_offline_replay(self):
        with tempfile.TemporaryDirectory() as p:
            event=dict(id='a'*32,ts=100,kind="unresolved",symbol="DEMOUSDT",side="long",
                       quantity="0.21",reason="撤平未核准，保留待办并继续核查")
            (Path(p)/'bad.json').write_text('{}')
            (Path(p)/(event['id']+'.json')).write_text(json.dumps(event))
            self.assertEqual(ingest(p,root=p),1)
            self.assertEqual(ingest(p,root=p),0)
            b=(Path(p)/'明山看板.md').read_text()
            self.assertIn("DEMOUSDT long 0.21",b)
            self.assertEqual(b.split('## 按日归档')[1].count('未通过格式检查'),1)

    def test_archive_replay_across_midnight(self):
        from datetime import datetime, timezone
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"明山看板.md"
            path.write_text(HEADER + "## 首笔\n状态保留\n\n## 按日归档\n\n")
            with patch("ops.board.datetime") as clock:
                for day in (1, 2, 1):
                    clock.now.return_value = datetime(2026, 1, day, 6, tzinfo=timezone.utc)
                    add("进度", f"回执{day}", str(day), root=folder)
                add("进度", "另一个回执", "other", root=folder)
            body = path.read_text()
            self.assertTrue(body.startswith(HEADER + "## 首笔"))
            self.assertEqual(body.count("<summary>"), 2)
            self.assertEqual(body.count("回执1"), 1)
            self.assertEqual(body.count("回执2"), 1)
            self.assertLess(body.index("回执2"), body.index("另一个回执"))
            self.assertLess(body.index("另一个回执"), body.index("回执1"))

    def test_alert_times_on_front(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/"明山看板.md"
            path.write_text(HEADER + "## 首笔\n状态保留\n\n## 按日归档\n\n")
            add("异常", "较早异常", "early", root=folder)
            add("待明山", "本人事项", "later", root=folder)
            add("待明山", "本人事项", "later", root=folder)
            add("进度", "首笔成交核验（合成验证）", "fill", root=folder)
            front, history = path.read_text().split("## 按日归档")
            self.assertIn("首笔成交核验", front)
            self.assertLess(front.index("本人事项"), front.index("较早异常"))
            self.assertEqual(front.count("本人事项"), 1)
            self.assertIn(history.split("- ",1)[1].split("　")[0], front)

    def test_unsafe_input(self):
        with tempfile.TemporaryDirectory() as p:
            for s in ('token: data','192.0.2.1','x\ny','user@host','https://example.org'):
                with self.assertRaises(ValueError):
                    add('异常',s,'test',root=p)


def test_transient_samples_do_not_accumulate(tmp_path):
    add("异常", "账户全停（合成验证）", "halt", root=tmp_path)
    for i in range(10):
        add("异常", f"净值暂停采样（{i}）", str(i), root=tmp_path)
    front, archive = (tmp_path / "明山看板.md").read_text().split("## 按日归档")
    assert front.count("净值暂停采样") == 1 and "净值暂停采样（9）" in front
    assert "账户全停" in front.splitlines()[1] and "暂停采样" not in front.splitlines()[1]
    assert archive.count("净值暂停采样") == 10
