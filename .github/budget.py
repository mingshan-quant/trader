"""原生缺口：GitHub 没有按主线预算核对 Python 语句数的必需检查。"""
import ast
import json
import re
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
    if set(incoming) != set(budget) or any(type(n) is not int or n <= 0 for n in incoming.values()):
        sys.exit("预算字段无效。无法核算上限。请保留主线字段和正整数。")
    if incoming != budget and git("diff", "--name-only", base, "HEAD") != FILE:
        sys.exit("预算必须单独提交。代码不能自行放宽上限。请另开只改预算的 PR。")
    counts = Counter(agents_bytes=Path("AGENTS.md").stat().st_size)
    # 信号区里一行就是一道题的来源，算数据，不算程序。只认 screen.py 的第一对标记，别处写了标记也照数，防正式代码借它躲预算。
    zone = {ast.dump(part) for file in Path().glob("ops/research/screen.py")
            for text in re.findall(r"(?ms)^# 信号区开始.*?^# 信号区结束", file.read_text())[:1] for part in ast.parse(text).body}
    for path in filter(None, git("ls-files", "-z", "*.py").split("\0")):
        if path.startswith(("tests/", ".github/")):
            group = "tests"
        elif path.startswith(("ops/research/", "ops/launchd/")) or path == "user_data/adverse.py":
            group = "research"
        else:
            group = "production"
        tree = ast.parse(Path(path).read_bytes(), filename=path)
        # 策略里从信号区整个抄来的函数也不算。抄完改过就对不上，照数。
        counts[group] += sum(isinstance(node, ast.stmt) for part in tree.body
                             if not (re.match(r"ops/research/screen\.py$|user_data/strategies/", path) and ast.dump(part) in zone)
                             for node in ast.walk(part))
    for key, limit in budget.items():
        print(key, counts[key], "/", limit)
        if counts[key] > min(limit, incoming[key]):
            sys.exit(f"{key} 超出预算。合并会使主线超限。请精简或先单独调整预算。")


if __name__ == "__main__":
    check(sys.argv[1])
