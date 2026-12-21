import json, subprocess, sys, time
from ops.dispatch.__main__ import tick


def test_inherited_writer_retries_and_explicit_wake(tmp_path, monkeypatch):
    state, entry = tmp_path, tmp_path/"codex"
    (state/"host.json").write_text(json.dumps({"root": str(state)}))
    cursor, wake = state/"next.json", state/"wake"
    entry.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B fake.py "$@"\n')
    entry.chmod(0o700)
    (state/"fake.py").write_text("""
import json, os, sys
from pathlib import Path
def inherited(fd):
    try: return os.path.samestat(os.stat("writer.lock"),os.fstat(fd))
    except OSError: return False
assert any(inherited(fd) for fd in range(3,1024))
p=Path("count")
n=int(p.read_text())+1 if p.exists() else 1
p.write_text(str(n))
if n == 1:
    print("usage limit")
    sys.exit(1)
if n == 2: Path("wake").touch()
Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps({"checkpoint":"ok","next":0}))
""")
    monkeypatch.setenv("PATH", str(state))
    tick(state)
    assert not cursor.exists()
    wake.touch()
    tick(state)
    assert "attempt" in json.loads(cursor.read_text())
    tick(state)
    tick(state)
    tick(state)
    assert (state/"count").read_text() == "3" and json.loads(cursor.read_text())["checkpoint"] == "ok"
    assert "额度已尽" not in (state/"明山看板.md").read_text()


def test_due_and_busy(tmp_path, monkeypatch):
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    cursor = tmp_path/"next.json"
    cursor.write_text('{"next":1}')
    reset = int(time.time())+200
    raw = json.dumps({"type":"turn.failed","error":{"code":"usage_limit_reached","resets_at":reset}})
    called = []
    def fail(*args,**kwargs):
        called.append(1)
        if len(called) == 1:
            tick(tmp_path)
        return subprocess.CompletedProcess([],1,raw)
    monkeypatch.setattr(subprocess,"run",fail)
    tick(tmp_path)
    tick(tmp_path)
    assert len(called) == 1 and json.loads(cursor.read_text())["next"] == reset
    monkeypatch.setattr(time,"time",lambda: reset+1)
    tick(tmp_path)
    assert len(called) == 2
