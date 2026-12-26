"""出题这一段的回归：料文件的写法、挑、停、补资金费、策略文件怎么取料。数全是编的，不碰行情，不连网，不判卷。"""
import json
import pytest

STATE = ("KIND", "KEYS", "TEXT", "OWN", "SIG", "NAMES", "PARTS", "LINES")  # wear 会换掉的，测完还原
FAKE = '''"""假料。借 全场一个数，还 按币的，PEPE 从来没有。"""
from screen import np, pd, flat, single
import gzip
字 = "借还"
SITE = "https://fake.test/"


def table(text):
    return pd.Series([float(x) for x in text.decode().split()])


def 取数(hours, coins, get, folder):
    wave = pd.Series(np.arange(len(hours)) % 7 + 1., hours)
    return {"借": wave, "还": pd.DataFrame({c: wave + i for i, c in enumerate(coins) if c != "PEPEUSDT"})}


def 实盘(hours, coins, get, kept):
    kept["问过"] = kept.get("问过", 0) + 1
    text = get(SITE + "a", body={"到": str(hours[-1])}, 几="1")
    wave = table(text).set_axis(hours[-len(table(text)):]).reindex(hours)
    return {"借": wave, "还": pd.DataFrame({c: wave + i for i, c in enumerate(coins) if c != "PEPEUSDT"})}


def lift(x, n):
    return x - x.rolling(n, min_periods=24).mean()


SIG = {
题目}
'''
LINE = '    "假%s": ("通用", 0, lambda p, n: flat(p, lift(single(p.借), n)) + p.还),\n'
WORDS = "甲乙丙丁戊己庚辛壬癸子丑寅卯辰巳午未申酉戌亥天地玄黄宇宙洪荒日月盈昃"


def fake(folder, count=16, kind="假料", change=("", "")):
    path = folder / f"{kind}.py"
    path.write_text(FAKE.replace("题目", "".join(LINE % x for x in WORDS[:count])).replace(*change))
    return path


@pytest.fixture
def s(monkeypatch):
    monkeypatch.syspath_prepend("ops/research")
    import screen
    monkeypatch.setattr(screen, "WORKERS", 1)
    monkeypatch.setattr(screen, "PIPES", 1)
    monkeypatch.setattr(screen.cf, "ProcessPoolExecutor", screen.cf.ThreadPoolExecutor)
    monkeypatch.setattr(screen.cf.ThreadPoolExecutor, "map", staticmethod(map))
    for k in STATE:
        monkeypatch.setattr(screen, k, getattr(screen, k))
    return screen


@pytest.fixture
def full(s, tmp_path, monkeypatch):
    """跑满.py，台账和考场都在临时目录，假料已经接上。"""
    import 跑满
    s.wear(fake(tmp_path))
    monkeypatch.setattr(跑满, "__file__", str(tmp_path / "跑满.py"))
    monkeypatch.setattr(s, "shelter", lambda root: (0, tmp_path))
    (tmp_path / "跑满").mkdir()
    ledger(tmp_path)
    return 跑满


def ledger(folder, **more):
    (folder / "登记.json").write_text(json.dumps({"独验登记": {}, "独验": {}, "开发": {}} | more, ensure_ascii=False, indent=2))


def paper(full, folder, name, day, gap=False):
    """一份假成绩。day 是 顺、逆两条逐日净收益。gap 是最后一次挑时样本不够。"""
    s, np = full.s, full.np
    who = np.zeros((len(s.CUTS), 2, 7), int) + [[0] * 7, [1] + [0] * 6]
    past = s.past(day, day != 0)
    past[-1:] = -99 if gap else past[-1:]
    np.savez(folder / f"跑满/吃单-{name}.npz", past=past, path=np.broadcast_to(day, (len(s.CUTS), *day.shape)), who=who, best=np.zeros((2, 5)), spec=np.zeros((2, 7), int))


# 每行：题像不像（像就是甲很好，其余是同一条的变体）、几天有盈亏、最后一次挑时是不是只剩癸、台账里登记过哪几个信号、该打印的结论和挑到的。
@pytest.mark.parametrize("alike,days,last,gone,verdict,picked", [
    (False, 1187, False, "", "能送", 3),  # 都合格，挑三道
    (True, 1187, False, "", "能送", ["甲"]),  # 去重后剩两条，挑最好的
    (True, 1187, False, "甲", "停这类", 1),  # 最好的登记过，不再挑，只剩一条
    (True, 1187, False, WORDS[:16], "停这类", 0),  # 全登记过，一条不剩
    (True, 39, False, "", "停这类", 0),  # 只有 39 天有盈亏，样本都不够
    (True, 1187, True, "癸", "停这类", 0),  # 以前很好，最后一次剩下的登记过
])
def test_pick(full, tmp_path, monkeypatch, capsys, alike, days, last, gone, verdict, picked):
    s, np = full.s, full.np
    monkeypatch.setattr(full, "prove", lambda *_: None)
    z = np.random.default_rng(241).standard_normal((16, len(s.YEAR))) * .001
    rows = (np.r_[z[:1] + .0004, z[1] + .02 * z[1:]] if alike else z + .0002) * (np.arange(len(s.YEAR)) < days)
    for x, day in zip(WORDS, rows):
        paper(full, tmp_path, "假" + x, np.stack([day, -np.abs(day)]), gap=last and x != "癸")
    ledger(tmp_path, 策略索引={"旧": " ".join(f"复核没过的S假{x}顺_1_0_0_0_0_0" for x in gone)})
    full.pick(tmp_path)
    head, _, tail = capsys.readouterr().out.strip().partition("现在挑到的 ")
    got = [x.split("_")[0].strip("假顺") for x in tail.split() if x != "没有"]
    assert head.startswith(f"{verdict} 吃单 假料 滚动成绩 ") and not set(got) & set(gone)
    assert got == picked if isinstance(picked, list) else len(got) == picked


@pytest.mark.parametrize("count,edge,book,want", [
    (16, .03, {}, "先不送"),  # 满 16 个，后一半为正，机会不到五成，接着加信号
    (16, (.045, .12), {}, "先不送"),  # 挑到的只有一般好，全池再好也不帮它凑机会
    (31, (.045, 0), {}, "先不送"),
    (32, (.045, 0), {}, "停这类"),  # 加到 32 个还不到五成，停
    (32, (.1, 0), {}, "能送"),  # 一类里只有一个真的，别的后一半都平，照样送得出去
    (16, .08, {}, "能送"),
    (16, -.1, {}, "停这类"),
    (16, (-.01, .12), {}, "停这类"),  # 全池后一半都好，偏偏挑到的那个后一半亏
    (15, .1, {}, "先不送"),
    (16, .1, {"独验登记": {"假料-01": {"登记Issue": 1, "误判份额": .0125}}}, "考过"),
    (16, .1, {"开发": {"假料": {"结论": "停"}}}, "考过"),
])
def test_one_exam_per_kind(full, tmp_path, monkeypatch, capsys, count, edge, book, want):
    s, np, proved = full.s, full.np, []
    monkeypatch.setattr(full, "prove", lambda *x: proved.extend(x[-1]))
    s.wear(fake(tmp_path, count))
    ledger(tmp_path, **book)
    noise = np.random.default_rng(3).normal(0, 1, (count, len(s.YEAR)))
    for i, name in enumerate(s.NAMES[1:]):
        if isinstance(edge, tuple):  # 几乎同涨同跌，只留得下前面最好的第一个。两个数是它和其余的后一半均值，乘 22 就是 t
            day = noise[0] + .14 * noise[i]
            day[:-489] += (.26 if i == 0 else .02) - day[:-489].mean()
            day[-489:] += edge[i > 0] - day[-489:].mean()
        else:
            day = noise[i] + edge
        path = np.stack([day, day]) * .01
        if edge == -.1:
            path[:, :700] += .003
        paper(full, tmp_path, name, path)
    full.pick(tmp_path)
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert line.startswith(f"{want} 吃单 假料 "), line
    if edge == (-.01, .12): assert "后一半 -" in line, line
    elif edge not in (-.1, .1): assert (float(s.re.search(r"过检机会 (\d+)%", line)[1]) >= 50) == (want == "能送") and "后一半 -" not in line, line
    assert [s.label(x) for x in proved] == (line.split("现在挑到的 ")[1].split() if want == "能送" else [])  # 能送的才补对照


@pytest.mark.parametrize("both,last,ways,want", [
    (True, "假巳", (1, 0), "能送"),   # 16 个信号，31 个方向
    (False, "假巳", (0, 1), "能送"),  # 16 个信号，各只有一个方向
    (True, "假巳", (0, 0), "先不送"),  # 15 个信号，30 个方向
    (True, "假巳", (float("nan"), 0), "先不送"),
    (True, "动量", (1, 1), "先不送"),
])
def test_pick_counts_signals(full, tmp_path, monkeypatch, capsys, both, last, ways, want):
    """同名顺逆只算一次，空题和辅助用的动量不能凑数。"""
    s, np, proved = full.s, full.np, []
    monkeypatch.setattr(full, "prove", lambda *x: proved.extend(x[-1]))
    rows = np.random.default_rng(3).normal(.001, .01, (16, len(s.YEAR)))
    for name, day in zip(s.NAMES[1:-1], rows):
        paper(full, tmp_path, name, np.stack([day, -np.abs(day) * both]))
    paper(full, tmp_path, last, np.outer(ways, rows[-1]))
    full.pick(tmp_path)
    line = capsys.readouterr().out.strip()
    assert line.startswith(f"{want} 吃单 假料 "), line
    assert bool(proved) == (want == "能送")
    if not proved:
        assert "过检机会 0%" in line


def test_prove(full, tmp_path, monkeypatch, capsys):
    """没有成交就没有每笔收益，不能当成保本。"""
    from test_core import market
    s, np = full.s, full.np
    monkeypatch.setattr(s, "load", lambda *_: None)
    monkeypatch.setattr(s, "YEAR", np.full(2, 2024))
    cell = market(s, monkeypatch, np.ones((1, 48)))
    s.DATA.update(cell=cell, maker=-1., z=np.zeros((2, 1, 2, *cell.shape)), lack=np.zeros((2, cell.size), bool))
    with np.errstate(invalid="raise", divide="raise"):
        full.prove(tmp_path, tmp_path, .0016, "吃单", [("假甲顺", 0, 0, 0, 0, 0, 0)])
    row = full.pd.read_csv(tmp_path / "成绩表.csv").iloc[0]
    assert row["吃单笔数"] == 0 and row[["吃单每笔毛利bp", "吃单每笔净利bp"]].isna().all()
    assert "同钟平移" not in capsys.readouterr().out


def test_who_gets_examined(full, tmp_path, monkeypatch):
    """台账上停了的、送过检的、没写满 16 个信号的不考，写了信号名字的照考。考的是料文件里的全部信号，「动量」不算。"""
    s, queued = full.s, []
    s.np.savez(tmp_path / "panel.npz", **dict.fromkeys(s.FEED, [1.]))
    s.np.savez(tmp_path / "料.npz", **dict.fromkeys(s.KEYS, [1.]))
    monkeypatch.setattr(s, "panel", lambda root: {**s.np.load(root / "panel.npz"), **s.np.load(root / "料.npz")})
    def take(_, jobs):
        queued.extend(s.NAMES[i] for i, _, _ in jobs)
        raise StopIteration
    monkeypatch.setattr(full.cf.ThreadPoolExecutor, "map", staticmethod(take))
    def go(*names):
        queued.clear()
        with pytest.raises((StopIteration, SystemExit)):
            full.fill(tmp_path, "吃单", *names)
        return list(dict.fromkeys(queued))
    assert go() == s.NAMES[1:] and len(queued) == 80
    for book in ({"开发": {"假料": {"结论": "停"}}}, {"独验登记": {"假料-01": {}}}):
        ledger(tmp_path, **book)
        assert go() == [] and go("假乙") == ["假乙"]
    ledger(tmp_path, 开发={"假料": ["停止", "价格"], "别的": {"结论": "停"}}, 独验登记={"WM01": {}, "D-01": {}, "R166-167": {}})
    assert go() and full.tried() == {"盘口"} and full.done() == {"盘口", "别的"}
    s.wear(fake(tmp_path, 15))
    assert go() == []


def test_the_ledger_closes_every_old_kind(s):
    """考过的旧类都在台账「开发」里，写着停，换了尺子也不重考。一类一行，数都写全。"""
    import 跑满 as full
    rows = {k: v for k, v in json.loads(full.ledger())["开发"].items() if isinstance(v, dict)}
    assert {"持仓", "现货和标记价", "盘口", "币本位", "官方宏观", "链上拥堵", "上市时间", "公布日历", "稳定币增发", "链上借贷", "链上新池子"} <= rows.keys() <= full.done()
    assert all({"日期", "信号", "后一半", "过检机会", "结论"} <= v.keys() and v["信号"] >= 16 for v in rows.values())


def test_unmeasured_mode_is_not_a_loss(full, tmp_path):
    s, np, pd = full.s, full.np, full.pd
    full.judge(tmp_path)  # 换了尺子还一个没考，也写得出空表
    assert pd.read_csv(tmp_path / "成绩表.csv").empty
    names = s.NAMES[1:5]
    for name, modes in zip(names, ((-1, -99), (-99, -1), (-99, -99), (-1,))):
        for mode, grade in zip(s.MODES, modes):
            best = np.full((2, 5), -99.)
            if grade != -99:
                best[0] = [grade, 120, 90, .01, -.01]
            np.savez(tmp_path / "跑满" / f"{mode}-{name}.npz", best=best, spec=np.zeros((2, 7), int), past=np.full((len(s.CUTS), 2), -99.),
                     who=np.zeros((len(s.CUTS), 2, 7), int), path=np.zeros((len(s.CUTS), 2, len(s.YEAR))))
    full.judge(tmp_path)
    t = pd.read_csv(tmp_path / "成绩表.csv").set_index("信号")
    assert len(t) == 4 and list(t.loc[names, "判"]) == ["考过", "考过", "测不出", "考过"]
    assert t.loc[names[0], ["挂单笔数", "挂单每笔净利bp", "挂单规格"]].isna().all()
    assert t.loc[names[0], "吃单笔数"] == 120 and t.loc[names[0], "吃单规格"] == "假甲顺_0_0_0_0_0_0"
    assert pd.read_csv(tmp_path / "出题看.csv")["前段规格"].isna().all()


def test_one_kind_from_file_to_board(full, tmp_path, monkeypatch, capsys):
    """加一类只多一个文件：跑满.py 判停、认考过，备份认登记，看板数类数，全照类名走。哪处自己写死了类别就红。"""
    import ops.backup, ops.board
    s, np = full.s, full.np
    monkeypatch.setattr(full, "prove", lambda *_: None)
    picks = tmp_path / "挑.txt"
    def go(edge):
        day = np.random.default_rng(3).normal(edge, .01, (16, len(s.YEAR)))
        for name, x in zip(s.NAMES[1:], day):
            paper(full, tmp_path, name, np.stack([x, -np.abs(x)]))
        full.pick(tmp_path)
        with picks.open("a") as f:
            f.write("2026-12-26 03:00:00\n" + capsys.readouterr().out)
        return ops.backup.unsent(picks, tmp_path / "登记.json")
    assert go(-.01) == [] and "停这类 吃单 假料 " in picks.read_text()
    assert go(.002) == ["假料 能送，独验还没登记"]
    ledger(tmp_path, 开发={"假料": {"结论": "停"}})
    assert ops.backup.unsent(picks, tmp_path / "登记.json") == []
    ledger(tmp_path, 独验登记={"假料-01": {"误判份额": .0125}})
    assert ops.backup.unsent(picks, tmp_path / "登记.json") == [] and go(.002) == [] and picks.read_text().splitlines()[-1].startswith("考过 吃单 假料 ")
    assert "新料累计考了 1 类，今天过了 0 类" in ops.board.today(tmp_path, {"真钱": {}, "独验": {"假料-01": ["2026-12-20", "假", False]}}, tmp_path)


@pytest.mark.parametrize("kind,change,word", [
    ("假料2", ("", ""), "类名"), ("假_料", ("", ""), "类名"), ("持仓", ("", ""), "类名"),
    ("假料", ('字 = "借还"', '字 = "借借"'), "字要一个汉字"), ("假料", ('字 = "借还"', '字 = "借x"'), "字要一个汉字"),
    ("假料", ("def 实盘(", "def 实操("), "没有 实盘"), ("假料", ("def 取数(", "def 取("), "没有 取数"),
    ("假料", ('"假乙"', '"假 乙"'), "空格"), ("假料", ('"假乙"', '"假_乙"'), "空格"), ("假料", ('"假乙"', '"假甲"'), "重名，后一个"), ("假料", ('"假乙"', '"动量"'), "重名，后一个"),
    ("假料", ("def lift(x, n)", "def drift(x, n)"), "函数和 screen.py 的重名：drift"),
    ("假料", (LINE % "乙", '    "假乙": ("通用", 0, lambda p, n: drift(p, p.r, n)),\n'), "没用到这一类的字：假乙"),
])
def test_wear_refuses(s, tmp_path, kind, change, word):
    """料文件写错当场报，不等考完才发现少考一个、读错一张表。"""
    path = fake(tmp_path, kind=kind, change=change)
    with pytest.raises(ValueError, match=word):
        s.wear(path)


def test_wear_swaps_the_whole_kind(s, tmp_path):
    """换一类，先前那类一点不留；工人进程照主进程手上那份接，不重读文件。信号里提到别的信号，跟着抄。"""
    s.wear(fake(tmp_path))
    first, text = list(s.NAMES), s.TEXT
    s.wear(fake(tmp_path, 3, "另一类", ('字 = "借还"', '字 = "借还存"')))
    assert (s.KIND, s.KEYS, s.NAMES) == ("另一类", "借还存", first[:4])
    (tmp_path / "假料.py").write_text("坏的")
    s.wear(tmp_path / "假料.py", text)
    assert (s.KIND, s.KEYS, s.NAMES) == ("假料", "借还", first) and s.letters(["假甲"]) & set("借还存k") == set("借还")
    line, body = s.code(["假甲"])
    assert line.count("lambda") == 1 and "def lift(" in body and "def flat(" in body and "取数" not in body and "gzip" not in body and "def drift(" not in body


def test_tables_are_checked(s, tmp_path):
    """取回来的表：小时错一格是偷看，不大于零的会被当成没有，字对不上是写错，都不收。从来没有的币那列空着。"""
    pd = s.pd
    s.wear(fake(tmp_path))
    hours, coins = pd.date_range("2024-04-01", periods=48, freq="h"), ["BTCUSDT", "PEPEUSDT", "ETHUSDT"]
    got = s.tables(hours, coins, tmp_path)
    assert list(got) == ["借", "还"] and all(list(x) == coins and x.index.equals(hours) for x in got.values())
    assert got["还"]["PEPEUSDT"].isna().all() and (got["还"]["ETHUSDT"] == got["借"]["BTCUSDT"] + 2).all()
    good = s.OWN.取数
    for spoil in (lambda x: x.set_axis(hours + pd.Timedelta("1h")), lambda x: x - 1):
        s.OWN.取数 = lambda *a: {k: spoil(x) for k, x in good(*a).items()}
        with pytest.raises(ValueError, match="假料 的 借"):
            s.tables(hours, coins, tmp_path)
    s.OWN.取数 = lambda *a: {"借": good(*a)["借"]}
    with pytest.raises(ValueError, match="该是 借还"):
        s.tables(hours, coins, tmp_path)


def test_only_what_changed_is_fetched_again(s, tmp_path, monkeypatch):
    """三段分开取，行情面板一个字节不动。取数函数、原料和币都没变就不再取；改了公式、写了「实盘」也不重取；原料换了、取数函数改了才重取。"""
    np, asked, real = s.np, [], s.tables
    (tmp_path / "考场").mkdir()
    np.savez(tmp_path / "考场/panel.npz", coins=["BTCUSDT", "PEPEUSDT"], c=np.ones((len(s.HOURS), 2)), 借=np.full((len(s.HOURS), 2), 9.))  # 旧行情表里还留着以前那类的「借」
    panel = (tmp_path / "考场/panel.npz").read_bytes()
    monkeypatch.setattr(s, "tables", lambda hours, *a: asked.append((hours[0], hours[-1])) or real(hours, *a))
    def go(*change):
        asked.clear()
        s.wear(fake(tmp_path, change=change or ("", "")))
        s.gather(tmp_path / "考场")
        return len(asked)
    assert go() == 3 and asked == [(s.HOURS[a], s.HOURS[b - 1]) for a, b in s.blocks(len(s.HOURS))]
    with np.load(tmp_path / "考场/假料/料.npz") as book:
        assert book["借"].shape == (len(s.HOURS), 2) and (book["借"][s.SEG] == 1).all() and np.isnan(book["还"][:, 1]).all()
    assert (s.panel(tmp_path / "考场")["借"][s.SEG] == 1).all()  # 字重了认这一类自己的，不认旧表的
    assert go() == 0 and go("min_periods=24", "min_periods=48") == 0 and go("text = get(", "text = get (") == 0
    (tmp_path / "考场/假料/料/甲.csv").write_text("新的")
    assert go() == 3 and go() == 0 and go("% 7 + 1.", "% 9 + 1.") == 3
    with pytest.raises(ValueError, match="假料 的 借、还 整张是空的"):
        go("% 7 + 1.", "% 7 + np.nan")
    assert (tmp_path / "考场/panel.npz").read_bytes() == panel and sorted(s.panel(tmp_path / "考场")) == sorted(["coins", "c", "sign", "借", "还"])


@pytest.fixture
def scanned(s, monkeypatch):
    import 跑满 as full
    np, asked = s.np, []
    def scan(job):
        asked.append(s.NAMES[job[0]])
        return np.zeros((2, 5)), np.zeros((2, 7), int), np.zeros((1, 2)), np.zeros((1, 2, 3)), np.zeros((1, 2, 7), int)
    monkeypatch.setattr(full, "scan", scan)
    return asked


@pytest.mark.parametrize("case", ["grade", "scan", "过期", "判中断", "挑中断", "缺本类", "对照中断", "剔除变化", "撤回剔除", "无关登记", "已剔除", "删入选", "删未选"])
def test_grade_cache(full, tmp_path, monkeypatch, scanned, case):
    """只给假成绩和模拟回执，不执行挑选。成绩过期后只跳过已经判挑完的同一批。"""
    s = full.s
    monkeypatch.setattr(s, "panel", lambda _: dict.fromkeys(s.FEED + s.KEYS, s.np.zeros(1)))
    root = tmp_path / "考场"
    drop = {"删入选": "甲", "删未选": "午"}.get(case)
    if drop:
        s.wear(fake(tmp_path, 17))
    names = s.NAMES[1:]
    def go():
        scanned.clear()
        full.fill(root)
        return set(scanned)
    assert go() == set(names) and not go()
    files = sorted((tmp_path / "跑满").glob("*.npz"))
    old = full.time.time() - (8 * 86400 if case == "过期" else 7200)
    for file in files[:-1]:
        full.os.utime(file, (old, old))
    assert not go()
    full.os.utime(files[-1], (old, old))
    if case in ("grade", "scan"):
        scan = full.scan
        monkeypatch.setattr(full, case, (lambda job: scan(job)) if case == "scan" else (lambda *_: None))
        assert go() == set(names)
        return
    spec = "假甲顺_1_0_0_0_0_0"
    if case in ("剔除变化", "无关登记", "已剔除"):
        ledger(tmp_path, 策略索引={"旧": "S" + (spec.replace("假甲", "别类") if case == "无关登记" else spec)})
    table, early = tmp_path / "成绩表.csv", tmp_path / "出题看.csv"
    proved = case not in ("对照中断", "已剔除", "撤回剔除", "删未选")
    rows = "".join(f"{x},测不出,\n" for x in names[1:])
    table.write_text(f"信号,判,吃单规格\n假甲,考过,{spec}\n" + rows + (f"假甲,能送,{spec}\n" if proved else ""))
    if case != "判中断":
        early.write_text("信号,成交,前段成绩,前段规格\n假甲,吃单,1," + spec + "\n")
        full.os.utime(early, (old + 60, old + 60))
    stamp = old + (150 if proved else 60)  # 能送时原生对照会在挑的时间戳之后补进表
    full.os.utime(table, (stamp, stamp))
    picks = tmp_path / "screen/挑.txt"
    picks.parent.mkdir()
    when = lambda offset: full.time.strftime("%Y-%m-%d %H:%M:%S", full.time.localtime(old + offset))
    line = f"能送 吃单 假料 滚动成绩 2.21，过检机会 80%，现在挑到的 {spec}"
    if case in ("已剔除", "撤回剔除"):
        line = "先不送 吃单 假料 滚动成绩 0.00，过检机会 0%，已剔除 假甲，现在挑到的 没有"
    if case == "删未选":
        line = f"先不送 吃单 假料 滚动成绩 0.21，过检机会 10%，现在挑到的 {spec}"
    prior = "" if case == "缺本类" else f"{when(-60 if case == '挑中断' else 120)}\n{line}\n"
    prior += f"{when(180)}\n{line.replace('假料', '别类')}\n{when(240)}\n{line.replace('吃单', '挂单')}\n"
    picks.write_text(prior)
    if drop:
        with pytest.raises(SystemExit, match="没有新题"):
            go()
        s.wear(fake(tmp_path, 17, change=(LINE % drop, "")))
        assert len(s.NAMES[1:]) == 16 and "假" + drop not in s.NAMES
    if case in ("过期", "无关登记", "已剔除"):
        with pytest.raises(SystemExit, match="没有新题"):
            go()
    else:
        assert not go()  # 原来的 && 链可续判、续挑，不重考信号
    assert not scanned and picks.read_text() == prior


def test_ruler(s, tmp_path, monkeypatch):
    """规格、步长、切分日和压矩阵的算法分别改动，成绩目录和矩阵都不能沿用。"""
    s.np.savez(tmp_path / "panel.npz", **dict.fromkeys((*s.FEED[:7], "rank", "mark_open"), [1.]))
    home, stamp = s.nest(tmp_path), s.stamp(tmp_path)
    changes = [("AXES", s.AXES | {"持有": (16, *s.AXES["持有"][1:])}), ("STEP", 4), ("CUTS", s.CUTS + 1)]
    for fn in ("roll", "feature", "block", "press"):
        changes.append(("SOURCE", s.re.sub(rf"(def {fn}\(.*\):)", r"\1\n    return 0", s.SOURCE)))
    for key, value in changes:
        with monkeypatch.context() as patch:
            patch.setattr(s, key, value)
            assert s.nest(tmp_path) != home and s.stamp(tmp_path) != stamp


def test_a_new_kind_leaves_the_rest_alone(s, tmp_path, monkeypatch, scanned):
    """尺子不随料变，两类的成绩才能比。改一个信号只重考它；写「实盘」不重考；料的数变了、清洗改了，用到的都重考。"""
    import 跑满 as full
    np, asked = s.np, scanned
    root = tmp_path / "考场"
    (root / "假料").mkdir(parents=True)
    np.savez(root / "panel.npz", **dict.fromkeys((*s.FEED, "rank", "mark_open"), [1.]))
    monkeypatch.setattr(s, "shelter", lambda root: (0, root / "假料"))
    monkeypatch.setattr(s, "load", lambda *_: None)
    (root / "假料/跑满").mkdir()
    monkeypatch.setattr(full, "__file__", str(tmp_path / "跑满.py"))
    ledger(tmp_path)
    bare = s.ruler(root)
    def go(change=("", ""), value=1.):
        asked.clear()
        np.savez(root / "假料/料.npz", 借=[value], 还=[1.])
        s.wear(fake(tmp_path, change=change))
        full.fill(root)
        return sorted(set(asked)), s.stamp(root), s.ruler(root)
    first = go()
    assert len(first[0]) == 16 and first[2] == bare and go() == ([], *first[1:])
    assert go(("text = get(", "text = get (")) == ([], *first[1:])
    one = go((LINE % "乙", LINE.replace("lift(", "-lift(") % "乙"))
    assert one[0] == ["假乙"] and one[1] != first[1] and one[2] == bare
    again = go(value=2.)
    assert len(again[0]) == 16 and again[1] != first[1] and again[2] == bare
    source, basis = s.SOURCE, s.PARTS["basis"]
    monkeypatch.setattr(s, "SOURCE", source.replace("limit=3", "limit=4"))
    monkeypatch.setattr(s, "ZONE", s.ZONE.replace("limit=3", "limit=4"))
    assert "limit=3" in basis and s.ruler(root) != bare and len(go(value=2.)[0]) == 16


def test_rebuild_swaps_whole_files(s, tmp_path, monkeypatch):
    """重算矩阵时，别的进程读到的一直是旧的整份；算完换上新的，目录里只剩五个文件。工人进程手上没有这一类，照传过去的原文接。"""
    np, real, seen, n = s.np, s.feature, [], 24 * 60
    g = np.exp(np.random.default_rng(241).standard_normal((n, 9)).cumsum(0) * .01)
    np.savez(tmp_path / "panel.npz", coins=["BTCUSDT", *"ABCDEFGH"], rank=np.tile(np.arange(1., 10), (n, 1)), mark_open=g, **dict.fromkeys("ohlcvfp", g))
    for k, v in dict(HOURS=s.HOURS[:n], SEG=np.array([0])).items():
        monkeypatch.setattr(s, k, v)
    den = tmp_path / "假料"
    s.wear(fake(tmp_path, 2))
    s.gather(tmp_path)
    s.prepare(tmp_path)
    old = {x: np.load(den / x) for x in ("signal.npy", "分格.npy")}
    s.wear(fake(tmp_path, 2, change=("return x - x", "return 2 * x - x")))
    text = s.TEXT
    def feature(job):
        seen.append(all(np.array_equal(np.load(den / x), v, equal_nan=True) for x, v in old.items()))
        s.TEXT = ""  # 像刚起的进程
        real(job)
    monkeypatch.setattr(s, "feature", feature)
    s.prepare(tmp_path)
    assert all(seen) and len(seen) == 5 and s.TEXT == text and s.NAMES == ["动量", "假甲", "假乙"]
    signal = np.load(den / "signal.npy")
    assert not np.array_equal(signal, old["signal.npy"], equal_nan=True) and signal.shape[0] == 3
    # 只给到第 150 格收盘，重算的强度和名次必须与整段矩阵同一格相同。
    grid, end = s.panel(tmp_path), 150 * s.STEP + 1
    frame = lambda k: s.pd.DataFrame(grid[k][:end], s.HOURS[:end], grid["coins"])
    p = s.basis({k: frame(k) for k in "ohlcvfp" + s.KEYS}, frame("rank"))
    for i, (_, level, make) in enumerate(s.SIG.values()):
        for j, hours in enumerate(s.AXES["回看"]):
            want = [x.iloc[-1] for x in s.standard(make(p, hours), level, p.pool)]
            np.testing.assert_allclose(signal[i, j, :, :, 150], want, rtol=1e-6)
    assert sorted(x.name for x in den.iterdir()) == sorted(["料", "料.npz", "signal.npy", "分格.npy", "price.npz", "signal.txt"])


# 真跑 build，月包和接口都是假的。X 每 8 小时交收，Y 每 4 小时、7 月 16 日才上市，Z 每 8 小时、8 月 10 日 9 点停牌。
# 每行：接口少给最后几次（None 是拒绝）、哪些月包没有。该得到：资金费每一格都对（有正有负有零）、问的时间都在开发段里、每问一次歇一秒、问了几次。
# 没取全就报缺在哪，被拒就停，不再敲，矩阵都不写。
@pytest.mark.parametrize("last,gone,want", [
    (0, [], 0),  # 月包都在，一次也不问
    (0, ["X-2022-08", "Y-2022-07", "Y-2024-04", "Z-2022-08"], 4),  # 段头、段尾、上市、停牌都碰到
    (0, ["X-2022-07", "X-2022-08", "X-2024-04"], 3),  # 一个月包都没有的币
    (1, ["X-2022-08"], "XUSDT 2022-08-31 16:00:00 起缺 1 次"),  # 只少最后一次
    (999, ["X-2024-04", "Z-2022-08"], "ZUSDT 2022-08-01 00:00:00 起缺 29 次"),  # 接口什么也没给
    (None, ["X-2022-07"], "HTTP Error 403: 问了 1 次"),
])
def test_missing_fees_are_fetched(s, tmp_path, monkeypatch, last, gone, want):
    np, pd, asked, naps = s.np, s.pd, [], []
    ms = lambda t: (t - pd.Timestamp(0)) // pd.Timedelta("1ms")
    clock = pd.date_range("2022-07-01", "2024-05-01", freq="h")  # 接口里什么时候都有数，开发段以外的也有
    hours = clock[(clock < "2022-09-01") | (clock >= "2024-04-01") & (clock < "2024-05-01")]
    born, dead = {"YUSDT": pd.Timestamp("2022-07-16 03:00")}, {"ZUSDT": pd.Timestamp("2022-08-10 09:00")}
    bill = {c: pd.DataFrame({0: ms(clock) + 7, 1: n, 2: (clock.day_of_year % 3 - 1) * 1e-4 * n}, clock)[(clock.hour % n == 0) & (clock > born.get(c, clock[0] - clock.freq))] for c, n in (("XUSDT", 8), ("YUSDT", 4), ("ZUSDT", 8))}
    real = {c: x[(x.index < dead.get(c, clock[-1])) & x.index.isin(hours)] for c, x in bill.items()}
    alive = {c: (hours < dead.get(c, clock[-1])) for c in bill}
    bars = {c: pd.DataFrame({0: ms(hours), **dict.fromkeys(range(1, 5), 1.), 5: alive[c] * 1., 8: alive[c] * 3, 9: alive[c] * .4}, hours)[hours >= born.get(c, clock[0])] for c in bill}
    for k, v in dict(HOURS=hours, SEG=np.array([0, 62 * 24]), MONTHS=["2022-07", "2022-08", "2024-04"]).items():
        monkeypatch.setattr(s, k, v)
    shop = {f"data/futures/um/monthly/{kind}/{c}/{hour}{m}.zip": x for kind, hour, book in (("klines", "1h/", bars), ("premiumIndexKlines", "1h/", bars), ("fundingRate", "", real))
            for c, table in book.items() for m, x in table.groupby(table.index.strftime("%Y-%m")) if hour or f"{c[0]}-{m}" not in gone}
    monkeypatch.setattr(s, "ls", lambda path, tag: [f"{path}{c}/" for c in bill] if tag == "Prefix" else [k for k in shop if k.startswith(path)])
    monkeypatch.setattr(s, "pack", lambda root, key: shop[key])
    monkeypatch.setattr(s.time, "sleep", naps.append)
    def urlopen(url, timeout):
        q = dict(x.split("=") for x in url.split("?")[1].split("&"))
        asked.append([int(q["startTime"]), int(q["endTime"])])
        if last is None:
            raise s.urllib.error.HTTPError(url, 403, f"问了 {len(asked)} 次", None, None)
        x = bill[q["symbol"]]
        x = x[x[0].between(*asked[-1])]
        x = x[:max(len(x) - last, 0)]
        return s.io.BytesIO(json.dumps([dict(fundingTime=int(t), fundingRate=f"{r:.8f}") for t, r in [*zip(x[0], x[2])] * 2]).encode())  # 同一批给两遍
    monkeypatch.setattr(s.urllib.request, "urlopen", urlopen)
    if isinstance(want, str):
        with pytest.raises((ValueError, s.urllib.error.HTTPError)) as oops:
            s.build(tmp_path)
        assert str(oops.value).split("：")[-1] == want and not list(tmp_path.iterdir())
        return
    s.build(tmp_path)
    assert np.allclose(np.load(tmp_path / "panel.npz")["f"], pd.DataFrame({c: x[2] for c, x in real.items()}, hours), 0, 1e-12, equal_nan=True)
    assert all(ms(hours[0]) <= a < b < ms(pd.Timestamp("2022-09-01")) or ms(pd.Timestamp("2024-04-01")) <= a < b < ms(clock[-1]) for a, b in asked) and sum(naps) == len(asked) == want


def test_cost(s, tmp_path, monkeypatch):
    monkeypatch.setattr(s, "__file__", str(tmp_path / "screen.py"))
    monkeypatch.setattr(s, "stamp", lambda root: "same")
    monkeypatch.setattr(s, "ruler", lambda root: "abc")
    (tmp_path / "signal.txt").write_text("same")
    s.np.savez(tmp_path / "panel.npz", **dict.fromkeys(s.FEED, [1]))
    old = tmp_path / "换档.csv"
    old.write_text("2024-01-01,30,18,18\n")
    ledger(tmp_path, 真钱={"假": {"cost_bp": [24] * 30}})
    assert s.shelter(tmp_path) == (.0016, tmp_path / "每边16-abc")
    monkeypatch.setattr(s, "SLIP", .0015)
    assert s.shelter(tmp_path) == (.002, tmp_path / "每边20-abc")
    assert old.read_text() == "2024-01-01,30,18,18\n"


@pytest.mark.parametrize("fail,turn", [("", False), ("lookahead-analysis", False), ("backtesting", False), ("", True)])
def test_native(s, tmp_path, monkeypatch, capsys, fail, turn):
    """两笔平价单先对齐，再把多单改空、空单晚平八小时。任一子命令报错都不能读旧导出。"""
    ns, spec, hours = s.types.SimpleNamespace, ("动量顺", 0, 0, 0, 0, 0, 0), s.HOURS[:64]
    monkeypatch.setattr(s, "HOURS", hours)
    monkeypatch.setattr(s, "SEG", s.np.array([0]))
    grid = dict.fromkeys((*s.FEED, "mark_open"), s.np.ones((len(hours), 1)))
    monkeypatch.setattr(s, "panel", lambda _: dict(grid, coins=["AUSDT"]))
    monkeypatch.setattr(s.pd.DataFrame, "to_feather", lambda *_: None)
    monkeypatch.setattr(s, "load", lambda *_: None)
    def play(_, spin, log):
        log[:2] = [(0, 1, 1, 9, 1, 0, 0, 1), (0, -1, 25, 33, 1, 0, 0, 1)]
        if turn:
            log[2:4] = [(0, -1, 17, 25, 1, 0, 0, 1), (0, 1, 49, 57, 1, 0, 0, 1)]
    monkeypatch.setattr(s, "play", play)
    date = lambda h: f"{hours[h]}+00:00"
    trades = [dict(pair="A/USDT:USDT", open_date=date(h), close_date=date(h + 8), is_short=h == 25,
                   open_rate=1, amount=1, profit_abs=-.0032, exit_reason="定时") for h in (1, 25)]
    calls = []
    def run(argv):
        calls.append(argv[0])
        if argv[0] == fail:
            raise SystemExit(2)
        if argv[0] == "backtesting":
            assert float(argv[argv.index("--fee") + 1]) == .0016
    def stats(path):
        assert not fail and calls == ["lookahead-analysis", "backtesting"]
        return {"strategy": {s.name(spec): {"trades": trades}}}
    modules = s.sys.modules
    monkeypatch.setitem(modules, "ccxt.async_support", ns(binance=ns(fetch_markets=None)))
    monkeypatch.setitem(modules, "freqtrade.exchange", ns(Binance=ns(load_leverage_tiers=None)))
    monkeypatch.setitem(modules, "freqtrade.optimize.analysis.lookahead", ns(LookaheadAnalysis=ns(prepare_data=None)))
    monkeypatch.setitem(modules, "freqtrade.data.btanalysis", ns(load_backtest_stats=stats))
    monkeypatch.setitem(modules, "freqtrade.main", ns(main=run))
    monkeypatch.setitem(modules, "freqtrade.commands", ns(Arguments=lambda argv: ns(get_parsed_arg=lambda: {"func": lambda args: run(argv)})))
    if fail:
        with pytest.raises(SystemExit) as error:
            s.native(tmp_path, [spec], 0)
        assert error.value.code == 2 and calls[-1] == fail
        return
    if turn:
        # 止损当根原生独自反手。第 17 小时同刻反向仍宽免。第 25 小时同向，晚平和第 49 小时少一笔各算一次。
        trades[0]["exit_reason"] = "stop_loss"
        trades.insert(1, dict(trades[1], open_date=date(9), close_date=date(17)))
        trades.insert(2, dict(trades[0], open_date=date(17), close_date=date(25), exit_reason="定时"))
    for lost in (1 if turn else 0, 2):
        calls.clear()
        s.native(tmp_path, [spec], 0)
        header, row = capsys.readouterr().out.strip().splitlines()[-2:]
        assert int(row.split()[1 + header.split().index("对不上")]) == lost
        if not turn:
            trades[0]["is_short"] = True
        trades[-1]["close_date"] = date(41)


@pytest.mark.parametrize("keys", [[], ["四月"], ["二月", "四月"]])
def test_listing_fragments(s, monkeypatch, keys):
    monkeypatch.setattr(s, "SUMS", {"四月": "a" * 32})
    monkeypatch.setattr(s, "get", lambda _: "".join(f"<Key>{x}</Key>" for x in keys).encode())
    assert s.ls("月包", "Key") == keys
    assert not set(keys) & s.SUMS.keys()  # 没有 ETag 的对象不能沿用上次的摘要


@pytest.mark.parametrize("case", ["相符", "不符", "分片"])
def test_listed_sum(s, tmp_path, monkeypatch, case):
    """翻页后仍认前一页的校验和。分片包不能沿用上次列目录时同名包的 MD5。"""
    prefix, buf = "data/futures/um/monthly/", s.io.BytesIO()
    first, key = prefix + "A.zip", prefix + "B.zip"
    with s.zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("B.csv", "a,b\n1,2\n")
    body = buf.getvalue()
    digest = s.hashlib.md5(body, usedforsecurity=False).hexdigest()
    tag = {"相符": digest.upper(), "不符": "0" * 32, "分片": digest + "-2"}[case]
    monkeypatch.setattr(s, "SUMS", {key: digest} if case == "分片" else {}, raising=False)
    pages = iter([f'<Contents><Key>{first}</Key><ETag>"{digest}"</ETag></Contents><NextMarker>{first}</NextMarker>',
                  f'<Contents><Key>{key}</Key><ETag>&quot;{tag}&quot;</ETag></Contents>'])
    checks = []
    def get(url):
        if "?" in url:
            return f'<ListBucketResult xmlns="urn:fake">{next(pages)}</ListBucketResult>'.encode()
        if url.endswith(".CHECKSUM"):
            checks.append(url)
            return s.hashlib.sha256(body).hexdigest().encode()
        return body
    monkeypatch.setattr(s, "get", get)
    assert s.ls(prefix, "Key") == [first, key]
    if case == "不符":
        with pytest.raises(ValueError, match="校验和不符"):
            s.pack(tmp_path, key)
        assert not list(tmp_path.rglob("B.zip"))
    else:
        assert s.pack(tmp_path, key).values.tolist() == [[1, 2]]
    assert checks == [f"{s.SITE}/{key}.CHECKSUM"] * (case == "分片")
    assert s.SUMS.get(first) == digest


@pytest.mark.parametrize("status", [404, 0])
def test_archive(s, monkeypatch, status):
    import http.client
    calls = []
    def open_one(url, timeout):
        calls.append(url)
        if status:
            raise s.urllib.error.HTTPError(url, status, "missing", {}, None)
        if len(calls) == 1:
            raise http.client.IncompleteRead(b"half")
        return s.io.BytesIO(b"complete")
    monkeypatch.setattr(s.urllib.request, "urlopen", open_one)
    monkeypatch.setattr(s.time, "sleep", lambda _: None)
    if status:
        with pytest.raises(s.urllib.error.HTTPError):
            s.get("archive")
        assert len(calls) == 1 and s.ask("archive", a=1) is None and calls[1] == "archive?a=1"  # 取数函数问到没有这个文件，是 None，不是出错
    else:
        assert s.get("archive") == b"complete" and len(calls) == 2


def live(s, monkeypatch, tmp_path, keys, pairs, bars, line=None, spec=("动量顺", 0, 0, 0, 0, 0, 0)):
    """把一道只用这几样料的假题写成策略，接上假行情，按实盘的样子跑。line 不给就把这几样加起来，给空的就照原来的公式。"""
    import runpy
    from freqtrade.enums import RunMode
    if line != "":
        monkeypatch.setitem(s.LINES, spec[0][:-1], f"('假题', 0, lambda p,n: {line or '+'.join(f'p.{k}' for k in keys)})")
    s.write(tmp_path, spec)
    name = s.name(spec)
    bot = runpy.run_path(str(tmp_path / (name + ".py")))[name]({"runmode": RunMode.DRY_RUN, "user_data_dir": str(tmp_path)})
    bot.dp = s.types.SimpleNamespace(current_whitelist=lambda: pairs, get_pair_dataframe=lambda p, *_: bars[p], market=lambda p: {"id": p, "active": True})
    return bot


# 在池的币缺最后一根就停开，只放过问清了确实没有的。每行：料、情形、该不该停。
@pytest.mark.parametrize("key,case,stop", [
    ("s", "没取到", True),  # 有现货对，一根也没取到
    ("s", "取到过又断", True),
    ("s", "没有现货对", False),
    ("s", "下架问清了", False),
    *((k, "没取到", True) for k in "kbqyziwxda"),
    *((k, "取到过又断", True) for k in "iwxda"),
    *((k, "这根问清了", False) for k in "iwxda"),
    *((k, "上一根问清了", True) for k in "iwxda"),
])
def test_missing_feed(s, monkeypatch, tmp_path, key, case, stop):
    dates = s.pd.date_range("2024-05-01", periods=241, freq="h", tz="UTC")
    table = s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))
    bot = live(s, monkeypatch, tmp_path, key, ["A"], {"A": table})
    bot.dp.get_pair_dataframe = lambda p, t="1h", kind="": table[:0 if kind == "mark" else None]
    last, hour = int(dates[-1].timestamp() * 1000), 3600000
    if case == "没有现货对":
        bot.dp.market = lambda _: None
    file = "持仓" if key in "iwx" else "深度"
    if case == "取到过又断":
        bot.spot, bot.extra = {"A/USDT": {last - hour: 1.}}, {file: {"A": {last - hour: {key: 1.}}}}
    if case != "没取到":
        bot.sure = {(file, "A"): last - hour * (case == "上一根问清了")}
    if case == "下架问清了":
        bot.spot = {"A/USDT": {last: s.np.nan}}
    bot.board(0)
    assert bool(bot.lack) == stop


# 真走 bot_loop_start：接口答了「没有」才算问清，出错、超时、只取到一半都不算。
@pytest.mark.parametrize("key", ["i", "d"])
@pytest.mark.parametrize("reply,stop", [("没有", False), ("出错", True), ("接口不在", None)])
def test_asked_and_none(s, monkeypatch, tmp_path, key, reply, stop):
    import requests
    dates = s.pd.date_range("2024-05-01", periods=241, freq="h", tz="UTC")
    bot = live(s, monkeypatch, tmp_path, key, ["A"], {"A": s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))})
    monkeypatch.setattr(s.time, "sleep", lambda _: None)
    def get(url, timeout, params):
        got = requests.Response()
        got.status_code = 404 if "/daily/" in url and reply != "出错" or reply == "接口不在" else 200 if reply == "没有" else 500
        got._content = b"[]"
        return got
    monkeypatch.setattr(requests, "get", get)
    bot.bot_loop_start(None)
    bot.board(0)
    assert bool(bot.lack) == (key == "i" if stop is None else stop)  # 盘口只有日包，没有接口


# 新进池的币：研究端只备进池前 40 天的日包，实盘能取到更早的也不用，两边长回看才是同一个数。
@pytest.mark.parametrize("key", ["i", "d"])
def test_feed_starts_where_the_study_does(s, monkeypatch, tmp_path, key):
    np, pd, late = s.np, s.pd, 72 * (key == "d")
    dates = pd.date_range("2024-05-01", periods=24 * 100, freq="h", tz="UTC")
    pairs, rng = [f"{i:02}" for i in range(24)], np.random.default_rng(279)
    size = np.tile(100. - np.arange(24), (len(dates), 1))
    size[24 * 65:, 22] = 1e6  # 第 66 天起放量，进池
    bars = {p: pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=size[:, i])) for i, p in enumerate(pairs)}
    full = pd.DataFrame(np.exp(rng.standard_normal(size.shape)), dates, pairs)
    bot = live(s, monkeypatch, tmp_path, key, pairs, bars, f"roll(p.{key}, 1200).mean()")
    clock = [int(t.timestamp() * 1000) for t in dates]
    bot.extra = {"持仓" if key == "i" else "深度": {p: {t: {key: x} for t, x in zip(clock, full[p])} for p in pairs}}
    seen, basis = [], bot.board.__func__.__globals__["basis"]
    monkeypatch.setitem(bot.board.__func__.__globals__, "basis", lambda g, rank: seen.append((g[key], rank)) or basis(g, rank))
    bot.board(0)
    got, rank = seen[0]
    monkeypatch.setattr(s, "HOURS", dates.tz_localize(None))
    monkeypatch.setattr(s, "SEG", np.array([0]))
    keep = pd.DataFrame(False, s.HOURS, pairs)
    for coin, day in s.wanted(rank.tz_localize(None), "2020-01-01"):
        keep.loc[day:day + pd.Timedelta("23h"), coin] = True
    keep = keep.shift(late, fill_value=False).values
    inside = (rank <= s.TOP).iloc[-1].values
    assert inside[22] and not keep[late:, 22].all() and not bot.lack
    assert (got.notna().values == keep)[late:, inside].all()


def service(s, says):
    """假的数据接口。says 收小时数，返回那几根的数，或者状态码。"""
    import requests
    asked = []
    def post(url, timeout, params, json):
        asked.append((url, params, json))
        got, word = requests.Response(), says(len(asked))
        got.status_code = word if isinstance(word, int) else 200
        got._content = b"" if isinstance(word, int) else word.encode()
        return got
    return post, asked


def closes(s, bot, pair, last):
    """到点的仓照常平。"""
    table = s.pd.DataFrame(dict(date=[last - s.pd.Timedelta("60h")] * 8 + [last.normalize()], way=1, score=1., vol=.01))
    bot.dp.get_analyzed_dataframe = lambda *_: (table, None)
    note, now = {}, last + s.pd.Timedelta("1h")
    trade = s.types.SimpleNamespace(is_short=False, open_rate=1., date_entry_fill_utc=now - s.pd.Timedelta("8h"), get_custom_data=lambda k, d=None: note.get(k, d), set_custom_data=note.__setitem__)
    return bot.custom_exit(pair, trade, now, 1., 0.) == "定时"


@pytest.mark.parametrize("late", [None, -1, 0])
def test_new_feed_in_the_strategy(s, monkeypatch, tmp_path, late):
    """料文件的「实盘」真走 bot_loop_start。取到就开，全场的数每个币一样，从来没有的币不挡别的；缺这一根、问不到、还没写，谁都不开，平仓照常。只问一轮，留着的字典下一根还在。"""
    import requests
    pairs = [f"{x}/USDT:USDT" for x in ("BTC", "ETH", "PEPE")]
    monkeypatch.setattr(s.time, "sleep", lambda _: None)
    dates = s.pd.date_range("2024-05-01", periods=241, freq="h", tz="UTC")
    table = s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))
    s.wear(fake(tmp_path))
    bars = dict.fromkeys(pairs, table)
    if late is not None:
        bars[pairs[late]] = table.iloc[:-1]  # 最后或最先分析的币慢一根
    bot = live(s, monkeypatch, tmp_path, "", pairs, bars, "", ("假甲顺", 1, 0, 0, 0, 0, 0))
    source = (tmp_path / "S假甲顺_1_0_0_0_0_0.py").read_text()
    assert '\n料类 = "假料"\n' in source and "import gzip" not in source and "取数" not in source and "from screen" not in source and 'for k in "借还"' in source
    now, analyzed = dates[-1].timestamp() + 3600, {}
    monkeypatch.setattr(s.time, "time", lambda: now)
    bot.dp.ohlcv = lambda pair, *a, **k: bars[pair].copy()
    bot.dp._set_cached_df = lambda pair, tf, df, **k: analyzed.update({pair: df})
    bot.dp._emit_df = lambda *_: None
    def go():
        bot.bot_loop_start(None)
        bot.analyze(pairs)
        return bool(bot.lack)
    def entries():
        return [analyzed[p].enter_long.iat[-1] for p in pairs]
    def unchanged():
        ready = analyzed.copy()
        assert not go() and len(asked) == 1 and all(analyzed[p] is ready[p] for p in pairs)
    monkeypatch.setattr(requests, "get", lambda *a, **k: 1 / 0)
    monkeypatch.setattr(requests, "post", service(s, lambda _: 503)[0])
    assert go() and bot.pause > now + 30 and bot.asked == 0 and closes(s, bot, pairs[0], dates[-1])
    assert not bot.populate_entry_trend(s.pd.DataFrame(dict(date=dates[-9:], way=1, score=1., vol=.01)), {})["enter_long"].any()
    assert not analyzed[pairs[0]].enter_long.iat[-1]
    pause = bot.pause
    wave = [str(1. + i % 7) for i in range(240)] + ["10.0"]  # 补齐后这一根有做多信号
    post, asked = service(s, lambda _: " ".join(wave))
    monkeypatch.setattr(requests, "post", post)
    last = int(dates[-1].timestamp() * 1000)
    now += 30
    assert go() and not asked
    now += 31
    go()
    assert asked == [("https://fake.test/a", {"几": "1"}, {"到": "2024-05-11 00:00:00"})]
    got = bot.extra["假料"]
    assert [got[pairs[2]][int(t.timestamp() * 1000)]["借"] for t in dates] == [float(x) for x in wave] and "还" not in got[pairs[2]][last]
    assert got[pairs[1]][last]["还"] == float(wave[-1]) + 1 and bot.sure == {("还", pairs[2]): last}
    assert (tmp_path / "假料.csv").read_text().splitlines()[1] == f"{pairs[1]},{last},{wave[-1]},{float(wave[-1]) + 1}"
    assert not bot.lack and entries() == ([0, 1, 0] if late == 0 else [1, 1, 0])
    unchanged()  # 各币时刻没动，不再取、不再算
    if late is not None:
        bars[pairs[late]] = table
        assert not go() and len(asked) == 1
        assert entries() == [1, 1, 0]
        cold = type(bot)(bot.config.copy())
        cold.dp, cold.extra, cold.sure = bot.dp, bot.extra, bot.sure  # 同一份原料冷算，其他币的强度也要一致
        for p in pairs:
            s.pd.testing.assert_frame_equal(analyzed[p], cold.analyze_ticker(table.copy(), {"pair": p}))
        unchanged()
    now += 3600
    table["date"] = dates + s.pd.Timedelta("1h")
    monkeypatch.setattr(requests, "post", service(s, lambda _: " ".join([*wave[:-1], "nan"]))[0])
    assert go() and bot.pause == pause and closes(s, bot, pairs[0], table.date.iat[-1])  # 问到了，这一根没有
    assert bot.kept == {"问过": 3}


@pytest.mark.parametrize("body", ["return None", "return {'借': 1}", "raise KeyError('坏')"])
def test_a_broken_feed_only_stops_entries(s, monkeypatch, tmp_path, body, capsys):
    """「实盘」还没写、写错了，都只是不开新仓，主循环不倒。"""
    dates = s.pd.date_range("2024-05-01", periods=241, freq="h", tz="UTC")
    path = fake(tmp_path)
    head, tail = path.read_text().split('    kept["问过"]')
    path.write_text(head + f"    {body}\n\n\ndef lift" + tail.split("def lift")[1])
    s.wear(path)
    bot = live(s, monkeypatch, tmp_path, "", ["A"], {"A": s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))}, "", ("假甲顺", 1, 0, 0, 0, 0, 0))
    bot.bot_loop_start(None)
    bot.board(0)
    assert bot.lack and bot.asked == 0 and "假料 没取到" in capsys.readouterr().out and closes(s, bot, "A", dates[-1])


def test_borrowed_names_do_not_reach_the_strategy(s, tmp_path):
    """公式和「实盘」用了 screen.py 里别的函数，策略文件里没有，实盘只会一直不开。写策略时就报。「取数」随便用。"""
    path = fake(tmp_path, change=("from screen import np", "from screen import get as pull, np"))
    s.wear(path)
    s.write(tmp_path, ("假甲顺", 1, 0, 0, 0, 0, 0))
    path.write_text(path.read_text().replace("text = get(SITE", "text = pull(SITE"))
    s.wear(path)
    with pytest.raises(ValueError, match="抄不进策略文件的：pull"):
        s.write(tmp_path, ("假甲顺", 1, 0, 0, 0, 0, 0))


def test_funding_price(s, monkeypatch, tmp_path):
    # BELUSDT 2024-04-10 16 UTC。成交开盘与标记开盘不同，用原生交收结果核对粗筛。
    from freqtrade.exchange import Exchange
    h = s.pd.date_range("2024-04-01", periods=720, freq="h")
    j = h.get_loc("2024-04-10 16:00")
    monkeypatch.setattr(s, "HOURS", h)
    monkeypatch.setattr(s, "SEG", s.np.array([0]))
    monkeypatch.setattr(s, "feature", lambda _: None)
    x = s.np.ones((len(h), 2))
    fees = s.np.full_like(x, s.np.nan)
    fees[j, 1], x[j, 1] = -0.00400859, 2.1758
    mark = x.copy()
    mark[j, 1] = 2.18022714
    native = Exchange.combine_funding_and_mark(
        s.pd.DataFrame(dict(date=h, funding_rate=fees[:, 1])).dropna(),
        s.pd.DataFrame(dict(date=h, open=mark[:, 1])))
    def prepare():
        s.np.savez(tmp_path / "panel.npz", coins=["BTCUSDT", "BELUSDT"], rank=x, o=x, h=x, l=x, c=x, f=fees, q=x, v=x, mark_open=mark)
        s.press(tmp_path, tmp_path)
    prepare()
    with s.np.load(tmp_path / "price.npz") as price:
        assert price["f"][1, j] == pytest.approx(native["_ff_fee_per_unit"].iat[0], abs=1e-14)
    mark[j, 1] = s.np.nan
    with pytest.raises(ValueError, match="标记开盘价"):
        prepare()


def test_recent_gap_blocks_only_dependent_entry(s, monkeypatch, tmp_path):
    np, got = s.np, []
    s.wear(fake(tmp_path, 1))
    monkeypatch.setattr(s, "DATA", dict(z=np.ones((2, 3, 2, 1, 3)), rank=np.ones((1, 3)), lack=np.array([[False, True, False], [False, False, False]]), maker=-1))
    monkeypatch.setattr(s, "fight", lambda e, *_: got.append(e.tolist()[0]) or [np.zeros((1, 1))])
    for word in "动量顺", "假甲顺", "假甲逆":
        s.play((word, 0, 0, 0, 0, 0, 0), np.zeros(1, int))
    assert got == [[1, 0, 1], [1, 1, 1], [-1, -1, -1]]


def test_shared_number_in_standard(s, monkeypatch):
    """全场共用的数：名次人人是 0，「截面」一笔不开；强度人人一样，「时序」和「全场」全池同进同出。净持仓、利率加了常数再存，信号一个数不变；不加，负的那些全没了。"""
    np, pd = s.np, s.pd
    hours, coins = pd.date_range("2021-01-01", periods=2400, freq="h"), [f"{i:02}" for i in range(12)]
    wave = np.sin(np.arange(2400) / 90) - .5
    rank = pd.DataFrame(np.tile(np.arange(1., 13), (2400, 1)), hours, coins)
    price = pd.DataFrame(np.exp(np.random.default_rng(47).normal(0, .01, rank.shape).cumsum(0)), hours, coins)
    def made(plus, k="借"):
        p = s.basis(dict(dict.fromkeys("ohlcvfp", price), **{k: pd.DataFrame({c: wave + plus for c in coins}, hours)}), rank)
        x = getattr(p, k)
        return x, *s.standard(x - x.rolling(336, min_periods=168).mean(), 0, p.pool)
    raw, z, r = made(10)
    assert raw.notna().all(axis=None) and made(0)[0].isna().any(axis=None)
    far = made(100)
    assert np.allclose(z, far[1], equal_nan=True) and np.allclose(r, far[2], equal_nan=True)
    last = slice(1200, None)
    assert (r[last] == 0).all(axis=None) and (z[last].nunique(axis=1) == 1).all() and z[last].abs().max(axis=None) > 1
    side = lambda enter: s.signal(enter, 1, z[last].values.T, r[last].values.T, 0, rank[last].values.T, 1, 20, 0)[0]
    assert not side(0).any()
    for enter in (1, 5):
        assert (side(enter) == side(enter)[:1]).all() and {-1, 1} <= set(side(enter)[0])


def test_only_plain_perpetuals_are_ranked(s, monkeypatch):
    """股票、黄金、原油合约不进币池，别的币的名次往前补。同名的加密币，2025-12-11 以前照排。重算那边列名带斜杠，也认。"""
    assert len(s.STOCKS) == len(set(s.STOCKS)) and {"XAU", "TSLA", "MDT"} <= set(s.STOCKS) and not {"BTC", "ETH", "PAXG"} & set(s.STOCKS)
    hours = s.pd.date_range("2025-12-09", periods=96, freq="h")
    for word in "{}USDT", "{}/USDT:USDT":
        turn = s.pd.DataFrame({word.format(x): float(v) for x, v in dict(MDT=9, BTC=5, XAU=7, ETH=3).items()}, hours)
        rank = s.ranks(turn).set_axis(["MDT", "BTC", "XAU", "ETH"], axis=1)
        assert rank.loc["2025-12-10 23:00"].tolist() == [1, 3, 2, 4]
        after = rank.loc[s.SINCE:]
        assert after[["MDT", "XAU"]].isna().all(axis=None) and (after["BTC"] == 1).all() and (after["ETH"] == 2).all()
        assert turn.notna().all(axis=None)  # 不改传进来的表


@pytest.mark.parametrize("kind,out", [
    (None, {"XAU"}),  # 回测的行情没有合约类型，看名单
    ("PERPETUAL", set()), ("TRADIFI_PERPETUAL", {"XAU", "NEWCO"}),  # 实盘看交易所给的，名单以后新上的也认得
])
def test_strategy_ranks_only_plain_perpetuals(s, monkeypatch, tmp_path, kind, out):
    np, pd = s.np, s.pd
    dates, pairs = pd.date_range("2026-05-01", periods=24 * 20, freq="h", tz="UTC"), [f"{x}/USDT:USDT" for x in ("BTC", "ETH", "NEWCO", "XAU")]
    bars = {q: pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1. + i)) for i, q in enumerate(pairs)}
    bot = live(s, monkeypatch, tmp_path, "k", pairs, bars)
    bot.dp.market = lambda q: {"id": q, "active": True, "info": {} if kind is None else {"contractType": kind if q[:3] in ("NEW", "XAU") else "PERPETUAL"}}
    seen, basis = [], bot.board.__func__.__globals__["basis"]
    monkeypatch.setitem(bot.board.__func__.__globals__, "basis", lambda g, rank: seen.append(rank.iloc[-1]) or basis(g, rank))
    assert set(bot.board(0)) == set(pairs)  # 不排名的也有一格，populate_indicators 才不报错
    rank = seen[0].rename(lambda q: q.split("/")[0])
    assert set(rank.index[rank.isna()]) == out and sorted(rank.dropna()) == list(np.arange(1., 5 - len(out)))
