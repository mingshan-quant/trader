import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from ops.board import add, ingest
from ops.ci import verify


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
            self.assertEqual(b.count('未通过格式检查'),1)

    def test_unsafe_input(self):
        with tempfile.TemporaryDirectory() as p:
            for s in ('token: data','192.0.2.1','x\ny','user@host','https://example.org'):
                with self.assertRaises(ValueError):
                    add('异常',s,'test',root=p)

    def test_ci_rejects_skip_or_partial(self):
        r=unittest.TestResult()
        self.assertFalse(verify(r,0))
        r.testsRun=1
        self.assertTrue(verify(r,1))
        self.assertFalse(verify(r,2))
        r.skipped.append((None,'condition'))
        self.assertFalse(verify(r,1))
