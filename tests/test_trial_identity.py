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
