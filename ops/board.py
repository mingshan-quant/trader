"""本机看板。报告由写入方构造，禁止转发 CLI、远端及模型的原始输出。"""
import fcntl
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HEADER = "# 明山看板\n\n时间为本机时间，最新记录在前。同项以最新记录为准。\n\n"
_PRIVATE = re.compile(
    r"\d{1,3}(?:\.\d{1,3}){3}|(?:[0-9a-f]{1,4}:){3}|https?://|\S+@\S+|"
    r"(?:password|token|api[_ -]?key|secret|密码|密钥|凭据)\s*[:=：]|"
    r"BEGIN .*KEY|bearer\s+", re.I)
SENSITIVE = re.compile(_PRIVATE.pattern + r"|[A-Za-z0-9_+/-]{28,}", re.I)
_DIGEST = re.compile(
    r"(?<![A-Za-z0-9_+./@-])(?:提交号?|校验和|校验值|摘要|哈希值?|commit|sha(?:-?(?:1|256))?)"
    r"\s*[:=：]?\s*\x60?(?:[a-f0-9]{64}|[a-f0-9]{40})(?![A-Za-z0-9_+/@=-])\x60?", re.I)
TITLES = {"halt":"账户全停", "continuity":"持久记录无法证明连续", "unresolved":"未结清",
          "first_fill":"首笔成交核验"}


def progress_summary(text, *, root=None):
    """只在结构化回执中折叠项目文件名和有标注的校验串，原文不入库。"""
    if (not isinstance(text, str) or not text.strip() or len(text)>260
            or any(c in text for c in "\r\n<>\0") or _PRIVATE.search(text)):
        raise ValueError("缺少脱敏进度")
    project = re.escape(str(root)) + "/|" if root else ""
    path = (r"(?<![A-Za-z0-9_+~./@-])(?:" + project + r"\./)?"
            r"(?:(?:ops|tests|user_data|\.github)/(?:[A-Za-z0-9_-]+/)*"
            r"[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)*\.(?:py|md|yml|yaml|toml|sql|txt|lock|json)"
            r"|AGENTS\.md|Dajiangjun\.md)(?![A-Za-z0-9_+./@-])")
    text = _DIGEST.sub("〔校验标识〕", re.sub(path, "〔项目文件〕", text))
    text = re.sub(r"(?<![A-Za-z0-9_+./@-])(?:[A-Za-z_][A-Za-z0-9_]*\.)*"
                  r"test_[a-z][a-z0-9_]*(?![A-Za-z0-9_+/@=-])",
                  "〔测试项〕", text)
    if SENSITIVE.search(text):
        raise ValueError("缺少脱敏进度")
    return text


def replace_file(dest, body):
    dest = Path(dest)
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".mingshan-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(body)
            output.flush()
            os.fsync(output.fileno())
        os.replace(tmp, dest)
        folder = os.open(dest.parent, os.O_RDONLY)
        try:
            os.fsync(folder)
        finally:
            os.close(folder)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _daily(old, entry, date, category, text):
    # 首屏与所有事件在一次原子替换中持久化。重放仍查整份文件中的原事件标识。
    heading = "## 按日归档\n\n"
    if heading not in old:
        return HEADER + entry + old.removeprefix(HEADER)
    front, history = old.split(heading, 1)
    if category != "进度" or text.startswith(TITLES["first_fill"] + "（"):
        # 提醒不能被进度淹没。下一次根据实际状态更新首屏时再决定是否仍未结。
        when = entry.split("　", 1)[0]
        body = [line for line in front.removeprefix(HEADER).splitlines() if line]
        title = body.pop(0) if body and body[0].startswith("# 明山看板") else "# 明山看板"
        update = f"{when}　**{category}**　{text.strip()}"
        # 置顶与普通进度分开。新事件不能替人确认全停、恢复连续性或核销未结项。
        label = "**待核** "
        pinned = [v for line in body if line.startswith(label)
                  for v in line[len(label):].split(" ｜ ")]
        body = [v for v in body if not v.startswith(label)]
        if category == "待明山" or text.startswith(tuple(TITLES.values())):
            pinned.insert(0, update)
        else:
            body.insert(0, update)
        lines = [title]
        if pinned:
            lines.append(label + " ｜ ".join(dict.fromkeys(pinned)))
        front = "\n".join((lines + body)[:5]) + "\n\n"
    sections = list(re.finditer(r"(?m)^<details>\n<summary>(\d{4}-\d{2}-\d{2}) · (\d+) 条</summary>\n\n", history))
    for m in sections:
        if m[1] == date:
            header = f"<details>\n<summary>{date} · {int(m[2])+1} 条</summary>\n\n"
            history = history[:m.start()] + header + entry + history[m.end():]
            break
    else:
        offset = next((m.start() for m in sections if m[1] < date), len(history))
        block = f"<details>\n<summary>{date} · 1 条</summary>\n\n" + entry + "</details>\n\n"
        history = history[:offset] + block + history[offset:]
    return front + heading + history


def add(category, text, event_id, *, root=None):
    if category not in {"进度", "待明山", "异常"}:
        raise ValueError("看板分类错误")
    if not text.strip() or not event_id or SENSITIVE.search(text) or any(
            c in text for c in "\r\n<>\0"):
        raise ValueError("拒绝未经脱敏或空白的条目")
    root = Path(root or Path.cwd())
    dest = root / "明山看板.md"
    stamp = hashlib.sha256(str(event_id).encode()).hexdigest()
    marker = f"<!-- {stamp} -->"
    with (root / ".board.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = dest.read_text() if dest.exists() else ""
        if marker in old:
            return False
        now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
        entry = f"- {now}　**{category}**　{text.strip()} {marker}\n\n"
        replace_file(dest, _daily(old, entry, now[:10], category, text))
    return True


def ingest(folder, *, root=None):
    """只读取来自受控同步目录的结构化事件。不删除源记录，单项失败不阻塞其他事件。"""
    count = 0
    for file in sorted(Path(folder).glob("*.json")):
        try:
            if file.is_symlink() or file.stat().st_size > 4096:
                raise ValueError
            d = json.loads(file.read_text())
            if set(d) != {"id","ts","kind","symbol","side","quantity","reason"}:
                raise ValueError
            if d["id"] != file.stem or not re.fullmatch("[a-f0-9]{32}", file.stem):
                raise ValueError
            if not re.fullmatch(r"[A-Z0-9/:_-]{0,26}", d["symbol"]) or d["side"] not in (
                    "long", "short", "") or not re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?)?", d["quantity"]):
                raise ValueError
            if type(d["ts"]) is not int or not re.fullmatch(r"[\u4e00-\u9fff ，、。；：%0-9A-Za-z]{1,120}",d["reason"]):
                raise ValueError
            dt = datetime.fromtimestamp(d["ts"], timezone.utc).isoformat(timespec="seconds")
            title = TITLES[d["kind"]]
            detail = " ".join(str(d[k]) for k in ("symbol","side","quantity","reason") if d[k])
            count += add("进度" if d["kind"]=="first_fill" else "异常",
                         f"{title}（{dt}）{detail}", "risk-"+file.stem, root=root)
        except (KeyError, OSError, TypeError, OverflowError, ValueError):
            add("异常","有未通过格式检查的风控事件，原件留存，待核对。","invalid-"+file.stem,root=root)
    return count
