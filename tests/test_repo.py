"""原生缺口：用隔离样例确认规则冲突和越界引用确实被拒绝。"""
import ast, re, shutil, subprocess
from pathlib import Path
import runpy

import pytest

repo = runpy.run_path(".github/check_repo.py")


@pytest.mark.parametrize("file,content", [
    ("extra", ""), ("a/AGENTS.md", ""), ("a/CLAUDE.local.md", ""),
    ("CLAUDE.md", ""), ("AGENTS.override.md", ""), ("README.md", "[依据](missing.md)"),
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


def test_mainline_is_where_the_branch_left(tmp_path):
    # 照 ci.yml 那一行真取一次主线。别人刚合入的新测试，没追平的分支不拿来跑；追平以后要跑到。
    line, = re.findall(r'git worktree add --detach "\$RUNNER_TEMP/mainline" .+', Path(".github/workflows/ci.yml").read_text())
    assert '"$(git merge-base "$BASE" HEAD)"' in line
    if not shutil.which("git"): return  # 官方镜像里没有 git，只核到上面这句；有 git 的机器往下真跑
    script = f"""export GIT_AUTHOR_NAME=x GIT_AUTHOR_EMAIL=x GIT_COMMITTER_NAME=x GIT_COMMITTER_EMAIL=x GIT_CONFIG_GLOBAL=/dev/null
git init -q -b main; echo 旧 > 旧测试; git add .; git commit -qm 旧; git checkout -q -b pr; git commit -q --allow-empty -m 改
git checkout -q main; echo 新 > 新测试; git add .; git commit -qm 新; BASE=$(git rev-parse HEAD); git checkout -q pr
RUNNER_TEMP=$PWD/没追平; {line} >&2; git merge -q -m 追平 main; RUNNER_TEMP=$PWD/追平; {line} >&2"""
    subprocess.run(["/bin/sh", "-ec", script], cwd=tmp_path, check=True, capture_output=True)
    assert [{file.name for file in (tmp_path/name/"mainline").iterdir()} - {".git"} for name in ("没追平", "追平")] == [{"旧测试"}, {"旧测试", "新测试"}]
