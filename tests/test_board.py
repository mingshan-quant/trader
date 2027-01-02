import hashlib, json, os, pytest, shutil, sqlite3, subprocess, sys, time, ops.backup, ops.risk.halt
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from ops.board import add, today
from ops.research.整圈 import post
import test_book
from test_book import HOUR, START, later, sold, split_fills

desk = test_book.desk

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
    trials.update({"大单-02": [day, "持仓", False], "深度-01": [day, "深度", True], "深度-02": [day, "深度", True],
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



def test_fill_retries_after_failed_wake(tmp_path):
    # 首笔成交写唤醒文件失败，下轮收到同一笔还要叫一次。
    src, cash, wake = tmp_path/"src", tmp_path/"cash", tmp_path/"state/wake"
    src.mkdir()
    trade = deals(1)["trades.json"]
    (src/"trades.json").write_text(trade)
    ops.backup.collect(src, cash, wake)
    wake.parent.mkdir()
    ops.backup.collect(src, cash, wake)
    assert wake.exists() and (cash/"trades.json").read_text() == trade
    wake.unlink()
    ops.backup.collect(src, cash, wake)
    assert not wake.exists()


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
                  open_rate_requested=1600, open_date=datetime.now(UTC), fee_open=.0005, fee_close=.0005, enter_tag="旧仓", strategy="BouncePair", stop_loss=1520, orders=[order("buy", "1"), order("stoploss", "9")])
    Trade.session.add(trade)
    Trade.commit()
    trade.set_custom_data("wide", .1)
    KeyValueStore.store_value("trial.旧仓", 1782000000)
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
    assert back.to_json() == was and back.get_custom_data("wide") == .1 and KeyValueStore.get_int_value("trial.旧仓") == 1782000000
    # 同一个仓，空库第 60 秒被守护平掉，有副本就不动
    monkeypatch.setenv("LIVE_GUARD", "1")
    for rows, sent in (([], 1), ([back.to_json()], 0)):
        now, ex, ft = [1800000000], Mock(), Mock()
        monkeypatch.setattr(ops.risk.halt.time, "time", lambda: now[0])
        monkeypatch.setattr(ops.risk.halt.time, "monotonic", lambda: now[0])
        ex.fapiPublicGetTime.side_effect = lambda: {"serverTime": now[0] * 1000}
        held = [dict(symbol="ETHUSDT", positionAmt="0.3", isolated=True, entryPrice="1600", markPrice="1600")]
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


def test_book_daily(tmp_path, monkeypatch, capsys, desk):
    # 午夜前后各一笔，原生平仓时间跨了日，按实际成交分日。两笔立刻核，今日的核差也立即报。
    from ops import board
    run, trades, proofs, _, saved = desk
    trade = sold('-.01')
    proof = split_fills(trade)
    midnight = START + 13*HOUR
    monkeypatch.setattr(board.time, 'time', lambda: midnight/1000+1)
    for n, hours in [(2, 11), (3, 12)]:
        t, proofs[n] = later(trade, proof, n, hours=hours, exit_reason='stoploss_on_exchange', close_profit_abs=-.0098)
        trades.append(t)
    trades[-1]['close_timestamp'] = midnight-1
    out, keys = run(capsys)
    assert keys == ['2'] and out.count('止损核差') == 2 and (saved/'receipt-3.json').exists()
    assert 'dajiangjun/book-2024-01-02' in out and '其中 1 笔今日平仓' in out
    assert '台账 1 条，新增 1 条' in out
    book = json.loads((tmp_path/'book/ops/research/登记.json').read_text())
    assert '净收益待入账' in board.today(saved.parents[2], book | {'独验': {}}, tmp_path)
    proofs.clear()
    out, keys = run(capsys)
    assert keys == ['2'] and '待提 PR' not in out and '台账 1 条，新增 0 条' in out
    monkeypatch.setattr(board.time, 'time', lambda: midnight/1000+86400)
    out, keys = run(capsys)
    assert keys == ['2', '3'] and '待提 PR' in out and '没核平' not in out


def test_book_dashboard(tmp_path, monkeypatch, capsys, desk):
    # 日本时间当天已核平的亏损等次日提。入账前不报零，入账后按实际退出日显示，累计只记一次。
    from ops import board
    run, trades, proofs, _, saved = desk
    trades.append(sold('-.01'))
    proofs[2] = split_fills(trades[0])
    monkeypatch.setattr(board.time, 'time', lambda: START/1000+4000)
    assert not run(capsys)[1]
    root = saved.parents[2]
    line = board.today(root, {'真钱': {}, '独验': {}}, tmp_path)
    assert '净收益待入账' in line and '净收益 0 USDT' not in line and '1 笔已平、待入账' in line
    monkeypatch.setattr(board.time, 'time', lambda: START/1000+86400)
    assert run(capsys)[1] == ['2']
    book = json.loads((tmp_path/'book/ops/research/登记.json').read_text())
    line = board.today(root, book | {'独验': {}}, tmp_path)
    assert '2024-01-01 平仓已入账 1 笔，净收益 -0.01 USDT' in line
    assert '累计 1 笔，净收益 -0.01 USDT' in line and '待入账' not in line


def test_old_pending_dashboard(tmp_path, monkeypatch, capsys, desk):
    # 有一笔旧单没核平。另一笔原生报零点平，实际是昨天 23:59:55，合入前后都不能说今天待入账。
    from ops import board
    run, trades, proofs, _, saved = desk
    midnight = START + 13*HOUR
    monkeypatch.setattr(board.time, 'time', lambda: midnight/1000+1)
    old = sold('-.01')
    last, proofs[3] = later(old, split_fills(old), 3, hours=12)
    for row in proofs[3]['fills'] + proofs[3]['bills']:
        if row['time'] == midnight: row['time'] -= 5000
    trades.extend([old, last])
    assert run(capsys)[1] == ['3']
    book = json.loads((tmp_path/'book/ops/research/登记.json').read_text())
    for rows in ({}, book['真钱']):
        line = board.today(saved.parents[2], {'独验': {}, '真钱': rows}, tmp_path)
        assert '已平、待入账' in line and '净收益待入账' not in line
    # 已入账的编号即使留着另一份凭据，也不再算成待入账。
    proofs[3]['fills'][-1]['time'] = midnight
    (saved/'receipt-3.json').write_text(json.dumps(proofs[3]))
    assert '净收益待入账' not in board.today(saved.parents[2], book | {'独验': {}}, tmp_path)


@pytest.mark.parametrize("days", [0, 30])
def test_quarter_carry_not_earned(tmp_path, monkeypatch, days):
    # 合成 2024 一季度。平仓日各赚 0.028，跨季仓浮亏使净值从 1 降到 0.9964。
    from datetime import date
    from ops import board
    cash, peer = tmp_path/"策略库/真钱", tmp_path/"halt-backup-v5"
    (cash/"核对").mkdir(parents=True)
    peer.mkdir()
    cutoff = 1711897200
    for name, data in ledger(10, at=cutoff+3, ms=(cutoff+3)*1000, held={"AAVEUSDT":"-0.1"}, locked=False,
                             peak="1.0084", sure=True, value="0.9964", shares="100").items():
        (peer/name).write_text(data)
    (peer/"季末-2023-12-31.json").write_text(json.dumps(dict(at=cutoff-91*86400-4, value="1", peak="1")))
    (peer/"季末-2024-03-31.json").write_text(json.dumps(dict(at=cutoff-4, value="0.9964", peak="1.0084")))
    monkeypatch.setattr(board, "add", lambda *a, **kw: None)
    t = sold(".028")
    t["close_rate"] = 99.62
    proof = split_fills(t)
    for fill in proof["fills"][2:]:
        fill.update(price="99.62", quoteQty="4.981", realizedPnl=".019")
        proof["bills"].append(dict(time=fill["time"], asset="USDT", incomeType="REALIZED_PNL", income=".019"))
    closed = [later(t, proof, i+1, i*24) for i in range(days)]
    def report(when, held=(), omit=()):
        trades, receipts = [d for d, _ in closed], {d["trade_id"]: p for d, p in closed}
        for number, p in receipts.items():
            (cash/"核对"/f"receipt-{number}.json").write_text(json.dumps(p))
        (cash/"trades.json").write_text(json.dumps([d for d in [*trades, *held] if d["trade_id"] not in omit]))
        text = post(test_book.ledger({}), trades, receipts.__getitem__, require_all=True)[0].encode()
        monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: text)
        return board.quarter(tmp_path, tmp_path, text, when.timetuple())

    april = date(2024, 4, 1)
    if days: assert "95% 下限每天 0.028 USDT，达标。" in report(april)
    offset = (cutoff*1000-START)//HOUR
    deal, p = later(t, proof, 40, offset-1)  # 最后一笔恰在下一季零点成交。
    opened = dict(deal, is_open=True, close_timestamp=None)
    first = report(april, [opened])
    assert "未判定" in first and "跨季" in first and "，达标" not in first
    assert f"策略平仓 {days} 天" in first and "+0.00000000" not in first
    q1 = cash/"G1-2024-03-31.json"
    assert "未判定" in json.loads(q1.read_text())["结果"]
    closed.append((deal, p))
    assert "跨季" in report(april)
    assert "跨季" in report(april, omit=(40,))  # 已合入账，导出仍缺这笔。
    # 交易所实际入场在零点前一秒，原生时刻落在次季，补账后也不能漏。
    deal, p = later(t, proof, 40, offset)
    p["bases"][str(cutoff*1000-HOUR)] = "100"
    for part in p["fills"] + p["bills"]:
        if part["time"] == cutoff*1000: part["time"] -= 1000
    closed[days] = deal, p
    assert "跨季" in report(april)
    closed.extend(later(t, proof, i+41, offset+(i+1)*24) for i in range(29))
    second = report(date(2024, 7, 1))
    assert "策略平仓 30 天" in second and "跨季" in second and "未判定" in second and "，达标" not in second
    assert "跨季" in json.loads(q1.read_text())["结果"]  # 迟到的平仓不能让前季恢复成达标。
    if days:
        # 原生挂单时刻在前季，交易所核实首次成交在次季，两边都不应误拦。
        deal, p = later(t, proof, 40, offset)
        deal["open_timestamp"] -= 1000
        closed[days] = deal, p
        assert "，达标。" in report(date(2024, 7, 1))
        assert "，达标。" in json.loads(q1.read_text())["结果"]


@pytest.mark.parametrize('days', [29, 30])
def test_quarter(tmp_path, monkeypatch, days):
    import os
    from ops import board
    cash = tmp_path/'策略库/真钱'
    (cash/'核对').mkdir(parents=True)
    path, screen = tmp_path/'ops/research/登记.json', tmp_path/'明山看板.md'
    path.parent.mkdir(parents=True)
    screen.write_text('# 明山看板\n\n')
    # 日本时间 2024-04-01 00:00。次季首笔不能补足上季天数，也不能改变上季下限。
    start = 1711897200
    t = sold('-.01')
    entries = [later(t, split_fills(t), i+1, i*24) for i in range(days)]
    entries += [later(t, split_fills(t), 40+i, h, enter_tag=tag) for i, (h, tag) in
                enumerate([(4, '样本'), (35*24, '量成本'), (36*24, 'AllDown'), (90*24+12, '样本'), (90*24+13, '样本')])]
    # 交易所与原生止损盈亏有差异，实付已核清，仍应计入。
    if days == 30: entries[1][0].update(exit_reason='stoploss_on_exchange', close_profit_abs=-.0102)
    snapshot = cash/'trades.json'
    for deal, proof in entries:
        (cash/'核对'/f"receipt-{deal['trade_id']}.json").write_text(json.dumps(proof))
    def write(rows):
        text, _, _ = post(test_book.ledger({}), [deal for deal, _ in rows], {d['trade_id']: p for d, p in rows}.__getitem__)
        path.write_text(json.dumps(dict(json.loads(text), 独验={}), ensure_ascii=False, indent=2))
        board.daily(tmp_path, tmp_path)
    monkeypatch.setattr(board.time, 'time', lambda: start+3720)
    monkeypatch.setattr(subprocess, 'check_output', lambda *a, **kw: path.read_bytes())
    # 只认备份里的交易所时间。季末最后一次未核平，留此前的可信数，不拿次季的低回撤覆盖。
    sequence = 0
    def nav(at, value, sure=True, held=None, cross=False):
        nonlocal sequence
        sequence += 1
        from ops.backup import mirror
        from ops.risk.nav import encode, sha256
        peer = tmp_path/'halt-backup-v5'
        peer.mkdir(exist_ok=True)
        row = dict(at=at, ms=at*1000, value=value, peak='1', shares='1', locked=False, sure=sure, held=held or {})
        record = dict(state=dict(sequence=sequence, nav=dict(row, ledger=[])))
        record['digest'] = sha256(encode(record)).hexdigest()
        (cash/'journal.ndjson').write_bytes(encode(record) + b'\n')
        if cross:
            (cash/'.tip').write_text(record['digest'])
            sequence += 2 if cross == 'both' else 1
            end = start+1 if cross is True else start-6
            record = dict(prev='' if cross == 'broken' else record['digest'],
                          state=dict(sequence=sequence, nav=dict(row, ledger=[], at=end, ms=end*1000, value='0.85')))
            record['digest'] = sha256(encode(record)).hexdigest()
            (cash/'next').write_bytes(encode(record) + b'\n')
            (cash/'next.tip').write_text(record['digest'])
        if cross not in ('both', 'broken'): (cash/'.tip').write_text(record['digest'])
        mirror(cash, peer)
    for at, value, sure in [(start-40, '0.95', True), (start-10, '0.94', False)]:
        monkeypatch.setattr(board.time, 'time', lambda: at)
        nav(at, value, sure)
        write(entries[1:])
    # 旧季最后一笔净值越过零点才送达。更晚到的旧快照不能覆盖它。
    saved = tmp_path/'halt-backup-v5/季末-2024-03-31.json'
    if days == 29:
        nav(start-9, '0.96', cross='broken')
        assert json.loads(saved.read_text())['value'] == '0.96'
        nav(start-6, '0.85', cross=True)  # 指纹先到，复读已经跨季
    else:
        saved.write_text('{')
        nav(start-8, '0.91', cross='both')  # 两份都核得上，取末次
        nav(start-7, '0.94')  # 晚来的旧值不覆盖已收的 -6 秒
    nav(start+90, '0.99')
    monkeypatch.setattr(board.time, 'time', lambda: start+3720)
    # 午夜刚过，最后一笔仍显示未平，尚未覆盖原核账的跨日容差。
    snapshot.write_text(json.dumps([entries[0][0] | dict(is_open=True), *(d for d, _ in entries[1:])]))
    os.utime(snapshot, (start+3, start+3))
    write(entries[1:])
    assert '季末核算' not in screen.read_text()
    # 两分钟后仍显示未平，已核平的交易所快照却为空仓。
    os.utime(snapshot, (start+120, start+120))
    write(entries[1:])
    assert '季末核算' not in screen.read_text()
    assert '季末待核' in screen.read_text().splitlines()[0] and (tmp_path/'wake').exists()
    cancelled = dict(entries[0][0], trade_id=123, nr_of_successful_entries=0, orders=[])
    snapshot.write_text(json.dumps([d for d, _ in entries]+[cancelled]))
    os.utime(snapshot, (start+120, start+120))
    write(entries[1:])
    assert '季末核算' not in screen.read_text()
    # 次季未核的单不影响上季。上季缺凭据仍不能盖章。
    (cash/'核对/receipt-44.json').unlink()
    receipt = cash/'核对/receipt-1.json'
    receipt.unlink()
    write(entries)
    assert '2024-03-31 季末核算' not in screen.read_text()
    # 拖过一个季度才核平，仍补齐原季，不把后季成绩算进去。
    if days == 29: monkeypatch.setattr(board.time, 'time', lambda: start+92*86400)
    receipt.write_text(json.dumps(entries[0][1]))
    board.daily(tmp_path, tmp_path)
    board.daily(tmp_path, tmp_path)
    text = screen.read_text()
    assert text.count('2024-03-31 季末核算') == 1
    assert f'策略平仓 {days} 天' in text
    assert '23:59:54' in text and '15.0000%' in text
    if days == 30:
        assert '95% 下限每天 -0.01099 USDT' in text.split('\n\n')[0]
        assert '季末待核' not in text.split('\n\n')[0]
        # 跨季仓核对相同，次季另一仓的更新不影响旧季。
        carried = dict(t, trade_id=71, is_open=True, close_timestamp=None,
                       open_fill_timestamp=start*1000-2000, open_timestamp=start*1000+1)
        snapshot.write_text(json.dumps([d for d, _ in entries]+[carried]))
        board.daily(tmp_path, tmp_path)
        assert '季末待核' in screen.read_text().splitlines()[0]
        nav(start+300, '0.99', held={'AAVEUSDT':'-0.1','ETHUSDT':'0.2'})
        snapshot.write_text(json.dumps([d for d, _ in entries]+[carried]))
        board.daily(tmp_path, tmp_path)
        assert '95% 下限每天 -0.01099 USDT' in screen.read_text().split('\n\n')[0]
        snapshot.write_text(json.dumps([d for d, _ in entries]))
        # 归档只留事件标记，首页依然从核账结果取数。凭据被改，撤下结论并叫醒。
        log = tmp_path/'明山看板归档'
        log.mkdir()
        note, = [z for z in text.splitlines() if '季末核算' in z]
        (log/'日.md').write_text(note[note.index('<!--'):])
        screen.write_text(text.replace(note, ''))
        board.daily(tmp_path, tmp_path)
        assert '95% 下限每天 -0.01099 USDT' in screen.read_text().split('\n\n')[0]
        with monkeypatch.context() as ctx:
            ctx.setattr(subprocess, 'check_output', lambda *a, **kw: b'{}')
            board.daily(tmp_path, tmp_path)
            assert '95% 下限每天' not in screen.read_text().split('\n\n')[0]
        board.daily(tmp_path, tmp_path)
        (tmp_path/'wake').unlink(missing_ok=True)
        receipt.write_text('{}')
        board.daily(tmp_path, tmp_path)
        assert '季末待核' in screen.read_text().splitlines()[0] and (tmp_path/'wake').exists()
        receipt.write_text(json.dumps(entries[0][1]))
        # 同一季迟到的一笔补入后，原记录保留，首页只认更正后的结论。
        extra, proof = later(t, split_fills(t), 55, 90*24+11)
        (cash/'核对/receipt-55.json').write_text(json.dumps(proof))
        entries.append((extra, proof))
        snapshot.write_text(json.dumps([d for d, _ in entries]))
        # 已看到新成交，即使账还没合也要撤下旧结论。原生平仓时刻延迟同样不能漏。
        for delay in (0, 3661000):
            snapshot.write_text(json.dumps([d for d, _ in entries[:-1]]+[extra | dict(close_timestamp=extra['close_timestamp']+delay)]))
            board.daily(tmp_path, tmp_path)
            assert '季末待核' in screen.read_text().split('\n\n')[0]
        snapshot.write_text(json.dumps([d for d, _ in entries]))
        write(entries)
        board.daily(tmp_path, tmp_path)
        assert screen.read_text().count('2024-03-31 季末核算') == 1
        assert '-0.32000000 USDT' in screen.read_text().split('\n\n')[0]
    else: assert '未判定' in text and '95% 下限每天' not in text


@pytest.mark.parametrize("value,drop", [("5/4","0.0000%"), ("9/8","10.0000%")])
@pytest.mark.parametrize("source", ["recheck", "late_cut", "both", "older"])
def test_review_drawdown(tmp_path, value, drop, source):
    from ops import board
    path = tmp_path/"halt-backup-v5"/"journal.ndjson"
    path.parent.mkdir()
    nav = dict(value=value, peak="1", sure=True)
    if source == "both":
        nav.update(recheck=dict(high="6/5"), late_cut=dict(high="5/4"))
    elif source == "older":
        nav.update(recheck=dict(high="5/4"), late_cut=dict(high="6/5"))
    else: nav[source] = dict(high="5/4")
    path.write_text(json.dumps(dict(state=dict(nav=nav))))
    assert f"离峰值回撤 {drop}（待核）" in board.today(tmp_path, {"真钱":{}, "独验":{}}, tmp_path)


MIDNIGHT = 1798038000  # 日本时间 2026-12-24 零点


@pytest.fixture
def screen_site(tmp_path, monkeypatch):
    from ops import board
    root, state = tmp_path/"root", tmp_path/"state"
    clock = [MIDNIGHT-60]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def put(file, data, at=None):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(data if isinstance(data, str) else json.dumps(data))
        os.utime(file, (at or clock[0],)*2)

    def nav(seq, prev=None, **changes):
        at = clock[0]
        row = dict(sure=True, at=at, ms=at*1000, born=(MIDNIGHT-86400)*1000, ledger=[], held={},
                   value="9949/10100", shares="1010", wallet="994.90", peak="1.01", locked=False)
        data = ledger(seq, prev, ts=at, **(row | changes))
        for name, text in data.items(): put(state/"halt-backup-v5"/name, text)
        return data[".tip"]

    def page():
        board.daily(root, state)
        return (root/"明山看板.md").read_text()

    order = "".join(f"## {i}. 任务{i}\n" + ("### 7.5 看板\n#504 待合，卡在复审\n" if i == 7 else "") for i in range(2, 9))
    put(root/"策略库/令/现行.md", order)
    put(root/"ops/research/登记.json", {"真钱": {"策略-1": {"退出JST": "2026-12-23 22:30:00", "净额": .67}}, "独验": {}})
    put(root/"策略库/真钱/trades.json", [dict(trade_id=1, is_open=False, close_timestamp=(MIDNIGHT-5400)*1000)])
    marker = hashlib.sha256(b"old").hexdigest()
    put(root/"明山看板.md", f"# 明山看板\n\n## 待办\n- [ ] 检查旧单\n- [x] 旧单已核\n\n## 今天\n- 旧记录 <!-- {marker} -->\n")
    return root, state, clock, put, nav, page


def test_screen_money(screen_site):
    root, state, clock, put, nav, page = screen_site
    trades = root/"策略库/真钱/trades.json"
    closed = json.loads(trades.read_text())
    held = dict(trade_id=2, pair="ETH/USDT:USDT", is_open=True, is_short=False, amount=.014,
                open_rate=1600, open_timestamp=(MIDNIGHT-3600)*1000, nr_of_successful_entries=1)
    put(trades, [*closed, dict(held, current_rate=1600-4.86/.014, stop_loss_abs=1200)])
    tip = nav(1, wallet="999.76", held={"ETHUSDT": "0.014"})
    page()
    clock[0] = MIDNIGHT+300
    # 隔夜仓从浮亏 4.86 到浮盈 0.14。今天划出 9.90，权益 994.90 变成 990.00，实际赚 5.00。
    nav(2, tip, value=".99", shares="1000", wallet="989.86", held={"ETHUSDT": "0.014"},
        ledger=[dict(id="out", ms=(MIDNIGHT+180)*1000, amount="-9.90")])
    put(trades, [*closed, dict(held, current_rate=1610, stop_loss_abs=1520)], MIDNIGHT+240)
    put(state/"online/额度-大将军.json", {"级": 2, "话": "大将军额度：一周用了 32%。"}, MIDNIGHT+60)
    put(state/"online/额度.json", dict(status="allowed_warning", utilization=.8, resetsAt=MIDNIGHT+7200), MIDNIGHT+120)
    put(state/"online/额度-御史.txt", "御史额度：五小时剩 41%。", MIDNIGHT+180)
    text = page()
    for label in ("账户里的钱", "赚亏", "手上的仓", "现在的故障", "走到哪", "下一步", "等明山的事"):
        assert text.count("\n"+label) == 1
    for part in ("990.00 U", "1.98%", "18.38%", "今天 +5.00", "总共 +0.81", "平掉的 +0.67", "手上的 +0.14",
                 "ETH 多 0.014", "进价 1600", "现价 1610", "止损 1520", "大将军", "军师", "御史", "32%", "80%", "41%"):
        assert part in text
    assert all(f"00:0{i}" in text for i in range(1, 6))
    assert "#504" not in text and not any(s.startswith("第 ") for s in text.splitlines())
    for age in (900, 901):
        clock[0] = MIDNIGHT+300+age
        text = page()
        money = next(s for s in text.splitlines() if s.startswith("账户里的钱"))
        assert "00:05" in money and ("旧数" in money) == (age > 900)
        assert "旧数" in next(s for s in text.splitlines() if "进价" in s)
    put(state/"halt-backup-v5/.tip", "broken")
    put(trades, "{坏")
    put(state/"online/额度-大将军.json", "{坏")
    text = page()
    for label in ("账户里的钱", "手上的仓", "大将军"):
        assert "读不到" in next(s for s in text.splitlines() if label in s)
    assert "990.00" not in text and "0.00 U" not in text


def test_screen_move_and_archive(screen_site):
    root, state, clock, put, nav, page = screen_site
    nav(1)
    old = (root/"明山看板.md").read_bytes()
    history, log = root/"明山看板归档", root/"工作记录.md"
    assert "旧记录" not in page()
    assert (history/"切换前.md").read_bytes() == old
    assert not (root/"残留清单.md").exists() and "检查旧单" not in log.read_text()
    assert not add("进度", "旧记录", "old", root=root)
    for event in ("合入 #42", "换版已核"):
        assert add("进度", event, event, root=root)
    assert log.read_text().index("换版已核") < log.read_text().index("合入 #42")
    clock[0] = MIDNIGHT
    page()
    page()
    assert "合入 #42" not in log.read_text()
    assert (history/"2026-12-23.md").read_text().count("合入 #42") == 1
    assert (history/"切换前.md").read_bytes() == old
    assert not add("进度", "合入 #42", "合入 #42", root=root)


def test_screen_watch_again(screen_site):
    from ops import board
    root, state, clock, put, nav, page = screen_site
    nav(1)
    page()
    alarm, wake = "真钱成交 15 分钟没动", state/"wake"
    # 同日同编号、过了日本零点换编号都要再挂。距离上次唤醒满一小时才再叫。
    for delta in (0, 30, 60, 3599, 3600):
        clock[0] = MIDNIGHT-60+delta
        day = time.strftime("%F", time.gmtime(clock[0]+32400))
        add("异常", alarm, f"watch {alarm} {day}", root=root, wake=wake)
        board.current(root, ops.backup.MINE, [alarm])
        assert page().count(alarm) == 1 and wake.exists() == (delta in (0, 3600))
        wake.unlink(missing_ok=True)
        board.current(root, ops.backup.MINE, [])
        assert alarm not in page()


def test_screen_quantity_notices(screen_site):
    from ops import board
    root, state, clock, put, nav, page = screen_site
    events = state / "halt-backup-v5/events"
    over = "持仓超过最小数量，停发开仓许可"
    missing = "持仓最小数量未核实，停发开仓许可"
    for n, reason in enumerate((over, missing, over + " ｜ 其他内容")):
        put(events / f"{n}.json", dict(id=str(n), kind="unresolved", ts=clock[0], reason=reason))
        clock[0] += 6
    board.ingest(events, {}, root=root, wake=state / "wake")
    # 新净值和旧换版状态都不能说明本拍是否已发许可。
    nav(1)
    put(root / "策略库/真钱/risk/deploy.json", dict(guard="ready", verified=clock[0]-60))
    before = page().splitlines()[0]
    titles = [board.alarm_name(t) for t in before.split(" ｜ ")[1:]]
    assert set(titles) == {"持仓或委托待核（曾因持仓超过最小数量停发开仓许可）",
                           "持仓或委托待核（曾因最小数量未核实停发开仓许可）", board.TITLES["unresolved"]}
    assert "其他内容" not in (root / "工作记录.md").read_text()
    board.ingest(events, {}, root=root, wake=state / "wake")
    assert page().splitlines()[0] == before


def test_screen_risk_events(screen_site):
    from ops import board
    root, state, clock, put, nav, page = screen_site
    events, wake = state/"halt-backup-v5/events", state/"wake"
    for kind in ("unresolved", "halt", "size"):
        for n in (1, 2):
            uid = f"{kind}-{n}"
            put(events/f"{uid}.json", dict(id=uid, kind=kind, ts=clock[0]))
            board.ingest(events, {}, root=root, wake=wake)
            assert wake.exists()
            wake.unlink()
            board.ingest(events, {}, root=root, wake=wake)
            assert not wake.exists()
            clock[0] += 600
    clock[0] += 7200
    board.ingest(events, {}, root=root, wake=wake)
    assert not wake.exists()


def test_new_alerts_after_archive(screen_site, monkeypatch):
    from ops import board
    root, state, clock, put, nav, page = screen_site
    events, wake = state/"halt-backup-v5/events", state/"wake"
    nav(1)
    for i in range(24):
        put(events/f"{i}.json", dict(id=str(i), kind="size", ts=clock[0]))
    board.ingest(events, {}, root=root, wake=wake)
    clock[0] = MIDNIGHT
    page()
    archive = root/"明山看板归档/2026-12-23.md"
    assert archive.read_text().count("实开数量和应开不符") == 24
    # 旧事件整批重传，不能每条都重读昨天的归档，把新提醒拖到下轮。
    read, scans = Path.read_text, []
    def count(path, *args, **kwargs):
        if path == archive: scans.append(path)
        return read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", count)
    put(events/"x.json", dict(id="x", kind="first_fill", ts=clock[0]))
    failed = {events/"y.json": json.dumps(dict(id="y", kind="halt", ts=clock[0]))}
    for fresh in (True, False):
        scans.clear()
        wake.unlink(missing_ok=True)
        board.ingest(events, failed, root=root, wake=wake)
        log = (root/"工作记录.md").read_text()
        assert log.count("首笔成交待核验") == log.count("账户全停") == 1
        assert wake.exists() == fresh and len(scans) <= 16


def test_screen_replay_changes(tmp_path, monkeypatch):
    from test_daily import site
    monkeypatch.setattr(ops.backup, "latest", lambda *_: None)
    monkeypatch.setattr(ops.backup, "behind", lambda *_: [])
    now = MIDNIGHT-60
    monkeypatch.setattr(time, "time", lambda: now)
    root, state = site(tmp_path, {"策略库/令/现行.md": ""})
    src, wake = tmp_path/"收", state/"wake"
    src.mkdir()
    for day, pair, count in [(23, "A", 1), (23, "B", 2), (24, "B", 1)]:
        report = src/f"replay-2026-12-{day}.json"
        report.write_text(json.dumps([dict(pair=pair, diff="未知：没有这一刻的实盘日志")]))
        os.utime(report, (now, now))
        ops.backup.collect(src, root/"策略库/真钱", wake)
        ops.backup.watch(root, state)
        assert wake.exists()
        wake.unlink()
        ops.backup.watch(root, state)
        assert not wake.exists()
        assert (root/"工作记录.md").read_text().count("对答案有 1 笔分不清") == count
        now += 30


def test_screen_old_year_receipt(screen_site):
    from ops import board
    root, state, clock, put, nav, page = screen_site
    order, deploy = root/"策略库/令/现行.md", root/"策略库/真钱/risk/deploy.json"
    order.unlink()
    put(root/"ops/research/登记.json", {"真钱": {}, "独验": {}})
    clock[0] = 1798729195  # 日本时间 2026-12-31 23:59:55
    tip = nav(1)
    put(deploy, {"verified": clock[0]})
    events = state/"halt-backup-v5/events"
    put(events/"c.json", dict(id="c", kind="continuity", ts=clock[0]))
    clock[0] += 10
    for kind in ("halt", "deploy"):
        put(events/f"{kind}.json", dict(id=kind, kind=kind, ts=clock[0]))
    board.ingest(events, {}, root=root, wake=state/"wake")
    put(order, "## 3. 真钱\n")
    text = page()
    assert "账户全停" in text and "丞相换版未成" in text and "已全停" in text
    assert board.TITLES["continuity"] in text  # 同一分钟的旧回执还不能撤
    clock[0] += 60
    nav(2, tip)
    put(deploy, {"verified": clock[0]})
    text = page()
    assert all(board.TITLES[k] not in text for k in ("halt", "deploy", "continuity"))


@pytest.mark.parametrize("prior", [False, True])
def test_screen_incomplete_sources(screen_site, prior):
    root, state, clock, put, nav, page = screen_site
    if prior:
        nav(1)
        page()
    clock[0] = MIDNIGHT+60
    # 昨日没有基准，或重建账后起算点变了，都不能说今天没赚没亏。
    nav(2, born=MIDNIGHT*1000, locked=True, held={"ETHUSDT": "-0.014"}, wallet="995.04")
    trades = root/"策略库/真钱/trades.json"
    short = dict(trade_id=2, pair="ETH/USDT:USDT", is_open=True, is_short=True, amount=.014, open_rate=1600,
                 current_rate=1610, stop_loss_abs=1680, open_fill_timestamp=MIDNIGHT*1000)
    put(trades, [*json.loads(trades.read_text()), short, dict(trade_id=3, is_open=True, orders=[])])
    text = page()
    assert "今天 读不到" in text and "已全停" in text and "总共 +0.53" in text
    assert "ETH 空 0.014" in text and "-0.14 U" in next(s for s in text.splitlines() if "进价" in s)
    trades.unlink()
    text = page()
    assert "ETH 空 0.014" in text and "现价 读不到" in text and "总共 读不到" in text
    put(trades, [short])
    (state/"halt-backup-v5/.tip").unlink()
    text = page()
    assert "ETH 空 0.014" in text and "平掉的 +0.67" in text and "总共 读不到" in text
    nav(3)
    put(root/"ops/research/登记.json", "{坏")
    text = page()
    assert "994.90 U" in text and "平掉的 读不到" in text


def test_screen_archive_interrupted(screen_site):
    import re
    from ops import board
    root, state, clock, put, nav, page = screen_site
    nav(1)
    alarm, archive = "12-23 23:58 丞相换版未成", root/"明山看板归档/2026-12-23.md"
    assert add("异常", alarm, "risk-a", root=root)
    board.current(root, re.compile(alarm), [])
    put(archive, (root/"工作记录.md").read_text() + "\n已有记录\n")  # 归档落盘，尚未来得及清工作记录
    clock[0] = MIDNIGHT
    page()
    assert not add("异常", alarm, "risk-a", root=root) and alarm not in page()
    assert archive.read_text().count(alarm) == 1 and "已有记录" in archive.read_text()
    assert alarm not in (root/"工作记录.md").read_text()


@pytest.mark.parametrize("kind", ["halt", "deploy"])
def test_screen_receipt_order(screen_site, kind):
    from ops import board
    root, state, clock, put, nav, page = screen_site
    peer = state/"halt-backup-v5"
    tip = nav(1)
    page()
    clock[0] = MIDNIGHT
    event = dict(id="a", kind=kind, ts=clock[0])
    put(peer/"events/a.json", event)
    board.ingest(peer/"events", {}, root=root, wake=state/"wake")
    text = page()
    assert board.TITLES[kind] in text
    clock[0] += 60
    if kind == "halt":
        assert "再跌" not in text
        put(peer/"halt", event)
        locked = nav(2, tip, locked=True)
        assert "已全停" in page()
        clock[0] += 60
        put(peer/"events/u.json", dict(id="u", kind="unlock", ts=clock[0], reason="全停已解除，接着原账算。"))
        (peer/"halt").unlink()
        nav(3, locked, peak="9949/10100")
    else:
        put(root/"策略库/真钱/risk/deploy.json", {"verified": clock[0]})
    assert board.TITLES[kind] not in page()


def test_screen_open_fee(screen_site):
    root, state, clock, put, nav, page = screen_site
    put(root/"ops/research/登记.json", {"真钱": {}, "独验": {}})
    trades = root/"策略库/真钱/trades.json"
    put(trades, [])
    tip = nav(1, value="1", shares="1000", wallet="1000")
    page()
    clock[0] = MIDNIGHT+60
    # 空仓后首次成交，已实付 0.40，浮盈 0.10，不能把亏损报成盈利。
    put(trades, [dict(trade_id=1, pair="ETH/USDT:USDT", is_open=True, is_short=False, amount=.5,
                      open_rate=1600, current_rate=1600.2, stop_loss_abs=1520, open_fill_timestamp=MIDNIGHT*1000)])
    nav(2, tip, value=".9997", shares="1000", wallet="999.60", held={"ETHUSDT": "0.5"})
    text = page()
    assert "今天 -0.30" in text and "总共 -0.30" in text and "手上的 +0.10" in text


def test_screen_keeps_history_without_guessing_tasks(screen_site):
    root, state, _, put, nav, page = screen_site
    old = "# 明山看板\n\n## 进度\n3　示例　#730 已换，#731 待复审。\n"
    put(root/"明山看板.md", old)
    put(root/"明山看板归档/切换前.md", "更早的看板")
    put(state/"online/旧单/领写.json", {"任务":["7.5 示例", "现行.md", "board", "核"]})
    put(state/"online/旧单/result.json", {"checkpoint":"已提 PR #777"})
    nav(1)
    text = page()
    assert text == page() and "等检查和审查" not in text and "跟进第" not in text
    assert all(k not in text for k in ("#730", "#731", "#504", "#777", "卡点"))
    assert (root/"明山看板归档/切换前.md").read_text() == old
    assert any(p.read_text() == "更早的看板" for p in (root/"明山看板归档").glob("切换前-*.md"))
    assert add("进度", "合入 #778", "778", root=root)
    add("异常", "真钱成交 15 分钟没动", "alert", root=root, wake=state/"wake")
    assert "真钱成交 15 分钟没动" in page().splitlines()[0]
    assert "合入 #778" in (root/"工作记录.md").read_text()


def test_screen_busy_writers(screen_site):
    import fcntl
    from contextlib import ExitStack
    root, state, clock, put, nav, page = screen_site
    nav(1)
    desk = ["#711 已由桌面领写，示例正文","现行.md 7.5","a.py","核"]
    jobs = [desk, desk, ["6.1 示例","现行.md","b.py","验"], ["第 3 步 换版","现行.md","c.py","核"],
            ["候考（桌面）","现行.md 新料","d.py","核"], ["77","头提交"]]
    with ExitStack() as stack:
        for i, job in enumerate(jobs):
            path = state/f"online/在办/{i}.json"
            put(path, {"任务":job})
            fcntl.flock(stack.enter_context(path.open()), fcntl.LOCK_EX)
        text = page()
        progress = next(x for x in text.splitlines() if x.startswith("走到哪"))
        assert progress.endswith("正在写 4 路（桌面 2 路；后台 2 路）")
        assert "示例正文" not in text
    assert "正在写 0 路\n" in page()



def test_work_is_not_review_or_queue(screen_site):
    import fcntl
    root, state, _, put, nav, page = screen_site
    nav(1)
    put(root/"策略库/令/现行.md", "## 7. 整理\n### 7.5 看板\n#770 已入队。\n### 7.6 周报\n#771 已提，待审。\n")
    put(state/"online/待审.json", [["771", "a"*40]])
    locked = state/"online/在办/active.json"
    put(locked, {"任务":["桌面已领", "现行.md 7.5", "board", "核"]})
    with locked.open() as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        text = page()
    assert "#770" not in text and "步骤待核" not in text
    assert "审查　#771 待核" in text and "#771" not in text.partition("审查　")[0]
    assert "正在写 1 路（桌面 1 路）\n" in text
    assert "正在写 0 路\n" in page()


def test_screen_log_only_changes(screen_site):
    import re
    from ops import board
    root, _, _, _, nav, page = screen_site
    nav(1)
    page()
    log = root/"工作记录.md"
    reason = "军师 审查没办成 子进程超时"
    assert add("异常", reason, "one", root=root)
    assert not add("异常", reason, "retry", root=root)
    assert not add("进度", "本轮还在等", "idle", root=root)
    board.current(root, re.compile(reason), [])
    board.current(root, re.compile(reason), [])
    assert log.read_text().count("**解开**") == 1
    assert add("异常", reason, "again", root=root)
    assert log.read_text().count("**异常**") == 2
    assert "本轮还在等" not in log.read_text()


def test_screen_midnight_restart(screen_site):
    root, state, clock, put, nav, page = screen_site
    # 换版覆盖最后十五分钟。旧数只标实测区间，零点后第一拍不得冒充昨日收盘。
    clock[0] = MIDNIGHT-960
    tip = nav(1, value="1", shares="1000", wallet="1000")
    page()
    clock[0] = MIDNIGHT+60
    tip = nav(2, tip, value="1.003", shares="1000", wallet="1003",
              ledger=[dict(ms=MIDNIGHT*1000, amount="2")])
    text = page()
    assert "今天 读不到" in text and "自昨 23:44 起 +1.00 U" in text
    clock[0] += 60
    nav(3, tip, value="1.004", shares="1000", wallet="1004",
        ledger=[dict(ms=MIDNIGHT*1000, amount="2")])
    assert "今天 读不到" in page()
    # 恰落零点的核平快照可以用，随后不重复扣此前划转。
    clock[0] = MIDNIGHT+86400
    tip = nav(4, value="1", shares="1000", wallet="1000")
    page()
    clock[0] += 120
    nav(5, tip, value="1.002", shares="1000", wallet="1002")
    assert "今天 +2.00 U" in page()


def test_screen_missing_basis_skips_old_samples(screen_site, monkeypatch):
    root, state, clock, put, nav, page = screen_site
    trades = root/"策略库/真钱/trades.json"
    put(root/"ops/research/登记.json", {"真钱": {}, "独验": {}})
    opened = (MIDNIGHT-3600)*1000
    trade = dict(trade_id=1, pair="ETH/USDT:USDT", is_open=True, is_short=False, amount=.014,
                 open_fill_timestamp=opened, open_rate=1600, current_rate=1601, stop_loss_abs=1520)
    put(trades, [trade])
    held = {"ETHUSDT": "0.014"}
    clock[0] = MIDNIGHT+300
    nav(4, value=".99999", shares="1000", wallet="999.97", held=held, paid=["COMMISSION1", "FUNDING_FEE2"])
    # 缺日界和空仓基准时只列可核项，不再去工作树目录找手工采样。
    glob = Path.glob
    def watch(folder, pattern, **kwargs):
        assert pattern != "cash-*.json"
        return glob(folder, pattern, **kwargs)
    monkeypatch.setattr(Path, "glob", watch)
    text = page()
    assert "今天 读不到" in text and "总共 +0.02 U" in text and "持仓费用待核" in text


def test_screen_research_and_platform(screen_site, tmp_path, monkeypatch):
    from ops.dispatch import yushi
    root, state, clock, put, nav, page = screen_site
    nav(1)
    put(root/"策略库/新料/续料-123/核对.md", "不带入看板的正文")
    put(root/"ops/research/跑满.py", "")
    probe = tmp_path/"pgrep"
    put(probe, "#!/bin/sh\nexit 0\n")
    probe.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    (state/"online").mkdir(exist_ok=True)
    yushi.remember(state, wait=7200)
    text = page()
    assert "取证" in text and "开发检验运行中" in text and "不带入看板" not in text
    assert "御史 等到 " + ops.board.japan(clock[0]+7200, "%m-%d %H:%M") in text
    put(probe, "#!/bin/sh\nexit 1\n")
    clock[0] += 7300
    text = page()
    assert "取证" not in text and "开发检验运行中" not in text and "御史 等到" not in text


def test_exam_summary_ledger_and_local(screen_site, monkeypatch):
    root, state, clock, put, nav, page = screen_site
    nav(1)
    queue = dict(在考=["开盘反转"], 排队=["甲", "乙"], 最早=clock[0]-36000, 未开考={})
    monkeypatch.setattr(ops.board, "exam_queue", lambda _: queue)
    def result(at, **changes):
        return dict(出成绩时间=ops.board.japan(at, "%FT%T+09:00"), 结论="停", 成绩=0, 开考=True) | changes
    path = root/"ops/research/登记.json"
    ledger = json.loads(path.read_bytes())
    ledger["开发"] = dict(旧=result(clock[0]-21600), 未考=result(clock[0], 开考=False))
    put(path, ledger)
    summary = "正在考 开盘反转，最近成绩 " + ops.board.japan(clock[0]-21600, "%m-%d %H:%M") + "，排队 2 道"
    assert summary in page()
    def alarm():
        return ops.board.exams(root/"策略库", ())[1]
    assert not alarm()
    clock[0] += 1
    put(path, ledger)
    assert "仍在计算" in alarm()[0]
    queue["在考"].clear()
    assert "有题排队" in alarm()[0]
    queue.update(排队=[], 未开考={"丙":"缺成交量"})
    assert "缺成交量" in alarm()[0]
    report = root/"策略库/开考/第一批/成绩.json"
    for bad in (result(clock[0]+1), result(clock[0], 成绩=None), result(clock[0], 结论="样本不足"), result(clock[0], 成绩=False)):
        put(report, dict(丙=bad))
        assert alarm()
    put(report, dict(丙=result(clock[0], 结论="样本不足", 笔数=82, 每笔净基点=-63.77, 净t=-1.91)))
    assert not alarm()
    report.unlink()
    ledger["开发"]["乙"] = dict(开考=True, 结论="样本不足", 出成绩时间=ops.board.japan(clock[0], "%FT%T+09:00"),
                                开发测算=dict(成绩=-1, 笔数=82, 净基点=-63.77, 净t=-1.91))
    put(path, ledger)
    assert not alarm()
    put(path, dict(ledger, 开发={}))
    put(report, dict(丙=result(clock[0], 成绩=-1.2)))
    assert not alarm()
    assert "最近成绩 " + ops.board.japan(clock[0], "%m-%d %H:%M") + "，排队 0 道" in page()


def test_first_exam_timeout(screen_site, monkeypatch):
    root, _, clock, *_ = screen_site
    queue = dict(最早=clock[0]-21600, 排队=["甲"])
    monkeypatch.setattr(ops.board, "exam_queue", lambda _: queue)
    assert not ops.board.exams(root/"策略库", ())[1]
    clock[0] += 1
    assert "开考停了" in ops.board.exams(root/"策略库", ())[1][0]


def test_ledger_receipt_time(screen_site):
    root, state, clock, put, nav, page = screen_site
    nav(1)
    lib = root/"策略库"
    now = clock[0]
    sample = dict(笔数=133, 每笔净基点=-157.51, 净t=-14.16)
    ledger = root/"ops/research/登记.json"
    put(ledger, dict(开发={"甲":dict(日期=ops.board.japan(now), 开考=True, 成绩="133 笔，净 t -14.16", 结论="停", **sample)}))
    assert "未记时分" in page()
    put(lib/"验收/甲/开发结果.json", dict(结论="停", 主样本=sample), now-21601)
    put(lib/"验收/乙/开发结果.json", dict(结论="停", 主样本=sample | {"笔数":134}))
    assert "最近成绩 " + ops.board.japan(now-21601, "%m-%d %H:%M") in page()
    ops.backup.watch(root, state)
    assert "开考停了" in page().splitlines()[0]


def test_exam_reserve_not_an_old_missing_reason(screen_site, monkeypatch):
    root, state, clock, put, nav, page = screen_site
    nav(1)
    info = dict(在考=[], 排队=[], 备用=["甲", "乙"], 未开考={"旧题":"独立日不足40"}, 最早=clock[0]-21601)
    monkeypatch.setattr(ops.board, "exam_queue", lambda _: info)
    assert "排队 0 道，备用 2 道" in page()
    ops.backup.watch(root, state)
    header = page().splitlines()[0]
    assert "开考停了" in header and "备用未启动" in header and "独立日不足40" not in header
    info.update(在考=["甲"], 排队=["乙"], 备用=[])
    text = page()
    assert "正在考 甲" in text and "排队 1 道" in text and "备用 0 道" not in text


def test_completed_development_results_logged_once(screen_site):
    root, _, _, _, nav, page = screen_site
    nav(1)
    page()
    results = (
        "01:23 离线开发检验出成绩。周末配对297笔每笔净−16.59基点，收盘定权1030笔每笔净−35.19基点，均判停。两题事件日不足未开考。#761 40b7a21c 待审。",
        "复核26题，5题开考。升板、行使、WBETH、小时资金费均停，东证REIT仅82笔。币安首批费差459笔每笔净−24.56基点，停。#761 52cba319，#762 33560a79，均待独审。")
    for i, text in enumerate(results):
        assert add("进度", text, f"开发-{i}", root=root)
        assert not add("进度", text, f"开发-{i}", root=root)
        assert (root/"工作记录.md").read_text().count(text) == 1
    for text in ("两题事件日不足未开考。#761 40b7a21c 待审。", "开发检验还没出成绩", "4题开考，等待结论", "旧题已判停，不重考"):
        assert not add("进度", text, text, root=root)


def test_development_receipt_under_material(screen_site):
    root, _, clock, put, _, _ = screen_site
    lib = root/"策略库"
    at = clock[0]-21600
    row = dict(日期=ops.board.japan(at), 成绩=-.25, 结论="停")
    receipt = json.dumps({"甲":row})[1:-1]+",\n"
    path = lib/"新料/续料-1/开发/甲/每边16-a/考过.txt"
    put(path, receipt, at)
    def status():
        return ops.board.exams(lib, ())
    text, alarm = status()
    assert "最近成绩 " + ops.board.japan(at, "%m-%d %H:%M") in text and not alarm
    clock[0] += 1
    _, alarm = status()
    assert "开考停了" in alarm[0]
    # 补台账、复制原回执、改文件时间、拷贝旧日期、缓存和只取证都不延后提醒。
    put(root/"ops/research/登记.json", dict(开发={"甲":row}))
    put(lib/"新料/续料-2/开发/甲/每边16-a/考过.txt", receipt)
    put(lib/"新料/续料-3/开发/乙/每边16-a/考过.txt",
        json.dumps({"乙":row | {"日期":ops.board.japan(at-86400)}})[1:-1])
    put(lib/"新料/续料-3/开发/丙/每边16-a/考过.txt",
        json.dumps({"丙":row | {"开考":False}})[1:-1])
    put(lib/"新料/续料-3/缓存/开发/丁/每边16-a/考过.txt", receipt.replace("甲","丁"))
    put(lib/"新料/缓存/开发/戊/每边16-a/考过.txt", receipt.replace("甲","戊"))
    if hasattr(path.stat(), "st_birthtime"):
        os.utime(path, (clock[0],)*2)
    assert status() == (text, alarm)
    clock[0] += 120  # 跨日本零点才补账，沿用原题的首次成绩时刻。
    put(root/"ops/research/登记.json", dict(开发={"甲":row | {"日期":ops.board.japan(clock[0])}}))
    assert status() == (text, alarm)

def test_review_by_current_head(screen_site):
    _, state, clock, put, nav, page = screen_site
    nav(1)
    pending, assigned = state/"online/待审.json",state/"online/审者.json"
    put(state/"online/停派-御史", dict(until=clock[0]+7200, refused=True))
    put(state/"online/额度.json", dict(resetsAt=clock[0]+3600,status="rejected"))
    put(pending, [[str(i), "a"*40] for i in range(101,106)])
    put(assigned, {str(i):["a"*40, who] for i,who in enumerate(("claude","codex","yushi",None),101)}
        | {"105":["b"*40,"claude"],"106":["a"*40,"codex"]})
    text = page()
    for number, name in enumerate(("军师","大将军","御史","没人审","待核"),101):
        assert f"#{number} {name}" in text
    for who, delay in (("军师",3600), ("御史",7200)):
        assert who+" " + ops.board.japan(clock[0]+delay,"%m-%d %H:%M")+" 再看" in text
    assert "#106" not in text and "正在写 0 路" in text
    os.utime(assigned,(clock[0]-300,)*2)
    assert "#101 待核" in page()
    put(pending, [])
    assert "#101" not in page()


def test_live_research_roles(screen_site,monkeypatch):
    from ops.dispatch.__main__ import claim
    root, state, _, put, nav, page = screen_site
    nav(1)
    def ticket(n, client):
        return claim(state,("出题并开考","读",f"策略库/新料/续料-{n}/、策略库/开考/续料-{n}/","验"),client)
    monkeypatch.setattr(ops.board, "exam_queue", lambda _:dict(在考=["账期对冲","清算折价"]))
    put(root/"策略库/新料/续料-1/题意.json",dict(题意="月末归还，未核对文字",数据链接="https://test.invalid"))
    put(root/"策略库/开考/续料-2/登记.json",dict(题目={"账期对冲":{}}))
    with ticket(1,"yushi"),ticket(2,"codex"),ticket(3,"claude"):
        text = page()
    assert "御史正在找 月末归还" in text and "军师正在找 续料-3" in text
    assert "大将军正在考 账期对冲" in text and "开考程序正在考 清算折价" in text
    assert "未核对文字" not in text and "test.invalid" not in text
    assert "御史正在找" not in page()


@pytest.fixture
def lead_site(screen_site, monkeypatch):
    root, state, clock, put, nav, page = screen_site
    folder = root/"策略库/真钱"
    old = folder/"旧净值/20270102-原账户"
    born = 1798874527220
    clock[0] = born//1000 + 30
    # 原账户一笔已平。新库空，允许重用同一编号，不能因此吃掉旧凭据。
    t = sold("-.01")
    t, proof = later(t, split_fills(t), 1, hours=(born-START)//HOUR - 100)
    put(old/"trades.json", [t])
    put(old/"核对/receipt-1.json", proof)
    put(folder/"trades.json", [])
    raw, _, _ = post(test_book.ledger({}), [t], lambda n: proof)
    path = root/"ops/research/登记.json"
    put(path, json.dumps(dict(json.loads(raw), 独验={}), indent=2, ensure_ascii=False))
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: path.read_bytes())
    put(state/"看板日界.json", {"2027-01-01":dict(ms=1798815575726, born=START, equity="1000")})
    flows = [dict(ms=born-1000*i, amount="1500.00000000", id=str(i)) for i in (2, 1)]
    def update(**kw):
        nav(1, **(dict(born=born, shares="3000", value="1", wallet="3000", peak="1", ledger=flows) | kw))
    update()
    return folder, old, update, page, flows


def test_lead_board_separates_accounts(lead_site):
    folder, old, update, page, _ = lead_site
    raw = (old/"trades.json").read_bytes()
    text = page()
    assert "今天 +0.00 U" in text and "带单总共 +0.00 U" in text
    assert "原账户 1 笔 -0.01 U" in text and "两户合计 -0.01 U" in text
    assert "今天开仓成交 0 笔" in text and "季末待核" not in text
    assert "2026-12-31 季末，当季策略平仓 1 天，净收益 -0.01000000 USDT" in text
    assert raw == (old/"trades.json").read_bytes()
    # 同号新成交没有自己的凭据，不能让旧户的凭据顶替。
    (folder/"trades.json").write_text(json.dumps([sold("-.01") | {"trade_id":1}]))
    assert "带单总共 读不到" in page()


@pytest.mark.parametrize("missing", ["一笔转入", "旧凭据", "旧库"])
def test_lead_board_keeps_unknown_when_unproved(lead_site, missing):
    folder, old, update, page, flows = lead_site
    if missing == "一笔转入":
        update(ledger=flows[:1])
        assert "今天 读不到" in page()
    else:
        (old/("核对/receipt-1.json" if missing == "旧凭据" else "trades.json")).unlink()
        text = page()
        assert "季末待核" in text and "两户合计 -0.01" not in text


def test_lead_board_excludes_transfers_and_keeps_unknown_money_out(lead_site):
    _, _, update, page, flows = lead_site
    # 分润入现货，不得用未经核对的余额变化代替策略收益。
    extra = [*flows, dict(id="3", ms=1798874528000, amount="100")]
    update(ledger=extra, wallet="3100", shares="3100")
    assert "今天 +0.00 U" in page()
    update(ledger=extra, wallet="3101", shares="3100", value="3101/3100")
    text = page()
    assert "今天 读不到" in text and "带单总共 +0.00 U" in text


def test_lead_board_keeps_verified_quarter(lead_site):
    folder, old, _, page, _ = lead_site
    risk = old/"risk/季末-2026-12-31.json"
    risk.parent.mkdir()
    risk.write_text(json.dumps(dict(at=1798729143, peak="1", value=".99")))
    assert "离峰值回撤 1.0000%" in page()
    report = folder/"G1-2026-12-31.json"
    saved = report.read_bytes()
    risk.unlink()
    assert "离峰值回撤 1.0000%" in page()
    assert report.read_bytes() == saved
    report.write_bytes(saved.replace(b"1.0000%", b"2.0000%"))
    assert "2.0000%" not in page()


def test_lead_empty_book_does_not_fetch_old_fills(desk, capsys):
    run, trades, proofs, _, saved = desk
    trades.append(sold("-.01"))
    proofs[2] = split_fills(trades[0])
    assert run(capsys)[1] == ["2"]
    old = saved.parent/"旧净值/20270102-原账户"
    old.mkdir(parents=True)
    saved.rename(old/"核对")
    (saved.parent/"trades.json").rename(old/"trades.json")
    trades.clear()
    proofs.clear()
    out, keys = run(capsys)
    assert keys == ["2"] and "带单账户暂无平仓，原账户已核平" in out
    assert not saved.exists()


def test_lead_same_native_number_across_accounts(tmp_path, monkeypatch, desk, capsys):
    from ops import board
    run, trades, proofs, _, saved = desk
    folder = saved.parent
    # 先在原账入一笔 2 号，移库后新户也从同一个 2 号读回。
    old = sold("-.01")
    trades.append(old)
    proofs[2] = split_fills(old)
    assert run(capsys)[1] == ["2"]
    archived = folder/board.ARCHIVE
    archived.mkdir(parents=True)
    saved.rename(archived/"核对")
    (folder/"trades.json").rename(archived/"trades.json")
    prior = (archived/"核对/receipt-2.json").read_bytes()
    current, proofs[2] = later(old, proofs[2], 2, hours=1097*24)
    trades[:] = [current]
    monkeypatch.setattr(time, "time", lambda: current["close_timestamp"]/1000 + 1)
    out, keys = run(capsys)
    assert keys == ["2"] and "其中 1 笔今日平仓" in out
    assert (saved/"receipt-2.json").read_bytes() != prior
    monkeypatch.setattr(time, "time", lambda: current["close_timestamp"]/1000 + 86400)
    proofs.clear()
    assert run(capsys)[1] == ["2", "2"]
    raw = (tmp_path/"book/ops/research/登记.json").read_bytes()
    assert list(json.loads(raw)["真钱"]) == ["20240101-样本-2", "20270102-样本-2"]
    out, keys = run(capsys)
    assert keys == ["2", "2"] and "新增 0 条" in out and "待提 PR" not in out
    assert (archived/"核对/receipt-2.json").read_bytes() == prior
    # 再过新户的第一个季末，不能重复计算上个账户的那笔。
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: raw)
    os.utime(folder/"trades.json", (1806591660,)*2)
    result = board.quarter(folder.parents[1], tmp_path, raw, time.strptime("2027-04-01", "%Y-%m-%d"))
    assert "2027-03-31 季末，当季策略平仓 1 天，净收益 -0.01000000 USDT" in result


def test_lead_preserves_decimal_text(lead_site):
    from ops import board
    folder, _, _, _, _ = lead_site
    raw = (folder.parents[1]/"ops/research/登记.json").read_text()
    raw = raw.replace('": -0.01,', '":  -0.010000000000000000000,').replace('"独验": {}', '"独验": {}, "注": 0.123456789123456789')
    old = sold("-.01")
    t, proof = later(old, split_fills(old), 2, hours=1097*24)
    checked, _, _ = board.post_account(folder, raw, [t], lambda n: proof, require_all=True)
    assert "-0.010000000000000000000," in checked and '"注": 0.123456789123456789' in checked
    assert board.post_account(folder, checked, [t], lambda n: proof, require_all=True)[0] == checked
    with pytest.raises(ValueError, match="已记交易净额"):
        board.post_account(folder, checked.replace('"净额": -0.01,', '"净额": -0.010000000000000000001,'), [t], lambda n: proof, require_all=True)


def test_lead_reads_initial_deposits(lead_site):
    _, _, update, page, flows = lead_site
    flows[0]["amount"] = "1000"
    update(ledger=[*flows, dict(ms=1798874528000, id="3", amount="7500")], wallet="10000", shares="10000")
    text = page()
    assert "今天 +0.00 U" in text and "带单总共 +0.00 U" in text
