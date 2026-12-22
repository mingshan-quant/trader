"""原生缺口：用隔离样例确认规则冲突和越界引用确实被拒绝。"""
import ast
from pathlib import Path
import runpy

import pytest

repo = runpy.run_path(".github/check_repo.py")


@pytest.mark.parametrize("file,content", [
    ("extra", ""), ("a/AGENTS.md", ""), ("a/CLAUDE.local.md", ""),
    ("CLAUDE.md", ""), ("AGENTS.override.md", ""),
    ("README.md", "[依据](missing.md)"), ("ops/a.py", '"""普通注释"""'),
    ("user_data/strategies/A.py", "from ops.board import add"),
    ("user_data/strategies/A.py", "import B as other"),
    ("user_data/strategies/A.py", "x._exchange"),
    ("user_data/strategies/A.py", "x._api"),
    ("user_data/strategies/A.py", "fapiCall()"),
])
def test_reject(tmp_path, monkeypatch, file, content):
    monkeypatch.chdir(tmp_path)
    path = Path(file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    assert list(repo["check"](path, set(), {"ops", "B"}))


def test_private():
    for secret in ("-----BEGIN " + "OPENSSH PRIVATE KEY-----", ".".join(["192","0","2","1"]), ":".join(["2001", "db8", "", "1"])):
        assert repo["sensitive"](secret)
    for text in ("0.0.0.0", "127.0.0.1", "x[::8]", "x[0][384::96]"):
        assert not repo["sensitive"](text, True)
    assert not list(repo["strategy"](Path("a.py"), ast.parse('"_exchange"'), set()))
