import fcntl, json, os, plistlib, pytest, re, shutil, signal, subprocess, sys, time, ops.backup, ops.board
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from ops.dispatch import roster

HEAD, OLD = "a" * 40, "b" * 40
SPEC = "水库顺_4_1_2_1_1_0"
ASK = f"军师，这个会话只做：审 PR #9，头提交 {HEAD}。读：AGENTS.md"
CLAIM = '{"任务": ["甲", "读", "写", "验"]}'
LIMIT = json.dumps(dict(status="rejected", resetsAt=time.time()+9000))


# 官方镜像里没有 git。假的只回 host 里几个文件写的：丞相在跑的「旧」、本机的 main 差不差（0 一样，1 不一样），main 头一份没换上的提交时刻。
@pytest.fixture(autouse=True)
def fake_git(tmp_path, monkeypatch):
    (tmp_path/"bin").mkdir()
    (tmp_path/"bin/git").write_text('#!/bin/sh\n[ "$1" != diff ] || exit "$(cat "${3##*/}.txt")"\ncat "$1.txt"\n')
    (tmp_path/"bin/git").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path/"bin"), prepend=os.pathsep)


def picks(*rows):
    # 上一次能送的是大单。各行照 跑满.py 的写法，数字从略。最前面是用类名以前的写法。
    old = f"2026-12-23 23:25:01\n考过 吃单 跑满D 每类只考一次，不再送\n先不送 挂单 大单 现在挑到的 没有\n能送 吃单 大单 滚动成绩 1.00，现在挑到的 {SPEC}\n"
    return {"策略库/screen/挑.txt": old + "2026-12-24 04:22:51\n" + "".join(f"{row} 滚动成绩 1.00，现在挑到的 {SPEC}\n" for row in rows)}


def site(tmp_path, change=(), book=None):
    # 本机的样子，全都刚写过。change 是 文件: 内容，或 文件: 几分钟前写的，None 是没有这个文件。
    root, state = tmp_path/"明山量化", tmp_path/"本机"
    files = {root/"策略库/真钱/trades.json": "[]", root/"策略库/真钱/risk/replay-2026-12-23.json": "[]", root/"策略库/真钱/risk/deploy.json": '{"commit": "旧"}',
             root/"策略库/真钱/交易库/2026-12-23.sqlite": "",
             state/"host/ls-tree.txt": "ops/risk/a.py\n",
             state/"host/旧.txt": "0", state/"host/main.txt": "0", state/"host/log.txt": "0", state/"halt-backup-v5/journal.ndjson": "", state/"host.json": json.dumps({"root": str(root)}),
             root/"明山看板.md": "# 明山看板　空仓\n已通过\n等信号\n今日不同题　471,149 道\n等明山的事　没有\n",
             root/"ops/research/登记.json": json.dumps({"独验登记": {"WM01": {}}, "独验": {}, "开发": {}, "真钱": {}} | (book or {}))}
    for name, text in dict(change).items():
        top = state if name.split("/")[0] in ("online", "halt-backup-v5", "host", "host.json") else root
        files[top/name] = text
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None: continue
        text, age = text if isinstance(text, tuple) else (text, 0) if isinstance(text, str) else ("", text)
        path.write_text(text)
        os.utime(path, (time.time() - 60 * age,) * 2)
    return root, state


def page_of(board):
    # 「今天的数」写着日本时间几点几分，两个用例的时钟都停在 0 点 01 分。
    text = board.read_text()
    assert "今天的数　2026-12-24 00:01 真钱" in text
    return text.replace(" 00:01 ", " ")


def said(root):
    return [line.split("　**异常**　")[1].split(" <!--")[0] for line in (root/"明山看板.md").read_text().splitlines() if "**异常**" in line]


def test_writer_history(tmp_path):
    jobs = [(name, "读", name + ".py", "验") for name in "甲乙"]
    for job, note in zip(jobs, ("领写.json", "待续.json")):
        work = tmp_path / "online" / job[0]
        work.mkdir(parents=True)
        (work / note).write_text(json.dumps({"任务": job}))
    assert roster.choose(tmp_path, [], jobs, set(), 6) == [jobs[1]]


REAL = os.environ["PATH"]
STUCK = "派出去没交的活 120 分钟没动"
@pytest.mark.parametrize("change,book,alarms", [
    ({}, {}, []),
    # 净值账超过 15 分钟没更新或丢失，都要报。
    ({"halt-backup-v5/journal.ndjson": 14}, {}, []),
    ({"halt-backup-v5/journal.ndjson": 16}, {}, ["丞相净值 15 分钟没动"]),
    ({"halt-backup-v5/journal.ndjson": None}, {}, ["丞相净值 15 分钟没动"]),
    # 锁着的时候守护不写新账，收到同一份就刷新时刻（见 test_board.py）。时刻停了，就是没收到，照报。
    *(({f"halt-backup-v5/{lock}": "", "halt-backup-v5/journal.ndjson": age}, {}, ["丞相净值 15 分钟没动"] * (age > 15)) for lock in ("halt", "continuity") for age in (14, 16)),
    # 交易库副本 3 小时没有新的就报，半截临时文件不算。
    ({"策略库/真钱/交易库/2026-12-23.sqlite": 179}, {}, []),
    ({"策略库/真钱/交易库/2026-12-23.sqlite": 181}, {}, ["交易库副本 180 分钟没动"]),
    ({"策略库/真钱/交易库/2026-12-23.sqlite": None, "策略库/真钱/交易库/2026-12-24.sqlite.tmp": ""}, {}, ["交易库副本 180 分钟没动"]),
    # 真钱成交、对答案。锁着的时候也照看。
    ({"策略库/真钱/trades.json": 14, "策略库/真钱/risk/replay-2026-12-23.json": 1550}, {}, []),
    ({"策略库/真钱/trades.json": 16, "halt-backup-v5/halt": ""}, {}, ["真钱成交 15 分钟没动"]),
    ({"策略库/真钱/risk/replay-2026-12-23.json": 1570}, {}, ["对答案 1560 分钟没动"]),
    ({"策略库/真钱/risk/replay-2026-12-23.json": None, "策略库/真钱/trades.json": None}, {}, ["真钱成交 15 分钟没动", "对答案 1560 分钟没动"]),
    ({"策略库/真钱/risk/replay-2026-12-23.json": '[\n{"diff":"未知：换版前"},\n{"diff":""}\n]\n'}, {}, []),
    ({"策略库/真钱/risk/replay-2026-12-23.json": '[\n{"diff":"未知：盘口没备齐"},\n{"diff":"未知：换版前"}\n]\n'}, {}, ["对答案有 1 笔分不清"]),
    # 丞相现场、本机后台和 main：改了还没换上，满 3 小时才报，各报各的。内容一样的，提交再旧也不报。换版记录读不出，说查不了，不耽误另一样。
    ({"host/旧.txt": "1", "host/main.txt": "1", "host/log.txt": f"{time.time() - 10000:.0f}\n"}, {}, []),
    ({"host/旧.txt": "1", "host/log.txt": f"{time.time() - 11000:.0f}\n"}, {}, ["现场和 main 满 3 小时还不一样"]),
    ({"host/main.txt": "1", "策略库/真钱/risk/deploy.json": '{"bad": []}'}, {}, ["现场和 main停没停查不了 KeyError", "本机和 main 满 3 小时还不一样"]),
    ({"host/main.txt": "1", "host/log.txt": ""}, {}, []),
    ({"host/main.txt": "128"}, {}, ["本机和 main停没停查不了 ValueError"]),
    # 写作领了没交。交了、没有领过、还在动的，都不报。
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/session.jsonl": 121}, {}, [STUCK]),
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/session.jsonl": 119}, {}, []),
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/session.jsonl": 200, "online/甲/result.json": 200}, {}, []),
    ({"online/甲/session.jsonl": 9000, "online/额度.json": ("{}", 9000)}, {}, []),
    # 其他写手还在动，写作就没停。后台大将军的动静不算。
    ({"online/甲/领写.json": (CLAIM, 200), "online/乙/领写.json": (CLAIM, 200), "online/乙/session.jsonl": 1}, {}, []),
    ({"online/甲/领写.json": (CLAIM, 200), "online/后台/prompt.txt": "大将军，已持写锁。", "online/后台/session.jsonl": 1}, {}, [STUCK]),
    # 审查领了没交。审完删 repo；断电留下的 repo，头提交已有结论的不报。
    ({"online/审/prompt.txt": (ASK, 200), "online/审/session.jsonl": 121, "online/审/repo/a": "", "online/审查.csv": (f"p,8,{OLD},success,好\n", 200)}, {}, [STUCK]),
    ({"online/审/prompt.txt": (ASK, 200), "online/审/session.jsonl": 121, "online/审/repo/a": "", "online/审查.csv": (f"p,9,{HEAD},success,好\n", 200)}, {}, []),
    ({"online/审/prompt.txt": (ASK, 200), "online/审/session.jsonl": 121}, {}, []),
    ({"online/桌面/repo/a": "", "online/桌面/说明.md": 200}, {}, []),
    # Claude 额度用尽只放过审查，恢复两小时后照报。新额度和审查动静不能盖住停下的写作。
    ({"online/审/prompt.txt": (ASK, 400), "online/审/repo/a": "", "online/额度.json": (LIMIT, 300)}, {}, []),
    ({"online/甲/领写.json": CLAIM, "online/审/prompt.txt": (ASK, 400), "online/审/repo/a": "", "online/额度.json": (json.dumps(dict(status="rejected", resetsAt=time.time()-7300)), 300)}, {}, [STUCK]),
    ({"online/甲/领写.json": (CLAIM, 400), "online/审/prompt.txt": ASK, "online/审/repo/a": "", "online/额度.json": LIMIT}, {}, [STUCK]),
    # 新料能送、独验没登记才叫，一类一行，各看自己最近的一次。挂单不送，登记过的、台账写着停的不叫。
    (picks("能送 挂单 新闻", "先不送 吃单 锚定币", "能送 吃单 代币进出"), {}, ["大单 能送，本机台账未见独验，先查在途和已揭样本", "代币进出 能送，本机台账未见独验，先查在途和已揭样本"]),
    (picks("能送 吃单 代币进出"), {"独验登记": {"WM01": {}, "大单-01": {}}}, ["代币进出 能送，本机台账未见独验，先查在途和已揭样本"]),
    (picks("能送 吃单 代币进出"), {"独验登记": {"大单-01": {}}, "开发": {"代币进出": {"结论": "停"}, "OI01": ["停止", "持仓量"]}}, []),
    (picks("能送 挂单 大单", "先不送 吃单 大单", "停这类 吃单 新闻"), {}, []),
    # 这一次还没出来，沿用上一次。规格进了台账、题号没登记的照叫。
    (picks(), {}, ["大单 能送，本机台账未见独验，先查在途和已揭样本"]),
    (picks(), {"策略索引": {"甲": {"原因": SPEC + " 复核没过"}}}, ["大单 能送，本机台账未见独验，先查在途和已揭样本"]),
    # 挑选记录、空文件和取证都不是新成绩。没有成绩从已知最早任务算起。
    ({"策略库/screen/每边10-甲/考过.txt": 121}, {}, []),
    ({"策略库/screen/每边10-甲/别的.csv": 9000}, {}, []),
    ({"策略库/screen/挑.txt": ("停这类 吃单 旧料", 121)}, {}, []),
    ({"策略库/screen-官方宏观/大单/每边10-甲/考过.txt": ('"大单":{"结论":"停","成绩":0}', 359),
      "策略库/screen/每边8/考过.txt": 9000}, {}, []),
    # 御史：配了才看，额度那句 2 小时没更新就报。有没重放的反例，提醒大将军。
    ({"host.json": '{"root": "", "御史": "x"}', "online/额度-御史.txt": 121}, {}, ["御史 120 分钟没动"]),
    ({"host.json": '{"root": "", "御史": "x"}', "online/额度-御史.txt": 119, "策略库/御史/活/硬线-1.json": "{}"}, {}, ["御史有反例等重放"]),
    # 一样读不懂，别的照查。
    ({"online/额度.json": "{坏", "online/甲/领写.json": CLAIM, "策略库/真钱/trades.json": 66}, {}, ["真钱成交 15 分钟没动", "派工停没停查不了 JSONDecodeError"]),
])
def test_watch(tmp_path, change, book, alarms):
    root, state = site(tmp_path, change, book)
    with (state/"writer.lock").open("ab") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # 后台大将军正占着写锁，照样报
        ops.backup.watch(root, state)
        assert said(root) == alarms and (state/"wake").exists() == bool(alarms)
        (state/"wake").unlink(missing_ok=True)
        ops.backup.watch(root, state)
        assert said(root) == alarms and not (state/"wake").exists()


@pytest.mark.parametrize("folder", ["卖单", "买单/开发"])
def test_watch_development(tmp_path, monkeypatch, folder):
    # 两种计分回执。只预核或输入已变都不算，旧件补写、换目录和同批重放不续时。
    now = int(time.time())
    root, state = site(tmp_path, {"策略库/screen/每边10-甲/考过.txt": 361})
    base = root/"策略库"/folder
    base.mkdir(parents=True)
    data, start, out = (base/f for f in ("开发输入.json", "已启动", "开发得分.json"))
    raw = b'{"files": [1]}'
    data.write_bytes(raw)
    def write(at):
        stamp = datetime.fromtimestamp(at, timezone(timedelta(hours=9))).isoformat()
        digest = sha256(data.read_bytes()).hexdigest()
        if folder == "卖单":
            receipt = dict(时间=stamp, 输入摘要=digest)
            start.write_text(json.dumps(receipt))
        else:
            receipt = dict(日本时间=stamp, 输入摘要=digest)
            start.write_text(f"{stamp} {digest}\n")
        out.write_text(json.dumps(dict(receipt, 类别="开发，不占独立检验、不晋级", 统计={"计分四线":"停"}, 逐笔=[{"净额": -1}])))
    def check(stale):
        ops.backup.watch(root, state)
        assert ("开考停了" in (root/"明山看板.md").read_text().splitlines()[0]) == stale
    check(True)
    write(now)
    check(False)
    for f in (data, start, out):
        original = f.read_bytes()
        f.write_text("{}")
        check(True)
        f.write_bytes(original)
    data.write_text("{}")
    write(now)
    check(True)
    data.write_bytes(raw)
    write(now)
    stamped = out.read_bytes()
    out.write_text(json.dumps(dict(json.loads(stamped), 统计={"计分四线":"预核"})))
    check(True)
    write(now+600)
    check(True)
    out.write_bytes(stamped)
    check(True)
    write(now)
    monkeypatch.setattr(time, "time", lambda: now+21600)
    check(False)
    monkeypatch.setattr(time, "time", lambda: now+21601)
    check(True)
    shutil.copytree(base, base.with_name("旧件"))
    write(now+21601)
    check(True)


@pytest.mark.parametrize("wait,refused,alarm", [(600, False, False), (600, True, True), (-59, False, False), (-341, False, True)])
def test_watch_stopped_until_reset(tmp_path, wait, refused, alarm):
    root, state = site(tmp_path, {"host.json": '{"御史":"x"}', "online/额度-御史.txt": ("停派，到时复读", 121)})
    until = time.time() + wait
    pause = dict(until=until, refused=refused, resets=[until, until+3600], shares=[.3, .08], reported=until)
    (state/"online/停派-御史").write_text(json.dumps(pause))
    ops.backup.watch(root, state)
    assert ("御史 120 分钟没动" in said(root)) == alarm and (state/"wake").exists() == alarm


@pytest.mark.parametrize("week", [0., .08])
def test_quota_write_failed(tmp_path, monkeypatch, week):
    from ops.dispatch import yushi
    root, state = site(tmp_path, {"host.json": '{"御史":"x"}', "online/额度-御史.txt": ("停派，到时复读", 121)})
    monkeypatch.setattr(yushi, "budget", yushi.Budget())
    monkeypatch.setattr(yushi, "readings", lambda: ([1., week], [time.time()+600, time.time()+3600]))
    monkeypatch.setattr(yushi, "tired", lambda *_: None)
    change = yushi.changed
    def fail(path, text):
        if path.suffix == ".txt": raise PermissionError
        change(path, text)
    monkeypatch.setattr(yushi, "changed", fail)
    assert yushi.allowance(state, root) == (None, 0, True)
    ops.backup.watch(root, state)
    assert "御史 120 分钟没动" in said(root) and (state/"wake").exists()


def test_watch_migrates_pending(tmp_path):
    root, state = site(tmp_path, picks())
    old = "大单 能送，独验还没登记"
    ops.board.add("异常", old, f"watch {old} {time.strftime('%F')}", root=root)
    ops.backup.watch(root, state)
    assert not (state/"wake").exists()
    assert "本机台账未见独验，先查在途和已揭样本" in (root/"明山看板.md").read_text().splitlines()[0]
    (root/"ops/research/登记.json").write_text('{"开发":{},"独验登记":{"大单-01":{}}}')
    ops.backup.watch(root, state)
    assert "大单" not in (root/"明山看板.md").read_text().splitlines()[0]


@pytest.mark.parametrize("partial", [False, True])
def test_late_report_wakes_once(tmp_path, partial):
    root, state = site(tmp_path)
    src, cash, wake = tmp_path/"收", root/"策略库/真钱", state/"wake"
    src.mkdir()
    day = src/"replay-2026-12-24.json"
    day.write_text('[{"diff":"未知：盘口没备齐"}]')
    ((cash/"risk" if partial else src)/"replay-2026-12-25.json").write_text('[]')
    ops.backup.collect(src, cash, wake)
    assert wake.exists()
    wake.unlink()
    day.write_text('[{"diff":"未知：盘口没备齐"},{"diff":""}]')
    ops.backup.collect(src, cash, wake)
    assert not wake.exists()
    for n in (26, 27):
        (src/f"replay-2026-12-{n}.json").write_text(day.read_text())
        ops.backup.collect(src, cash, wake)
        assert not wake.exists()
        ops.backup.watch(root, state)
        assert wake.exists()
        wake.unlink()
        ops.backup.watch(root, state)
        assert not wake.exists()


@pytest.mark.parametrize("later", [False, True])
@pytest.mark.parametrize("append", [False, True])
def test_replay_supplement_wakes_once(tmp_path, later, append):
    # 同一天重跑补出另一笔未知，即使笔数没变，也得叫醒。已有次日报告时看护只看最新的，旧日靠收件叫。
    root, state = site(tmp_path)
    src, cash, wake = tmp_path/"收", root/"策略库/真钱", state/"wake"
    src.mkdir()
    day = src/"replay-2026-12-24.json"
    if later: (cash/"risk/replay-2026-12-25.json").write_text("[]")
    first = dict(pair="A", diff="未知：盘口没备齐")
    def receive(rows):
        day.write_text(json.dumps(rows, ensure_ascii=False, separators=(",", ":")))
        ops.backup.collect(src, cash, wake)
        ops.backup.watch(root, state)
        assert json.loads((cash/"risk"/day.name).read_text()) == rows
        called = wake.exists()
        wake.unlink(missing_ok=True)
        return called
    assert receive([first])
    day.unlink()  # 上一份已妥存，临时远端清理后同日再补
    rows = ([first] if append else []) + [dict(first, pair="B")]
    assert receive(rows)
    assert not receive(rows)
    assert not receive(rows[::-1] + [dict(diff="未知：换版前"), dict(diff="")])


def test_header_follows_the_checks(tmp_path):
    # 好了就从首行去掉，别人写的一段不动，流水留着。同一天又坏了，首行再挂回来，不再叫醒。查不了的也一样。
    root, state = site(tmp_path, {"halt-backup-v5/journal.ndjson": 16, "策略库/真钱/trades.json": 16, "host/旧.txt": "128"})
    board, wake = root/"明山看板.md", state/"wake"
    board.write_text("# 明山看板　空仓 ｜ 净值 15 分钟没动过，人写的 ｜ 账户全停\n已通过\n")
    head, bad = "# 明山看板　空仓 ｜ 净值 15 分钟没动过，人写的 ｜ 账户全停", [
        "丞相净值 15 分钟没动", "真钱成交 15 分钟没动", "现场和 main停没停查不了 ValueError"]
    def look():
        wake.unlink(missing_ok=True)
        ops.backup.watch(root, state)
        return board.read_text().partition("\n")[0], wake.exists()
    assert look() == (" ｜ ".join([head, *bad]), True) and look() == (" ｜ ".join([head, *bad]), False)
    os.utime(root/"策略库/真钱/trades.json")
    (state/"host/旧.txt").write_text("0")
    assert look() == (f"{head} ｜ {bad[0]}", False)
    os.utime(state/"halt-backup-v5/journal.ndjson")
    assert look() == (head, False)
    os.utime(root/"策略库/真钱/trades.json", (time.time() - 1000,) * 2)
    assert look() == (f"{head} ｜ {bad[1]}", False) and said(root) == bad and "已通过" in board.read_text()


@pytest.mark.skipif(not shutil.which("git"), reason="官方镜像里没有 git，本机跑")
def test_behind_with_real_git(tmp_path, monkeypatch):
    # 真 git：只认给的那几处，比内容，时刻取头一份还没换上的提交。自己取 main，不碰派工用的 origin/main 和 FETCH_HEAD；连不上就拿上次的比。
    monkeypatch.setenv("PATH", REAL)
    far, host, FOUR = tmp_path/"far", tmp_path/"host", ops.backup.FOUR
    def git(at, *args): return subprocess.run(["git", *args], cwd=at, check=True, capture_output=True, text=True).stdout.strip()
    def commit(name, text, hours):
        (far/name).parent.mkdir(parents=True, exist_ok=True)
        (far/name).write_text(text)
        at = f"@{time.time() - 3600 * hours:.0f} +0000"
        monkeypatch.setenv("GIT_COMMITTER_DATE", at)
        git(far, "add", "-A")
        git(far, "-c", "user.name=t", "-c", "user.email=t", "-c", "commit.gpgsign=false", "commit", "-qm", "x")
        ops.backup.latest(host)
        return git(far, "rev-parse", "HEAD")
    far.mkdir()
    git(far, "init", "-q", "-b", "main")
    for name in FOUR[1:]: old = commit(name if "." in name else name + "/a.py", "1", 9)
    git(tmp_path, "clone", "-q", str(far), str(host))
    before = git(host, "rev-parse", "origin/main")
    late = lambda live: [text[:2] for text in ops.backup.behind("现场", host, ops.backup.SOURCES, live) + ops.backup.behind("本机", host, ["ops"])]
    commit("README.md", "1", 8)
    assert late(old) == []
    commit("ops/risk/a.py", "2", 4)
    commit("README.md", "2", 1)
    assert late(old) == ["现场", "本机"]
    new = commit("ops/risk/a.py", "3", 1)
    assert late(old) == ["现场", "本机"]  # 后面接着合，不推迟报警
    git(host, "merge", "--ff-only", "refs/watch/main")
    assert late(new) == []
    commit("ops/risk/a.py", "4", .5)
    assert late(new) == []
    commit("ops/risk/a.py", "3", 0)
    assert late(new) == []
    assert git(host, "rev-parse", "origin/main") == before and not (host/".git/FETCH_HEAD").exists()
    prior = git(far, "rev-parse", "HEAD")
    new = commit("user_data/DeepBid.py", "1", 4)
    assert late(prior) == ["现场"]
    flow = commit("ops/research/流水.py", "1", 4)
    assert "现场" not in late(new)
    for entry in ("user_data/strategies/NativeBid.py", "user_data/native_bid_bot.py"):
        before_entry = commit(entry, "1", 4)
        assert "现场" in late(flow)
        new = commit("ops/research/流水.py", entry, 4)
        assert "现场" in late(before_entry)
        (far/entry).unlink()
        flow = commit("README.md", entry, 4)
    new = flow
    far.rename(tmp_path/"断网")
    ops.backup.latest(host)
    assert late(new) == []
    four, = re.findall(r"^FOUR=\((.*)\)$", Path("ops/deploy/deploy.sh").read_text(), re.M)
    assert tuple(four.split()) == FOUR
    adapters, = re.findall(r"^ADAPTERS=\((.*)\)$", Path("ops/deploy/deploy.sh").read_text(), re.M)
    assert ops.backup.SOURCES == (*FOUR, "user_data/DeepBid.py", *adapters.split(), "user_data/native_bid_bot.py", "ops/research/流水.py")


def test_error_logs(tmp_path):
    # 六份 plist 都有错误日志，都在 trim 管的那几个名字里（出题的合在 screen.log）。超过 1 MB 留后一半，正开着写的接着写。
    user = tmp_path/"家 & <测试> | 目录"
    user.mkdir()
    env = dict(HOME=user, TMPDIR=tmp_path, PATH="/usr/bin:/bin")
    script = Path("ops/launchd/install.sh").resolve()
    out = Path(subprocess.check_output(["/bin/sh", script], text=True, cwd=tmp_path, env=env).strip())
    assert out.parent == tmp_path and not list(user.iterdir())
    names = {file.stem.removeprefix("org.mingshan.quant."): plistlib.loads(file.read_bytes()) for file in out.glob("org.mingshan.quant.*.plist")}
    home = f"{user}/Library/Application Support/mingshan-quant/"
    assert all(v["Label"] == "org.mingshan.quant." + k for k, v in names.items()) and "@HOME@" not in str(names)
    args = {"backup": "ops.backup", "check": "ops.dispatch", "junshi": "ops.dispatch.roster", "yushi": "ops.dispatch.yushi"}
    assert {k: names[k]["ProgramArguments"][-1] for k in args} == args
    assert {k: v["StandardErrorPath"] for k, v in names.items()} == {k: home + ("screen.log" if k == "screen" else f"launchd-{k}.err") for k in (*args, "screen", "unlock")}
    assert {names[k]["ProgramArguments"][0] for k in ("backup", "check", "junshi", "screen")} == {home + "python/bin/python3"}
    small, big = tmp_path/"launchd-check.err", tmp_path/"launchd-backup.err"
    small.write_text("短")
    with big.open("ab", buffering=0) as writer:
        writer.write(b"a" * (1 << 20) + b"end")
        ops.backup.trim(tmp_path)
        writer.write(b"more")
    assert small.read_text() == "短" and big.stat().st_size == (1 << 19) + 4 and big.read_bytes().endswith(b"endmore")


def test_again_next_day(tmp_path, monkeypatch):
    root, state = site(tmp_path, {"halt-backup-v5/journal.ndjson": 16})
    for day in ("2026-12-24", "2026-12-25"):
        monkeypatch.setattr(time, "strftime", lambda *_, day=day: day)
        ops.backup.watch(root, state)
    assert len(said(root)) == 2 and (root/"明山看板.md").read_text().partition("\n")[0].count("丞相净值") == 1


# 真钱备份先做完。看板锁被人占着，新检查到时自己结束，不拖住下一分钟的备份；备份自己出错，也照样看停没停。
@pytest.mark.parametrize("backup,held,code,success", [
    ("print('备份完', flush=True)", True, -signal.SIGALRM, True),
    ("print('备份完', flush=True)", True, -signal.SIGALRM, False),
    ("print('备份完', flush=True)", False, 0, False),
    ("raise RuntimeError('备份坏了')", False, 1, False)])
def test_backup_first(tmp_path, backup, held, code, success):
    # 交易库到了每小时取一次的时刻，假 SSH 没回音，看护照常，原来的备份错误也不能被盖掉。
    root, state = site(tmp_path, {"halt-backup-v5/journal.ndjson": 16, "策略库/真钱/交易库/2026-12-23.sqlite": 70})
    script = f"""import sys, subprocess, sqlite3, ops.backup as b
from pathlib import Path
def backup(state): {backup}
run = subprocess.run
def fake(cmd, **kw):
    if cmd[0] == "git": return run(cmd, **kw)
    assert Path(cmd[0]).name == "ssh"
    if {success}:
        db = sqlite3.connect(str(Path(sys.argv[1])/"远端.sqlite"))
        db.execute("create table trades(id integer primary key, pair text, is_open integer)")
        db.execute("create table orders(ft_trade_id integer, order_id text, ft_order_side text, filled real)")
        db.close()
        print("抄库成功", flush=True)
        return subprocess.CompletedProcess(cmd, 0, (Path(sys.argv[1])/"远端.sqlite").read_bytes())
    print("抄库超时", flush=True)
    raise subprocess.TimeoutExpired(cmd, kw["timeout"])
subprocess.run = fake
b.backup = backup
b.main(Path(sys.argv[1]), int(sys.argv[2]))"""
    with (root/".board.lock").open("ab") as lock:
        if held: fcntl.flock(lock, fcntl.LOCK_EX)
        run = subprocess.run([sys.executable, "-B", "-c", script, state, "2" if held else "10"],
                             cwd=Path(__file__).parents[1], capture_output=True, text=True, timeout=30)
    assert run.returncode == code and ("备份完" in run.stdout or "备份坏了" in run.stderr) and said(root) == ([] if held else ["丞相净值 15 分钟没动"])
    assert run.stdout.count("抄库成功" if success else "抄库超时") == 1
    if success:  # 看护被写锁卡住直到进程退出，交易库仍然先收妥。
        assert (state/"远端.sqlite").read_bytes() in [f.read_bytes() for f in (root/"策略库/真钱/交易库").glob("*.sqlite")]


def test_board_reads_the_real_ledger(tmp_path):
    # 只改台账的 PR 靠这一条：真台账要能被看板读成。连跑五轮，「今天的数」只留一行。
    root, state = site(tmp_path)
    shutil.copy("ops/research/登记.json", root/"ops/research/登记.json")
    for _ in range(5): ops.board.daily(root, state)
    assert (root/"明山看板.md").read_text().count("\n今天的数　") == 1


def test_today(tmp_path, monkeypatch):
    # 日本时间 12 月 24 日 0 点 01 分，UTC 还是 23 日。昨天一笔，今天两笔，另有一笔已平没入账、一笔还开着。
    monkeypatch.setattr(time, "time", lambda: 1798038060)
    nav = {"state": {"nav": {"value": "99/100", "peak": "11/10"}}}
    deals = [{"is_open": False}] * 4 + [{"is_open": True}]
    book = {"独验登记": {"旧料-01": {}}, "独验": {"WM01": ["2026-12-23", "换手", False], "大单-01": ["2026-12-24", "持仓", True], "大单-02": ["2026-12-24", "持仓", False], "旧料-01": ["2026-12-20", "旧料", False],
            "缺格": ["2026-12-24", "持仓"]},  # 缺格的不算，也不出错
            "真钱": {"a": {"退出JST": "2026-12-23 23:59:59.000", "实付净额USDT": "-0.01921299"},
                    "b": {"退出JST": "2026-12-24 00:00:03.000", "净额": 0.5}, "c": {"退出JST": "2026-12-24 00:00:09.000", "净额": -0.2}}}
    root, state = site(tmp_path, {"halt-backup-v5/journal.ndjson": json.dumps(nav), "策略库/真钱/trades.json": json.dumps(deals)}, book)
    board = root/"明山看板.md"
    line = ("今天的数　2026-12-24 真钱 2 笔，净收益 0.3 USDT。累计 3 笔，净收益 0.28078701 USDT，离峰值回撤 10.0000%。"
            "本季策略平仓 2 天，满 30 天才算 95% 下限。"
            "另有 1 笔已平、待入账。今天通过独立检验的候选 1 个。")
    front = "# 明山看板 ｜ 账户全停\n已通过\n等信号\n{}\n等明山的事　没有\n\n已通过　旧流水\n\n## 今天\n{}"
    board.write_text(front.format("今日不同题　471,149 道", "- 一条"))
    for _ in range(3): ops.board.daily(root, state)
    assert page_of(board) == front.format(line, "- 一条\n")
    (state/"online").mkdir(exist_ok=True)
    (state/"online/额度-御史.txt").write_text("御史额度：五小时剩 10%。")
    (state/"online/额度-大将军.json").write_text('{"级": 2, "话": "大将军额度：敞开干。"}')
    ops.board.daily(root, state)
    assert page_of(board) == front.format(line + "大将军额度：敞开干。御史额度：五小时剩 10%。", "- 一条\n")
    # 净值账和成交都读不到，别的数照出。
    for file in (state/"halt-backup-v5/journal.ndjson", root/"策略库/真钱/trades.json"): file.write_text("{坏")
    ops.board.daily(root, state)
    assert "真钱开仓和持仓读不到。平仓入账 2 笔，净收益 0.3 USDT" in board.read_text() and "回撤读不到" in board.read_text().replace(" ", "") and "待入账" not in board.read_text()
    # 空板也先有标题。提醒挂在标题上，下一分钟不能被这行盖掉。
    board.write_text("")
    ops.board.daily(root, state)
    ops.board.add("异常", "账户全停", 1, root=root)
    ops.board.daily(root, state)
    text = board.read_text().splitlines()
    assert text[0] == "# 明山看板 ｜ 账户全停" and [v.startswith("今天的数") for v in text].count(True) == 1


def test_today_counts_kinds():
    from string import ascii_uppercase
    assert [ops.board.kind(k) for k in ("稳定币增发-01", "WM01", "R166-167", "FlowRank01", "DOGE", "R112")] == ["稳定币增发", "", "", "", "", ""]
    assert all(ops.board.kind(f"{k}-02") == k for k in ascii_uppercase)


NIGHT = 1798038000000  # 日本时间 2026-12-24 零点，毫秒


def order(at, filled=1.0, side="buy", is_open=False):
    return dict(ft_order_side=side, filled=filled, is_open=is_open, order_timestamp=at, order_filled_timestamp=None if is_open or not filled else at)


def trade(number, *orders, short=False, closed=None):
    # 照原生导出的写法：撤掉没成交的单不列，还挂着的单不算成交。
    done = [o["order_filled_timestamp"] for o in orders if o["ft_order_side"] == ("sell" if short else "buy") and o["order_filled_timestamp"]]
    return dict(trade_id=number, is_open=closed is None, is_short=short, open_timestamp=orders[0]["order_timestamp"] if orders else NIGHT, close_timestamp=closed,
                open_fill_timestamp=min(done, default=None), nr_of_successful_entries=len(done), orders=list(orders), profit_abs=9.9)


PAID = {"旧": {"入场JST": "2026-12-23 01:00:00.000", "退出JST": "2026-12-23 09:00:00.000", "净额": -0.25}}
GONE = trade(1, order(NIGHT-82800000), order(NIGHT-54000000, side="sell"), closed=NIGHT-54000000)
@pytest.mark.parametrize("deals,paid,live,booked,late", [
    # 昨天平了一笔，今天新开一笔，还没平。浮盈不进净收益。
    ([GONE, trade(2, order(NIGHT+5000))], {}, "开仓成交 1 笔，现持仓 1 笔", "0 笔，净收益 0 USDT", 0),
    # 日本零点整算今天，差一毫秒算昨天。跨日拿着的，今天加仓也不再算开仓。
    ([GONE, trade(2, order(NIGHT))], {}, "开仓成交 1 笔，现持仓 1 笔", "0 笔，净收益 0 USDT", 0),
    ([GONE, trade(2, order(NIGHT-1), order(NIGHT+9000))], {}, "开仓成交 0 笔，现持仓 1 笔", "0 笔，净收益 0 USDT", 0),
    # 分批成交是一笔。做空看卖单。
    ([GONE, trade(2, order(NIGHT+1000), order(NIGHT+2000))], {}, "开仓成交 1 笔，现持仓 1 笔", "0 笔，净收益 0 USDT", 0),
    ([GONE, trade(2, order(NIGHT+1000, side="sell"), short=True)], {}, "开仓成交 1 笔，现持仓 1 笔", "0 笔，净收益 0 USDT", 0),
    # 挂着没成交、撤单没成交，都不算。撤掉的就算标成已平，也没有账可入。
    ([GONE, trade(2, order(NIGHT+1000, 0, is_open=True)), trade(3), trade(4, closed=NIGHT+3000)], {}, "开仓成交 0 笔，现持仓 0 笔", "0 笔，净收益 0 USDT", 0),
    # 成交了一部分、单还挂着，已经有仓。
    ([GONE, trade(2, order(NIGHT+1000, 0.4, is_open=True))], {}, "开仓成交 1 笔，现持仓 1 笔", "0 笔，净收益 0 USDT", 0),
    ([GONE, trade(2, order(NIGHT+1000, 0.4, "sell", True), short=True)], {}, "开仓成交 1 笔，现持仓 1 笔", "0 笔，净收益 0 USDT", 0),
    # 今天开今天平：没入账的报待入账，入了账的才有净收益。
    ([GONE, trade(2, order(NIGHT+1000), order(NIGHT+2000, side="sell"), closed=NIGHT+2000)], {}, "开仓成交 1 笔，现持仓 0 笔", "0 笔，净收益 0 USDT", 1),
    ([GONE, trade(2, order(NIGHT+1000), order(NIGHT+2000, side="sell"), closed=NIGHT+2000), trade(3, order(NIGHT+3000))],
     {"新": {"退出JST": "2026-12-24 00:00:02.000", "净额": 0.5}}, "开仓成交 2 笔，现持仓 1 笔", "1 笔，净收益 0.5 USDT", 0),
], ids=["reported", "midnight", "overnight", "batches", "short", "unfilled", "partial", "partial-short", "pending", "booked"])
def test_entries(tmp_path, monkeypatch, deals, paid, live, booked, late):
    monkeypatch.setattr(time, "time", lambda: NIGHT/1000 + 60)
    root, state = site(tmp_path, {"策略库/真钱/trades.json": json.dumps(deals)}, {"真钱": PAID | paid})
    board = root/"明山看板.md"
    board.write_text("# 明山看板 ｜ 账户全停\n走到哪\n卡在哪\n下一步\n今天的数　旧\n等明山的事　没有\n")
    for _ in range(2): ops.board.daily(root, state)
    page = page_of(board).splitlines()
    assert page[:4] + page[5:] == ["# 明山看板 ｜ 账户全停", "走到哪", "卡在哪", "下一步", "等明山的事　没有"]
    assert page[4].startswith(f"今天的数　2026-12-24 真钱{live}。平仓入账 {booked}。累计 {1 + len(paid)} 笔，净收益 {0.25 if paid else -0.25} USDT")
    assert ("待入账" in page[4]) == bool(late) and (not late or f"另有 {late} 笔已平、待入账。" in page[4])


@pytest.mark.parametrize("case,alarm", [("取证", True), ("长跑", True), ("平台等待", False),
                                        ("进程已退", True), ("过时未动", True)])
def test_watch_research_and_platform(tmp_path, monkeypatch, case, alarm):
    from ops.dispatch import yushi
    if case in ("平台等待", "过时未动"):
        root, state = site(tmp_path, {"host.json": '{"御史":"x"}'})
        monkeypatch.setattr(yushi, "budget", yushi.Budget())
        (state/"online").mkdir()
        now = time.time()
        with monkeypatch.context() as past:
            past.setattr(time, "time", lambda: now-7300)
            yushi.remember(state, wait=8000 if case == "平台等待" else 7200)
        os.utime(state/"online/额度-御史.txt", (now-7300,)*2)
        message = "御史 120 分钟没动"
    else:
        root, state = site(tmp_path, {"策略库/screen/每边10-甲/考过.txt": 362,
                                      "策略库/新料/续料-123/核对.md": ("查独立日", 0 if case == "取证" else 122),
                                      "ops/research/跑满.py": ""})
        probe = tmp_path/"bin/pgrep"
        command = "/Library/Application Support/bin/python ops/research/跑满.py 策略库/screen-甲 考 策略库/料/甲.py" if case == "长跑" else "/bin/sh ops/launchd/screen.sh"
        probe.write_text(f'#!/bin/sh\necho "{command}" | grep -Eq "$2"\n')
        probe.chmod(0o755)
        reason = {"取证": "只有取证，暂无排队题", "长跑": "仍在计算，尚未出成绩", "进程已退": "暂无排队题，也未见在考进程"}
        message = "开考停了，超过6小时没有新成绩，" + reason[case]
    ops.backup.watch(root, state)
    assert said(root) == [message] * alarm
    assert (state/"wake").exists() == alarm


def test_evidence_claim_only_counts_while_held(tmp_path):
    root, state = site(tmp_path, {"策略库/screen/每边8/考过.txt": 362})
    job = ("找证据", "读", "策略库/新料/续料-123/", "查")
    with roster.claim(state, job):
        ops.backup.watch(root, state)
        assert "只有取证" in said(root)[0] and (state/"wake").exists()
    (state/"wake").unlink()
    ops.backup.watch(root, state)
    assert "未见在考进程" in (root/"明山看板.md").read_text().splitlines()[0] and not (state/"wake").exists()


def test_six_hours_without_score_even_during_evidence(tmp_path):
    score = json.dumps(dict(原题=dict(开考=True, 成绩=-.5, 结论="停")))
    root, state = site(tmp_path, {
        "策略库/screen/原题/每边10-甲/考过.txt": (score[1:-1], 361),
        "策略库/screen/证据不全/每边10-甲/考过.txt": '"证据不全":{"开考":false,"成绩":null,"结论":"样本不足"}',
        "策略库/新料/续料-123/核对.md": "取证持续更新"})
    ops.backup.watch(root, state)
    assert any("开考停了" in line and "取证" in line for line in said(root))
    assert (state/"wake").exists()
