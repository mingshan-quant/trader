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
        np.savez(tmp_path / {"配对": "状态.npz", "跑满": "跑满/吃单-x.npz"}[pool], past=s.past(y), path=np.repeat(y[None], len(s.CUTS), 0), spec=who, who=who),
        (tmp_path / "登记.json").write_text(" ".join(f"{x}_0_0_83_0_0_0_0_0" for x in gone)),
        monkeypatch.setattr(full, "__file__", tmp_path / "跑满.py"),
        monkeypatch.setattr(s, "shelter", lambda root: (0, root, "")),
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


def live(s, monkeypatch, tmp_path, keys, pairs, bars, line=None):
    """把一道只用这几样料的假题写成策略，接上假行情，按实盘的样子跑。"""
    import runpy
    from freqtrade.enums import RunMode
    spec = [0] * 9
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
    for i, modes in enumerate(((-1, -99), (-99, -1), (-1, -1), (-99, -99), (-1,))):
        for mode, grade in zip(s.MODES, modes):
            best = np.full((s.K + 1, 2, 9, 5), -99.)
            best[1:, :, 0, 0] = 0
            if grade != -99:
                best[0, :, 0] = [grade, 120, 90, .01, -.01]
            np.savez(folder / f"{mode}-{s.NAMES[i]}.npz", best=best, spec=np.zeros((*best.shape[:3], 9), int),
                     past=np.full((len(s.CUTS), 2), -99.), who=np.zeros((len(s.CUTS), 2, 9), int),
                     path=np.zeros((len(s.CUTS), 2, len(s.YEAR))))
    full.judge(tmp_path)
    t = pd.read_csv(tmp_path / "成绩表.csv").set_index("信号")
    assert list(t.loc[s.NAMES[:5], "判"]) == ["测不出", "测不出", "不行", "测不出", "没测满"]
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
    np.savez(tmp_path / "跑满/吃单-水库.npz", past=s.past(path), path=np.broadcast_to(path, (len(s.CUTS), *path.shape)),
             who=np.zeros((len(s.CUTS), 2, 9), int))
    full.pick(tmp_path)
    assert "过检机会 0%" in capsys.readouterr().out


@__import__("pytest").mark.parametrize("kind", [*"OBM"])
@__import__("pytest").mark.parametrize("count,edge,book,want", [
    (16, .03, {}, "先不送"),  # 满 16 个，后一半为正，机会不到三成，接着加信号
    (16, .08, {}, "能送"),
    (16, -.1, {}, "停这类"),
    (16, None, {}, "停这类"),  # 全池后一半都好，机会估到九成，偏偏挑到的那个后一半亏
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
    (tmp_path / "登记.json").write_text(json.dumps(book, ensure_ascii=False, indent=2).replace("O-01", f"{kind}-01"))
    (tmp_path / "跑满").mkdir()
    for i, name in enumerate(s.NAMES[:16] if keys else ()):  # 新类别：十六个假题轮着读这一类的每个字母，都掺着盘口，算最新那类
        monkeypatch.setitem(s.LINES, name, f"('假题', 0, lambda p,n: p.d * p.{keys[i % len(keys)]})")
    names = [n for n in s.NAMES if set(s.re.findall(r"\bp\.([a-z])\b", " ".join(s.code([n])))) & set("iwx") and not set(s.re.findall(r"\bp\.([a-z])\b", " ".join(s.code([n])))) & set("sqyzda")] if not keys else s.NAMES[:16]
    noise = np.random.default_rng(3).normal(0, 1, (count, len(s.YEAR)))
    for i, name in enumerate(names[:count]):
        if edge is None:  # 十六个几乎同涨同跌，只留得下前面最好的第一个
            day = noise[0] + .14 * noise[i]
            day[:-489] += (.26 if i == 0 else .02) - day[:-489].mean()
            day[-489:] += (-.01 if i == 0 else .12) - day[-489:].mean()
        else:
            day = noise[i] + edge
        path = np.stack([day, day]) * .01
        if edge and edge < 0:
            path[:, :700] += .003
        np.savez(tmp_path / f"跑满/吃单-{name}.npz", past=s.past(path), path=np.broadcast_to(path, (len(s.CUTS), *path.shape)),
                 who=np.full((len(s.CUTS), 2, 9), 2 * i))
    full.pick(tmp_path)
    line = capsys.readouterr().out.strip().splitlines()[-1]
    assert line.startswith(want) and f"跑满{kind} " in line, line
    if edge is None: assert float(s.re.search(r"过检机会 (\d+)%", line)[1]) >= 30 and "后一半 -" in line, line
    if want in ("能送", "先不送") and count == 16: assert (float(s.re.search(r"过检机会 (\d+)%", line)[1]) >= 30) == (want == "能送") and "后一半 -" not in line, line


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
        np.savez(tmp_path / f"跑满/吃单-{name}.npz", past=s.past(path), path=np.broadcast_to(path, (len(s.CUTS), *path.shape)), who=np.full((len(s.CUTS), 2, 9), 2 * i))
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


def unwritten(s):
    """取数函数还占着位的料，字有没有已经进了 FEED。进了就是能考、能写成策略，上了实盘却永远不开仓。"""
    waiting = set(s.re.findall(r'self\.todo\("(\w+)"', s.STRATEGY))
    assert waiting <= set(s.FILES)
    return {file for file in waiting if set(s.FILES[file]) & set(s.FEED)}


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
    assert not unwritten(s), "取数函数没写，先写它再把字加进 FEED"
    monkeypatch.setattr(s, "FEED", s.FEED + "".join(s.FILES[file] for file in ("币本位", "宏观")))
    assert unwritten(s) == set(s.re.findall(r'self\.todo\("(\w+)"', s.STRATEGY))  # 这道提醒自己是灵的


def test_new_material_reads_the_same_letters(monkeypatch):
    """只用新字的信号，不写名字也要考到、配到。每个新字各试一次。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    for k in s.KIND["B"] + s.KIND["M"]:
        monkeypatch.setitem(s.LINES, "动量", f"('假题', 0, lambda p,n: p.{k})")
        assert "动量" in s.new_material(), k
    monkeypatch.setitem(s.LINES, "动量", "('假题', 0, lambda p,n: p.k)")
    assert "动量" not in s.new_material()


def reach(s, monkeypatch, tmp_path, key, pairs, line=None, hours=241):
    """真走 bot_loop_start，取数函数换成 reply：给它币名，返回那个币的表。只管还占着位的料，写成真取数函数的由那类自己的测试管。"""
    if not any(key in s.FILES[file] for file in s.re.findall(r'self\.todo\("(\w+)"', s.STRATEGY)):
        __import__("pytest").skip("取数函数写好了，由那类自己的测试管")
    dates = s.pd.date_range("2024-05-01", periods=hours, freq="h", tz="UTC")
    table = s.pd.DataFrame(dict(date=dates, open=1., high=1., low=1., close=1., volume=1.))
    bot = live(s, monkeypatch, tmp_path, key, pairs, dict.fromkeys(pairs, table), line)
    clock = [int(t.timestamp() * 1000) for t in dates]
    def go(reply):
        bot.asked, bot.book = 0, {}
        bot.todo = lambda file, pair: reply(pair)
        bot.bot_loop_start(None)
        bot.board(0)
        return bool(bot.lack)
    return bot, clock, go


@__import__("pytest").mark.parametrize("key", [*"占价费远次"])
def test_never_listed_is_not_missing(monkeypatch, tmp_path, key):
    """池里有一个币在那家从没上过，别的币照开；上过、这一根没取到，那一刻谁都不开。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    pairs = ["BTC/USDT:USDT", "ETH/USDT:USDT", "PEPE/USDT:USDT"]
    bot, clock, go = reach(s, monkeypatch, tmp_path, key, pairs)
    full = {t: {key: 1.} for t in clock}
    late = {t: {key: 1.} for t in clock[:-1]}
    assert not go(lambda pair: full)  # PEPE 没上过，不挡
    assert bot.extra["币本位"]["PEPE/USDT:USDT"] == {} and bot.sure == {("币本位", "PEPE/USDT:USDT"): clock[-1]}
    assert go(lambda pair: late if pair.startswith("ETH") else full)  # 上过，缺最后一根
    assert go(lambda pair: {} if pair.startswith("ETH") else full)  # 上过，一根都没取到
    assert go(lambda pair: {})
    bot.extra = {}
    del bot.todo  # 还占着位的取数函数，不开
    bot.asked, bot.book = 0, {}
    bot.bot_loop_start(None)
    bot.board(0)
    assert bot.lack


@__import__("pytest").mark.parametrize("key", [*"资冲散空多均以月季二十实"])
def test_shared_number_missing_stops_everyone(monkeypatch, tmp_path, key):
    """全场共用的数：只取一次，每个币都填它；这一根没取到，谁都不开，哪怕取数函数说「没有」。"""
    monkeypatch.syspath_prepend("ops/research")
    import screen as s
    pairs, asked = [f"{x}/USDT:USDT" for x in ("BTC", "ETH", "PEPE")], []
    bot, clock, go = reach(s, monkeypatch, tmp_path, key, pairs)
    full = {t: {key: 9.} for t in clock}
    assert not go(lambda pair: asked.append(pair) or full)
    assert asked == [""] and all(bot.extra["宏观"][q] == full for q in pairs)
    assert go(lambda pair: {t: full[t] for t in clock[:-1]})
    bot.extra = {}
    assert go(lambda pair: {}) and go(lambda pair: None) and not bot.sure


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
    monkeypatch.setattr(full, "scan", lambda job: asked.append(job) or (np.zeros((2, 2, 9, 5)), np.zeros((2, 2, 9, 9), int), np.zeros((1, 2)), np.zeros((1, 2, 3)), np.zeros((1, 2, 9), int)))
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
