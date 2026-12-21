import hashlib, json, subprocess
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from ops.board import add
from ops.backup import backup


def test_concurrent(tmp_path):
    board = tmp_path/"明山看板.md"
    board.write_text("已有记录\n")
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(lambda i:add("进度",f"事件{i%6}",i%6,root=tmp_path),range(36))) == 6
    assert board.read_text().startswith("已有记录") and not board.stat().st_mode & 0o077


def test_partial_sync_and_replay(tmp_path,monkeypatch):
    (tmp_path/"host.json").write_text(json.dumps({"root":str(tmp_path)}))
    event = dict(kind="halt",id="a"*32,ts=100)
    wake, board = tmp_path/"wake", tmp_path/"明山看板.md"
    peer = tmp_path/"halt-backup-v5"
    def partial(cmd,cwd,**kwargs):
        (Path(cwd)/(event["id"]+".json")).write_text(json.dumps(event))
        (Path(cwd)/"halt").write_text("locked")
        raise subprocess.TimeoutExpired(cmd,15)
    monkeypatch.setattr(subprocess,"run",partial)
    backup(tmp_path)
    before = wake.stat().st_mtime_ns
    backup(tmp_path)
    assert board.read_text().count("<!--") == 2 and wake.stat().st_mtime_ns == before
    assert "账户全停" in board.read_text().splitlines()[0] and (peer/"halt").exists()
    def copy(cmd,cwd,**kwargs):
        assert b"get risk/.tip" in kwargs["input"]
        data = {"state":dict(sequence=seq,nav=dict(peak="1",shares="5",locked=True,at=seq,ledger=[]))}
        data["digest"] = hashlib.sha256(json.dumps(data,sort_keys=True,separators=(",",":")).encode()).hexdigest()
        (Path(cwd)/"journal.ndjson").write_text(json.dumps(data)+"\n")
        (Path(cwd)/".tip").write_text("bad" if seq == 3 else data["digest"])
    monkeypatch.setattr(subprocess,"run",copy)
    for seq, expected in ((2,2),(1,2),(3,2),(4,4)):
        backup(tmp_path)
        stored = json.loads((peer/"journal.ndjson").read_text())
        assert stored["state"]["sequence"] == expected and (peer/".tip").read_text() == stored["digest"]
    assert len(list((peer/"events").glob("*.json"))) == 1
