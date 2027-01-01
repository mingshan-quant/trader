"""出题这一段的回归：料文件的写法、挑、停、补资金费、策略文件怎么取料。数全是编的，不碰行情，不连网，不判卷。"""
import json
from pathlib import Path
import pytest

STATE = ("KIND", "KEYS", "TEXT", "OWN", "SIG", "NAMES", "PARTS", "LINES")  # wear 会换掉的，测完还原
FAKE = '''"""假料。借 全场一个数，还 按币的，PEPE 从来没有。"""
from screen import np, pd, flat, single
import gzip
源 = "fake.test/a"
谁付钱 = "急着用钱的持币人，推断"
为何还付 = "赎回要排队，急用钱的人仍会让价"
原始凭据 = "https://fake.test/交付"
当时可见 = "前一日公布"
独立日数 = 230
按量成交 = "盘口可成交 2 手"
理 = "先知道"
题 = "假甲顺_1_0_0_1_0_0"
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
    """跑满.py，台账和考场都在临时目录，假料已经接上，行情由各条自己编。"""
    import 跑满
    s.wear(fake(tmp_path))
    monkeypatch.setattr(跑满, "__file__", str(tmp_path / "跑满.py"))
    monkeypatch.setattr(s, "shelter", lambda root: (0, tmp_path / "假料/每边"))
    (tmp_path / "假料/每边").mkdir(parents=True)
    (tmp_path / "假料/signal.txt").write_text("原摘要")
    s.np.savez(tmp_path / "假料/料.npz", 借=[1], 还=[2])
    monkeypatch.setattr(s, "load", lambda *_: None)
    ledger(tmp_path)
    return 跑满


def blank(s, monkeypatch):
    """只看回执的几条不管成绩：有数的天数给满，一百笔，真题和对照一样，判停。"""
    stat = s.np.zeros((200, 4))
    stat[:, 0] = 100
    monkeypatch.setattr(s, "span", lambda spec: len(s.YEAR))
    monkeypatch.setattr(s, "play", lambda *_: (s.np.zeros((200, 40)), stat, s.np.ones((200, 40))))


def ledger(folder, **more):
    (folder / "登记.json").write_text(json.dumps({"独验登记": {}, "独验": {}, "开发": {}} | more, ensure_ascii=False, indent=2))


def test_the_ledger_closes_every_old_kind(s):
    """有结论的类都在台账「开发」里，换了尺子也不重考，写了「再开」的除外。一类一行，数都写全。"""
    import math
    import 跑满 as full
    rows = {k: v for k, v in json.loads(Path("ops/research/登记.json").read_text())["开发"].items() if isinstance(v, dict)}
    assert {"持仓", "现货和标记价", "盘口", "币本位", "官方宏观", "链上拥堵", "上市时间", "公布日历", "稳定币增发", "链上借贷", "链上新池子"} <= full.done()
    assert all(v["结论"] in ("能送", "进池", "没看清", "样本不足", "停") for v in rows.values())
    assert {k for k, v in rows.items() if v["结论"] != "能送" and not v.get("再开")} <= full.done()
    for name, row in rows.items():
        if {"日期", "后一半", "结论"} <= row.keys(): continue  # 原十六信号
        assert {"日期", "题", "结论", "源", "理", "考法"} <= row.keys(), name
        if "成绩" in row:
            # 样本不足的旧记录只放空值。把实际成绩放在这里会让未满百笔的题失去再开标记。
            if row["结论"] == "样本不足":
                assert row["成绩"] is None and row.get("再开"), name
            continue
        assert row["结论"] == "样本不足" and isinstance(row["差"], str) and row["差"].strip(), name
        assert type(row["再开"]) is int and row["再开"] > 0, name
        fields = ("成绩", "净t", "笔数", "每笔净基点")
        assert all(row.get(k) is None for k in (*fields, "净额")), name
        if row["开考"] is False:
            assert "开发测算" not in row, name
            continue
        measured = row["开发测算"]
        assert row["开考"] is measured["开考"] is True and measured["结论"] == "样本不足", name
        assert type(measured["笔数"]) is int and 0 < measured["笔数"] < 100, name
        assert all(type(measured[k]) in (int, float) and math.isfinite(measured[k]) for k in fields), name


def made(s, monkeypatch, edge, trend=0., alive=1., days=1187):
    """真撮合，行情自己编。edge 是信号里掺了几成以后一天的涨跌，trend 是每小时一直涨多少，alive 是开头几成的日子有信号。"""
    from test_core import market
    # 保持原假信号长度和随机序列，另测扩展后全段无优势组。
    monkeypatch.setattr(s, "HOURS", s.HOURS[:days * 24])
    monkeypatch.setattr(s, "YEAR", s.YEAR[:days])
    np, dice = s.np, s.np.random.default_rng(7)
    price = 100 * np.exp((dice.normal(trend, .004, (4, len(s.HOURS)))).cumsum(1))
    market(s, monkeypatch, price)
    n = price.shape[1] // s.STEP
    after = np.log(price[:, np.minimum(np.arange(n) * s.STEP + 25, price.shape[1] - 1)] / price[:, 1::s.STEP])
    z = edge * after / after.std() + (1 - edge ** 2) ** .5 * dice.normal(0, 1, after.shape)
    z[:, int(n * alive):] = 0
    s.DATA.update(z=np.broadcast_to(z, (len(s.NAMES), 5, 2, *z.shape)), lack=np.zeros((len(s.NAMES), n), bool))


@pytest.fixture
def new_market(s, monkeypatch, tmp_path):
    for k in ("HOURS", "DEV", "YEAR", "SEG", "MONTHS", "DAYS", "DATA", "SAMPLE"):
        monkeypatch.setattr(s, k, getattr(s, k, ""), raising=False)
    monkeypatch.setattr(s, "__file__", str(tmp_path / "screen.py"))
    ledger(tmp_path)
    path = fake(tmp_path)
    def choose(a="2025-01-01", b="2026-01-01", c="2026-01-01", d="2026-03-01"):
        sample = {"市场": "合成市场", "开发区间": [a, b], "检验区间": [c, d]}
        s.wear(path, path.read_text() + f"\n新市场 = {sample!r}\n")
    return choose


def test_new_market_calendar(s, new_market, tmp_path, monkeypatch):
    """只问前段。旧日历与新市场即使天数相同也不能互借缓存。"""
    before = s.DEV
    new_market()
    assert s.DEV == (("2025-01-01", "2026-01-01"),)
    assert s.blocks(len(s.HOURS)) == [(0, 365 * 24)] and set(s.YEAR) == {2025}
    import 跑满
    assert 跑满.chance(len(s.YEAR)) < 跑满.SEEN
    hits = []
    files = [f"假行情-{month}.zip" for month in ("2024-12", "2025-03", "2026-01")]
    monkeypatch.setattr(s, "ls", lambda *_: files)
    monkeypatch.setattr(s, "pack", lambda _, k: hits.append(k) or s.pd.DataFrame([[1740787200000, 1]]))
    _, result = s.fetch((tmp_path, "klines", "X"))
    assert hits == ["假行情-2025-03.zip"] and result.index.equals(s.HOURS)
    s.store(tmp_path, dict(coins=["X"]))
    s.gather(tmp_path)
    assert s.panel(tmp_path)["借"].shape == (365 * 24, 1)
    new_market("2023-01-01", "2024-01-01")
    with pytest.raises(ValueError, match="区间"):
        s.shelter(tmp_path)
    s.wear(fake(tmp_path))
    assert s.DEV == before
    with pytest.raises(ValueError, match="区间"):
        s.gather(tmp_path)


@pytest.mark.parametrize("dates", [
    ("2022-08-01", "2023-02-01"),  # 开发碰封存
    ("2021-01-01", "2022-08-01", "2022-09-01", "2023-01-01"),  # 留给独立检验的时间碰封存
    ("2025-01-01", "2026-02-01"),  # 开发侵入留出段
    ("2025-01-01", "2025-12-15"),  # 月包会读到截止日之后
    ("2099-01-01", "2099-03-01", "2099-04-01", "2099-05-01"),
])
def test_new_market_rejects_invalid_dates(new_market, dates):
    with pytest.raises(ValueError, match="区间"):
        new_market(*dates)


def test_new_market_cannot_move_old_sample_to_development(new_market, tmp_path):
    ledger(tmp_path, 开发={"假料": {"题": "原题", "结论": "停"}})
    with pytest.raises(ValueError, match="旧题"):
        new_market()
    old = {"市场": "合成市场", "开发区间": ["2023-01-01", "2025-01-01"], "检验区间": ["2025-01-01", "2026-03-01"]}
    ledger(tmp_path, 开发={"另一题": {"新市场": old}})
    with pytest.raises(ValueError, match="区间"):
        new_market()


def test_new_market_power_uses_calendar_days(s, new_market, monkeypatch):
    import 跑满
    new_market("2023-01-01", "2026-03-01", "2026-03-01", "2026-12-01")
    assert 跑满.chance(len(s.YEAR)) > 跑满.SEEN
    monkeypatch.setattr(s, "pose", lambda spec: (None,) * 4)
    monkeypatch.setattr(s, "able", lambda *_: s.np.arange(len(s.YEAR)*3) < 1133*3)
    del s.OWN.独立日数
    with pytest.raises(ValueError, match="独立日数"):
        s.span(None)
    s.OWN.独立日数 = 230
    assert s.span(None) == 1133 and 跑满.chance(230) < 跑满.SEEN <= 跑满.chance(s.span(None))
    s.OWN.独立日数 = 800
    assert s.span(None) == 1133
    monkeypatch.setattr(s, "able", lambda *_: s.np.arange(len(s.YEAR)*3) < 300)
    assert s.span(None) == 100


@pytest.mark.parametrize("days,events", [(1133, 230), (761, 177)])
def test_sparse_signal_power(s, days, events):
    # 事件日波动为1，其余日收益为零。按全日历的均值和方差反解事件日均值。
    import 跑满
    np = s.np
    p, sharpe = events / days, 1.5 / 365**.5
    shift = sharpe / (p - (1-p)*sharpe**2)**.5
    rng = np.random.default_rng(1863)
    hits = null = 0
    net = np.zeros((256, days))
    for _ in range(100):
        net[:, :events] = rng.standard_normal((len(net), events))
        null += int((s.tval(net) >= 跑满.SEND).sum())
        net[:, :events] += shift
        hits += int((s.tval(net) >= 跑满.SEND).sum())
    print(f"净t过线 真夏普1.5 {hits}/25600，预计 {跑满.chance(days):.4%}，零优势 {null}/25600")
    assert hits / 25600 == pytest.approx(跑满.chance(days), abs=.02)
    assert null / 25600 < .0125 and 跑满.SEND == 2.4
    assert 跑满.chance(events) < 跑满.SEEN <= 跑满.chance(days)  # 拿事件日当日历天算，两题都会被误停


def test_independent_day_floor(full, tmp_path, monkeypatch, capsys):
    blank(full.s, monkeypatch)
    full.s.OWN.独立日数 = 39
    picks = tmp_path / "挑.txt"
    with monkeypatch.context() as m:
        m.setattr(full, "mark", lambda _: pytest.fail("未满40个独立日仍然打分"))
        full.exam(tmp_path, picks)
    assert "独立日数" in capsys.readouterr().out and not picks.exists()
    assert not list(tmp_path.glob("假料/每边*/考过.*"))
    full.s.OWN.独立日数 = 40
    full.exam(tmp_path, picks)
    assert full.s.receipt(tmp_path / "假料/每边/考过.txt")["开考"]


@pytest.fixture
def market_exam(s, new_market, tmp_path, monkeypatch):
    """用真实 exam 的回执交账。换目录、改名都不能把原留出月挪回开发。"""
    import 跑满 as full
    monkeypatch.setattr(full, "__file__", str(tmp_path / "跑满.py"))
    monkeypatch.setattr(s, "K", 19)
    picks = tmp_path / "挑.txt"
    first = {"市场": "合成市场", "开发区间": ["2023-01-01", "2025-01-01"], "检验区间": ["2025-01-01", "2026-12-01"]}
    def wear(name, sample, spec="1_0_0_1_0_0", reason="先知道", days=None, gap=None):
        path = fake(tmp_path, count=1, kind=name)
        text = path.read_text().replace("1_0_0_1_0_0", spec).replace("先知道", reason)
        # 同一时刻的输入逐格相同，挪动开发首月只截去头部。
        text = text.replace("np.arange(len(hours))", "((hours - pd.Timestamp('2023-01-01')) // pd.Timedelta(hours=1))")
        if gap:  # 每 761 天里只有 177 天有事件，其余日子按 gap 填
            text = text.replace(" % 7 + 1., hours)\n", f""" % 7 + 1., hours)
    wave = wave.where((hours - pd.Timestamp('2023-01-01')) // pd.Timedelta(days=1) * 177 % 761 < 177, {gap})\n""")
        a, b = map(s.pd.Timestamp, sample["开发区间"])
        s.wear(path, text + f"\n新市场 = {sample!r}\n独立日数 = {days or min((b - a).days, 700)}\n")
    def run(name, sample, root, *args, days=None, separate=False, gap=None):
        wear(name, sample, *args, days=days, gap=gap)
        root.mkdir(exist_ok=True)
        np = s.np
        offset = (s.HOURS[0] - s.pd.Timestamp("2023-01-01")) // s.pd.Timedelta(hours=1)
        x = 100 * np.exp(np.random.default_rng(3).normal(0, .004, (offset + len(s.HOURS), 4)).cumsum(0)[offset:])
        s.store(root, dict(o=x, h=x*1.01, l=x*.99, c=x, mark_open=x, candle=x>0, v=x*1e8,
                           f=x*0, p=x*0, coins=list("ABCD"), rank=np.tile([1., 2, 3, 4], (len(x), 1))))
        full.exam(root, root / "挑.txt" if separate else picks)
        return s.receipt(next((root / name).glob("每边*/考过.txt")))
    original = run("原题", first, tmp_path)
    assert original["结论"] == "停"
    return run, wear, first, original, picks


@pytest.mark.parametrize("source", ["台账", "回执", "挑单"])
def test_new_market_moving_month_cannot_reset_count(market_exam, tmp_path, source):
    run, _, first, original, picks = market_exam
    if source == "台账":
        ledger(tmp_path, 开发={"原题": original})
    if source != "挑单":
        picks.write_text("")
    root = tmp_path if source == "回执" else tmp_path / "新目录"
    moved = dict(first, 开发区间=["2023-02-01", "2025-01-01"])
    with pytest.raises(ValueError, match="区间"):
        run("异期", moved, root, "1_0_0_2_0_0", "换持有期")
    other = run("异出场", first, root, "1_1_0_2_0_0", "强制结算")
    assert other["题数"] == 2 and other["及格线"] == pytest.approx(2.99632927665)


def test_new_market_reopen_keeps_first_calendar_for_others(market_exam, tmp_path):
    run, wear, first, _, picks = market_exam
    picks.write_text("")
    short = dict(first, 开发区间=["2023-01-01", "2024-01-01"])
    before = run("甲题", short, tmp_path / "首次")
    peer = run("乙题", short, tmp_path / "另题", "1_1_0_2_0_0", "强制结算")
    assert before["再开"]
    ledger(tmp_path, 开发={"乙题": peer, "甲题": before})
    after = run("甲题", first, tmp_path / "补空档")
    assert after["新市场"] == first and "再开" not in after
    ledger(tmp_path, 开发={"乙题": peer, "甲题": after})
    wear("甲题", first)
    wear("乙题", short, "1_1_0_2_0_0", "强制结算")
    with pytest.raises(ValueError, match="区间"):
        wear("另题", first, "1_0_0_2_0_0", "调仓")


def test_sparse_market_keeps_full_calendar(market_exam, tmp_path):
    run, _, long, _, _ = market_exam
    short = dict(long, 开发区间=["2023-01-01", "2024-10-01"])
    row = run("甲题", short, tmp_path / "甲首", days=500, separate=True)
    assert row["开考"] and row["有数天数"] >= 571 and row["独立日数"] == 500
    ledger(tmp_path, 开发={"甲题": row})
    with pytest.raises(ValueError, match="旧题不能重新划分"):
        run("甲题", long, tmp_path / "甲补", separate=True)


@pytest.mark.parametrize("gap", ["1.", "np.nan"])
def test_inferred_payer_with_177_event_days(market_exam, tmp_path, gap):
    # 2023-06-01 至 2025-07-01 有 761 个日历天，只有 177 天有事件。付钱的人是推断，走真实取数、预热和打分。
    # 没事件的日子填常数，照算有数。留空是断料，天数不够，不开考。
    run, *_ = market_exam
    sample = {"市场": "折价市场", "开发区间": ["2023-06-01", "2025-07-01"], "检验区间": ["2025-07-01", "2026-12-01"]}
    row = run("折价", sample, tmp_path / "折价考场", days=177, separate=True, gap=gap)
    assert row["独立日数"] == 177 and row["开考"] == (gap == "1.") == (571 <= row["有数天数"] <= 761) == (row["认得出"] >= .3)
    assert "推断" in row["谁付钱"] and row["为何还付"] and "必须成交方" not in row


@pytest.mark.parametrize("end,days", [("2024-01-01", 365), ("2024-07-01", 500)])
def test_reopened_market_keeps_first_data(market_exam, tmp_path, end, days):
    # 每次单独建目录、单独挑单，只用台账里最新的回执认回第一份输入。
    run, _, long, _, _ = market_exam
    short = dict(long, 开发区间=["2023-01-01", end])
    before = run("甲题", short, tmp_path / "甲首", days=days, separate=True)
    ledger(tmp_path, 开发={"甲题": before})
    after = run("甲题", long, tmp_path / "甲补", separate=True)
    assert before["再开"] and after["结论"] == "停"
    ledger(tmp_path, 开发={"甲题": after})
    with pytest.raises(SystemExit, match="同料考过"):
        run("乙题", short, tmp_path / "乙首", "1_0_0_2_0_0", "换持有期", separate=True)
    other = run("新出场", short, tmp_path / "丙首", "1_1_0_2_0_0", "强制结算", separate=True)
    assert other["题数"] == 2 and other["及格线"] == pytest.approx(2.99632927665)


def test_new_market_exam_keeps_calendar(market_exam, tmp_path):
    run, wear, first, original, picks = market_exam
    changed = dict(first, 开发区间=["2023-01-01", "2026-12-01"], 检验区间=["2026-12-01", "2027-12-01"])
    with pytest.raises((ValueError, SystemExit), match="区间|同料考过"):
        run("换名", changed, tmp_path / "新目录")
    assert picks.read_text().count(" 吃单 ") == 1
    registration = json.loads(picks.read_text().split("，登记 ")[1].split("，规格 ")[0])
    for record in original, registration:
        assert record["新市场"] == first and record["独立日数"] == 700
    ledger(tmp_path, 开发={"原题": original})
    wear("原题", first)
    with pytest.raises(ValueError, match="同料"):
        wear("异名", dict(first, 市场="异名"), "1_0_0_2_0_0", "先，知道。")
    with pytest.raises(ValueError, match="区间"):
        wear("换名", changed)


def test_the_ledger_and_dev(s):
    """开发和独立检验都避开封存。独立检验只与本题的开发和已用日期比。"""
    ledger = json.loads(Path("ops/research/登记.json").read_text())
    book = ledger["独验登记"]
    (registered, bid), = [(k, row["独立检验事前日期"]) for k, row in ledger["开发"].items()
                          if isinstance(row, dict) and row.get("独立检验事前日期", {}).get("登记Issue") == 497]
    assert Path(bid["策略文件"]).stem == registered
    assert book and bid["开发区间"] == [["2020-01-01", "2021-12-01"]]
    assert bid["检验区间"] == [["2021-12-01", "2022-09-01"], ["2023-02-01", "2025-01-01"]]
    assert bid["未看收益依据"] and bid["剔除每月首日"] and bid["剔除日期"] == ["2024-08-12"]
    sealed = ("2022-09-01", "2023-01-01")

    def spans(value):
        return value if isinstance(value[0], list) else [value]

    def separate(periods, used):
        for a, b in periods:
            assert a < b
            for c, d in used:
                assert b <= c or d <= a, (a, b, c, d)

    separate(s.DEV, [sealed])
    used = [(a, b) for a, b, note in ledger["已揭区间"] if registered in note]
    assert ("2025-01-01", "2026-12-29") in used
    separate(bid["检验区间"], used + [sealed] + bid["开发区间"])
    # 事前日期不算考过。以后登记结果也必须与事前两段相符。
    for row in book.values():
        name = Path(row["策略文件"]).stem
        dev, test = spans(row["开发区间"]), spans(row["检验区间"])
        separate(dev + test, [sealed])
        separate(test, dev)
        if row.get("登记Issue") == 497:
            assert name == registered and dev == bid["开发区间"] and test == bid["检验区间"]
        for other in book.values():
            if other is not row and Path(other["策略文件"]).stem == name:
                separate(test, spans(other["开发区间"]) + spans(other["检验区间"]))


@pytest.mark.parametrize("score,t,trades,days,want", [
    (2.4, 2.4, 100, 40, "能送"), (2.39, 2.4, 100, 40, "进池"), (2.4, 2.39, 100, 40, "进池"),
    (2., .01, 100, 40, "进池"), (1.99, 3, 100, 40, "停"), (2., 0, 100, 40, "停"),
    (9, 9, 99, 40, "没看清"), (9, 9, 100, 39, "没看清"), (-9, -9, 99, 40, "没看清"),
])
def test_verdict(s, score, t, trades, days, want):
    import 跑满 as full
    assert full.verdict(score, t, trades, days) == want
    assert full.chance(570) < full.SEEN <= full.chance(571)


@pytest.mark.parametrize("edge,trend,alive,change,want", [
    (.15, 0, 1, ("", ""), "能送"),
    (.08, 0, 1, ("", ""), "进池"),  # 有本事，扣完成本只剩一点
    (.07, 0, 1, ("", ""), "停这类"),  # 有本事，不够付成本
    (0, 0, 1, ("", ""), "停这类"),  # 没本事
    (.15, 0, 1, ("假甲顺", "假甲逆"), "停这类"),  # 方向写反
    (0, .0003, 1, ("_1_0_0_1_0_0", "_1_0_0_1_0_1"), "停这类"),  # 只做多，赚的是大势，对照一样赚
    (.9, 0, .03, ("", ""), "没看清"),  # 不满 40 天，成绩再高也不写
])
def test_exam(full, tmp_path, monkeypatch, capsys, edge, trend, alive, change, want):
    s = full.s
    monkeypatch.setattr(s, "K", 49)
    s.wear(fake(tmp_path, change=change))
    made(s, monkeypatch, edge, trend, alive)
    full.exam(tmp_path, tmp_path / "挑.txt")
    line = (tmp_path / "挑.txt").read_text().splitlines()[-1]
    row = json.loads("{" + (tmp_path / "假料/每边/考过.txt").read_text().removesuffix(",\n") + "}")["假料"]
    assert line.startswith(f"{want} 吃单 假料 ") and line.split()[-1] == s.OWN.题 == row["题"] and row["结论"] == want.removesuffix("这类")
    assert (row["源"], row["理"], row["考法"], row["有数天数"], round(row["认得出"], 2)) == ("fake.test/a", "先知道", "每边", 1187, .62)
    if want == "没看清":
        assert row["成绩"] is row["净t"] is None and "笔数" not in row and "成绩" not in line and row["再开"] > 1187 and row["差"] in line
        return
    assert f"{row['笔数']} 笔" in line and f"对照笔数最少/中位/最多 {row['对照笔数']}" in line and not {"差", "再开"} & row.keys()
    assert (row["净t"] > 2) == (want == "能送" or trend > 0)


def test_too_short_waits_once(full, tmp_path, monkeypatch):
    """有数的 570 天认不出，不开考，也不看收益。料没变、没补够都不重开，补到 571 天同一题只再考一次。"""
    import ops.backup
    s, picks, paper = full.s, tmp_path / "挑.txt", tmp_path / "假料/每边/考过.txt"
    monkeypatch.setattr(s, "K", 39)
    made(s, monkeypatch, .15)
    lack, play = s.DATA["lack"], s.play
    def feed(days, stuff):
        lack[:], lack[:, :days * 3] = True, False
        s.np.savez(tmp_path / "假料/料.npz", 借=[stuff], 还=[2])
    monkeypatch.setattr(s, "play", lambda *_: pytest.fail("认不出还是考了"))
    feed(570, 1)
    full.exam(tmp_path, picks)
    row = s.receipt(paper)
    assert (row["结论"], row["成绩"], row["净t"], row["有数天数"], row["再开"]) == ("没看清", None, None, 570, 571) and .29 < row["认得出"] < .3
    assert picks.read_text().splitlines()[-1].startswith("没看清 吃单 假料 有数的只有 570 天")
    with pytest.raises(ValueError, match="没有考过"): s.native(tmp_path, [s.question()], 0)
    ledger(tmp_path, 开发={"假料": row})
    assert "假料" not in full.done() and ops.backup.unsent(picks, tmp_path / "登记.json") == []
    with pytest.raises(SystemExit, match="同料考过了"): full.exam(tmp_path, picks)
    feed(570, 3)
    with pytest.raises(SystemExit, match="还看不清"): full.exam(tmp_path, picks)
    feed(571, 4)
    s.wear(fake(tmp_path, change=("假甲顺", "假乙顺")))
    with pytest.raises(SystemExit, match="题不能再改"): full.exam(tmp_path, picks)
    s.wear(fake(tmp_path))
    monkeypatch.setattr(s, "play", play)
    full.exam(tmp_path, picks)
    assert s.receipt(paper)["结论"] == "能送" and ops.backup.unsent(picks, tmp_path / "登记.json") == ["假料 能送，本机台账未见独验，先查在途和已揭样本"]
    feed(900, 5)
    with pytest.raises(SystemExit, match="考过了"): full.exam(tmp_path, picks)
    with pytest.raises(SystemExit, match="考过了"): full.exam(tmp_path / "换考场", picks)
    ledger(tmp_path, 开发={"假料": row | {"结论": "进池", "再开": 0}})
    assert "假料" in full.done() and ops.backup.unsent(picks, tmp_path / "登记.json") == []


@pytest.mark.parametrize("score,after,want", [(12, None, "能送"), (12.03, 4.02, "能送"), (12.03, 4., "没看清")])
def test_odd_score(full, tmp_path, monkeypatch, score, after, want):
    """成绩过 12 才推迟料重考，默认 24 小时，料文件写了「发布」照它；掉到三分之一以下算疑似偷看，不重开。"""
    s = full.s
    s.wear(fake(tmp_path, change=('字 = "借还"', '字 = "借还"\n发布 = 6') if after == 4 else ("", "")))
    monkeypatch.setattr(s, "span", lambda spec: 900)
    monkeypatch.setattr(full, "mark", lambda spec: (score, 5., s.np.full(200, 150), 90))
    def late(root, cost, spec, lag):
        assert after and lag == (6 if after == 4 else 24)
        return after
    monkeypatch.setattr(full, "late", late)
    full.exam(tmp_path, tmp_path / "挑.txt")
    row = s.receipt(tmp_path / "假料/每边/考过.txt")
    assert (row["结论"], row["成绩"], "再开" in row, "差" in row) == (want, score, False, want == "没看清")


@pytest.mark.parametrize("ahead,want", [(24, "没看清"), (0, "能送")])
def test_peeking_feed(s, tmp_path, monkeypatch, ahead, want):
    """真的取数、压格子、考。成绩都过 12：一份填进了以后一天的涨跌，推迟一天就没了；一份是走得慢的真消息，推迟一天还在。"""
    import 跑满 as full
    np, pd, hours = s.np, s.pd, s.HOURS
    dice, coins = np.random.default_rng(3), [f"{x}USDT" for x in "ABCD"]
    slow = pd.DataFrame(dice.normal(0, 1, (len(hours), 4))).ewm(halflife=480).mean().values
    move = dice.normal(0, .004, (len(hours), 4)) + (0 if ahead else .0012 * slow / slow.std())
    close = 100 * np.exp(move.cumsum(0))
    after = pd.DataFrame(move)[::-1].rolling(24, min_periods=1).sum()[::-1].shift(-1, fill_value=0).values
    table = pd.DataFrame(2 + (np.tanh(after / after.std() / 2) if ahead else np.tanh(np.r_[slow[1:], slow[-1:]] / slow.std())), hours, coins)
    fund = np.where(hours.hour.values[:, None] % 8 == 0, 1e-6, np.nan) * np.ones((1, 4))
    s.store(tmp_path, dict(o=np.r_[close[:1], close[:-1]], h=close * 1.01, l=close * .99, c=close, v=np.full(close.shape, 1e8), f=fund, p=fund, mark_open=close,
                           coins=coins, rank=np.tile([1., 2, 3, 4], (len(hours), 1)), candle=np.ones(close.shape, bool)))
    monkeypatch.setattr(full, "__file__", str(tmp_path / "跑满.py"))
    monkeypatch.setattr(s, "K", 19)
    ledger(tmp_path)
    s.wear(fake(tmp_path, 1, change=('    "假甲": ("通用", 0, lambda p, n: flat(p, lift(single(p.借), n)) + p.还),', '    "假甲": ("通用", 0, lambda p, n: p.还 - 2),')))
    s.OWN.取数 = lambda hours, *_: {"借": table.loc[hours, "AUSDT"], "还": table.loc[hours]}
    full.exam(tmp_path, tmp_path / "挑.txt")
    row = s.receipt(next(tmp_path.glob("假料/每边9和16-*/考过.txt")))
    assert row["成绩"] > full.ODD and row["结论"] == want and "再开" not in row and row.get("差", "").startswith("疑似用了当时还没有的数" if ahead else "")
    assert not list(tmp_path.glob("假料/推迟-*"))


@pytest.mark.parametrize("turn", ["全撞", "轮换", "一份满", "差五笔", "长多", "长空", "双向", "稀疏长多", "有信号"])
def test_same_market(full, tmp_path, monkeypatch, turn):
    """各币每天涨幅相同，只换无信号日排名。对照全撞导致少做多，不可当作真题优势。"""
    from test_core import market
    s, np = full.s, full.s.np
    if turn != "稀疏长多": monkeypatch.setattr(s, "K", 49)  # 稀疏长仓曾在 199 份对照下误送。
    plan = {"稀疏长多": "_1_0_0_4_1_1", "双向": "_1_0_0_1_1_0", "长多": "_1_0_0_4_1_1", "长空": "_1_0_0_4_1_2"}
    s.wear(fake(tmp_path, change=("_1_0_0_1_0_0", plan.get(turn, "_1_0_0_1_1_1"))))
    n, i = len(s.YEAR) * 3, np.arange(20)[:, None]
    probability = {"稀疏长多": .12, "双向": .2}.get(turn, .9 if turn in plan else .6)
    event = np.random.default_rng(112).random(n // 3) < probability
    if turn in ("一份满", "差五笔"): event = np.resize(event[:593], n // 3)
    group = event.cumsum() % 2
    z = np.zeros((20, n))
    other = np.where(i % 5 < 2, np.where(i % 5 == 0, -1, 1), 0) if turn == "双向" else 0
    z[:, ::3] = 2 * (i // 5 == group) * np.where(event, 1, other)
    for start in s.SEG // 8: z[:, start:start+24] = 0
    if turn == "差五笔": group[14] = group[15]
    if turn == "轮换": group = np.where(event, group, 2 + np.arange(n // 3) % 2)
    rank = (1. + (i - 5 * group) % 20).repeat(3, axis=1)
    change = .0002 + .0001 * np.cos(np.arange(len(s.HOURS)) * np.pi / 12)
    if turn == "长空": z, change = -z, -change
    if turn == "双向": change[:] = .0003
    if turn == "有信号":
        # 名次轮换和撞仓照旧。只给有信号的日子加涨幅，再掺逐小时噪声。
        change = np.repeat(event, 24) * .0006 + np.random.default_rng(21).normal(0, .002, len(s.HOURS))
    market(s, monkeypatch, np.tile(100 * np.exp(change.cumsum()), (20, 1)), rank=rank)
    s.DATA.update(first=np.isin(np.arange(n), s.SEG // 8), z=np.broadcast_to(z, (len(s.NAMES), 1, 2, 20, n)),
                  cost=s.FEE+s.SLIP, lack=np.zeros((len(s.NAMES), n), bool))
    full.exam(tmp_path, tmp_path / "挑.txt")
    row = (tmp_path / "挑.txt").read_text().splitlines()[-1]
    assert row.startswith("能送" if turn == "有信号" else "停这类"), row


@pytest.mark.parametrize("bad", ["假甲反_1_0_0_1_0_0", "假甲顺_1_0_0_1_0", "假甲顺_1_-1_0_1_0_0", "动量顺_1_0_0_1_0_0"])
def test_wrong_question(full, tmp_path, bad):
    full.s.OWN.题 = bad
    with pytest.raises(ValueError, match="题写错了"): full.exam(tmp_path, tmp_path / "挑.txt")
    assert not (tmp_path / "挑.txt").exists() and not list(tmp_path.glob("假料/每边*/考过.txt"))


@pytest.mark.parametrize("field", ["理", "题"])
def test_missing_question(full, tmp_path, field):
    if field == "理": full.s.OWN.理 = "查不到"
    else: del full.s.OWN.题
    with pytest.raises(SystemExit, match=f"缺 {field}"): full.exam(tmp_path, tmp_path / "挑.txt")
    assert not (tmp_path / "挑.txt").exists() and not list(tmp_path.glob("假料/每边*/考过.txt"))


def test_new_cost_same_exam(full, tmp_path, monkeypatch):
    s, picks, other = full.s, tmp_path / "挑.txt", tmp_path / "假料/每边2"
    made(s, monkeypatch, .15)
    replace = Path.replace
    def interrupted(path, dest):
        if dest.name == "考过.txt": raise OSError("写回中断")
        return replace(path, dest)
    with monkeypatch.context() as m:
        m.setattr(Path, "replace", interrupted)
        with pytest.raises(OSError, match="写回中断"): full.exam(tmp_path, picks)
    first = picks.read_bytes()
    other.mkdir()
    monkeypatch.setattr(s, "shelter", lambda root: pytest.fail("已考过，不能重算到每边2"))
    s.wear(fake(tmp_path, change=("假甲顺", "假乙顺")))
    with pytest.raises(SystemExit, match="考过了"): full.exam(tmp_path, picks)
    assert picks.read_bytes() == first and not (other / "考过.txt").exists()
    assert "假甲顺" in (other.parent / "每边/考过.txt").read_text()
    with pytest.raises(SystemExit, match="考过了"): full.exam(tmp_path, picks)
    assert picks.read_bytes() == first
    with pytest.raises(SystemExit, match="考过了"): full.exam(tmp_path / "换考场", picks)
    with pytest.raises(ValueError, match="不一致"): s.native(tmp_path, [s.question()], 0)
    (other.parent / "signal.txt").write_text("换公式")
    with pytest.raises(ValueError, match="不一致"): s.native(tmp_path, [s.parse("假甲顺_1_0_0_1_0_0")], 0)
    s.wear(fake(tmp_path, kind="同料改名"))
    alias = tmp_path / "同料改名/每边"
    alias.mkdir(parents=True)
    s.np.savez(alias.parent / "料.npz", 借=[1], 还=[2])
    monkeypatch.setattr(s, "shelter", lambda root: (0, alias))
    with pytest.raises(SystemExit, match="同料考过了"): full.exam(tmp_path, picks)


@pytest.mark.parametrize("case", ["换考场", "写回中断", "多余列"])
def test_same_feed(full, tmp_path, monkeypatch, case):
    s, picks = full.s, tmp_path / "挑.txt"
    blank(s, monkeypatch)
    if case == "写回中断":
        with monkeypatch.context() as m:
            def interrupt(*_): raise OSError("中断")
            m.setattr(full, "finish", interrupt)
            with pytest.raises(OSError, match="中断"): full.exam(tmp_path, picks)
    else: full.exam(tmp_path, picks)
    root = tmp_path if case == "多余列" else tmp_path / "另场"
    s.wear(fake(tmp_path, kind="换名", change=('字 = "借还"', '字 = "借还余"') if case == "多余列" else ("", "")))
    alias = root / "换名/每边"
    alias.mkdir(parents=True)
    (alias.parent / "signal.txt").write_text("另一个摘要")
    s.np.savez(alias.parent / "料.npz", 借=[1], 还=[2], 余=[3])
    monkeypatch.setattr(s, "shelter", lambda _: (0, alias))
    monkeypatch.setattr(s, "play", lambda *_: pytest.fail("同一份数又考了"))
    with pytest.raises(SystemExit, match="同料考过了"): full.exam(root, picks)
    assert picks.read_text().count(" 吃单 ") == 1 and (tmp_path / "假料/每边/考过.txt").exists()


@pytest.mark.parametrize("coins", ["ABC", "CBA", "AD"])
def test_coin_feed(full, tmp_path, monkeypatch, coins):
    # 币池新增空列或换序没有新观测。换成另一币的数则不能按旧币认。
    s, picks = full.s, tmp_path / "挑.txt"
    blank(s, monkeypatch)
    def examine(kind, pool):
        home = tmp_path / kind / "每边"
        home.mkdir(parents=True, exist_ok=True)
        (home.parent / "signal.txt").write_text("假摘要")
        s.wear(fake(tmp_path, kind=kind))
        x = s.pd.Series([1., s.np.nan, 3.], index=s.HOURS[:3])
        s.OWN.取数 = lambda *_: dict(借=x, 还=s.pd.DataFrame({"A": x, "B": x+1, "D": x+1}))
        s.np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), coins=list(pool))
        s.np.savez(home.parent / "料.npz", **s.tables(x.index, list(pool), home))
        monkeypatch.setattr(s, "shelter", lambda _: (0, home))
        full.exam(tmp_path, picks)
    examine("假料", "AB")
    if coins == "AD": examine("另料", coins)
    else:
        with pytest.raises(SystemExit, match="同料考过了"): examine("换名", coins)


def test_exam_locks_arena(full, tmp_path, monkeypatch):
    import fcntl, os
    (tmp_path / "别处").mkdir()
    def verify(root, picks):
        fd = os.open(root, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError): fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally: os.close(fd)
    monkeypatch.setattr(full, "grade", verify)
    full.exam(tmp_path, tmp_path / "别处/挑.txt")


def test_generated_strategy(s, tmp_path):
    import runpy
    s.wear(fake(tmp_path))
    spec = s.question()
    s.write(tmp_path, spec)
    path = tmp_path / (s.name(spec) + ".py")
    check = runpy.run_path(".github/check_repo.py")["strategy"]
    assert not list(check(path, s.ast.parse(path.read_text()), set()))
    # 短样本的前视检查不能重复扣掉 2494 根预热。
    from freqtrade.enums import RunMode
    bot = runpy.run_path(str(path))[s.name(spec)]
    assert [bot({"runmode": mode}).startup_candle_count for mode in (RunMode.UTIL_NO_EXCHANGE, RunMode.BACKTEST, RunMode.DRY_RUN, RunMode.LIVE)] == [0, 0, s.WARM, s.WARM]


def test_native_cost(full, tmp_path, monkeypatch):
    s = full.s
    monkeypatch.setattr(s, "ruler", lambda root: "abc")
    folder = tmp_path / s.KIND / s.nest(tmp_path)
    folder.mkdir()
    row = {"题": s.OWN.题, "信号摘要": "原摘要", "考法": folder.name}
    (folder / "考过.txt").write_text(json.dumps({s.KIND: row})[1:-1])
    monkeypatch.setattr(s, "SLIP", .0015)
    with pytest.raises(ValueError, match="成本"): s.native(tmp_path, [s.question()], 0)


def test_native_registered(s, tmp_path, monkeypatch):
    # 只核台账登记和回执要求，走到要读行情就停。
    def ready(_): raise StopIteration()
    monkeypatch.setattr(s, "panel", ready)
    monkeypatch.setattr(s, "__file__", str(tmp_path / "screen.py"))
    ledger(tmp_path, 策略索引={"假料": {"编号": "假料-01", "类别": "假料"}}, 独验登记={"假料-01": {}})
    s.wear(fake(tmp_path))
    spec = s.question()
    with pytest.raises(ValueError, match="考过"): s.native(tmp_path, [spec], 0)
    del s.OWN.题  # 旧料没有单题，已登记的可走到读行情这一步
    with pytest.raises(StopIteration): s.native(tmp_path, [spec], 0)


def test_native_requires_receipt(full, tmp_path):
    with pytest.raises(ValueError, match="考过"): full.s.native(tmp_path, [full.s.question()], 0)


def test_one_exam_per_kind(full, tmp_path, monkeypatch, capsys):
    """加一类只多一个文件。考过的不再考，改了题也不行；台账记了停或送过检的不再考，备份也不再叫。"""
    import ops.backup
    s, picks, paper = full.s, tmp_path / "挑.txt", tmp_path / "假料/每边/考过.txt"
    call = lambda: ops.backup.unsent(picks, tmp_path / "登记.json")
    made(s, monkeypatch, .15)
    full.exam(tmp_path, tmp_path / "挑.txt")
    assert call() == ["假料 能送，本机台账未见独验，先查在途和已揭样本"]
    s.wear(fake(tmp_path, change=("假甲顺", "假乙顺")))
    with pytest.raises(SystemExit, match="考过了"): full.exam(tmp_path, tmp_path / "挑.txt")
    paper.rename(tmp_path / "旧.txt")
    for book in dict(开发={"假料": {"结论": "停"}}), dict(独验登记={"假料-01": {"误判份额": .0125}}):
        ledger(tmp_path, **book)
        assert call() == []
        with pytest.raises(SystemExit, match="不再考"): full.exam(tmp_path, tmp_path / "挑.txt")
    from string import ascii_uppercase
    sent = {f"{k}-02": {} for k in ascii_uppercase}
    ledger(tmp_path, 开发={"假料": ["停止", "价格"], "别的": {"结论": "停"}}, 独验登记={"WM01": {}, "R166-167": {}, **sent})
    assert full.done() == {"别的", *ascii_uppercase} and not paper.exists()


@pytest.mark.parametrize("file", sorted(Path("ops/research/料").glob("*.py")), ids=lambda f: f.stem)
def test_feed_fits(s, file):
    s.wear(file)
    assert len(s.SIG) > 1


@pytest.mark.parametrize("kind,change,word", [
    ("假料2", ("", ""), "类名"), ("假_料", ("", ""), "类名"),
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


@pytest.mark.parametrize("expr", ["SIG[key]", '(lambda x, k, *rest: SIG[k])(*("x", key), "次")'])
def test_unresolved_signal(s, expr):
    # 动态键漏掉甲时，研究能算出数，抄到策略里却缺了首，接料时就要指出。
    with pytest.raises(ValueError, match="SIG"):
        s.wear("合成.py", """字 = "甲乙"
def 取数(*args): pass
def 实盘(*args): pass
def val(p, n, key): return SIG[key][2](p, n)
SIG = {"首": ("合成", 0, lambda p, n: p.甲),
       "次": ("合成", 0, lambda p, n: val(p, n, "首") + p.乙)}
""".replace("SIG[key]", expr))


def test_wear_swaps_the_whole_kind(s, tmp_path):
    """换一类，先前那类一点不留；工人进程照主进程手上那份接，不重读文件。信号里提到别的信号，跟着抄。"""
    s.wear(fake(tmp_path))
    first, text = list(s.NAMES), s.TEXT
    s.wear(fake(tmp_path, 3, "另一类", ('字 = "借还"', '字 = "借还存"')))
    assert (s.KIND, s.KEYS, s.NAMES) == ("另一类", "借还存", first[:4])
    (tmp_path / "假料.py").write_text("坏的")
    s.wear(tmp_path / "假料.py", text)
    assert (s.KIND, s.KEYS, s.NAMES) == ("假料", "借还", first) and s.letters(["假甲"]) & set("借还存") == set("借还")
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
    np.savez(tmp_path / "考场/panel.npz", sample=json.dumps(s.DEV), coins=["BTCUSDT", "PEPEUSDT"], c=np.ones((len(s.HOURS), 2)), 借=np.full((len(s.HOURS), 2), 9.))  # 旧行情表里还留着以前那类的「借」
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
    assert (tmp_path / "考场/panel.npz").read_bytes() == panel and sorted(s.panel(tmp_path / "考场")) == sorted(["coins", "c", "sign", "sample", "借", "还"])


def test_ruler(s, tmp_path, monkeypatch):
    """规格、步长、对照份数和压矩阵的算法分别改动，成绩目录和矩阵都不能沿用。"""
    s.np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), **dict.fromkeys((*s.FEED, "rank", "mark_open"), [1.]))
    home, stamp = s.nest(tmp_path), s.stamp(tmp_path)
    changes = [("AXES", s.AXES | {"持有": (16, *s.AXES["持有"][1:])}), ("STEP", 4), ("K", 19)]
    for fn in ("roll", "feature", "block", "press"):
        changes.append(("SOURCE", s.re.sub(rf"(def {fn}\(.*\):)", r"\1\n    return 0", s.SOURCE)))
    for key, value in changes:
        with monkeypatch.context() as patch:
            patch.setattr(s, key, value)
            assert s.nest(tmp_path) != home and s.stamp(tmp_path) != stamp


def test_a_new_kind_leaves_the_rest_alone(s, tmp_path, monkeypatch):
    """尺子不随料变，两类的成绩才能比。公式、料的数变了，矩阵重算；写「实盘」不重算；清洗改了，尺子和矩阵都换。"""
    root = tmp_path / "考场"
    (root / "假料").mkdir(parents=True)
    s.np.savez(root / "panel.npz", sample=json.dumps(s.DEV), **dict.fromkeys((*s.FEED, "rank", "mark_open"), [1.]))
    bare = s.ruler(root)
    def go(change=("", ""), value=1.):
        s.np.savez(root / "假料/料.npz", 借=[value], 还=[1.])
        s.wear(fake(tmp_path, change=change))
        return s.stamp(root), s.ruler(root)
    first = go()
    s.np.savez(root / "假料/料.npz", sign="原料时间变了", 借=[1.], 还=[1.])
    assert s.stamp(root) == first[0]
    assert first[1] == bare and go(("text = get(", "text = get (")) == first
    with monkeypatch.context() as patch:
        letters = s.letters
        patch.setattr(s, "letters", lambda names: letters(names) - {"借"} if names == ["假甲"] else letters(names))
        assert s.stamp(root) != first[0] and s.ruler(root) == bare
    for other in go((LINE % "乙", LINE.replace("lift(", "-lift(") % "乙")), go(value=2.):
        assert other[0] != first[0] and other[1] == bare
    monkeypatch.setattr(s, "SOURCE", s.SOURCE.replace("missing.ge(.2)", "missing.ge(.3)"))
    assert "missing.ge(.2)" in s.PARTS["basis"] and s.ruler(root) != bare


def test_rebuild_swaps_whole_files(s, tmp_path, monkeypatch):
    """重算矩阵时，别的进程读到的一直是旧的整份；算完换上新的，目录里只剩四个文件。工人进程手上没有这一类，照传过去的原文接。"""
    np, real, seen, n = s.np, s.feature, [], 24 * 60
    g = np.exp(np.random.default_rng(241).standard_normal((n, 9)).cumsum(0) * .01)
    np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), coins=["BTCUSDT", *"ABCDEFGH"], rank=np.tile(np.arange(1., 10), (n, 1)), mark_open=g, **dict.fromkeys("ohlcvfp", g))
    for k, v in dict(HOURS=s.HOURS[:n], SEG=np.array([0])).items():
        monkeypatch.setattr(s, k, v)
    den = tmp_path / "假料"
    s.wear(fake(tmp_path, 2))
    s.gather(tmp_path)
    s.prepare(tmp_path)
    old = {x: np.load(den / x) for x in ("signal.npy",)}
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
    assert sorted(x.name for x in den.iterdir()) == sorted(["料", "料.npz", "signal.npy", "price.npz", "signal.txt"])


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
    for k, v in dict(HOURS=hours, SEG=np.array([0, 62 * 24]), MONTHS=["2022-07", "2022-08", "2024-04"], DAYS=set()).items():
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
    s.np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), **dict.fromkeys(s.FEED, [1]))
    old = tmp_path / "换档.csv"
    old.write_text("2024-01-01,30,18,18\n")
    ledger(tmp_path, 真钱={"假": {"cost_bp": [24] * 30}})
    assert s.shelter(tmp_path) == (pytest.approx(.0016), tmp_path / "每边9和16-abc")
    monkeypatch.setattr(s, "SLIP", .0015)
    assert s.shelter(tmp_path) == (.002, tmp_path / "每边9和20-abc")
    assert old.read_text() == "2024-01-01,30,18,18\n"


@pytest.mark.parametrize("count, make, verdict", [
    (1, lambda p, n: p.还.shift(-1), "不可核验"),  # 只有短于 WARM 的末段有料，前两段两边全空
    (8, lambda p, n: p.还.shift(-1).fillna(0.), "不可核验"),  # 补零后八币并列，名次都有，强度全空
    (1, lambda p, n: p.还 if n == 672 else p.借, "不可核验"),  # 其余回看都对，也不能替 672 作证
    (1, lambda p, n: p.借.shift(-1), "对不上"),  # 整段能看到下一根，实盘切片看不到
    (1, lambda p, n: (10 * p.还.shift(-1)).fillna(p.借).fillna(1.), "对不上"),  # 前两段都正常，只有短末段偷看下一根
    (1, lambda p, n: (10 * p.还).fillna(p.借).fillna(1.), "对得上"),
    (1, lambda p, n: p.借, "对得上"),  # 首段空，次段只有一个币，截面名次空但强度能比
    (8, lambda p, n: p.f, "对得上"),  # 次段末尾才有 48 根，强度空但八币名次有差别
])
def test_check_needs_overlap_per_signal_and_lookback(s, tmp_path, monkeypatch, capsys, count, make, verdict):
    s.wear(fake(tmp_path, 2, change=(" + p.还", "")))
    s.SIG["假乙"] = "通用", 0, make
    np, width = s.np, s.WARM + 24
    monkeypatch.setattr(s, "HOURS", s.HOURS[:2 * width + 720])
    monkeypatch.setattr(s, "SEG", np.array([0, width, 2 * width]))
    t = np.arange(len(s.HOURS))[:, None].repeat(count, axis=1)
    bars = dict.fromkeys((*s.FEED, "rank"), np.ones(t.shape))
    bars["f"] = np.where(t >= 2 * width - 48, np.arange(count) + 1., np.nan)
    np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), coins=[f"C{i}USDT" for i in range(count)], candle=np.ones(t.shape, bool), **bars,
             借=np.where(t >= width, t % 7 + 1., np.nan), 还=np.where(t >= 2 * width, t % 7 + 1., np.nan))
    with pytest.raises(SystemExit) as error:
        s.check(tmp_path, ["假甲", "假乙"])
    first, second = capsys.readouterr().out.splitlines()
    assert first == "假甲 对得上" and second.startswith("假乙 " + verdict)
    assert error.value.code == (0 if verdict == "对得上" else 1)


@pytest.mark.parametrize("shift", [-1, 0])
def test_check_rejects_infinite_strength(s, tmp_path, monkeypatch, capsys, shift):
    """float32 平方下溢，整段为无穷大。切片末根无论缺值还是同样无穷，都不能判相符。"""
    s.wear(fake(tmp_path, 1))
    np = s.np
    s.SIG["假甲"] = "通用", 0, lambda p, n: (1e-24 * p.借.shift(shift)).fillna(0).astype(np.float32)
    monkeypatch.setattr(s, "HOURS", s.HOURS[:s.WARM + 24])
    monkeypatch.setattr(s, "SEG", np.array([0]))
    coins = [f"C{i}USDT" for i in range(8)]
    np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), coins=coins, candle=np.ones((len(s.HOURS),len(coins)), bool), **dict.fromkeys((*s.FEED, *s.KEYS, "rank"), np.ones((len(s.HOURS), len(coins)))))
    with pytest.raises(SystemExit) as error:
        s.check(tmp_path, ["假甲"])
    out = capsys.readouterr().out
    assert "假甲" in out and "对得上" not in out and error.value.code == 1


@pytest.mark.parametrize("case,part", [
    ("lookahead-analysis", 0), ("not_found", 0), ("too_few", 0), ("only_four", 0), ("only_four", 1), ("only_four", 2),
    ("biased", 0), ("short_bias", 0), ("sparse_bias", 0), ("sparse_clean", 0), ("sparse_clean", 1), ("sparse_clean", 2),
    ("late_bias", 2), ("decision_bias", 0), ("backtesting", 0), ("custom_exit", 0), ("after_export", 0), ("missing", 0),
    ("partial", 0), ("invalid", 0), ("other", 0), ("empty", 0), ("duplicate", 0), ("directory", 0), ("good", 0), ("good", 1), ("good", 2),
])
def test_native_uses_only_this_run(s, tmp_path, monkeypatch, case, part):
    """用真前视分析和 ZIP，行情、成交和命令入口用假件。先放一张同名旧卷，验证失败不落对账单。"""
    from freqtrade.commands import Arguments
    from freqtrade.data.dataprovider import DataProvider
    from freqtrade.optimize import backtesting
    from freqtrade.optimize.analysis import lookahead
    from freqtrade.optimize.analysis.lookahead_helpers import LookaheadAnalysisSubFunctions
    from freqtrade.strategy import interface
    from freqtrade.util import CustomProgress

    specs = [(side, 1, 0, 0, 0, 0, 0) for side in ("动量顺", "动量逆")]
    names, calls = list(map(s.name, specs)), []
    hours = s.pd.DatetimeIndex([t for start, _ in s.DEV for t in s.pd.date_range(start, periods=240, freq="h")])
    a, home = part * 240, tmp_path / f"native-{part}"
    results = home / "backtest_results"
    results.mkdir(parents=True)
    monkeypatch.setattr(s, "HOURS", hours)
    monkeypatch.setattr(s, "SEG", s.np.arange(0, len(hours), 240))
    tick = s.np.full((1, len(hours) // s.STEP), .01)
    monkeypatch.setattr(s, "DATA", {"tick": tick, "cost": s.np.full_like(tick, s.FEE + s.SLIP)})
    monkeypatch.setattr(s, "load", lambda *_: calls.append("对账"))
    s.np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), coins=["AUSDT"], **dict.fromkeys((*s.FEED, "mark_open"), s.np.ones((len(hours), 1))))
    (home / "前视.csv").write_text(f"strategy,has_bias,total_signals\n{names[1]},False,5\n")
    def play(spec, spin, log):
        log[0] = (0, 1, a + 1, a + 9, 1, 0, 0, 1)
    monkeypatch.setattr(s, "play", play)
    def export(folder, stamp, tag, keys):
        trade = dict(pair="A/USDT:USDT", open_date=str(hours[a+1]), close_date=str(hours[a+9]), is_short=False,
                     open_rate=1., close_rate=1., amount=1., profit_abs=-2*(s.FEE+s.SLIP), exit_reason=tag)
        data = {n: dict(trades=[] if tag == "new" and case == "empty" and n == names[1] else [trade]) for n in keys}
        return backtesting.store_backtest_results(dict(exportdirectory=folder, original_config={}),
                                                  dict(strategy=data, metadata={}, strategy_comparison=[]), stamp)
    monkeypatch.chdir(tmp_path)
    export(results, "old", "old", names)
    export(tmp_path, "new", "old", names)  # 按相对文件名读取会捡到同名旧卷。

    if case == "directory":
        prior = results / "stale.zip"
        prior.mkdir()
        export(prior, "old", "old", names)
        monkeypatch.setattr(backtesting, "store_backtest_results", lambda *_: prior)

    class Signal(interface.IStrategy):
        def populate_indicators(self, df, metadata):
            bars = self.dp.get_pair_dataframe(metadata["pair"], "1h")
            df["score"] = bars.close.shift(-1 if case == "decision_bias" else 0).fillna(1.)
            return df
    # 每段每规格单独过五笔。另一规格有五笔、三段合计过五笔，都不能补这一段。
    expected = {"too_few": 0, "only_four": 4, "short_bias": 4, "sparse_bias": 1, "late_bias": 1, "sparse_clean": (1, 5, 0)[part]}.get(case, 5)
    def prepare(check, data, pairs):
        count = expected if check.local_config["strategy"] == names[1] else 5
        biased = check.local_config["strategy"] == names[1] and case in ("biased", "short_bias", "sparse_bias", "late_bias")
        delay = s.pd.Timedelta(hours=2 if biased else 0)
        opened = s.pd.date_range(data.from_dt, periods=count, freq="24h") + s.pd.Timedelta(hours=1)
        opened = opened[opened + delay <= data.to_dt]
        dates = s.pd.date_range(data.from_dt, data.to_dt, freq="h")
        bars = s.pd.DataFrame(dict(date=dates, close=1. + dates.isin(opened)))
        bot = Signal(dict(runmode="backtest"))
        bot.dp = DataProvider(bot.config, None)
        bot.dp._historic_ohlcv = lambda *a, **kw: bars
        data.timeframe, data.indicators = "1h", bot.advise_all_indicators({pairs[0]: bars})
        data.result = dict(results=s.pd.DataFrame(dict(pair=pairs[0], open_date=opened,
                                                      close_date=opened + s.pd.Timedelta(hours=8), exit_reason="exit_signal")))
    def custom_exit():
        raise ValueError("平仓报错")
    def run(args):
        calls.append(args["command"])
        if calls[-1] == case: return 2
        if calls[-1] == "lookahead-analysis":
            if case == "not_found" and args["strategy"] == names[1]: return
            name = names[0] if case == "other" else args["strategy"]
            check = lookahead.LookaheadAnalysis(args, dict(name=name, location=Path(name + ".py")))
            check.start(CustomProgress(disable=True))
            if args.get("lookahead_analysis_exportfilename"):
                assert check.current_analysis.total_signals == (5 if name == names[0] else expected)
                if case == "decision_bias": assert "score" in check.current_analysis.false_indicators
                if name == names[1] and case in ("short_bias", "sparse_bias", "late_bias"):
                    assert check.current_analysis.false_entry_signals > 0
                assert json.loads(Path(args["config"][0]).read_text())["startup_candle_count"] == 0
                actual = s.pd.date_range(check.full_varHolder.from_dt, check.full_varHolder.to_dt, freq="h")
                assert actual.equals(hours[a:a+240].tz_localize("UTC"))
                LookaheadAnalysisSubFunctions.export_to_csv(args, [check])
        elif case != "missing":
            if case == "custom_exit": interface.strategy_safe_wrapper(custom_exit, default_retval=False)()
            path = export(results, "new", "new", names[:1] if case == "partial" else names)
            if case == "invalid": path.write_bytes(b"broken")
            if case == "duplicate": export(results, "again", "new", names)
            if case == "after_export": raise SystemExit(2)
    monkeypatch.setattr(lookahead.LookaheadAnalysis, "prepare_data", prepare)
    for key in ("reduce_verbosity_for_bias_tester", "restore_verbosity_for_bias_tester"):
        monkeypatch.setattr(lookahead, key, lambda: None)
    parse = Arguments.get_parsed_arg
    monkeypatch.setattr(Arguments, "get_parsed_arg", lambda self: parse(self) | dict(func=run))
    if case == "good" or case == "sparse_clean" and part == 1:
        s.native(tmp_path, specs, part)
        assert calls == ["lookahead-analysis"] * 2 + ["backtesting", "对账"]
        assert all(s.pd.read_csv(home / f"{name}.csv").exit_reason.tolist() == ["new"] for name in names)
    else:
        with pytest.raises(SystemExit) as error:
            s.native(tmp_path, specs, part)
        assert error.value.code == (2 if case in ("lookahead-analysis", "backtesting", "custom_exit", "after_export") else 1)
        assert all(not (home / f"{name}.csv").exists() for name in names) and "对账" not in calls
        assert ("backtesting" in calls) == (case in ("backtesting", "custom_exit", "after_export", "missing", "partial", "empty", "invalid", "duplicate", "directory"))


@pytest.mark.parametrize("fail,case", [("", "错单"), ("lookahead-analysis", ""), ("backtesting", ""), ("", "反手"), ("", "变粗"), ("", "变细"), ("", "跳空"), ("", "占仓"), ("前视", "True"), ("前视", "不足"), ("", "第二段"), ("", "两档"), ("", "异号")])
def test_native(s, tmp_path, monkeypatch, capsys, fail, case):
    """两笔平价单先对齐，再把多单改空、空单晚平八小时。任一子命令报错都不能读旧导出。前视有偏差或不足 5 笔，原生返回零也停；每段查自己的时段。"""
    ns, spec, hours = s.types.SimpleNamespace, ("动量顺", 0, 0, 0, 0, 0, 0), s.HOURS[:256 if case == "占仓" else 64]
    monkeypatch.setattr(s, "HOURS", hours)
    part = int(case == "第二段")
    monkeypatch.setattr(s, "SEG", s.np.zeros(part + 1, int))
    grid = dict.fromkeys(s.FEED, s.np.ones((len(hours), 1)))
    grid["mark_open"] = grid["o"] * 2
    # 第 5 根真实零量，第 6 根补齐，第 7 根报了最低价却缺量。后两根不排名，价格仍能触发止损。
    grid.update(dict.fromkeys("ohlc", s.np.full((len(hours), 1), 100.)))
    grid["l"] = grid["l"].copy()
    grid["l"][7] = 70
    grid["v"] = grid["v"].copy()
    grid["v"][5:8] = 0
    grid["candle"] = ~s.np.isin(s.np.arange(len(hours)), [6, 7])[:, None]
    monkeypatch.setattr(s, "panel", lambda _: dict(grid, coins=["AUSDT"]))
    saved = {}
    monkeypatch.setattr(s.pd.DataFrame, "to_feather", lambda table, path: saved.update({path.name: table}))
    monkeypatch.setattr(s, "load", lambda *_: None)
    tick = s.np.full((1, 8), .00001)
    tick[0, 0] = .01
    monkeypatch.setattr(s, "DATA", {"tick": tick, "cost": s.np.full(tick.shape, s.FEE + s.SLIP)})
    logs = [(0, 1, 1, 9, 1, 0, 0, 1), (0, -1, 25, 33, 1, 0, 0, 1)]
    def play(_, spin, log):
        log[:len(logs)] = logs
    monkeypatch.setattr(s, "play", play)
    date = lambda h: f"{hours[h]}+00:00"
    trades = [dict(pair="A/USDT:USDT", open_date=date(h), close_date=date(h + 8), is_short=h == 25,
                   open_rate=1., close_rate=1., amount=1, profit_abs=-.0032, exit_reason="定时") for h in (1, 25)]
    calls = []
    def run(argv):
        calls.append(argv[0])
        assert saved["A_USDT_USDT-1h-mark.feather"].open.tolist() == grid["mark_open"][:, 0].tolist()
        raw = saved["A_USDT_USDT-1h-futures.feather"]
        assert raw.low.tolist() == grid["l"][:, 0].tolist() and raw.volume.iat[5] == 0
        assert raw.date[(raw.close * raw.volume).notna()].tolist() == hours.delete([6, 7]).tz_localize("UTC").tolist()
        if argv[0] == fail:
            raise SystemExit(2)
        if argv[0] == "lookahead-analysis":
            option = dict(zip(argv, argv[1:]))
            assert option["--timerange"] == f"{hours[0]:%Y%m%dT%H%M}-{hours[-1]:%Y%m%dT%H%M}" and option["--targeted-trade-amount"] == "5"
            Path(option["--lookahead-analysis-exportfilename"]).write_text("strategy,has_bias,total_signals\n" + f"{s.name(spec)},{case == 'True'},5\n" * (case != "不足"))
        if argv[0] == "backtesting":
            assert float(argv[argv.index("--fee") + 1]) == pytest.approx(.0016)
            backtesting.store_backtest_results()
    def stats(path):
        assert not fail and calls == ["lookahead-analysis", "backtesting"]
        return {"strategy": {s.name(spec): {"trades": trades}}}
    from freqtrade.data.btanalysis import get_tick_size_over_time
    from freqtrade.optimize import backtesting
    modules = s.sys.modules
    monkeypatch.setitem(modules, "ccxt.async_support", ns(binance=ns(fetch_markets=None)))
    monkeypatch.setitem(modules, "freqtrade.exchange", ns(Binance=ns(load_leverage_tiers=None)))
    monkeypatch.setitem(modules, "freqtrade.optimize.analysis.lookahead", ns(LookaheadAnalysis=ns(prepare_data=None)))
    archive = tmp_path / "new.zip"
    archive.touch()
    monkeypatch.setattr(backtesting, "store_backtest_results", lambda: archive)
    monkeypatch.setitem(modules, "freqtrade.data.btanalysis", ns(load_backtest_stats=stats, get_tick_size_over_time=get_tick_size_over_time))
    monkeypatch.setitem(modules, "freqtrade.main", ns(main=run))
    monkeypatch.setitem(modules, "freqtrade.commands", ns(Arguments=lambda argv: ns(get_parsed_arg=lambda: {"func": lambda args: run(argv)})))
    if fail:
        with pytest.raises(SystemExit) as error:
            s.native(tmp_path, [spec], 0)
        assert calls == ["lookahead-analysis"] and error.value.code == 1 and "前视" in capsys.readouterr().out if fail == "前视" else error.value.code == 2 and calls[-1] == fail
        return

    def check(lost, unknown=0):
        calls.clear()
        if lost:
            with pytest.raises(SystemExit) as error:
                s.native(tmp_path, [spec], part)
            assert error.value.code == 1
        else:
            s.native(tmp_path, [spec], part)
        header, row = capsys.readouterr().out.strip().splitlines()[-2:]
        counts = dict(zip(header.split(), row.split()[1:]))
        assert int(counts["对不上"]) == lost and int(counts["不可裁决"]) == unknown
        return s.pd.read_csv(tmp_path / f"native-{part}" / f"{s.name(spec)}.csv")

    if case in ("两档", "异号"):
        # 进场大币、出场普通币。按原生统一费率亏，按信号费率赚。第二笔空头档位相反。
        fixed, cheap = s.FEE + s.SLIP, s.FEE + s.BIG_SLIP
        s.DATA["cost"][0, [0, 4]] = cheap
        # 两个别段才上市的币在本段都没原生合约。不能错配在市币的成本。
        extra = s.np.full((len(hours), 2), s.np.nan)
        packed = {k: s.np.column_stack((s.np.zeros_like(extra, bool) if k == "candle" else extra, v)) for k, v in grid.items()}
        monkeypatch.setattr(s, "panel", lambda _: dict(packed, coins=["XUSDT", "YUSDT", "AUSDT"]))
        for key in ("tick", "cost"):
            s.DATA[key] = s.np.vstack([s.np.full((2, 8), fixed), s.DATA[key]])
        for i, (h, way) in enumerate(((1, 1), (25, -1))):
            fill = 1 + way * .002
            logs[i] = (2, way, h, h+8, fill * 1000, .002, .00005, 1000)
            trades[i].update(open_rate=1000., close_rate=fill * 1000, amount=.001, profit_abs=.002-.00005-fixed*(1+fill))
        if case == "异号":
            trades[0]["profit_abs"] -= .0003  # 小于原容差，扣完两边费用后盈亏相反
            assert check(1).判定.tolist() == ["对不上", "相符"]
        else:
            table = check(0)
            want = [.00195-cheap*2.002, .00195-fixed*1.998]
            assert want[0] > 0 > want[1] and trades[0]["profit_abs"] < 0
            for field in ("net", "net_ft"):
                assert table[field].tolist() == pytest.approx(want)
        return
    if case in ("变粗", "变细", "跳空", "占仓"):
        from test_core import market
        hours = s.pd.date_range("2002-01-24" if case == "占仓" else "2002-01-31", periods=len(hours), freq="h")
        monkeypatch.setattr(s, "HOURS", hours)
        grid.update({k: s.np.full((len(hours), 1), .3966) for k in "ohlc"})
        grid["h"][[0, 34]] = .396611  # 前月与平仓后出现六位，入场当月到当时只见四位
        def replay(_, spin, log):
            s.DATA["cost"] = s.FEE + s.SLIP
            s.fight(e, e.astype(float), [(0, 24 if case == "占仓" else 8)], spin, log=log)
        monkeypatch.setattr(s, "play", replay)
        if case == "变细":
            # 平仓后首次报到六位。两种当时报价都在四位止损，原生按全月六位定时退出。
            grid["h"][0], grid["l"][31] = .3966, .2975
            e = market(s, monkeypatch, grid["o"].T, grid["l"].T, grid["h"].T)
            e[0, 3], s.DATA["tick"][:] = 1, .0001
            trades[:] = [dict(trades[0], open_date=date(25), close_date=date(33), open_rate=.3966,
                              close_rate=.3966, profit_abs=-.0032*.3966)]
            row = check(1, 1).iloc[0]
            assert row.判定 == "止损精度敏感，不可裁决"
            assert row.close == row.close_month == 31 and row.close_native == 33
            assert (s.DATA["tick"] == .0001).all()
            return
        if case == "跳空":
            # 两次回放都取开盘价。按月档重舍入到 .2973，已在这一根的最低价之下。
            grid["o"][31] = grid["c"][31] = .297311
            grid["l"][31], grid["h"][31] = .297301, .297321
            e = market(s, monkeypatch, grid["o"].T, grid["l"].T, grid["h"].T)
            e[0, 3], s.DATA["tick"][:] = 1, .000001
            trades[:] = [dict(trades[0], open_date=date(25), close_date=date(31), open_rate=.3966, close_rate=.297311,
                              profit_abs=.297311-.3966-.0016*(.3966+.297311), exit_reason="stop_loss")]
            row = check(1, 1).iloc[0]
            assert row.fill == row.fill_month == .297311 and row.判定 == "精度不足，不可裁决"
            return
        if case == "占仓":
            # 193 时开的仓月档提前止损，故 201 时又开，225 时没开。末笔按原生核，不再算一次止损变动。
            grid["l"][199], grid["h"][200] = .2975, .396611
            e = market(s, monkeypatch, grid["o"].T, grid["l"].T, grid["h"].T)
            e[0, [24, 25, 28]], s.DATA["tick"][:] = 1, .000001
            trades[:] = [dict(trades[0], open_date=date(h), close_date=date(h+24), open_rate=.3966,
                              close_rate=.3966, profit_abs=-.0032*.3966) for h in (193, 225)]
            assert check(1, 1).判定.tolist() == ["止损精度敏感，不可裁决", "相符，月档无同笔"]
            trades[-1]["close_date"] = date(248)
            assert check(2, 1).判定.iloc[-1] == "对不上"
            # 原生 185 时反手，193 时筛选和月档同入却异出。225 时月档占仓，不能漏掉或重复计这次分歧。
            grid["l"][185], grid["h"][200] = .2974, .3966
            grid["o"][231] = grid["c"][231] = .297311
            grid["l"][231], grid["h"][231] = .297301, .297321
            e = market(s, monkeypatch, grid["o"].T, grid["l"].T, grid["h"].T)
            e[0, [22, 23, 24, 25, 28]], s.DATA["tick"][:] = [1, -1, 1, 1, 1], .000001
            trades[:] = [dict(trades[0], open_date=date(a), close_date=date(b), is_short=a == 185, close_rate=p,
                              profit_abs=p-.3966-.0016*(.3966+p), exit_reason="定时" if a == 185 else "stop_loss")
                         for a, b, p in ((177, 185, .29745), (185, 209, .3966), (225, 231, .297311))]
            rows = check(1, 1)
            assert rows.判定.tolist() == ["相符", "反手宽免", "止损精度敏感，不可裁决", "相符，月档无同笔"]
            assert (rows.close[2], rows.close_month[2]) == (217, 199)
            return
        for way in (1, -1):
            trades[:] = [dict(trades[0], is_short=way < 0, open_date=date(25), close_date=date(33),
                             open_rate=.3966, close_rate=.3966, profit_abs=-.0032 * .3966)]
            for hit in (True, False):
                grid["l"][31] = .2975 if hit and way > 0 else .3966
                grid["h"][31] = .4957 if hit and way < 0 else .3966
                e = market(s, monkeypatch, grid["o"].T, grid["l"].T, grid["h"].T)
                e[0, 3] = way
                s.DATA["tick"][:] = .000001
                row = check(int(hit), int(hit)).iloc[0]
                assert row.判定 == ("止损精度敏感，不可裁决" if hit else "相符")
                assert (row.tick, row.tick_month, row.close, row.close_month) == (.000001, .0001, 33, 31 if hit else 33)
                assert (s.DATA["tick"] == .000001).all()
        return
    if case == "反手":
        # 止损当根原生独自反手，17 时同刻反向仍宽免。25 时同向重新核对，晚平和 49 时少一笔各算一次。
        logs.append((0, -1, 17, 25, 1, 0, 0, 1))
        trades[0]["exit_reason"] = "stop_loss"
        trades.insert(1, dict(trades[1], open_date=date(9), close_date=date(17)))
        trades.insert(2, dict(trades[0], open_date=date(17), close_date=date(25), exit_reason="定时"))
        trades[1]["is_short"] = False  # 止损后同向重开不是反手
        check(2)
        trades[1]["is_short"] = True
        assert check(0).判定.tolist() == ["相符", "反手宽免", "反手宽免", "相符"]
        logs.append((0, 1, 49, 57, 1, 0, 0, 1))
        check(1)
    else:
        trades[0]["open_rate"] = trades[0]["close_rate"] = s.np.nextafter(1., 2.)
        # 开仓时只见到两位，平仓才首次出现第五位。原生按开仓精度取整，净差不足 1 基点。
        logs[0] = (0, 1, 1, 9, 1.00004, .00004, 0, 1)
        assert check(1, 1).判定.tolist() == ["精度不足，不可裁决", "相符"]
        logs[0] = (0, 1, 1, 9, 1, 0, 0, 1)
        check(0)
        for field in ("open_rate", "close_rate"):
            trades[1][field] = 1.00001  # 差一个可表示的价位，净差再小也是错单
            check(1)
            trades[1][field] = 1.
        trades[0]["is_short"] = True
    trades[-1]["close_date"] = date(41)
    check(2)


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


def live(s, tmp_path, pairs, bars, spec=("动量顺", 0, 0, 0, 0, 0, 0)):
    """把一道题写成策略，接上假行情，按实盘的样子跑。"""
    import runpy
    from freqtrade.enums import RunMode
    s.write(tmp_path, spec)
    name = s.name(spec)
    bot = runpy.run_path(str(tmp_path / (name + ".py")))[name]({"runmode": RunMode.DRY_RUN, "user_data_dir": str(tmp_path)})
    bot.dp = s.types.SimpleNamespace(current_whitelist=lambda: pairs, get_pair_dataframe=lambda p, *_: bars[p], market=lambda p: {"id": p, "active": True})
    return bot


def test_pairlist_does_not_replace_strategy_candles(s, tmp_path):
    """币表取的五根短行情不会写主缓存，也不能改实报记录和已分析的末根。"""
    from freqtrade.data.dataprovider import DataProvider
    from freqtrade.enums import CandleType
    from freqtrade.exchange import Exchange
    ex = Exchange.__new__(Exchange)
    ex._klines, ex._pairs_last_poll_time, ex._pairs_last_refresh_time, ex._exchange_ws = {}, {}, {}, None
    bot = live(s, tmp_path, ["A"], {})
    bot.dp.ohlcv = DataProvider(bot.config, ex).ohlcv
    bot.bot_start()
    ticks = [[int(t.timestamp() * 1000), 1., 1., 1., 1., 1.] for t in s.pd.date_range("2020-01-01", periods=250, freq="h", tz="UTC")]
    key = ("A", "1h", CandleType.FUTURES)
    ex._process_ohlcv_df(*key, ticks, True, True, ticks[-1][0] + 10000)
    bot.ends["A"] = ticks[-2][0]
    small = ex._process_ohlcv_df(*key, ticks[-5:], False, True, ticks[-1][0] + 10000)
    assert len(small) == 4 and len(ex.klines(key)) == len(bot.candles["A"]) == 249 and "A" in bot.ends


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
    bot = live(s, tmp_path, pairs, bars, ("假甲顺", 1, 0, 0, 0, 0, 0))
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
def test_a_broken_feed_only_stops_entries(s, tmp_path, body, capsys):
    """「实盘」还没写、写错了，都只是不开新仓，主循环不倒。"""
    dates = s.pd.date_range("2024-05-01", periods=241, freq="h", tz="UTC")
    path = fake(tmp_path)
    head, tail = path.read_text().split('    kept["问过"]')
    path.write_text(head + f"    {body}\n\n\ndef lift" + tail.split("def lift")[1])
    s.wear(path)
    bot = live(s, tmp_path, ["A"], {"A": s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))}, ("假甲顺", 1, 0, 0, 0, 0, 0))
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


def test_press_reads_close_once(s, monkeypatch, tmp_path):
    h = s.pd.date_range("2002-01-01", periods=48, freq="h")
    monkeypatch.setattr(s, "HOURS", h)
    monkeypatch.setattr(s, "SEG", s.np.array([0, 24]))
    monkeypatch.setattr(s, "feature", lambda _: None)
    x = s.np.tile([1.1, 2.01], (len(h), 1))
    x[:24, 1] = s.np.nan
    s.np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), rank=x, o=x, h=x, l=x, c=x, f=x * 0, v=x, mark_open=x)
    reads, calls = [], []
    load, estimate = s.np.lib.npyio.NpzFile.__getitem__, s.estimated
    monkeypatch.setattr(s.np.lib.npyio.NpzFile, "__getitem__", lambda self, key: reads.append(key) or load(self, key))
    monkeypatch.setattr(s, "estimated", lambda bars: calls.append(len(bars)) or estimate(bars))
    s.press(tmp_path, tmp_path)
    assert reads.count("c") == 1 and calls == [24] * 3
    with s.np.load(tmp_path / "price.npz") as prices:
        assert prices["tick"][1].tolist() == [1.] * 3 + [.01] * 3


def test_price_tick_at_close(s, monkeypatch, tmp_path):
    # 跨月保留，跨段清零。成交时开盘已知，高低收要等下一小时，微价不能当成整数。
    h = s.pd.date_range("2002-01-31", periods=72, freq="h")
    monkeypatch.setattr(s, "HOURS", h)
    monkeypatch.setattr(s, "SEG", s.np.array([0, 48]))
    monkeypatch.setattr(s, "feature", lambda _: None)
    x = s.np.tile([100.1, 0.00000111], (len(h), 1))
    opening, high = x.copy(), x.copy()
    high[[8, 9, 31, 33], 0] = [100.11, 100.111, 100.12, 100.11111]
    opening[33, 0] = 100.1111
    s.np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), coins=["A", "B"], rank=x, o=opening, h=high, l=x, c=x, f=x * 0, v=x, mark_open=x)
    s.press(tmp_path, tmp_path)
    with s.np.load(tmp_path / "price.npz") as price:
        assert price["tick"][0].tolist() == [.1, .01, .001, .001, .0001, .00001, .1, .1, .1]
        assert (price["tick"][1] == 1e-8).all()
    bars = s.pd.DataFrame(dict(date=h, open=opening[:, 0], high=high[:, 0], low=x[:, 0], close=x[:, 0]))
    t = s.estimated(bars.copy())
    assert [t.asof(h[i]) for i in (8, 9, 10, 33, 34)] == [.1, .01, .001, .0001, .00001]
    bars.loc[33:, "date"] += s.pd.Timedelta(days=30)
    assert s.estimated(bars).asof(h[33]) == .001  # 缺整月不能借下个月的开盘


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
        s.np.savez(tmp_path / "panel.npz", sample=json.dumps(s.DEV), coins=["BTCUSDT", "BELUSDT"], rank=x, o=x, h=x, l=x, c=x, f=fees, v=x, mark_open=mark)
        s.press(tmp_path, tmp_path)
    prepare()
    with s.np.load(tmp_path / "price.npz") as price:
        assert price["f"][1, j] == pytest.approx(native["_ff_fee_per_unit"].iat[0], abs=1e-14)
    mark[j, 1] = s.np.nan
    with pytest.raises(ValueError, match="标记开盘价"):
        prepare()


@pytest.mark.parametrize("side,way", [(1, 1), (2, -1), (0, 1)])
def test_reversal_closes_before_side_filter(s, monkeypatch, side, way):
    # 第 1 小时进，第 9 小时反向平。只许双向同刻反手，后面的信号不能影响这笔。
    from test_core import market
    np = s.np
    market(s, monkeypatch, np.full((1, 48), 100.))
    z = np.zeros((1, 1, 2, 1, 6))
    z[0, 0, 0, 0, :2] = [2 * way, -2 * way]
    s.DATA.update(z=z, lack=np.zeros((1, 6), bool))
    for later in (0, -2 * way):
        z[0, 0, 0, 0, 2:] = later
        log = np.zeros((6, 8))
        s.play(("动量顺", 1, 2, 0, 0, 0, side), np.array([0]), log)
        assert log[0, 1:4].tolist() == [way, 1, 9]
        assert log[1, 1:3].tolist() == ([0, 0] if side else [-way, 9])


@pytest.mark.parametrize("side,way", [(1, 1), (2, -1), (0, -1)])
def test_native_reversal_closes_before_side_filter(s, tmp_path, side, way):
    s.wear("合成.py", """字 = "甲"
def 取数(*args): pass
def 实盘(*args): pass
SIG = {"反转": ("合成", 0, lambda p, n: p.甲 - 2)}
""")
    dates = s.pd.date_range("2020-01-01", periods=241, freq="h", tz="UTC")
    bars = s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))
    bot = live(s, tmp_path, ["A"], {"A": bars}, ("反转顺", 1, 2, 0, 0, 0, side))
    bot.extra["合成"] = {"A": {int(t.timestamp() * 1000): {"甲": 2. + way * ((t == dates[-9]) - (t == dates[-1]))} for t in dates}}
    frame = bot.board(0)["A"]
    assert frame.way.iloc[-2:].tolist() == [way, 0 if side else -way]
    bot.dp.get_analyzed_dataframe = lambda *_: (frame, None)
    note, now = {}, dates[-1] + s.pd.Timedelta("1h")
    trade = s.types.SimpleNamespace(is_short=way < 0, open_rate=1., date_entry_fill_utc=now - s.pd.Timedelta("8h"),
                                    get_custom_data=lambda k, d=None: note.get(k, d), set_custom_data=note.__setitem__)
    assert bot.custom_exit("A", trade, now, 1., 0.) == "反向信号"


def test_recent_gap_blocks_only_dependent_entry(s, monkeypatch, tmp_path):
    np, got = s.np, []
    s.wear(fake(tmp_path, 1))
    monkeypatch.setattr(s, "DATA", dict(z=np.ones((2, 3, 2, 1, 3)), rank=np.ones((1, 3)), lack=np.array([[False, True, False], [False, False, False]])))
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
    bot = live(s, tmp_path, pairs, bars)
    bot.dp.market = lambda q: {"id": q, "active": True, "info": {} if kind is None else {"contractType": kind if q[:3] in ("NEW", "XAU") else "PERPETUAL"}}
    seen, basis = [], bot.board.__func__.__globals__["basis"]
    monkeypatch.setitem(bot.board.__func__.__globals__, "basis", lambda g, rank: seen.append(rank.iloc[-1]) or basis(g, rank))
    assert set(bot.board(0)) == set(pairs)  # 不排名的也有一格，populate_indicators 才不报错
    rank = seen[0].rename(lambda q: q.split("/")[0])
    assert set(rank.index[rank.isna()]) == out and sorted(rank.dropna()) == list(np.arange(1., 5 - len(out)))


@pytest.mark.parametrize("moved", [True, False])
def test_recover_original_exam(full, tmp_path, monkeypatch, moved):
    s, picks, home = full.s, tmp_path / "挑.txt", tmp_path / "假料/每边"
    blank(s, monkeypatch)
    if moved:  # 写了挑.txt，考过.txt 没写成，换挑选目录、改题也只能补回原题
        replace = Path.replace
        def interrupted(path, dest):
            if dest.name == "考过.txt": raise OSError("中断")
            return replace(path, dest)
        with monkeypatch.context() as m:
            m.setattr(Path, "replace", interrupted)
            with pytest.raises(OSError, match="中断"): full.exam(tmp_path, picks)
        s.wear(fake(tmp_path, change=("假甲顺", "假乙顺")))
        root, other = tmp_path, tmp_path / "另挑.txt"
    else:  # 全场共用的数，八个币换成九个，缺口也照旧
        series = s.pd.Series([1., float("nan"), 3.], index=s.HOURS[:3])
        def shared(root, count):
            s.OWN.取数 = lambda *_: dict(借=series, 还=series + 1)
            s.np.savez(root / "料.npz", **s.tables(series.index, range(count), root))
        shared(home.parent, 8)
        full.exam(tmp_path, picks)
        root, other = tmp_path / "另场", picks
        s.wear(fake(tmp_path, kind="换名"))
        alias = root / "换名/每边"
        alias.mkdir(parents=True)
        shared(alias.parent, 9)
        monkeypatch.setattr(s, "shelter", lambda _: (0, alias))
    monkeypatch.setattr(s, "play", lambda *_: pytest.fail("同题重考"))
    with pytest.raises(SystemExit, match="考过了"): full.exam(root, other)
    assert "假甲顺" in (home / "考过.txt").read_text() and picks.read_text().count(" 吃单 ") == 1
    assert other == picks or not other.exists()


@pytest.mark.parametrize("case", ["换挑", "换考场", "未写完", "移走", "同目录"])
def test_exam_link(full, tmp_path, monkeypatch, case):
    import fcntl, os
    s, picks = full.s, tmp_path / "picks/挑.txt"
    picks.parent.mkdir()
    blank(s, monkeypatch)
    write, finish = Path.write_text, full.finish
    def interrupt(*_): raise OSError("中断")
    def partial(path, data, *a, **kw):
        if data == str(picks.resolve()):
            write(path, "")
            interrupt()
        return write(path, data, *a, **kw)
    with monkeypatch.context() as m:
        if case == "未写完": m.setattr(Path, "write_text", partial)
        else: m.setattr(full, "finish", interrupt)
        with pytest.raises(OSError, match="中断"): full.exam(tmp_path, picks)
    if case == "未写完":
        s.wear(fake(tmp_path, kind="下一类"))
        full.exam(tmp_path, picks)
        assert " 吃单 下一类 " in picks.read_text()
        return
    def locked(*args):
        fd = os.open(picks.parent if case == "换挑" else tmp_path, os.O_RDONLY)
        try:
            with pytest.raises(BlockingIOError): fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally: os.close(fd)
        finish(*args)
    monkeypatch.setattr(full, "finish", locked)
    paths = (tmp_path, tmp_path / "另挑.txt") if case == "换挑" else (tmp_path / "另场", picks)
    if case in ("移走", "同目录"):
        other = tmp_path / ("新处" if case == "移走" else "PICKS")
        if case == "移走": picks.parent.rename(other)
        elif not other.exists():  # 区分大小写的机器上用同目录的别名
            other.symlink_to(picks.parent, target_is_directory=True)
            (tmp_path / "假料/每边/考过.待").write_text(str(other / picks.name))
        lock = fcntl.flock
        monkeypatch.setattr(fcntl, "flock", lambda fd, mode: lock(fd, mode | fcntl.LOCK_NB))
        if case == "移走": picks = other / picks.name
        paths = (tmp_path, picks if case == "移走" else other / "另挑.txt")
    with pytest.raises(SystemExit, match="考过了"): full.exam(*paths)
    assert picks.read_text().count(" 吃单 ") == 1


@pytest.mark.parametrize("score,t,want", [(2.399, 3, "进池"), (3, 2.399, "进池"), (2.2, .001, "进池"), (1.999, 3, "停")])
def test_verdict_before_rounding(s, monkeypatch, score, t, want):
    """四舍五入不能把不够 2.4 的送检，也不能把微利当成零。"""
    import 跑满 as full
    np = s.np
    count = np.zeros((3, 4), int)
    count[:, 0] = 100
    monkeypatch.setattr(s, "K", 2)
    monkeypatch.setattr(s, "tval", lambda _: np.array([t, t - score + 1, t - score - 1]))
    monkeypatch.setattr(s, "play", lambda *_: (None, count, np.ones((3, 100))))
    got, net, trades, days, _ = full.mark(None)
    assert full.verdict(got, net, trades[0], days) == want


def test_btc_only_below_profitable(full, tmp_path, monkeypatch):
    """120 笔 01 时进、09 时平。当日 23 时收盘价与能看到的昨收方向正好相反。"""
    from test_core import market
    s, np = full.s, full.s.np
    s.wear(fake(tmp_path, change=("_1_0_0_1_0_0", "_1_0_0_0_0_0")))
    monkeypatch.setattr(s, "K", 9)
    close = np.full((len(s.HOURS), 2), 100.)
    close[199*24+23:320*24:24, 1] = np.resize([80., 120.], 121)
    s.store(tmp_path, dict(c=close, coins=["AUSDT", "BTCUSDT"], candle=close > 0))
    dates = np.arange(200, 320)
    price = np.full((1, len(s.HOURS)), 100.)
    price[0, 9::24] += np.random.default_rng(1904).normal(0, .5, len(s.YEAR))
    price[0, dates*24+9] = np.tile([101., 99.], 60)
    fee = np.zeros_like(price)
    fee[0, dates*24+8] = .01
    e = market(s, monkeypatch, price, paid=fee)
    e[0, dates*3] = 1
    monkeypatch.setattr(s, "pose", lambda _: (e, e.astype(float), None, None, e, (1, s.TOP)))
    spec = s.question()
    # 不记逐笔的原撮合，整批对照和真题同一套时移。
    net, stat, seen = s.play(spec, np.arange(s.K+1) * (len(s.YEAR)*3) // (s.K+1))
    t = s.tval(net)
    delta = t[0] - t[1:]
    assert not stat[:, 3].any()
    before = (delta.mean() / delta.std(), t[0], stat[:, 0], (seen[0] > 0).sum())
    picks = tmp_path / "挑.txt"
    full.exam(tmp_path, picks)
    row = s.receipt(tmp_path / "假料/每边/考过.txt")
    assert row["成绩"] == before[0] and row["净t"] == before[1]
    assert row["结论"] == full.verdict(*before[:2], before[2][0], before[3])
    groups = row["BTC200日均线"]
    assert groups == json.loads(picks.read_text().split("，登记 ")[1].split("，规格 ")[0])["BTC200日均线"]
    assert sum(part["笔数"] for part in groups.values()) == row["笔数"] == 120
    assert sum(x["笔数"] * (x["每笔净基点"] or 0) for x in groups.values()) == pytest.approx(stat[0, 2] * 10000)
    assert groups["下方"] == {"笔数": 60, "每笔净基点": pytest.approx(78.9)}
    assert groups["上方"] == {"笔数": 60, "每笔净基点": pytest.approx(-120.9)}


def test_btc_day_missing(s, tmp_path):
    np = s.np
    close = np.full((len(s.HOURS), 1), 100.)
    candle = close > 0
    candle[200*24+23] = False
    s.store(tmp_path, dict(c=close, coins=["BTCUSDT"], candle=candle))
    days = s.btc_days(tmp_path)
    assert days.iloc[:200].isna().all() and days.iloc[200] == 0
    assert days.iloc[201:401].isna().all() and days.iloc[401] == 0
    for start in s.SEG[1:] // 24:
        assert days.iloc[start:start+200].isna().all() and days.iloc[start+200] == 0


def test_btc_groups_without_close_still_count_the_short(s, tmp_path, monkeypatch):
    # 进场时的两边费率，平仓时已换档。收取资金费用负号，BTC 缺价不硬分上下。
    np = s.np
    monkeypatch.setattr(s, "DATA", dict(rank=np.ones((1, 3)), cost=np.array([[.009, .001, .002]])))
    log = np.array([[0, -1, 9, 17, 99., .01, -.0001, 100.]])
    groups = s.btc_groups(tmp_path, log, 1)
    assert groups["查不到"] == {"笔数": 1, "每笔净基点": pytest.approx(81.1)}
    assert groups["上方"] == groups["下方"] == groups["持平"] == {"笔数": 0, "每笔净基点": None}


def test_development_avoids_reserved_days(s, tmp_path, monkeypatch):
    # 边月不能先拿整月再切。合约在最后半个月才上市、没有任何月包也要取。
    pd = s.pd
    assert len(s.YEAR) == 2176
    assert [len(s.HOURS[i:j])//24 for i,j in s.blocks(len(s.HOURS))] == [967,904,305]
    dates = ("2019-12-31", "2020-01-01", "2022-08-24", "2022-08-25", "2023-01-05",
             "2023-01-06", "2025-06-27", "2025-06-28", "2026-02-28", "2026-03-01", "2026-12-30", "2026-12-31")
    assert [pd.Timestamp(d) in s.HOURS for d in dates] == [False,True,True,False,False,True,True,False,False,True,True,False]
    keys = []
    def listing(prefix, tag):
        if "monthly" in prefix:
            return [prefix + f"X-{m}.zip" for m in ("2022-08","2022-09","2023-01","2025-06","2026-02","2026-12")]
        return [prefix + f"X-{d}.zip" for d in dates]
    def read(_, key):
        keys.append(key)
        return pd.DataFrame([[pd.Timestamp(key[-14:-4]).value//10**6, 1]])
    monkeypatch.setattr(s, "ls", listing)
    monkeypatch.setattr(s, "pack", read)
    assert s.fetch((tmp_path, "fundingRate", "X"))[1] is None
    _, bars = s.fetch((tmp_path, "klines", "X"))
    assert [k[-14:-4] for k in keys] == ["2022-08-24","2023-01-06","2025-06-27","2026-12-30"]
    assert bars[0].count() == 4 and bars.index.equals(s.HOURS)


def test_untagged_panel_cannot_be_read_as_expanded_calendar(s, tmp_path):
    s.np.savez(tmp_path / "panel.npz", coins=["X"])
    with pytest.raises(ValueError, match="区间"):
        s.prices(tmp_path)
    s.store(tmp_path, dict(coins=["X"]))
    with s.prices(tmp_path) as grid:
        assert grid["coins"].tolist() == ["X"]

def test_expanded_null(full, tmp_path, monkeypatch):
    s = full.s
    monkeypatch.setattr(s, "K", 49)
    made(s, monkeypatch, 0, days=len(s.YEAR))
    full.exam(tmp_path, tmp_path/"挑.txt")
    row = s.receipt(tmp_path/"假料/每边/考过.txt")
    assert row["有数天数"] == 2176 and row["结论"] == "停"


def test_legacy_question_count_survives_new_calendar(full, tmp_path):
    # 一条无标准回执的旧题及另一条共 4 种写法。即使已考下限填少也不重置。
    s = full.s
    s.OWN.同源旧题 = {"甲":1, "乙":4}
    book = {"甲":["旧登记"], "乙":{"题数":4}}
    for count, expected in ((0,6),(2,6),(160,161)):
        s.OWN.已考题数 = count
        row = full.limits(tmp_path, book, "", "新", "新")
        assert row["题数"] == expected
        assert row["及格线"] == pytest.approx(3.546517474 if expected == 6 else 4.98221751)
    s.OWN.同源旧题 = {"伪造":1}
    with pytest.raises(SystemExit,match="同料"):
        full.limits(tmp_path, book, "", "新", "新")


def test_historical_batch_size_persists(full, tmp_path, monkeypatch):
    s = full.s
    # 同批第二行和后续批必须继承题数。旧登记按一行填少时，也不能低于实际旧题数。
    book = {"旧": {"题数": 4}}
    s.OWN.同源旧题 = {"旧": 1}
    assert full.limits(tmp_path, book, "", "新", "新")["题数"] == 5
    s.OWN.已考题数 = 160
    s.OWN.同批 = {s.KIND:[s.OWN.题, s.OWN.理], "下一道":["卖压逆_2_2_0_1_0_2", "交付缺货"]}
    row = full.limits(tmp_path, book, "", "新", "新")
    assert row["题数"] == 162
    book[s.KIND] = row | {"料摘要":"新", "用料摘要":"新"}
    monkeypatch.setattr(s, "KIND", "下一道")
    s.OWN.题, s.OWN.理 = s.OWN.同批[s.KIND]
    del s.OWN.已考题数, s.OWN.同源旧题
    assert full.limits(tmp_path, book, "", "新", "新")["题数"] == 162
    monkeypatch.setattr(s, "KIND", "再追加")
    s.OWN.题, s.OWN.理 = "买压顺_2_2_0_1_0_2", "急于赎回"
    del s.OWN.同批
    assert full.limits(tmp_path, book, "", "新", "新")["题数"] == 163


def test_limits_counts_cumulative_totals_once(full, tmp_path):
    # 40b7a21c 两批 6 行都没有同批字段，每行「题数」重复记录整组累计数。
    book = {str(i): dict(题数=n, 同源题数=n) for i,n in enumerate([17]*4+[13]*2)}
    full.s.OWN.同源旧题 = dict.fromkeys(book, 1)
    for previous in (17, 0):
        full.s.OWN.已考题数 = previous
        row = full.limits(tmp_path, book, "", "新", "新")
        assert row["题数"] == 18
        assert row["已考题数"] == 17
