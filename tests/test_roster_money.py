"""真钱故障只在模拟看板上重放，不运行写手和远程命令。"""
from contextlib import contextmanager
import json, os, time
import pytest
from ops.dispatch import roster


@pytest.fixture
def desk(tmp_path, monkeypatch):
    online = tmp_path/"online"
    online.mkdir()
    panel = tmp_path/"明山看板.md"
    panel.write_text("# 明山看板 ｜ 丞相净值 15 分钟没动\n")
    (tmp_path/"host.json").write_text(json.dumps({"root":str(tmp_path),"待审":["模拟"]}))
    (online/"待写.csv").write_text("活,读,写,验\n")
    clock, sent, stopped, bands = [int(time.time())], [], set(), dict(claude=0, codex=0)
    monkeypatch.setattr(time, "time", lambda: clock[0])
    monkeypatch.setattr(roster, "pace", lambda *_: {})
    monkeypatch.setattr(roster, "availability", lambda *_: (stopped, bands, dict(resetsAt=clock[0]+3600, utilization=.3)))
    monkeypatch.setattr(roster, "capacity", lambda: 1)
    monkeypatch.setattr(roster.subprocess, "check_output", lambda args, **kw: b"[]")
    for func in ("sync", "notice", "daily", "current"):
        monkeypatch.setattr(roster, func, lambda *a, **kw: None)
    def record(job, lock):
        lock.seek(0)
        sent.append((job, json.load(lock)["会话类型"]))
        receipt = online/str(len(sent))
        receipt.mkdir()
        (receipt/"领写.json").write_text(json.dumps({"任务":job}))
        (receipt/"result.json").touch()
    monkeypatch.setattr(roster, "start", record)
    def run(delta=0):
        clock[0] += delta
        roster.run(tmp_path)
    return run, sent, panel, clock, stopped, bands


@pytest.mark.parametrize("alert", ["丞相净值 15 分钟没动", "2026-12-30 10:01:02 持仓或委托待核",
                                    "止损待核", "现在的故障　净值读不到", "现在的故障　持仓或成交待核"])
def test_unattended(desk, alert):
    run, sent, panel, *_ = desk
    panel.write_text("# 明山看板 ｜ 出题 120 分钟没动" + ("\n" if alert.startswith("现在") else " ｜ ") + alert + "\n")
    run()
    run(899)
    assert not sent
    run(1)
    (task, who), = sent
    assert who == "claude" and len(task) == 4 and roster.rank(task[2], panel.parent) == 0
    assert "不登录丞相" in task[0] and "只在本机" in task[0] and "修复" in task[3]
    run(1800)
    assert len(sent) == 1
    panel.write_text("# 明山看板 ｜ 出题 120 分钟没动\n")
    run()
    run(1800)
    assert len(sent) == 1
    panel.write_text("# 明山看板 ｜ 丞相净值 15 分钟没动\n")
    run()
    run(900)
    assert len(sent) == 2 and sent[1][0] != task


@contextmanager
def working(tmp_path, at, title="修复丞相净值 15 分钟没动"):
    task = (title, "本机", "ops/risk/halt.py", "实跑")
    work = tmp_path/"online/写"
    work.mkdir()
    with roster.claim(tmp_path, task, "codex"):
        (work/"领写.json").write_text(json.dumps({"任务":task}))
        (work/"session.jsonl").touch()
        os.utime(work/"session.jsonl", (at,)*2)
        yield


def heartbeat(tmp_path, at, activity):
    target = tmp_path/"桌面"
    if activity == "后台":
        (tmp_path/"next.json").write_text(json.dumps({"attempt":"a"*32}))
        target = tmp_path/"online"/("a"*32)/"session.jsonl"
        target.parent.mkdir()
    target.touch()
    os.utime(target, (at,)*2)


@pytest.mark.parametrize("activity", ["桌面", "后台"])
def test_same_repair_is_not_duplicated(desk, tmp_path, activity):
    run, sent, _, clock, *_ = desk
    run()
    heartbeat(tmp_path, clock[0]+600, activity)
    with working(tmp_path, clock[0]+600):
        run(900)
        assert not sent
        run(600)
        assert len(sent) == 1


@pytest.mark.parametrize("activity", ["额度", "停派", "已恢复"])
def test_wait_for_handoff(desk, activity):
    run, sent, panel, _, stopped, bands = desk
    run()
    if activity == "额度": bands["claude"] = 3
    if activity == "停派": stopped.add("claude")
    if activity == "已恢复": panel.write_text("# 明山看板 ｜ 御史 120 分钟没动\n现在的故障　见首行\n")
    run(900)
    assert not sent
    stopped.clear()
    bands["claude"] = 1
    run(600)
    assert len(sent) == (activity != "已恢复")


def test_failure_retries_do_not_count_as_work(desk, tmp_path):
    run, sent, panel, clock, *_ = desk
    run()
    attempt = tmp_path/"online"/("a"*32)
    attempt.mkdir()
    (tmp_path/"next.json").write_text(json.dumps({"attempt":attempt.name}))
    (attempt/"failure.txt").touch()
    (attempt/"session.jsonl").touch()
    os.utime(attempt/"session.jsonl", (clock[0]+850,)*2)
    panel.write_text("# 明山看板 ｜ 丞相净值 15 分钟没动 ｜ 出题 120 分钟没动\n")
    run(900)
    assert len(sent) == 1 and sent[0][1] == "claude"


def test_busy_writer(desk, tmp_path):
    run, sent, _, clock, *_ = desk
    run()
    with working(tmp_path, clock[0]+700):
        run(900)
        assert not sent
        run(700)
        assert len(sent) == 1


@pytest.mark.parametrize("activity", ["桌面", "后台"])
def test_heartbeat_without_repair(desk, tmp_path, activity):
    run, sent, _, clock, *_ = desk
    run()
    heartbeat(tmp_path, clock[0]+600, activity)
    run(900)
    assert len(sent) == 1 and sent[0][1] == "claude"


def test_last_tenth_still_repairs(desk):
    run, sent, _, _, _, bands = desk
    bands.update(codex=2, claude=2)
    run()
    run(900)
    assert len(sent) == 1 and sent[0][1] == "claude"


def test_two_body_alerts_are_both_handled(desk):
    run, sent, panel, *_ = desk
    panel.write_text("# 明山看板\n现在的故障　净值读不到，持仓或成交待核\n")
    run()
    run(900)
    run(1)
    run(1800)
    assert len(sent) == 2 and len({job[2] for job, _ in sent}) == 2
    for text in ("净值读不到", "持仓或成交待核"):
        assert sum(text in job[1] for job, _ in sent) == 1


@pytest.mark.parametrize("same", [False, True])
def test_only_matching_repair_counts(desk, tmp_path, same):
    run, sent, panel, clock, *_ = desk
    panel.write_text("# 明山看板 ｜ 止损待核 甲 ｜ 止损待核 乙\n")
    run()
    with working(tmp_path, clock[0]+700, "修复止损待核 甲" if same else "检查守护"):
        run(900)
        assert len(sent) == 1
        assert ("止损待核 乙" if same else "止损待核 甲") in sent[0][0][1]
        run(1)
        assert len(sent) == (1 if same else 2)
        run(700)
        assert len(sent) == 2 and sent[0][0][2] != sent[1][0][2]
