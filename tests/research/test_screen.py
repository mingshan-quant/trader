# 4.1 两处实测错误的回归。写「照旧」的几行新旧代码都绿，其余在旧代码上都红。数全是随机的，不碰行情，不判卷。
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
    # 重建：每算一格以前，像别的进程那样打开信号和分格，都要是旧的整份。算完换上新的，目录里只剩五个文件。
    ("重建", True, 60, 0, [], (True, True, 5)),
])
def test_screen(tmp_path, monkeypatch, capsys, pool, alike, days, last, gone, want):
    assert ((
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
    ) if pool != "重建" else (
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
    ))[-1] == want
