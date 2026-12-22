"""原生缺口：Freqtrade 不合并异机事件和研究台账。只接收本机定稿与丞相的事件类型。大将军按日整理历史，保留事件标记。"""
import collections, fcntl, hashlib, json, os, time
from pathlib import Path
from ops.risk.nav import replace_file

STATE = Path.home() / "Library/Application Support/mingshan-quant"
TITLES = {"halt":"账户全停", "continuity":"净值记录连续性未确认",
          "unresolved":"持仓或委托待核", "first_fill":"首笔成交待核验"}

def add(category, text, event_id, *, root=None, wake=None):
    root = Path(root or Path.cwd())
    dest = root / "明山看板.md"
    marker = f"<!-- {hashlib.sha256(str(event_id).encode()).hexdigest()} -->"
    with (root / ".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = dest.read_text() if dest.exists() else "# 明山看板\n\n"
        if marker in old or any(marker in f.read_text() for f in (root/"明山看板归档").glob("*.md")): return False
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
            if item["kind"] == "hold": continue
            title = TITLES[item["kind"]]
            text = time.strftime("%m-%d %H:%M ", time.localtime(item["ts"])) + title
            add("异常", text, "risk-" + file.stem, root=root, wake=wake)
        except (KeyError, ValueError, TypeError, OverflowError, OSError):
            add("异常", "全停提醒待核", "invalid-" + file.stem, root=root, wake=wake)

def liquidation_summary(root, state=STATE):
    cache = state / "liquidations-cursor.json"
    try: old = json.loads(cache.read_text())
    except (OSError, ValueError): old = {}
    new = {}
    def clock(t):
        return time.strftime("%m-%d %H:%M:%S", time.gmtime(t))
    def report(source):
        count, last, gaps, days = 0, None, [], set()
        folder = root.parent / "明山数据" / source
        for path in sorted(folder.glob("*.jsonl")):
            key = source + "/" + path.name
            with path.open("rb") as stream:
                st = os.fstat(stream.fileno())
                row = old.get(key)
                if not row or row[0] != st.st_ino or st.st_size < row[1] or (
                        st.st_size == row[1] and st.st_mtime_ns != row[2]):
                    row = [st.st_ino, 0, st.st_mtime_ns, 0, None, None, []]
                inode, pos, _, n, first, end, missing = row
                missing = list(missing)
                stream.seek(pos)
                for line in stream:
                    if not line.endswith(b"\n"): break
                    pos += len(line)
                    t, m = json.loads(line)
                    if not isinstance(m, dict): continue
                    if m.get("ret_msg") == "pong" or m.get("stream") == "btcusdt@markPrice":
                        if end is not None and t-end > 60: missing.append([end,t])
                        if first is None: first = t
                        end = t
                    elif m.get("stream") == "!forceOrder@arr": n += 1
                    elif m.get("topic", "").startswith("allLiquidation."): n += len(m["data"])
            new[key] = [inode, pos, st.st_mtime_ns, n, first, end, missing]
            count += n
            if n or first is not None: days.add(path.name[:10])
            if first is not None:
                if last is not None and first-last > 60: gaps.append([last,first])
                gaps.extend(missing)
                last = end if last is None else max(last,end)
        labels = [clock(a)+"–"+clock(b) for a,b in gaps]
        if last and time.time()-last > 60: labels.append(clock(last)+"至今")
        status = ("、".join(labels) or "无") if last else "心跳待核"
        return f"{source} {len(days)} 天 {count} 条，缺口{status}"
    text = " ｜ ".join(map(report, ("binance","bybit")))
    if new != old: replace_file(cache, json.dumps(new))
    return "爆仓数据 ~/Documents/ChatGPT/明山数据/（UTC） " + text + "\n"

def daily(root, state=STATE):
    path, book = root/"明山看板.md", root/"ops/research/登记.json"
    if not path.exists() or not book.exists(): return
    data = json.loads(book.read_text())
    day = time.strftime("%F", time.gmtime(time.time() + 32400))
    rows = [(k, p) for d,k,p in data["独验"].values() if d == day and type(p) is bool]
    n, wins = collections.Counter(k for k,p in rows), collections.Counter(k for k,p in rows if p)
    counts = " ".join(f"{k}{n[k]}/{wins[k]}" for k in n)
    total = "/".join(str(len(data[k])) for k in ("开发", "独验", "真钱"))
    summary = f"今日独验 {day} 共{len(rows)}，过独立检验{sum(wins.values())}。分组检/过 {counts or '无'}。反证 {'、'.join(i+v for i,v in data.get('反证', {}).items()) or '无'}。累计下限 开发登记/独验/真钱 {total}，另存历史比较 {sum(data.get('历史比较', {}).values())} 列，另记搜索 {sum(data.get('搜索', {}).values())} 次、迁移 {sum(data.get('迁移比较', {}).values())} 组、归属核对 {sum(data.get('归属核对', {}).values())} 组。\n"
    liquidations = liquidation_summary(root, state)
    with (root / ".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        old = path.read_text()
        lines = old.splitlines(True)
        labels = ("今日独验 ", "爆仓数据 ")
        if "## 今天\n" in lines:
            i = lines.index("## 今天\n")
            lines[:i] = [v for v in lines[:i] if not v.startswith(labels)]
            i = lines.index("## 今天\n") + 1
        else:
            i = next((n for n,v in enumerate(lines) if v.startswith(labels)), None)
            if i is None: return
        while i < len(lines) and lines[i].startswith(labels): lines.pop(i)
        lines[i:i] = [summary, liquidations]
        if (text := "".join(lines)) != old: replace_file(path, text)
