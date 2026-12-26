import asyncio, decimal, fcntl, hashlib, json, os, pytest, shutil, signal, subprocess, sys, time, ops.backup, ops.launchd.liquidations as liquidations
from pathlib import Path
from types import SimpleNamespace as Space
from concurrent.futures import ThreadPoolExecutor
from ops.board import add, daily, liquidation_summary, today
from ops.risk.nav import encode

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
UNLOCK = '{"id":"u","kind":"unlock","ts":99}'
NEW = {f"events/{kind}-1.json":json.dumps(dict(id=kind+"-1",kind=kind,ts=100)) for kind in ("deploy","replay","size","stuck")}
BAD = {"events/x.json":'{"id":"y","kind":"size","ts":100}', "events/z.json":"{坏}",
       "events/u.json":'{"id":"u","kind":"unlock"}', "events/n.json":'{"id":"n","kind":"halt","ts":null}'}

@pytest.fixture
def backup_files(tmp_path, monkeypatch):
    far, peer, cash, wake, board = (tmp_path/name for name in ("far/risk","halt-backup-v5","策略库/真钱","wake","明山看板.md"))
    (far/"events").mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps({"root":str(tmp_path)}))
    monkeypatch.setattr(ops.backup, "subprocess", Space(run=sftp, TimeoutExpired=subprocess.TimeoutExpired))
    return far, peer, cash, wake, board

@pytest.mark.parametrize("damage", ["坏", "丢", "旧版", "回执", "目录"])
def test_historical_unlock(tmp_path, backup_files, monkeypatch, damage):
    # 解锁时有无旧账都一样。提醒可补收，旧的解除不能再用。
    far, peer, _, _, board = backup_files
    if damage == "目录":
        peer.mkdir()
        for name, text in (ledger(2)|{"halt":"旧锁"}).items(): (peer/name).write_text(text)
    (far/"events/u.json").write_text(UNLOCK)
    if damage not in ("回执", "目录"): ops.backup.backup(tmp_path)
    current = ledger(20)|{"halt":"新锁"}
    for name, text in current.items(): (far/name).write_text(text)
    replace = ops.backup.replace_file
    def refused(path, data):
        if damage == "回执" and path.name == "u.used" or damage == "目录" and path.parent == peer/"events":
            raise PermissionError
        replace(path, data)
    with monkeypatch.context() as m:
        m.setattr(ops.backup, "replace_file", refused)
        ops.backup.backup(tmp_path)
    assert (peer/"journal.ndjson").read_text() == current["journal.ndjson"] and (peer/"halt").read_text() == "新锁"
    saved = peer/"events/u.json"
    if damage == "旧版": saved.with_suffix(".used").unlink(missing_ok=True)
    if damage == "丢": saved.unlink()
    if damage in ("坏", "旧版"): saved.write_text("{")
    (far/"halt").unlink()
    for name, text in ledger(11, locked=False, peak="1").items(): (far/name).write_text(text)
    ops.backup.backup(tmp_path)
    assert (peer/"journal.ndjson").read_text() == current["journal.ndjson"] and (peer/"halt").read_text() == "新锁"
    assert saved.read_text() == UNLOCK and "全停异机快照未确认" in board.read_text()
    if damage == "目录": assert (peer/"halt.u").read_text() == "旧锁"


@pytest.mark.parametrize("target,title", [("events/a.json","账户全停"), ("halt","全停锁备份未确认"), ("continuity","断档锁备份未确认")])
def test_backup_write_failure(tmp_path, monkeypatch, backup_files, target, title):
    far, peer, _, wake, board = backup_files
    for name, text in (ledger(2)|{target:HALT.get(target,"锁")}).items(): (far/name).write_text(text)
    replace = ops.backup.replace_file
    def refused(path, data):
        if path == peer/target: raise PermissionError
        replace(path, data)
    with monkeypatch.context() as m:
        m.setattr(ops.backup, "replace_file", refused)
        ops.backup.backup(tmp_path)
    assert (peer/"journal.ndjson").exists() and wake.exists() and title in board.read_text()
    wake.unlink()
    ops.backup.backup(tmp_path)
    assert (peer/target).read_bytes() == (far/target).read_bytes() and not wake.exists()


@pytest.mark.parametrize("lock", ["halt", "continuity"])
def test_unlock_retry(tmp_path, monkeypatch, backup_files, lock):
    far, peer, cash, _, board = backup_files
    old = ledger(2, locked=lock=="halt")|{lock:"旧锁"}
    for name, text in (old|{"events/u.json":UNLOCK[:-1]}).items(): (far/name).write_text(text)
    ops.backup.backup(tmp_path)
    (far/lock).unlink()
    for name, text in (ledger(3, locked=False)|deals(1)|{"events/u.json":UNLOCK}).items(): (far/name).write_text(text)
    rename = Path.rename
    def interrupted(path, dest):
        if path == peer/".tip": raise OSError
        return rename(path, dest)
    with monkeypatch.context() as m:
        m.setattr(Path, "rename", interrupted)
        ops.backup.backup(tmp_path)
    assert (cash/"trades.json").exists() and (peer/lock).exists()
    if lock == "continuity":  # 已收新账，只归档还没换掉的旧锁。
        old = {lock: "旧锁"}
        for name, text in ledger(3, locked=False).items():
            assert (peer/name).read_text() == text
            (far/name).unlink()
    ops.backup.backup(tmp_path)
    assert not (peer/lock).exists() and "全停或断档已解除" in board.read_text()
    if lock == "continuity": assert all((peer/k).read_text() == v for k,v in ledger(3, locked=False).items())
    assert all((peer/(name+".u")).read_text() == text for name, text in old.items())


@pytest.mark.parametrize("broken", ["冲突", "读件", "改名"])
def test_pending_alert(tmp_path, monkeypatch, backup_files, broken):
    far, peer, _, wake, board = backup_files
    events = peer/"events"
    events.mkdir(parents=True)
    def fail(path, *_): raise PermissionError
    if broken == "冲突":
        for name, text in ledger(2).items(): (peer/name).write_text(text)
        replace = ops.backup.replace_file
        monkeypatch.setattr(ops.backup, "replace_file", lambda p,t: (fail if p.suffix == ".clash" else replace)(p,t))
        title = "全停异机快照未确认"
    else:
        queued = events/"a.json"
        queued.write_text("{" if broken == "改名" else HALT["events/a.json"])
        method = "read_bytes" if broken == "读件" else "replace"
        original = getattr(Path, method)
        monkeypatch.setattr(Path, method, lambda p,*a: (fail if p == queued else original)(p,*a))
        title = "全停提醒待核"
    for seq in (1, 3):
        wake.unlink(missing_ok=True)
        for name, text in ledger(seq).items(): (far/name).write_text(text)
        ops.backup.backup(tmp_path)
        assert wake.exists() == (seq == 1) and board.read_text().partition("\n")[2].count(title) == 1
    assert (peer/"journal.ndjson").read_text() == ledger(3)["journal.ndjson"]


def test_interrupted_replay(tmp_path, monkeypatch, backup_files):
    far, peer, _, wake, board = backup_files
    key = "replay-2026-12-26"
    row = dict(pair="A/B", tag="demo", over=False, open="2026-12-26", close=None, want_close=None, want=1.5, got=0, delay=None, diff="该开没开")
    event = dict(id=key, ts=100, kind="replay", side="", quantity="", symbol="", rows=[row]*159+[row.copy()],
                 reason="不符 160 笔，收线后超过 30 秒才发单 0 笔")
    event["rows"][-1]["tag"] += "x" * (32767 - encode(event).index(b"}]"))
    raw, dest = encode(event), peer/f"events/{key}.json"
    assert len(raw) == 32801 and raw[32767:32769] == b"}]"
    def cut(cmd, cwd, timeout, **_):
        (Path(cwd)/dest.name).write_bytes(raw[:32768])
        raise subprocess.TimeoutExpired(cmd, timeout)
    with monkeypatch.context() as m:
        m.setattr(ops.backup.subprocess, "run", cut)
        ops.backup.backup(tmp_path)
    assert not dest.exists() and dest.with_suffix(".bad").read_bytes() == raw[:32768]
    assert "全停提醒待核" in board.read_text()
    wake.unlink()
    with monkeypatch.context() as m:
        m.setattr(fcntl, "flock", lambda *_: pytest.fail("已报坏件又等看板锁"))
        ops.backup.backup(tmp_path)
        dest.with_suffix(".bad").rename(dest)  # 旧版曾把同一坏件留作正本
        ops.backup.backup(tmp_path)
    (far/"events"/dest.name).write_bytes(raw)
    ops.backup.backup(tmp_path)
    assert dest.read_bytes() == raw and wake.exists() and "实盘和回测不符" in board.read_text()

@pytest.mark.parametrize("broken", ["halt", "archive", "journal", "event"])
def test_backup_isolates_failure(tmp_path, backup_files, broken):
    far, peer, cash, _, board = backup_files
    (peer/"events").mkdir(parents=True)
    (peer/"events/a.json").write_text(HALT["events/a.json"])  # 上轮已收未报
    for name, text in (ledger(2)|deals(1)|{"continuity":"锁"}).items(): (far/name).write_text(text)
    if broken == "halt": (far/"halt").write_bytes(b"\xff")
    if broken == "journal": (far/"journal.ndjson").write_text("null\n")
    if broken == "event": (peer/"events/b.json").mkdir()
    if broken == "archive":
        (peer/"halt").write_text("旧锁")
        (peer/"halt.u").mkdir()
        (far/"events/u.json").write_text(UNLOCK)
    ops.backup.backup(tmp_path)
    assert (peer/"continuity").read_text() == "锁" and (cash/"trades.json").read_text() == deals(1)["trades.json"]
    if broken == "halt": assert (peer/"halt").read_bytes() == b"\xff"
    if broken != "journal": assert (peer/"journal.ndjson").read_text() == ledger(2)["journal.ndjson"]
    if broken == "archive": assert (peer/"halt").read_text() == "旧锁" and not (peer/"events/u.json").exists()
    assert "账户全停" in board.read_text()

def test_clash_after_reread(tmp_path, backup_files):
    far, peer, _, _, board = backup_files
    second = ledger(2)
    third = ledger(3, prev=second[".tip"], peak="1")
    for name, text in second.items(): (far/name).write_text(text)
    ops.backup.backup(tmp_path)
    for name, text in {"journal.ndjson":third["journal.ndjson"], "next":third["journal.ndjson"], "next.tip":third[".tip"]}.items():
        (far/name).write_text(text)
    ops.backup.backup(tmp_path)
    clash, = (peer/"events").glob("mirror-*.clash")
    assert clash.read_text() == third[".tip"] and "全停异机快照未确认" in board.read_text()
    for name, text in second.items(): assert (peer/name).read_text() == text

def test_replay_reads_history_once(tmp_path, monkeypatch, backup_files):
    far, peer, _, wake, board = backup_files
    events, archive = peer/"events", tmp_path/"明山看板归档"
    events.mkdir(parents=True)
    archive.mkdir()
    for i in range(4000):
        (events/f"{i}.json").write_text(json.dumps(dict(id=str(i), kind="size", ts=i)))
        with (archive/f"{i%500}.md").open("a") as page:
            page.write(f"<!-- {hashlib.sha256(f'risk-{i}'.encode()).hexdigest()} -->\n")
    (far/"events/a.json").write_text(HALT["events/a.json"])
    read = Path.read_text
    def counted(path, *args, **kwargs):
        if path.parent == archive and next(budget, None) is None: pytest.fail("旧事件反复重读归档")
        return read(path, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", counted)
    for pages, first in ((1000, True), (500, False)):  # 每轮预读一次，只有新全停再在锁内核一次。
        budget = iter(range(pages))
        wake.unlink(missing_ok=True)
        ops.backup.backup(tmp_path)
        assert wake.exists() == first and (text := board.read_text()).count("<!--") == 1 and "账户全停" in text

@pytest.mark.parametrize("blocked", [False, True])
def test_backup_while_board_locked(tmp_path, backup_files, blocked):
    far, peer, cash, wake, board = backup_files
    # 子进程只用假传输。核对总闹钟后省掉 45 秒等待，实际等锁到 SIGALRM。
    code = """import runpy, signal, sys, ops.backup as b
from pathlib import Path
sftp = runpy.run_path("tests/test_board.py")["sftp"]
def transfer(*args, **kwargs):
    left = signal.alarm(1)
    assert 45 <= left <= 46
    sftp(*args, **kwargs)
b.subprocess.run = transfer
if sys.argv[2] == "True":
    save = b.replace_file
    def refused(path, data):
        if path.parent.name == "events": raise PermissionError
        save(path, data)
    b.replace_file = refused
b.main(Path(sys.argv[1]), 1)
"""
    for name, text in HALT.items(): (far/name).write_text(text)
    with (tmp_path/".board.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for n, seq in enumerate((2, 1), 1):  # 第二轮账倒退，同时收到坏件的同名正本。
            (far/"events/size-1.json").write_bytes(b'{\xff}' if n == 1 else NEW["events/size-1.json"].encode())
            trades = deals(*range(1, n+1))
            for name, text in (ledger(seq)|trades).items(): (far/name).write_text(text)
            if blocked and n == 2: (far/"events/a.json").unlink()
            run = subprocess.run([sys.executable, "-B", "-c", code, tmp_path, str(blocked)], cwd=Path(__file__).parents[1], timeout=6)
            assert run.returncode == -signal.SIGALRM and not board.exists()
            assert (cash/"trades.json").read_text() == trades["trades.json"]
            for name, text in (({"halt":"locked"} if blocked else HALT)|ledger(2)).items(): assert (peer/name).read_text() == text
    far.rename(tmp_path/"断线")
    if blocked:
        far.mkdir()
        for name, text in ledger(3).items(): (far/name).write_text(text)
    for first in (True, False):
        wake.unlink()
        ops.backup.backup(tmp_path)
        body = board.read_text().partition("\n")[2]
        assert wake.exists() == first and body.count("<!--") == 4
        if blocked and first:  # 目录恢复后补来原件，不能再报同一条。
            assert not (tmp_path/"backup-alerts.json").exists()
            (far/"events").mkdir()
            for name, text in (HALT|{"events/size-1.json":NEW["events/size-1.json"]}).items(): (far/name).write_text(text)
        assert all(body.count(t) == 1 for t in ("账户全停","全停异机快照未确认","全停提醒待核","实开数量和应开不符"))

# 一趟三格：丞相上换了哪几份，这边该有哪几份，叫没叫醒大将军。第四格是导出过了几秒，不写就是刚导出。每条最后是看板该报的。
@pytest.mark.parametrize("passes,said", [
    # 净值账传到一半断线：锁和提醒照收，成交没到不另报。一样的再来一趟，不再叫。
    ([(HALT|{"journal.ndjson":"{…"}|deals(1), HALT, True), ({}, HALT, False)], ["账户全停"]),
    # 断线间明山解过锁、随后又全停。旧账留底，本次重新收到的锁不能被旧解锁事件带走。
    ([(HALT|ledger(2)|deals(1), HALT|ledger(2)|deals(1), True),
      ({"events/u.json":UNLOCK}|ledger(3),
       HALT|ledger(3)|deals(1)|{k+".u":v for k,v in ledger(2).items()}|{"halt.u":"locked","events/u.json":UNLOCK,"events/u.used":""}, True)],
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
    ([(NEW|BAD|ledger(2)|deals(1), NEW|{k.replace(".json",".bad"):v for k,v in BAD.items()}|ledger(2)|deals(1), True)],
     ["丞相换版未成","实盘和回测不符","实开数量和应开不符","开仓许可停发满 10 分钟",*["全停提醒待核"]*len(BAD)]),
], ids=["cut","relock","ledger","cross","broken-link","tip-late","still-late","trades","closed","records","stale","titles"])
def test_partial_sync_and_replay(tmp_path,backup_files,passes,said):
    far, peer, cash, wake, board = backup_files
    for sent, has, woken, *age in passes:
        for name, text in sent.items():
            (far/name).write_text(text)
            os.utime(far/name,(time.time()-sum(age),)*2)
        wake.unlink(missing_ok=True)
        ops.backup.backup(tmp_path)
        if "全停异机快照未确认" in said and board.exists():
            clash, = (peer/"events").glob("mirror-*.clash")
            has = has | {"events/"+clash.name:ledger(1, at=9)[".tip"]}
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
