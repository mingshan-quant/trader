"""原生缺口：GitHub 无法判断本仓规则冲突、原生缺口说明和策略的入场许可边界。"""
import ast
import hashlib
import ipaddress
import re
import subprocess
from pathlib import Path
from urllib.parse import unquote

ROOT = Path.cwd()
RULES = {"AGENTS.md", "README.md", ".gitignore"}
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
    if str(path) == "user_data/strategies/AllDown.py":
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef) and cls.name == "AllDown":
                for fn in cls.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name == "bot_start":
                        # 只登记现有许可方法的完整源码，不允许复制或扩展。
                        if hashlib.sha256(ast.get_source_segment(path.read_text(), fn).encode()).hexdigest() == "0a7feb4ed9439926dc14e79d40f55e674e1dc153c88043999af61a9d7e9287ec":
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
            yield node.lineno, "策略使用未登记的私有接口。升级可能改变下单行为。请改用公开接口。"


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


if __name__ == "__main__":
    paths = [Path(p) for p in subprocess.check_output(["git", "ls-files", "-z"]).decode().split("\0") if p]
    tracked = {q for p in paths for q in (p.resolve(), *p.resolve().parents) if q == ROOT or ROOT in q.parents}
    peers = {"ops", "strategies"} | {p.stem for p in paths if p.parts[:2] == ("user_data", "strategies")}
    errors = 0
    for path in paths:
        for line, message in check(path, tracked, peers):
            print(f"{path}:{line}", message)
            errors += 1
    raise SystemExit(bool(errors))
