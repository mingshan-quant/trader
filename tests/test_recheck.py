"""原生缺口：GitHub 不核对台账里的数是不是真算得出来。这里用假归档把取、跑、判走一遍，再逐项改错登记，看报在哪一项。不联网。
分钟行情只有 2024-04-26 和 2024-07-22 两个 UTC 日，两笔的净额和 test_adverse.py 的头两行相同。"""
import hashlib, importlib.util, io, json, re, subprocess, sys, zipfile, pytest
import pandas as pd
from pathlib import Path

HERE, PROGRAM = Path(__file__).parent, Path(".github/recheck.py").resolve()
spec = importlib.util.spec_from_file_location("recheck", PROGRAM)
recheck = importlib.util.module_from_spec(spec)
spec.loader.exec_module(recheck)
PROBE = """from freqtrade.strategy import IStrategy
class Probe(IStrategy):
    timeframe, can_short, stoploss, minimal_roi = "1h", True, -0.05, {}
    def populate_indicators(self, bars, metadata):
        return bars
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

    def get(url):
        if found := re.search("prefix=([^&]*)", url):
            return "".join(f"<Key>{k}</Key>" for k in files if k.startswith(found[1])).encode()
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


def test_whole(home, monkeypatch):
    import screen
    monkeypatch.setattr(screen, "get", archive())
    recheck.fetch(home)
    assert json.loads((home / "data/spec.json").read_bytes())["0"] == {"AAVE/USDT:USDT": {"price": {"2024-04": .01}, "amount": .1}}
    subprocess.run([sys.executable, "-B", PROGRAM, "跑", home], check=True)
    # 先登记错的 p 值 0，要红，再照重算的数改对，要绿。
    text = subprocess.run([sys.executable, "-B", PROGRAM, "判", home], capture_output=True, text=True)
    p = float(re.search(r"2 笔，不利价净额 0\.2018398\d，p 值 ([0-9.]+)\n", text.stdout)[1])
    assert text.returncode == 1 and "登记 p 值 0，" in text.stderr and "登记净额" not in text.stderr and .2 < p < .4
    trial = json.loads((home / "in/trial.json").read_bytes())
    trial["登记"]["p值"] = p
    (home / "in/trial.json").write_text(json.dumps(trial))
    subprocess.run([sys.executable, "-B", PROGRAM, "判", home], check=True)


# 登记的数照 FailedBounce 独验那 4 笔：净额见 ops/research/R-FB01/结论.md，p 值是照同一口径重算的。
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
    ({}, PROBE + "# k.feather", "新料"),
])
def test_prepare(tmp_path, monkeypatch, change, source, word):
    book = tmp_path / "book.json"
    book.write_text(json.dumps({"独验": {}, "独验登记": {"A": {**ROW, **change}}}))
    monkeypatch.setattr(recheck, "LEDGER", book)
    monkeypatch.setattr(recheck, "git", lambda what, *rest: b"Probe.py\0" if what == "ls-tree" else source.encode() if rest[-1].endswith(":Probe.py") else b"{}")
    monkeypatch.setattr(recheck.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0))
    with pytest.raises(SystemExit, match=word):
        recheck.prepare("A", tmp_path / "out")


def test_chance():
    # 四天，头一天平两笔合成一个数，后两天没有平仓记 0：0.03、-0.01、0、0，均值 0.005，标准差 0.015，t 是 0.6667。
    p = recheck.chance(["2025-01-01 03:00Z", "2025-01-01 23:59Z", "2025-02-01 00:00Z"], [.01, .02, -.01], [["2025-01-01", "2025-01-02"], ["2025-02-01", "2025-02-04"]])
    assert p == pytest.approx(.252493, abs=1e-6)


def test_workflow():
    # 令牌只读、不交给任何执行代码的步骤，策略断网执行，机器只用 GitHub 托管的。
    text = Path(".github/workflows/recheck.yml").read_text()
    assert re.findall(r"permissions:\n((?: +.*\n)+)", text) == ["  contents: read\n"]
    assert not re.search(r"github\.token|secrets\.|pull_request_target", text) and text.count("persist-credentials: false") == text.count("actions/checkout@") == 2
    assert set(re.findall(r"runs-on: (.*)", text)) == {"ubuntu-24.04"}
    assert all("--network none" in step for step in text.split("- name:") if re.search("recheck.py (跑|判)", step))
