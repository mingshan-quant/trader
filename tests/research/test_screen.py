# 4.1 三处实测错误的回归。写「照旧」的几行新旧代码都绿，其余在旧代码上都红。数全是编的，不碰行情，不连网，不判卷。
# tests 额度只剩两句，所以步骤写成元组，一行一步，pytest 就地取。
# 「挑」每行：题像不像（像就是第 0 号很好，其余是同一道的变体）、几天有盈亏、最后几次挑时全换成 84 号、台账里登记过的号、该打印的结论和号。
@__import__("pytest").mark.parametrize("pool,alike,days,last,gone,want", [
    *((pool, *row) for pool in ("配对", "跑满") for row in [
        (False, 1187, 0, [], "能送 52 64 58"),  # 都合格，照旧挑三道
        (True, 1187, 0, [], "能送 0"),  # 都合格，去重后剩两道，照旧挑最好的
        (True, 1187, 0, [0], "先不送 52"),  # 最好的登记过，只剩一道
        (True, 1187, 0, range(0, 80, 2), "先不送 没有"),  # 全登记过，一道不剩
        (True, 39, 0, [], "先不送 没有"),  # 只有 39 天有盈亏，样本都不够
        (True, 1187, 1, [84], "先不送 没有"),  # 以前很好，最后一次剩下的全登记过
    ]),
    # 恒定信号、甲、反向甲、乙。顺逆同源不配，异源仍按相关判。另核旧进度：两道同源和一道异源只扣后者。
    ("相似", None, 0, 0, [], [[1, 0, 0, 0], [0, 1, 1, 0], [0, 1, 1, 0], [0, 0, 0, 1]]),
    ("余量", None, 0, 0, [], 39),
    # 重建：每算一格以前，像别的进程那样打开信号和分格，都要是旧的整份。算完换上新的，目录里只剩五个文件。
    ("重建", True, 60, 0, [], (True, True, 5)),
    # 补费：真跑 build，月包和接口都是假的。X 每 8 小时交收，Y 每 4 小时、7 月 16 日才上市，Z 每 8 小时、8 月 10 日 9 点停牌。
    # 每行：接口少给最后几次（None 是拒绝）、哪些月包没有。该得到：资金费每一格都对（有正有负有零）、问的时间都在开发段里、每问一次歇一秒、问了几次。
    # 没取全就报缺在哪，被拒就停，不再敲，矩阵都不写。
    *(("补费", None, 0, *row) for row in [
        (0, [], (True, True, True, 0)),  # 月包都在，照旧，一次也不问
        (0, ["X-2022-08", "Y-2022-07", "Y-2024-04", "Z-2022-08"], (True, True, True, 4)),  # 段头、段尾、上市、停牌都碰到
        (0, ["X-2022-07", "X-2022-08", "X-2024-04"], (True, True, True, 3)),  # 一个月包都没有的币
        (1, ["X-2022-08"], "XUSDT 2022-08-31 16:00:00 起缺 1 次"),  # 只少最后一次
        (999, ["X-2024-04", "Z-2022-08"], "ZUSDT 2022-08-01 00:00:00 起缺 29 次"),  # 接口什么也没给
        (None, ["X-2022-07"], "HTTP Error 403: 问了 1 次"),
    ]),
])
def test_screen(tmp_path, monkeypatch, capsys, pool, alike, days, last, gone, want):
    assert ((
        s := monkeypatch.syspath_prepend("ops/research") or __import__("screen"), np := s.np,
        ranks := np.array([[0, 0, 0, 0], [1, -1, 1, -1], [-1, 1, -1, 1], [1, 1, -1, -1]], float).repeat(s.STEP, axis=1),
        monkeypatch.setattr(s, "NAMES", ["恒定", "甲", "反向甲", "乙"]),
        monkeypatch.setattr(s, "DATA", dict(rank=np.ones((1, ranks.shape[1])), z=np.broadcast_to(ranks[:, None, None, None, :], (4, 3, 2, 1, ranks.shape[1])))),
        seen := np.zeros((8, 1, 1, 9, 1), np.int8),
        seen[0, 0, 0, 1:4, 0].fill(1),
        s.kin().tolist() if pool == "相似" else s.remaining(seen),
    ) if pool in ("相似", "余量") else (
        full := monkeypatch.syspath_prepend("ops/research") or __import__("跑满"), s := full.s, np := full.np,
        z := np.random.default_rng(241).standard_normal((40, len(s.YEAR))) * .001,
        y := (np.r_[z[:1] + .0004, z[1] + .02 * z[1:]] if alike else z + .0001) * (np.arange(len(s.YEAR)) < days),
        who := [[[84 if c >= len(s.CUTS) - last else 2 * i, 0, 0, 83, 0, 0, 0, 0, 0] for i in range(40)] for c in range(len(s.CUTS))],
        (tmp_path / "跑满").mkdir(),
        np.savez(tmp_path / {"配对": "状态.npz", "跑满": "跑满/吃单-x.npz"}[pool], past=s.past(y, y != 0), path=np.repeat(y[None], len(s.CUTS), 0), spec=who, who=who),
        (tmp_path / "登记.json").write_text(" ".join(f"{x}_0_0_83_0_0_0_0_0" for x in gone)),
        monkeypatch.setattr(full, "__file__", tmp_path / "跑满.py"),
        monkeypatch.setattr(s, "shelter", lambda root: (0, root, "")),
        monkeypatch.setattr(full, "prove", lambda *_: None),
        full.pick(tmp_path),
        out := capsys.readouterr().out.split(),
        " ".join([out[0], *(x.split("_")[0] for x in out[7:])]),
    ) if pool in ("配对", "跑满") else (
        s := monkeypatch.syspath_prepend("ops/research") or __import__("screen"), np := s.np, first := s.SIG["动量"], then := s.SIG["加速"], real := s.feature, seen := [],
        g := np.exp(np.random.default_rng(241).standard_normal((24 * days, 9)).cumsum(0) * .01),
        np.savez(tmp_path / "panel.npz", coins=["BTCUSDT", *"ABCDEFGH"], rank=np.tile(np.arange(1., 10), (24 * days, 1)), **dict.fromkeys("ohlcvfp", g)),
        [monkeypatch.setattr(s, k, v) for k, v in dict(HOURS=s.HOURS[:24 * days], SEG=np.array([0]), SIG={"甲": first}).items()],
        monkeypatch.setattr(s.cf, "ProcessPoolExecutor", s.cf.ThreadPoolExecutor),
        s.prepare(tmp_path),
        old := {x: np.load(tmp_path / x) for x in ("signal.npy", "分格.npy")},
        monkeypatch.setattr(s, "SIG", {"甲": then}),
        monkeypatch.setattr(s, "feature", lambda job: seen.append(all(np.array_equal(np.load(tmp_path / x), v, equal_nan=True) for x, v in old.items())) or real(job)),
        s.prepare(tmp_path),
        (all(seen), not np.array_equal(np.load(tmp_path / "signal.npy"), old["signal.npy"], equal_nan=True), len(list(tmp_path.iterdir()))),
    ) if pool == "重建" else (
        s := monkeypatch.syspath_prepend("ops/research") or __import__("screen"), np := s.np, pd := s.pd, asked := [], naps := [],
        ms := lambda t: (t - pd.Timestamp(0)) // pd.Timedelta("1ms"),
        clock := pd.date_range("2022-07-01", "2024-05-01", freq="h"),  # 接口里什么时候都有数，开发段以外的也有
        hours := clock[(clock < "2022-09-01") | (clock >= "2024-04-01") & (clock < "2024-05-01")],
        born := {"YUSDT": pd.Timestamp("2022-07-16 03:00")}, dead := {"ZUSDT": pd.Timestamp("2022-08-10 09:00")},
        bill := {c: pd.DataFrame({0: ms(clock) + 7, 1: n, 2: (clock.day_of_year % 3 - 1) * 1e-4 * n}, clock)[(clock.hour % n == 0) & (clock > born.get(c, clock[0] - clock.freq))] for c, n in (("XUSDT", 8), ("YUSDT", 4), ("ZUSDT", 8))},
        real := {c: x[(x.index < dead.get(c, clock[-1])) & x.index.isin(hours)] for c, x in bill.items()},
        bars := {c: pd.DataFrame({0: ms(hours), **dict.fromkeys(range(1, 5), 1.), 5: (hours < dead.get(c, clock[-1])) * 1., 8: (hours < dead.get(c, clock[-1])) * 3, 9: (hours < dead.get(c, clock[-1])) * .4}, hours)[hours >= born.get(c, clock[0])] for c in bill},
        [monkeypatch.setattr(s, k, v) for k, v in dict(HOURS=hours, SEG=np.array([0, 62 * 24]), MONTHS=["2022-07", "2022-08", "2024-04"]).items()],
        shop := {f"data/futures/um/monthly/{kind}/{c}/{hour}{m}.zip": x for kind, hour, book in (("klines", "1h/", bars), ("premiumIndexKlines", "1h/", bars), ("fundingRate", "", real))
                 for c, table in book.items() for m, x in table.groupby(table.index.strftime("%Y-%m")) if hour or f"{c[0]}-{m}" not in gone},
        monkeypatch.setattr(s, "ls", lambda path, tag: [f"{path}{c}/" for c in bill] if tag == "Prefix" else [k for k in shop if k.startswith(path)]),
        monkeypatch.setattr(s, "pack", lambda root, key: shop[key]),
        monkeypatch.setattr(s.time, "sleep", naps.append),
        monkeypatch.setattr(s.urllib.request, "urlopen", lambda url, timeout: (
            q := dict(x.split("=") for x in url.split("?")[1].split("&")), span := [int(q["startTime"]), int(q["endTime"])], asked.append(span),
            last is None and (_ for _ in ()).throw(s.urllib.error.HTTPError(url, 403, f"问了 {len(asked)} 次", None, None)),
            x := bill[q["symbol"]], x := x[x[0].between(*span)], x := x[:max(len(x) - last, 0)],
            s.io.BytesIO(s.json.dumps([dict(fundingTime=int(t), fundingRate=f"{r:.8f}") for t, r in [*zip(x[0], x[2])] * 2]).encode()))[-1]),  # 同一批给两遍
        oops := s.cf.ThreadPoolExecutor(1).submit(s.build, tmp_path).exception(),
        str(oops).split("：")[-1] if oops and not list(tmp_path.iterdir()) else (
            np.allclose(np.load(tmp_path / "panel.npz")["f"], pd.DataFrame({c: x[2] for c, x in real.items()}, hours), 0, 1e-12, equal_nan=True),
            all(ms(hours[0]) <= a < b < ms(pd.Timestamp("2022-09-01")) or ms(pd.Timestamp("2024-04-01")) <= a < b < ms(clock[-1]) for a, b in asked), sum(naps) == len(asked), len(asked)),
    ))[-1] == want


def test_cost_step(tmp_path, monkeypatch):
    from ops.research import screen as s
    monkeypatch.setattr(s, "__file__", str(tmp_path / "screen.py"))
    monkeypatch.setattr(s, "stamp", lambda root: "same")
    monkeypatch.setattr(s, "ruler", lambda root: "abc")
    (tmp_path / "signal.txt").write_text("same")
    s.np.savez(tmp_path / "panel.npz", **dict.fromkeys(s.FEED, [1]))
    for n, bp, expected in [(29, 16, 10), (30, 11, 10), (30, 12, 12), (31, 9, 12), (32, 13, 12), (33, 14, 14)]:
        (tmp_path / "登记.json").write_text(s.json.dumps({"真钱": {"假": {"cost_bp": [bp] * n}}}))
        cost, home, _ = s.shelter(tmp_path)
        assert cost == expected / 1e4 and home.name == f"每边{expected}-abc"
    assert len((tmp_path / "换档.csv").read_text().splitlines()) == 2

@__import__("pytest").mark.parametrize("status", [404, 0])
def test_archive(monkeypatch, status):
    import http.client
    import pytest
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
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
        assert len(calls) == 1
    else:
        assert s.get("archive") == b"complete" and len(calls) == 2


def live(s, monkeypatch, tmp_path, keys, pairs, bars, line=None, spec=(0,) * 9):
    """把一道只用这几样料的假题写成策略，接上假行情，按实盘的样子跑。"""
    import runpy
    from freqtrade.enums import RunMode
    line = line or "+".join(f"p.{k}" for k in keys)
    monkeypatch.setitem(s.LINES, s.NAMES[0], f"('假题', 0, lambda p,n: {line})")
    monkeypatch.setattr(s, "FEED", s.FEED[:7] + keys)
    s.write(tmp_path, spec)
    name = s.name(spec)
    bot = runpy.run_path(str(tmp_path / (name + ".py")))[name]({"runmode": RunMode.DRY_RUN, "user_data_dir": str(tmp_path)})
    bot.dp = s.types.SimpleNamespace(current_whitelist=lambda: pairs, get_pair_dataframe=lambda p, *_: bars[p], market=lambda p: {"id": p, "active": True})
    return bot


# 在池的币缺最后一根就停开，只放过问清了确实没有的。每行：料、情形、该不该停。
@__import__("pytest").mark.parametrize("key,case,stop", [
    ("s", "没取到", True),  # 有现货对，一根也没取到
    ("s", "取到过又断", True),
    ("s", "没有现货对", False),
    ("s", "下架问清了", False),
    *((k, "没取到", True) for k in "kbqyziwxda"),
    *((k, "取到过又断", True) for k in "iwxda"),
    *((k, "这根问清了", False) for k in "iwxda"),
    *((k, "上一根问清了", True) for k in "iwxda"),
])
def test_missing_feed(monkeypatch, tmp_path, key, case, stop):
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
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
@__import__("pytest").mark.parametrize("key", ["i", "d"])
@__import__("pytest").mark.parametrize("reply,stop", [("没有", False), ("出错", True), ("接口不在", None)])
def test_asked_and_none(monkeypatch, tmp_path, key, reply, stop):
    monkeypatch.syspath_prepend("ops/research")
    import requests
    import screen as s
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
@__import__("pytest").mark.parametrize("key", ["i", "d"])
def test_feed_starts_where_the_study_does(monkeypatch, tmp_path, key):
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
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


def test_funding_price(monkeypatch, tmp_path):
    from ops.research import screen as s
    # BELUSDT 2024-04-10 16 UTC。成交开盘与标记开盘不同，用原生交收结果核对粗筛。
    from freqtrade.exchange import Exchange
    import pytest
    h = s.pd.date_range("2024-04-01", periods=720, freq="h")
    j = h.get_loc("2024-04-10 16:00")
    monkeypatch.setattr(s, "HOURS", h)
    monkeypatch.setattr(s, "SEG", s.np.array([0]))
    monkeypatch.setattr(s.cf, "ProcessPoolExecutor", s.cf.ThreadPoolExecutor)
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
        s.press(tmp_path)
    prepare()
    with s.np.load(tmp_path / "price.npz") as price:
        assert price["f"][1, j] == pytest.approx(native["_ff_fee_per_unit"].iat[0], abs=1e-14)
    mark[j, 1] = s.np.nan
    with pytest.raises(ValueError, match="标记开盘价"):
        prepare()



def test_recent_gap_blocks_only_dependent_entry(monkeypatch):
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    np = s.np
    z = np.ones((2, 3, 2, 1, 3))
    gap = np.array([[False, True, False], [False, False, False]])
    monkeypatch.setattr(s, "DATA", dict(z=z, rank=np.ones((1, 3)), lack=gap, maker=-1))
    got = []
    def capture(e, score, *args, **kwargs):
        got.append(e.tolist()[0])
        return np.zeros((1, 1, 1)), np.zeros((1, 1, 1, 1)), np.zeros((1, 1, 1, 1))
    monkeypatch.setattr(s, "fight", capture)
    for source, gate in [(0, 0), (2, 1), (2, 0)]:
        s.play((source, 0, 0, gate, 0, 0, 0, 0, 0), np.zeros(1, int))
    assert got == [[1, 0, 1], [1, 0, 1], [1, 1, 1]]


def test_new_material_only(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend("ops/research")
    import 跑满 as full
    import pytest
    s = full.s
    monkeypatch.setattr(s, "shelter", lambda root: (0, root, ""))
    s.np.savez(tmp_path / "panel.npz", **dict.fromkeys(s.FEED[7:], [1.]))
    queued = []
    def take(_, jobs):
        queued.extend(s.NAMES[i] for i, _, _ in jobs)
        raise StopIteration
    monkeypatch.setattr(full.cf, "ProcessPoolExecutor", full.cf.ThreadPoolExecutor)
    monkeypatch.setattr(full.cf.ThreadPoolExecutor, "map", staticmethod(take))
    with pytest.raises(StopIteration):
        full.fill(tmp_path, "吃单")
    assert not queued  # 现有八类都停了或考过，换了尺子也不重考
    with pytest.raises(StopIteration):
        full.fill(tmp_path, "吃单", "水库")
    assert set(queued) == {"水库"}  # 写了名字照考
    monkeypatch.setattr(full, "DONE", "S")
    with pytest.raises(StopIteration):
        full.fill(tmp_path, "吃单")
    assert "S" not in map(full.kind, queued) and {*"ODBMLNK"} == set(map(full.kind, queued))
    monkeypatch.setattr(full, "DONE", "")
    with pytest.raises(StopIteration):
        full.fill(tmp_path, "吃单")
    assert {"水库", "静电", "薄冰"} <= set(queued)
    assert not set(queued).intersection(s.NAMES[:s.NAMES.index("水库")])
    monkeypatch.setattr(s, "kin", lambda: s.np.eye(len(s.NAMES), dtype=bool))
    examples = s.plan(s.fresh(), 100)
    assert all({s.NAMES[q[0] // 2], s.NAMES[(q[3]-1) // 2]} & set(queued) for q, *_ in examples)


def test_unmeasured_mode_is_not_a_loss(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend("ops/research")
    import 跑满 as full
    s, np, pd = full.s, full.np, full.pd
    monkeypatch.setattr(s, "shelter", lambda _: (0, tmp_path, ""))
    folder = tmp_path / "跑满"
    folder.mkdir()
    full.judge(tmp_path)  # 换了尺子还一个没考，也写得出空表
    assert pd.read_csv(tmp_path / "成绩表.csv").empty
    for i, modes in enumerate(((-1, -99), (-99, -1), (-99, -99), (-1,))):
        for mode, grade in zip(s.MODES, modes):
            best = np.full((2, 5), -99.)
            if grade != -99:
                best[0] = [grade, 120, 90, .01, -.01]
            np.savez(folder / f"{mode}-{s.NAMES[i]}.npz", best=best, spec=np.zeros((2, 9), int),
                     past=np.full((len(s.CUTS), 2), -99.), who=np.zeros((len(s.CUTS), 2, 9), int),
                     path=np.zeros((len(s.CUTS), 2, len(s.YEAR))))
    full.judge(tmp_path)
    t = pd.read_csv(tmp_path / "成绩表.csv").set_index("信号")
    assert len(t) == 4 and list(t.loc[s.NAMES[:4], "判"]) == ["考过", "考过", "测不出", "考过"]
    assert t.loc[s.NAMES[0], ["挂单笔数", "挂单每笔净利bp", "挂单规格"]].isna().all()
    assert t.loc[s.NAMES[0], "吃单笔数"] == 120
    assert pd.read_csv(tmp_path / "出题看.csv")["前段规格"].isna().all()


def test_small_pool_has_no_odds(tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend("ops/research")
    import 跑满 as full
    s, np = full.s, full.np
    monkeypatch.setattr(s, "shelter", lambda _: (0, tmp_path, ""))
    monkeypatch.setattr(full, "__file__", tmp_path / "跑满.py")
    (tmp_path / "登记.json").write_text("{}")
    (tmp_path / "跑满").mkdir()
    path = np.random.default_rng(24).normal(0, .01, (2, len(s.YEAR)))
    np.savez(tmp_path / "跑满/吃单-水库.npz", past=s.past(path, path != 0), path=np.broadcast_to(path, (len(s.CUTS), *path.shape)),
             who=np.zeros((len(s.CUTS), 2, 9), int))
    full.pick(tmp_path)
    assert "过检机会 0%" in capsys.readouterr().out


@__import__("pytest").mark.parametrize("kind", [*"OBM"])
@__import__("pytest").mark.parametrize("count,edge,book,want", [
    (16, .03, {}, "先不送"),  # 满 16 个，后一半为正，机会不到五成，接着加信号
    (16, (.045, .12), {}, "先不送"),  # 挑到的只有一般好，全池再好也不帮它凑机会
    (31, (.045, 0), {}, "先不送"),
    (32, (.045, 0), {}, "停这类"),  # 加到 32 个还不到五成，停
    (32, (.1, 0), {}, "能送"),  # 一类里只有一个真的，别的后一半都平，照样送得出去
    (16, .08, {}, "能送"),
    (16, -.1, {}, "停这类"),
    (16, (-.01, .12), {}, "停这类"),  # 全池后一半都好，偏偏挑到的那个后一半亏
    (15, .1, {}, "先不送"),
    (16, .1, {"独验登记": {"O-01": {"登记Issue": 1, "误判份额": .0125}}}, "考过"),  # 误判份额不在第一格也算
])
def test_new_material_gets_its_one_exam(tmp_path, monkeypatch, capsys, count, edge, book, want, kind):
    monkeypatch.syspath_prepend("ops/research")
    import json
    import 跑满 as full
    s, np = full.s, full.np
    keys = "" if kind == "O" else s.KIND[kind]
    monkeypatch.setattr(s, "shelter", lambda _: (0, tmp_path, ""))
    monkeypatch.setattr(full, "__file__", tmp_path / "跑满.py")
    proved = []
    monkeypatch.setattr(full, "prove", lambda *x: proved.extend(x[-1]))
    (tmp_path / "登记.json").write_text(json.dumps(book, ensure_ascii=False, indent=2).replace("O-01", f"{kind}-01"))
    (tmp_path / "跑满").mkdir()
    if count > 16: keys = s.KIND[kind]  # 每类现有的真信号只有十六个
    for i, name in enumerate(s.NAMES[:count] if keys else ()):  # 新类别：假题轮着读这一类的每个字母，都掺着更早的料，算最新那类
        monkeypatch.setitem(s.LINES, name, f"('假题', 0, lambda p,n: p.{'k' if kind == 'O' else 'd'} * p.{keys[i % len(keys)]})")
    names = [n for n in s.NAMES if set(s.re.findall(r"\bp\.([a-z])\b", " ".join(s.code([n])))) & set("iwx") and not set(s.re.findall(r"\bp\.([a-z])\b", " ".join(s.code([n])))) & set("sqyzda")] if not keys else s.NAMES[:count]
    noise = np.random.default_rng(3).normal(0, 1, (count, len(s.YEAR)))
    for i, name in enumerate(names[:count]):
        if isinstance(edge, tuple):  # 几乎同涨同跌，只留得下前面最好的第一个。两个数是它和其余的后一半均值，乘 22 就是 t
            day = noise[0] + .14 * noise[i]
            day[:-489] += (.26 if i == 0 else .02) - day[:-489].mean()
            day[-489:] += edge[i > 0] - day[-489:].mean()
        else:
            day = noise[i] + edge
        path = np.stack([day, day]) * .01
        if edge == -.1:
            path[:, :700] += .003
        np.savez(tmp_path / f"跑满/吃单-{name}.npz", past=s.past(path, path != 0), path=np.broadcast_to(path, (len(s.CUTS), *path.shape)),
                 who=np.full((len(s.CUTS), 2, 9), 2 * i))
    full.pick(tmp_path)
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert line.startswith(want) and f"跑满{kind} " in line, line
    if edge == (-.01, .12): assert "后一半 -" in line, line
    elif edge not in (-.1, .1): assert (float(s.re.search(r"过检机会 (\d+)%", line)[1]) >= 50) == (want == "能送") and "后一半 -" not in line, line
    assert ["_".join(map(str, x)) for x in proved] == (line.split("现在挑到的 ")[1].split() if want == "能送" else [])  # 能送的才补对照


def test_kinds_live_in_one_place(tmp_path, monkeypatch, capsys):
    """加一类只改 KIND 一处：跑满.py 分池、判停、认考过，备份认登记，看板数类数，全跟着变。哪处自己写死了类别就红。"""
    monkeypatch.syspath_prepend("ops/research")
    import json
    import ops.backup, ops.board
    import 跑满 as full
    s, np, home = full.s, full.np, tmp_path / "research"
    text = s.SOURCE.replace("\nKIND = {\n", '\nKIND = {\n    "H": "L",  # 假的一类\n')
    for folder in (home, tmp_path / "跑满"):
        folder.mkdir()
    (home / "screen.py").write_text(text)
    monkeypatch.setattr(ops.board, "__file__", str(tmp_path / "board.py"))
    monkeypatch.setattr(s, "KIND", {"H": "L", **s.KIND})
    assert ops.board.kinds() == "".join(s.KIND)
    monkeypatch.setattr(s, "shelter", lambda _: (0, tmp_path, ""))
    monkeypatch.setattr(full, "__file__", tmp_path / "跑满.py")
    book = tmp_path / "登记.json"
    book.write_text('{"独验登记": {}}')
    path = -np.abs(np.random.default_rng(3).normal(0, .01, (2, len(s.YEAR))))
    for i, name in enumerate(s.NAMES[:16]):
        monkeypatch.setitem(s.LINES, name, "('假题', 0, lambda p,n: p.L)")
        np.savez(tmp_path / f"跑满/吃单-{name}.npz", past=s.past(path, path != 0), path=np.broadcast_to(path, (len(s.CUTS), *path.shape)), who=np.full((len(s.CUTS), 2, 9), 2 * i))
    assert set(s.NAMES[:16]) <= set(s.new_material())
    full.pick(tmp_path)
    assert capsys.readouterr().out.startswith("停这类 吃单 跑满H ")
    picks = tmp_path / "挑.txt"
    picks.write_text("2026-12-25\n能送 吃单 跑满H 1_2_3_4_5_6_7_8_9\n")
    assert ops.backup.unsent(picks, book) == ["跑满H 能送，独验还没登记"]
    book.write_text(json.dumps({"独验登记": {"H-01": {"误判份额": .0125}}}, ensure_ascii=False))
    full.pick(tmp_path)
    assert capsys.readouterr().out.startswith("考过 吃单 跑满H ") and ops.backup.unsent(picks, book) == []
    assert "考了 1 类，过了 0 类" in ops.board.today(tmp_path, {"真钱": {}, "独验": {"H-01": ["2026-12-20", "假", False]}}, tmp_path)


def test_letters_are_wired(monkeypatch):
    """每类的字都进了 basis，不清洗的料会拿零和断档当真数。FEED 里的都归了类，写成文件在不分大小写的磁盘上也不重名。每类新料有自己的名字和取数函数，不落到「料」。"""
    monkeypatch.syspath_prepend("ops/research")
    import unicodedata
    import screen as s
    new = "".join(s.KIND.values())
    assert set(s.re.search(r'set\("(\w+)"\)', s.PARTS["basis"])[1]) == set(new)
    assert set(s.FEED[7:]) <= set("kb" + new) and len({k.lower() for k in "kb" + new}) == len("kb" + new)
    assert new.isidentifier() and unicodedata.normalize("NFKC", new) == new  # Python 会把属性名归一，归一以后变了样就读不到表
    assert sorted("".join(s.FILES.values())) == sorted("kb" + new) and s.FILES["料"] == "kb"
    work = s.re.search(r"for file, work in dict\((.*)\)\.items\(\)", s.STRATEGY)[1]
    assert set(s.re.findall(r"(\w+)=", work)) == set(s.FILES) - {"现货", "标记"}  # 这两样另有取法
    rows = s.re.findall(r'^    "([^"]+)": \("', s.ZONE, s.re.M)
    assert len(rows) == len(set(rows)) == len(s.SIG)  # 两类料的信号重名，后一个会盖掉前一个，少考一个也不报错
    for kind, name in (("M", "国债曲线变陡"), ("B", "远期曲线变陡"), ("L", "随堵而涨"), ("N", "同龄成堆"), ("K", "隔周潮")):
        mine = [x for x in rows if s.re.search(rf"\bp\.[{s.KIND[kind]}]\b", " ".join(s.code([x])))]  # 有的字写在辅助函数里
        assert len(mine) == 16 and name in mine and set(mine) <= set(s.new_material())


def test_new_material_reads_the_same_letters(monkeypatch):
    """只用新字的信号，不写名字也要考到、配到。每个新字各试一次。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    for k in "".join(s.KIND[x] for x in "BMLNK"):
        monkeypatch.setitem(s.LINES, "动量", f"('假题', 0, lambda p,n: p.{k})")
        assert "动量" in s.new_material(), k
    monkeypatch.setitem(s.LINES, "动量", "('假题', 0, lambda p,n: p.k)")
    assert "动量" not in s.new_material()


def dapi(s, lose="", hole=()):
    """假的币本位接口，照网址和参数答，数随时刻变。lose 是问不到的那个合约，hole 是缺的那些根（毫秒）。"""
    import requests
    asked = []
    def get(url, timeout=0, params=None):
        asked.append((url, params))
        got, who = requests.Response(), params.get("symbol") or params["pair"]
        got.status_code = 503 if lose and who.startswith(lose) else 200
        step = 8 if "fundingRate" in url else 1
        clock = [t for t in range(params["startTime"], params["endTime"] + 1, 3600000) if t // 3600000 % step == 0 and t not in hole][:params["limit"]]
        base = {"CURRENT_QUARTER": 101, "NEXT_QUARTER": 103}.get(params.get("contractType"), 100)
        got._content = s.json.dumps([dict(fundingTime=t + 7, fundingRate=str(t // 3600000 % 5 / 1e4)) for t in clock] if step == 8 else [[t, "0", "0", "0", str(base + t // 3600000 % 7 / 10), str(50 + t // 3600000 % 11)] for t in clock]).encode()
        return got
    return get, asked


@__import__("pytest").mark.parametrize("key", [*"占价费远次"])
def test_never_listed_is_not_missing(monkeypatch, tmp_path, key):
    """币本位真走 bot_loop_start。池里有一个币在那家从没上过，别的币照开，和研究端那个函数算的一个不差；上过、问不到或缺了这一根，谁都不开，平仓照常。"""
    monkeypatch.syspath_prepend("ops/research")
    import requests
    import screen as s
    pd, pairs = s.pd, ["BTC/USDT:USDT", "ETH/USDT:USDT", "PEPE/USDT:USDT"]
    monkeypatch.setattr(s.time, "sleep", lambda _: None)
    dates = pd.date_range("2024-06-20", periods=s.WARM, freq="h", tz="UTC")  # 里面有一次交割
    bars = pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=2.))
    kinds = {"mark": bars.assign(close=99.), "funding_rate": bars.assign(open=.0002)[dates.hour % 8 == 0]}
    bot = live(s, monkeypatch, tmp_path, key, pairs, {})
    bot.dp.get_pair_dataframe = lambda p, t="1h", kind="": kinds.get(kind, bars)
    assert (pairs[0], "1h", "mark") in bot.informative_pairs() or key != "价"
    good, asked = dapi(s)
    monkeypatch.setattr(requests, "get", good)
    def go():
        bot.asked, bot.pause, bot.book = 0, 0, {}
        bot.bot_loop_start(None)
        bot.board(0)
        return bool(bot.lack)
    assert not go()  # PEPE 没上过，不挡
    last = int(dates[-1].timestamp() * 1000)
    assert bot.extra["币本位"][pairs[2]] == {} and bot.sure == {("币本位", pairs[2]): last}
    assert max(x["endTime"] for _, x in asked) < last and len({x.get("symbol", x.get("pair"))[:3] for _, x in asked}) == 2  # 只问收定了的，只问这两个币
    clock = dates.tz_localize(None)
    want = s.coin_pages("ETH", clock[0], clock[-1])
    study = s.coin_table("ETH", {name: good(url, params=x).text for name, url, x, _ in want}, pd.DataFrame(dict(v=2., c=1., q=99., f=pd.Series(.0002, clock).where(clock.hour % 8 == 0)), clock))[key]
    ours = pd.Series([bot.extra["币本位"][pairs[1]].get(int(t.timestamp() * 1000), {}).get(key) for t in dates], clock, float)
    assert study.nunique() > 3 and study[24:].notna().all() and ours[24:].equals(study[24:])
    asked.clear()
    assert not go() and len(asked) == 10  # 过去的页留着，每个币只重问五页
    monkeypatch.setattr(requests, "get", dapi(s, hole=range(last - 20 * 3600000, last, 3600000))[0])
    assert go() and bot.pause == 0  # 问到了，这一根没有
    bot.extra = {}
    monkeypatch.setattr(requests, "get", dapi(s, "ETH")[0])
    assert go() and bot.pause > s.time.time() + 30 and bot.asked == 0  # 歇一分钟再问
    assert not bot.extra["币本位"][pairs[1]] and ("币本位", pairs[1]) not in bot.sure
    table = pd.DataFrame(dict(date=dates[-9:], way=1, score=1., vol=.01))
    assert not bot.populate_entry_trend(table.copy(), {})["enter_long"].any()
    table.loc[8, "date"], table.loc[:7, "date"] = table.date.iloc[8].normalize(), dates[-60]
    bot.dp.get_analyzed_dataframe = lambda *_: (table, None)
    note, now = {}, dates[-1] + pd.Timedelta("1h")
    trade = s.types.SimpleNamespace(is_short=False, open_rate=1., date_entry_fill_utc=now - pd.Timedelta("8h"), get_custom_data=lambda k, d=None: note.get(k, d), set_custom_data=note.__setitem__)
    assert bot.custom_exit(pairs[0], trade, now, 1., 0.) == "定时"


def test_coin_clock(monkeypatch):
    """币本位怎么对齐，逐条对：推后一小时、折成美元、换季那根不算、断三小时以内沿用、U 本位停机那根不算、不出问的那一段。"""
    monkeypatch.syspath_prepend("ops/research")
    import pytest
    import screen as s
    np, pd = s.np, s.pd
    hours = pd.date_range("2024-06-26", periods=120, freq="h")  # 28 日 8 点交割
    ms = lambda t: int(pd.Timestamp(t).timestamp() * 1000)
    def made(coin="BTC", drop=(), um=None):
        bar = lambda price: s.json.dumps([[ms(t), "0", "0", "0", str(price), "30"] for t in hours if t not in drop])
        texts = {f"{coin}-{kind}-1.json": bar(x) for kind, x in dict(永续=100, 标记=100.5, 当季=101, 次季=104).items()}
        texts[f"{coin}-资金费-1.json"] = s.json.dumps([dict(fundingTime=ms(t) + 12, fundingRate="0.0003") for t in hours[::8]])
        base = pd.DataFrame(dict(v=20., c=50., q=100., f=.0001), hours)
        return s.coin_table(coin, texts, base if um is None else um(base))
    x = made()
    assert x.iloc[0].isna().all() and x.价.iloc[1] == pytest.approx(1.005) and x.费.iloc[1:].round(9).eq(1.0002).all()
    assert x.占.iloc[-1] == pytest.approx(3) and made("ETH").占.iloc[-1] == pytest.approx(.3)
    far = lambda t1: np.exp(np.log(1.01) + np.log(104 / 101) * (90 - t1) / 91)  # 当季 6 月 28 日，次季 9 月 27 日，差 91 天
    assert x.远["2024-06-27 09:00"] == pytest.approx(far(23 / 24)) and x.次["2024-06-27 09:00"] == pytest.approx((104 / 101) ** (90 / 91))
    assert x.远["2024-06-28 08:00"] == x.远["2024-06-28 07:00"]  # 7 点那根不算，沿用上一根
    assert x.远["2024-06-28 09:00"] == pytest.approx(far(91 - 1 / 24))
    late = made(drop=hours[60:65]).价  # 缺五根，沿用三根
    assert late.iloc[60:64].notna().all() and late.iloc[64:66].isna().all() and late.iloc[66:].notna().all()
    halt = made(um=lambda t: t.assign(v=t.v.where(t.index != hours[70], .01))).占
    assert halt.iloc[71] == pytest.approx(3)
    pages = s.coin_pages("BTC", pd.Timestamp("2024-04-01"), pd.Timestamp("2024-08-12"))
    spans = sorted({(x["startTime"], x["endTime"]) for _, _, x, _ in pages})
    assert spans[0][0] == ms("2024-04-01") and spans[-1][1] == ms("2024-08-12") - 1 and all(a[1] + 1 == b[0] for a, b in zip(spans, spans[1:]))
    assert len(pages) == 5 * len(spans) == len({x[0] for x in pages}) and max(b - a for a, b in spans) < 1000 * 3600000


def offices(s, lose="", late=60):
    """假的 CFTC 数据站和财政部，照网址和参数答。CFTC 周二的报告周五美东 15:30 过 late 秒公布，收益率每个工作日一条，数随日子变。lose 是问不到的那家。"""
    import requests
    pd, asked = s.pd, []
    def get(url, timeout=0, params=None):
        asked.append((url, params))
        got = requests.Response()
        got.status_code = 503 if lose and lose in url else 200
        if "cftc" in url:
            a, b = s.re.findall(r"'(\d{4}-\d\d-\d\d)'", params["$where"])
            rows = [{":created_at": f"{(d + pd.Timedelta(f'3D 15h30min {late}s')).tz_localize('America/New_York').tz_convert('UTC'):%Y-%m-%dT%H:%M:%S.000Z}", "report_date_as_yyyy_mm_dd": f"{d:%Y-%m-%d}T00:00:00.000", "cftc_contract_market_code": code, "open_interest_all": "1000",
                     "asset_mgr_positions_long": str(d.day), "asset_mgr_positions_short": "20", "lev_money_positions_long": "5", "lev_money_positions_short": str(90 + d.day), "nonrept_positions_long_all": "7", "nonrept_positions_short_all": "9",
                     "conc_net_le_4_tdr_short_all": "41.5", "conc_net_le_4_tdr_long_all": "30", "traders_lev_money_short_all": "10"} for d in pd.date_range(a, b, freq="W-TUE", inclusive="left") for code in ("133741", "146021")]
            got._content = s.json.dumps(rows).encode()
        else:
            m = pd.Period(params["field_tdr_date_value_month"][:4] + "-" + params["field_tdr_date_value_month"][4:], "M")
            tags = ("TC_10YEAR",) if "real" in params["data"] else ("BC_1MONTH", "BC_3MONTH", "BC_2YEAR", "BC_10YEAR")
            got._content = ("<feed>" + "".join(f'<entry><d:NEW_DATE m:type="x">{d:%Y-%m-%d}T00:00:00</d:NEW_DATE>' + "".join(f'<d:{k} m:type="x">{d.day / 100 - 1:.2f}</d:{k}>' for k in tags) + "</entry>" for d in pd.bdate_range(m.start_time, m.end_time)) + "</feed>").encode()
        return got
    return get, asked


@__import__("pytest").mark.parametrize("key", [*"资冲散空多均以月季二十实"])
def test_shared_number_missing_stops_everyone(monkeypatch, tmp_path, key):
    """官方宏观真走 bot_loop_start：取到就开，每个币填同一个数，和研究端那个函数算的一个不差；那家问不到，谁都不开，平仓照常。"""
    monkeypatch.syspath_prepend("ops/research")
    import requests
    import screen as s
    pairs = [f"{x}/USDT:USDT" for x in ("BTC", "ETH", "PEPE")]
    monkeypatch.setattr(s.time, "sleep", lambda _: None)
    dates = s.pd.date_range("2024-05-01", periods=241, freq="h", tz="UTC")
    bot = live(s, monkeypatch, tmp_path, key, pairs, dict.fromkeys(pairs, s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))))
    good, asked = offices(s)
    monkeypatch.setattr(requests, "get", good)
    bot.bot_loop_start(None)
    bot.board(0)
    assert not bot.lack and len({id(x) for x in bot.extra["宏观"].values()}) == 1
    pages = [good(url, params=params).text for _, url, params, _ in s.macro_pages([(s.pd.Timestamp("2024-04-01"), s.pd.Timestamp("2024-05-12"))])]
    study = s.macro_table(pages, dates.tz_localize(None))[key]
    assert study.notna().all() and study.nunique() > (key not in "散空多")
    assert [bot.extra["宏观"][pairs[2]][int(t.timestamp() * 1000)][key] for t in dates] == study.tolist()
    asked.clear()
    bad, _ = offices(s, "treasury" if key in "月季二十实" else "cftc")
    monkeypatch.setattr(requests, "get", bad)
    more = s.pd.concat([bot.dp.get_pair_dataframe(pairs[0]), s.pd.DataFrame(dict(date=[dates[-1] + dates.freq], open=1., high=1., low=1., close=1., volume=1.))], ignore_index=True)
    bot.dp.get_pair_dataframe = lambda *_: more
    bot.book = {}
    bot.bot_loop_start(None)
    bot.board(0)
    assert bot.lack and bot.pause > s.time.time() + 30 and bot.asked == 0  # 歇一分钟再问
    table = s.pd.DataFrame(dict(date=dates[-9:], way=1, score=1., vol=.01))[:-1]
    assert not bot.populate_entry_trend(table.copy(), {})["enter_long"].any()
    bot.dp.get_analyzed_dataframe = lambda *_: (table, None)
    note, now = {}, table.date.iloc[-1] + s.pd.Timedelta("1h")
    trade = s.types.SimpleNamespace(is_short=False, open_rate=1., date_entry_fill_utc=now - s.pd.Timedelta("8h"), get_custom_data=lambda k, d=None: note.get(k, d), set_custom_data=note.__setitem__)
    table.loc[table.index[-1], "date"] = table.date.iloc[-1].normalize()
    table.loc[table.index[:-1], "date"] = table.date.iloc[0] - s.pd.Timedelta("2D")
    assert bot.custom_exit(pairs[0], trade, now, 1., 0.) == "定时"


def test_macro_pages_are_kept(monkeypatch, tmp_path):
    """过去的月份问到一回就留着，断在半路也留；下一根只重问还会变的几页。"""
    monkeypatch.syspath_prepend("ops/research")
    import requests
    import screen as s
    monkeypatch.setattr(s.time, "sleep", lambda _: None)
    dates = s.pd.date_range("2024-05-01", periods=241, freq="h", tz="UTC")
    bot = live(s, monkeypatch, tmp_path, "实", ["A"], {"A": s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))})
    get, asked = offices(s)
    def cut(url, timeout, params):
        got = get(url, timeout, params)
        if params.get("field_tdr_date_value_month") == "202403":
            got._content = b"<feed><entry>"  # 回了 200，读到一半断了
        return got
    monkeypatch.setattr(requests, "get", cut)
    bot.bot_loop_start(None)
    assert not bot.extra["宏观"]["A"] and bot.pages["宏观"] and all("</feed>" in x for x in bot.pages["宏观"].values())
    held, bot.pause = set(bot.pages["宏观"]), 0
    asked.clear()
    monkeypatch.setattr(requests, "get", get)
    bot.bot_loop_start(None)
    assert len(bot.extra["宏观"]["A"]) == 241 + s.WARM - 241 + 1 and held < set(bot.pages["宏观"])
    bot.asked, count = 0, len(asked)
    bot.bot_loop_start(None)
    assert len(asked) - count == 3  # CFTC 一页，本月名义、实际各一页


def test_macro_clock(monkeypatch):
    """什么时候能用、多久算断料，逐条对。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    pd = s.pd
    def cot(day, made, net):
        return {":created_at": made, "report_date_as_yyyy_mm_dd": day, "cftc_contract_market_code": "133741", "open_interest_all": "100", "asset_mgr_positions_long": str(net), "asset_mgr_positions_short": "0"}
    def start(rows, a, b, key="资"):
        x = s.macro_table([s.json.dumps(rows)] if isinstance(rows, list) else [rows], pd.date_range(a, b, freq="h"))[key]
        return [(f"{t:%m-%d %H}", None if v != v else round(v, 4)) for t, v, old in zip(x.index, x, x.shift()) if not (v == old or v != v and old != old)]
    # 夏令时周五 19:30 公布，21 点那根起；报告日离现在超过十四天就空，没到十四天、但十二天没有新的也空
    assert start([cot("2024-08-13", "2024-08-16T19:30:45Z", -30)], "2024-08-14", "2024-09-05") == [("08-16 21", .7), ("08-28 00", None)]
    assert start([cot("2024-08-15", "2024-08-16T19:30:45Z", -30)], "2024-08-14", "2024-09-05") == [("08-16 21", .7), ("08-28 22", None)]
    # 冬令时晚一小时；停摆后补发的旧报告超过十四天，不当新的，也不顶掉后面日期更新的
    late = [cot("2024-01-02", "2024-01-05T20:30:20Z", 10), cot("2024-01-23", "2024-02-09T20:30:20Z", 50), cot("2024-02-06", "2024-02-09T20:30:20Z", 20), cot("2024-01-30", "2024-02-12T20:30:20Z", 40)]
    assert start(late, "2024-01-05", "2024-02-14") == [("01-05 22", 1.1), ("01-17 00", None), ("02-09 22", 1.2)]
    # 一次性搬进来的旧报告按第三个联邦工作日推；圣诞前夜放假那年顺到 28 日
    move = "2022-09-13T15:00:00Z"
    assert start([cot("2020-12-21", move, 10)], "2020-12-22", "2020-12-30") == [("12-28 22", 1.1)]
    assert start([cot("2021-06-15", move, 10)], "2021-06-16", "2021-06-23") == [("06-21 21", 1.1)]
    page = "<feed>" + "".join(f'<entry><d:NEW_DATE m:type="x">{d}T00:00:00</d:NEW_DATE><d:TC_10YEAR m:type="x">{v}</d:TC_10YEAR></entry>' for d, v in (("2024-07-01", -1.5), ("2024-07-02", 0.0))) + "</feed>"
    assert start(page, "2024-07-01", "2024-07-12", "实") == [("07-02 04", 8.5), ("07-03 04", 10.), ("07-09 05", None)]
    assert s.macro_table([], pd.date_range("2024-07-01", periods=3, freq="h")).isna().all(axis=None) and list(s.macro_table([], pd.date_range("2024-07-01", periods=3, freq="h"))) == list(s.KIND["M"])


def test_only_the_new_tables_are_added(tmp_path, monkeypatch):
    """面板缺官方宏观、币本位、链上拥堵、上市时间、公布日历就只补缺的那类，不重拼行情；别的表一个数不动。缺别的照旧重拼。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    np, built = s.np, []
    monkeypatch.setattr(s, "build", built.append)
    monkeypatch.setattr(s, "stamp", lambda root: "same")
    monkeypatch.setattr(s, "ruler", lambda root: "abc")
    monkeypatch.setattr(s, "official", lambda root, width: {k: np.full((3, width), 7.) for k in s.KIND["M"]})
    monkeypatch.setattr(s, "inverse", lambda root, grid: {k: np.full(grid["c"].shape, 8.) for k in s.KIND["B"]})
    monkeypatch.setattr(s, "chain", lambda root, width: {k: np.full((3, width), 9.) for k in s.KIND["L"]})
    monkeypatch.setattr(s, "listing", lambda root, coins: {k: np.full((3, len(coins)), 10.) for k in s.KIND["N"]})
    monkeypatch.setattr(s, "agenda", lambda root, width: {k: np.full((3, width), 11.) for k in s.KIND["K"]})
    (tmp_path / "signal.txt").write_text("same")
    full = {k: np.full((3, 2), float(i)) for i, k in enumerate((*s.FEED, "rank", "mark_open"))}
    for kinds in {"M": 7}, {"B": 8}, {"L": 9}, {"N": 10}, {"K": 11}, {"M": 7, "B": 8, "L": 9, "N": 10, "K": 11}:
        gone = "".join(s.KIND[k] for k in kinds)
        np.savez(tmp_path / "panel.npz", coins=["A", "B"], **{k: v for k, v in full.items() if k not in gone})
        s.shelter(tmp_path)
        with np.load(tmp_path / "panel.npz") as new:
            assert set(new.files) == {*full, "coins"} and all(np.array_equal(new[k], v) for k, v in full.items() if k not in gone)
            assert all((new[k] == x).all() and new[k].shape == (3, 2) for kind, x in kinds.items() for k in s.KIND[kind])
    assert not built
    np.savez(tmp_path / "panel.npz", coins=["A", "B"], **{k: v for k, v in full.items() if k != "i"})
    s.shelter(tmp_path)
    assert built == [tmp_path]
    np.savez(tmp_path / "panel.npz", coins=["A", "B"], **full)  # 表都齐了就不碰面板
    monkeypatch.setattr(s, "store", lambda *_: built.append("动了"))
    s.shelter(tmp_path)
    assert built == [tmp_path]


def test_shared_number_in_standard(monkeypatch):
    """全场共用的数：名次人人是 0，「截面」一笔不开；强度人人一样，「时序」和「全场」全池同进同出。净持仓、利率加了常数再存，信号一个数不变；不加，负的那些全没了。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    np, pd = s.np, s.pd
    hours, coins = pd.date_range("2021-01-01", periods=2400, freq="h"), [f"{i:02}" for i in range(12)]
    wave = np.sin(np.arange(2400) / 90) - .5
    rank = pd.DataFrame(np.tile(np.arange(1., 13), (2400, 1)), hours, coins)
    price = pd.DataFrame(np.exp(np.random.default_rng(47).normal(0, .01, rank.shape).cumsum(0)), hours, coins)
    def made(plus, k="实"):
        p = s.basis(dict(dict.fromkeys("ohlcvfp", price), **{k: pd.DataFrame({c: wave + plus for c in coins}, hours)}), rank)
        x = getattr(p, k)
        return x, *s.standard(x - x.rolling(336, min_periods=168).mean(), 0, p.pool)
    raw, z, r = made(10)
    assert raw.notna().all(axis=None) and made(0)[0].isna().any(axis=None)
    far = made(100)
    assert np.allclose(z, far[1], equal_nan=True) and np.allclose(r, far[2], equal_nan=True)
    last = slice(1200, None)
    assert (r[last] == 0).all(axis=None) and (z[last].nunique(axis=1) == 1).all() and z[last].abs().max(axis=None) > 1
    side = lambda enter: s.signal(enter, 1, z[last].values.T, r[last].values.T, 0, 0, 0, 0, rank[last].values.T, 1, 20, 0)[0]
    assert not side(0).any()
    for enter in (1, 5):
        assert (side(enter) == side(enter)[:1]).all() and {-1, 1} <= set(side(enter)[0])


def test_new_letter_keeps_old_results(tmp_path, monkeypatch):
    """basis 里多认一个字母，尺子、信号矩阵和跑满的成绩都还认得；改了别的字，照旧重考。"""
    monkeypatch.syspath_prepend("ops/research")
    import 跑满 as full
    s, np, asked = full.s, full.np, []
    np.savez(tmp_path / "panel.npz", **dict.fromkeys((*s.FEED, "rank", "mark_open"), [1.]))
    (tmp_path / "跑满").mkdir()
    monkeypatch.setattr(s, "shelter", lambda root: (0, root, ""))
    monkeypatch.setattr(s, "load", lambda *_: None)
    monkeypatch.setattr(full.cf, "ProcessPoolExecutor", full.cf.ThreadPoolExecutor)
    monkeypatch.setattr(full, "scan", lambda job: asked.append(job) or (np.zeros((2, 5)), np.zeros((2, 9), int), np.zeros((1, 2)), np.zeros((1, 2, 3)), np.zeros((1, 2, 9), int)))
    def look():
        asked.clear()
        full.fill(tmp_path, "吃单", "水库")
        return s.ruler(tmp_path), s.stamp(tmp_path), len(asked)
    first, source, basis = look(), s.SOURCE, s.PARTS["basis"]
    seen = []
    for old, new in (('set("iwxsqyzda', 'set("iwxsqyzdaL'), ("limit=3", "limit=4")):
        assert source.count(old) >= 1 and old in basis
        monkeypatch.setattr(s, "SOURCE", source.replace(old, new))
        monkeypatch.setitem(s.PARTS, "basis", basis.replace(old, new))
        seen.append(look())
    assert first[2] == 5 and seen[0] == (*first[:2], 0)
    assert seen[1][0] != first[0] and seen[1][1] != first[1] and seen[1][2] == 5


@__import__("pytest").mark.parametrize("k", [*"新资"])
def test_missed_letter_is_examined_again(tmp_path, monkeypatch, k):
    """新字漏在 basis 外面考过，补上以后，读它的信号要重考、矩阵要重算，不读它的不重考。字早就在里面的，指纹和以前一个样，旧成绩都认得。"""
    monkeypatch.syspath_prepend("ops/research")
    import 跑满 as full
    s, np, asked = full.s, full.np, []
    np.savez(tmp_path / "panel.npz", **dict.fromkeys((*s.FEED, "rank", "mark_open"), [1.]))
    (tmp_path / "跑满").mkdir()
    monkeypatch.setattr(s, "shelter", lambda root: (0, root, ""))
    monkeypatch.setattr(s, "load", lambda *_: None)
    monkeypatch.setattr(full.cf, "ProcessPoolExecutor", full.cf.ThreadPoolExecutor)
    monkeypatch.setattr(full, "scan", lambda job: asked.append(s.NAMES[job[0]]) or (np.zeros((2, 5)), np.zeros((2, 9), int), np.zeros((1, 2)), np.zeros((1, 2, 3)), np.zeros((1, 2, 9), int)))
    monkeypatch.setitem(s.LINES, "水库", f"('假题', 0, lambda p,n: p.{k})")
    source, basis = s.SOURCE, s.PARTS["basis"]
    letters = s.re.search(r'set\("(\w+)"\)', basis)[1]
    def look(inside):
        kept = letters if inside else letters.replace(k, "")
        monkeypatch.setattr(s, "SOURCE", source.replace(letters, kept))
        monkeypatch.setitem(s.PARTS, "basis", basis.replace(letters, kept))
        asked.clear()
        full.fill(tmp_path, "吃单", "水库", "挤空")
        return s.ruler(tmp_path), s.stamp(tmp_path), sorted(set(asked))
    full.fill(tmp_path, "吃单", "挤空")
    missed, fixed, again = look(False), look(True), look(True)
    assert missed[2] == fixed[2] == ["水库"] and again == (*fixed[:2], [])
    assert missed[0] == fixed[0] and missed[1] != fixed[1]
    for text in ("".join(s.code(["水库"])), source.split("# 信号区开始")[1].split("# 信号区结束")[0]):
        assert s.plain(text) == text.replace(letters, "iwxsqyzda")


def test_chain_table(tmp_path, monkeypatch):
    """链上的存档哪一列放进哪张表，每个币填同一个数；小时错一格、有不大于零的数，都不收。"""
    import pytest
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    columns = ("lef", "lex", "leh", "lbh", "lbf", "lbt", "lbw", "lbs", "lbd")
    (tmp_path / "链上").mkdir()
    def lay(hours=s.HOURS, low=1.):
        table = s.pd.DataFrame({x: s.np.full(len(hours), low + i) for i, x in enumerate(columns)})
        table.iloc[0] = s.np.nan  # 段头没有数，照样收
        table.insert(0, "date", hours)
        table.to_feather(tmp_path / "链上/对齐-L.feather")
        return s.chain(tmp_path, 3)
    got = lay()
    assert "".join(got) == "基贵满块酬笔重新难" == s.KIND["L"]
    for i, x in enumerate(got.values()):
        assert x.shape == (len(s.HOURS), 3) and s.np.isnan(x[0]).all() and (x[1:] == 1 + i).all()
    for bad in dict(hours=s.HOURS + s.pd.Timedelta("1h")), dict(low=0.):
        with pytest.raises(ValueError, match="链上"):
            lay(**bad)


def test_chain_counts_from_anywhere(monkeypatch):
    """累加的数只看两头的差：从哪一刻开始加都一样，段头不够长就用有的，不满三天空着。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    np, pd = s.np, s.pd
    x = pd.Series(np.random.default_rng(54).uniform(1, 9, 2000).cumsum(), pd.date_range("2024-04-01", periods=2000, freq="h"))
    whole = s.pace(x, 168)
    assert np.allclose(whole[168:], (x - x.shift(168))[168:] / 168) and whole[:72].isna().all() and np.isclose(whole.iloc[100], (x.iloc[100] - x.iloc[0]) / 100)
    late = s.pace(x[500:] - x.iloc[499], 168)
    assert np.allclose(late[168:], whole[668:])
    held = x.copy()
    held.iloc[1500] = held.iloc[1499]  # 晚到一小时，下一小时自动补上
    assert np.isclose(s.pace(held, 24).iloc[1501], s.pace(x, 24).iloc[1501])


def test_chain_waits_for_its_feed(monkeypatch, tmp_path):
    """链上的取数函数还没写：真走 bot_loop_start，一次也不往外问，用到它的谁都不开，平仓照常。"""
    monkeypatch.syspath_prepend("ops/research")
    import requests
    import screen as s
    pairs, asked = [f"{x}/USDT:USDT" for x in ("BTC", "ETH", "PEPE")], []
    dates = s.pd.date_range("2024-05-01", periods=241, freq="h", tz="UTC")
    monkeypatch.setattr(requests, "get", lambda *a, **k: asked.append(a))
    for key in s.KIND["L"]:
        with monkeypatch.context() as patch:
            bot = live(s, patch, tmp_path, key, pairs, dict.fromkeys(pairs, s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))))
        bot.bot_loop_start(None)
        bot.board(0)
        assert bot.lack and bot.extra == {"链上": dict.fromkeys(pairs, {})} and not bot.sure and not asked, key
    table = s.pd.DataFrame(dict(date=dates[-9:], way=1, score=1., vol=.01))
    enter = bot.populate_entry_trend(table.copy(), {})
    assert not enter["enter_long"].any() and not enter["enter_short"].any()
    table.loc[8, "date"], table.loc[:7, "date"] = table.date.iloc[8].normalize(), dates[-60]
    bot.dp.get_analyzed_dataframe = lambda *_: (table, None)
    note, now = {}, dates[-1] + s.pd.Timedelta("1h")
    trade = s.types.SimpleNamespace(is_short=False, open_rate=1., date_entry_fill_utc=now - s.pd.Timedelta("8h"), get_custom_data=lambda k, d=None: note.get(k, d), set_custom_data=note.__setitem__)
    assert bot.custom_exit(pairs[0], trade, now, 1., 0.) == "定时"


def test_listing_table(tmp_path, monkeypatch):
    """上市时间按币名对列，不按存档里的先后。还没有现货的那几格，现、对、增 是空的，别的七样照有；小时错一格、有不大于零的数，都不收。"""
    import pytest
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    np, coins = s.np, ["AUSDT", "BUSDT", "CUSDT"]
    (tmp_path / "上市").mkdir()
    def lay(hours=s.HOURS, low=2.):
        table = s.pd.DataFrame({f"{k}:{c}": np.full(len(hours), low + 10 * i + j) for i, k in enumerate(s.KIND["N"]) for j, c in enumerate(coins)}, hours)
        table.loc[hours[:100], "现:BUSDT"] = 1.  # 头一百小时还没有现货
        table[table.columns[::-1]].rename_axis("date").reset_index().to_feather(tmp_path / "上市/对齐-N.feather")
        return s.listing(tmp_path, np.array(coins))
    got = lay()
    assert "".join(got) == "龄现旁添对增撤众币亡" == s.KIND["N"] and sorted(s.FILES["上市"] + s.FILES["现货上市"]) == sorted(got)
    for i, (k, x) in enumerate(got.items()):
        want = np.tile(2. + 10 * i + np.arange(3), (len(s.HOURS), 1))
        want[:100, 1] = np.nan if k in "现对增" else want[:100, 1]
        assert np.array_equal(x, want, equal_nan=True), k
    for bad in dict(hours=s.HOURS + s.pd.Timedelta("1h")), dict(low=0.):
        with pytest.raises(ValueError, match="上市"):
            lay(**bad)


def test_agenda_table(tmp_path, monkeypatch):
    """公布日历的存档哪一列放进哪张表，每个币填同一个数；小时错一格、有不大于零的数，都不收。"""
    import pytest
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    want = dict(议="kfn", 息="kfl", 通="kcn", 胀="kcl", 非="kjn", 农="kjl", 静="kq")
    (tmp_path / "日历").mkdir()
    def lay(hours=s.HOURS, low=1.):
        table = s.pd.DataFrame({x: s.np.full(len(hours), low + i) for i, x in enumerate(sorted(want.values()))})
        table.iloc[0] = s.np.nan  # 段头还没有上一次，照样收
        table.insert(0, "date", hours)
        table.to_feather(tmp_path / "日历/对齐-K.feather")
        return s.agenda(tmp_path, 3)
    got = lay()
    assert "".join(got) == s.KIND["K"] == "".join(want)
    for k, x in got.items():
        assert x.shape == (len(s.HOURS), 3) and s.np.isnan(x[0]).all() and (x[1:] == 1 + sorted(want.values()).index(want[k])).all(), k
    for bad in dict(hours=s.HOURS + s.pd.Timedelta("1h")), dict(low=0.):
        with pytest.raises(ValueError, match="日历"):
            lay(**bad)


def test_no_spot_no_entry(monkeypatch):
    """没有现货的币（股票类合约都是）：上市时间十六个信号一个也不给它，它在不在池里也不改别的币的数。后来补上现货的，从那一刻起才有。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    np, pd, rng = s.np, s.pd, s.np.random.default_rng(58)
    hours, coins = pd.date_range("2024-04-01", periods=1500, freq="h"), [f"{i:02}" for i in range(16)]
    frame = lambda x: pd.DataFrame(np.broadcast_to(x, (1500, 16)).astype(float), hours, coins)
    day = np.arange(1500)[:, None] // 24
    price = frame(np.exp(rng.normal(0, .01, (1500, 16)).cumsum(0)))
    start = rng.integers(1, 900, 16)
    made = dict(龄=frame(day + start), 现=frame(day + start + rng.integers(-200, 400, 16).clip(1 - start) + 1), 旁=frame(rng.integers(1, 5, 16) + day // 20), 添=frame(day + rng.integers(1, 90, 16)),
                对=frame(rng.integers(2, 9, 16) + day // 15), 增=frame(day + rng.integers(1, 90, 16)), 撤=frame(day + rng.integers(1, 90, 16)),
                众=frame(100 + rng.integers(0, 3, (63, 1)).cumsum(0)[day[:, 0]]), 币=frame(200 + rng.integers(0, 3, (63, 1)).cumsum(0)[day[:, 0]]), 亡=frame(50 + rng.integers(0, 2, (63, 1)).cumsum(0)[day[:, 0]]))
    for k in s.FILES["现货上市"]:
        made[k].iloc[:, 3] = np.nan  # 一直没有现货
        made[k].iloc[:1200, 5] = np.nan  # 第 1200 根才补上
    def run(rank):
        p = s.basis(dict(dict.fromkeys("ohlcvfp", price), **made), rank)
        with np.errstate(all="ignore"):
            return {x: s.standard(s.SIG[x][2](p, 168), 0, p.pool) for x in s.NAMES if s.re.search(rf"\bp\.[{s.KIND['N']}]\b", " ".join(s.code([x])))}
    rank = frame(np.arange(1., 17))
    with_it, out = run(rank), rank.copy()
    out.iloc[:, 3] = 21.
    without = run(out)
    assert len(with_it) == 16
    for name, (z, r) in with_it.items():
        assert z.iloc[:, 3].isna().all() and r.iloc[:, 3].isna().all() and z.iloc[:1200, 5].isna().all(), name
        assert z.iloc[-1].drop(["03"]).notna().all() and r.iloc[-1].drop(["03"]).notna().all(), name
        for a, b in zip((z, r), without[name]):
            assert np.allclose(a.drop(columns="03"), b.drop(columns="03"), equal_nan=True), name
        for enter in 0, 1:  # 「全场」不看单个币，由策略文件挡，见下一项
            way = s.signal(enter, 1, z.values.T, r.values.T, 0, 0, 0, 0, rank.values.T, 1, 20, 0)[0]
            assert not way[3].any() and not way[5, :1200].any(), name


@__import__("pytest").mark.parametrize("enter", [1, 5])
def test_no_spot_no_entry_in_the_strategy(monkeypatch, tmp_path, enter):
    """「全场」进场全池一起做，策略文件里也不给没有现货的币开仓，别的币照开。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    np, pd = s.np, s.pd
    dates, pairs = pd.date_range("2024-05-01", periods=24 * 50, freq="h", tz="UTC"), [f"{i:02}" for i in range(12)]
    price = np.exp(np.random.default_rng(59).normal(0, .01, (len(dates), 12)).cumsum(0))
    bars = {q: pd.DataFrame(dict(date=dates, open=price[:, i], high=price[:, i], low=price[:, i], close=price[:, i], volume=1.)) for i, q in enumerate(pairs)}
    bot = live(s, monkeypatch, tmp_path, "现", pairs, bars, "spotted(p, lambda p: p.现)", (0, enter, *[0] * 7))
    clock = [int(t.timestamp() * 1000) for t in dates]
    bot.extra, bot.sure = {"现货上市": {q: {} if q == "03" else {t: {"现": 10. + 10 * i} for t in clock} for i, q in enumerate(pairs)}}, {("现货上市", "03"): clock[-1]}
    way = {q: x.way for q, x in bot.board(0).items()}
    assert not bot.lack and not way["03"].any() and [q for q in pairs if way[q].iloc[-1] == 1] == [q for q in pairs if q != "03" and (enter == 5 or q > "06")]


@__import__("pytest").mark.parametrize("key", [*"龄现旁添对增撤众币亡议息通胀非农静"])
def test_listing_and_agenda_wait_for_their_feed(monkeypatch, tmp_path, key):
    """上市时间、公布日历的取数函数还没写：真走 bot_loop_start，一次也不往外问，用到它的谁都不开。没有现货的币，现、对、增 答「确实没有」，不挡别的；有现货的没取到，照样挡。"""
    monkeypatch.syspath_prepend("ops/research")
    import requests
    import screen as s
    pairs, asked = [f"{x}/USDT:USDT" for x in ("BTC", "1000PEPE", "TSLA")], []
    dates = s.pd.date_range("2024-05-01", periods=241, freq="h", tz="UTC")
    monkeypatch.setattr(requests, "get", lambda *a, **k: asked.append(a))
    bot = live(s, monkeypatch, tmp_path, key, pairs, dict.fromkeys(pairs, s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))))
    bot.dp.market = lambda p: {"id": p, "active": True} if p in (*pairs, "BTC/USDT", "PEPE/TRY") else None  # PEPE 只有里拉的现货对，也算有
    bot.bot_loop_start(None)
    bot.board(0)
    file = next(x for x, keys in s.FILES.items() if key in keys)
    assert bot.lack and not asked and bot.extra == {file: dict.fromkeys(pairs, {})}
    assert {q for _, q in bot.sure} == ({pairs[2]} if key in "现对增" else set())
    table = s.pd.DataFrame(dict(date=dates[-9:], way=1, score=1., vol=.01))
    enter = bot.populate_entry_trend(table, {})
    assert not enter["enter_long"].any() and not enter["enter_short"].any()
    if key in "现对增":  # 只剩没有现货的，就不算没取到，可它自己也没有信号
        bot.dp.current_whitelist, bot.asked, bot.book, bot.extra = (lambda: pairs[2:]), 0, {}, {}
        bot.bot_loop_start(None)
        assert not bot.board(0)[pairs[2]].way.any() and not bot.lack


def test_only_plain_perpetuals_are_ranked(monkeypatch):
    """股票、黄金、原油合约不进币池，别的币的名次往前补。同名的加密币，2025-12-11 以前照排。重算那边列名带斜杠，也认。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    assert len(s.STOCKS) == len(set(s.STOCKS)) == 260 and {"XAU", "TSLA", "MDT"} <= set(s.STOCKS) and not {"BTC", "ETH", "PAXG"} & set(s.STOCKS)
    hours = s.pd.date_range("2025-12-09", periods=96, freq="h")
    for word in "{}USDT", "{}/USDT:USDT":
        turn = s.pd.DataFrame({word.format(x): float(v) for x, v in dict(MDT=9, BTC=5, XAU=7, ETH=3).items()}, hours)
        rank = s.ranks(turn).set_axis(["MDT", "BTC", "XAU", "ETH"], axis=1)
        assert rank.loc["2025-12-10 23:00"].tolist() == [1, 3, 2, 4]
        after = rank.loc[s.SINCE:]
        assert after[["MDT", "XAU"]].isna().all(axis=None) and (after["BTC"] == 1).all() and (after["ETH"] == 2).all()
        assert turn.notna().all(axis=None)  # 不改传进来的表


@__import__("pytest").mark.parametrize("kind,out", [
    (None, {"XAU"}),  # 回测的行情没有合约类型，看名单
    ("PERPETUAL", set()), ("TRADIFI_PERPETUAL", {"XAU", "NEWCO"}),  # 实盘看交易所给的，名单以后新上的也认得
])
def test_strategy_ranks_only_plain_perpetuals(monkeypatch, tmp_path, kind, out):
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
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
