"""仅合成登记和本机小程序。测试不读正式队列、账户和行情。"""
import hashlib
import os
from pathlib import Path
import plistlib

import pytest
from test_screen import full as full, s as s

from ops.research import 开考 as q

ROW = dict(谁付钱="推断急于交付者", 为何还付="定期合约交付", 原始凭据="https://test.example/data",
           当时可见="只读已结束的分钟", 独立日数=60, 按量成交="下根开盘加16基点，1手",
           题="甲", 理="交付", 样本="三段", 对照="平移", 信号="交付", 方向="买", 进出="下根开收",
           持有期="8小时", 改哪个决定="送检", 什么算输="低于两线", 有数天数=2083)
PROGRAM = """
import json, sys
from pathlib import Path
batch=json.load(sys.stdin)
Path('实际').write_text(json.dumps(batch))
with Path('次数').open('a') as f: f.write('1')
print(json.dumps({k:dict(开考=True,成绩=0,结论="停") for k in batch['题目']}))
"""


@pytest.fixture
def site(tmp_path):
    local = tmp_path / "状态"
    local.mkdir()
    book = tmp_path / "ops/research/登记.json"
    book.parent.mkdir(parents=True)
    q.save(book, {"开发": {"旧": ROW}})
    return tmp_path, local


def put(root, name="甲", *, rows=None, code=PROGRAM, **updates):
    work = root / "策略库/开考" / name
    work.mkdir(parents=True)
    (work / "考.py").write_text(code)
    data = dict(同源="市场", 同进出="小时开仓八小时平", 已考题数=0, 题目=rows or {name:dict(ROW,信号=name)},
                开发区间=q.DEV, 程序摘要=hashlib.sha256(code.encode()).hexdigest())
    q.save(work / "登记.json", data | updates)
    return work


@pytest.mark.parametrize("stop", ["停", "halt-backup-v5/halt", "账锁", "全无额度"])
def test_local_without_agents(site, stop, monkeypatch):
    root, local = site
    work = put(root)
    if stop == "账锁":
        from ops.dispatch import __main__ as dispatch
        monkeypatch.setattr(dispatch, "snapshot", lambda _: (None,{"nav":{"locked":True}}))
    elif stop != "全无额度":
        (local / stop).parent.mkdir(exist_ok=True)
        (local / stop).touch()
    assert q.status(root)["排队"] == ["甲"]
    q.tick(*site)
    if stop != "全无额度":
        assert not (work / "开考.json").exists()
        return
    assert q.read(work/"成绩.json")["甲"]["成绩"] == 0
    assert q.read(work/"成绩.json")["甲"]["出成绩时间"].endswith("+09:00")
    assert not q.status(root)["排队"]
    (work / "成绩.json").unlink()
    q.tick(*site)
    assert "已启动" in q.status(root)["未开考"]["甲"]
    assert (work / "次数").read_text() == "1"


def test_batch_freeze(site):
    root, state = site
    work = put(root, rows={"甲":dict(ROW,独立日数=33),"乙":dict(ROW,信号="费差")}, 已考题数=11)
    q.tick(root, state)
    given = q.read(work / "实际")
    assert given["同源题数"] == 13 and given["及格线"] == pytest.approx(3.89650768)
    assert set(given["题目"]) == {"乙"}
    result = q.read(work / "成绩.json")
    assert result["甲"]["开考"] is False and result["乙"]["成绩"] == 0
    assert (work / "次数").read_text() == "1"
    other = put(root, "换名", rows={"另名":dict(ROW,信号="费差")})
    q.tick(root, state)
    assert "换名" in q.read(other / "缺项.json")["差"] and not (other / "次数").exists()


@pytest.mark.parametrize("change", [
    {"开发区间":[["2022-08-24","2022-08-26"]]}, {"开发区间":[["2025-06-28","2026-03-01"]]},
    {"题目":{"旧":ROW}}, {"题目":{"甲":dict(ROW,有数天数=100)}}, {"题目":{"甲":dict(ROW,题="")}},
    {"题目":{"甲":dict(ROW,原始凭据="缺")}}, {"题目":{"甲":dict(ROW,独立日数=39)}},
    {"程序摘要":"错"}, {"题目":{"甲":dict(ROW,成绩=0)}}, {"题目":{"../外":ROW}},
])
def test_skip_and_continue(site, change):
    root, state = site
    bad = put(root, **change)
    os.utime(bad / "登记.json", (1,1))
    good = put(root,"乙")
    q.tick(root, state)
    assert (bad/"缺项.json").is_file() and not (bad / "次数").exists()
    assert (good/"成绩.json").is_file()
    assert q.status(root)["最早"] == 1


def test_time_and_source_closure(site):
    root, state = site
    for i, (feed, when) in enumerate([("a","x"), ("a","y"), ("c","y")], 1):
        path = put(root, str(i), 同源=feed, 同进出=when)
        q.tick(root, state)
        assert q.read(path / "实际")["同源题数"] == i


def test_interrupted(site, monkeypatch):
    root, state = site
    work = put(root)
    def crash(*args):
        assert q.status(root)["在考"] == ["甲"]
        q.tick(root, state)
        raise KeyboardInterrupt
    monkeypatch.setattr(q, "run", crash)
    with pytest.raises(KeyboardInterrupt): q.tick(root, state)
    q.tick(root, state)
    assert not q.status(root)["在考"]
    assert (work / "开考.json").exists() and not (work / "成绩.json").exists()


def test_plist():
    job = plistlib.loads(q.plist(Path.cwd()))
    assert job["ProgramArguments"][4:] == [str(Path.cwd()), "策略库/screen/env/bin/python", "-B", "-m", "ops.research.开考"]
    assert job["StartInterval"] == 60 and job["Nice"] == 18


def test_normal_offline(site, full, monkeypatch):
    # 屏幕只用 test_screen 的合成面板；真实 exam 落两份回执，再由队列接收。
    import io, runpy, sys
    from test_screen import blank
    root, state = site
    folder = root / "策略库"
    work = folder / "开考/普通"
    work.mkdir(parents=True)
    original = root / "假料.py"
    source = work / original.name
    source.write_bytes(original.read_bytes())
    row = ROW | {k:getattr(full.s.OWN,k) for k in (*q.evidence.FIELDS, "理", "题")}
    q.save(work/"登记.json", dict(同源="原始列",同进出="整八",已考题数=0,开发区间=q.DEV,题目={"假料":row},
                                  料摘要={"假料":hashlib.sha256(source.read_bytes()).hexdigest()}))
    home = folder / "screen-0101/假料/每边"
    home.mkdir(parents=True)
    blank(full.s, monkeypatch)
    monkeypatch.setattr(full.s, "DEV", q.DEV)
    monkeypatch.setattr(full.s, "shelter", lambda _: (0,home))
    for path in (root/"假料").glob("*.*"): (home.parent/path.name).write_bytes(path.read_bytes())
    monkeypatch.setattr(runpy, "run_path", lambda _: vars(full))
    monkeypatch.syspath_prepend(str(Path("ops/research").resolve()))
    monkeypatch.chdir(root)
    def child(command, **kw):
        assert command[-1].endswith("normal()")
        monkeypatch.setattr(sys, "stdin", io.StringIO(kw["input"].decode()))
        q.normal()
        return q.subprocess.CompletedProcess(command,0)
    monkeypatch.setattr(q.subprocess,"run",child)
    q.tick(root, state)
    result = q.read(work/"成绩.json")["假料"]
    assert result["成绩"] == full.s.receipt(home/"考过.txt")["成绩"]
    assert (folder/"screen/挑.txt").read_text().count("吃单 假料") == 1


def test_bad_output_and_replay(site):
    root, state = site
    work = put(root, code="print('{}')")
    q.tick(root,state)
    assert "差" in q.read(work/"成绩.json")["甲"]
    assert not q.status(root)["在考"]


def test_prior_and_score_threshold(site):
    root, _ = site
    file = put(root, 同源旧题={"旧":11}) / "登记.json"
    batch = q.prepare(root, q.read(file))
    assert batch["同源题数"] == 12
    with pytest.raises(ValueError, match="整批及格线"):
        q.receipt(batch, {"甲":{"开考":True, "成绩":5,"净t":2.8,"结论":"通过"}})
    with pytest.raises(ValueError, match="同源旧题"):
        q.prepare(root, q.read(file) | {"同源旧题":{"未入账":11}})


def test_waiting_only_eligible(site):
    root, _ = site
    rows = {k:dict(ROW,信号=k,独立日数=d) for k,d in zip("甲乙丙丁",(33,48,0,500))}
    path = put(root, rows=rows, 已考题数=13)
    view = q.status(root)
    assert view["排队"] == ["乙","丁"]
    assert set(view["未开考"]) == {"甲","丙"}
    assert {p.name for p in path.iterdir()} == {"登记.json","考.py"}


def test_history_floor(site):
    root, state = site
    q.save(root / "ops/research/登记.json", {"开发":{"旧":{"题数":11}}})
    work = put(root, 同源旧题={"旧":1})
    q.tick(root,state)
    assert q.read(work / "开考.json")["同源题数"] == 12
    following = put(root, "乙")
    assert q.prepare(root,q.read(following/"登记.json"))["同源题数"] == 13


@pytest.mark.parametrize("match", ["同源","同进出"])
@pytest.mark.parametrize("copies", [False, True])
def test_restored_history(site,match,copies):
    root, _ = site
    source = dict(同源="相同原件",同进出=["同一时点"])
    rows = {str(i):dict(source,题数=n,同源题数=n) for i,n in enumerate([13,13,17,17,17,17])}
    q.save(root/"ops/research/登记.json", {"开发":rows})
    work = put(root, 已考题数=1, **{match:source[match]})
    if copies:
        past = work.parent/"旧批"
        past.mkdir()
        q.save(past/"开考.json",dict(source,同源题数=17,题目=rows))
    for prior in ({},dict.fromkeys(rows,1)):
        batch = q.prepare(root, q.read(work/"登记.json") | {"同源旧题":prior})
        assert batch["同源题数"] == 18


def test_reserve_only_counts_ready(site):
    root, state = site
    spare = root/"策略库/备用考题"
    spare.mkdir(parents=True)
    for name in ("备用批","缺程序","已启动"):
        work = put(root,name,rows={"独立日少":dict(ROW,独立日数=39),"可考":dict(ROW,信号="备选")})
        if name == "缺程序": (work/"考.py").unlink()
        if name == "已启动": (work/"开考.json").touch()
        work.rename(spare/name)
    put(root,"普通")
    view = q.status(root)
    assert view["备用"] == ["可考"] and view["排队"] == ["普通"]
    assert not view["未开考"]
    q.tick(root,state)
    assert not list(spare.glob("*/次数"))


def test_completed_batch_does_not_mask_current_block(site):
    root, state = site
    put(root,rows={"旧缺项":dict(ROW,独立日数=39),"完成":dict(ROW,信号="其他")})
    q.tick(root,state)
    put(root,"当前",程序摘要="不符")
    q.tick(root,state)
    assert q.status(root)["未开考"] == {"当前":"程序与登记不符"}
