import fcntl, json, os, pytest, signal, subprocess, sys, time, ops.backup, ops.board
from pathlib import Path

HEAD, OLD = "a" * 40, "b" * 40
SPEC = "247_4_1_0_0_2_1_1_0"
ASK = f"军师，这个会话只做：审 PR #9，头提交 {HEAD}。读：AGENTS.md"
CLAIM = '{"任务": ["甲", "读", "写", "验"]}'


def picks(*rows):
    # 上一次能送的是持仓类。最近一次各行照 跑满.py 的写法，数字从略。
    old = f"2026-12-23 23:25:01\n先不送 挂单 跑满O 现在挑到的 没有\n能送 吃单 跑满O 滚动成绩 1.00，现在挑到的 {SPEC}\n"
    return {"策略库/screen/挑.txt": old + "2026-12-24 04:22:51\n" + "".join(f"{row} 滚动成绩 1.00，现在挑到的 {SPEC}\n" for row in rows)}


def site(tmp_path, change=(), book=None):
    # 本机的样子，全都刚写过。change 是 文件: 内容，或 文件: 几分钟前写的，None 是没有这个文件。
    root, state, data = tmp_path/"明山量化", tmp_path/"本机", tmp_path/"明山数据"
    files = {data/"binance/2026-12-24.csv": "", data/"bybit/2026-12-24.csv": "", data/"盘口/2026-12-24.csv": "",
             state/"halt-backup-v5/journal.ndjson": "", state/"host.json": json.dumps({"root": str(root)}),
             root/"明山看板.md": "# 明山看板　空仓\n已通过\n等信号\n今日不同题　471,149 道\n等明山的事　没有\n",
             root/"ops/research/登记.json": json.dumps({"独验登记": {"WM01": {}}, "独验": {}, "开发": {}, "真钱": {}} | (book or {}))}
    for name, text in dict(change).items():
        top = data if name.split("/")[0] in ("binance", "bybit", "盘口") else state if name.split("/")[0] in ("online", "halt-backup-v5") else root
        files[top/name] = text
    for path, text in files.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        if text is None: continue
        text, age = text if isinstance(text, tuple) else (text, 0) if isinstance(text, str) else ("", text)
        path.write_text(text)
        os.utime(path, (time.time() - 60 * age,) * 2)
    return root, state


def said(root):
    return [line.split("　**异常**　")[1].split(" <!--")[0] for line in (root/"明山看板.md").read_text().splitlines() if "**异常**" in line]


STUCK = "军师领了没交的活 120 分钟没动"
@pytest.mark.parametrize("change,book,alarms", [
    ({}, {}, []),
    # 录制和净值：到线前不报，过线就报。文件整个没了也算停。
    ({"binance/2026-12-24.csv": 2.8, "bybit/2026-12-24.csv": 2.8, "盘口/2026-12-24.csv": 64, "halt-backup-v5/journal.ndjson": 14}, {}, []),
    ({"binance/2026-12-24.csv": 3.1}, {}, ["binance 爆仓录制 3 分钟没动"]),
    ({"bybit/2026-12-24.csv": 3.1, "bybit/2026-12-23.csv": 900}, {}, ["bybit 爆仓录制 3 分钟没动"]),
    ({"盘口/2026-12-24.csv": 66}, {}, ["盘口录制 65 分钟没动"]),
    ({"盘口/2026-12-24.csv": None, "halt-backup-v5/journal.ndjson": 16}, {}, ["盘口录制 65 分钟没动", "丞相净值 15 分钟没动"]),
    # 锁着的时候守护不写净值账，不算停。
    *(({f"halt-backup-v5/{lock}": "", "halt-backup-v5/journal.ndjson": 900}, {}, []) for lock in ("halt", "continuity")),
    # 写作领了没交。交了、交了接管、没有领过、还在动的，都不报。
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/session.jsonl": 121}, {}, [STUCK]),
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/session.jsonl": 119}, {}, []),
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/session.jsonl": 200, "online/甲/result.json": 200}, {}, []),
    ({"online/甲/领写.json": (CLAIM, 200), "online/甲/已接管.json": 200}, {}, []),
    ({"online/甲/session.jsonl": 9000, "online/额度.json": ("{}", 9000)}, {}, []),
    # 别的军师在动，派工就没停。只有后台大将军在动，派工还是停了。
    ({"online/甲/领写.json": (CLAIM, 200), "online/乙/领写.json": (CLAIM, 200), "online/乙/session.jsonl": 1}, {}, []),
    ({"online/甲/领写.json": (CLAIM, 200), "online/后台/prompt.txt": "大将军，已持写锁。", "online/后台/session.jsonl": 1}, {}, [STUCK]),
    # 审查领了没交。审完删 repo；断电留下的 repo，头提交已有结论的不报。
    ({"online/审/prompt.txt": (ASK, 200), "online/审/session.jsonl": 121, "online/审/repo/a": "", "online/审查.csv": (f"p,8,{OLD},success,好\n", 200)}, {}, [STUCK]),
    ({"online/审/prompt.txt": (ASK, 200), "online/审/session.jsonl": 121, "online/审/repo/a": "", "online/审查.csv": (f"p,9,{HEAD},success,好\n", 200)}, {}, []),
    ({"online/审/prompt.txt": (ASK, 200), "online/审/session.jsonl": 121}, {}, []),
    ({"online/桌面/repo/a": "", "online/桌面/说明.md": 200}, {}, []),
    # 额度用尽在等的不算停。过了恢复时刻两小时还不动才算。
    ({"online/甲/领写.json": (CLAIM, 400), "online/额度.json": (json.dumps(dict(status="rejected", resetsAt=time.time()+9000)), 300)}, {}, []),
    ({"online/甲/领写.json": (CLAIM, 400), "online/额度.json": (json.dumps(dict(status="rejected", resetsAt=time.time()-7300)), 300)}, {}, [STUCK]),
    # 新料能送、独验没登记才叫，一类一行。挂单不送，上一次的不算，登记过的不叫。
    (picks("能送 挂单 跑满S", "先不送 吃单 跑满", "能送 吃单 跑满D", "能送 吃单 跑满O"), {}, ["跑满D 能送，独验还没登记", "跑满O 能送，独验还没登记"]),
    (picks("能送 吃单 跑满D", "能送 吃单 跑满O"), {"独验登记": {"WM01": {}, "O-01": {}}}, ["跑满D 能送，独验还没登记"]),
    (picks("能送 挂单 跑满O", "先不送 吃单 跑满O", "停这类 吃单 跑满S"), {}, []),
    # 最近一次吃单还没出来，沿用上一次。
    (picks(), {}, ["跑满O 能送，独验还没登记"]),
    # 旧料和配对题没有字母，规格进了台账就不叫。
    (picks("能送 吃单 配对"), {}, ["配对 能送，独验还没登记"]),
    (picks("能送 吃单 配对"), {"策略索引": {"甲": {"原因": SPEC + " 复核没过"}}}, []),
    # 一样读不懂，别的照查。
    ({"online/额度.json": "{坏", "online/甲/领写.json": CLAIM, "盘口/2026-12-24.csv": 66}, {}, ["盘口录制 65 分钟没动", "派工停没停查不了 JSONDecodeError"]),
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
        run = subprocess.run([sys.executable, "-B", "-c", f"import sys, ops.backup as b\nfrom pathlib import Path\ndef backup(state): {backup}\nb.backup = backup\nb.main(Path(sys.argv[1]), 2)", state],
                             cwd=Path(__file__).parents[1], capture_output=True, text=True, timeout=30)
    assert run.returncode == code and ("备份完" in run.stdout or "备份坏了" in run.stderr) and said(root) == ([] if held else ["binance 爆仓录制 3 分钟没动"])


def test_today(tmp_path, monkeypatch):
    # 日本时间 12 月 24 日 0 点 01 分，UTC 还是 23 日。昨天一笔，今天两笔，另有一笔已平没入账、一笔还开着。
    monkeypatch.setattr(time, "time", lambda: 1798038060)
    monkeypatch.setattr(ops.board, "liquidation_summary", lambda *_: "爆仓数据 新\n")
    nav = {"state": {"nav": {"value": "99/100", "peak": "11/10"}}}
    deals = [{"is_open": False}] * 4 + [{"is_open": True}]
    book = {"独验登记": {"D-01": {}}, "独验": {"WM01": ["2026-12-23", "换手", False], "O-01": ["2026-12-24", "持仓", True], "O-02": ["2026-12-24", "持仓", False], "S-01": ["2026-12-20", "现货", False],
            "缺格": ["2026-12-24", "持仓"]},  # 缺格的不算，也不出错
            "真钱": {"a": {"退出JST": "2026-12-23 23:59:59.000", "实付净额USDT": "-0.01921299"},
                    "b": {"退出JST": "2026-12-24 00:00:03.000", "净额": 0.5}, "c": {"退出JST": "2026-12-24 00:00:09.000", "净额": -0.2}}}
    root, state = site(tmp_path, {"halt-backup-v5/journal.ndjson": json.dumps(nav), "策略库/真钱/trades.json": json.dumps(deals)}, book)
    board = root/"明山看板.md"
    line = ("今天的数　2026-12-24 真钱 2 笔，净收益 0.3 USDT。累计 3 笔，净收益 0.28078701 USDT，离峰值回撤 10.0000%。"
            "另有 1 笔已平、待入账。新料三类，考了 2 类，过了 1 类。今天独验（考/过）持仓2/1。")
    front = "# 明山看板 ｜ 账户全停\n已通过\n等信号\n{}\n等明山的事　没有\n\n已通过　旧流水\n\n## 今天\n{}"
    board.write_text(front.format("今日不同题　471,149 道", "今日独验 旧\n爆仓数据 旧\n- 一条"))
    for _ in range(3): ops.board.daily(root, state)
    assert board.read_text() == front.format(line, "爆仓数据 新\n- 一条\n")
    # 净值账和成交都读不到，别的数照出。
    for file in (state/"halt-backup-v5/journal.ndjson", root/"策略库/真钱/trades.json"): file.write_text("{坏")
    ops.board.daily(root, state)
    assert "净收益 0.3 USDT" in board.read_text() and "回撤读不到" in board.read_text().replace(" ", "") and "待入账" not in board.read_text()
    # 空板也先有标题。提醒挂在标题上，下一分钟不能被这行盖掉。
    board.write_text("")
    ops.board.daily(root, state)
    ops.board.add("异常", "账户全停", 1, root=root)
    ops.board.daily(root, state)
    text = board.read_text().splitlines()
    assert text[0] == "# 明山看板 ｜ 账户全停" and [v.startswith("今天的数") for v in text].count(True) == 1
