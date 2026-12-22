import fcntl, json, sys, time
from ops.dispatch.__main__ import tick, reason
import pytest

@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr("ops.dispatch.__main__.sync",lambda root,env: None)

def test_quota_message():
    msg = "You've hit your usage limit. Please try again at 10:00."
    assert reason(json.dumps({"type":"turn.failed","error":{"message":msg}}),"",1)==msg
    assert reason("usage limit","",1)=="Codex 退出码 1"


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
    tick(state)
    assert (state/"count").read_text()=="1"
    (state/"wake").touch()
    for _ in range(5): tick(state)
    assert (state/"count").read_text() == "5" and json.loads(cursor.read_text())["checkpoint"] == "ok"
    board=(state/"明山看板.md").read_text()
    assert "后台待重试" not in board.splitlines()[0]
    assert "额度已尽" not in board and "本人验证" in board and board.count("甲")==1 and "甲2/1" in board and "x退役" in board and "乙" not in board and "另记搜索 7 次、迁移 6 组、归属核对 2 组" in board


def test_failure_recovery(tmp_path, monkeypatch):
    state = tmp_path
    (state/"host.json").write_text(json.dumps({"root": str(state)}))
    entry, cursor = state/"codex", state/"next.json"
    # 0.179.0 exec --json，缺少输出格式文件时只有 stderr。
    actual = 'Failed to read output schema file nonexistent-schema.json: No such file or directory (os error 2)'
    entry.write_text("#!/bin/sh\necho '"+actual+"' >&2\nexit 1\n")
    entry.chmod(0o700)
    monkeypatch.setenv("PATH", str(state))
    clock = 2000000000
    monkeypatch.setattr(time, "time", lambda: clock)
    cursor.write_text('{"next":1,"research":["a"]}')
    for delay in (120, 240, 480, 960, 1920, 3600, 3600):
        tick(state)
        failed = cursor.read_text()
        row = json.loads(failed)
        assert row["research"] == ["a"] and row["next"] == clock+delay
        assert actual in (state/"online"/row["attempt"]/"failure.txt").read_text()
        clock += delay-1
        tick(state)
        assert cursor.read_text()==failed
        clock += 1
    (state/"wake").touch()
    entry.write_text("#!/bin/sh\nexit 0\n")
    tick(state)
    assert json.loads(cursor.read_text())["attempt"] != row["attempt"]
    cursor.write_text(json.dumps(dict(stop="20%全停", next=0, seen=(state/"wake").stat().st_mtime_ns)))
    tick(state)
    assert "attempt" not in json.loads(cursor.read_text())

def test_stuck_group(tmp_path, monkeypatch):
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    entry = tmp_path/"codex"
    entry.write_text("#!/bin/sh\n/bin/sleep 60 &\nwait\n")
    entry.chmod(0o700)
    monkeypatch.setenv("PATH",str(tmp_path))
    tick(tmp_path,timeout=0.4)
    with (tmp_path/"writer.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
    assert "超时" in next((tmp_path/"online").glob("*/failure.txt")).read_text()

def test_busy(tmp_path):
    with (tmp_path/"writer.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX|fcntl.LOCK_NB)
        tick(tmp_path)
    assert not (tmp_path/"next.json").exists()

def test_active_and_absolute_deadline(tmp_path, monkeypatch):
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    entry = tmp_path/"codex"
    entry.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B active.py "$@"\n')
    entry.chmod(0o700)
    (tmp_path/"active.py").write_text("""
import sys, time, json
from pathlib import Path
sys.stdin.read()
for i in range(8):
    print(json.dumps({"type":"item.completed"}), flush=True)
    time.sleep(.12)
Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps(dict(
    checkpoint="progress",next=1,stop="",research=[])))
""")
    monkeypatch.setenv("PATH", str(tmp_path))
    tick(tmp_path, timeout=.7)
    cursor = tmp_path/"next.json"
    assert json.loads(cursor.read_text())["checkpoint"]=="progress"
    tick(tmp_path, timeout=.7, ceiling=.85)
    assert json.loads(cursor.read_text())["retry"]==120

def test_quota_assist_and_resume(tmp_path, monkeypatch):
    state = tmp_path
    (state/"host.json").write_text(json.dumps({"root": str(state)}))
    entry, cursor = state/"codex", state/"next.json"
    claude = state/"claude"
    entry.write_text("#!/bin/sh\necho 'Usage limit reached.' >&2\nexit 1\n")
    entry.chmod(0o700)
    claude.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B advisor.py "$@"\n')
    claude.chmod(0o700)
    (state/"advisor.py").write_text("""
import json,sys,os,fcntl
from pathlib import Path
with open("writer.lock","ab") as lock:
    try: fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
    except BlockingIOError:pass
    else:raise AssertionError
assert sys.argv[sys.argv.index("--tools")+1]=="Read"
msg=sys.stdin.read()
if "已有一条反证" in msg:
    print(json.dumps({"is_error": True,"result":"You've hit your limit · resets later"}))
    sys.exit(1)
print(json.dumps({"result":"已有一条反证"}))
""")
    monkeypatch.setenv("PATH",str(state))
    tick(state)
    row=json.loads(cursor.read_text())
    assert (state/"online"/row["review"]/"junshi.txt").read_text().endswith("已有一条反证")
    (state/"wake").touch()
    tick(state)
    row2=json.loads(cursor.read_text())
    assert row2["retry"]==240 and row2["review"]==row["review"]
    assert "军师额度用尽" in (state/"online"/row2["attempt"]/"failure.txt").read_text()
    (state/"wake").touch()
    entry.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B back.py "$@"\n')
    (state/"back.py").write_text("""
import json,sys
from pathlib import Path
assert json.loads(Path("next.json").read_text())["review"] in sys.stdin.read()
Path(sys.argv[sys.argv.index("-o")+1]).write_text(json.dumps(dict(
    checkpoint="resumed",next=1,stop="",research=[])))
""")
    tick(state)
    assert json.loads(cursor.read_text())["checkpoint"]=="resumed"
