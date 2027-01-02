"""独审的克隆和会话在两个目录。"""
from ops import backup
import os


def test_review_in_progress(tmp_path, monkeypatch):
    head = "a"*40
    clone = tmp_path/"复审"/f"7-{head}"
    clone.mkdir(parents=True)
    log = tmp_path/"甲"
    log.mkdir()
    (log/"prompt.txt").write_text(f"军师，这个会话只做：审 PR #7，头提交 {head}。")
    times = [clone.stat().st_mtime + 7400]
    monkeypatch.setattr(backup.time, "time", lambda: times[0])
    assert backup.undone(tmp_path) == ["派出去没交的活 120 分钟没动"]
    (log/"session.jsonl").touch()
    os.utime(log/"session.jsonl", (times[0], times[0]))
    assert backup.undone(tmp_path) == []
    times[0] += 7300
    (tmp_path/"审查.csv").write_text(f"军师,7,{head},success,过\n")
    assert backup.undone(tmp_path) == []


def test_collect_metrics_and_keep_a_week(tmp_path, monkeypatch):
    import json
    now = 2_000_000_000
    monkeypatch.setattr(backup.time, "time", lambda: now)
    src = tmp_path/"src"
    cash = tmp_path/"策略库/真钱"
    events, risk = tmp_path/"events", cash/"risk"
    for path in (events, src/"risk", risk): path.mkdir(parents=True)
    metrics = "host-metrics.json"
    (src/"risk"/metrics).write_text(json.dumps(dict(ts=now, disk_free=1024, memory_available=512)))
    wake = tmp_path/"wake"
    backup.collect(src/"risk", cash, wake)
    assert (risk/metrics).read_bytes() == (src/"risk"/metrics).read_bytes() and not wake.exists()
    for days in (6, 8):
        when = now - days * 86400
        name = f"replay-{days}"
        for folder in (src, events, src/"risk", risk):
            p = folder/(name+".json")
            p.write_text(json.dumps(dict(id=name, kind="replay", ts=when)) if folder in (src, events) else "[]")
            os.utime(p, (when, when))
    prune = list(backup.cleanup(src, events, risk))
    assert len(prune) == 2 and all("replay-8.json" in line for line in prune)
    assert b"-get -p risk/host-metrics.json risk/" in backup.WANT


def test_local_bundle_has_wal_nav_and_locks(tmp_path):
    import sqlite3, tarfile
    from contextlib import closing
    from ops.deploy.vault import bundle
    risk, state = tmp_path/"risk", tmp_path/"runtime/state"
    risk.mkdir()
    state.mkdir(parents=True)
    for name in (".tip", ".line", "journal.ndjson", "continuity", "trades.json", ".writer"):
        (risk/name).write_text(name)
    os.link(risk/".tip", risk/"halt")
    work = tmp_path/"copy"
    work.mkdir()
    with closing(sqlite3.connect(state/"tradesv3.sqlite")) as db:
        db.execute("pragma journal_mode=wal")
        db.executescript("create table trades(id integer); insert into trades values (42)")
        with tarfile.open(bundle(tmp_path, work)) as f:
            assert set(f.getnames()) == {"runtime/state/tradesv3.sqlite", "risk/journal.ndjson", "risk/.tip",
                                         "risk/.line", "risk/halt", "risk/continuity"}
            assert f.extractfile("risk/halt").read() == f.extractfile("risk/.tip").read() == b".tip"
            (work/"restored").write_bytes(f.extractfile("runtime/state/tradesv3.sqlite").read())
    with closing(sqlite3.connect(work/"restored")) as db:
        assert db.execute("select * from trades").fetchall() == [(42,)]


def test_backup_uses_archive_remote(tmp_path):
    from pathlib import Path
    unit = (Path(__file__).resolve().parents[1]/"ops/deploy/mingshan-vault.service").read_text()
    env = dict(line.removeprefix("Environment=").split("=", 1)
               for line in unit.replace("@HOME@", str(tmp_path)).splitlines() if line.startswith("Environment="))
    assert env.get("RCLONE_CONFIG") == str(tmp_path/".config/chengxiang-rclone/rclone.conf")
