"""只接收本机定稿与丞相的事件类型。大将军按日整理历史，保留事件标记。"""
import collections, fcntl, hashlib, json, os, tempfile, time
from pathlib import Path

STATE = Path.home() / "Library/Application Support/mingshan-quant"
TITLES = {"halt":"账户全停", "continuity":"净值记录连续性未确认", "hold":"净值采样暂停",
          "unresolved":"全停撤平未确认", "first_fill":"首笔成交待核验"}

def replace_file(path, text):
    path = Path(path)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        tmp.write(text)
        tmp.flush()
        os.fsync(tmp.fileno())
    os.replace(tmp.name, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)

def add(category, text, event_id, *, root=None, wake=None):
    root = Path(root or Path.cwd())
    dest = root / "明山看板.md"
    marker = f"<!-- {hashlib.sha256(str(event_id).encode()).hexdigest()} -->"
    with (root / ".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = dest.read_text() if dest.exists() else "# 明山看板\n\n"
        if marker in old: return False
        stamp = time.strftime("%F %T %Z")
        if wake: wake.touch()
        if category != "进度" and text not in old.partition("\n")[0]:
            header, _, body = old.partition("\n")
            old = f"{header} ｜ {text}\n{body}"
        replace_file(dest, f"{old.rstrip()}\n\n- {stamp}　**{category}**　{text} {marker}\n")
        return True

def ingest(folder, *, root, wake):
    for file in folder.glob("*.json"):
        try:
            item = json.loads(file.read_text())
            if file.stem != item["id"]:
                raise ValueError
            title = TITLES[item["kind"]]
            text = time.strftime("%m-%d %H:%M ", time.localtime(item["ts"])) + title
            add("异常", text, "risk-" + file.stem, root=root, wake=wake)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            add("异常", "全停提醒待核", "invalid-" + file.stem, root=root, wake=wake)

def daily(root):
    path, book = root/"明山看板.md", root/"ops/research/登记.json"
    if not path.exists() or not book.exists(): return
    lines, data = path.read_text().splitlines(True), json.loads(book.read_text())
    if len(lines) < 5 or not lines[4].startswith("今日独验"): return
    day = time.strftime("%F", time.gmtime(time.time() + 32400))
    rows = [(k, p) for d,k,p in data["独验"].values() if d == day and type(p) is bool]
    n, wins = collections.Counter(k for k,p in rows), collections.Counter(k for k,p in rows if p)
    counts = " ".join(f"{k}{n[k]}/{wins[k]}" for k in n)
    total = "/".join(str(len(data[k])) for k in ("开发", "独验", "真钱"))
    lines[4] = f"今日独验 {day} 共{len(rows)}，过第二项{sum(wins.values())}。分组检/过 {counts or '无'}。反证 {'、'.join(i+v for i,v in data.get('反证', {}).items()) or '无'}。累计下限 开发登记/独验/真钱 {total}，另存历史比较 {sum(data.get('历史比较', {}).values())} 列，另记搜索 {sum(data.get('搜索', {}).values())} 次、迁移 {sum(data.get('迁移比较', {}).values())} 组、归属核对 {sum(data.get('归属核对', {}).values())} 组。\n"
    if (text := "".join(lines)) != path.read_text(): replace_file(path, text)
