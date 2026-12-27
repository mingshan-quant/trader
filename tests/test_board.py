import hashlib, json, os, pytest, shutil, subprocess, time, ops.backup
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from ops.board import add, today

def test_concurrent(tmp_path):
    board = tmp_path/"明山看板.md"
    board.write_text("已有记录\n")
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(lambda i:add("进度",f"事件{i%6}",i%6,root=tmp_path),range(36))) == 6
    assert board.read_text().startswith("已有记录") and not board.stat().st_mode & 0o077

def test_passed_today(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 1798038000)  # 日本时间 12 月 24 日零点
    day = "2026-12-24"
    trials = {"大单-01": ["2026-12-23", "持仓", True]}
    book = {"真钱": {}, "独验": trials}
    assert "新料累计考了 1 类，今天过了 0 类。" in today(tmp_path, book, tmp_path)
    # 大单今天没过。D 和盘口是同一类，明细仍按题数。未判和非新料不进过检类数。
    trials.update({"大单-02": [day, "持仓", False], "D-01": [day, "深度", True], "盘口-02": [day, "深度", True],
                   "新闻-01": [day, "新闻", 1], "WM01": [day, "换手", True]})
    assert "新料累计考了 2 类，今天过了 1 类。今天独验（考/过）持仓1/0 深度2/2 换手1/1。" in today(tmp_path, book, tmp_path)

def sftp(cmd, cwd, input, timeout, **_):
    # 假丞相就是 far/。照批处理逐行拷，空文件当没有，不带减号的缺了就报错。拷到半截的（末尾是 …）当场断线，后面的都收不到。
    far = Path(cwd).parent/"far"
    for verb, source, *to in (line.replace("-p ","").split() for line in input.decode().splitlines()):
        # next 是第二次读同一份账时的内容。两读之间丞相可能刚好写了一次。
        source = "risk/" + to[0] if to in (["next"], ["next.tip"]) else source
        for file in [f for f in (far.glob(source) if verb == "-get" else [far/source]) if f.stat().st_size]:
            shutil.copy2(file, Path(cwd,*to))
            if file.read_bytes().endswith("…".encode()): raise subprocess.TimeoutExpired(cmd, timeout)

def ledger(seq, prev=None, **nav):
    # 丞相第 seq 份净值账和指纹，峰值 2，已经全停，出入金记过一笔。
    data = {"prev":prev, "state":dict(sequence=seq,nav=dict(peak="2",shares="5",locked=True,at=seq,ledger=[1])|nav)}
    data["digest"] = hashlib.sha256(json.dumps(data,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    return {"journal.ndjson":json.dumps(data)+"\n", ".tip":data["digest"]}

def deals(*ids, closed={}, unfilled=()):
    # 原生成交记录只留用到的几格，负数是还开着的，closed 是哪几笔带平仓时刻。
    return {"trades.json":json.dumps([dict(trade_id=abs(i),is_open=i<0,close_timestamp=closed.get(i), **({"orders": []} if i in unfilled else {})) for i in ids])}

@pytest.mark.parametrize("event_error", ["", "write", "text"])
def test_slow_link_still_lands(tmp_path, monkeypatch, event_error):
    # 取全一遍要 30 秒：净值账、锁和排在最后的对账记录都收成。时限不够就断在半截，后面的都收不到。
    def slow(cmd, timeout, input, **rest):
        lines = input.splitlines(True)
        sftp(cmd, timeout=timeout, input=b"".join(lines if timeout >= 30 else lines[:len(lines) * timeout // 30]), **rest)
        if timeout < 30: raise subprocess.TimeoutExpired(cmd, timeout)
    far = tmp_path/"far/risk"
    (far/"events").mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    for name, text in (HALT | ledger(2) | deals(1) | {"replay-1.json": "[]"}).items(): (far/name).write_text(text)
    monkeypatch.setattr(subprocess, "run", slow)
    if event_error == "text": (far/"events/a.json").write_bytes(b"{\xff}")
    if event_error == "write":
        write = ops.backup.replace_file
        def save(path, text):
            if path.parent.name == "events": raise PermissionError
            write(path, text)
        monkeypatch.setattr(ops.backup, "replace_file", save)
    ops.backup.backup(tmp_path)
    assert json.loads((tmp_path/"halt-backup-v5/journal.ndjson").read_text())["state"]["sequence"] == 2 and (tmp_path/"halt-backup-v5/halt").exists()
    assert (tmp_path/"策略库/真钱/trades.json").exists() and (tmp_path/"策略库/真钱/risk/replay-1.json").exists()
    assert ("全停提醒待核" if event_error == "text" else "账户全停") in (tmp_path/"明山看板.md").read_text()

HALT = {"events/a.json":'{"id":"a","kind":"halt","ts":100}', "halt":"locked"}

def test_backup_board_lock(tmp_path):
    import fcntl, signal, sys
    far = tmp_path/"far/risk"
    (far/"events").mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps({"root":str(tmp_path)}))
    for name, text in (HALT | ledger(2)).items(): (far/name).write_text(text)
    with (tmp_path/".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        code = """import sys, ops.backup as b
from signal import alarm
sys.path.insert(0, "tests")
from test_board import sftp
b.subprocess.run = sftp
b.signal.alarm = lambda n: alarm(1 if n == 65 else n)
b.main(b.Path(sys.argv[1]))"""
        run = subprocess.run([sys.executable, "-B", "-c", code, tmp_path], timeout=6)
        assert run.returncode == -signal.SIGALRM
        assert (tmp_path/"halt-backup-v5/journal.ndjson").read_text() == ledger(2)["journal.ndjson"]

NEW = {f"events/{kind}-1.json":json.dumps(dict(id=kind+"-1",kind=kind,ts=100)) for kind in ("deploy","replay","size","stuck")} | {
    "events/x.json":'{"id":"y","kind":"size","ts":100}', "events/z.json":"{坏}"}

# 一趟三格：丞相上换了哪几份，这边该有哪几份，叫没叫醒大将军。第四格是导出过了几秒，不写就是刚导出。每条最后是看板该报的。
@pytest.mark.parametrize("passes,said", [
    # 净值账传到一半断线：锁和提醒照收，成交没到不另报。一样的再来一趟，不再叫。
    ([(HALT|{"journal.ndjson":"{…"}|deals(1), HALT, True), ({}, HALT, False)], ["账户全停"]),
    # 断线间明山解过锁、随后又全停。旧账留底，本次重新收到的锁不能被旧解锁事件带走。
    ([(HALT|ledger(2)|deals(1), HALT|ledger(2)|deals(1), True),
      ((event := {"events/u.json":'{"id":"u","kind":"unlock","ts":99}'})|ledger(3),
       HALT|ledger(3)|event|deals(1)|{k+".u":v for k,v in ledger(2).items()}|{"halt.u":"locked"}, True)],
     ["账户全停","全停或断档已解除"]),
    # 净值账序号倒退、指纹对不上、锁没了、峰值低了、时间倒退、出入金少了，都不收，成交照收。
    ([(ledger(2)|deals(1), ledger(2)|deals(1), True), (ledger(1,at=9)|deals(1,2), ledger(2)|deals(1,2), True),
      *((bad, ledger(2)|deals(1,2), False) for bad in (ledger(3)|{".tip":"bad"}, ledger(3,locked=False), ledger(3,peak="1"), ledger(3,at=1), ledger(3,ledger=[]))),
      (ledger(4), ledger(4)|deals(1,2), False)], ["全停异机快照未确认"]),
    # 第一次读到账 2，随后读到 3 的指纹，第二次读到的 3 必须与 2 相接。否则保留 1。
    ([(ledger(1)|deals(1), ledger(1)|deals(1), True),
      (ledger(2)|{".tip": (third := ledger(3, prev=ledger(2)[".tip"]))[".tip"], "next": third["journal.ndjson"], "next.tip": third[".tip"]},
       third|deals(1), False)], []),
    ([(ledger(1)|deals(1), ledger(1)|deals(1), True),
      (ledger(2)|{".tip": ledger(3)[".tip"], "next": ledger(3)["journal.ndjson"], "next.tip": ledger(3)[".tip"]},
       ledger(1)|deals(1), False)], []),
    # 丞相先写账后写指纹。读到新账和上份指纹时，复读同一份新账必须等到指纹相符。
    ([(ledger(2)|deals(1), ledger(2)|deals(1), True),
      (third|{".tip": ledger(2)[".tip"], "next": third["journal.ndjson"], "next.tip": third[".tip"]},
       third|deals(1), False)], []),
    ([(ledger(2)|deals(1), ledger(2)|deals(1), True),
      (third|{".tip": ledger(2)[".tip"], "next": third["journal.ndjson"], "next.tip": ledger(2)[".tip"]},
       ledger(2)|deals(1), False)], []),
    # 成交多一个编号才叫。换次序、还没写平仓时刻的、没成交就撤的单，照存不叫。半截、缺了、已平的少了或变回没平，留着旧的，净值和锁照收。
    ([(HALT|ledger(2)|deals(1,-2), HALT|ledger(2)|deals(1,-2), True), (deals(2,1), HALT|ledger(2)|deals(2,1), False),
      (ledger(3)|{"trades.json":"[…"}, HALT|ledger(3)|deals(2,1), False), (ledger(4)|{"trades.json":""}, HALT|ledger(4)|deals(2,1), False),
      (ledger(5)|deals(1), HALT|ledger(5)|deals(2,1), False), (deals(1,-2), HALT|ledger(5)|deals(2,1), False),
      (deals(1,2,-3,unfilled=(-3,)), HALT|ledger(5)|deals(1,2,-3,unfilled=(-3,)), True), (deals(1,2), HALT|ledger(5)|deals(1,2), False)], ["账户全停"]),
    # 平仓也叫一次：量成本要等上一笔入账才开下一笔。同一笔不重复叫，老成交头一次带上时刻也叫。
    ([(ledger(2)|deals(1,-2,closed={1:5}), ledger(2)|deals(1,-2,closed={1:5}), True),
      (deals(1,2,closed={1:5,2:9}), ledger(2)|deals(1,2,closed={1:5,2:9}), True), (deals(2,1,closed={1:5,2:9}), ledger(2)|deals(2,1,closed={1:5,2:9}), False)], []),
    # 换版和对账记录另放一处，不当提醒，缺一份不耽误另一份，半截的不收。成交没取到或导出停了，由 watch 报，这里不报。
    ([(ledger(2)|{"replay-1.json":"[]"}, ledger(2)|{"risk/replay-1.json":"[]"}, False),
      ({"deploy.json":"{}"}, ledger(2)|{"risk/replay-1.json":"[]","risk/deploy.json":"{}"}, False),
      ({"deploy.json":"{…"}, ledger(2)|{"risk/replay-1.json":"[]","risk/deploy.json":"{}"}, False)], []),
    ([(ledger(2)|deals(1), ledger(2)|deals(1), True), (deals(1), ledger(2)|deals(1), False, 800), (deals(1), ledger(2)|deals(1), False, 1000)], []),
    # 新的几种提醒说得出是什么。编号和文件名不同的、读不懂的，报待核，净值账和成交照收。
    ([(NEW|ledger(2)|deals(1), NEW|ledger(2)|deals(1), True)],
     ["丞相换版未成","实盘和回测不符","实开数量和应开不符","开仓许可停发满 10 分钟",*["全停提醒待核"]*2]),
], ids=["cut","relock","ledger","cross","broken-link","tip-late","still-late","trades","closed","records","stale","titles"])
def test_partial_sync_and_replay(tmp_path,monkeypatch,passes,said):
    far, peer, cash, wake, board = (tmp_path/name for name in ("far/risk","halt-backup-v5","策略库/真钱","wake","明山看板.md"))
    (far/"events").mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps({"root":str(tmp_path)}))
    monkeypatch.setattr(subprocess,"run",sftp)
    for sent, has, woken, *age in passes:
        for name, text in sent.items():
            (far/name).write_text(text)
            os.utime(far/name,(time.time()-sum(age),)*2)
        wake.unlink(missing_ok=True)
        ops.backup.backup(tmp_path)
        assert ({f.relative_to(top).as_posix():f.read_text() for top in (peer,cash) for f in top.rglob("*") if f.is_file()}, wake.exists()) == (has, woken)
    assert (text := board.read_text() if board.exists() else "").count("<!--") == len(said) and all(s in text.partition("\n")[0] for s in said)



@pytest.mark.parametrize("lock", ["halt", "continuity", None])
def test_same_book_while_locked_counts_as_seen(tmp_path, lock):
    # 锁着时守护不写新账。又收到同一份，刷新时刻，看护才分得清「没变」和「没收到」。没锁时不刷新，停了要看得出。
    src, peer = tmp_path/"src", tmp_path/"peer"
    for top in (src, peer):
        top.mkdir()
        for name, text in ledger(2).items(): (top/name).write_text(text)
    os.utime(peer/"journal.ndjson", (1, 1))
    if lock: (peer/lock).write_text("锁")
    ops.backup.mirror(src, peer)
    assert ((peer/"journal.ndjson").stat().st_mtime > 1) == bool(lock)