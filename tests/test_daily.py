import fcntl, json, os, plistlib, pytest, re, shutil, signal, subprocess, sys, time, ops.backup, ops.board
from pathlib import Path
from ops.dispatch import roster

HEAD, OLD = "a" * 40, "b" * 40
SPEC = "水库顺_4_1_2_1_1_0"
ASK = f"军师，这个会话只做：审 PR #9，头提交 {HEAD}。读：AGENTS.md"
CLAIM = '{"任务": ["甲", "读", "写", "验"]}'
LIMIT = json.dumps(dict(status="rejected", resetsAt=time.time()+9000))


# 官方镜像里没有 git。假的只回 host 里几个文件写的：丞相在跑的「旧」、本机的 main 差不差（0 一样，1 不一样），main 最近一次提交的时刻。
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
    root, state, data = tmp_path/"明山量化", tmp_path/"本机", tmp_path/"明山数据"
    files = {data/"binance/2026-12-24.csv": "", data/"bybit/2026-12-24.csv": "",
             root/"策略库/真钱/trades.json": "[]", root/"策略库/真钱/risk/replay-2026-12-23.json": "[]", root/"策略库/真钱/risk/deploy.json": '{"commit": "旧"}',
             state/"host/旧.txt": "0", state/"host/main.txt": "0", state/"host/log.txt": "0", state/"halt-backup-v5/journal.ndjson": "", state/"host.json": json.dumps({"root": str(root)}),
             root/"明山看板.md": "# 明山看板　空仓\n已通过\n等信号\n今日不同题　471,149 道\n等明山的事　没有\n",
             root/"ops/research/登记.json": json.dumps({"独验登记": {"WM01": {}}, "独验": {}, "开发": {}, "真钱": {}} | (book or {}))}
    for name, text in dict(change).items():
        top = data if name.split("/")[0] in ("binance", "bybit", "okx") else state if name.split("/")[0] in ("online", "halt-backup-v5", "host") else root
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


def test_writer_slots(tmp_path):
    # 六份审查和九份写作能一起做。已经在办的只占自己这边的名额。
    reviews = [(str(i), HEAD) for i in range(7)]
    writes = [(name, "读", name + ".py", "验") for name in "甲乙丙丁戊己庚辛壬癸"]
    assert roster.choose(tmp_path, reviews, writes, set(), 6) == reviews[:6] + writes[:9]
    busy = {*reviews[:5], writes[0]}
    assert roster.choose(tmp_path, reviews, writes, busy, 6) == reviews[5:6] + writes[1:9]


def test_writer_quota(tmp_path):
    review, write = ("9", HEAD), ("甲", "读", "a.py", "验")
    def jobs(used, **limits):
        return roster.choose(tmp_path, [review], [write], set(), 6, used, **limits)
    assert jobs(.7) == [review, write]
    assert jobs(.99, claude=True) == [write]
    assert jobs(.69, codex=True) == [review, write]
    assert jobs(.7, codex=True) == [review]
    assert jobs(0, codex=True, claude=True) == []


def test_writer_history(tmp_path):
    # 已接管可能只是领取单旁的标记，也可能是唯一留下的单子。两种都不能重派，待续的要派。
    jobs = [(name, "读", name + ".py", "验") for name in "甲乙丙"]
    for job, note in zip(jobs, ("领写.json", "已接管.json", "待续.json")):
        work = tmp_path / "online" / job[0]
        work.mkdir(parents=True)
        (work / note).write_text(json.dumps({"任务": job}))
    (tmp_path / "online/甲/已接管.json").touch()
    assert roster.choose(tmp_path, [], jobs, set(), 6) == [jobs[2]]


REAL = os.environ["PATH"]
STUCK = "派出去没交的活 120 分钟没动"
@pytest.mark.parametrize("change,book,alarms", [
    ({}, {}, []),
    # 录制和净值：到线前不报，过线就报。文件整个没了也算停。
    ({"binance/2026-12-24.csv": 2.8, "bybit/2026-12-24.csv": 2.8, "halt-backup-v5/journal.ndjson": 14}, {}, []),
    ({"binance/2026-12-24.csv": 3.1}, {}, ["binance 强平录制 3 分钟没动"]),
    ({"bybit/2026-12-24.csv": 3.1, "bybit/2026-12-23.csv": 900}, {}, ["bybit 强平录制 3 分钟没动"]),
    ({"okx/2026-12-24.csv": 3.1}, {}, ["okx 强平录制 3 分钟没动"]),
    ({"okx/2026-12-24.csv": None}, {}, ["okx 强平录制 3 分钟没动"]),
    ({"binance/2026-12-24.csv": None, "halt-backup-v5/journal.ndjson": 16}, {}, ["binance 强平录制 3 分钟没动", "丞相净值 15 分钟没动"]),
    # 锁着的时候守护不写新账，收到同一份就刷新时刻（见 test_board.py）。时刻停了，就是没收到，照报。
    *(({f"halt-backup-v5/{lock}": "", "halt-backup-v5/journal.ndjson": age}, {}, ["丞相净值 15 分钟没动"] * (age > 15)) for lock in ("halt", "continuity") for age in (14, 16)),
    # 真钱成交、对答案。锁着的时候也照看。
    ({"策略库/真钱/trades.json": 14, "策略库/真钱/risk/replay-2026-12-23.json": 1550}, {}, []),
    ({"策略库/真钱/trades.json": 16, "halt-backup-v5/halt": ""}, {}, ["真钱成交 15 分钟没动"]),
    ({"策略库/真钱/risk/replay-2026-12-23.json": 1570}, {}, ["对答案 1560 分钟没动"]),
    ({"策略库/真钱/risk/replay-2026-12-23.json": None, "策略库/真钱/trades.json": None}, {}, ["真钱成交 15 分钟没动", "对答案 1560 分钟没动"]),
    # 丞相现场、本机后台和 main：改了还没换上，满 3 小时才报，各报各的。内容一样的，提交再旧也不报。换版记录读不出，说查不了，不耽误另一样。
    ({"host/旧.txt": "1", "host/main.txt": "1", "host/log.txt": f"{time.time() - 10000:.0f}\n"}, {}, []),
    ({"host/旧.txt": "1", "host/log.txt": f"{time.time() - 11000:.0f}\n"}, {}, ["现场和 main 满 3 小时还不一样"]),
    ({"host/main.txt": "1", "策略库/真钱/risk/deploy.json": '{"bad": []}'}, {}, ["现场和 main停没停查不了 KeyError", "本机和 main 满 3 小时还不一样"]),
    ({"host/main.txt": "128"}, {}, ["本机和 main停没停查不了 ValueError"]),
    # 写作领了没交。交了、历史上已接管、没有领过、还在动的，都不报。
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/session.jsonl": 121}, {}, [STUCK]),
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/session.jsonl": 119}, {}, []),
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/session.jsonl": 200, "online/甲/result.json": 200}, {}, []),
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/已接管.json": 200}, {}, []),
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
    (picks("能送 挂单 新闻", "先不送 吃单 锚定币", "能送 吃单 代币进出"), {}, ["大单 能送，独验还没登记", "代币进出 能送，独验还没登记"]),
    (picks("能送 吃单 代币进出"), {"独验登记": {"WM01": {}, "大单-01": {}}}, ["代币进出 能送，独验还没登记"]),
    (picks("能送 吃单 代币进出"), {"独验登记": {"大单-01": {}}, "开发": {"代币进出": {"结论": "停"}, "OI01": ["停止", "持仓量"]}}, []),
    (picks("能送 挂单 大单", "先不送 吃单 大单", "停这类 吃单 新闻"), {}, []),
    # 这一次还没出来，沿用上一次。规格进了台账、题号没登记的照叫。
    (picks(), {}, ["大单 能送，独验还没登记"]),
    (picks(), {"策略索引": {"甲": {"原因": SPEC + " 复核没过"}}}, ["大单 能送，独验还没登记"]),
    # 出题：25 小时没有新成绩就报。刚动过的、还没有成绩目录的不报。
    ({"策略库/screen/每边10-甲/跑满/吃单-甲.npz": 1500}, {}, ["出题 1440 分钟没动"]),
    ({"策略库/screen/每边10-甲/跑满/吃单-甲.npz": 1430, "策略库/screen/每边8/跑满/吃单-甲.npz": 9000}, {}, []),
    ({"策略库/screen/每边10-甲/成绩表.csv": 9000}, {}, []),
    # 新料的成绩在考场的类名底下，也算。
    ({"策略库/screen-官方宏观/大单/每边10-甲/跑满/吃单-甲.npz": 1500, "策略库/screen/每边8/跑满/吃单-甲.npz": 9000}, {}, ["出题 1440 分钟没动"]),
    ({"策略库/screen-官方宏观/大单/每边10-甲/跑满/吃单-甲.npz": 1430, "策略库/screen/每边8/跑满/吃单-甲.npz": 9000}, {}, []),
    # 一样读不懂，别的照查。
    ({"online/额度.json": "{坏", "online/甲/领写.json": CLAIM, "bybit/2026-12-24.csv": 66}, {}, ["bybit 强平录制 3 分钟没动", "派工停没停查不了 JSONDecodeError"]),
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


def test_header_follows_the_checks(tmp_path):
    # 好了就从首行去掉，别人写的一段不动，流水留着。同一天又坏了，首行再挂回来，不再叫醒。查不了的也一样。
    root, state = site(tmp_path, {"binance/2026-12-24.csv": 3.1, "策略库/真钱/trades.json": 16, "host/旧.txt": "128"})
    board, wake = root/"明山看板.md", state/"wake"
    board.write_text("# 明山看板　空仓 ｜ 录制 3 分钟没动过，人写的 ｜ 账户全停\n已通过\n")
    head, bad = "# 明山看板　空仓 ｜ 录制 3 分钟没动过，人写的 ｜ 账户全停", [
        "binance 强平录制 3 分钟没动", "真钱成交 15 分钟没动", "现场和 main停没停查不了 ValueError"]
    def look():
        wake.unlink(missing_ok=True)
        ops.backup.watch(root, state)
        return board.read_text().partition("\n")[0], wake.exists()
    assert look() == (" ｜ ".join([head, *bad]), True) and look() == (" ｜ ".join([head, *bad]), False)
    os.utime(root/"策略库/真钱/trades.json")
    (state/"host/旧.txt").write_text("0")
    assert look() == (f"{head} ｜ {bad[0]}", False)
    os.utime(root.parent/"明山数据/binance/2026-12-24.csv")
    assert look() == (head, False)
    os.utime(root/"策略库/真钱/trades.json", (time.time() - 1000,) * 2)
    assert look() == (f"{head} ｜ {bad[1]}", False) and said(root) == bad and "已通过" in board.read_text()


@pytest.mark.skipif(not shutil.which("git"), reason="官方镜像里没有 git，本机跑")
def test_behind_with_real_git(tmp_path, monkeypatch):
    # 真 git：只认给的那几处，比内容，时刻取最近一次碰到它们的提交。自己取 main，不碰派工用的 origin/main 和 FETCH_HEAD；连不上就拿上次的比。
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
    late = lambda live: [text[:2] for text in ops.backup.behind("现场", host, FOUR, live) + ops.backup.behind("本机", host, ["ops"])]
    commit("README.md", "1", 8)
    assert late(old) == []
    new = commit("ops/risk/a.py", "2", 4)
    commit("README.md", "2", 1)
    assert late(old) == ["现场", "本机"]
    (host/"ops/risk/a.py").write_text("2")
    assert late(new) == []
    commit("ops/risk/a.py", "3", 2)
    assert late(new) == []
    commit("ops/risk/a.py", "2", 0)
    assert late(new) == []
    assert git(host, "rev-parse", "origin/main") == before and not (host/".git/FETCH_HEAD").exists()
    far.rename(tmp_path/"断网")
    ops.backup.latest(host)
    assert late(new) == []
    four, = re.findall(r"^FOUR=\((.*)\)$", Path("ops/deploy/deploy.sh").read_text(), re.M)
    assert tuple(four.split()) == FOUR


def test_error_logs(tmp_path):
    # 八份 plist 都有错误日志，都在 trim 管的那几个名字里（出题的合在 screen.log）。超过 1 MB 留后一半，正开着写的接着写。
    render, = re.findall(r"```sh\n# launchd\n(.*?)\n```", Path("README.md").read_text(), re.S)
    out = Path(subprocess.check_output(["/bin/sh", "-c", render], text=True, env=dict(HOME=tmp_path, TMPDIR=tmp_path, PATH="/usr/bin:/bin")).strip())
    assert out.parent == tmp_path
    names = {file.stem.removeprefix("org.mingshan.quant."): plistlib.loads(file.read_bytes()) for file in out.glob("org.mingshan.quant.*.plist")}
    home = f"{tmp_path}/Library/Application Support/mingshan-quant/"
    assert all(v["Label"] == "org.mingshan.quant." + k for k, v in names.items()) and "@HOME@" not in str(names)
    args = {"check": "ops.dispatch", "junshi": "ops.dispatch.roster", **{f"liquidations.{k}": k for k in ("binance", "bybit", "okx")}}
    assert {k: names[k]["ProgramArguments"][-1] for k in args} == args
    assert {k: v["StandardErrorPath"] for k, v in names.items()} == {k: home + ("screen.log" if k == "screen" else f"launchd-{k}.err") for k in (*args, "backup", "screen", "unlock")}
    assert {names[k]["ProgramArguments"][0] for k in ("backup", "check", "junshi", "screen")} == {home + "python/bin/python3"}
    small, big = tmp_path/"launchd-check.err", tmp_path/"launchd-backup.err"
    small.write_text("短")
    with big.open("ab", buffering=0) as writer:
        writer.write(b"a" * (1 << 20) + b"end")
        ops.backup.trim(tmp_path)
        writer.write(b"more")
    assert small.read_text() == "短" and big.stat().st_size == (1 << 19) + 4 and big.read_bytes().endswith(b"endmore")


def test_again_next_day(tmp_path, monkeypatch):
    root, state = site(tmp_path, {"binance/2026-12-24.csv": 3.1})
    for day in ("2026-12-24", "2026-12-25"):
        monkeypatch.setattr(time, "strftime", lambda *_, day=day: day)
        ops.backup.watch(root, state)
    assert len(said(root)) == 2 and (root/"明山看板.md").read_text().partition("\n")[0].count("binance") == 1


# 真钱备份先做完。看板锁被人占着，新检查到时自己结束，不拖住下一分钟的备份；备份自己出错，也照样看停没停。
@pytest.mark.parametrize("backup,held,code", [("print('备份完', flush=True)", True, -signal.SIGALRM), ("print('备份完', flush=True)", False, 0), ("raise RuntimeError('备份坏了')", False, 1)])
def test_backup_first(tmp_path, backup, held, code):
    root, state = site(tmp_path, {"binance/2026-12-24.csv": 9})
    with (root/".board.lock").open("ab") as lock:
        if held: fcntl.flock(lock, fcntl.LOCK_EX)
        run = subprocess.run([sys.executable, "-B", "-c", f"import sys, ops.backup as b\nfrom pathlib import Path\ndef backup(state): {backup}\nb.backup = backup\nb.main(Path(sys.argv[1]), int(sys.argv[2]))", state, "2" if held else "10"],
                             cwd=Path(__file__).parents[1], capture_output=True, text=True, timeout=30)
    assert run.returncode == code and ("备份完" in run.stdout or "备份坏了" in run.stderr) and said(root) == ([] if held else ["binance 强平录制 3 分钟没动"])


def test_today(tmp_path, monkeypatch):
    # 日本时间 12 月 24 日 0 点 01 分，UTC 还是 23 日。昨天一笔，今天两笔，另有一笔已平没入账、一笔还开着。
    monkeypatch.setattr(time, "time", lambda: 1798038060)
    monkeypatch.setattr(ops.board, "liquidation_summary", lambda *_: "强平数据 新\n")
    nav = {"state": {"nav": {"value": "99/100", "peak": "11/10"}}}
    deals = [{"is_open": False}] * 4 + [{"is_open": True}]
    book = {"独验登记": {"D-01": {}}, "独验": {"WM01": ["2026-12-23", "换手", False], "大单-01": ["2026-12-24", "持仓", True], "大单-02": ["2026-12-24", "持仓", False], "D-01": ["2026-12-20", "盘口深度", False],
            "缺格": ["2026-12-24", "持仓"]},  # 缺格的不算，也不出错
            "真钱": {"a": {"退出JST": "2026-12-23 23:59:59.000", "实付净额USDT": "-0.01921299"},
                    "b": {"退出JST": "2026-12-24 00:00:03.000", "净额": 0.5}, "c": {"退出JST": "2026-12-24 00:00:09.000", "净额": -0.2}}}
    root, state = site(tmp_path, {"halt-backup-v5/journal.ndjson": json.dumps(nav), "策略库/真钱/trades.json": json.dumps(deals)}, book)
    board = root/"明山看板.md"
    line = ("今天的数　2026-12-24 真钱 2 笔，净收益 0.3 USDT。累计 3 笔，净收益 0.28078701 USDT，离峰值回撤 10.0000%。"
            "策略平仓 2 天，满 30 天才算 95% 下限。"
            "另有 1 笔已平、待入账。新料累计考了 2 类，今天过了 1 类。今天独验（考/过）持仓2/1。")
    front = "# 明山看板 ｜ 账户全停\n已通过\n等信号\n{}\n等明山的事　没有\n\n已通过　旧流水\n\n## 今天\n{}"
    board.write_text(front.format("今日不同题　471,149 道", "今日独验 旧\n强平数据 旧\n- 一条"))
    for _ in range(3): ops.board.daily(root, state)
    assert page_of(board) == front.format(line, "强平数据 新\n- 一条\n")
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


def test_strategy_days(tmp_path, monkeypatch):
    # 量成本和演练只进账户总账。按日本时间的退出日算，同日平两笔仍是一天。
    monkeypatch.setattr(time, "time", lambda: 1798038060)
    paid = {"20260131-量成本-1": {"退出JST": "2026-01-31 01:00:00", "净额": -10},
            "20260131-AllDown-2": {"退出JST": "2026-01-31 02:00:00", "实付净额USDT": "50"}}
    def report():
        return ops.board.today(tmp_path, {"真钱": paid, "独验": {}}, tmp_path)
    line = report()
    assert "累计 2 笔，净收益 40 USDT" in line and "策略平仓 0 天，满 30 天才算 95% 下限。" in line
    paid.update({f"202601{d:02}-SP02-{d+2}": {"退出JST": f"2026-01-{d:02} 01:00:00", "净额": 1} for d in range(1, 30)})
    paid["20260129-量成本.1-33"] = {"退出JST": "2026-01-29 23:00:00", "净额": -3}
    paid["旧"] = {"退出JST": "2026-01-29 23:59:59.999", "实付净额USDT": "30"}
    assert "策略平仓 29 天，满 30 天才算 95% 下限。" in report()
    paid["20260129-SP02-32"] = {"退出JST": "2026-01-30 00:00:00.000", "净额": 1}
    # 29 天各 1，另一天 31。日均 2，均值标准误 1。
    assert "策略净收益按平仓日算，95% 下限 0.04 USDT。2026-01-31 平仓已入账 2 笔，净收益 40 USDT。" in report()


def test_strategy_daily_zero(tmp_path):
    # 每天实付相抵为零，逐笔先转浮点会把下限报成正数。
    paid = {f"202601{d:02}-SP02-{3*d+i}": {"退出JST": f"2026-01-{d:02} 0{i}:00:00", "净额": net}
            for d in range(1, 31) for i, net in enumerate((0.1, 0.2, -0.3))}
    assert "策略净收益按平仓日算，95% 下限 0 USDT。" in ops.board.today(tmp_path, {"真钱": paid, "独验": {}}, tmp_path)


def test_today_counts_kinds():
    # 题号是 <类>-01 的才是新料，别的不数。D-01 是用类名以前登记的盘口。
    assert [ops.board.kind(k) for k in ("稳定币增发-01", "D-01", "WM01", "R166-167", "FlowRank01", "DOGE", "R112")] == ["稳定币增发", "盘口", "", "", "", "", ""]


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
    monkeypatch.setattr(ops.board, "liquidation_summary", lambda *_: "强平数据 新\n")
    root, state = site(tmp_path, {"策略库/真钱/trades.json": json.dumps(deals)}, {"真钱": PAID | paid})
    board = root/"明山看板.md"
    board.write_text("# 明山看板 ｜ 账户全停\n走到哪\n卡在哪\n下一步\n今天的数　旧\n等明山的事　没有\n")
    for _ in range(2): ops.board.daily(root, state)
    page = page_of(board).splitlines()
    assert page[:4] + page[5:] == ["# 明山看板 ｜ 账户全停", "走到哪", "卡在哪", "下一步", "等明山的事　没有"]
    assert page[4].startswith(f"今天的数　2026-12-24 真钱{live}。平仓入账 {booked}。累计 {1 + len(paid)} 笔，净收益 {0.25 if paid else -0.25} USDT")
    assert ("待入账" in page[4]) == bool(late) and (not late or f"另有 {late} 笔已平、待入账。" in page[4])
