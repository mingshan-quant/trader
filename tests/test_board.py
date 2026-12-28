import hashlib, json, os, pytest, shutil, sqlite3, subprocess, sys, time, ops.backup, ops.risk.halt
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
    assert "今天通过独立检验的候选 0 个。" in today(tmp_path, book, tmp_path)
    # 同类不同候选各计一次，历史通过、未判和非布尔值不计入今天。
    trials.update({"大单-02": [day, "持仓", False], "D-01": [day, "深度", True], "盘口-02": [day, "深度", True],
                   "新闻-01": [day, "新闻", 1], "WM01": [day, "换手", True]})
    assert "今天通过独立检验的候选 3 个。" in today(tmp_path, book, tmp_path)

def sftp(cmd, cwd, input, timeout, **_):
    # 假丞相就是 far/。照批处理逐行拷，空文件当没有，不带减号的缺了就报错。拷到半截的（末尾是 …）当场断线，后面的都收不到。
    far = Path(cwd).parent/"far"
    if cmd[0] == "/usr/bin/ssh":
        assert cmd[-1] == "sh -s" and far.is_dir()
        with subprocess.Popen(["/bin/sh", "-s"], stdin=subprocess.PIPE, cwd=far) as run:
            run.communicate(input, timeout=timeout)
        assert run.returncode == 0
        return subprocess.CompletedProcess(cmd, 0)
    for verb, source, *to in (line.replace("-p ","").split() for line in input.decode().splitlines()):
        # next 是第二次读同一份账时的内容。两读之间丞相可能刚好写了一次。
        source = "risk/" + to[0] if to in (["next"], ["next.tip"]) else source
        for file in [f for f in (far.glob(source) if verb == "-get" else [far/source]) if f.stat().st_size]:
            shutil.copy2(file, Path(cwd,*to))
            if file.read_bytes().endswith("…".encode()): raise subprocess.TimeoutExpired(cmd, timeout)
    return subprocess.CompletedProcess(cmd, 0)

def ledger(seq, prev=None, ts=None, **nav):
    # 丞相第 seq 份净值账和指纹，峰值 2，已经全停，出入金记过一笔。
    data = {"prev":prev, "state":dict(sequence=seq,nav=dict(peak="2",shares="5",locked=True,at=seq,ledger=[1])|nav)}
    if ts is not None: data["ts"] = ts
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
    # 头一次有成交才叫，挂着没成交的先不叫，成了再叫。换次序、还没写平仓时刻的、没成交就撤的单，照存不叫。半截、缺了、已平的少了或变回没平，留着旧的，净值和锁照收。
    ([(HALT|ledger(2)|deals(1,-2), HALT|ledger(2)|deals(1,-2), True), (deals(2,1), HALT|ledger(2)|deals(2,1), False),
      (ledger(3)|{"trades.json":"[…"}, HALT|ledger(3)|deals(2,1), False), (ledger(4)|{"trades.json":""}, HALT|ledger(4)|deals(2,1), False),
      (ledger(5)|deals(1), HALT|ledger(5)|deals(2,1), False), (deals(1,-2), HALT|ledger(5)|deals(2,1), False),
      (deals(1,2,-3,unfilled=(-3,)), HALT|ledger(5)|deals(1,2,-3,unfilled=(-3,)), False), (deals(1,2,-3), HALT|ledger(5)|deals(1,2,-3), True),
      (deals(1,2,-3,-4,unfilled=(-4,)), HALT|ledger(5)|deals(1,2,-3,-4,unfilled=(-4,)), False), (deals(1,2,-3), HALT|ledger(5)|deals(1,2,-3), False)], ["账户全停"]),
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



def test_fill_receipts(tmp_path):
    # 同一编号先没回音，再晚到半笔，余量和重复回执不能再报开仓。没成交就撤的也不报平仓。
    src, cash, wake = tmp_path/"src", tmp_path/"cash", tmp_path/"wake"
    src.mkdir()
    def send(filled, closed=None):
        order = dict(order_id="8", ft_order_side="buy", filled=filled, order_timestamp=12, order_filled_timestamp=None)
        row = dict(trade_id=3, is_open=not closed, orders=[order], close_timestamp=closed)
        (src/"trades.json").write_text(json.dumps([row]) if filled is not None else "[")
        wake.unlink(missing_ok=True)
        ops.backup.collect(src, cash, wake)
        return wake.exists()
    assert not send(0, 15) and not send(0) and not send(None)
    assert send(.5) and not send(.5) and not send(1)
    assert send(1, 20) and not send(1, 20)
    assert not send(1) and json.loads((cash/"trades.json").read_text())[0]["close_timestamp"] == 20


@pytest.mark.parametrize("change", ["entry", "exit", "less", "side", "pair"])
def test_keep_each_fill(tmp_path, change):
    # 同一笔仓分批进出。只剩首次入场也仍有交易号，必须逐单比对。
    src, cash, wake = tmp_path/"src", tmp_path/"cash", tmp_path/"wake"
    src.mkdir()
    def order(uid, side, filled): return dict(order_id=uid, ft_order_side=side, filled=filled)
    a, b, c, stop = order("1", "buy", 1), order("2", "buy", .5), order("3", "sell", .2), order("4", "stoploss", 0)
    def send(*orders, pair="X", closed=False):
        row = dict(trade_id=7, is_open=not closed, pair=pair, orders=orders, close_timestamp=8 if closed else None)
        (src/"trades.json").write_text(json.dumps([row]))
        wake.unlink(missing_ok=True)
        ops.backup.collect(src, cash, wake)
        return (cash/"trades.json").read_bytes()
    before = send(a, b, c, stop)
    assert wake.exists()
    broken = {"entry":[a, c], "exit":[a, b], "less":[a, dict(b, filled=.1), c],
              "side":[a, b, dict(c, ft_order_side="buy")], "pair":[a, b, c]}[change]
    assert send(*broken, pair="Y" if change == "pair" else "X", closed=True) == before
    assert not wake.exists()
    # 正常撤换未成止损、补齐余量、换顺序都收，未多开仓不重复叫。
    assert send(c, a, dict(b, filled=1)) != before and not wake.exists()


@pytest.fixture
def mailbox(tmp_path, monkeypatch):
    far, peer = tmp_path/"far/risk", tmp_path/"halt-backup-v5"
    for folder in (far, peer): (folder/"events").mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps({"root":str(tmp_path)}))
    monkeypatch.setattr(subprocess, "run", sftp)
    def receive(packet):
        for f in far.rglob("*"):
            if f.is_file(): f.unlink()
        for name, text in packet.items(): (far/name).write_text(text)
        ops.backup.backup(tmp_path)
        return {f.relative_to(peer).as_posix():f.read_text() for f in peer.rglob("*") if f.is_file()}
    return peer, receive


def test_line_is_only_an_attachment(mailbox):
    peer, receive = mailbox
    book = ledger(2, locked=False)
    def line(at, **kw):
        return {".line": ledger(3, book[".tip"], ts=at, at=at, locked=False, **kw)["journal.ndjson"]}
    first, high = line(103), line(109, peak="3")
    assert receive(book | first) == book | first
    # 断档只剩判线记录，也能保住新高；它自己没有 .tip，序号没有变。
    for packet in (high, first, line(110), {".line":"{"}, {}, book):
        assert receive(packet) == book | high
    normal = ledger(3, book[".tip"], locked=False)
    assert receive(normal | first) == normal | high
    # 流水失联时 ms 停在原处，at 仍前进。没有可信主账时父指纹可以为空。
    latest = ledger(1, at=201, ms=1000, peak="4")["journal.ndjson"]
    before = ledger(1, at=200, ms=1000, peak="4")["journal.ndjson"]
    for raw in (latest, before):
        saved = receive({".line": raw})
        assert saved[".line"] == latest and high[".line"] in saved.values()
        assert all(saved[k] == v for k,v in normal.items())


def release(gap=False, reset=False):
    # 和 unlock.py 的事件次序一致。续账接旧摘要，重新起算的前指纹为空串。
    flag = "continuity" if gap else "halt"
    old = ledger(2, ledger(1)[".tip"], ts=100, at=100, locked=not gap)
    old[flag] = json.dumps(dict(id="old", kind=flag, ts=100))
    reason = ("断档" if gap else "全停") + "已解除，" + ("旧账接不上，重新起算。" if reset else "接着原账算。")
    event = {"events/u.json": json.dumps(dict(id="u", kind="unlock", ts=104, reason=reason))}
    new = ledger(3, "" if reset else old[".tip"], ts=103, at=103, locked=False, peak="1" if reset else "3/2")
    return old, event, new


@pytest.mark.parametrize("flag", ["halt", "continuity"])
@pytest.mark.parametrize("cut", [None, ".tip", "journal.ndjson"])
def test_link_lock_handoff(tmp_path, mailbox, monkeypatch, flag, cut):
    # 盘满时守护用指纹的硬链接作锁。假 SFTP 收件后没有 inode 关系，仍能跟原账核对。
    peer, receive = mailbox
    old = ledger(2, ledger(1)[".tip"], ts=100, at=100, locked=False)
    far = tmp_path/"far/risk"
    receive(old)
    os.link(far/".tip", far/flag)
    ops.backup.backup(tmp_path)
    old[flag] = old[".tip"]
    assert not (peer/flag).samefile(peer/".tip") and (peer/flag).read_text() == old[".tip"]
    _, event, _ = release(gap=flag == "continuity")
    new = ledger(3, old[".tip"], ts=103, at=103, locked=False, peak="2" if flag == "continuity" else "3/2")
    assert receive(new) == old  # 只见新账，没有本人解除回执
    if cut:
        write, hit = ops.backup.replace_file, []
        def interrupt(path, data):
            if path == peer/cut:
                hit.append(path)
                raise OSError
            write(path, data)
        with monkeypatch.context() as patch:
            patch.setattr(ops.backup, "replace_file", interrupt)
            partial = receive(new | event)
        assert hit == [peer/cut] and partial[flag] == old[flag]
    done = new | event | {k+".u":v for k,v in old.items()}
    assert receive(new | ({} if cut else event)) == done
    # 同一解除事件不能带走第二把锁。
    again = new | event | {flag:new[".tip"]}
    assert receive(again) == done | again
    assert receive(new | event) == done | again


@pytest.mark.parametrize("flag", ["halt", "continuity"])
def test_link_lock_received_before_new_book(mailbox, flag):
    peer, receive = mailbox
    old = ledger(2, ledger(1)[".tip"], ts=100, at=100, locked=False)
    old[flag] = old[".tip"]
    receive(old)
    _, event, _ = release(gap=flag == "continuity")
    new = ledger(3, old[".tip"], ts=103, at=103, locked=False)
    # SFTP 先读到旧锁，读账时刚好已解除。等下一趟确认旧锁撤下，才一起交接。
    assert receive(new | event | {flag:old[flag]}) == old | event
    assert receive(new | event) == new | event | {k+".u":v for k,v in old.items()}


@pytest.mark.parametrize("wrong", ["prev", "tip", "stale", "kind", "still", "fork", "no_book", "conflict"])
def test_link_lock_requires_matching_release(mailbox, wrong):
    peer, receive = mailbox
    old, event, new = release()
    old["halt"] = ledger(1)[".tip"] if wrong == "prev" else old[".tip"]
    receive(old)
    if wrong == "tip": (peer/".tip").write_text(ledger(1)[".tip"])
    if wrong == "stale": event = {"events/u.json":event["events/u.json"].replace("104", "100")}
    if wrong == "kind": _, event, _ = release(gap=True)
    if wrong == "still": new["halt"] = old["halt"]
    if wrong == "fork": new = ledger(3, ledger(1)[".tip"], ts=103, at=103, locked=False)
    if wrong == "no_book": (peer/"journal.ndjson").unlink()
    if wrong == "conflict": event["events/v.json"] = event["events/u.json"].replace('"u"', '"v"')
    before = {p.name:p.read_bytes() for p in peer.iterdir() if p.is_file()}
    receive(new | event)
    assert {p.name:p.read_bytes() for p in peer.iterdir() if p.is_file()} == before


@pytest.mark.parametrize("mode", ["continue", "restart", "gap", "relock"])
@pytest.mark.parametrize("cut", ["journal.ndjson.u", ".tip.u", "flag", "events/u.json", "journal.ndjson", ".tip"])
def test_archive_restart(mailbox, monkeypatch, mode, cut):
    peer, receive = mailbox
    old, event, new = release(mode == "gap", mode in ("restart", "gap"))
    assert receive(old) == old
    archive = {k+".u":v for k,v in old.items()}
    target = peer / (("continuity" if mode == "gap" else "halt") + ".u" if cut == "flag" else cut)
    write, hit = ops.backup.replace_file, []
    def interrupt(path, data):
        if path == target:
            hit.append(path)
            raise OSError
        write(path, data)
    with monkeypatch.context() as patch:
        patch.setattr(ops.backup, "replace_file", interrupt)
        saved = receive(new | event)
    assert all(v in (saved.get(k), saved.get(k+".u")) for k,v in old.items())
    if mode == "relock":
        new = ledger(4, new[".tip"], ts=109, at=109, peak="3/2") | {"halt":json.dumps(dict(id="H4", kind="halt", ts=109))}
    receive(new)  # 重启第一轮恰好少收解除事件
    for _ in range(2): assert receive(new | event) == archive | event | new
    assert hit == [target]


@pytest.mark.parametrize("moved", [1, 2, 3])
def test_old_archive_relock(mailbox, moved):
    peer, receive = mailbox
    old, event, new = release()
    receive(old)
    # 旧版只改了一部分名字，还没保存解除事件。再次全停先到。
    for name in list(old)[:moved]: (peer/name).rename(peer/(name+".u"))
    fourth = ledger(4, new[".tip"], ts=109, at=109, peak="3/2") | {"halt":json.dumps(dict(id="H4", kind="halt", ts=109))}
    receive(fourth)
    if moved == 3:  # 原锁也已改名，空位里已收到的新锁不能被晚来的上一轮无锁账带走。
        assert receive(new | event)["halt"] == fourth["halt"]
    for _ in range(2):
        assert receive(fourth | event) == fourth | event | {k+".u":v for k,v in old.items()}


@pytest.mark.parametrize("cut", ["journal.ndjson", ".tip"])
def test_relock_with_new_gap(mailbox, monkeypatch, cut):
    peer, receive = mailbox
    old, event, new = release()
    receive(old)
    both = ledger(4, new[".tip"], ts=109, at=109, peak="3/2") | {
        "halt":json.dumps(dict(id="H4", kind="halt", ts=109)),
        "continuity":json.dumps(dict(id="G4", kind="continuity", ts=110))}
    write = ops.backup.replace_file
    def interrupt(path, data):
        if path == peer/cut: raise OSError
        write(path, data)
    with monkeypatch.context() as patch:
        patch.setattr(ops.backup, "replace_file", interrupt)
        partial = receive(both | event)
    assert partial["halt"] == old["halt"] and partial["continuity"] == both["continuity"]
    assert receive(both | event) == both | event | {k+".u":v for k,v in old.items()}


def test_tip_two_interruptions(mailbox, monkeypatch):
    peer, receive = mailbox
    old, event, new = release()
    receive(old)
    wrong = ledger(3, ledger(1)[".tip"], ts=103, at=103, locked=False, peak="3/2")
    assert receive(wrong | event) == old | event
    write = ops.backup.replace_file
    for seq, stamp in ((3, 103), (4, 109)):
        def fail_tip(path, data):
            if path == peer/".tip" and (peer/"journal.ndjson").read_text() == new["journal.ndjson"]: raise OSError
            write(path, data)
        with monkeypatch.context() as patch:
            patch.setattr(ops.backup, "replace_file", fail_tip)
            saved = receive(new | event)
        assert saved["journal.ndjson"] == new["journal.ndjson"]
        assert saved[".tip"] == json.loads(new["journal.ndjson"])["prev"]
        new = ledger(seq+1, new[".tip"], ts=stamp+6, at=stamp+6, peak="3/2", locked=False)
    bad = ledger(5, old[".tip"], ts=115, at=115, peak="3/2", locked=False)
    assert receive(bad | event)["journal.ndjson"] == saved["journal.ndjson"]
    assert receive(new | event) == new | event | {k+".u":v for k,v in old.items()}
    assert receive(ledger(6, old[".tip"], ts=121, at=121, locked=False))[".tip"] == new[".tip"]


@pytest.mark.parametrize("moved", [False, True])
@pytest.mark.parametrize("cut", ["journal.ndjson", ".tip"])
def test_tip_gap_interrupted(mailbox, monkeypatch, moved, cut):
    # 第一轮在旧锁归档前停下。下一轮只收到第 4 代，第 3 代没有留在本机。
    peer, receive = mailbox
    old, event, third = release()
    receive(old)
    write = ops.backup.replace_file
    def stop_at(name, packet):
        hit = []
        def stop(path, data):
            if path == peer/name:
                hit.append(name)
                raise OSError
            write(path, data)
        with monkeypatch.context() as patch:
            patch.setattr(ops.backup, "replace_file", stop)
            partial = receive(packet)
        assert hit == [name]
        return partial
    if moved:
        for key in ("journal.ndjson", ".tip"): (peer/key).rename(peer/(key+".u"))
    else: stop_at("halt.u", third | event)
    fourth = ledger(4, third[".tip"], ts=109, at=109, peak="3/2", locked=False)
    partial = stop_at(cut, fourth | event)
    assert partial["halt"] == old["halt"]
    assert all(partial[key+".u"] == value for key, value in old.items())
    if cut == ".tip":
        assert partial["journal.ndjson"] == fourth["journal.ndjson"]
        assert fourth[".tip"] in (partial.get(".tip"), partial.get(".tip.next"))
    else:
        assert partial.get("journal.ndjson") in (None, old["journal.ndjson"])
    done = fourth | event | {k+".u":v for k,v in old.items()}
    assert receive(fourth | event) == done
    bad = ledger(5, old[".tip"], ts=115, at=115, peak="3/2", locked=False)
    assert receive(bad | event) == done


def test_tip_stage_not_a_new_book(mailbox, monkeypatch):
    # 第四代写账前中断。未落账的指纹不能给错接的第三代背书，第一份成功的下一拍清掉待写指纹。
    peer, receive = mailbox
    old = ledger(2, ts=100, at=100, locked=False)
    third = ledger(3, old[".tip"], ts=103, at=103, locked=False)
    fourth = ledger(4, third[".tip"], ts=109, at=109, locked=False)
    receive(old)
    write = ops.backup.replace_file
    def cut(file, text):
        if file == peer/"journal.ndjson": raise OSError
        write(file, text)
    with monkeypatch.context() as patch:
        patch.setattr(ops.backup, "replace_file", cut)
        partial = receive(fourth)
    assert partial == old | {".tip.next":fourth[".tip"]}
    assert receive(ledger(3, fourth[".tip"], ts=103, at=103, locked=False)) == partial
    assert receive(third) == third


def test_crossed_first_link(mailbox):
    # 两次读跨一笔。第二份接得上第一份，第一份也得接得上本机。
    peer, receive = mailbox
    old = ledger(2, ts=100)
    receive(old)
    for prev in (ledger(1)[".tip"], old[".tip"]):
        first = ledger(3, prev, ts=101)
        second = ledger(4, first[".tip"], ts=102)
        got = receive(first | {".tip":second[".tip"], "next":second["journal.ndjson"], "next.tip":second[".tip"]})
        assert got == (second if prev == old[".tip"] else old)


def test_stale_release_cannot_take_a_newer_lock(mailbox):
    peer, receive = mailbox
    old, event, new = release()
    receive(old)
    stale = {"events/u.json":event["events/u.json"].replace("104", "99")}
    assert receive(new | stale) == old | stale
    assert receive(new) == old | stale


def test_report_addendum(mailbox):
    peer, receive = mailbox
    path = "events/replay-2026-12-01.json"
    def packet(ts, rows):
        return ledger(2) | {path:json.dumps(dict(id=Path(path).stem, kind="replay", ts=ts, rows=rows))}
    first, more = packet(100, [1]), packet(101, [1, 2])
    assert receive(first) == first
    assert receive(more) == more
    assert receive(first) == more


def test_replay_after_cleanup(tmp_path, mailbox):
    peer, receive = mailbox
    name = "events/replay-2026-12-01.json"
    def packet(ts, *rows):
        return ledger(2) | {name:json.dumps(dict(id=Path(name).stem, kind="replay", ts=ts, rows=rows))}
    old, fresh, more = packet(100, "a"), packet(110, "b"), packet(120, "b", "c")
    receive(old)
    os.utime(peer/name, (1, 1))
    ops.backup.backup(tmp_path)
    assert not (tmp_path/"far/risk"/name).exists()
    wake = tmp_path/"wake"
    # 对账程序从空文件重新写起。新旧两次原文都能找回，追加的也报，重复包和过期包不报。
    for incoming, expected, called in ((fresh, fresh, True), (fresh, fresh, False), (old, fresh, False),
                                       (more, more, True), (more, more, False)):
        wake.unlink(missing_ok=True)
        saved = receive(incoming)
        assert saved[name] == expected[name] and old[name] in saved.values()
        assert wake.exists() == called
    os.utime(peer/name, (1, 1))
    ops.backup.backup(tmp_path)
    assert not (tmp_path/"far/risk"/name).exists()


@pytest.mark.parametrize("when", ["after_get", "after_hash"])
def test_renewed_report_is_kept(tmp_path, mailbox, monkeypatch, when):
    peer, receive = mailbox
    report = tmp_path/"far/risk/replay-2026-12-01.json"
    receive(ledger(2) | {report.name:"[]"})
    os.utime(report, (1, 1))
    def rewrite(cmd, **kw):
        result = sftp(cmd, **kw)
        if kw["input"] == ops.backup.WANT and when == "after_get": report.write_text('[{"diff":"新记录"}]')
        return result
    if when == "after_hash":
        check = tmp_path/"sha256sum"
        check.write_text(f"""#!/bin/sh
"{shutil.which('sha256sum')}" "$@"
if [ ! -e replaced ]; then
    echo '[{{"diff":"新记录"}}]' > tmp
    mv tmp risk/{report.name}
    touch replaced
fi
""")
        check.chmod(0o700)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setattr(subprocess, "run", rewrite)
    ops.backup.backup(tmp_path)
    assert report.read_text().strip() == '[{"diff":"新记录"}]'


def test_far_side_stays_small(tmp_path, monkeypatch):
    # 本机存妥一天的提醒、三天的对账，丞相那份删掉。刚收的、当天的、解锁的都留着。
    far, events, risk = tmp_path/"far/risk", tmp_path/"halt-backup-v5/events", tmp_path/"策略库/真钱/risk"
    for folder in (far/"events", events, risk): folder.mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps({"root": str(tmp_path)}))
    monkeypatch.setattr(subprocess, "run", sftp)
    def put(folder, name, days, text=None):
        (folder/name).write_text(text or json.dumps(dict(id=Path(name).stem, kind="unlock" if name == "u.json" else "size", ts=100)))
        os.utime(folder/name, (time.time() - 86400 * days,) * 2)
    for name, days in (("a.json", 2), ("b.json", .5), ("u.json", 9)):
        put(far/"events", name, 9)
        put(events, name, days)
    put(far/"events", "new.json", 9)
    for name, text in ledger(2).items(): (far/name).write_text(text)
    for day, here in (("20", "[]"), ("21", "[1]"), ("28", "[]")):
        put(far, f"replay-2026-12-{day}.json", 9 if day != "28" else 0, "[]")
        put(risk, f"replay-2026-12-{day}.json", 9 if day != "28" else 0, here)
    ops.backup.backup(tmp_path)
    assert sorted(f.name for f in far.rglob("*.json")) == ["b.json", "new.json", "replay-2026-12-28.json", "u.json"]
    assert (events/"new.json").exists() and (events/"a.json").exists() and (risk/"replay-2026-12-20.json").exists()


def test_cleanup_only_saved_copies(tmp_path, mailbox, monkeypatch):
    peer, receive = mailbox
    far = tmp_path/"far/risk"
    packet = ledger(2)
    def event(uid): return json.dumps(dict(id=uid, kind="size", ts=100))
    copies = {f"events/{n}.json":event(str(n)) for n in range(11)}
    copies["replay-2026-12-01.json"] = "[]"
    keep = {"events/bad.json":"{坏}", "events/z.json":event("q"), "events/same.json":event("same"),
            "events/u.json":json.dumps(dict(id="u", kind="unlock", ts=100)), "replay-2026-12-02.json":"["}
    receive(packet | copies | keep)
    for folder in (peer/"events", tmp_path/"策略库/真钱/risk"):
        for file in folder.glob("*.json"): os.utime(file, (1, 1))
    (peer/"events/same.json").write_text(event("same").replace("100", "99"))
    os.utime(peer/"events/same.json", (1, 1))
    def left(): return {f.relative_to(far).as_posix() for f in far.rglob("*.json")}
    # 取完但连接超时，不能据残包清理。
    def timeout(cmd, **kw):
        sftp(cmd, **kw)
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", timeout)
        receive(packet | copies | keep)
    assert left() == copies.keys() | keep.keys()
    os.utime(far/"replay-2026-12-01.json", (1, 1))  # -p 保留丞相导出时刻
    ops.backup.backup(tmp_path)
    assert keep.keys() <= left() and len(left()) == len(keep) + 2
    ops.backup.backup(tmp_path)
    assert left() == keep.keys()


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


def test_database(tmp_path, monkeypatch):
    # 真 Freqtrade 建的库，正有人在写。抄来的那份要能被 Freqtrade 原样认回老仓，守护才不会把它当库外的平掉。
    from datetime import UTC, datetime
    from unittest.mock import Mock
    from freqtrade.persistence import KeyValueStore, Order, Trade, init_db
    from ops.risk.halt import Guard
    root, state, live, real = tmp_path, tmp_path/"本机", tmp_path/"live.sqlite", subprocess.run
    cash, calls = root/"策略库/真钱", []
    vault = cash/"交易库"
    cash.mkdir(parents=True)
    def ssh(cmd, input, **rest):
        calls.append(cmd[-1])
        return real([sys.executable, "-B", "-"], input=input.replace(b"/freqtrade/user_data/tradesv3.sqlite", str(live).encode()), **rest)
    monkeypatch.setattr(subprocess, "run", ssh)
    def order(kind, number, **k):
        return Order(ft_order_side=kind, ft_pair="ETH/USDT:USDT", ft_amount=.3, ft_price=1600, ft_is_open=kind == "stoploss", order_id=number, status="open" if kind == "stoploss" else "closed",
                     order_type="market", side="sell" if kind == "stoploss" else "buy", filled=0 if kind == "stoploss" else .3, amount=.3, average=1600, price=1600, order_date=datetime.now(UTC), order_filled_date=None if kind == "stoploss" else datetime.now(UTC), **k)
    init_db(f"sqlite:///{live}")
    trade = Trade(pair="ETH/USDT:USDT", base_currency="ETH", stake_currency="USDT", exchange="binance", is_open=True, is_short=False, leverage=1, amount=.3, amount_requested=.3, stake_amount=480, open_rate=1600,
                  open_rate_requested=1600, open_date=datetime.now(UTC), fee_open=.0005, fee_close=.0005, enter_tag="ETHBreak", strategy="BouncePair", stop_loss=1520, orders=[order("buy", "1"), order("stoploss", "9")])
    Trade.session.add(trade)
    Trade.commit()
    trade.set_custom_data("wide", .1)
    KeyValueStore.store_value("trial.ETHBreak", 1782000000)
    was = trade.to_json()
    (cash/"trades.json").write_text(json.dumps([was]))
    writer = sqlite3.connect(live)
    try:
        writer.execute("begin immediate")
        writer.execute("update trades set amount=9")
        ops.backup.database(root, state)
    finally: writer.close()
    copy, = vault.glob("*")
    ops.backup.database(root, state)
    assert len(calls) == 1 and calls[0].startswith("sudo -n docker exec -i mingshan-freqtrade-1 ")
    # 又有新委托，不等一小时
    os.utime(copy, (time.time() - 60,) * 2)
    ops.backup.database(root, state)
    assert len(calls) == 2 and time.time() - copy.stat().st_mtime < 30
    # 恢复：副本拷到新机的位置，Freqtrade 认得出仓、止损单号、标签和自定义数据
    new = tmp_path/"新机.sqlite"
    shutil.copy(copy, new)
    init_db(f"sqlite:///{new}")
    back, = Trade.get_open_trades()
    assert back.to_json() == was and back.get_custom_data("wide") == .1 and KeyValueStore.get_int_value("trial.ETHBreak") == 1782000000
    # 同一个仓，空库第 60 秒被守护平掉，有副本就不动
    for rows, sent in (([], 1), ([back.to_json()], 0)):
        now, ex, ft = [1800000000], Mock(), Mock()
        monkeypatch.setattr(ops.risk.halt.time, "time", lambda: now[0])
        ex.fapiPublicGetTime.side_effect = lambda: {"serverTime": now[0] * 1000}
        held = [dict(symbol="ETHUSDT", positionAmt="0.3", isolated=True)]
        ex.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False, totalMarginBalance="1000", totalWalletBalance="1000", positions=held)
        ex.fapiPrivateV3GetPositionRisk.return_value = held
        ex.fapiPrivateGetIncome.return_value = ex.fapiPrivateGetOpenOrders.return_value = []
        ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="ETHUSDT", algoId=9, algoStatus="NEW", orderType="STOP_MARKET", workingType="MARK_PRICE", side="SELL", reduceOnly=True, quantity="0.3", triggerPrice="1520")]
        ft.show_config.return_value, ft.status.return_value = dict(state="running", dry_run=False, margin_mode="isolated"), rows
        ft.health.side_effect = lambda: dict(last_process_ts=now[0])
        with Guard(tmp_path/f"risk{sent}", ex, ft) as guard:
            guard.step(init=True)
            for _ in range(20):
                now[0] += 6
                guard.step()
        assert ex.fapiPrivatePostOrder.call_count == sent
    monkeypatch.undo()
    monkeypatch.setattr(subprocess, "run", ssh)
    # 丞相换成了空库、少了一笔、传坏了：都不收，旧的一字不动
    kept = copy.read_bytes()
    with monkeypatch.context() as patch:
        def interrupt(src, dest):
            assert dest == copy
            raise OSError
        patch.setattr(os, "replace", interrupt)
        os.utime(copy, (time.time() - 7200,) * 2)
        with pytest.raises(OSError): ops.backup.database(root, state)
        assert [f.read_bytes() for f in vault.glob("*")] == [kept]
    for bad in ("delete from orders where order_id='1'", "delete from trades", None):
        os.utime(copy, (time.time() - 7200,) * 2)
        if bad:
            with sqlite3.connect(live) as change: change.execute(bad)
            change.close()
        else: monkeypatch.setattr(ops.backup, "COPY", b"print('x' * 9999)")
        with pytest.raises((ValueError, sqlite3.Error)): ops.backup.database(root, state)
        assert [f.read_bytes() for f in vault.glob("*")] == [kept]
    # 只留最近 30 份
    monkeypatch.undo()
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, kept))
    from datetime import timedelta
    day = (datetime.now(UTC) + timedelta(hours=9)).date()
    assert copy.name == f"{day}.sqlite"
    for n in range(1, 41): (vault/f"{day-timedelta(days=n)}.sqlite").write_bytes(kept)
    other = vault/"手工留底.sqlite"
    other.write_bytes(b"keep")
    [os.utime(f, (1, 1)) for f in vault.glob("*")]
    ops.backup.database(root, state)
    assert {f.name for f in vault.iterdir()} == {f"{day-timedelta(days=n)}.sqlite" for n in range(30)} | {other.name}


@pytest.mark.parametrize("filled", [0, .5, 1])
def test_no_orphan_orders(tmp_path, monkeypatch, filled):
    cash = tmp_path/"策略库/真钱"
    cash.mkdir(parents=True)
    (cash/"trades.json").write_text("[]")
    db = sqlite3.connect(":memory:")
    db.executescript("""
        create table trades(id integer primary key, pair text, is_open integer);
        create table orders(ft_trade_id integer, order_id text, ft_order_side text, filled real);
        insert into trades values(9,'X',1);
        insert into orders values(9,'a','buy',0);
    """)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, db.serialize()))
    ops.backup.database(tmp_path, tmp_path)
    copy, = (cash/"交易库").glob("*.sqlite")
    kept = copy.read_bytes()
    os.utime(copy, (1, 1))
    db.execute("update orders set filled=?", (filled,))
    db.execute("delete from trades")
    assert db.execute("pragma integrity_check").fetchone() == ("ok",)
    with pytest.raises(ValueError): ops.backup.database(tmp_path, tmp_path)
    assert copy.read_bytes() == kept and copy.stat().st_mtime == 1
    db.close()


def test_database_late_or_partial(tmp_path, monkeypatch):
    # 委托时刻早于上一次备份，部分成交还没有 order_filled_timestamp。
    cash = tmp_path/"策略库/真钱"
    cash.mkdir(parents=True)
    live, calls = sqlite3.connect(":memory:"), []
    live.executescript("""
        create table trades(id integer primary key, pair text, is_open integer);
        create table orders(ft_trade_id integer, order_id text, ft_order_side text, filled real);
        insert into trades values(1,'X',0);
        insert into orders values(1,'a','buy',1);
    """)
    def ssh(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, live.serialize())
    monkeypatch.setattr(subprocess, "run", ssh)
    def sync(): ops.backup.database(tmp_path, tmp_path)
    def trade(n, uid, filled):
        return dict(trade_id=n, pair="X", is_open=n==2, orders=[dict(order_id=uid, ft_order_side="buy", filled=filled, order_timestamp=1000)])
    snapshot = cash/"trades.json"
    first = trade(1, "a", 1)
    snapshot.write_text(json.dumps([first]))
    sync()
    copy, = (cash/"交易库").glob("*.sqlite")
    live.executescript("insert into trades values(2,'X',1); insert into orders values(2,'b','buy',0);")
    for n, filled in enumerate((0, .5, 1), 2):
        snapshot.write_text(json.dumps([first, trade(2, "b", filled)]))
        live.execute("update orders set filled=? where ft_trade_id=2", (filled,))
        sync()
        sync()
        assert len(calls) == n
        assert copy.read_bytes() == live.serialize()
    # 导出刚好也缺了这笔时仍须守住已备份的成交。
    kept = copy.read_bytes()
    snapshot.write_text(json.dumps([first]))
    live.executescript("delete from trades where id=2; delete from orders where ft_trade_id=2;")
    os.utime(copy, (time.time() - 3601,) * 2)
    with pytest.raises(ValueError): sync()
    live.close()
    for bad in (kept[:100], kept + b"bad", subprocess.TimeoutExpired("ssh", 40, output=kept)):
        def broken(cmd, **kw):
            if isinstance(bad, Exception): raise bad
            return subprocess.CompletedProcess(cmd, 0, bad)
        monkeypatch.setattr(subprocess, "run", broken)
        with pytest.raises((ValueError, sqlite3.Error, subprocess.TimeoutExpired)): sync()
        assert [p.read_bytes() for p in copy.parent.iterdir()] == [kept]


@pytest.mark.parametrize("damage", ["尾部", "缺页", "完整"])
def test_recent_database_damage(tmp_path, monkeypatch, damage):
    # 防刚抄好的库已损坏却被当成这一小时可用的副本。旧库中还能读到的成交也不能丢。
    cash = tmp_path/"策略库/真钱"
    cash.mkdir(parents=True)
    (cash/"trades.json").write_text("[]")
    live = sqlite3.connect(":memory:")
    live.executescript("""
        create table trades(id integer primary key, pair text, is_open integer);
        create table orders(ft_trade_id integer, order_id text, ft_order_side text, filled real);
        insert into trades values(1,'X',1);
        insert into orders values(1,'a','buy',.5);
        create table extra(key integer primary key, value text);
        insert into extra values(1,'持仓信息');
    """)
    calls = []
    def ssh(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, live.serialize())
    monkeypatch.setattr(subprocess, "run", ssh)
    def sync(): ops.backup.database(tmp_path, tmp_path)
    sync()
    copy, = (cash/"交易库").glob("*.sqlite")
    good = copy.read_bytes()
    if damage == "完整":
        sync()
        assert len(calls) == 1
    else:
        damaged = good + b"x" if damage == "尾部" else good[:-128]
        copy.write_bytes(damaged)
        live.execute("update orders set filled=0")
        with pytest.raises(ValueError): sync()
        assert copy.read_bytes() == damaged
        live.execute("update orders set filled=.5")
        sync()
        sync()
        assert len(calls) == 3
    assert ops.backup.inventory(copy, check=True)[1] == {(1,"a","buy"): .5}
    live.close()


@pytest.mark.parametrize("broken", ["trades","orders","older"])
def test_database_one_table_lost(tmp_path, monkeypatch, broken):
    cash = tmp_path/"策略库/真钱"
    cash.mkdir(parents=True)
    (cash/"trades.json").write_text("[]")
    live = sqlite3.connect(":memory:")
    live.executescript("""
        create table trades(id integer primary key, pair text, is_open integer);
        create table orders(ft_trade_id integer, order_id text, ft_order_side text, filled real);
        insert into trades values(1,'X',0);
        insert into orders values(1,'a','buy',.5);
    """)
    def ssh(cmd, **kw): return subprocess.CompletedProcess(cmd, 0, live.serialize())
    monkeypatch.setattr(subprocess, "run", ssh)
    def sync(): ops.backup.database(tmp_path, tmp_path)
    sync()
    copy, = (cash/"交易库").glob("*.sqlite")
    damaged = bytearray(copy.read_bytes())
    if broken == "older": (copy.parent/"2000-01-01.sqlite").write_bytes(damaged)
    # 损坏一张表的根页，另一张表的平仓状态或成交数量仍是独立证据。
    page = live.execute("select rootpage from sqlite_schema where name=?", ("orders" if broken=="older" else broken,)).fetchone()[0]
    damaged[(page-1)*live.execute("pragma page_size").fetchone()[0]] = 0
    copy.write_bytes(damaged)
    if broken == "orders": live.execute("update trades set is_open=1")
    else: live.execute("update orders set filled=0")
    with pytest.raises(ValueError): sync()
    assert copy.read_bytes() == damaged
    live.executescript("update trades set is_open=0; update orders set filled=.5;")
    sync()
    assert ops.backup.inventory(copy, check=True) == ({1:("X",0)},{(1,"a","buy"):.5})
    live.close()


@pytest.mark.parametrize("early", ["old", "new", "lost"])
def test_continuity_mixed_read(mailbox, early):
    # 同一次取件里先收到原锁，再收到明山确认后写的账。回执先后到、已到但锁还在，都要等下一份核完。
    peer, receive = mailbox
    old, event, _ = release(gap=True)
    new = ledger(3, old[".tip"], ts=104, at=104, locked=False, peak="5/2")
    assert receive(old if early != "lost" else {k:v for k,v in old.items() if k!="continuity"})
    first = receive(new | {"continuity":old["continuity"]} | (event if early=="new" else {}))
    assert first["journal.ndjson"] == old["journal.ndjson"] and first[".tip"] == old[".tip"]
    assert first["continuity"] == old["continuity"]
    later = ledger(13, new[".tip"], ts=164, at=164, locked=False, peak="3")
    expected = later | event | {k+".u":v for k,v in old.items()}
    assert receive(later | event) == expected
    assert receive(later) == expected


@pytest.mark.parametrize("reverse", [False, True])
def test_continuity_released_twice(mailbox, reverse):
    # 一分钟内有两次独立断档，两个回执都到。按时间配第一把锁，后来的第三把锁不能被带走。
    peer, receive = mailbox
    old, event, _ = release(gap=True)
    assert receive(old) == old
    second = {"events/v.json":event["events/u.json"].replace('"u"', '"v"').replace("104", "114")}
    both = second | event if reverse else event | second
    last = ledger(6, ts=120, at=120, locked=False, peak="5/2")
    assert receive(last | both) == both | last | {k+".u":v for k,v in old.items()}
    third = {"continuity":json.dumps(dict(id="G3", kind="continuity", ts=121))}
    assert receive(last | third)["continuity"] == third["continuity"]
    assert receive(ledger(7,last[".tip"],ts=123,at=123,locked=False,peak="3") | both)["continuity"] == third["continuity"]


@pytest.mark.parametrize("cut", ["journal.ndjson", ".tip", "continuity.u"])
def test_gap_releases_after_interrupted_copy(mailbox, monkeypatch, cut):
    peer, receive = mailbox
    old, event, _ = release(gap=True)
    assert receive(old) == old
    later = ledger(8, ts=124, at=124, peak="5/2", locked=False)
    second = {"events/v.json":event["events/u.json"].replace('"u"', '"v"').replace("104", "114")}
    both = second | event
    write, hit = ops.backup.replace_file, []
    def interrupt(path, data):
        if path == peer/cut:
            hit.append(cut)
            raise OSError
        write(path, data)
    with monkeypatch.context() as patch:
        patch.setattr(ops.backup, "replace_file", interrupt)
        saved = receive(later | both)
    assert hit == [cut] and saved["continuity"] == old["continuity"]
    assert receive(later) == later | both | {k+".u":v for k,v in old.items()}


@pytest.mark.parametrize("bad", ["same_second", "different_kind", "lower_peak"])
def test_ambiguous_gap_receipts_keep_lock(mailbox, bad):
    peer, receive = mailbox
    old, event, _ = release(gap=True)
    assert receive(old) == old
    ts = "104" if bad == "same_second" else "114"
    second = event["events/u.json"].replace('"u"', '"v"').replace("104", ts)
    both = event | {"events/v.json":second}
    if bad == "different_kind":
        both["events/v.json"] = release()[1]["events/u.json"].replace('"u"', '"v"').replace("104", ts)
    later = ledger(8, ts=124, at=124, peak="1" if bad == "lower_peak" else "5/2", locked=False)
    if bad == "different_kind":
        assert receive(later | {"continuity":old["continuity"]} | both) == old | both
    else: assert receive(later | both) == old | both
