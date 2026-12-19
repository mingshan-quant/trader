import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from ops.dispatch.local import complete,change_id
from ops.host import env_for
import json


class Local(unittest.TestCase):
    def test_continuation_requires_change(self):
        with TemporaryDirectory() as tmp:
            p=Path(tmp)
            old=change_id(p)
            (p/'明山看板.md').write_text('本轮报告')
            self.assertEqual(old,change_id(p))
            (p/'ops').mkdir()
            (p/'ops'/'ok.py').write_text('x = 1')
            new=change_id(p)
            data=dict(status="continue",topic="none",summary="隔离通过")
            self.assertEqual(complete(data,old,new,1).resume,"checkpoint-"+new)
            with self.assertRaises(ValueError):
                complete(data,old,old,1)
            data.update(status="wait",topic="claude")
            self.assertEqual(complete(data,old,old,1).waits[0].topic,"claude")
            for summary in ["https://example.org", "192.0.2.1", "a\nb", ""]:
                with self.assertRaises(ValueError):
                    complete(dict(data,summary=summary),old,old,1)

    def test_only_allowlisted_environment(self):
        with TemporaryDirectory() as tmp:
            p=Path(tmp)
            (p/'host.json').write_text(json.dumps(dict(user="test",path="/bin")))
            self.assertFalse(any(k.endswith(("_TOKEN","_KEY")) for k in env_for(p)))

class Fees(unittest.TestCase):
    def test_subscription(self):
        from ops.dispatch.subscription import eligible, Unavailable
        import hashlib
        a=dict(type="chatgpt",planType="demo",email="demo")
        e=dict(identity=hashlib.sha256(b"demo").hexdigest(),plan='demo',auto_topup_off=True)
        l=dict(credits=dict(hasCredits=False,unlimited=False,balance='0'),primary=dict(usedPercent=10))
        self.assertEqual(eligible(a,l,e),10)
        for bad in (dict(l,primary={}),dict(l,primary=dict(usedPercent=100)),dict(l,credits={}),
                    dict(l,credits=dict(hasCredits=True,unlimited=False,balance="1"))):
            with self.assertRaises(Unavailable):
                eligible(a,bad,e)
        for exp in (dict(e,identity="other"),dict(e,auto_topup_off=False)):
            with self.assertRaises(Unavailable):
                eligible(a,l,exp)

    def test_equivalent_zero_balance(self):
        from ops.dispatch.subscription import eligible, Unavailable
        import hashlib
        a = dict(type="chatgpt", planType="demo", email="demo")
        e = dict(identity=hashlib.sha256(b"demo").hexdigest(), plan="demo", auto_topup_off=True)
        for value in (0, 0.0, "0.00", "-0", "0e-5"):
            with self.subTest(value=value):
                l = dict(credits=dict(hasCredits=False, unlimited=False, balance=value),
                         primary=dict(usedPercent=5))
                self.assertEqual(eligible(a, l, e), 5)
        for value in (True, False, "1e-888", "0.01", "NaN", "0_0", "", None):
            with self.subTest(value=value), self.assertRaises(Unavailable):
                eligible(a, dict(credits=dict(hasCredits=False, unlimited=False, balance=value),
                                 primary=dict(usedPercent=5)), e)


class InstructionCopy(unittest.TestCase):
    def test_sections_byte_exact(self):
        root=Path(__file__).resolve().parents[1]
        source=(root/'Dajiangjun.md').read_bytes()
        agents=(root/'AGENTS.md').read_bytes()
        for name in ('硬约束','异常处置与恢复'):
            marker=('## '+name+'\n').encode()
            def read_section(s):
                part=s.split(marker)
                self.assertEqual(len(part),2)
                return part[1].split(b'## ',1)[0]
            self.assertEqual(read_section(source),read_section(agents))
