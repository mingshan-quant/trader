"""原生缺口：GitHub 不核对台账里的数是不是真算得出来。这里用假归档把取、跑、判走一遍，再逐项改错登记，看报在哪一项。不联网。
分钟行情只有 2024-04-26 和 2024-07-22 两个 UTC 日，两笔的净额和 test_adverse.py 的头两行相同。"""
import functools, hashlib, importlib.util, io, json, re, subprocess, sys, urllib.error, zipfile, pytest
import numpy as np, pandas as pd
from pathlib import Path

HERE, PROGRAM = Path(__file__).parent, Path(".github/recheck.py").resolve()
spec = importlib.util.spec_from_file_location("recheck", PROGRAM)
recheck = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recheck)
PROBE = """from freqtrade.strategy import IStrategy
class Probe(IStrategy):
    timeframe, can_short, stoploss, minimal_roi = "1h", True, -0.05, {}
    def populate_indicators(self, bars, metadata):
        self.mark_open = self.dp.get_pair_dataframe(metadata["pair"], "1m", "mark").set_index("date").open
        return bars
    def custom_stake_amount(self, current_time, min_stake, **kwargs):
        # 和生产策略一样，读不到这一分钟的标记价就不下单。
        try: return min_stake if self.mark_open.at[current_time] > 0 else 0.0
        except Exception: return 0.0
    def confirm_trade_entry(self, current_time, **kwargs):
        return current_time in self.mark_open.index
    def populate_entry_trend(self, bars, metadata):
        return bars.assign(enter_short=(bars.date.dt.hour == 0).astype(int))
    def populate_exit_trend(self, bars, metadata):
        return bars
    def custom_exit(self, pair, trade, current_time, **kwargs):
        return current_time.hour == 21 and "elapsed"
"""
CONFIG = dict(
    max_open_trades=1, trading_mode="futures", margin_mode="isolated", stake_currency="USDT", stake_amount=10,
    exchange=dict(name="binance", pair_whitelist=["AAVE/USDT:USDT"]), pairlists=[dict(method="StaticPairList")],
    entry_pricing=dict(price_side="other", use_order_book=True), exit_pricing=dict(price_side="other", use_order_book=True),
    order_types=dict(entry="market", exit="market", stoploss="market", stoploss_on_exchange=True, stoploss_price_type="mark"))
SPANS = [["2024-04-26", "2024-04-27"], ["2024-07-22", "2024-07-23"]]
ROW = {"检验区间": SPANS, "策略提交": "0" * 40, "策略文件": "Probe.py", "误判份额": .0125, "笔数": 2, "净额": .20183985}


def add_zip(files, path, table, header=True):
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as z:
        z.writestr(path.split("/")[-1] + ".csv", table.to_csv(index=False, header=[f"c{i}" for i in range(table.shape[1])] if header else False))
    files[f"data/{path}.zip"] = body.getvalue()


def archive(broken="", absent=""):
    """假的币安归档。小时线和资金费走月包，分钟线只有日包。broken 那种的校验和是错的，absent 那种没有。"""
    names = {"klines": "futures", "markPriceKlines": "mark", "fundingRate": "funding_rate"}
    files = {}
    for kind, name in names.items():
        for frame in ("1h", "1m") if kind != "fundingRate" else ("",):
            bars = pd.read_feather(HERE / "fb/futures" / f"AAVE_USDT_USDT-{frame or '1h'}-{name}.feather")
            for day, part in bars.groupby(bars.date.dt.strftime("%Y-%m-%d" if frame == "1m" else "%Y-%m")):
                stamp = part.date.astype("datetime64[ms, UTC]").astype("int64")
                table = (pd.DataFrame({0: stamp, 1: 8, 2: part.funding_rate}) if not frame else pd.concat([stamp, part[["open", "high", "low", "close", "volume"]]], axis=1))
                if kind != absent:
                    stem = f"AAVEUSDT-{frame or 'fundingRate'}-{day}"
                    add_zip(files, f"futures/um/{'daily' if frame == '1m' else 'monthly'}/{kind}/AAVEUSDT/{frame + '/' if frame else ''}{stem}", table)

    return serve(files, broken)


def serve(files, broken="", gone=()):
    """假的归档网站。gone 是目录里列着、下载却没有的包。"""
    def get(url):
        if found := re.search("prefix=([^&]*)", url):
            inside = [k for k in files if k.startswith(found[1])]
            folders = {found[1] + k[len(found[1]):].split("/")[0] + "/" for k in inside if "/" in k[len(found[1]):]}
            return "".join([f"<Key>{k}</Key>" for k in inside if "/" not in k[len(found[1]):]] + [f"<Prefix>{x}</Prefix>" for x in sorted(folders)]).encode()
        key = url.split("data.binance.vision/")[1]
        if key.removesuffix(".CHECKSUM") in gone:
            raise urllib.error.HTTPError(url, 404, "missing", {}, None)
        if key.endswith(".CHECKSUM"):
            return (hashlib.sha256(files[key[:-9]] + b"x" * bool(broken and f"/{broken}/" in key)).hexdigest() + "  x").encode()
        return files[key]
    return get


@pytest.fixture
def home(tmp_path, monkeypatch):
    """备好的目录。策略和配置从登记的提交取，这里换成假的 Git。"""
    book = tmp_path / "book.json"
    book.write_text(json.dumps({"独验": {"A": ["2024-08-01", "样例", False]}, "独验登记": {"A": {**ROW, "p值": 0}}}))
    monkeypatch.setattr(recheck, "LEDGER", book)
    monkeypatch.setattr(recheck, "git", lambda what, *rest: b"user_data/strategies/Probe.py\0README.md\0" if what == "ls-tree"
                        else PROBE.encode() if rest[-1].endswith("/Probe.py") else json.dumps(CONFIG).encode())
    monkeypatch.setattr(recheck.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    recheck.prepare("A", tmp_path / "out")
    monkeypatch.undo()
    monkeypatch.syspath_prepend("ops/research")
    return tmp_path / "out"


# 量小时分钟线一次全下；量大时先跑小时线，只给有仓的合约和月份下分钟线。两条路算出来要一样。
@pytest.mark.parametrize("most", [600, 0])
def test_whole(home, monkeypatch, most):
    import screen
    monkeypatch.setattr(screen, "get", archive())
    monkeypatch.setattr(recheck, "MOST", most)
    recheck.fetch(home)
    assert json.loads((home / "data/spec.json").read_bytes())["0"] == {"AAVE/USDT:USDT": {"price": {"2024-04": .01}, "amount": .1}}
    assert len(list((home / "data").rglob("*-1m-*"))) == (4 if most else 0) and not list((home / "raw").rglob("*.zip"))
    subprocess.run([sys.executable, "-B", PROGRAM, "粗", home], check=True)
    if not most:  # 粗跑没有分钟线，策略读不到标记价也要开出仓来，不然不知道该下哪些月
        assert [len(list(recheck.held(home, json.loads((home / "in/trial.json").read_bytes()), i, True))) for i in (0, 1)] == [1, 1]
    recheck.minutes(home)
    assert len(list((home / "data").rglob("*-1m-*"))) == 4
    subprocess.run([sys.executable, "-B", PROGRAM, "跑", home], check=True)
    # 先登记错的 p 值 0，要红，再照重算的数改对，要绿。
    text = subprocess.run([sys.executable, "-B", PROGRAM, "判", home], capture_output=True, text=True)
    p = float(re.search(r"2 笔，不利价净额 0\.2018398\d，p 值 ([0-9.]+)\n", text.stdout)[1])
    assert text.returncode == 1 and "登记 p 值 0，" in text.stderr and "登记净额" not in text.stderr and p == 1
    trial = json.loads((home / "in/trial.json").read_bytes())
    trial["登记"]["p值"] = p
    (home / "in/trial.json").write_text(json.dumps(trial))
    subprocess.run([sys.executable, "-B", PROGRAM, "判", home], check=True)
    if not most:  # 仓走进了没下分钟线的月份，那一段成交是补出来的，要红
        (home / "data/0/分钟.json").write_text("{}")
        with pytest.raises(SystemExit, match="AAVE/USDT:USDT 2024-04.*分钟全取"):
            recheck.covered(home, trial)


@pytest.mark.parametrize("checks", [
    [("get_pair_dataframe('AAVE/USDT:USDT', '1d')", "AAVE/USDT:USDT 1d-futures"), ("get_pair_dataframe('BTC/USDT:USDT', '1h')", "BTC/USDT:USDT 1h-futures"),
     ("get_pair_dataframe('AAVE/USDT:USDT', '1h', 'open_interest')", "AAVE/USDT:USDT 1h-open_interest"), ("get_pair_dataframe('AAVE/USDT:USDT', '1h', 'index')", "AAVE/USDT:USDT 1h-index"),
     ("get_pair_dataframe('AAVE/USDT:USDT', '1m', 'premiumIndex')", "AAVE/USDT:USDT 1m-premiumIndex"), ("trades('AAVE/USDT:USDT')", "dp.trades")],
    [("get_pair_dataframe('AAVE/USDT:USDT', '1m', 'mark')", None), ("get_pair_dataframe('AAVE/USDT:USDT', '1h', 'funding_rate')", None)]])
def test_unprepared(home, monkeypatch, checks):
    # 策略读重算没备的：别的周期、名单外的合约、别的种类、逐笔。要红，并点名是哪一份，不能当成没信号。备了的照跑。
    import screen
    monkeypatch.setattr(screen, "get", archive())
    recheck.fetch(home)
    file = home / "in/Probe.py"
    calls = "".join(f"        self.dp.{ask}\n" for ask, _ in checks)
    file.write_text(file.read_text().replace("        return bars\n", calls + "        return bars\n", 1))
    done = subprocess.run([sys.executable, "-B", PROGRAM, "跑", home], capture_output=True, text=True)
    named = "、".join(sorted(name for _, name in checks if name))
    assert (done.returncode and f"策略还要读 {named}，重算没备" in done.stderr if named else not done.returncode), done.stderr


def test_minute_signal(home, monkeypatch):
    # 分批时粗跑没有分钟成交线，拿它做信号的会一笔不开，后面就漏下行情。粗跑那步就红。
    import screen
    monkeypatch.setattr(screen, "get", archive())
    monkeypatch.setattr(recheck, "MOST", 0)
    recheck.fetch(home)
    file = home / "in/Probe.py"
    file.write_text(file.read_text().replace("        return bars\n", "        self.dp.get_pair_dataframe('AAVE/USDT:USDT', '1m')\n        return bars\n", 1))
    done = subprocess.run([sys.executable, "-B", PROGRAM, "粗", home], capture_output=True, text=True)
    assert done.returncode and "策略还要读 AAVE/USDT:USDT 1m-futures，重算没备" in done.stderr


DAYS = pd.date_range("2024-04-25", "2024-05-08", inclusive="left")
# 每个合约从哪一刻到哪一刻有成交。TWO 中途上市，GONE 中途下架，1000PEPE 的现货叫 PEPE，TWO 没有现货。
LIVE = {"BTCUSDT": ("2024-04-20", "2024-05-12"), "1000PEPEUSDT": ("2024-04-20", "2024-05-12"), "TWOUSDT": ("2024-04-28 10:00", "2024-05-12"), "GONEUSDT": ("2024-04-20", "2024-05-03 09:00")}


@functools.cache
def four():
    """持仓、现货、标记价、盘口四样都有的假归档。数是随机的，币安的列、行序和月包日包照真的来。"""
    files, dice = {}, np.random.default_rng(7)

    def bars(kind, name, when, scale=1):
        price = 100 * scale * np.exp(np.cumsum(dice.normal(0, .001, len(when))))
        table = pd.DataFrame({0: when.as_unit("ms").astype("int64"), 1: price, 2: price * 1.01, 3: price * .99, 4: price * 1.001, 5: dice.uniform(1, 9, len(when)).round(3) + 9e11 * name.startswith("1000"), 6: 0, 7: 0, 8: dice.integers(1, 99, len(when)), 9: 1.5, 10: 0, 11: 0})
        for month in ("2024-04", "2024-05"):
            if (part := table[when.strftime("%Y-%m") == month]).size:
                add_zip(files, f"{kind}/{name}/1h/{name}-1h-{month}", part, not kind.startswith("spot"))
    for coin, span in LIVE.items():
        when = pd.date_range(*span, freq="h", inclusive="left")
        for kind in ("klines", "markPriceKlines", "premiumIndexKlines"):
            bars("futures/um/monthly/" + kind, coin, when)
        for month in {f"{x:%Y-%m}" for x in when}:
            due = when[(when.hour % 8 == 0) & (when.strftime("%Y-%m") == month)]
            add_zip(files, f"futures/um/monthly/fundingRate/{coin}/{coin}-fundingRate-{month}", pd.DataFrame({0: due.as_unit("ms").astype("int64") + 3, 1: 8, 2: 1e-4}))
        if coin != "TWOUSDT":
            bars("spot/monthly/klines", coin.removeprefix("1000"), when, .001 if coin.startswith("1000") else 1)
        for day in when.floor("D").unique():
            five = pd.date_range(day, periods=288, freq="5min")
            table = pd.DataFrame({0: five.strftime("%Y-%m-%d %H:%M:%S"), 1: coin, 2: 1, **{j: dice.uniform(1, 9, 288).round(4) for j in range(3, 8)}})
            add_zip(files, f"futures/um/daily/metrics/{coin}/{coin}-metrics-{day:%Y-%m-%d}", table.sample(frac=1, random_state=1))
            snap = pd.DataFrame([(f"{x:%Y-%m-%d %H:%M}:07", side, 1, dice.uniform(1e5, 9e5)) for x in five[::6] for side in (-2, -1, 1, 2)])
            add_zip(files, f"futures/um/daily/bookDepth/{coin}/{coin}-bookDepth-{day:%Y-%m-%d}", snap)
    return files


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """只下小时线和新料的一道题，成交不看。"""
    monkeypatch.syspath_prepend("ops/research")
    monkeypatch.setattr(recheck, "MOST", 0)
    for name in ("in", "data"):
        (tmp_path / name).mkdir()
    (tmp_path / "in/Probe.py").write_text(PROBE)
    config = {"exchange": {"pair_whitelist": [f"{c[:-4]}/USDT:USDT" for c in LIVE]}}

    def fetch(files, **more):
        import screen
        monkeypatch.setattr(screen, "get", files if callable(files) else serve(files))
        (tmp_path / "in/trial.json").write_text(json.dumps(dict(登记={"检验区间": [f"{DAYS[0]:%Y-%m-%d}", f"{DAYS[-1] + pd.Timedelta('1D'):%Y-%m-%d}"], **more}, 策略="Probe", 配置=config, 料=recheck.FEEDS)))
        recheck.fetch(tmp_path)
        return {k: pd.read_feather(tmp_path / f"data/0/{k}.feather").set_index("date") for k in recheck.FEEDS}
    return fetch


def test_same(desk, tmp_path, monkeypatch):
    # 同一份归档，研究端 build 拼出来的和重算喂给策略的，逐格相同。
    import screen
    files = four()
    ours = desk(files)
    hours = pd.date_range(DAYS[0], periods=24 * len(DAYS), freq="h")
    for name, value in dict(HOURS=hours, MONTHS=["2024-04", "2024-05"], SEG=[0], RATE="").items():
        monkeypatch.setattr(screen, name, value)
    (tmp_path / "研究").mkdir()
    screen.build(tmp_path / "研究")
    theirs = np.load(tmp_path / "研究/panel.npz")
    for k in recheck.FEEDS:
        assert np.array_equal(ours[k][[f"{c[:-4]}/USDT:USDT" for c in theirs["coins"]]].to_numpy(float), theirs[k], equal_nan=True), k
    assert set(theirs["coins"]) == set(LIVE) and list(ours["i"].index.tz_localize(None)) == list(hours)

    # 持仓是整点那条，盘口是三天前那一小时的均值，再早一刻都拿不到。
    def read(kind, day):
        return pd.read_csv(io.BytesIO(files[f"data/futures/um/daily/{kind}/BTCUSDT/BTCUSDT-{kind}-{day}.zip"]), compression="zip")
    hold, book, at = read("metrics", "2024-05-01"), read("bookDepth", "2024-04-28"), pd.Timestamp("2024-05-01 05:00Z")
    assert ours["i"]["BTC/USDT:USDT"][at] == hold.c3[hold.c0 == "2024-05-01 05:00:00"].item()
    assert ours["d"]["BTC/USDT:USDT"][at] == pytest.approx(book.c3[book.c0.str.startswith("2024-04-28 05") & (book.c1 == -1)].mean())
    assert ours["d"][:pd.Timestamp("2024-04-27 23:00Z")].isna().all(axis=None) and ours["s"]["TWO/USDT:USDT"].isna().all()
    assert (ours["s"]["1000PEPE/USDT:USDT"].dropna() > 90).all()


def bag(steps):
    """假归档，只有 SOL 的小时线月包。steps 是每月的数量步长和有成交的小时数。"""
    files, dice = {}, np.random.default_rng(3)
    for month, (step, hours) in steps.items():
        when = pd.date_range(month, periods=600, freq="h")
        lots = np.where(np.arange(600) < hours, dice.integers(1, 10**6, 600), 0)
        body, stem = io.BytesIO(), f"SOLUSDT-1h-{month}"
        with zipfile.ZipFile(body, "w") as z:
            z.writestr(stem + ".csv", pd.DataFrame({0: when.as_unit("ms").astype("int64"), 1: 20, 2: 21, 3: 19, 4: 20, 5: (lots * step).round(3)}).to_csv(index=False, header=False))
        files[f"data/futures/um/monthly/klines/SOLUSDT/1h/{stem}.zip"] = body.getvalue()
    return files


@pytest.mark.parametrize("steps,amount", [
    ({"2023-10": (1, 600), "2024-11": (1, 600), "2026-11": (.01, 600)}, .01),  # 早段整数量，近段 0.01。检验区间停在早段也要认出 0.01
    ({"2023-10": (.001, 600), "2026-11": (.1, 600)}, .1),  # 改粗了的，照现在粗的算
    ({"2023-10": (.01, 600), "2026-10": (.1, 600), "2026-11": (.1, 2)}, .1),  # 最近一个月才成交两小时，认不准，并上前一个月
    ({"2022-09": (.001, 600), "2022-12": (.001, 600), "2023-01": (.1, 5)}, .1),  # 封存段的月份不下
])
def test_lot(tmp_path, monkeypatch, steps, amount):
    monkeypatch.syspath_prepend("ops/research")
    import screen
    files, asked = bag(steps), []
    monkeypatch.setattr(screen, "get", lambda url: asked.append(url) or serve(files)(url))
    assert recheck.lot(screen, tmp_path, "SOLUSDT", {}) == amount
    assert not [x for x in asked if re.search(r"1h-2022-(09|1\d)", x)]


def test_lot_known(tmp_path, monkeypatch):
    # 检验区间已经下好的月份直接用，比月包新的日包也算在内。
    monkeypatch.syspath_prepend("ops/research")
    import screen
    monkeypatch.setattr(screen, "get", serve(bag({"2026-11": (1, 600)})))
    assert recheck.lot(screen, tmp_path, "SOLUSDT", {"2026-12": pd.Series(np.arange(1, 99) * .01)}) == .01


def test_step(home, monkeypatch, capsys):
    # 登记写了数量步长就照登记的算，比归档细要说出来，比归档粗就红；没写照归档，几段同一个数。
    import screen
    monkeypatch.setattr(screen, "get", archive())
    monkeypatch.setattr(recheck, "MOST", 0)
    trial = json.loads((home / "in/trial.json").read_bytes())
    for said, amount in ({"AAVE/USDT:USDT": .01}, .01), ({"AAVE/USDT:USDT": .1}, .1), ({}, .1):
        (home / "in/trial.json").write_text(json.dumps({**trial, "登记": {**trial["登记"], "数量步长": said}}))
        recheck.fetch(home)
        assert [x["AAVE/USDT:USDT"]["amount"] for x in json.loads((home / "data/spec.json").read_bytes()).values()] == [amount] * 2
        assert ("::warning::AAVE/USDT:USDT 的数量步长照登记的 0.01 算" in capsys.readouterr().out) == (amount == .01)
    (home / "in/trial.json").write_text(json.dumps({**trial, "登记": {**trial["登记"], "数量步长": {"AAVE/USDT:USDT": 1}}}))
    with pytest.raises(SystemExit, match="登记的数量步长 1 比归档认出来的 0.1 粗"):
        recheck.fetch(home)


def test_listing(home, monkeypatch):
    # 三月还没上市，四月才有归档：没有的那些月不算缺。
    import screen
    monkeypatch.setattr(screen, "get", archive())
    monkeypatch.setattr(recheck, "MOST", 0)
    trial = json.loads((home / "in/trial.json").read_bytes())
    trial["登记"]["检验区间"] = ["2024-03-01", "2024-04-27"]
    (home / "in/trial.json").write_text(json.dumps(trial))
    recheck.fetch(home)


@pytest.mark.parametrize("months,days", [(["2024-04"], 0), (["2024-02", "2024-04"], 31)])
def test_listed_next_month(tmp_path, monkeypatch, months, days):
    # 段尾是 4 月 1 日，4 月才上市的合约这一段本来就没有，不算缺包。前后都有、偏偏缺了 3 月的，整月都算缺。
    monkeypatch.syspath_prepend("ops/research")
    import screen
    monkeypatch.setattr(screen, "get", serve({f"data/futures/um/monthly/klines/NEWUSDT/1h/NEWUSDT-1h-{m}.zip": b"" for m in months}))
    gaps = set()
    assert recheck.candles(screen, tmp_path, "futures/um/*/klines", "NEWUSDT", "1h", "2024-03-01", "2024-04-01", gaps) is None and len(gaps) == days


@pytest.mark.parametrize("month,word,other", [("2024-03", "等不来", "等出了重跑"), ("2099-01", "等出了重跑", "等不来")])
def test_wait(month, word, other):
    # 过去的月份没有资金费月包，等不来；还没到的才叫人等。都不叫人改检验区间。
    with pytest.raises(SystemExit) as error:
        recheck.settle({}, {(f"fundingRate {month}", "XUSDT")})
    told = str(error.value)
    assert f"{month} 的资金费" in told and word in told and other not in told and json.loads(told.splitlines()[-1]) == {"归档缺": {f"fundingRate {month}": "XUSDT"}}
    assert not re.search("登记到|拆短|改短", PROGRAM.read_text())


def test_pool(desk, tmp_path, monkeypatch):
    # 只留进过币池的，留下的合约料一格不变，名单和下载都跟着变少。去掉以后还太多，下完小时线就红。
    import screen
    whole = desk(four())
    monkeypatch.setattr(screen, "TOP", 2)
    ours = desk(four(), 币池=True)
    kept = json.loads((tmp_path / "data/spec.json").read_bytes())["0"]
    assert all(v["amount"] == .001 for v in kept.values())  # 1000PEPE 一小时成交上千亿个，数量步长照样认得准
    kept = set(kept)
    assert 2 <= len(kept) < len(LIVE) and all(set(x) == kept for x in ours.values())
    assert all(ours[k].equals(whole[k][ours[k].columns]) for k in "kbsqyz")
    monkeypatch.setattr(recheck, "HEAVY", 0)
    with pytest.raises(SystemExit, match="内存放不下"):
        desk(four(), 币池=True)


@pytest.mark.parametrize("lost,word", [
    ("futures/um/daily/metrics/BTCUSDT/BTCUSDT-metrics-2024-05-02", "metrics 2024-05-02"),
    ("futures/um/daily/bookDepth/BTCUSDT/BTCUSDT-bookDepth-2024-05-02", "bookDepth 2024-05-02"),
    ("spot/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05", "现货 1h 2024-05-02"),
    ("futures/um/monthly/markPriceKlines/BTCUSDT/1h/BTCUSDT-1h-2024-05", "markPriceKlines 1h 2024-05-02"),
    ("futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05", "klines 1h 2024-05-02"),
])
def test_lack(desk, lost, word):
    # 目录里没有的包要红，写进登记才放行。
    files = dict(four())
    del files[f"data/{lost}.zip"]
    with pytest.raises(SystemExit, match="不能当成没有") as error:
        desk(files)
    told = json.loads(str(error.value).splitlines()[-1])
    assert told["归档缺"][word] == "BTCUSDT"
    desk(files, **told)


@pytest.mark.parametrize("kind", ["metrics", "bookDepth"])
def test_listed(desk, kind):
    # 目录里列着，下载却说没有，也要红。
    files, day = four(), f"data/futures/um/daily/{kind}/BTCUSDT/BTCUSDT-{kind}-2024-05-02.zip"
    with pytest.raises(SystemExit, match=f"{kind} 2024-05-02"):
        desk(serve(files, gone=[day]))


@pytest.mark.parametrize("kind", ["metrics", "bookDepth", "markPriceKlines", "spot/monthly/klines"])
def test_checksum(desk, kind):
    with pytest.raises(ValueError, match="校验和不符"):
        desk(serve(four(), broken=kind))


@pytest.mark.parametrize("n,p", [(4, 1.), (6, 1.), (7, .02717178517914465)])
def test_chance(n, p):
    # 从 1 月 1 日起算。1 月 15 日那周记零，1 月 29 日那周没有观测，略去。七个事件对应 1、2、0、-3、4、5、6、7。
    parts = [["2025-01-01", "2025-01-26"], ["2025-02-05", "2025-03-02"]]
    dates = pd.to_datetime(["2025-01-02", "2025-01-08", "2025-01-22", "2025-02-05", "2025-02-12", "2025-02-19", "2025-02-26"], utc=True)[:n]
    ret = np.array([1, 2, -3, 4, 5, 6, 7])[:n] / 100
    # 收益列沿用成交表行号，按位置配平仓日期，不能按日期索引对齐成空值。
    assert recheck.chance(dates, pd.Series(ret), parts) == pytest.approx(p)
    split = dates.repeat(4) + pd.to_timedelta(np.tile(range(4), n), unit="D")
    assert recheck.chance(split, ret.repeat(4) / 4, parts) == pytest.approx(p)


def test_uninformative_weeks():
    days = pd.date_range("2025-01-01", periods=7, freq="7D")
    parts = [["2025-01-01", "2025-02-19"]]
    # 最后一周三笔相抵，换序、跨日都不能凑出第七周。七周全相同则没有可估的标准误。
    for last in ([.01, .02, -.03], [-.03, .02, .01]):
        for offset in ([0, 0, 0], [0, 1, 2]):
            dates = days[:6].append(days[-1] + pd.to_timedelta(offset, unit="D"))
            assert recheck.chance(dates, [.01, .02, .03, .04, .05, .06, *last], parts) == 1.
    assert recheck.chance(days, [.01] * 7, parts) == 1.


@pytest.mark.parametrize("start", ["2034-01-01", "2033-12-09"])
@pytest.mark.parametrize("spans", [
    [(0, 38)], [(0, 23), (23, 38)], [(23, 38), (0, 23)],
    [(0, 22), (23, 38)], [(23, 38), (0, 22)],
])
def test_week_axis(start, spans):
    # 第 21、25 天同周。跨年、倒排两段或去掉没有成交的第 22 天，都只有六个非零周。
    days = pd.date_range(start, periods=39).strftime("%Y-%m-%d")
    parts = [(days[a], days[b]) for a, b in spans]
    assert recheck.chance(days[[4, 11, 18, 21, 25, 30, 37]], np.arange(10, 17) / 1000, parts) == 1.


@pytest.mark.parametrize("rows,count,net,error", [
    ([], 0, 0, None),
    ([("AAVE", 1), ("AAVE", 2)], 2, 3, "登记 2 笔，重算 0 笔"),
    ([("AAVE", 1), ("ETH", 2), ("AAVE2", 3)], 1, 3, None),
    ([("AAVE2", 3), ("BTC", np.nan)], 2, 3, "非有限"),
])
def test_judge(home, monkeypatch, capsys, rows, count, net, error):
    # 假复算输出仍逐笔展示参考组，只有裁决组能计入登记。
    file = home / "in/trial.json"
    trial = json.loads(file.read_bytes())
    trial["登记"].update(检验区间=SPANS[0], 让开="ETH AAVE", 笔数=count, 净额=net, p值=1.)
    file.write_text(json.dumps(trial))
    (home / "data/spec.json").write_text('{"0": {}}')
    folder = home / "res/0/backtest_results"
    folder.mkdir(parents=True)
    (folder / "假.zip").touch()
    table = pd.DataFrame([(f"{coin}/USDT:USDT", value) for coin, value in rows], columns=["pair", "net"])
    text = table.assign(out="2024-04-26", q=1, entry=100).to_csv(index=False) if rows else ""
    monkeypatch.setattr(recheck, "held", lambda *a: [])
    monkeypatch.setattr(recheck.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, text))
    if error:
        with pytest.raises(SystemExit, match=error):
            recheck.judge(home)
    else:
        recheck.judge(home)
    assert capsys.readouterr().out.count("AAVE/USDT:USDT") == sum(coin == "AAVE" for coin, _ in rows)


# 登记的数照 FailedBounce 独验那 4 笔：净额见 354a4e688fedcb208c07a04fb29841db39e6c77b:ops/research/R-FB01/结论.md，p 值是照同一口径重算的。
@pytest.mark.parametrize("change,word", [
    ({}, None),
    ({"笔数": 3}, "登记 3 笔"),
    ({"净额": 3.292709}, "登记净额"),
    ({"净额": 3.272709}, "登记净额"),
    ({"p值": .1733}, "登记 p 值"),
    ({"p值": .0125}, "登记 p 值"),
    ({"判过": True}, "没过线"),
])
def test_compare(change, word):
    trial = {"题号": "A", "判过": change.pop("判过", False), "登记": {"笔数": 4, "净额": 3.282709, "p值": .173414, "误判份额": .0125, **change}}
    found = list(recheck.compare(trial, 4, 3.28270859, .17341373))
    assert len(found) == bool(word) and all(word in line for line in found)


@pytest.mark.parametrize("fault,error,word", [
    ({"broken": "markPriceKlines"}, ValueError, "校验和不符"),
    ({"absent": "fundingRate"}, SystemExit, "资金费归档缺"),
    ({"absent": "klines"}, SystemExit, "没有归档"),
])
def test_archive(home, monkeypatch, fault, error, word):
    import screen
    monkeypatch.setattr(screen, "get", archive(**fault))
    with pytest.raises(error, match=word):
        recheck.fetch(home)


@pytest.mark.parametrize("new,keys", [
    ({}, []),  # 没动独验
    ({"独验登记": {"B": {}}, "真钱": {}}, []),  # 动了台账，没动独验
    ({"独验": {"A": [1, True], "B": [2, False]}}, ["B"]),
    ({"独验": {"A": [1, False]}}, ["A"]),
])
def test_fresh(new, keys):
    old = {"独验": {"A": [1, True]}, "独验登记": {}}
    assert recheck.fresh(old, {**old, **new}) == keys


@pytest.mark.parametrize("change,source,word", [
    ({"检验区间": ["2022-12-31", "2023-05-01"]}, PROBE, "封存段"),
    ({"检验区间": [["2025-01-01", "2025-02-01"], ["2022-08-01", "2022-09-02"]]}, PROBE, "封存段"),
    ({"策略提交": "--upload-pack=x"}, PROBE, "40 位"),
    ({"策略提交": int("1" * 40)}, PROBE, "策略提交.*40 位"),
    ({"策略文件": "Other.py"}, PROBE, "有 0 个"),
    ({"数量步长": {"SOLUSDT": .01}}, PROBE, "数量步长"),
    ({"数量步长": {"AAVE/USDT:USDT": 0}}, PROBE, "数量步长"),
    ({}, PROBE + "# k.feather", "新料"),
    ({}, PROBE + '# k.feather extra(k) for k in "bdj"', "新料"),
])
def test_prepare(tmp_path, monkeypatch, change, source, word):
    book = tmp_path / "book.json"
    book.write_text(json.dumps({"独验": {}, "独验登记": {"A": {**ROW, **change}}}))
    monkeypatch.setattr(recheck, "LEDGER", book)
    monkeypatch.setattr(recheck, "git", lambda what, *rest: b"Probe.py\0" if what == "ls-tree" else source.encode() if rest[-1].endswith(":Probe.py") else json.dumps(CONFIG).encode())
    monkeypatch.setattr(recheck.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    with pytest.raises(SystemExit, match=word):
        recheck.prepare("A", tmp_path / "out")


def test_replay_gap_note(tmp_path, monkeypatch):
    ref, gaps = "a" * 40, {"假包": "甲 乙"}
    book = tmp_path / "book.json"
    book.write_text(json.dumps({"独验": {}, "独验登记": {"D-01": ROW | {"归档缺": f"1 格，原文见提交 {ref} 的本文件"}}}))
    monkeypatch.setattr(recheck, "LEDGER", book)
    monkeypatch.setattr(recheck, "git", lambda what, name, *rest:
                        json.dumps({"独验登记": {"D-01": ROW | {"归档缺": gaps}}}) if name == f"{ref}:{book}" else
                        b"Probe.py\0" if what == "ls-tree" else PROBE.encode() if name.endswith(":Probe.py") else json.dumps(CONFIG))
    monkeypatch.setattr(recheck.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    recheck.prepare("D-01", tmp_path / "out")
    row = json.loads((tmp_path / "out/in/trial.json").read_bytes())["登记"]
    recheck.settle(row, {("假包", "甲")})
    with pytest.raises(SystemExit, match="归档缺包"):
        recheck.settle(row, {("假包", "丙")})


FAKE = '''"""假料，全场一个数，平时小，隔几天猛一下。"""
from screen import np, pd, flat, single
字 = "假真"


def 取数(hours, coins, get, folder):
    rows = [x.split(",") for x in get("https://fake.test/假料.csv", 起=f"{hours[0]:%F}").decode().split()]
    table = pd.Series({pd.Timestamp(a.replace("_", " ")): float(b) for a, b in rows}).loc[hours]
    return {"假": table, "真": pd.DataFrame({c: table for c in coins if c != "ETHUSDT"})}


def 实盘(hours, coins, get, kept):
    return None


SIG = {"假的": ("通用", 0, lambda p, n: flat(p, single(p.假) - 5) + 0 * p.k)}
'''


@pytest.fixture
def main(tmp_path, monkeypatch):
    """假的主线：重算程序、出题脚本和不利价都是现在这份，料文件夹空着。重算程序从这里起，只看这里的料。"""
    root = tmp_path / "主线"
    for name in (".github/recheck.py", "ops/research/screen.py", "user_data/adverse.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(Path(name).read_bytes())
    (root / "ops/research/料").mkdir()
    monkeypatch.syspath_prepend("ops/research")
    import screen
    for k in ("KIND", "KEYS", "TEXT", "OWN", "SIG", "NAMES", "PARTS", "LINES"):
        monkeypatch.setattr(screen, k, getattr(screen, k))  # 接了料，测完还原
    monkeypatch.setattr(recheck, "ROOT", root)
    return root


def ask(monkeypatch, tmp_path, source, out, name="S.py", config=CONFIG, **row):
    """照登记备一道题。策略是 PR 提交里的那份，Git 是假的。"""
    book = tmp_path / "book.json"
    book.write_text(json.dumps({"独验": {}, "独验登记": {"A": {**ROW, "策略文件": name, **row}}}))
    with monkeypatch.context() as patch:
        patch.setattr(recheck, "LEDGER", book)
        patch.setattr(recheck, "git", lambda what, *rest: f"user_data/strategies/{name}\0".encode() if what == "ls-tree" else source.encode() if rest[-1].endswith("/" + name) else json.dumps(config).encode())
        patch.setattr(recheck.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
        recheck.prepare("A", tmp_path / out)
    return json.loads((tmp_path / out / "in/trial.json").read_bytes())


def test_letters(tmp_path, monkeypatch, main):
    # 读哪几样料、是哪一类，从策略自己那两行认，照 screen.py 现在写出来的模板。用到新料、主线还没有那个料文件的，类名写错的，字对不上的，都红。
    import screen
    assert screen.FEED[7:] == recheck.FEEDS
    screen.write(tmp_path, spec := ("动量顺", 1, 0, 0, 1, 0, 0))
    plain = (tmp_path / f"{screen.name(spec)}.py").read_text()
    assert (got := ask(monkeypatch, tmp_path, plain, out="甲"))["料"] == got["料类"] == ""
    (tmp_path / "假料.py").write_text(FAKE)
    screen.wear(tmp_path / "假料.py")
    screen.write(tmp_path, spec := ("假的顺", 1, 0, 0, 1, 0, 0))
    source = (tmp_path / f"{screen.name(spec)}.py").read_text()
    with pytest.raises(SystemExit, match="料类 假料.*没有这个文件"):
        ask(monkeypatch, tmp_path, source, out="乙")
    file = main / "ops/research/料/假料.py"
    file.write_text(FAKE)
    assert (got := ask(monkeypatch, tmp_path, source, out="丙"))["料"] == "k假" and got["料类"] == "假料"
    for wrong, word in ((source.replace('料类 = "假料"', '料类 = "假科"'), "料类 假科"), (source.replace('料类 = "假料"', '料类 = "../料/假料"'), "料类 "),
                        (source.replace('料类 = "假料"', '料类 = ""'), "认不出"), (source.replace('in "k假"', 'in "k坏"'), "认不出")):
        assert wrong != source
        with pytest.raises(SystemExit, match=word):
            ask(monkeypatch, tmp_path, wrong, out="丁")
    file.write_text(FAKE.replace('字 = "假真"', '字 = "真"'))
    with pytest.raises(SystemExit, match="认不出"):
        ask(monkeypatch, tmp_path, source, out="丁")


def steady():
    """两个币十四天的假归档，分钟线、标记价、资金费、溢价都有。分钟线随机走，小时线由它合出来。"""
    files, dice = {}, np.random.default_rng(11)
    when = pd.date_range("2024-06-01", "2024-06-15", freq="min", inclusive="left")
    for coin in "BTCUSDT", "ETHUSDT":
        close = (100 * np.exp(np.cumsum(dice.normal(0, .0004, len(when))))).round(2)
        opens = np.r_[100., close[:-1]]
        bars = pd.DataFrame({"o": opens, "h": np.maximum(opens, close), "l": np.minimum(opens, close), "c": close, "v": dice.uniform(1, 9, len(when)).round(3)}, when)
        hours = bars.resample("h").agg(dict(o="first", h="max", l="min", c="last", v="sum"))
        for kind in ("klines", "markPriceKlines", "premiumIndexKlines"):
            for frame, t in ("1h", hours), ("1m", bars):
                if kind == "premiumIndexKlines" and frame == "1m": continue
                table = pd.DataFrame({0: t.index.as_unit("ms").astype("int64"), **{i: t[k].to_numpy() for i, k in enumerate("ohlcv", 1)}, 6: 0, 7: 0, 8: 7, 9: 1.5, 10: 0, 11: 0})
                table[5] = table[5].round(3)
                add_zip(files, f"futures/um/monthly/{kind}/{coin}/{frame}/{coin}-{frame}-2024-06", table)
        due = hours.index[hours.index.hour % 8 == 0]
        add_zip(files, f"futures/um/monthly/fundingRate/{coin}/{coin}-fundingRate-2024-06", pd.DataFrame({0: due.as_unit("ms").astype("int64") + 3, 1: 8, 2: 1e-4}))
    return files


def test_two_pulls(tmp_path, monkeypatch, main):
    """一类假料走完两个 PR。头一个只有料文件，没有新独验，不重算。合进主线后，第二个带登记和策略：取数、回测、判都真跑，数对退 0，写错退 1；没先合料文件、类名写错，备题那步就退 1。"""
    import screen
    (tmp_path / "假料.py").write_text(FAKE)  # 本机的料文件，策略由它生成
    screen.wear(tmp_path / "假料.py")
    screen.write(tmp_path, spec := ("假的顺", 1, 0, 0, 1, 0, 0))
    source, config = (tmp_path / f"{screen.name(spec)}.py").read_text(), {**CONFIG, "exchange": dict(name="binance", pair_whitelist=["BTC/USDT:USDT", "ETH/USDT:USDT"]), "max_open_trades": 2}
    prepare = lambda text, out: ask(monkeypatch, tmp_path, text, out, f"{screen.name(spec)}.py", config, 检验区间=["2024-06-01", "2024-06-15"], p值=0, 笔数=1)
    book = {"独验": {"D-01": [1, "旧", False]}, "独验登记": {}}
    assert recheck.fresh(book, book) == []  # 头一个 PR 没动独验，重算那台跳过
    with pytest.raises(SystemExit) as early:
        prepare(source, "早了")
    (main / "ops/research/料/假料.py").write_text(FAKE)  # 头一个 PR 合了
    with pytest.raises(SystemExit) as wrong:
        prepare(source.replace('料类 = "假料"', '料类 = "假科"'), "错了")
    assert isinstance(early.value.code, str) and isinstance(wrong.value.code, str)  # SystemExit 带一句话，退出码是 1
    prepare(source, "out")
    home, pages = tmp_path / "out", serve(steady())
    clock = pd.date_range("2024-06-01", "2024-06-15", freq="h", inclusive="left")
    text = "\n".join(f"{t:%F_%H:%M},{(9 if t.day % 3 else 1) if t.hour in (8, 16) and t.day > 7 else 5.1}" for t in clock)
    monkeypatch.setattr(screen, "get", lambda url: text.encode() if url.startswith("https://fake.test/") else pages(url))
    recheck.fetch(home)
    kept = pd.read_feather(home / "data/0/假.feather")
    assert list(kept) == ["date", "BTC/USDT:USDT", "ETH/USDT:USDT"] and kept.iloc[:, 1].tolist() == [float(x.split(",")[1]) for x in text.split()] and not (home / "data/0/真.feather").exists()
    run = lambda what: subprocess.run([sys.executable, "-B", main / ".github/recheck.py", what, home], capture_output=True, text=True)
    done = run("跑")
    assert done.returncode == 0, done.stderr[-2000:]
    done = run("判")
    count, net, p = re.search(r"重算：(\d+) 笔，不利价净额 (-?[\d.]+)，p 值 ([\d.]+)", done.stdout).groups()
    assert done.returncode == 1 and "登记 p 值 0，" in done.stderr and int(count) >= 4
    trial = json.loads((home / "in/trial.json").read_bytes())
    trial["登记"] |= {"笔数": int(count), "净额": float(net), "p值": float(p)}
    (home / "in/trial.json").write_text(json.dumps(trial))
    assert run("判").returncode == 0


@pytest.mark.parametrize("most,lines", [(600, {recheck.FEW}), (0, {40})])
def test_few_lines_for_minutes(home, monkeypatch, most, lines):
    # 分钟线全下的那条路少开几条线，内存才放得下。只下小时线的照旧。认数量步长那一步只下小时线，不算。
    import screen
    seen, real = [], recheck.cf.ThreadPoolExecutor
    monkeypatch.setattr(screen, "get", archive())
    monkeypatch.setattr(recheck, "MOST", most)
    monkeypatch.setattr(recheck, "cf", __import__("types").SimpleNamespace(**vars(recheck.cf) | {"ThreadPoolExecutor": lambda n: seen.append(n) or real(n)}))  # 只看重算自己开的，别的库也用这个模块
    recheck.fetch(home)
    assert 8 <= recheck.FEW <= 16 and set(seen[:-1]) == lines and len(seen) == 3


def test_chance_direction_and_idle_days():
    # 八周各平一笔，七赚一亏。按日 z≈2.212，按周 t=3（自由度 7），单侧 p 分别约 .0135 和 .0100。
    # 同样的成交再补八周空仓，p 分别约 .0152 和 .0143。把天数当周数或少开根号都会越界。
    close = pd.date_range("2025-01-01", periods=8, freq="7D")
    gain = np.array([.01] * 7 + [-.01])
    def chance(ret, end="2025-02-26"):
        return recheck.chance(close, ret, [["2025-01-01", end]])
    win = chance(gain)
    assert .009 < win < .014 < chance(gain, "2025-04-23") < .016
    assert .95 < chance(-gain) == pytest.approx(1 - win)
    assert chance(100 * gain) == pytest.approx(win)


def test_workflow():
    # 令牌只读、不交给任何执行代码的步骤，策略断网执行，机器只用 GitHub 托管的。
    text = Path(".github/workflows/recheck.yml").read_text()
    assert re.findall(r"permissions:\n((?: +.*\n)+)", text) == ["  contents: read\n"]
    assert not re.search(r"github\.token|secrets\.|pull_request_target", text) and text.count("persist-credentials: false") == text.count("actions/checkout@") == 2
    assert set(re.findall(r"runs-on: (.*)", text)) == {"ubuntu-24.04"}
    steps = [step for step in text.split("- name:") if re.search("recheck.py (取|粗|分|跑|判)", step)]
    assert [("--network none" in step, re.search("recheck.py (.)", step)[1]) for step in steps] == [(False, "取"), (True, "粗"), (False, "分"), (True, "跑"), (True, "判")]
