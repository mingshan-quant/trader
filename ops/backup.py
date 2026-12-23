"""原生缺口：launchd 不校验异机净值连续性，也不认交易编号。独立的 launchd 异机备份。收到过锁就保留，旧快照和半截传输不覆盖现有副本。丞相送来解锁事件，旧账旧锁才改名留底、重新收。"""
import json, os, subprocess, tempfile, time
from ops.risk.nav import F, snapshot
from pathlib import Path
from ops.board import STATE, add, ingest, replace_file

# 锁、提醒和净值账先收，成交、换版和对账记录排最后，断在后面不耽误前面。都带减号，缺哪份都不影响别的。后三样进 risk/，免得当成提醒。
WANT = b"""-get risk/halt
-get risk/continuity
-get risk/events/*.json
-get risk/journal.ndjson
-get risk/.tip .tip
-get -p risk/trades.json risk/
-get -p risk/deploy.json risk/
-get -p risk/replay-*.json risk/
-get risk/journal.ndjson next
-get risk/.tip next.tip
"""


def unlocked(file):
    # 只认编号等于文件名的解锁事件。读不懂的不算，照常进看板待核。
    try: event = json.loads(file.read_text())
    except ValueError: return False
    return isinstance(event, dict) and (event.get("kind"), event.get("id")) == ("unlock", file.stem)


def forward(old, new):
    a, b = old["nav"], new["nav"]
    if (new["sequence"] <= old["sequence"] or a["locked"] and not b["locked"]
            or F(b["peak"]) < F(a["peak"]) or b["at"] < a["at"]
            or a["ledger"] != b["ledger"][:len(a["ledger"])]):
        raise ValueError


def mirror(src, peer):
    dst = peer / "journal.ndjson"
    raw, new, tip, _ = snapshot(src / dst.name)
    expected = (src / ".tip").read_text()
    if expected != tip:
        # 两个文件分开传，可能正好跨一次更新。复读要成对，只认指纹追上同一份账或账追上下一份指纹。
        first, digest = new, tip
        raw, new, tip, prev = snapshot(src / "next")
        if tip != (src / "next.tip").read_text():
            raise ValueError
        if tip == expected and prev == digest and new["sequence"] == first["sequence"] + 1:
            forward(first, new)
        elif tip != digest or prev != expected:
            raise ValueError
    if dst.exists():
        text, old, _, _ = snapshot(dst)
        if raw == text:
            if not (peer / ".tip").exists() or (peer / ".tip").read_text() != tip:
                replace_file(peer / ".tip", tip)
            return
        forward(old, new)
    replace_file(dst, raw)
    replace_file(peer / ".tip", tip)


def collect(src, cash, wake):
    # 成交原样存进 策略库/真钱/，换版和对账记录存它下面的 risk/，缺了不算错。返回成交是不是 15 分钟没更新。
    trades = cash / "trades.json"
    for file in src.glob("*.json"):
        dest = trades if file.name == trades.name else cash / "risk" / file.name
        try:
            text, old = file.read_text(), json.loads(dest.read_text()) if dest.exists() else None
            new = json.loads(text)  # 半截的读不成，旧的留着
            if dest == trades:
                known, now = ({t["trade_id"]: t.get("is_open") for t in rows or ()} for rows in (old, new))
                # 已平的少了，或变回没平，就是丞相换了库或回滚，不拿它盖掉真钱记录。大将军核过，把旧的改名，下一分钟重收。没成交就撤的单，原生会删，不算少。
                if any(not known[i] and now.get(i, True) for i in known):
                    continue
                if now.keys() - known.keys():
                    wake.touch()  # 先叫醒再存，中间断了，下一分钟再叫
            if new != old:
                dest.parent.mkdir(parents=True, exist_ok=True)
                replace_file(dest, text)
            os.utime(dest, (file.stat().st_mtime,) * 2)  # 记丞相导出的时刻，导出停了也看得出
        except (OSError, KeyError, TypeError, ValueError):
            continue
    return not trades.exists() or time.time() - trades.stat().st_mtime > 900


def backup(state=STATE):
    root = Path(json.loads((state / "host.json").read_text())["root"])
    peer, wake = state / "halt-backup-v5", state / "wake"
    events = peer / "events"
    events.mkdir(mode=0o700, parents=True, exist_ok=True)
    ingest(state / "offline-events", root=root, wake=wake)
    try:
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            src = Path(tmp)
            (src / "risk").mkdir()
            try:
                subprocess.run(["/usr/bin/sftp", "-q", "-b", "-", "-F", str(state/"private/ssh/config"),
                    "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes",
                    "-oForwardAgent=no", "chengxiang"], cwd=tmp, timeout=15, capture_output=True, input=WANT)
            except subprocess.TimeoutExpired:
                pass  # 退出码和超时都不作数，收没收全看内容：净值账对指纹，成交要读得成
            for file in src.glob("*.json"):
                if not (events / file.name).exists() and file.read_bytes().rstrip().endswith(b"}"):
                    if unlocked(file):
                        for name in ("journal.ndjson", ".tip", "halt", "continuity"):
                            if (peer / name).exists():
                                (peer / name).rename(peer / f"{name}.{file.stem}")
                    replace_file(events / file.name, file.read_text())
            # 先归档解锁前的旧副本，再保留这次收到的锁。断联期间可能已经再次触线。
            for flag in ("halt", "continuity"):
                if (src / flag).exists() and not (peer / flag).exists():
                    replace_file(peer / flag, (src / flag).read_text())
            ingest(events, root=root, wake=wake)
            try:
                mirror(src, peer)
            finally:  # 净值账没收成，成交也照收。净值和锁都落了盘才碰成交
                late = collect(src / "risk", root / "策略库/真钱", wake)
        if late:
            add("异常", "真钱成交 15 分钟没更新", time.strftime("trades-%F"), root=root, wake=wake)
    except (OSError, KeyError, TypeError, ValueError, ArithmeticError):
        add("异常", "全停异机快照未确认", time.strftime("mirror-%F"), root=root, wake=wake)


if __name__ == "__main__":
    backup()
