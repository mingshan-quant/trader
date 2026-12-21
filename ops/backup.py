"""独立的 launchd 异机备份。收到过锁就保留，旧快照和半截传输不覆盖现有副本。"""
import hashlib, json, subprocess, tempfile, time
from fractions import Fraction
from pathlib import Path
from ops.board import STATE, add, ingest, replace_file


def snapshot(path):
    raw = path.read_text()
    data = json.loads(raw)
    tip = data.pop("digest")
    body = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if not raw.endswith("\n") or hashlib.sha256(body.encode()).hexdigest() != tip:
        raise ValueError
    new = data["state"]
    nav = new["nav"]
    if (new["sequence"] < 1 or type(nav["locked"]) is not bool or Fraction(nav["shares"]) <= 0
            or Fraction(nav["peak"]) < 1):
        raise ValueError
    return raw, new, tip


def backup(state=STATE):
    root = Path(json.loads((state / "host.json").read_text())["root"])
    peer, wake = state / "halt-backup-v5", state / "wake"
    events = peer / "events"
    events.mkdir(mode=0o700, parents=True, exist_ok=True)
    ingest(state / "offline-events", root=root, wake=wake)
    try:
        with tempfile.TemporaryDirectory(dir=state) as tmp:
            src = Path(tmp)
            try:
                subprocess.run(["/usr/bin/sftp", "-q", "-b", "-", "-F", str(state/"private/ssh/config"),
                    "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes",
                    "-oForwardAgent=no", "chengxiang"], cwd=tmp, check=True, timeout=15, capture_output=True,
                    input=b"-get risk/halt\n-get risk/continuity\n-get risk/events/*.json\nget risk/journal.ndjson\nget risk/.tip .tip\n")
            finally:
                for flag in ("halt", "continuity"):
                    if (src / flag).exists() and not (peer / flag).exists():
                        replace_file(peer / flag, (src / flag).read_text())
                for file in src.glob("*.json"):
                    if not (events / file.name).exists() and file.read_bytes().rstrip().endswith(b"}"):
                        replace_file(events / file.name, file.read_text())
                ingest(events, root=root, wake=wake)
            dst = peer / "journal.ndjson"
            raw, new, tip = snapshot(src / dst.name)
            if (src / ".tip").read_text() != tip:
                raise ValueError
            if dst.exists():
                text, old, _ = snapshot(dst)
                if raw == text:
                    if not (peer / ".tip").exists() or (peer / ".tip").read_text() != tip:
                        replace_file(peer / ".tip", tip)
                    return
                a, b = old["nav"], new["nav"]
                if (new["sequence"] <= old["sequence"] or a["locked"] and not b["locked"]
                        or Fraction(b["peak"]) < Fraction(a["peak"]) or b["at"] < a["at"]
                        or a["ledger"] != b["ledger"][:len(a["ledger"])]):
                    raise ValueError
            replace_file(dst, raw)
            replace_file(peer / ".tip", tip)
    except (subprocess.SubprocessError, OSError, KeyError, TypeError, ValueError, ArithmeticError):
        add("异常", "全停异机快照未确认", time.strftime("mirror-%F"), root=root, wake=wake)


if __name__ == "__main__":
    backup()
