"""两方 CLI 共用的本地指令预检。摘要只证明文件内容，实际加载、记忆和复述另验。"""
import hashlib
import os
from pathlib import Path
import re
import stat


_SECTIONS = ("硬约束", "异常处置与恢复")
_FILES = ("Dajiangjun.md", "AGENTS.md")
_OTHER = ("CLAUDE.md", "CLAUDE.local.md", "AGENTS.override.md")
_OVERRIDES = {name.casefold() for name in (*_OTHER, "AGENTS.md")}


def _present(path):
    try:
        path.lstat()  # 包括失效链接。覆盖文件只探测存在性。
    except FileNotFoundError:
        return False
    return True


def _failed(exc):
    raise exc


def _check_rules(directory):
    # 空目录不构成项目指令。只探测规则文件是否存在，不跟随链接。
    if directory.is_symlink():
        raise ValueError("无法核准额外规则目录")
    for current, dirs, files in os.walk(directory, onerror=_failed, followlinks=False):
        if (any(name.casefold().endswith(".md") for name in files)
                or any((Path(current) / name).is_symlink() for name in dirs)):
            raise ValueError("存在额外规则文件或无法核准的规则目录")


def _check_locations(root):
    for parent in root.parents:
        for name in (*_OTHER, "AGENTS.md", ".claude/CLAUDE.md", ".claude/CLAUDE.local.md",
                     ".codex/AGENTS.md", ".codex/AGENTS.override.md"):
            if _present(parent / name):
                raise ValueError("上级目录存在其他指令来源")
        if _present(parent / ".claude/rules"):
            _check_rules(parent / ".claude/rules")

    for directory, dirs, files in os.walk(root, onerror=_failed, followlinks=False):
        if ".git" in dirs:
            dirs.remove(".git")
        for name in (*dirs, *files):
            path = Path(directory) / name
            if path == root / "AGENTS.md":
                continue
            if name.casefold() in _OVERRIDES:
                raise ValueError("项目中存在其他指令文件")
            if name.casefold() == ".claude" and path.is_symlink():
                raise ValueError("无法核准项目的指令目录")
            if name.casefold() == "rules" and path.parent.name.casefold() == ".claude":
                _check_rules(path)


def _sections(data):
    """按顶层章节边界截取原文。围栏、注释和缩进代码中的标题不作为章节。"""
    # 仅以 Markdown 换行符切分，正文内的 Unicode 分隔符不能伪造章节。
    lines = re.findall(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+$", data.decode("utf-8"))
    headings = []
    fence = closing = None
    for index, raw in enumerate(lines):
        line = raw.rstrip("\r\n")
        if fence:
            if fence.fullmatch(line):
                fence = None
            continue
        if closing:
            if closing in line.lower():
                closing = None
            continue
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
        if marker:
            code = marker[1]
            fence = re.compile(r" {0,3}" + code[0] + "{" + str(len(code)) + r",}[ \t]*")
            continue
        if "<!--" in line and "-->" not in line.split("<!--", 1)[1]:
            closing = "-->"
            continue
        html = re.match(r"^ {0,3}<(pre|script|style|textarea)(?:\s|>)", line.lower())
        if html:
            tag = "</" + html[1] + ">"
            closing = None if tag in line.lower() else tag
            continue
        heading = re.fullmatch(r" {0,3}(#{1,6})(?:[ \t]+(.*))?", line)
        if heading:
            title = re.sub(r"[ \t]+#+$", "", (heading[2] or "").rstrip(" \t"))
            headings.append((index, len(heading[1]), title))
        elif index and re.fullmatch(r" {0,3}(?:=+|-+)[ \t]*", line):
            title = lines[index-1].strip()
            if title in _SECTIONS:
                headings.append((index-1, 1 if "=" in line else 2, title))

    result = {}
    for title in _SECTIONS:
        matches = [(i, level) for i, level, name in headings if name == title]
        if len(matches) != 1 or matches[0][1] != 2:
            raise ValueError("共用章节缺失、重复或级别不符")
        start = matches[0][0]
        end = next((i for i, level, _ in headings if i > start and level <= 2), len(lines))
        result[title] = "".join(lines[start:end])
    return result


def _read(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise ValueError("项目指令不是常规文件")
        return f.read()


def verify_instructions(root) -> dict[str, str]:
    """返回两份原始文件的 SHA-256 摘要。内容或位置无法核准时抛出 ValueError。"""
    from ops.dispatch import _ORDER

    try:
        project = Path(root).resolve(strict=True)
        _check_locations(project)
        files = {name: _read(project / name) for name in _FILES}
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}
        if hashes["Dajiangjun.md"] != _ORDER:
            raise ValueError("施工令与登记原文不符")
        if _sections(files["Dajiangjun.md"]) != _sections(files["AGENTS.md"]):
            raise ValueError("共用章节与原文不一致")
        return hashes
    except (OSError, UnicodeError, RuntimeError):
        raise ValueError("不能核准项目指令位置或内容") from None
