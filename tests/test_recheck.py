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
                body, stem = io.BytesIO(), f"AAVEUSDT-{frame or 'fundingRate'}-{day}"
                with zipfile.ZipFile(body, "w") as z:
                    z.writestr(stem + ".csv", table.to_csv(index=False, header=[f"c{i}" for i in range(table.shape[1])]))
                if kind != absent:
                    files[f"data/futures/um/{'daily' if frame == '1m' else 'monthly'}/{kind}/AAVEUSDT/{frame + '/' if frame else ''}{stem}.zip"] = body.getvalue()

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
    assert text.returncode == 1 and "登记 p 值 0，" in text.stderr and "登记净额" not in text.stderr and .2 < p < .4
    trial = json.loads((home / "in/trial.json").read_bytes())
    trial["登记"]["p值"] = p
    (home / "in/trial.json").write_text(json.dumps(trial))
    subprocess.run([sys.executable, "-B", PROGRAM, "判", home], check=True)
    if not most:  # 仓走进了没下分钟线的月份，那一段成交是补出来的，要红
        (home / "data/0/分钟.json").write_text("{}")
        with pytest.raises(SystemExit, match="AAVE/USDT:USDT 2024-04.*分钟全取"):
            recheck.covered(home, trial)


@pytest.mark.parametrize("asks,named", [
    ("get_pair_dataframe('AAVE/USDT:USDT', '1d')", "AAVE/USDT:USDT 1d-futures"), ("get_pair_dataframe('BTC/USDT:USDT', '1h')", "BTC/USDT:USDT 1h-futures"),
    ("get_pair_dataframe('AAVE/USDT:USDT', '1h', 'open_interest')", "AAVE/USDT:USDT 1h-open_interest"), ("get_pair_dataframe('AAVE/USDT:USDT', '1h', 'index')", "AAVE/USDT:USDT 1h-index"),
    ("get_pair_dataframe('AAVE/USDT:USDT', '1m', 'premiumIndex')", "AAVE/USDT:USDT 1m-premiumIndex"), ("trades('AAVE/USDT:USDT')", "dp.trades"),
    ("get_pair_dataframe('AAVE/USDT:USDT', '1m', 'mark')", None), ("get_pair_dataframe('AAVE/USDT:USDT', '1h', 'funding_rate')", None)])
def test_unprepared(home, monkeypatch, asks, named):
    # 策略读重算没备的：别的周期、名单外的合约、别的种类、逐笔。要红，并点名是哪一份，不能当成没信号。备了的照跑。
    import screen
    monkeypatch.setattr(screen, "get", archive())
    recheck.fetch(home)
    file = home / "in/Probe.py"
    file.write_text(file.read_text().replace("        return bars\n", f"        self.dp.{asks}\n        return bars\n", 1))
    done = subprocess.run([sys.executable, "-B", PROGRAM, "跑", home], capture_output=True, text=True)
    assert done.returncode and f"策略还要读 {named}，重算没备" in done.stderr if named else not done.returncode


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

    def put(path, table, header=True):
        body = io.BytesIO()
        with zipfile.ZipFile(body, "w") as z:
            z.writestr(path.split("/")[-1] + ".csv", table.to_csv(index=False, header=[f"c{i}" for i in range(table.shape[1])] if header else False))
        files[f"data/{path}.zip"] = body.getvalue()

    def bars(kind, name, when, scale=1):
        price = 100 * scale * np.exp(np.cumsum(dice.normal(0, .001, len(when))))
        table = pd.DataFrame({0: when.as_unit("ms").astype("int64"), 1: price, 2: price * 1.01, 3: price * .99, 4: price * 1.001, 5: dice.uniform(1, 9, len(when)).round(3) + 9e11 * name.startswith("1000"), 6: 0, 7: 0, 8: dice.integers(1, 99, len(when)), 9: 1.5, 10: 0, 11: 0})
        for month in ("2024-04", "2024-05"):
            if (part := table[when.strftime("%Y-%m") == month]).size:
                put(f"{kind}/{name}/1h/{name}-1h-{month}", part, not kind.startswith("spot"))
    for coin, span in LIVE.items():
        when = pd.date_range(*span, freq="h", inclusive="left")
        for kind in ("klines", "markPriceKlines", "premiumIndexKlines"):
            bars("futures/um/monthly/" + kind, coin, when)
        for month in {f"{x:%Y-%m}" for x in when}:
            due = when[(when.hour % 8 == 0) & (when.strftime("%Y-%m") == month)]
            put(f"futures/um/monthly/fundingRate/{coin}/{coin}-fundingRate-{month}", pd.DataFrame({0: due.as_unit("ms").astype("int64") + 3, 1: 8, 2: 1e-4}))
        if coin != "TWOUSDT":
            bars("spot/monthly/klines", coin.removeprefix("1000"), when, .001 if coin.startswith("1000") else 1)
        for day in when.floor("D").unique():
            five = pd.date_range(day, periods=288, freq="5min")
            table = pd.DataFrame({0: five.strftime("%Y-%m-%d %H:%M:%S"), 1: coin, 2: 1, **{j: dice.uniform(1, 9, 288).round(4) for j in range(3, 8)}})
            put(f"futures/um/daily/metrics/{coin}/{coin}-metrics-{day:%Y-%m-%d}", table.sample(frac=1, random_state=1))
            snap = pd.DataFrame([(f"{x:%Y-%m-%d %H:%M}:07", side, 1, dice.uniform(1e5, 9e5)) for x in five[::6] for side in (-2, -1, 1, 2)])
            put(f"futures/um/daily/bookDepth/{coin}/{coin}-bookDepth-{day:%Y-%m-%d}", snap)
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


def shape(screen, i):
    # 规格的写法要换一次：头一格从信号的序号改成信号名，少两格。两种都认，先合这一份，再换代码。
    return (screen.NAMES[i] + "顺", 1, 0, 0, 1, 0, 0) if hasattr(screen, "wear") else (2 * i, 1, 0, 0, 0, 0, 1, 0, 0)


def test_letters(tmp_path, monkeypatch):
    # 读哪几样料从策略自己那行认，照 screen.py 现在写出来的模板。
    monkeypatch.syspath_prepend("ops/research")
    import screen
    spec = shape(screen, 0)
    monkeypatch.setitem(screen.LINES, screen.NAMES[0], "('假题', 0, lambda p,n: p.d - p.a + p.b)")
    screen.write(tmp_path, spec)
    source, book = (tmp_path / f"{screen.name(spec)}.py").read_bytes(), tmp_path / "book.json"
    book.write_text(json.dumps({"独验": {}, "独验登记": {"A": {**ROW, "策略文件": "S.py"}}}))
    monkeypatch.setattr(recheck, "LEDGER", book)
    monkeypatch.setattr(recheck, "git", lambda what, *rest: b"S.py\0" if what == "ls-tree" else source if rest[-1].endswith(":S.py") else b"{}")
    monkeypatch.setattr(recheck.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    recheck.prepare("A", tmp_path / "out")
    assert set(json.loads((tmp_path / "out/in/trial.json").read_bytes())["料"]) == set("bda") and screen.FEED[7:].startswith(recheck.FEEDS)  # 多出来的是重算还不会取的料，下一条管它必须报红


def test_plain(tmp_path, monkeypatch):
    # 模板里固定有读新料那一句。screen.py 的每个信号都要能过，不用新料的不走新料那条路。
    monkeypatch.syspath_prepend("ops/research")
    import screen
    book, seen = tmp_path / "book.json", {}
    book.write_text(json.dumps({"独验": {}, "独验登记": {"A": {**ROW, "策略文件": "S.py"}}}))
    monkeypatch.setattr(recheck, "LEDGER", book)
    monkeypatch.setattr(recheck.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    strange = "".join(sorted(set(screen.FEED[7:]) - set(recheck.FEEDS)))  # 重算还不会取的料。读到它就要红，不能当没用新料放过去
    for i, word in enumerate(screen.NAMES):
        spec = shape(screen, i)
        screen.write(tmp_path, spec)
        source = (tmp_path / f"{screen.name(spec)}.py").read_bytes()
        monkeypatch.setattr(recheck, "git", lambda what, *rest: b"S.py\0" if what == "ls-tree" else source if rest[-1].endswith(":S.py") else b"{}")
        if strange and re.search(rf"\bp\.[{strange}]\b", " ".join(screen.code([word]))):
            with pytest.raises(SystemExit, match="先给 recheck.py 接上那类料"):
                recheck.prepare("A", tmp_path / str(i))
            continue
        recheck.prepare("A", tmp_path / str(i))
        seen[word] = json.loads((tmp_path / str(i) / "in/trial.json").read_bytes())["料"]
        assert set(seen[word]) == set(re.findall(r"\bp\.([kbiwxsqyzda])\b", source.decode().split("\nclass ")[0])), word
    assert seen["动量"] == "" and (hasattr(screen, "wear") or sum(not x for x in seen.values()) > 100 and any(seen.values()))


def test_chance():
    # 四天，头一天平两笔合成一个数，后两天没有平仓记 0：0.03、-0.01、0、0，均值 0.005，标准差 0.015，t 是 0.6667。
    p = recheck.chance(["2025-01-01 03:00Z", "2025-01-01 23:59Z", "2025-02-01 00:00Z"], [.01, .02, -.01], [["2025-01-01", "2025-01-02"], ["2025-02-01", "2025-02-04"]])
    assert p == pytest.approx(.252493, abs=1e-6)


@pytest.mark.parametrize("find,keys,again,code", [
    ("success", "[]", "skipped", 0), ("success", '["A"]', "success", 0),
    ("success", '["A"]', "failure", 1), ("success", '["A"]', "skipped", 1), ("success", '["A"]', "cancelled", 1),
    ("success", "", "failure", 1), ("success", "", "skipped", 1), ("failure", "", "skipped", 1), ("cancelled", "", "skipped", 1),
])
def test_done(find, keys, again, code):
    # 收尾任务名字固定，前面怎么收场都跑，只在全对上或没有新独验时过。
    text = Path(".github/workflows/recheck.yml").read_text().split("\n  done:\n")[1]
    assert "name: 独验重算\n" in text and "needs: [find, recheck]\n" in text and "    if: always()\n" in text
    script = text.split("run: |\n")[1]
    assert subprocess.run(["bash", "-e", "-c", script], env={"FIND": find, "KEYS": keys, "RECHECK": again, "PATH": "/usr/bin:/bin"}).returncode == code
    # 合并队列里不重算，跳过算过；找题号没成、重算红了的照样红。
    queued = subprocess.run(["bash", "-e", "-c", script], env={"FIND": find, "KEYS": keys, "RECHECK": again, "EVENT": "merge_group", "PATH": "/usr/bin:/bin"}).returncode
    assert queued == int(find != "success" or again not in ("success", "skipped"))


@pytest.mark.parametrize("change,code", [
    ({}, 0), ({"README.md": "2"}, 0), ({"ops/research/料/新的.py": "1"}, 0),
    ({".github/recheck.py": "2"}, 1), ({"user_data/adverse.py": "2"}, 1), ({"ops/compose.yaml": "2"}, 1), ({"ops/research/screen.py": "2"}, 1), ({"ops/research/料/旧的.py": "2"}, 1),
])
def test_queue_wants_the_same_program(tmp_path, change, code):
    # 真 git。PR 在旧主线上算过，主线后来动了 change，再排队。前面排着的 PR 动的也算，自己动的不算。
    text = Path(".github/workflows/recheck.yml").read_text().split("- name: 排队时，")[1].split("\n  recheck:\n")[0]
    assert "if: github.event_name == 'merge_group' && steps.find.outputs.keys != '[]'\n" in text
    env = {"PATH": "/usr/bin:/bin", "GIT_CONFIG_GLOBAL": "/dev/null"}
    def git(*args): return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *args], cwd=tmp_path, env=env, check=True, capture_output=True, text=True).stdout.strip()
    def commit(files):
        for name, body in files.items():
            (tmp_path/name).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path/name).write_text(body)
        git("add", "-A")
        git("commit", "-qm", "动", "--allow-empty")
    def join(name):
        git("checkout", "-q", "main")
        git("merge", "-q", "--no-ff", "-m", "合", name)
    def run(base): return subprocess.run(["bash", "-e", "-c", text.split("run: |\n")[1]], cwd=tmp_path, env=env | {"BASE": base}, capture_output=True).returncode
    git("init", "-q", "-b", "main")
    commit({name: "1" for name in (".github/recheck.py", "user_data/adverse.py", "ops/compose.yaml", "ops/research/screen.py", "ops/research/料/旧的.py")})
    for name, files in ("题", {"登记": "1"}), ("别的", change), ("自己", {".github/recheck.py": "3"}):
        git("checkout", "-q", "-b", name, "main")
        commit(files)
    git("checkout", "-q", "main")
    start = git("rev-parse", "HEAD")
    join("别的")
    ahead = git("rev-parse", "HEAD")
    join("题")
    assert run(ahead) == run(start) == code
    git("reset", "-q", "--hard", start)
    join("自己")
    assert run(start) == 0


def test_workflow():
    # 令牌只读、不交给任何执行代码的步骤，策略断网执行，机器只用 GitHub 托管的。
    text = Path(".github/workflows/recheck.yml").read_text()
    assert re.findall(r"permissions:\n((?: +.*\n)+)", text) == ["  contents: read\n"]
    assert not re.search(r"github\.token|secrets\.|pull_request_target", text) and text.count("persist-credentials: false") == text.count("actions/checkout@") == 2
    assert set(re.findall(r"runs-on: (.*)", text)) == {"ubuntu-24.04"}
    steps = [step for step in text.split("- name:") if re.search("recheck.py (取|粗|分|跑|判)", step)]
    assert [("--network none" in step, re.search("recheck.py (.)", step)[1]) for step in steps] == [(False, "取"), (True, "粗"), (False, "分"), (True, "跑"), (True, "判")]
