"""入库的料文件：接得上、信号够数，自己取的数和造出来的真相逐小时相同。网络是假的，大表是真的 parquet。"""
import importlib.util, io, re, sys
from pathlib import Path
from types import SimpleNamespace
import numpy as np, pandas as pd, pyarrow as pa, pyarrow.parquet as pq, pytest

FEEDS = sorted(Path("ops/research/料").glob("*.py"))


@pytest.fixture
def s(monkeypatch):
    monkeypatch.syspath_prepend("ops/research")
    monkeypatch.delitem(sys.modules, "screen", raising=False)
    spec = importlib.util.spec_from_file_location("screen", "ops/research/screen.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "screen", module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("file", FEEDS, ids=lambda f: f.stem)
def test_feed_fits(s, file):
    s.wear(file)
    assert len(s.SIG) in (17, 33)  # 动量，加这一类的 16 或 32 个


word = lambda *numbers: "0x" + "".join(f"{n % (1 << 256):064x}" for n in numbers)
E = 10 ** 18


def test_swaps_read_both_ways(s):
    # 二代写收进和付出，三代写带正负的净额，三币池写哪种换哪种。名单外的池子、别的事件不算。
    s.wear("ops/research/料/链上兑换.py")
    two, three, curve = s.OWN.SWAPS
    pool = {digits: [a for a, x in s.OWN.POOLS.items() if x == digits][0] for digits in s.OWN.POOLS.values()}
    rows = [(pool[2, 2, 6, 18], two, word(3000 * 10 ** 6, 0, 0, E)), (pool[2, 1, 18, 6], two, word(2 * E, 0, 0, 6000 * 10 ** 6)),  # 买走 1 个，卖掉 2 个
            (pool[3, 2, 6, 18], three, word(9000 * 10 ** 6, -3 * E, 1, 1, 1)), (pool[3, 0, 8, 18], three, word(-5 * 10 ** 7, 7 * E, 1, 1, 1)),  # 买走 3 个 ETH；换走 0.5 个 WBTC
            (pool[0, 0, 0, 0], curve, word(2, 40 * 10 ** 6, 1, 40 * 10 ** 6)), (pool[0, 0, 0, 0], curve, word(0, 7 * E, 2, 7 * 10 ** 6)),  # 抛 40 个 USDT；拿 7 个 DAI 换进 USDT
            ("0x" + "1" * 40, two, word(E, 0, 0, E)), (pool[2, 2, 6, 18], three, word(1, 1, 1, 1)), (pool[2, 2, 6, 18], "0x" + "2" * 64, word(1, 1, 1, 1))]
    table = pa.table({"address": [a.upper().replace("0X", "0x") for a, _, _ in rows], "block_number": range(len(rows)), "data": [d for _, _, d in rows]})
    got, seen = s.OWN.swaps(table, pa.array([t for _, t, _ in rows]))
    assert got.values.tolist() == [[0, -1, 0, 0, 0, 0], [1, 2, 0, 0, 0, 0], [2, -3, 0, 0, 0, 0], [3, 0, -.5, 0, 0, 0], [4, 0, 0, 40, 0, 40], [5, 0, 0, 0, 7, 7]] and seen.tolist() == list(range(9))


@pytest.mark.parametrize("late", [0, 1])
def test_swap_hours(s, monkeypatch, tmp_path, late):
    """两天，一小时 250 块，每块一笔买走 1 个 ETH。第二天 Xatu 漏掉 200 块，那天整天要换成另一家的。每格只含一小时以前收完的事，段边上不满一包的几小时空着。"""
    import requests
    s.wear("ops/research/料/链上兑换.py")
    own, first = s.OWN, 5500
    hours = pd.date_range("2024-05-01", periods=48, freq="h")
    block = pd.DataFrame({"number": np.arange(first, first + 48 * 250), "timestamp": np.repeat(hours, 250) + pd.to_timedelta(np.tile(np.arange(250) * 14, 48), unit="s"), "gas_used": 1})
    pool = next(a for a, x in own.POOLS.items() if x == (3, 2, 6, 18))
    three = list(own.SWAPS)[1]
    def logs(numbers, xatu, big=1):
        n = len(numbers)
        topic = {"topic0": [three] * n} if xatu else {"topics": [[three, "0x0"]] * n}
        return pa.table({"address": [pool] * n, **topic, "block_number": np.asarray(numbers), "data": [word(10 ** 6, -big * E, 1, 1, 1)] * n})
    def packed(table):
        pq.write_table(table, body := io.BytesIO(), row_group_size=400)
        return body.getvalue()
    lost = set(range(first + 30 * 250, first + 30 * 250 + 200 * late))
    days = {f"{d:%Y-%m-%d}": x for d, x in block.groupby(block.timestamp.dt.floor("D"))}
    files = {f"{own.AWS}v1.0/eth/blocks/date={d}/a.parquet": packed(pa.Table.from_pandas(x, preserve_index=False)) for d, x in days.items()}
    files |= {f"{own.AWS}v1.0/eth/logs/date={d}/a.parquet": packed(logs(x.number, False, 2)) for d, x in days.items()}  # 另一家的写成 2 个，好认
    files |= {f"{own.XATU}{n}.parquet": packed(logs([b for b in range(max(n, first), min(n + 1000, first + 12000)) if b not in lost], True)) for n in range(5000, first + 12000, 1000)}
    asked = []
    class Web:
        def get(self, url, headers, timeout):
            asked.append(url)
            body, (a, b) = files[url], re.fullmatch(r"bytes=(\d*)-(\d*)", headers["Range"]).groups()
            part = body[int(a):int(b) + 1] if a else body[-int(b):]
            return SimpleNamespace(status_code=206, content=part, headers={"Content-Range": f"bytes 0-0/{len(body)}"})
    monkeypatch.setattr(requests, "Session", Web)
    listing = lambda url, prefix, **_: "".join(f"<Key>{u.removeprefix(own.AWS)}</Key>" for u in files if u.startswith(own.AWS + prefix)).encode()
    got = own.取数(hours, [], listing, tmp_path)
    each = np.where(np.arange(48) >= 24, 1 + late, 1) * 250.
    # 头一包从 6000 起，头两小时不全；末一包到 16999，最后两小时不全。整天换掉的那天是全的。
    full = np.array([2 <= h < (48 if late else 46) for h in range(48)])
    want = pd.Series(np.where(full, 1 + np.cumsum(np.where(full | (np.arange(48) == 1), each, 0)) + 0., np.nan), hours).shift(1)
    assert np.allclose(got["买"].diff().dropna(), want.diff().dropna()) and got["买"].notna().tolist() == want.notna().tolist()
    assert (got["抢"].diff().dropna() == 250).all() and got["卖"].dropna().eq(1).all() and not [u for u in asked if u.endswith("/5000.parquet") or u.endswith("/17000.parquet")]
    assert any("eth/logs" in u for u in asked) == bool(late)
