"""原生缺口：GitHub 没有按主线预算核对 Python 语句数的必需检查。"""
import ast
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

FILE = ".github/line-budget.json"


def git(*args):
    return subprocess.check_output(["git", *args]).decode().strip()


def check(base):
    incoming = json.loads(Path(FILE).read_bytes())
    budget = json.loads(git("show", f"{base}:{FILE}"))
    # 仅切换计量单位的首次提交，旧基线没有语句预算。
    if base == "717c2ff65fddc612884d3356ea01b2e2bb801561":
        budget = dict(production=740, research=997, tests=650, agents_bytes=9271)
    if set(incoming) != set(budget) or any(type(n) is not int or n <= 0 for n in incoming.values()):
        sys.exit("预算字段无效。无法核算上限。请保留主线字段和正整数。")
    if incoming != budget and git("diff", "--name-only", base, "HEAD") != FILE:
        sys.exit("预算必须单独提交。代码不能自行放宽上限。请另开只改预算的 PR。")
    counts = Counter(agents_bytes=Path("AGENTS.md").stat().st_size)
    for path in git("ls-files", "-z", "*.py").split("\0"):
        if not path:
            continue
        if path.startswith(("tests/", ".github/")):
            group = "tests"
        elif path.startswith("ops/research/") or path == "user_data/adverse.py":
            group = "research"
        else:
            group = "production"
        tree = ast.parse(Path(path).read_bytes(), filename=path)
        counts[group] += sum(isinstance(node, ast.stmt) for node in ast.walk(tree))
    for key, limit in budget.items():
        print(key, counts[key], "/", limit)
        if counts[key] > min(limit, incoming[key]):
            sys.exit(f"{key} 超出预算。合并会使主线超限。请精简或先单独调整预算。")


if __name__ == "__main__":
    check(sys.argv[1])
