"""原生缺口：GitHub 无法判断本仓规则冲突、原生缺口说明、策略的入场许可边界、台账只增和同 PR 混改。"""
import ast
import hashlib
import ipaddress
import json
import os
import re
import subprocess
from collections import Counter
from decimal import Decimal
from pathlib import Path
from urllib.parse import unquote

ROOT = Path.cwd()
RULES = {"AGENTS.md", "README.md", ".gitignore"}
LEDGER = "ops/research/登记.json"
CONFIG = "user_data/config-production.public.json"
CODE = re.compile(r"user_data/strategies/|ops/research/.*\.py$")
# 仅原生逐笔测试与生产策略一起切换。
COMMON = re.compile(r"\.github/|ops/risk/|user_data/adverse\.py$|tests/test_(?!native\b)[^/]+\.py$")
# 首仓核完再补两份说明，任何改动即撤销豁免。
LEGACY = {
    "ops/risk/nav.py": "52424b232740a0e68d784b64c207bd07a61c15e4c96354a2c301a6dcd1b1eb42",
    "ops/risk/halt.py": "738d6462767313487ee491222bd7343252c5088e6489d973f14cc5a8c09fd417",
}
PRIVATE = re.compile(r"-----BEGIN [A-Z0-9 -]*PRIVATE KEY-----")
ADDRESS = re.compile(r"(?<![0-9.])(?:[0-9]{1,3}\.){3}[0-9]{1,3}(?![0-9.])|(?<![\w:])[\da-fA-F:]*:[\da-fA-F:]*:[\da-fA-F:]+(?![\w:])")


def sensitive(line, python=False):
    if python:
        line = re.sub(r"(?<=[\w\]])\[\d*::\d+\]", "", line)
    if PRIVATE.search(line):
        return True
    for value in ADDRESS.findall(line):
        try:
            if str(ipaddress.ip_address(value)) not in {"0.0.0.0", "127.0.0.1"}:
                return True
        except ValueError:
            continue
    return False


def strategy(path, tree, peers):
    allowed = set()
    # 入口只给生产配置正在用的那一个策略，换下的旧文件还带着就报错。
    if (str(path) in ("user_data/strategies/AllDown.py", "user_data/strategies/BouncePair.py")
            and path.stem == load(Path(CONFIG).read_bytes())["strategy"]):
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name == path.stem:
                for fn in cls.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name == "bot_start":
                        # 只认现有许可方法的完整源码，不带装饰器，不允许扩展。
                        if not fn.decorator_list and hashlib.sha256(ast.get_source_segment(path.read_text(), fn).encode()).hexdigest() == "0a7feb4ed9439926dc14e79d40f55e674e1dc153c88043999af61a9d7e9287ec":
                            allowed.update(ast.walk(fn))
                        break
                break
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            names = [a.name for a in node.names]
            if isinstance(node, ast.ImportFrom):
                names.append(node.module or "")
            if getattr(node, "level", 0) or any(set(n.split(".")) & peers for n in names):
                yield node.lineno, "策略依赖仓内模块。独立加载会失败。请把决策放回同一个文件。"
        name = getattr(node, "attr", getattr(node, "id", ""))
        if node not in allowed and name.startswith(("_exchange", "_api", "fapi")):
            yield node.lineno, "策略使用未登记的私有接口。升级可能改变下单行为。请改用公开接口，换下的生产策略请删掉文件。"


def check(path, tracked, peers):
    if ((path.parent == Path(".") and path.name not in RULES)
            or path.name.lower() in {"claude.md", "claude.local.md", "agents.override.md", "agents.md"}
            and path.as_posix() != "AGENTS.md"):
        yield 1, "规则入口不唯一。派工可能读取冲突规则。请移除额外入口或将普通文件移入子目录。"
    if path.is_symlink():
        yield 1, "文件引用外部路径。无法核对入库正文。请提交普通文件。"
        return
    raw = path.read_bytes()
    text = raw.decode(errors="replace")
    for number, line in enumerate(text.splitlines(), 1):
        if sensitive(line, path.suffix == ".py"):
            yield number, ""
            return
    if path.suffix.lower() == ".md":
        for match in re.finditer(r'\]\(\s*(<[^>]+>|[^\s)]+)|^ {0,3}\[[^\]]+\]:\s*(\S+)', text, re.M):
            url = (match[1] or match[2]).strip("<>")
            if re.match(r"\w+:|//|#", url):
                continue
            target = unquote(re.split("[?#]", url)[0])
            dest = ((ROOT if target.startswith("/") else path.parent) / target.lstrip("/")).resolve()
            if dest not in tracked:
                yield text.count("\n", 0, match.start()) + 1, "文档链接失效。复核者找不到依据。请指向已入库文件或目录。"
    if path.suffix == ".py":
        tree = ast.parse(raw)
        if path.parts[0] == "ops" and hashlib.sha256(raw).hexdigest() != LEGACY.get(str(path)):
            if not re.match(r"原生缺口：\S", ast.get_docstring(tree) or ""):
                yield 1, "缺原生缺口说明。重复实现会增加维护成本。请在模块文档开头说明原生缺口。"
        if path.parts[:2] == ("user_data", "strategies"):
            yield from strategy(path, tree, peers)


def git(*args):
    return subprocess.check_output(["git", *args]).decode()


def unique(pairs):
    found = {}
    for key, value in pairs:
        if key in found:
            raise SystemExit(f"台账或生产配置有重复键 {key}。后一条会盖掉前一条。请只留一条，台账的新记录另起键名。")
        found[key] = value
    return found


def load(raw):
    return json.loads(raw, parse_float=Decimal, object_pairs_hook=unique)


def records(old, new):
    # ops/board.py 把每条独验拆成三项，份额和编号只能另放独验登记，同样只增。
    for name in ("独验", "真钱", "已揭区间", "独验登记"):
        # 按原文和条数比，true 改成 1、重复行删成一行都算改。
        was, now = (Counter(json.dumps(row, ensure_ascii=False, sort_keys=True, default=repr)
                            for row in (part.items() if isinstance(part, dict) else part))
                    for part in (old.get(name, []), new.get(name, [])))
        for row in was - now:
            yield f"{name}的旧记录被改、删或去重：{row[:60]}。判卷和真钱依据会对不上。请恢复原文，更正或重测另加一条。"
    book, total = new.get("独验登记", {}), 0
    # 旧独验和旧登记不回头改，只查新增的题号。
    fresh = (new["独验"].keys() - old["独验"].keys()) | (book.keys() - old.get("独验登记", {}).keys())
    for key in sorted(book.keys() | fresh):
        share, issue = (book.get(key, {}).get(field) for field in ("误判份额", "登记Issue"))
        if type(share) is Decimal and share > 0 and type(issue) is int and issue > 0:
            total += share
        elif key in fresh:
            yield f"独验 {key} 缺误判份额或登记 Issue 编号。合计误判算不清。请在独验登记的同一题号下写误判份额（0.0005 即 0.05%）和登记Issue（整数）。"
    if fresh and total > Decimal("0.0025"):
        yield f"误判份额合计 {total} 超过 0.0025。靠运气过关的候选会拿到真钱。请缩小这次新加的份额。"


def tags(tree):
    # 只看写进 enter_tag 列的值，读取和清空不管。拼出来的标签对不上台账，给空值报错。
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            for target in getattr(node, "targets", None) or [node.target]:
                index = getattr(target, "slice", None)
                column = index.elts[-1] if isinstance(index, ast.Tuple) and index.elts else index
                names, cells = [column], [node.value]
                if isinstance(column, (ast.List, ast.Tuple)):
                    names, cells = column.elts, getattr(node.value, "elts", cells * len(column.elts))
                for name, cell in zip(names, cells):
                    if getattr(name, "value", None) == "enter_tag" and getattr(cell, "value", True):
                        yield node.lineno, cell.value if isinstance(node, ast.Assign) and isinstance(cell, ast.Constant) else None


def pull(paths, base):
    changed = git("diff", "--no-renames", "--name-only", "-z", base).split("\0")
    # 防止整份检查或必需的测试文件被删除后，剩下的测试仍报绿。
    required = {".github/check_repo.py", ".github/budget.py", ".github/workflows/ci.yml", "tests/test_native.py"}
    for missing in required - {str(p) for p in paths}:
        yield missing, 1, "必需检查缺失，无法核实交易行为。请恢复文件。"
    mixed = [p for p in changed if COMMON.match(p)]
    if mixed and any(map(CODE.match, changed)):
        yield mixed[0], 1, "通用检查、不利价复算或全停，与策略或研究代码同在一个 PR。检查可能为这个策略放宽。请拆成两个 PR。"
    # 旧台账不查重复键，否则 main 上万一有，修它的 PR 也过不了。
    old = json.loads(git("show", f"{base}:{LEDGER}"), parse_float=Decimal)
    new = load(Path(LEDGER).read_bytes())
    for message in records(old, new):
        yield LEDGER, 1, message
    config = load(Path(CONFIG).read_bytes())
    if not (config.get("margin_mode") == "isolated" and config.get("position_adjustment_enable") is False
            and config.get("order_types", {}).get("stoploss_on_exchange") is True):
        yield CONFIG, 1, "生产配置必须逐仓、交易所止损、不加仓，开关只写 true 或 false。否则一个仓位会拖垮账户，断网时会裸奔。请恢复这三项。"
    for path in paths:
        if path.parts[:2] == ("user_data", "strategies") and path.suffix == ".py":
            found = list(tags(ast.parse(path.read_bytes())))
            if not found and path.as_posix() in changed:
                found = [(1, None)]
            for line, tag in found:
                if not all(new["策略索引"].get(tag, {}).get(field) for field in ("加仓线", "撤下线")):
                    yield path, line, f"入场标签 {tag or '缺失或不是字面量'}，查不到加仓线和撤下线。亏到哪里停没有依据。请写字面量 enter_tag，并在策略索引的同名条目登记两条线。"


if __name__ == "__main__":
    paths = [Path(p) for p in subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0") if p]
    tracked = {q for p in paths for q in (p.resolve(), *p.resolve().parents) if q == ROOT or ROOT in q.parents}
    peers = {"ops", "strategies"} | {p.stem for p in paths if p.parts[:2] == ("user_data", "strategies")}
    errors = 0
    for path in paths:
        for line, message in check(path, tracked, peers):
            print(f"{path}:{line}", message)
            errors += 1
    # 没给 BASE 就用检出时取回的 origin/main。缺历史直接报错，不跳过。
    base = git("merge-base", os.environ.get("BASE") or "origin/main", "HEAD").strip()
    for path, line, message in pull(paths, base):
        print(f"{path}:{line}", message)
        errors += 1
    raise SystemExit(bool(errors))
