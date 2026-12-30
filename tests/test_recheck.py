"""原生缺口：GitHub 不核对台账里的数是不是真算得出来。这里用假归档把取、跑、判走一遍，再逐项改错登记，看报在哪一项。不联网。
分钟行情只有 2024-04-26 和 2024-07-22 两个 UTC 日，两笔的净额和 test_adverse.py 的头两行相同。"""
import functools, hashlib, importlib.util, io, json, re, subprocess, sys, zipfile, pytest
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


def add_zip(files, path, table):
    body = io.BytesIO()
    with zipfile.ZipFile(body, "w") as z:
        z.writestr(path.split("/")[-1] + ".csv", table.to_csv(index=False, header=[f"c{i}" for i in range(table.shape[1])]))
    files[f"data/{path}.zip"] = body.getvalue()


def archive(absent=""):
    """假的币安归档。小时线和资金费走月包，分钟线只有日包。absent 那种没有。"""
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

    return serve(files)


def serve(files, broken=""):
    def get(url):
        if found := re.search("prefix=([^&]*)", url):
            inside = [k for k in files if k.startswith(found[1])]
            folders = {found[1] + k[len(found[1]):].split("/")[0] + "/" for k in inside if "/" in k[len(found[1]):]}
            return "".join([f"<Key>{k}</Key>" for k in inside if "/" not in k[len(found[1]):]] + [f"<Prefix>{x}</Prefix>" for x in sorted(folders)]).encode()
        key = url.split("data.binance.vision/")[1]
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
    assert text.returncode == 1 and "登记 p 值 0，" in text.stderr and "登记净额" not in text.stderr and 0 < p <= 1
    trial = json.loads((home / "in/trial.json").read_bytes())
    trial["登记"]["p值"] = p
    (home / "in/trial.json").write_text(json.dumps(trial))
    subprocess.run([sys.executable, "-B", PROGRAM, "判", home], check=True)
    if most:
        trial["登记"]["让开"] = "AAVE"
        (home / "in/trial.json").write_text(json.dumps(trial))
        with pytest.raises(SystemExit, match="登记 2 笔，重算 0 笔"):
            recheck.judge(home)
    else:  # 仓走进了没下分钟线的月份，那一段成交是补出来的，要红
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


# 四个合约，TWO 中途上市，GONE 中途下架。
LIVE = {"BTCUSDT": ("2024-04-20", "2024-05-12"), "1000PEPEUSDT": ("2024-04-20", "2024-05-12"), "TWOUSDT": ("2024-04-28 10:00", "2024-05-12"), "GONEUSDT": ("2024-04-20", "2024-05-03 09:00")}


@functools.cache
def four():
    files, dice = {}, np.random.default_rng(7)
    for coin, span in LIVE.items():
        when = pd.date_range(*span, freq="h", inclusive="left")
        for kind in ("klines", "markPriceKlines"):
            price = 100 * np.exp(np.cumsum(dice.normal(0, .001, len(when))))
            table = pd.DataFrame({0: when.as_unit("ms").astype("int64"), 1: price, 2: price * 1.01, 3: price * .99, 4: price * 1.001, 5: dice.uniform(1, 9, len(when)).round(3) + 9e11 * coin.startswith("1000")})
            for month in ("2024-04", "2024-05"):
                add_zip(files, f"futures/um/monthly/{kind}/{coin}/1h/{coin}-1h-{month}", table[when.strftime("%Y-%m") == month])
        for month in {f"{x:%Y-%m}" for x in when}:
            due = when[(when.hour % 8 == 0) & (when.strftime("%Y-%m") == month)]
            add_zip(files, f"futures/um/monthly/fundingRate/{coin}/{coin}-fundingRate-{month}", pd.DataFrame({0: due.as_unit("ms").astype("int64") + 3, 1: 8, 2: 1e-4}))
    return files


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """只下合约、标记价和资金费的小时线。"""
    monkeypatch.syspath_prepend("ops/research")
    monkeypatch.setattr(recheck, "MOST", 0)
    for name in ("in", "data"):
        (tmp_path / name).mkdir()
    (tmp_path / "in/Probe.py").write_text(PROBE)
    config = {"exchange": {"pair_whitelist": [f"{c[:-4]}/USDT:USDT" for c in LIVE]}}

    def fetch(files, broken="", **more):
        import screen
        monkeypatch.setattr(screen, "get", serve(files, broken))
        (tmp_path / "in/trial.json").write_text(json.dumps(dict(登记={"检验区间": ["2024-04-25", "2024-05-08"], **more}, 策略="Probe", 配置=config)))
        recheck.fetch(tmp_path)
    return fetch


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


def test_borrow_gap(tmp_path, monkeypatch):
    # 月包已经借来定步长，段外不补日包，也不能忽略已知的小时缺口。
    s, files = recheck.load(), bag({"2024-06": (.001, 24)})
    key, = files
    add_zip(files, key[5:-4], pd.read_csv(io.BytesIO(files[key]), compression="zip", header=None).drop(1))
    monkeypatch.setattr(s, "get", serve(files))
    with pytest.raises(SystemExit, match="SOLUSDT klines 1h 2024-06-01 01:00"):
        recheck.lot(s, tmp_path, "SOLUSDT", {})


@pytest.mark.parametrize("lost", [47, 48])
def test_borrow_boundary(desk, tmp_path, lost):
    # 四月末已读，五月只借十二小时。整日归档缺不能掩盖任一侧另缺的一小时。
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-"
    hours = pd.date_range("2024-04-29", periods=60, freq="h")
    t = pd.DataFrame({0: hours.as_unit("ms").astype("int64"), 1: 100, 2: 100, 3: 100, 4: 100, 5: 1.})
    t.loc[lost, 5] = 1.001
    if lost == 48: t = t.drop(range(24, 48))
    def check(part, end="2024-05-01"):
        add_zip(files, key+"04", part[part.index < 48])
        add_zip(files, key+"05", part[part.index >= 48])
        desk(files, 检验区间=["2024-04-29", end], 归档缺={"klines 1h 2024-04-30": "BTCUSDT"} if lost == 48 else {})
    check(t)
    assert json.loads((tmp_path / "data/spec.json").read_bytes())["0"]["BTC/USDT:USDT"]["amount"] == .001
    with pytest.raises(SystemExit, match=f"BTCUSDT klines 1h {hours[lost]:%Y-%m-%d %H:%M}"):
        check(t.drop(lost))
    if lost == 48: check(t.drop(lost), "2024-04-30")  # 30 日不在检验段，不跨段硬接。


def test_sizing_month(desk, tmp_path, monkeypatch):
    # 粗跑无仓，只补四月分钟线。五月日包补成 24 根有量，但缺了决定步长的最后一根。
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-"
    apr, may = (pd.read_csv(io.BytesIO(files["data/"+key+m+".zip"]), compression="zip") for m in ("04", "05"))
    may = may.head(48).copy()
    may.iloc[:, 5], may.iloc[24:47, 5], may.iloc[47, 5] = 1., 0., 1.001
    add_zip(files, key+"05", may.iloc[:47].drop(5))
    add_zip(files, key.replace("monthly","daily")+"05-01", may.iloc[:24])
    for k in ("klines", "markPriceKlines"):
        add_zip(files, key.replace("1h", "1m").replace("klines", k)+"04", apr)
    add_zip(files, key.replace("1h", "1m")+"05", may)
    monkeypatch.setattr(recheck, "held", lambda *args: [])
    with pytest.raises(SystemExit, match="BTCUSDT klines 1h 2024-05-02 23:00"):
        desk(files, 检验区间=["2024-04-30","2024-05-03"])
        recheck.minutes(tmp_path)


def test_excluded_edge(desk, tmp_path, monkeypatch):
    # BTC 仅第一段在池，第二段末日不参与排名或定量。五月借量若也缺零点仍须拦。
    import screen
    monkeypatch.setattr(screen, "TOP", 1)
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-"
    spans = [["2024-04-25","2024-04-29"],["2024-04-29","2024-05-01"]]
    apr, may = (pd.read_csv(io.BytesIO(files["data/"+key+m+".zip"]), compression="zip") for m in ("04", "05"))
    apr.iloc[:-48,5] = 2e12
    add_zip(files, key+"04", apr.iloc[:-1])
    desk(files, 检验区间=spans, 币池=True)
    data = json.loads((tmp_path / "data/spec.json").read_bytes())
    assert data["0"]["BTC/USDT:USDT"]["amount"] == .001 and "BTC/USDT:USDT" not in data["1"]
    add_zip(files, key+"05", may.iloc[1:])
    with pytest.raises(SystemExit, match="BTCUSDT klines 1h 2024-05-01 00:00"):
        desk(files, 检验区间=spans, 币池=True)


def test_borrow_declared(desk, monkeypatch):
    # 四月进池，五月仅借量。月初整日缺包已声明，末日若另缺一小时仍拦。
    import screen
    monkeypatch.setattr(screen, "TOP", 1)
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-"
    apr, may = (pd.read_csv(io.BytesIO(files["data/"+key+m+".zip"]), compression="zip") for m in ("04", "05"))
    apr.iloc[:, 5] = 2e12
    add_zip(files, key+"04", apr)
    add_zip(files, key+"05", may.iloc[24:59])
    add_zip(files, key.replace("1h","1m")+"05", may.iloc[:59])
    args = dict(币池=True, 检验区间=[["2024-04-25","2024-05-01"],["2024-05-01","2024-05-04"]], 归档缺={"klines 1h 2024-05-01":"BTCUSDT"})
    desk(files, **args)
    add_zip(files, key+"05", may.iloc[24:58])
    with pytest.raises(SystemExit, match="BTCUSDT klines 1h 2024-05-03 10:00"):
        desk(files, **args)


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


def test_pool(desk, tmp_path, monkeypatch):
    # 只留进过币池的，留下的合约标记价一格不变，名单和下载都跟着变少。去掉以后还太多，下完小时线就红。
    import screen
    desk(four())
    data = tmp_path / "data/0/futures"
    whole = data.rename(tmp_path / "全名单")
    assert {p.name.split("_")[0] + "USDT" for p in whole.glob("*-1h-mark.feather")} == set(LIVE)
    monkeypatch.setattr(screen, "TOP", 2)
    desk(four(), 币池=True)
    kept = json.loads((tmp_path / "data/spec.json").read_bytes())["0"]
    assert len([v for v in kept.values() if v["持有起点"] == "2024-04-26T00:00:00"]) == 2
    assert all(not v["持有起点"] for pair, v in kept.items() if pair.startswith("TWO/"))
    assert all(v["amount"] == .001 for v in kept.values())  # 1000PEPE 一小时成交上千亿个，数量步长照样认得准
    marks = list(data.glob("*-1h-mark.feather"))
    assert 2 <= len(kept) < len(LIVE) and {p.name.split("_")[0] for p in marks} == {pair.split("/")[0] for pair in kept}
    assert all(pd.read_feather(p).equals(pd.read_feather(whole / p.name)) for p in marks)
    monkeypatch.setattr(recheck, "HEAVY", 0)
    with pytest.raises(SystemExit, match="内存放不下"):
        desk(four(), 币池=True)


@pytest.mark.parametrize("stock,day,hour,blocked", [(True, 3, 12, False), (True, 1, 12, True), (False, 7, 12, False), (False, 3, 12, True), (False, 1, 0, True)])
def test_pool_hour(desk, tmp_path, monkeypatch, stock, day, hour, blocked):
    # 漏一小时大单，BTC 可能挤掉次日第一名。已排除或末日的量不再影响排名。
    import screen
    monkeypatch.setattr(screen, "TOP", 1)
    monkeypatch.setattr(screen, "SINCE", "2024-05-03")
    monkeypatch.setattr(screen, "STOCKS", {"BTC"} if stock else set())
    files, path = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05"
    hours = pd.date_range("2024-05-01", periods=7 * 24, freq="h")
    bars = pd.DataFrame({0: hours.as_unit("ms").astype("int64"), 1: 100, 2: 100, 3: 100, 4: 100, 5: 1})
    # 5 月 1 日零点的缺口只有接上前段才看得出。倒序登记，结果仍按原段号读。
    spans = [["2024-05-01", "2024-05-08"], ["2024-04-25", "2024-05-01"]]
    hit = (day - 1) * 24 + hour
    bars.loc[hit, 5] = 10**15
    add_zip(files, path, bars)
    desk(files, 币池=True, 检验区间=spans)
    assert ("BTC/USDT:USDT" in json.loads((tmp_path / "data/spec.json").read_bytes())["0"]) == blocked
    add_zip(files, path, bars.drop(hit))
    if blocked:
        with pytest.raises(SystemExit, match=f"BTCUSDT klines 1h 2024-05-{day:02} {hour:02}:00"):
            desk(files, 币池=True, 检验区间=spans)
    else:
        desk(files, 币池=True, 检验区间=spans)


@pytest.mark.parametrize("day,hour", [(7, 12), (1, 0)])
def test_lot_other_span(desk, tmp_path, monkeypatch, day, hour):
    # 第二段没入池，第一段仍用该月成交量定步长。先确认完整数据，再验证缺失、日包补回。
    import screen
    monkeypatch.setattr(screen, "TOP", 1)
    spans = [["2024-04-25","2024-05-01"],["2024-05-01","2024-05-08"]]
    files, path = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-"
    def bars(start, days, volume):
        hours = pd.date_range(start, periods=days*24, freq="h")
        return pd.DataFrame({0: hours.as_unit("ms").astype("int64"), 1: 100, 2: 100, 3: 100, 4: 100, 5: volume})
    def check():
        desk(files, 币池=True, 检验区间=spans)
        data = json.loads((tmp_path/"data/spec.json").read_bytes())
        assert data["0"]["BTC/USDT:USDT"]["amount"] == .001 and "BTC/USDT:USDT" not in data["1"]
    april = bars("2024-04-20", 11, 2e12)
    if day == 1:  # 第二段跨月，缺口在借用月份的首小时，单看月包查不出。
        spans = [["2024-04-25","2024-04-29"],["2024-04-29","2024-05-02"]]
        april.iloc[-48:, 5] = 1.
    add_zip(files, path+"04", april)
    may = bars("2024-05-01", 7, 1.)
    hit = (day - 1) * 24 + hour
    may.loc[hit,5] = 1.001
    add_zip(files, path+"05", may)
    check()
    add_zip(files, path+"05", may.drop(hit))
    with pytest.raises(SystemExit, match=f"BTCUSDT klines 1h 2024-05-{day:02} {hour:02}:00"):
        check()
    add_zip(files, path.replace("monthly","daily")+f"05-{day:02}", may[may.index//24 == day-1])
    check()


@pytest.mark.parametrize("borrow", [False, True])
def test_pool_edge(desk, monkeypatch, borrow):
    # 首日缺零点。只靠分钟成交能证明落选合约缺柱，借量时则靠上月末的小时线。
    import screen
    monkeypatch.setattr(screen, "TOP", 1)
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05"
    may = pd.read_csv(io.BytesIO(files["data/" + key + ".zip"]), compression="zip")
    add_zip(files, key, may.iloc[1:])
    if not borrow:
        may.iloc[0, 5] = 1e15
        add_zip(files, key.replace("1h", "1m"), may.head(1))
    span = ["2024-04-25", "2024-05-01"] if borrow else ["2024-05-01", "2024-05-08"]
    with pytest.raises(SystemExit, match="BTCUSDT klines 1h 2024-05-01 00:00"):
        desk(files, 币池=not borrow, 检验区间=span)


def test_pool_retained_opening(desk, monkeypatch, tmp_path):
    # 零点丢掉后次日第一换人，但第三日 BTC 仍能入池。没持仓的分批路径也须在排名时核首日。
    import screen
    monkeypatch.setattr(screen, "TOP", 1)
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05"
    may = pd.read_csv(io.BytesIO(files["data/" + key + ".zip"]), compression="zip")
    may.iloc[24, 5] = 1e15
    add_zip(files, key, may.iloc[1:])
    may.iloc[0, 5] = 0
    add_zip(files, key.replace("1h", "1m"), may.head(1))
    desk(files, 币池=True, 检验区间=["2024-05-01", "2024-05-04"])
    assert set(json.loads((tmp_path / "data/spec.json").read_bytes())["0"]) == {"BTC/USDT:USDT", "1000PEPE/USDT:USDT"}
    may.iloc[0, 5] = 1e15
    add_zip(files, key.replace("1h", "1m"), may.head(1))
    with pytest.raises(SystemExit, match="BTCUSDT klines 1h 2024-05-01 00:00"):
        desk(files, 币池=True, 检验区间=["2024-05-01", "2024-05-04"])


@pytest.mark.parametrize("daily", [False, True])
def test_pool_prior_trade(desk, monkeypatch, daily):
    # 1 日整天缺已声明，23:59 的分钟成交仍证明 2 日缺零点，即使 BTC 因此落选。
    import screen
    monkeypatch.setattr(screen, "TOP", 1)
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05"
    may = pd.read_csv(io.BytesIO(files["data/" + key + ".zip"]), compression="zip")
    add_zip(files, key, may.iloc[25:])
    may.iloc[23, 0] += 59 * 60000
    minutes = key.replace("1h", "1m")
    if daily:
        add_zip(files, minutes.replace("monthly", "daily") + "-01", may.iloc[[23]])
        add_zip(files, minutes, may.iloc[25:])
    else:
        add_zip(files, minutes, may.iloc[23:].drop(24))
    desk(files, 币池=True, 检验区间=["2024-05-02", "2024-05-04"])  # 段外的成交不能作证
    with pytest.raises(SystemExit, match="BTCUSDT klines 1h 2024-05-02 00:00"):
        desk(files, 币池=True, 检验区间=["2024-05-01", "2024-05-04"], 归档缺={"klines 1h 2024-05-01": "BTCUSDT"})


@pytest.mark.parametrize("split", [False, True])
def test_relisted(desk, split):
    # 旧合约末日零量，同名合约次日七点开市。原段拆开也须同判；分钟有量的缺小时照拦。
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05"
    bars = pd.read_csv(io.BytesIO(files["data/" + key + ".zip"]), compression="zip")
    bars.iloc[:24, 5] = 0.
    spans = [["2024-05-01","2024-05-02"],["2024-05-02","2024-05-05"]] if split else ["2024-05-01","2024-05-05"]
    add_zip(files, key, bars.drop(range(24, 31)))
    add_zip(files, key.replace("1h","1m"), bars.drop(range(24, 31)))
    desk(files, 检验区间=spans)
    # 再上市后的盘中缺柱，小时和分钟同时漏也不能靠当天别的成交放行。
    for frame in ("1h", "1m"):
        add_zip(files, key.replace("1h", frame), bars.drop([*range(24, 31), 36]))
    with pytest.raises(SystemExit, match="BTCUSDT klines 1h 2024-05-02 12:00"):
        desk(files, 检验区间=spans)
    for frame in ("1h", "1m"):
        add_zip(files, key.replace("1h", frame), bars.drop(range(24, 31)))
    add_zip(files, key.replace("monthly","daily").replace("1h","1m")+"-02", bars.iloc[24:25])
    with pytest.raises(SystemExit, match="BTCUSDT klines 1h 2024-05-02 00:00"):
        desk(files, 检验区间=spans)


@pytest.mark.parametrize("split", [False, True])
def test_join_declared(desk, split):
    # 5 月 1 日整天已声明，2 日缺零点不能随之豁免。
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05"
    add_zip(files, key, pd.read_csv(io.BytesIO(files["data/" + key + ".zip"]), compression="zip").iloc[25:])
    spans = [["2024-04-25", "2024-05-01"], ["2024-05-01", "2024-05-08"]]
    if split: spans[1:] = [["2024-05-01", "2024-05-02"], ["2024-05-02", "2024-05-08"]]
    with pytest.raises(SystemExit, match="BTCUSDT klines 1h 2024-05-02 00:00"):
        desk(files, 检验区间=spans, 归档缺={"klines 1h 2024-05-01": "BTCUSDT"})


@pytest.mark.parametrize("most,lost", [(0, 1), (600, 1), (0, 23), (600, 24)])
def test_minute_edge(home, monkeypatch, most, lost):
    # 小时线从一点开始，零点有实际分钟成交，两种下载方式都要发现。
    s, files = recheck.load(), dict(four())
    key = "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05"
    may = pd.read_csv(io.BytesIO(files["data/" + key + ".zip"]), compression="zip")
    if lost == 24: del files["data/" + key.replace("2024-05", "2024-04") + ".zip"]
    if lost == 23: may.iloc[23, 5] = 0  # 首日只余零量的一根，分钟线只有日包
    add_zip(files, key, may.iloc[lost:])
    for kind in ("klines", "markPriceKlines"):
        path = key.replace("1h", "1m").replace("klines", kind)
        if lost == 23:
            for d in range(3):
                add_zip(files, path.replace("monthly", "daily") + f"-0{d+1}", may.iloc[24*d:24*(d+1)])
        else:
            add_zip(files, path, may)
    trial = home / "in/trial.json"
    cfg = json.loads(trial.read_bytes())
    cfg["登记"]["检验区间"], cfg["配置"]["exchange"]["pair_whitelist"] = ["2024-05-01", "2024-05-04"], ["BTC/USDT:USDT"]
    trial.write_text(json.dumps(cfg))
    monkeypatch.setattr(recheck, "MOST", most)
    monkeypatch.setattr(recheck, "held", lambda *args: [])
    monkeypatch.setattr(s, "get", serve(files))
    with pytest.raises(SystemExit, match="klines 1h 2024-05-01" if lost == 24 else "BTCUSDT klines 1h 2024-05-01 00:00"):
        recheck.fetch(home)
        recheck.minutes(home)


@pytest.mark.parametrize("most", [0, 600])
@pytest.mark.parametrize("case,missing", [("首日", "02 00"), ("末日", "02 23"), ("日包", "01 00"), ("入池", "02 00")])
def test_minute_proof(home, monkeypatch, most, case, missing):
    # 两份月包都少同一小时。跨日成交能证明中间缺柱，日包也能补出月包漏掉的成交。
    files, key = dict(four()), "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-2024-05"
    may = pd.read_csv(io.BytesIO(files["data/" + key + ".zip"]), compression="zip").head(72)
    minutes = key.replace("1h", "1m")
    add_zip(files, key.replace("klines", "markPriceKlines").replace("1h", "1m"), may)
    trial = home / "in/trial.json"
    cfg = json.loads(trial.read_bytes())
    cfg["登记"]["检验区间"], cfg["配置"]["exchange"]["pair_whitelist"] = ["2024-05-01", "2024-05-04"], ["BTC/USDT:USDT"]
    if case == "日包":
        add_zip(files, key, may.iloc[1:])
        add_zip(files, minutes, may.iloc[1:])
        add_zip(files, minutes.replace("monthly", "daily") + "-01", may.head(24))
    else:
        start = case in ("首日", "入池")
        add_zip(files, key, may.iloc[25:] if start else may.iloc[:47])
        may.iloc[23, 0] += 59 * 60000
        if case == "入池":  # 留下的合约，前一天的成交只在日包里。
            cfg["登记"]["币池"] = True
            add_zip(files, minutes, may.iloc[25:])
            add_zip(files, minutes.replace("monthly", "daily") + "-01", may.iloc[[23]])
        else:
            add_zip(files, minutes, may.drop(24 if start else 47))
        cfg["登记"]["归档缺"] = {"klines 1h 2024-05-0" + ("1" if start else "3"): "BTCUSDT"}
    trial.write_text(json.dumps(cfg))
    monkeypatch.setattr(recheck, "MOST", most)
    monkeypatch.setattr(recheck, "held", lambda *args: [])
    monkeypatch.setattr(recheck.load(), "get", serve(files))
    with pytest.raises(SystemExit, match=f"BTCUSDT klines 1h 2024-05-{missing}:00"):
        recheck.fetch(home)
        recheck.minutes(home)


@pytest.mark.parametrize("most", [0, 600])
@pytest.mark.parametrize("price", [False, True])
def test_unheld_edge(home, monkeypatch, most, price):
    # 定量靠五月末，缺柱只由次日成交证明。定价靠六月末，四月持仓只取到五月，定量借八月。
    files, pair = {}, "BTC/USDT:USDT"
    end = "2024-07-01" if price else "2024-06-01"
    hours = pd.date_range("2024-04-30", end, freq="h", inclusive="left")
    t = pd.DataFrame({0: hours.as_unit("ms").astype("int64"), 1: 100., 2: 101., 3: 99., 4: 100., 5: 1.})
    hit = len(t) - (1 if price else 25)
    t.loc[hit, [2, 5]] = [101.01, 1.001]
    key = "futures/um/monthly/klines/BTCUSDT/1h/BTCUSDT-1h-"
    for month, part in t.groupby(hours.strftime("%Y-%m")):
        add_zip(files, key+month, part[part.index < hit])
        add_zip(files, key.replace("1h", "1m")+month, part if price else part[part.index != hit])
        for frame in ("1h", "1m"):
            add_zip(files, key.replace("klines", "markPriceKlines").replace("1h", frame)+month, part)
        add_zip(files, f"futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-{month}", pd.DataFrame({0: part[0].iloc[::8], 1: 8, 2: 1e-4}))
    trial = home / "in/trial.json"
    cfg = json.loads(trial.read_bytes())
    cfg["登记"]["检验区间"], cfg["配置"]["exchange"]["pair_whitelist"] = ["2024-04-30", end], [pair]
    if price:
        august = t.head(24).copy()
        august[0] = pd.date_range("2024-08-01", periods=24, freq="h").as_unit("ms").astype("int64")
        add_zip(files, key+"2024-08", august)
    else:
        cfg["登记"]["归档缺"] = {"klines 1h 2024-05-31": "BTCUSDT"}
    trial.write_text(json.dumps(cfg))
    monkeypatch.setattr(recheck, "MOST", most)
    monkeypatch.setattr(recheck, "held", lambda *a: [(pair, [pd.Period("2024-04")])] if price else [])
    monkeypatch.setattr(recheck.load(), "get", serve(files))
    with pytest.raises(SystemExit, match=f"BTCUSDT klines 1h {hours[hit]:%Y-%m-%d %H:%M}"):
        recheck.fetch(home)
        recheck.minutes(home)


@pytest.mark.parametrize("lost,word", [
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


@pytest.mark.parametrize("case", ["完整", "缺一根", "日包补齐", "日包补首尾", "中途上市下架", "两端零量"])
def test_hour(tmp_path, monkeypatch, case):
    monkeypatch.syspath_prepend("ops/research")
    import screen
    files, gaps = {}, set()
    hours = pd.date_range("2024-05-02", periods=24, freq="h")
    bars = pd.DataFrame({0: hours.as_unit("ms").astype("int64"), 1: 100, 2: 100, 3: 100, 4: 100, 5: 1})
    if case == "中途上市下架":
        bars = bars.iloc[5:19]
    if case == "两端零量":
        bars = bars.drop([4, 19])
        bars.loc[(bars.index < 5) | (bars.index > 18), 5] = 0
    month = bars.drop(12) if case in ("缺一根", "日包补齐") else bars
    if case == "日包补首尾":
        month = bars.iloc[3:16]
    add_zip(files, "futures/um/monthly/klines/XUSDT/1h/XUSDT-1h-2024-05", month)
    if case.startswith("日包"):  # 日包其它小时的量和月包不同，只填缺的那几格。
        daily = bars.copy()
        daily.loc[11, 5] = 2
        add_zip(files, "futures/um/daily/klines/XUSDT/1h/XUSDT-1h-2024-05-02", daily)
    monkeypatch.setattr(screen, "get", serve(files))

    def read():
        got = recheck.candles(screen, tmp_path, "futures/um/*/klines", "XUSDT", "1h", "2024-05-02", "2024-05-03", gaps)
        recheck.settle({}, gaps)
        return got

    if case == "两端零量":
        with pytest.raises(SystemExit, match="04:00"):
            read()
        assert len(gaps) == 2  # 有零成交柱仍是归档区间，不能推断相邻的缺柱也无成交。
    elif case == "缺一根":
        with pytest.raises(SystemExit, match="klines.*2024-05-02 12:00"):
            read()
        assert gaps == {("klines 1h 2024-05-02 12:00", "XUSDT")}
        with pytest.raises(SystemExit, match="12:00"):
            recheck.settle({"归档缺":{"klines 1h 2024-05-02 12:00":"XUSDT"}}, gaps)
    else:
        assert read()[[0, 5]].equals(bars[[0, 5]].reset_index(drop=True))
    if case in ("完整", "日包补首尾"):
        # 补到 23 点还有成交，次日整天没有包的判断须与完整月包一致。
        recheck.candles(screen, tmp_path, "futures/um/*/klines", "XUSDT", "1h", "2024-05-02", "2024-05-04", gaps)
        assert gaps == {("klines 1h 2024-05-03", "XUSDT")}


@pytest.mark.parametrize("lost", ["fundingRate", "markPriceKlines", "非交收"])
def test_hour_settlement(desk, lost):
    # 3 日 08 点后从四小时改为八小时，不能再索要 3 日 12 点的费率。2 日 12 点仍须有费率和同钟标记价。
    files = dict(four())
    hours = pd.date_range("2024-05-01", "2024-05-12", freq="h", inclusive="left")
    due = hours[(hours.hour % 8 == 0) | ((hours < "2024-05-03 08:00") & (hours.hour % 4 == 0))]
    if lost == "fundingRate":
        due = due.drop(pd.Timestamp("2024-05-02 12:00"))
    else:
        marks = hours.drop(pd.Timestamp("2024-05-02 11:00" if lost == "非交收" else "2024-05-02 12:00"))
        add_zip(files, "futures/um/monthly/markPriceKlines/BTCUSDT/1h/BTCUSDT-1h-2024-05",
                pd.DataFrame({0: marks.as_unit("ms").astype("int64"), 1: 100, 2: 100, 3: 100, 4: 100, 5: 0}))
    add_zip(files, "futures/um/monthly/fundingRate/BTCUSDT/BTCUSDT-fundingRate-2024-05",
            pd.DataFrame({0: due.as_unit("ms").astype("int64") + 3, 1: np.where(due <= "2024-05-03 08:00", 4, 8), 2: 1e-4}))
    if lost == "非交收":
        desk(files)
    else:
        with pytest.raises(SystemExit, match=f"{lost}.*2024-05-02 12:00"):
            desk(files)


@pytest.mark.parametrize("case,missing", [
    ("正常缩短", None), ("中途缩短", None), ("停牌再开", None), ("缺两期", "2024-05-02 12:00"), ("只有下架后", "2024-05-01 08:00"), ("整天缺包", None),
])
def test_hour_window(desk, case, missing):
    files, change, told = dict(four()), pd.Timestamp("2024-05-02 08:00"), {}
    hours = pd.date_range("2024-05-01", "2024-05-04", freq="h", inclusive="left")
    due = hours[(hours.hour % 8 == 0) | ((hours > change) & (hours.hour % 2 == 0))]
    if case == "缺两期":  # 已经在 10 点交收过，新档已生效。
        due = due.drop(pd.to_datetime(["2024-05-02 12:00", "2024-05-02 14:00"]))
    elif case == "中途缩短":  # 旧档 08 点后新档 14 点才生效。
        due = due.drop(pd.to_datetime(["2024-05-02 10:00", "2024-05-02 12:00"]))
    elif case == "停牌再开":
        quiet = pd.date_range("2024-05-01 12:00", "2024-05-02 06:00", freq="h")
        due = due.difference(quiet)
        live = hours[hours < "2024-05-03 09:00"]
        add_zip(files, "futures/um/monthly/klines/GONEUSDT/1h/GONEUSDT-1h-2024-05",
                pd.DataFrame({0: live.as_unit("ms").astype("int64"), 1: 100, 2: 100, 3: 100, 4: 100, 5: (~live.isin(quiet)).astype(int)}))
    elif case == "只有下架后":
        due = due[due > "2024-05-03 08:00"]
    elif case == "整天缺包":  # 旧登记缺整天，不再为同一天报包内缺交收。
        told = {"klines 1h 2024-05-02": "GONEUSDT"}
        due = due[due.day != 2]
        live = hours[(hours.day != 2) & (hours < "2024-05-03 09:00")]
        add_zip(files, "futures/um/monthly/klines/GONEUSDT/1h/GONEUSDT-1h-2024-05",
                pd.DataFrame({0: live.as_unit("ms").astype("int64"), 1: 100, 2: 100, 3: 100, 4: 100, 5: 1}))
    add_zip(files, "futures/um/monthly/fundingRate/GONEUSDT/GONEUSDT-fundingRate-2024-05",
            pd.DataFrame({0: due.as_unit("ms").astype("int64"), 1: np.where(due <= change, 8, 2), 2: 0.}))
    if missing:
        with pytest.raises(SystemExit, match=missing):
            desk(files)
    else:
        desk(files, 归档缺=told)


@pytest.mark.parametrize("which", ["对上", "错币", "错时刻", "缺标记价"])
def test_fee_exception_by_hour(which):
    when = "2026-06-24 04:00"
    what = ("markPriceKlines" if which == "缺标记价" else "fundingRate") + " 1h " + when
    row = {"归档缺": {what.replace("04:", "05:") if which == "错时刻" else what: "XUSDT" if which == "错币" else "ACEUSDT"}}
    if which == "对上":
        recheck.settle(row, {(what, "ACEUSDT")})
    else:
        with pytest.raises(SystemExit, match=when): recheck.settle(row, {(what, "ACEUSDT")})


def test_quiet_hour_with_actual_payment(desk):
    # 零成交时实际发生的交收仍须核标记价。
    files = dict(four())
    live = pd.date_range("2024-05-01", "2024-05-03 08:00", freq="h")
    moment = pd.Timestamp("2024-05-02 08:00")
    for kind, hours in [("klines", live), ("markPriceKlines", live.drop(moment))]:
        add_zip(files, f"futures/um/monthly/{kind}/GONEUSDT/1h/GONEUSDT-1h-2024-05",
                pd.DataFrame({0: hours.as_unit("ms").astype("int64"), 1: 100, 2: 100, 3: 100, 4: 100, 5: (hours != moment).astype(int)}))
    with pytest.raises(SystemExit, match="markPriceKlines.*2024-05-02 08:00"): desk(files)


def test_checksum(desk):
    with pytest.raises(ValueError, match="校验和不符"):
        desk(four(), broken="markPriceKlines")


def test_chance():
    parts = [["2025-01-01", "2025-02-19"]]
    days = pd.date_range("2025-01-01", periods=7, freq="7D")
    ret = np.arange(1, 8) / 100.
    split = days[:4].repeat(4) + pd.to_timedelta(np.tile(range(4), 4), unit="D")
    assert recheck.chance(split, ret[:4].repeat(4) / 4, parts) == recheck.chance(days[:4], ret[:4], parts) == 1.
    assert recheck.chance(days[:6], ret[:6], parts) == 1. > recheck.chance(days, ret, parts)


# 登记的数取自原独验的 4 笔。净额见 354a4e688fedcb208c07a04fb29841db39e6c77b:ops/research/R-FB01/结论.md，p 值按同一口径重算。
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


@pytest.mark.parametrize("absent,word", [("fundingRate", "资金费归档缺"), ("klines", "没有归档")])
def test_archive(home, monkeypatch, absent, word):
    import screen
    monkeypatch.setattr(screen, "get", archive(absent))
    with pytest.raises(SystemExit, match=word):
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


FAKE = '''"""假料，全场一个数，平时小，隔几天猛一下。"""
from screen import np, pd, flat, single
字 = "假真"


def 取数(hours, coins, get, folder):
    rows = [x.split(",") for x in get("https://fake.test/假料.csv", 起=f"{hours[0]:%F}").decode().split()]
    table = pd.Series({pd.Timestamp(a.replace("_", " ")): float(b) for a, b in rows}).loc[hours]
    return {"假": table, "真": pd.DataFrame({c: table for c in coins if c != "ETHUSDT"})}


def 实盘(hours, coins, get, kept):
    return None


SIG = {"假的": ("通用", 0, lambda p, n: flat(p, single(p.假) - 5))}
'''


@pytest.fixture
def screen_state(monkeypatch):
    monkeypatch.syspath_prepend("ops/research")
    import screen
    for k in ("KIND", "KEYS", "TEXT", "OWN", "SIG", "NAMES", "PARTS", "LINES"):
        monkeypatch.setattr(screen, k, getattr(screen, k))  # 接了料，测完还原


@pytest.fixture
def main(tmp_path, monkeypatch, screen_state):
    """假的主线：重算程序、出题脚本和不利价都是现在这份，料文件夹空着。重算程序从这里起，只看这里的料。"""
    root = tmp_path / "主线"
    for name in (".github/recheck.py", "ops/research/screen.py", "user_data/adverse.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_bytes(Path(name).read_bytes())
    (root / "ops/research/料").mkdir()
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
    assert (got := ask(monkeypatch, tmp_path, source, out="丙"))["料"] == "假" and got["料类"] == "假料"
    for wrong, word in ((source.replace('料类 = "假料"', '料类 = "假科"'), "料类 假科"), (source.replace('料类 = "假料"', '料类 = "../料/假料"'), "料类 "),
                        (source.replace('料类 = "假料"', '料类 = ""'), "认不出"), (source.replace('in "假"', 'in "坏"'), "认不出")):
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


def test_taker(tmp_path, monkeypatch, main):
    import screen
    config = {**CONFIG, "exchange": dict(name="binance", pair_whitelist=["ETH/USDT:USDT"])}
    ask(monkeypatch, tmp_path, PROBE + 'folder, name = "taker", "ETHUSDT-1h.feather"', "out", config=config, 检验区间=["2024-06-01", "2024-06-15"])
    monkeypatch.setattr(screen, "get", serve(steady()))
    for _ in range(2): recheck.fetch(tmp_path / "out")
    bars = pd.read_feather(tmp_path / "out/data/0/taker/ETHUSDT-1h.feather")
    assert list(bars) == ["date", "close", "quote", "buy"] and len(bars) == 336


def test_two_pulls(tmp_path, monkeypatch, main):
    """一类假料走完两个 PR。头一个只有料文件，没有新独验，不重算。合进主线后，第二个带登记和策略：取数、回测、判都真跑，写错退 1；没先合料文件、类名写错，备题那步就退 1。"""
    import screen
    (tmp_path / "假料.py").write_text(FAKE)  # 本机的料文件，策略由它生成
    screen.wear(tmp_path / "假料.py")
    screen.write(tmp_path, spec := ("假的顺", 1, 0, 0, 1, 0, 0))
    source, config = (tmp_path / f"{screen.name(spec)}.py").read_text(), {**CONFIG, "exchange": dict(name="binance", pair_whitelist=["BTC/USDT:USDT", "ETH/USDT:USDT"]), "max_open_trades": 2}
    prepare = lambda text, out: ask(monkeypatch, tmp_path, text, out, f"{screen.name(spec)}.py", config, 检验区间=["2024-06-01", "2024-06-15"], p值=0, 笔数=1)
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
    assert done.returncode == 1 and "登记 p 值 0，" in done.stderr and int(re.search(r"重算：(\d+) 笔", done.stdout)[1]) >= 4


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


BID_ROW = dict(委托="DeepBid", 策略文件="user_data/DeepBid.py", 登记Issue=497, 策略提交="0"*40,
               开发区间=[["2020-01-01","2021-12-01"]],
               检验区间=[["2021-12-01","2022-09-01"],["2023-02-01","2025-01-01"]],
               剔除每月首日=True, 剔除日期=["2024-08-12"], 计分日数=941, 误判份额=.0125)


def test_bid_dates_and_time_gate(tmp_path, monkeypatch):
    parts = recheck.bid_ranges(BID_ROW)
    assert len(parts)==32 and sum(map(len,parts.values()))==33
    assert parts["2024-08"]==[["2024-08-02","2024-08-12"],["2024-08-13","2024-09-01"]]
    assert not any("2022-09"<=m<="2023-01" for m in parts)
    for changes in (dict(剔除日期=[]),dict(计分日数=942),dict(剔除每月首日=False),dict(误判份额=.05),
                    dict(检验区间=[["2023-01-01","2025-01-01"]]),dict(让开="LUNA")):
        with pytest.raises(SystemExit,match="DeepBid"):
            recheck.bid_ranges(BID_ROW|changes)
    monkeypatch.setattr(recheck,"datetime",type("Clock",(),{"now":lambda tz:pd.Timestamp("2026-12-31 23:59",tz=tz)}))
    with pytest.raises(SystemExit,match="不早于"):
        recheck.fetch_bid(None,tmp_path,BID_ROW)


def test_bid_max_five_then_cancel_until_next_hour():
    t = pd.date_range("2024-04-02",periods=500,freq="min",tz="UTC")
    def ticket(post,when,rank,until):
        return t[post],t[when],rank,str(rank),dict(at=t[when],out=t[until],rank=rank)
    queue = [ticket(0,10,i,15 if i==0 else 170) for i in reversed(range(5))]
    queue += [ticket(0,16,5,200),ticket(60,65,1,250),ticket(60,70,5,220),ticket(120,180,6,200)]
    assert [r["rank"] for r in recheck.bid_clear(queue)]==[0,1,2,3,4,5]


def test_bid_daily_not_trade_or_exit_day():
    from decimal import Decimal
    t = pd.date_range("2024-04-02 23:50",periods=22,freq="D",tz="UTC")
    def trade(when, net):
        return {"at":when,"out":when+pd.Timedelta(hours=4),"net":Decimal(str(net))}
    assert recheck.bid_stats([trade(t[0], i) for i in range(40)]) == (1,None,None,None)
    assert recheck.bid_stats([trade(day,1+i%2) for i,day in enumerate(t[:19])]) == (19,None,None,None)
    assert not recheck.bid_stats([trade(day,10 if i<5 else -.1) for i,day in enumerate(t)])[-1]
    assert recheck.bid_stats([trade(day,1+i%2) for i,day in enumerate(t[:20])])[-1]


def bid_archive(planted):
    """每个交易日随机挂单小时和穿价分钟，五分钟收盘价恒定，只有植入组在四小时后系统性反弹。"""
    files = {}
    def stamps(t):
        return t.as_unit("ms").asi8
    h = pd.date_range("2024-03-01","2024-04-01",freq="h",inclusive="left",tz="UTC")
    month = "futures/um/monthly/"
    add_zip(files,month+"klines/SOLUSDT/1h/SOLUSDT-1h-2024-03", pd.DataFrame({0:stamps(h),**{k:1 for k in range(1,8)}}))
    t = pd.date_range("2024-04-01","2024-05-01",freq="min",inclusive="left",tz="UTC")
    bars = pd.DataFrame({0:stamps(t),1:100.,2:100.,3:100.,4:100.,5:1.})
    add_zip(files,month+"markPriceKlines/SOLUSDT/1m/SOLUSDT-1m-2024-04",bars)
    rng = np.random.default_rng(497)
    points = 1440*np.arange(30)+rng.integers(1,19,30)*60+rng.integers(0,12,30)*5
    bars.loc[points,3] = 99.9
    bars.loc[points+240,[1,2,3,4]] = (100+rng.uniform(0,.44,30)+2*planted)[:,None]*np.ones((30,4))
    bars.at[len(t)-10,3] = 80.  # 事先禁止跨月，离月末不足五小时的订单不应挂出
    absent = (t.day==5)
    add_zip(files,month+"klines/SOLUSDT/1m/SOLUSDT-1m-2024-04",bars.loc[~absent])
    add_zip(files,"futures/um/daily/klines/SOLUSDT/1m/SOLUSDT-1m-2024-04-05",bars.loc[absent])
    add_zip(files,month+"fundingRate/SOLUSDT/SOLUSDT-fundingRate-2024-04",pd.DataFrame({0:stamps(t[::480]),1:8,2:0.}))
    return serve(files)


@pytest.mark.parametrize("planted",[True,False])
@pytest.mark.parametrize("clustered",[False,True])
def test_bid_full_offline_trial(tmp_path, monkeypatch, planted, clustered):
    # 先从登记提交读同一份挂价文件。后续只用假时钟和假归档，不接触正式检验输入。
    home, book = tmp_path/"out", tmp_path/"book.json"
    registration = BID_ROW|dict(聚集检验=True) if clustered else BID_ROW
    trial = {"独验":{"DeepBid":["2027-01-01","样例",planted]},"独验登记":{"DeepBid":registration}}
    book.write_text(json.dumps(trial))
    with monkeypatch.context() as mock:
        mock.setattr(recheck,"LEDGER",book)
        mock.setattr(recheck,"git",lambda what,*rest: b"user_data/DeepBid.py\0" if what=="ls-tree"
                     else Path(recheck.BID).read_bytes() if rest[-1].endswith("DeepBid.py") else json.dumps(CONFIG).encode())
        mock.setattr(recheck.subprocess,"run",lambda *a,**k:subprocess.CompletedProcess(a,0))
        recheck.prepare("DeepBid",home)
        mock.setattr(recheck,"git",lambda what,*rest:b"user_data/DeepBid.py\0" if what=="ls-tree"
                     else b"# changed" if rest[-1].endswith("DeepBid.py") else json.dumps(CONFIG).encode())
        with pytest.raises(SystemExit,match="主线共用"):
            recheck.prepare("DeepBid",tmp_path/"bad")
    s = recheck.load()
    monkeypatch.setattr(s,"get",bid_archive(planted))
    monkeypatch.setattr(recheck,"datetime",type("Clock",(),{"now":lambda tz:pd.Timestamp("2027-01-01",tz=tz)}))
    monkeypatch.setattr(recheck,"bid_ranges",lambda row:{"2024-04":[["2024-04-02","2024-05-01"]]})
    recheck.fetch(home)
    recheck.run(home,True)
    recheck.minutes(home)
    recheck.run(home)
    record = home/"in/trial.json"
    row = json.loads(record.read_bytes())
    hits, queue = recheck.bid_events(home,row,True)
    days,net,p,passed = recheck.bid_stats(list(recheck.bid_clear(queue)))
    assert days==len(hits)==29 and passed==planted
    assert (p<=.0125)==planted
    result = recheck.bid_result(home,row)
    if clustered:
        # 原模拟信号仍能识别，但 29 日连在一起，只能证明程序能跑。
        assert result["连续组数"] == 1 and result["结论"] == "未判定" and "净额" not in result
        with pytest.raises(SystemExit,match="未判定"):
            recheck.judge(home)
    else:
        row["登记"].update(笔数=29,净额=net,p值=p,输入摘要=result["输入摘要"])
        record.write_text(json.dumps(row))
        assert recheck.judge(home)==(days,net,p,passed)
        row["登记"]["净额"] += .00001
        record.write_text(json.dumps(row))
        with pytest.raises(SystemExit,match="登记净额"):
            recheck.judge(home)
    (home/"res/bids.json").write_text(json.dumps(hits[1:]))
    with pytest.raises(SystemExit,match="成交与重算不符"):
        recheck.judge(home)


@pytest.mark.parametrize("days", [19, 20, 29])
@pytest.mark.parametrize("clustered",[False,True])
def test_bid_first_run_is_locked_to_one_input(tmp_path, monkeypatch, days, clustered):
    from user_data import adverse
    home, registration = tmp_path/"attempt", tmp_path/"registered.json"
    row = BID_ROW|dict(写的人="大将军",判的人="军师")
    if clustered:
        row["聚集检验"] = True
    registration.write_text(json.dumps(row))
    ledger = tmp_path/"book.json"
    ledger.write_text(json.dumps({"独验":{},"独验登记":{}}))
    def git(cmd,*args):
        if cmd=="diff": return b""
        return str(tmp_path/".git").encode() if args[-1]=="--git-common-dir" else row["策略提交"].encode()
    monkeypatch.setattr(recheck,"git",git)
    monkeypatch.setattr(recheck,"LEDGER",str(ledger))
    monkeypatch.setattr(recheck,"datetime",type("Clock",(),{"now":lambda tz:pd.Timestamp("2027-01-01",tz=tz)}))
    end = str(pd.Timestamp("2024-04-02").date()+pd.Timedelta(days=days))
    monkeypatch.setattr(recheck,"bid_ranges",lambda row:{"2024-04":[["2024-04-02",end]]})
    s = recheck.load()
    get = bid_archive(True)
    def incomplete(url):
        if "markPriceKlines" in url: raise OSError("未取齐标记")
        return get(url)
    monkeypatch.setattr(s,"get",incomplete)
    with pytest.raises(OSError,match="未取齐"):
        recheck.first_bid(registration,home)
    assert not (home/"回执.json").exists()
    with pytest.raises(SystemExit,match="已经启动"):
        recheck.first_bid(registration,tmp_path/"other")
    def finish(url):
        assert "/1h/" not in url  # 第一轮已经核过月榜，未出成绩的同一份可补原件。
        return get(url)
    monkeypatch.setattr(s,"get",finish)
    def no_score(*args,**kwargs):
        pytest.fail("样本不足，禁止计算收益")
    if days < 20 or clustered:
        monkeypatch.setattr(adverse,"limit_trade",no_score)
        monkeypatch.setattr(recheck,"bid_stats",no_score)
    done = recheck.first_bid(registration,home)
    result = done["结果"]
    if days < 20:
        assert result == dict(成交日=days,结论="未判定",输入摘要=result["输入摘要"])
        with pytest.raises(SystemExit,match="未判定"):
            recheck.judge(home)
    elif clustered:
        assert result["成交日"]==days and result["连续组数"]==1 and result["结论"]=="未判定"
        assert not {"净额","通过","p值","附加p值"} & result.keys()
    else:
        assert result["笔数"] == result["成交日"] == days and result["通过"]
    monkeypatch.setattr(recheck,"bid_result",lambda *x:pytest.fail("不得再计分"))
    assert recheck.first_bid(registration,home)==done


@pytest.mark.parametrize("extra",[{},dict(聚集检验=False)])
def test_bid_full_calendar_requires_cluster_check(tmp_path,monkeypatch,extra):
    # 保留登记的完整日历，只模拟一组连续的入场时刻。省略或关闭聚集检验都不能计分。
    dates = pd.date_range("2024-04-02",periods=29,tz="UTC")
    def events(*args,times_only=False):
        assert times_only
        return [],[(d,d,0,"A",dict(at=d,out=d+pd.Timedelta(hours=4))) for d in dates]
    monkeypatch.setattr(recheck,"bid_events",events)
    (tmp_path/"res").mkdir()
    (tmp_path/"res/bids.json").write_text("[]")
    trial = dict(题号="DeepBid",登记=BID_ROW|extra)
    result = recheck.bid_result(tmp_path,trial)
    assert result["成交日"]==29 and result["连续组数"]==1 and result["结论"]=="未判定"
    assert not {"净额","通过","p值","附加p值"} & result.keys()
    with pytest.raises(SystemExit,match="未判定"):
        recheck.judge_bid(tmp_path,trial)


def test_bid_cluster_right_tail_includes_ties():
    daily = [1.,2.]*12
    observed = recheck.bid_stat(np.array([daily]))[0]
    ref = np.zeros(19999)
    ref[:159] = observed
    assert recheck.bid_cluster_p([ref],daily)==.008
    ref[159] = observed
    assert recheck.bid_cluster_p([np.zeros_like(ref),ref],daily)==.00805


def test_bid_clustered_days_are_not_independent(tmp_path,monkeypatch):
    from decimal import Decimal
    # 只造入场时刻，24 日 8 组。强信号能过统计量，但相同日历识别不了真夏普 1.5。
    t = pd.date_range("2030-01-01",periods=32,tz="UTC")
    times = [(d,d,0,"A",dict(at=d,out=d+pd.Timedelta(hours=4))) for i,d in enumerate(t) if i%4!=3]
    sizes = recheck.bid_groups(recheck.bid_clear(times))
    assert sizes==(3,)*8
    refs,hits,lower = recheck.bid_reference(sizes)
    assert hits==0 and lower==0
    daily = [Decimal("0.02")+Decimal(i%5)/1000 for i in range(24)]
    assert recheck.bid_cluster_p(refs,daily)<=.008
    def events(*args,times_only):
        assert times_only
        return [],times
    monkeypatch.setattr(recheck,"bid_events",events)
    (tmp_path/"res").mkdir()
    (tmp_path/"res/bids.json").write_text("[]")
    result = recheck.bid_result(tmp_path,{})
    assert result["结论"]=="未判定" and result["检出次数"]==0 and "净额" not in result


@pytest.mark.parametrize("shift",[0,.16,.5])
def test_bid_independent_days_and_cluster_check(tmp_path,monkeypatch,shift):
    from decimal import Decimal
    # 仅造首穿和退出。240 个不连续日期，截距从零到仅原检验通过，再到两关都通过。
    dates = pd.date_range("2030-01-01",periods=240,freq="2D",tz="UTC")
    def events(*args,times_only=False):
        trades = []
        for i,d in enumerate(dates):
            row = dict(at=d,out=d+pd.Timedelta(hours=4))
            if not times_only:
                value = Decimal(str(shift))+(-1)**i
                row.update(net=value,original=value)
            trades.append((d,d,0,"A",row))
        return [],trades
    monkeypatch.setattr(recheck,"bid_events",events)
    (tmp_path/"res").mkdir()
    (tmp_path/"res/bids.json").write_text("[]")
    trial = dict(题号="DeepBid",判过=shift>.16,登记=BID_ROW.copy())
    result = recheck.bid_result(tmp_path,trial)
    assert result["连续组数"]==240 and result["检出次数"]==35296 and result["检出下界"]>=.30
    assert (result["p值"]<=.0125)==(shift>0)
    assert (result["附加p值"]<=.008)==result["通过"]==(shift>.16)
    trial["登记"].update(result)
    assert recheck.judge_bid(tmp_path,trial)==(240,result["净额"],result["p值"],result["通过"])
    trial["登记"]["净额"] += .00001
    with pytest.raises(SystemExit,match="登记净额"):
        recheck.judge_bid(tmp_path,trial)
    trial["登记"].update(result)
    trial["登记"]["附加p值"] += .00005
    with pytest.raises(SystemExit,match="附加 p"):
        recheck.judge_bid(tmp_path,trial)


def test_bid_delisting_does_not_erase_a_trade():
    from user_data.adverse import limit_trade
    t = pd.date_range("2022-05-12 15:00",periods=30,freq="min",tz="UTC")
    x = pd.DataFrame(dict(open=100., low=100., volume=1., mark=100., mark_low=100., rate=0.),index=t)
    x.at[t[0],"low"]=99.9
    def queue():
        tr = limit_trade(x,t[0],100,75,delivery=True)
        return [(t[0],t[0],1,"LUNAUSDT",tr)]
    with pytest.raises(SystemExit,match="未判定"):
        list(recheck.bid_clear(queue()))
    x.loc[t[10],["mark_low","low"]] = [75.,74.]
    assert list(recheck.bid_clear(queue()))[0]["exit"]==74
    assert recheck.bid_bounds("LUNAUSDT","2022-06")[1] < pd.Timestamp("2022-06-01",tz="UTC")


def test_bid_public_funding_receipt(monkeypatch, tmp_path):
    import threading, time
    monkeypatch.setattr(time,"sleep",lambda *args:None)
    t = pd.date_range("2024-04-01","2024-05-01",freq="4h",inclusive="left",tz="UTC")
    rows = [dict(symbol="SOLUSDT",fundingRate="0.00003",fundingTime=int(d.timestamp()*1000)) for d in t]
    s = recheck.load()
    def fake(url):
        if "prefix=" in url: return b""
        assert "symbol=SOLUSDT" in url and "endTime=1714521599999" in url
        return json.dumps(rows).encode()
    monkeypatch.setattr(s,"get",fake)
    def get():
        return recheck.bid_rates(s,tmp_path,"SOLUSDT","2024-04",threading.Lock())
    assert get()[1].eq(4).all()
    rows.pop(5)
    with pytest.raises(SystemExit,match="缺时刻"):
        get()


def fake_market(tmp_path, closes, rates, name="A", segment=0, since="2025-01-01"):
    start = pd.Timestamp(since, tz="UTC")
    hours = pd.date_range(start, periods=len(closes)*24, freq="h")
    folder = tmp_path / "data" / str(segment) / "futures"
    folder.mkdir(exist_ok=True, parents=True)
    path = folder / f"{name}_USDT_USDT-1h-mark.feather"
    marks = pd.DataFrame(dict(date=hours, open=np.repeat([100., *closes[:-1]], 24), close=np.repeat(closes, 24)))
    marks.to_feather(path)
    marks.assign(volume=1.).to_feather(folder / f"{name}_USDT_USDT-1h-futures.feather")
    pd.DataFrame(dict(date=hours[::8], open=np.repeat(rates, 3))).to_feather(folder / f"{name}_USDT_USDT-1h-funding_rate.feather")
    return path


def test_daily_settlement(tmp_path):
    # 23:00 进，第二天结算三次，第三天 00:00 平，再扣一次。净额按实际数量复原。
    mark = fake_market(tmp_path, [110., 115., 122.], [0., .001, .002])
    trades = pd.DataFrame([dict(pair="A/USDT:USDT", a="2025-01-01 23:00", out="2025-01-03 00:00",
                                side=-1, q=2., entry=101., exit=116., funding=1.12, net=-29.097)])
    args = (tmp_path, 0, ["2025-01-01", "2025-01-04"], trades, {"A/USDT:USDT"}, 1)
    daily, held = recheck.marked(*args)
    assert daily.to_numpy()*101 == pytest.approx([-9-.0505, -5+.33, -1+.23-.058])
    assert daily.sum()*202 == pytest.approx(trades.net.iloc[0])
    assert held.to_numpy()*100 == pytest.approx([10, 5-.33, 7-.69])
    bars = pd.read_feather(mark)
    bars.drop(index=23).to_feather(mark)
    with pytest.raises(SystemExit, match="日末"):
        recheck.marked(*args)


def test_holding_is_not_an_edge(tmp_path):
    # 一笔从首日持有到段末。旧判法只记最后一天。每天盯市后，持续上涨仍要赢过持有。
    moves = np.tile([1., 2., 1.], 28)
    end = 100 + moves.sum()
    fake_market(tmp_path, 100 + moves.cumsum(), np.zeros(len(moves)))
    parts = [["2025-01-01", "2025-03-26"]]
    table = pd.DataFrame([dict(pair="A/USDT:USDT", a="2025-01-01 00:00", out="2025-03-25 23:59",
                               segment=0, side=1, q=1., entry=100., exit=end, funding=0., net=end-100-.0005*(end+100))])
    pair = "A/USDT:USDT"
    daily, _ = recheck.marked(tmp_path, 0, parts[0], table, {pair}, 1)
    assert recheck.chance(daily.index, daily.values, parts) < .0125
    assert recheck.market_chance(tmp_path, table, parts, {"0": {pair: {}}}, 1, set()) == 1.
    # 对照还包括事前名单里未成交的币。总额与一个槽位等大，不能用事后选中的赢家当作整个基准。
    fake_market(tmp_path, np.full(len(moves), 100.), np.zeros(len(moves)), "B")
    assert recheck.market_chance(tmp_path, table, parts, {"0": {pair: {}, "B/USDT:USDT": {}}}, 1, set()) < .0125


@pytest.mark.parametrize("key,rev,legacy", [
    ("Sample", "1"*40, False), ("Sample", recheck.PAST["D-01"], False),
    ("D-01", recheck.PAST["D-01"], True), ("D-01", "1"*40, False),
])
def test_judge_repeated_long(tmp_path, monkeypatch, key, rev, legacy):
    pair = "A/USDT:USDT"
    prices = np.arange(100., 185.)
    fake_market(tmp_path, prices[1:], np.zeros(84))
    trial = {"题号": key, "策略": "Sample", "配置": {"max_open_trades": 1}, "判过": True,
             "登记": {"检验区间": ["2025-01-01", "2025-03-26"], "误判份额": .0125, "策略提交": rev}}
    (tmp_path/"in").mkdir()
    (tmp_path/"in/trial.json").write_text(json.dumps(trial))
    (tmp_path/"data/spec.json").write_text(json.dumps({"0": {pair: {"price": 1}}}))
    result = tmp_path/"res/0/backtest_results"
    result.mkdir(parents=True)
    (result/"fake.zip").touch()
    trades = pd.DataFrame([dict(pair=pair, side=1, q=1, entry=prices[i], exit=prices[i+7],
                                a=d, out=d+pd.Timedelta(days=7, minutes=-1), funding=0.,
                                net=7-.0005*(prices[i]+prices[i+7]))
                           for i, d in zip(range(0, 84, 7), pd.date_range("2025-01-01", periods=12, freq="7D"))])
    monkeypatch.setattr(recheck, "held", lambda *_: [(pair, None)])
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout=trades.to_csv(index=False)))
    got = []
    monkeypatch.setattr(recheck, "compare", lambda trial, count, net, p: got.append(p) or [])
    recheck.judge(tmp_path)
    assert (got[0] <= .0125) == legacy
    if legacy: assert got[0] == pytest.approx(8.43637768e-10)


def test_same_capital_with_unlimited_slots(tmp_path):
    pair = "A/USDT:USDT"
    parts = [["2025-01-01", "2025-03-26"]]
    moves = np.tile([1., 2., 1.], 28)
    end = 100 + moves.sum()
    fake_market(tmp_path, 100 + moves.cumsum(), np.zeros(84))
    table = pd.DataFrame([dict(pair=pair, a="2025-01-01 00:00", out="2025-03-25 23:59",
                               segment=0, side=1, q=1., entry=100., exit=end, funding=0., net=end-100-.0005*(end+100))])
    names = {pair: {}}
    for i in range(24):
        fake_market(tmp_path, 100 + moves.cumsum()/4, np.zeros(84), f"B{i}")
        names[f"B{i}/USDT:USDT"] = {}
    p = [recheck.market_chance(tmp_path, table, parts, {"0": names}, n, set()) for n in [1, -1, 25]]
    assert p[0] == p[1] == p[2] < .0125


@pytest.mark.parametrize("owned", [False, True])
def test_halt_after_last_trade(tmp_path, owned):
    mark = fake_market(tmp_path, [110., 70., 900., 1000.], [0., 0., .5, .7])
    path = mark.with_name("A_USDT_USDT-1h-futures.feather")
    bars = pd.read_feather(path)
    bars.loc[34:, "volume"] = 0
    bars.to_feather(path)
    pd.read_feather(mark).drop(index=range(48, 72)).to_feather(mark)
    fake_market(tmp_path, [100.]*4, [0.]*4, "B")
    pair = "A/USDT:USDT" if owned else "B/USDT:USDT"
    exit_price = 70. if owned else 100.
    trades = pd.DataFrame([dict(pair=pair, a="2025-01-01 00:00", out="2025-01-02 09:20",
                                side=1, q=1., entry=100., exit=exit_price,
                                net=exit_price-100-.0005*(100+exit_price))])
    daily, held = recheck.marked(tmp_path, 0, ["2025-01-01", "2025-01-05"], trades, {"A/USDT:USDT", "B/USDT:USDT"}, -1)
    assert held.to_numpy() == pytest.approx([.05, -.2, 0., 0.])
    assert daily.sum() == pytest.approx(trades.net.iloc[0]/100)


def test_capital_does_not_borrow_future_size(tmp_path):
    fake_market(tmp_path, [110., 120.], [0., 0.])
    fake_market(tmp_path, [100., 90.], [0., 0.], "B")
    # 后一天新开九倍的仓，不能把第一天的收益除十。第二天同时在手的两笔按本金合计。
    trades = pd.DataFrame([
        dict(pair="A/USDT:USDT", a="2025-01-01", out="2025-01-02 23:59", q=1, side=1, entry=100., exit=120., net=19.89),
        dict(pair="B/USDT:USDT", a="2025-01-02", out="2025-01-02 22:00", q=9, side=1, entry=100., exit=90., net=-90.855)])
    daily, held = recheck.marked(tmp_path, 0, ["2025-01-01", "2025-01-03"], trades, set(trades.pair), -1)
    assert daily.to_numpy() == pytest.approx([9.95/100, (9.94-90.855)/1000])
    assert held.to_numpy() == pytest.approx([.05, 0.])


def test_idle_segment_still_charges_holding(tmp_path):
    # 第一段只买赢家，第二段空仓错过普涨。漏掉整段的持有涨幅会误过。
    parts = [["2025-01-01", "2025-03-26"], ["2025-04-01", "2025-06-24"]]
    move = np.tile([1., 2., 1.], 28).cumsum()
    for name in "AB":
        fake_market(tmp_path, 100+move*(name == "A"), np.zeros(84), name)
        fake_market(tmp_path, 100+move, np.zeros(84), name, 1, parts[1][0])
    pair = "A/USDT:USDT"
    table = pd.DataFrame([dict(pair=pair, a="2025-01-01", out="2025-03-25 23:59",
                               segment=0, side=1, q=1., entry=100., exit=212., net=111.844)])
    spec = {"0": {pair: {}, "B/USDT:USDT": {}}, "1": {pair: {}, "B/USDT:USDT": {}}}
    assert recheck.market_chance(tmp_path, table, parts, spec, -1, set()) > .0125
