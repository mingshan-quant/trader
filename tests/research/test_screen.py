"""只用合成数据核已登记策略、台账、数据源和时间边界。"""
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
    monkeypatch.setattr(screen, "PIPES", 1)
    for k in STATE:
        monkeypatch.setattr(screen, k, getattr(screen, k))
    return screen


def ledger(folder, **more):
    (folder / "登记.json").write_text(json.dumps({"独验登记": {}, "独验": {}, "开发": {}} | more, ensure_ascii=False, indent=2))


def test_the_ledger_closes_every_old_kind(s):
    """有结论的类都在台账「开发」里，换了尺子也不重考，写了「再开」的除外。一类一行，数都写全。"""
    import math
    book = json.loads(Path("ops/research/登记.json").read_text())
    rows = {k: v for k, v in book["开发"].items() if isinstance(v, dict)}
    sent = {x[1] for key in book["独验登记"] if key != "D-01" and (x := s.re.fullmatch(r"(\D+)-\d\d", key))}
    closed = sent | {k for k, row in rows.items() if row["结论"] != "能送" and not row.get("再开")}
    assert {"持仓", "现货和标记价", "盘口", "币本位", "官方宏观", "链上拥堵", "上市时间", "公布日历", "稳定币增发", "链上借贷", "链上新池子"} <= closed
    assert all(v["结论"] in ("能送", "进池", "没看清", "样本不足", "停") for v in rows.values())
    assert not any(k in sent and v.get("再开") for k, v in rows.items())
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


@pytest.fixture
def new_market(s, monkeypatch, tmp_path):
    for k in ("HOURS", "DEV", "SEG", "SAMPLE"):
        monkeypatch.setattr(s, k, getattr(s, k, ""), raising=False)
    monkeypatch.setattr(s, "__file__", str(tmp_path / "screen.py"))
    ledger(tmp_path)
    path = fake(tmp_path)
    def choose(a="2025-01-01", b="2026-01-01", c="2026-01-01", d="2026-03-01"):
        sample = {"市场": "合成市场", "开发区间": [a, b], "检验区间": [c, d]}
        s.wear(path, path.read_text() + f"\n新市场 = {sample!r}\n")
    return choose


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

    separate(s.DEV, [("2022-08-25", "2023-01-06"), ("2025-06-28", "2026-03-01")])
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


def test_feed_fits(s, tmp_path):
    for file in [fake(tmp_path), *sorted(Path("ops/research/料").glob("*.py"))]:
        s.wear(file)
        assert len(s.SIG) > 1, file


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
