import json, subprocess, sys, time
from ops.dispatch.__main__ import tick

def test_inherited_writer_and_research(tmp_path, monkeypatch):
    state, entry, cursor = tmp_path, tmp_path/"codex", tmp_path/"next.json"
    (state/"host.json").write_text(json.dumps({"root": str(state)}))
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
prompt=sys.stdin.read()
if n == 1:
    print("usage limit")
    sys.exit(1)
if n == 3: Path("wake").touch()
assert ("待核空头" if n <= 3 else "主动出题") in prompt and "按 AGENTS.md 施工" in prompt
out=dict(checkpoint="ok",next=2**40 if n in (2,3,5) else 0,stop="本人验证",research=["待核空头"] if n==2 else [])
Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps(out))
""")
    monkeypatch.setenv("PATH", str(state))
    cursor.write_text(json.dumps(dict(next=2**40,stop="额度用尽",research=["待核空头"])))
    (state/"ops/research").mkdir(parents=True)
    (state/"明山看板.md").write_text("# 明山看板\n\n\n\n今日独验 待核\n")
    day = time.strftime("%F", time.gmtime(time.time()+32400))
    (state/"ops/research/登记.json").write_text(json.dumps(dict(开发={},搜索={"a":2,"b":5},反证={"x":"退役"},独验={"x":[day,"甲",True],"z":[day,"甲",False],"y":["2000-01-01","乙",False]},真钱={},迁移比较={"x":4,"z":2},归属核对={"x":2})))
    tick(state)
    assert "attempt" in json.loads(cursor.read_text())
    for _ in range(5): tick(state)
    assert (state/"count").read_text() == "5" and json.loads(cursor.read_text())["checkpoint"] == "ok"
    board=(state/"明山看板.md").read_text()
    assert "额度已尽" not in board and "本人验证" in board and board.count("甲")==1 and "甲2/1" in board and "x退役" in board and "乙" not in board and "另记搜索 7 次、迁移 6 组、归属核对 2 组" in board

def test_due_and_busy(tmp_path, monkeypatch):
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    cursor = tmp_path/"next.json"
    cursor.write_text('{"next":0,"research":["a"]}')
    reset = int(time.time())+200
    raw = json.dumps({"type":"turn.failed","error":{"code":"usage_limit_reached","resets_at":reset}})
    called = []
    def fail(*args,**kwargs):
        called.append(1)
        if len(called) == 1: tick(tmp_path)
        return subprocess.CompletedProcess([],1,raw)
    monkeypatch.setattr(subprocess,"run",fail)
    tick(tmp_path)
    tick(tmp_path)
    assert len(called) == 1 and json.loads(cursor.read_text())["next"] == reset
    (tmp_path/"wake").touch()
    tick(tmp_path)
    monkeypatch.setattr(time,"time",lambda: reset+1)
    tick(tmp_path)
    cursor.write_text(json.dumps(dict(stop="20%全停", next=0, seen=(tmp_path/"wake").stat().st_mtime_ns)))
    tick(tmp_path)
    assert len(called) == 3
