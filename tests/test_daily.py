import fcntl, json, os, pytest, re, signal, subprocess, sys, time, ops.backup, ops.board
from pathlib import Path

HEAD, OLD = "a" * 40, "b" * 40
SPEC = "247_4_1_0_0_2_1_1_0"
ASK = f"军师，这个会话只做：审 PR #9，头提交 {HEAD}。读：AGENTS.md"
CLAIM = '{"任务": ["甲", "读", "写", "验"]}'


# 官方镜像里没有 git。假的只回 host 里几个文件写的：丞相在跑的「旧」、本机的 main 差不差（0 一样，1 不一样），main 最近一次提交的时刻。
@pytest.fixture(autouse=True)
def fake_git(tmp_path, monkeypatch):
    (tmp_path/"bin").mkdir()
    (tmp_path/"bin/git").write_text('#!/bin/sh\n[ "$1" != diff ] || exit "$(cat "${3##*/}.txt")"\ncat "$1.txt"\n')
    (tmp_path/"bin/git").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path/"bin"), prepend=os.pathsep)


def picks(*rows):
    # 上一次能送的是持仓类。最近一次各行照 跑满.py 的写法，数字从略。
    old = f"2026-12-23 23:25:01\n先不送 挂单 跑满O 现在挑到的 没有\n能送 吃单 跑满O 滚动成绩 1.00，现在挑到的 {SPEC}\n"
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
    # 「今天的数」带不带时分都行。
    return re.sub(r"(今天的数　\S+) \d\d:\d\d ", r"\1 ", board.read_text())


def said(root):
    return [line.split("　**异常**　")[1].split(" <!--")[0] for line in (root/"明山看板.md").read_text().splitlines() if "**异常**" in line]


STUCK = "军师领了没交的活 120 分钟没动"
@pytest.mark.parametrize("change,book,alarms", [
    ({}, {}, []),
    # 录制和净值：到线前不报，过线就报。文件整个没了也算停。
    ({"binance/2026-12-24.csv": 2.8, "bybit/2026-12-24.csv": 2.8, "halt-backup-v5/journal.ndjson": 14}, {}, []),
    ({"binance/2026-12-24.csv": 3.1}, {}, ["binance 强平录制 3 分钟没动"]),
    ({"bybit/2026-12-24.csv": 3.1, "bybit/2026-12-23.csv": 900}, {}, ["bybit 强平录制 3 分钟没动"]),
    ({"okx/2026-12-24.csv": 3.1}, {}, ["okx 强平录制 3 分钟没动"]),
    ({"okx/2026-12-24.csv": None}, {}, ["okx 强平录制 3 分钟没动"]),
    ({"binance/2026-12-24.csv": None, "halt-backup-v5/journal.ndjson": 16}, {}, ["binance 强平录制 3 分钟没动", "丞相净值 15 分钟没动"]),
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
    # 后加的类别同一个认法：登记过的不叫，规格进了台账、题号没登记的照叫。
    *(case for k in ops.board.kinds()[3:] for case in [
        (picks(f"能送 吃单 跑满{k}"), {"独验登记": {f"{k}-01": {}}}, []),
        (picks(f"能送 吃单 跑满{k}"), {"策略索引": {"甲": {"原因": SPEC + " 复核没过"}}}, [f"跑满{k} 能送，独验还没登记"])]),
    # 出题：25 小时没有新成绩就报。刚动过的、还没有成绩目录的不报。
    ({"策略库/screen/每边10-甲/跑满/吃单-甲.npz": 1500}, {}, ["出题 1440 分钟没动"]),
    ({"策略库/screen/每边10-甲/跑满/吃单-甲.npz": 1430, "策略库/screen/每边8/跑满/吃单-甲.npz": 9000}, {}, []),
    ({"策略库/screen/每边10-甲/成绩表.csv": 9000}, {}, []),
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
    book = {"独验登记": {"D-01": {}}, "独验": {"WM01": ["2026-12-23", "换手", False], "O-01": ["2026-12-24", "持仓", True], "O-02": ["2026-12-24", "持仓", False], "S-01": ["2026-12-20", "现货", False],
            "缺格": ["2026-12-24", "持仓"]},  # 缺格的不算，也不出错
            "真钱": {"a": {"退出JST": "2026-12-23 23:59:59.000", "实付净额USDT": "-0.01921299"},
                    "b": {"退出JST": "2026-12-24 00:00:03.000", "净额": 0.5}, "c": {"退出JST": "2026-12-24 00:00:09.000", "净额": -0.2}}}
    root, state = site(tmp_path, {"halt-backup-v5/journal.ndjson": json.dumps(nav), "策略库/真钱/trades.json": json.dumps(deals)}, book)
    board = root/"明山看板.md"
    line = ("今天的数　2026-12-24 真钱 2 笔，净收益 0.3 USDT。累计 3 笔，净收益 0.28078701 USDT，离峰值回撤 10.0000%。"
            "另有 1 笔已平、待入账。新料三类，考了 2 类，过了 1 类。今天独验（考/过）持仓2/1。")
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


@pytest.mark.parametrize("kind", [*ops.board.kinds()])
def test_today_counts_every_kind(tmp_path, kind):
    # 题号打头的字母是新料类别的都数，不是的不数。
    root, state = site(tmp_path)
    book = {"真钱": {}, "独验": {f"{kind}-01": ["2026-12-20", "料", True], "T-01": ["2026-12-20", "旧料", True], "WM01": ["2026-12-20", "换手", True]}}
    assert "考了 1 类，过了 1 类" in ops.board.today(root, book, state)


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
