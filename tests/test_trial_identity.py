"""只给仓检合成的提交和台账。改名不应把看过的日子变回独立样本。"""
import json, runpy
from pathlib import Path
import pytest

pull = runpy.run_path(".github/check_repo.py")["pull"]
FIRST, NEXT = "1" * 40, "2" * 40
SOURCE = "class Old(IStrategy):\n    limit = 3\n    def enter(self, x): return x > Old.limit\n"
RENAMED = "# 另一份文件\n" + SOURCE.replace("Old", "Other").replace(" = ", "=")


def check(monkeypatch, code, span, *, together=False, revealed=False):
    row = {"误判份额": .01, "登记Issue": 1, "写的人": "大将军", "判的人": "军师",
           "笔数": 10, "净额": 10, "p值": .001, "策略文件": "Old.py", "策略提交": FIRST,
           "开发区间": ["2024-05-01", "2024-07-01"], "检验区间": ["2025-05-01", "2025-07-01"]}
    other = row | {"策略文件": "b/Other.py", "策略提交": NEXT, "检验区间": span,
                   "开发区间": ["2024-01-01", "2024-02-01"]}
    prior = {"独验": {}, "独验登记": {} if together else {"甲": row},
             "已揭区间": [["2024-03-01", "2024-04-01", "Old.py"]] if revealed else []}
    new = prior | {"独验登记": {"甲": row, "乙": other}}
    files = {FIRST: {"a/Old.py": SOURCE}, NEXT: {"b/Other.py": code} if code else {}}

    def git(cmd, *args):
        if cmd == "diff": return ""
        if args[-1].startswith("base:"): return json.dumps(prior)
        if cmd == "ls-tree": return "\0".join(files[args[-1]]) + "\0"
        rev, path = args[-1].split(":")
        return files[rev][path]

    monkeypatch.setitem(pull.__globals__, "git", git)
    ledger = Path(pull.__globals__["LEDGER"])
    read = Path.read_bytes
    monkeypatch.setattr(Path, "read_bytes", lambda p: json.dumps(new).encode() if p == ledger else read(p))
    return [msg for p, _, msg in pull([], "base") if p == str(ledger) and "独验" in msg]


@pytest.mark.parametrize("code,span,together,revealed,blocked", [
    ("unused = 1\n" + RENAMED, ["2025-06-30", "2025-08-01"], False, False, True),
    (SOURCE, ["2025-06-30", "2025-08-01"], False, False, True),
    (RENAMED, [["2025-08-01", "2025-09-01"], ["2024-06-30", "2024-08-01"]], False, False, True),
    (RENAMED, ["2025-06-30", "2025-08-01"], True, False, True),
    (RENAMED, ["2024-03-01", "2024-04-01"], False, True, True),
    (RENAMED, ["2025-07-01", "2025-08-01"], False, False, False),
    (RENAMED.replace(">", "<"), ["2025-06-30", "2025-08-01"], False, False, False),
    (None, ["2025-06-30", "2025-08-01"], False, False, True),
])
def test_trial_identity(monkeypatch, code, span, together, revealed, blocked):
    assert bool(check(monkeypatch, code, span, together=together, revealed=revealed)) == blocked


BASE = '''class Alpha:
    """策略说明"""
    stoploss = -0.07
    def enter(self, bars):
        signal = bars["close"] - bars["open"]
        return signal > 2
'''


@pytest.fixture
def code(monkeypatch):
    trial = runpy.run_path(".github/check_repo.py")["trial_code"]
    def fingerprint(source):
        def git(cmd, *args):
            return "src/A.py\0" if cmd == "ls-tree" else source
        monkeypatch.setitem(trial.__globals__, "git", git)
        return trial({"策略文件": "A.py", "策略提交": "a" * 40})
    return fingerprint


@pytest.mark.parametrize("variant", [
    BASE.replace("signal =", "unused = 42\n        signal ="),
    BASE.replace("策略说明", "另一段说明"),
    BASE.replace("signal", "momentum"),
    BASE.replace("Alpha", "Beta").replace("return", "pass\n        return"),
])
def test_same_trial(code, variant):
    assert code(BASE) == code(variant)


@pytest.mark.parametrize("variant", [
    BASE.replace("-0.07", "-0.08"),
    BASE.replace(" - ", " + "),
    BASE.replace(" > ", " >= "),
    BASE.replace('"close"', '"low"'),
    BASE.replace("signal =", "bars.pop('low')\n        signal ="),
    BASE.replace("signal =", "unused = bars.pop('low')\n        signal ="),
])
def test_distinct_trial(code, variant):
    assert code(BASE) != code(variant)


def test_bindings(code):
    src = "def f(x):\n    a, b = x\n    return a - b"
    assert code(src) != code(src.replace("a - b", "b - a"))
    assert code(src) == code(src.replace("a", "top").replace("b", "bottom"))
    assert code("def f(): return bid") != code("def f(): return ask")

def test_indirect_reads(code):
    src = 'def f():\n    amount = 2\n    return locals()["amount"]'
    assert code(src) != code(src.replace("2", "3"))
    assert code(src) != code(src.replace("amount =", "size ="))
