import asyncio, decimal, fcntl, hashlib, json, os, pytest, shutil, signal, subprocess, time, ops.backup, ops.launchd.liquidations as liquidations
from pathlib import Path
from types import SimpleNamespace as Space
from concurrent.futures import ThreadPoolExecutor
from ops.board import add, daily, liquidation_summary, today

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

@pytest.mark.parametrize("broken", ["120\n", "120,119\n", "坏,在\n", "NaN,在\n", "1e99,在\n"])
def test_liquidation_gaps(tmp_path, monkeypatch, broken):
    # 夹在正中的残行不能把四分钟的断档拆成两段各 120 秒。跨文件和最后一条到现在都要报。
    monkeypatch.setattr(time, "time", lambda: 480)
    folder = tmp_path/"明山数据/okx"
    folder.mkdir(parents=True)
    (folder/"01.csv").write_text("0,在\n" + broken)
    (folder/"02.csv").write_text("240,239,X-USDT-SWAP,空,,1\n360,在")
    assert "okx 近两天 1 条，01-01 09:00 断 4 分、01-01 09:04 断 4 分" in liquidation_summary(tmp_path/"看板")

@pytest.mark.parametrize("source,message", [
    ("binance", dict(stream="!forceOrder@arr", data=dict(o=dict(s="XUSDT", T=119932, S="SELL", ap="0.00000001", z="2")))),
    ("bybit", dict(topic="allLiquidation.XUSDT", data=[dict(s="XUSDT", T=119982, S="Sell", p="3.2", v="1")])),
    ("okx", dict(arg=dict(channel="liquidation-orders"), data=[dict(instId="X-USDT-SWAP", details=[
        dict(ts="119022", side="buy", sz="3", bkPx="0.1")])])),
])
def test_liquidation_fields(tmp_path, monkeypatch, source, message):
    monkeypatch.setattr(time, "time", lambda: 240)
    monkeypatch.setattr(liquidations, "ROOT", tmp_path/"明山数据")
    # 用录制器写三家的成交，含科学计数法和 OKX 暂缺面值时的空金额。
    fields, = liquidations.rows(message)
    liquidations.put(source, 0, "在")
    liquidations.put(source, 120, *fields)
    liquidations.put(source, 240, "在")
    assert f"{source} 近两天 1 条，没断" in liquidation_summary(tmp_path/"看板")

    path, = (liquidations.ROOT/source).glob("*.csv")
    broken = ["120,,,,,", "120,NaN,XUSDT,多,1,1", "120,119,,多,1,1", "120,119,XUSDT,?,1,1",
              "120,119,XUSDT,多,坏,1", "120,119,XUSDT,多,1,"]
    if source != "okx": broken.append("120,119,XUSDT,多,,1")
    for row in broken:
        path.write_text(f"0,在\n{row}\n240,在\n")
        assert f"{source} 近两天 0 条，01-01 09:00 断 4 分" in liquidation_summary(tmp_path/"看板"), row

def test_liquidation_tail(tmp_path, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: 240)
    path = tmp_path/"明山数据/binance/01.csv"
    path.parent.mkdir(parents=True)
    beat = "120,在\n".encode()
    for partial in (beat[:-2], beat[:-1]):  # 半个字、还没换行
        path.write_bytes(partial)
        assert "binance 近两天 0 条，没数据" in liquidation_summary(tmp_path/"看板")
    path.write_bytes(beat)
    assert "binance 近两天 0 条，没断" in liquidation_summary(tmp_path/"看板")

@pytest.mark.parametrize("fine", [
    # 连跑五轮，看板只留一行
    lambda root,patch: (root/"ops").symlink_to(Path("ops").resolve()) or (root/"明山看板.md").write_text("## 今天\n强平数据 旧\n")
        and [daily(root,root) for _ in range(5)] and (root/"明山看板.md").read_text().count("\n强平数据") == 1,
    # 一条记录都没有，不能写没断
    lambda root,patch: "没断" not in liquidation_summary(root),
    # Bybit 清单为空就报错退出，不去连币安
    lambda root,patch: patch.setattr(liquidations,"get",lambda *a,**k:{"result":{"list":[]}}) or pytest.raises(ValueError,liquidations.topics),
    # 已订一个，补三百零一个。再刷同一份清单不多发。每批有自己的确认号。
    lambda root,patch: list(liquidations.subscriptions(known := {"old"}, ["old", *[f"S{i:03}" for i in range(301)]])) == [
        dict(op="subscribe", req_id="1", args=[f"S{i:03}" for i in range(300)]),
        dict(op="subscribe", req_id="301", args=["S300"])]
        and not list(liquidations.subscriptions(known, ["old", *[f"S{i:03}" for i in range(301)]])),
    lambda root,patch: list(liquidations.rows(dict(topic="allLiquidation.XUSDT", data=[
        dict(s="XUSDT", T=123000, S="Buy", p="0.0001", v="3")]))) == [(123, "XUSDT", "多", decimal.Decimal("0.0003"), "0.0001")],
    lambda root,patch: list(liquidations.rows(dict(stream="!forceOrder@arr", data=dict(o=
        dict(s="XUSDT", T=123000, S="SELL", ap="0.0001", z="3"))))) == [(123, "XUSDT", "多", decimal.Decimal("0.0003"), "0.0001")],
    # OKX 是张数，乘面值。没取到面值的金额空着，币本位的不收，订阅回执不当成交
    lambda root,patch: list(liquidations.rows(dict(arg=(arg := dict(channel="liquidation-orders", instType="SWAP")), data=[dict(instId=f"{coin}-SWAP", details=[
        dict(ts="123000", side=side, sz="3", bkPx="0.0001")]) for coin, side in (("X-USDT","sell"),("NEW-USDT","buy"),("X-USD","buy"))]), {"X-USDT-SWAP": decimal.Decimal("0.01")})) == [
        (123, "X-USDT-SWAP", "多", decimal.Decimal("0.000003"), "0.0001"), (123, "NEW-USDT-SWAP", "空", "", "0.0001")]
        and not list(liquidations.rows(dict(event="subscribe", arg=arg), {})),
    lambda root,patch: patch.setattr(liquidations,"get",lambda *a,**k:{"data":[]}) or pytest.raises(ValueError,liquidations.faces),
], ids=["one-line","no-data","empty-list","refresh","bybit-small","binance-small","okx-face","okx-empty"])
def test_liquidations(tmp_path,monkeypatch,fine):
    assert fine(tmp_path,monkeypatch)

# 假 Bybit：每收一次包过 5 秒。silent 是第几条连接、从第几秒起不回音。
def bybit(monkeypatch, tmp_path, lists, until, silent=(None, 0)):
    clock, lines = [1000.0], []
    class Line:
        def __init__(self, *_, **__): self.sent, self.due = [], []; lines.append(self)
        async def __aenter__(self): return self
        async def __aexit__(self, *_): pass
        async def send(self, text):
            m = json.loads(text)
            if m["op"] == "subscribe": self.sent.append(m["args"])
            self.due.append(json.dumps(dict(op="subscribe", success=True, req_id=m["req_id"]) if m["op"] == "subscribe" else dict(ret_msg="pong")))
        async def recv(self):
            await asyncio.sleep(.001)
            if lines.index(self) == 0: clock[0] += 5
            if clock[0] >= 1000 + until: raise EOFError
            if not self.due or lines.index(self) == silent[0] and clock[0] >= 1000 + silent[1]: raise asyncio.TimeoutError
            return self.due.pop(0)
    monkeypatch.setattr("websockets.asyncio.client.connect", Line)
    monkeypatch.setattr(liquidations, "ROOT", tmp_path)
    monkeypatch.setattr(liquidations, "topics", lambda: lists.pop(0) if len(lists) > 1 else lists[0])
    monkeypatch.setattr(liquidations, "time", Space(monotonic=lambda: clock[0], time=lambda: clock[0], strftime=time.strftime, gmtime=time.gmtime))
    with pytest.raises(ExceptionGroup) as caught: asyncio.run(liquidations.collect("bybit"))
    beats = [float(row.split(",")[0]) - 1000 for f in (tmp_path/"bybit").glob("*.csv") for row in f.read_text().splitlines()]
    return [[topic for batch in line.sent for topic in batch] for line in lines], beats, caught.value.exceptions

NAMES = [f"allLiquidation.COIN{i:04}USDT" for i in range(840)]
def test_bybit_uses_two_lines(tmp_path, monkeypatch):
    # 装满一条再开一条，每条不过 18,000 字符，一个不漏不重。新上的币归最后一条，照样算进去。都有回音才写「在」。
    lines, beats, _ = bybit(monkeypatch, tmp_path, [NAMES, ["allLiquidation.ANEWUSDT", *NAMES]], 400)
    assert len(lines) == 2 and all(len(json.dumps(line)) <= 18000 for line in lines) and lines[1][-1] == "allLiquidation.ANEWUSDT"
    assert sorted(lines[0] + lines[1]) == ["allLiquidation.ANEWUSDT", *NAMES] and max(b - a for a, b in zip(beats, beats[1:])) < 60 and beats[-1] > 330
    # 少的还是一条；最后一条也装不下了，退出重起，重起会多开一条。
    assert len(liquidations.split(NAMES[:300])) == 1 and len(liquidations.split([*NAMES, *(n + "X" for n in NAMES)])) == 3
    *_, why = bybit(monkeypatch, tmp_path/"满", [NAMES, [*NAMES, *(n + "X" for n in NAMES)]], 400)
    assert [type(e) for e in why] == [RuntimeError]

@pytest.mark.parametrize("dead", [0, 1])
def test_bybit_one_line_silent(tmp_path, monkeypatch, dead):
    # 一条没了回音，另一条好好的：不到半分钟就不再写「在」，45 秒后整个退出，由 launchd 重起。
    _, beats, why = bybit(monkeypatch, tmp_path, [NAMES], 900, (dead, 200))
    assert 150 < beats[-1] < 230 and [type(e) for e in why] == [TimeoutError]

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

def deals(*ids, closed={}):
    # 原生成交记录只留用到的几格，负数是还开着的，closed 是哪几笔带平仓时刻。
    return {"trades.json":json.dumps([dict(trade_id=abs(i),is_open=i<0,close_timestamp=closed.get(i)) for i in ids])}

def test_slow_link_still_lands(tmp_path, monkeypatch):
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
    ops.backup.backup(tmp_path)
    assert json.loads((tmp_path/"halt-backup-v5/journal.ndjson").read_text())["state"]["sequence"] == 2 and (tmp_path/"halt-backup-v5/halt").exists()
    assert (tmp_path/"策略库/真钱/trades.json").exists() and (tmp_path/"策略库/真钱/risk/replay-1.json").exists()

HALT = {"events/a.json":'{"id":"a","kind":"halt","ts":100}', "halt":"locked"}
NEW = {f"events/{kind}-1.json":json.dumps(dict(id=kind+"-1",kind=kind,ts=100)) for kind in ("deploy","replay","size","stuck")} | {
    "events/x.json":'{"id":"y","kind":"size","ts":100}', "events/z.json":"{坏}"}

@pytest.fixture
def backup_files(tmp_path, monkeypatch):
    far, peer, cash, wake, board = (tmp_path/name for name in ("far/risk","halt-backup-v5","策略库/真钱","wake","明山看板.md"))
    (far/"events").mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps({"root":str(tmp_path)}))
    monkeypatch.setattr(subprocess, "run", sftp)
    monkeypatch.setattr(ops.backup, "watch", lambda *_: None)
    return far, peer, cash, wake, board

def test_replay_reads_history_once(tmp_path, monkeypatch, backup_files):
    far, _, _, wake, board = backup_files
    offline, archive = tmp_path/"offline-events", tmp_path/"明山看板归档"
    offline.mkdir()
    archive.mkdir()
    for i in range(12):
        folder = offline if i % 2 else far/"events"
        (folder/f"{i}.json").write_text(json.dumps(dict(id=str(i), kind="size", ts=i)))
    (offline/"fix.json").write_bytes(b'{\xff}')
    (far/"events/bad.json").write_bytes(b'{\xff}')  # 每轮都会重传的坏件
    ops.backup.main(tmp_path)
    lines = [line for line in board.read_text().splitlines(True) if "<!--" in line]
    assert len(lines) == 14
    for i in range(3): (archive/f"{i}.md").write_text("".join(lines[i:-1:3]))
    board.write_text("# 明山看板\n" + lines[-1])

    # 待核报过，正本仍要报。两处同编号不同类型，仍只认先到的本机通知。
    (offline/"fix.json").write_text('{"id":"fix","kind":"first_fill","ts":101}')
    (far/"events/fix.json").write_text('{"id":"fix","kind":"deploy","ts":102}')
    (far/"events/a.json").write_text(HALT["events/a.json"])
    read, pages = Path.read_text, []
    def counted(path, *args, **kwargs):
        if path == board or path.parent == archive: pages.append(path)
        return read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", counted)
    wake.unlink()
    ops.backup.main(tmp_path)
    text = read(board)
    assert wake.exists() and text.count("<!--") == 3 and "首笔成交待核验" in text and "账户全停" in text
    assert len(pages) <= 4 * 3  # 首页和三份归档预读一遍，两条新报各在锁内复核一遍
    pages.clear()
    wake.unlink()
    ops.backup.main(tmp_path)
    assert len(pages) <= 4 and not wake.exists() and read(board) == text

def test_backup_while_board_locked(tmp_path, monkeypatch, backup_files):
    far, peer, cash, wake, board = backup_files
    # 写板限时缩到 0.1 秒；没设限时的地方卡住，一秒后直接判失败。
    class Alarm(BaseException): pass
    def expired(*_): raise Alarm
    def arm(seconds=0):
        old = signal.signal(signal.SIGALRM, expired if seconds else lambda *_: pytest.fail("卡在写板限时之外"))
        signal.setitimer(signal.ITIMER_REAL, seconds / 10 or 1)
        return old
    def run_locked():
        wake.unlink(missing_ok=True)
        old = arm()
        try: ops.backup.main(tmp_path, 1)
        except Alarm: pass
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old)

    with (tmp_path/".board.lock").open("ab") as lock, monkeypatch.context() as patch:
        patch.setattr(signal, "alarm", arm)
        fcntl.flock(lock, fcntl.LOCK_EX)
        locks, bad = HALT | {"continuity":"gap"}, "events/size-1.json"
        for name, text in locks.items(): (far/name).write_text(text)
        # 第二轮账倒退，又来了离线事件和坏编码。第三轮账接上，坏件也换成同名正本。
        for n, (sent, kept) in enumerate(((2, 2), (1, 2), (3, 3)), 1):
            if n == 2:
                for name in locks: (far/name).unlink()
                (tmp_path/"offline-events").mkdir()
                (tmp_path/"offline-events/b.json").write_text('{"id":"b","kind":"first_fill","ts":101}')
                (far/bad).write_bytes(b'{\xff}')
            if n == 3: (far/bad).write_text(NEW[bad])
            trades = deals(*range(1, n+1))
            for name, text in (ledger(sent)|trades).items(): (far/name).write_text(text)
            run_locked()
            assert not board.exists() and wake.exists()
            assert (cash/"trades.json").read_text() == trades["trades.json"]
            for name, text in (locks|ledger(kept)).items(): assert (peer/name).read_text() == text
        assert (peer/bad).read_text() == NEW[bad] and any(f.read_bytes() == b'{\xff}' for f in (peer/"events").iterdir())
    far.rename(tmp_path/"断线")  # 补报只靠已经收到的副本
    wake.unlink()
    ops.backup.main(tmp_path)
    text = board.read_text()
    said = ("账户全停","首笔成交待核验","全停异机快照未确认","全停提醒待核","实开数量和应开不符")
    assert wake.exists() and text.count("<!--") == len(said) and all(text.partition("\n")[2].count(s) == 1 for s in said)
    wake.unlink()
    ops.backup.main(tmp_path)
    assert not wake.exists() and board.read_text() == text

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
      (deals(1,2,-3), HALT|ledger(5)|deals(1,2,-3), True), (deals(1,2), HALT|ledger(5)|deals(1,2), False)], ["账户全停"]),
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
def test_partial_sync_and_replay(tmp_path,backup_files,passes,said):
    far, peer, cash, wake, board = backup_files
    for sent, has, woken, *age in passes:
        for name, text in sent.items():
            (far/name).write_text(text)
            os.utime(far/name,(time.time()-sum(age),)*2)
        wake.unlink(missing_ok=True)
        ops.backup.main(tmp_path)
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