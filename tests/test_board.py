import decimal, hashlib, json, os, pytest, shutil, subprocess, time, ops.backup, ops.launchd.liquidations as liquidations
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from ops.board import add, daily, liquidation_summary

def test_concurrent(tmp_path):
    board = tmp_path/"明山看板.md"
    board.write_text("已有记录\n")
    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(lambda i:add("进度",f"事件{i%6}",i%6,root=tmp_path),range(36))) == 6
    assert board.read_text().startswith("已有记录") and not board.stat().st_mode & 0o077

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

def sftp(cmd, cwd, input, timeout, **_):
    # 假丞相就是 far/。照批处理逐行拷，空文件当没有，不带减号的缺了就报错。拷到半截的（末尾是 …）当场断线，后面的都收不到。
    far = Path(cwd).parent/"far"
    for verb, source, *to in (line.replace("-p ","").split() for line in input.decode().splitlines()):
        # next 是第二次读同一份账时的内容。两读之间丞相可能刚好写了一次。
        source = "risk/" + to[0] if to in (["next"], ["next.tip"]) else source
        for file in [f for f in (far.glob(source) if verb == "-get" else [far/source]) if f.stat().st_size]:
            shutil.copy2(file, Path(cwd,*to))
            if file.read_text().endswith("…"): raise subprocess.TimeoutExpired(cmd, timeout)

def ledger(seq, prev=None, **nav):
    # 丞相第 seq 份净值账和指纹，峰值 2，已经全停，出入金记过一笔。
    data = {"prev":prev, "state":dict(sequence=seq,nav=dict(peak="2",shares="5",locked=True,at=seq,ledger=[1])|nav)}
    data["digest"] = hashlib.sha256(json.dumps(data,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    return {"journal.ndjson":json.dumps(data)+"\n", ".tip":data["digest"]}

def deals(*ids, closed={}):
    # 原生成交记录只留用到的几格，负数是还开着的，closed 是哪几笔带平仓时刻。
    return {"trades.json":json.dumps([dict(trade_id=abs(i),is_open=i<0,close_timestamp=closed.get(i)) for i in ids])}

HALT = {"events/a.json":'{"id":"a","kind":"halt","ts":100}', "halt":"locked"}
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
def test_partial_sync_and_replay(tmp_path,monkeypatch,passes,said):
    far, peer, cash, wake, board = (tmp_path/name for name in ("far/risk","halt-backup-v5","策略库/真钱","wake","明山看板.md"))
    (far/"events").mkdir(parents=True)
    (tmp_path/"host.json").write_text(json.dumps({"root":str(tmp_path)}))
    monkeypatch.setattr(subprocess,"run",sftp)
    # 断线、传一半和成交停了，归 test_daily.py 的 watch 管，这里报不报都行。账传全了却和异机的冲突，写在 said 里，必须当时就报。
    monkeypatch.setattr(ops.backup,"add",lambda kind,text,*a,**k: text in {"全停异机快照未确认","真钱成交 15 分钟没更新"} - set(said) or add(kind,text,*a,**k))
    for sent, has, woken, *age in passes:
        for name, text in sent.items():
            (far/name).write_text(text)
            os.utime(far/name,(time.time()-sum(age),)*2)
        wake.unlink(missing_ok=True)
        ops.backup.backup(tmp_path)
        assert ({f.relative_to(top).as_posix():f.read_text() for top in (peer,cash) for f in top.rglob("*") if f.is_file()}, wake.exists()) == (has, woken)
    assert (text := board.read_text() if board.exists() else "").count("<!--") == len(said) and all(s in text.partition("\n")[0] for s in said)
