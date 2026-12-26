"""入库的料文件：接得上、信号够数，自己取的数和造出来的真相逐小时相同。网络是假的，大表是真的 parquet。"""
import functools, importlib.util, io, re, sys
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
            (pool[0, 0, 0, 0], curve, word(2, 40 * 10 ** 6, 1, 40 * 10 ** 6)), (pool[0, 0, 0, 0], curve, word(0, 7 * E, 2, 6_900_001)),  # 抛 40 个 USDT；拿 7 个 DAI 换进 6.900001 个 USDT
            ("0x" + "1" * 40, two, word(E, 0, 0, E)), (pool[2, 2, 6, 18], three, word(1, 1, 1, 1)), (pool[2, 2, 6, 18], "0x" + "2" * 64, word(1, 1, 1, 1))]
    table = pa.table({"address": [a.upper().replace("0X", "0x") for a, _, _ in rows], "block_number": range(len(rows)), "data": [d for _, _, d in rows]})
    got, seen = s.OWN.swaps(table, pa.array([t for _, t, _ in rows]))
    assert got.values.tolist() == [[0, -1, 0, 0, 0, 0], [1, 2, 0, 0, 0, 0], [2, -3, 0, 0, 0, 0], [3, 0, -.5, 0, 0, 0], [4, 0, 0, 40, 0, 40], [5, 0, 0, 0, 6.900001, 7]] and seen.tolist() == list(range(9))


@pytest.mark.parametrize("cut", [64, 2, 0])
def test_swap_curve_receipt_requires_full_word(s, cut):
    """第四字段缺失或少一个字节都不能当实收量，完整的零可以用。"""
    s.wear("ops/research/料/链上兑换.py")
    pool = next(a for a, x in s.OWN.POOLS.items() if x[0] == 0)
    topic = pa.array([next(t for t, k in s.OWN.SWAPS.items() if k == 0)])
    data = word(1, 100_000_000, 2, 97_800_000)[:-cut] if cut else word(1, 100_000_000, 2, 0)
    logs = pa.table({"address": [pool], "block_number": [0], "data": [data]})
    if cut:
        with pytest.raises(ValueError):
            s.OWN.swaps(logs, topic)
    else:
        assert s.OWN.swaps(logs, topic)[0].要.tolist() == [0.]


@pytest.mark.parametrize("archive", ["无补档", "缺小时", "缺要"])
def test_swap_usdt_received(s, monkeypatch, tmp_path, archive):
    """100 USDC 换到 97.8 USDT，40 USDT 换到 39 DAI。旧档只有卖出量，按原调用只补实收量。"""
    s.wear("ops/research/料/链上兑换.py")
    own = s.OWN
    pool = next(a for a, x in own.POOLS.items() if x[0] == 0)
    topic = next(t for t, k in own.SWAPS.items() if k == 0)
    data = [word(1, 100_000_000, 2, 97_800_000), word(2, 40_000_000, 0, 39 * E)]
    logs = pa.table({"address": [pool] * 2, "topic0": [topic] * 2, "block_number": [0, 250], "data": data})
    rows, _ = own.swaps(logs, logs["topic0"].combine_chunks())
    assert rows[["弃", "要", "稳"]].values.tolist() == [[0, 97.8, 100], [40, 0, 40]]

    hours = s.HOURS = pd.date_range("2024-05-01", periods=4, freq="h")
    s.SEG = [0]
    blocks = pa.table({"number": range(1000), "timestamp": np.repeat(hours, 250), "gas_used": np.zeros(1000)})
    monkeypatch.setattr(s, "ask", lambda *a, **kw: b"<Key>blocks</Key>")
    monkeypatch.setattr(own, "parts", lambda web, lines, url, names: [blocks if url == own.AWS + "blocks" else logs])
    folder = tmp_path / s.KIND / "料"
    folder.mkdir(parents=True)
    np.savez(tmp_path / "panel.npz", coins=["FAKEUSDT"])
    old = pd.DataFrame(5., hours, list(own.字)).assign(要=[np.nan, 101., 101., 101.])
    book = folder / "对齐-兑.feather"
    old.rename_axis("date").reset_index().to_feather(book)
    if archive == "缺小时":  # 累计值不能拼接，缺小时就整段重算
        pd.DataFrame({"date": hours[:2], "要": [120., 130.]}).to_feather(folder / "对齐-兑-要2.feather")
    elif archive == "缺要":
        pd.DataFrame({"date": hours}).to_feather(folder / "对齐-兑-要2.feather")
    before = book.read_bytes()
    s.gather(tmp_path)
    grid = s.panel(tmp_path)
    got = pd.DataFrame({k: grid[k][:, 0] for k in own.字}, hours)
    pd.testing.assert_frame_equal(got, old.assign(要=[np.nan, 98.8, 98.8, 98.8]))
    assert book.read_bytes() == before


@pytest.mark.parametrize("partial", [False, True])
def test_swap_old_archive_without_full_pack(s, monkeypatch, tmp_path, partial):
    """三小时凑不齐一包，保留旧档其余列，「要」只认补档里对得上的小时。"""
    s.wear("ops/research/料/链上兑换.py")
    hours = pd.date_range("2024-05-01", periods=3, freq="h", name="date")
    blocks = pa.table({"number": range(750), "timestamp": np.repeat(hours, 250), "gas_used": np.zeros(750)})
    monkeypatch.setattr(s.OWN, "parts", lambda *args: [blocks])
    old = pd.DataFrame(5., hours, list(s.KEYS)).assign(要=101.)
    old.reset_index().to_feather(tmp_path / "对齐-兑.feather")
    if partial:
        pd.DataFrame({"date": hours[1:2], "要": [98.8]}).to_feather(tmp_path / "对齐-兑-要2.feather")
    got = s.OWN.取数(hours, [], lambda *a, **kw: b"<Key>blocks</Key>", tmp_path)
    pd.testing.assert_frame_equal(pd.DataFrame(got), old.assign(要=[np.nan, 98.8 if partial else np.nan, np.nan]), check_freq=False)


def test_swap_old_archive_offline(s, tmp_path):
    """旧档缺实收量只空「要」，另存的新版按日期读，不再问网。"""
    s.wear("ops/research/料/链上兑换.py")
    hours = pd.date_range("2024-05-01", periods=6, freq="h")
    old = pd.DataFrame(7., hours, list(s.KEYS.replace("要", "")))
    old.rename_axis("date").reset_index().to_feather(tmp_path / "对齐-兑.feather")
    read = lambda segment, get=None: pd.DataFrame(s.OWN.取数(segment, [], get, tmp_path))
    got = read(hours[3:])
    assert got["要"].isna().all() and (got[list(old)] == old.iloc[3:]).all(axis=None)
    pd.DataFrame({"date": hours[:3][::-1], "要": [110., 98.8, np.nan]}).to_feather(tmp_path / "对齐-兑-要2.feather")
    no_fetch = lambda *a, **kw: pytest.fail("补档齐全时不应取数")
    for get in (None, no_fetch):
        assert np.allclose(read(hours[:3], get)["要"], [np.nan, 98.8, 110.], equal_nan=True)
    pd.testing.assert_frame_equal(read(hours[3:]), got)

    # 旧档少了最后一小时，其他列留空，「要」整段只认补档。
    old.iloc[:2].assign(要=101.).rename_axis("date").reset_index().to_feather(tmp_path / "对齐-兑.feather")
    got = read(hours[:3], no_fetch)
    assert got[list(old)].equals(old.iloc[:2].reindex(hours[:3]))
    assert np.allclose(got["要"], [np.nan, 98.8, 110.], equal_nan=True)


def test_swap_usdt_signal_after_migration(s):
    """旧账只缺「要」，不能拿跨过迁移的「弃」和迁移后的总量算泰达被抛。"""
    s.wear("ops/research/料/链上兑换.py")
    hours = pd.date_range("2024-05-01", periods=1600, freq="h")
    old = pd.DataFrame(1000., hours[:800], ["弃", "要"])
    new = pd.DataFrame({"弃": 20., "要": 10.}, hours[800:])
    def signal(history):
        total = (1 + pd.concat([history, new]).cumsum()).shift(1)
        p = SimpleNamespace(r=["ETH"], 弃=total[["弃"]], 要=total[["要"]])
        return s.SIG["泰达被抛"][2](p, 336).iloc[800:, 0]
    got, full = signal(s.OWN.swap_old(old)), signal(old)
    assert np.isnan(got.iloc[280]) and np.isfinite(full.iloc[280])
    assert np.allclose(got.iloc[769:], full.iloc[769:])  # 远窗 768 小时，两端都在新版


@pytest.mark.parametrize("window", [24, 96])
def test_swap_got_missing_endpoint(s, window):
    """只有段头能缩窗，段内缺了起点不能拿第一格顶替。"""
    s.wear("ops/research/料/链上兑换.py")
    total = pd.Series(np.arange(1., 901.))
    total.iloc[800] = np.nan
    got = s.OWN.swap_got(total, window)
    assert got.iloc[72] == 1.
    end = 800 + window
    assert got.iloc[end - 1] == got.iloc[end + 1] == 1. and np.isnan(got.iloc[end])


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


@pytest.fixture
def chain(s, monkeypatch):
    """三天假链，一小时 250 块，每块一笔，大小方向各样。归档只有头两天，公开节点只够得着最近那段；最终确认停在第三天 05:20。改 say 里的开关换情形。"""
    import json, requests
    s.wear("ops/research/料/链上兑换.py")
    own, first = s.OWN, 5500
    hours = pd.date_range("2024-05-01", periods=72, freq="h")
    say = SimpleNamespace(own=own, hours=hours, asked=[], lost=set(), thin=set(), node=None, now=hours[53] + pd.Timedelta("20min"), naps=[], old=24 * 250 + first - 40)
    stamp = np.repeat(hours, 250) + pd.to_timedelta(np.tile(np.arange(250) * 14, 72), unit="s")
    when, clock = dict(zip(range(first, first + 72 * 250), stamp)), np.array([int(t.timestamp()) for t in stamp])
    pool, three = next(a for a, x in own.POOLS.items() if x == (3, 2, 6, 18)), list(own.SWAPS)[1]
    data = functools.cache(lambda b: word(10 ** 6, (-1) ** (b // 3) * (b % 7 + 1) * 30 * E // (1 + 99 * (b % 2)), 1, 1, 1))
    def packed(table):
        pq.write_table(table, body := io.BytesIO(), row_group_size=len(table) // 2 + 1)
        return body.getvalue()
    def logs(numbers, xatu):
        n = len(numbers)
        topic = {"topic0": [three] * n} if xatu else {"topics": [[three, "0x0"]] * n}
        return packed(pa.table({"address": [pool] * n, **topic, "block_number": np.asarray(numbers), "data": [data(b) for b in numbers]}))
    @functools.cache
    def file(url):
        if url.startswith(own.XATU):
            n = int(url.removeprefix(own.XATU).removesuffix(".parquet"))
            return logs([b for b in range(max(n, first), n + 1000) if b not in say.lost], True)
        day = re.search("date=([^/]+)", url)[1]
        mine = [b for b, t in when.items() if f"{t:%Y-%m-%d}" == day]
        return logs(mine, False) if "/logs/" in url else packed(pa.table({"number": mine, "timestamp": [when[b] for b in mine], "gas_used": [1] * len(mine)}))
    head = lambda b: {"number": hex(b), "hash": hex(b), "timestamp": hex(clock[b - first])}
    def answer(call):
        if call["method"] == "eth_getBlockByNumber":
            at = call["params"][0]
            return head(first - 1 + int(np.searchsorted(clock, say.now.timestamp() - 17 * 60, "right")) if at == "finalized" else int(at, 16))
        q = call["params"][0]
        low, high = int(q["fromBlock"], 16), int(q["toBlock"], 16)
        assert len(q["address"]) <= 10 and low >= say.old
        return [{"address": pool, "topics": q["topics"][0][1:2], "data": data(b), "blockNumber": hex(b), "blockTimestamp": hex(clock[b - first])}
                for b in range(low, high + 1) if pool in q["address"] and b not in say.thin]
    class Web:
        def get(self, url, timeout, headers=None, params=None):
            say.asked.append(params["prefix"] if params else url)
            if params:
                day = params["prefix"][-11:-1]
                found = f"<Key>{params['prefix']}a.parquet</Key>" if day < "2024-05-03" else ""
                return reply(200, found.encode())
            body, (a, b) = file(url), re.fullmatch(r"bytes=(\d*)-(\d*)", headers["Range"]).groups()
            return reply(206, body[int(a):int(b) + 1] if a else body[-int(b):], {"Content-Range": f"bytes 0-0/{len(body)}"})
        def post(self, url, json, timeout):
            say.asked.append("节点")
            if say.node is not None and (word := say.node(json)) is not None:
                return word
            return reply(200, [{"id": c["id"], "result": answer(c)} for c in json][::-1] if isinstance(json, list) else {"id": 1, "result": answer(json)})
    def reply(code, body=b"", headers=None):
        got = requests.Response()
        got.status_code, got._content = code, body if isinstance(body, bytes) else json.dumps(body).encode()
        got.headers.update(headers or {})
        return got
    say.reply = reply
    monkeypatch.setattr(requests, "Session", Web)
    monkeypatch.setattr("time.time", lambda: say.now.timestamp())
    def nap(seconds):  # 睡多久，钟就走多久
        if seconds > 0:
            say.naps.append(seconds)
            say.now += pd.Timedelta(seconds=seconds)
    monkeypatch.setattr("time.sleep", nap)
    def ask(kept, n=54):
        """像实盘那样问一次，再把后台那条线等完。没有数是 None。"""
        try:
            return own.实盘(hours[:n], [], None, kept)
        except LookupError:
            return None
        finally:
            kept["线"].join(60)
            assert not kept["线"].is_alive()
    say.ask = ask
    number = pd.Series(range(first, first + 72 * 250), stamp)
    size = pd.Series([(-1) ** (b // 3) * (b % 7 + 1) * 30 / (1 + 99 * (b % 2)) for b in number], stamp)
    say.want = pd.DataFrame({"买": -size.where(size < 0, 0), "卖": size.where(size > 0, 0), "吞": -size.where(size <= -100, 0), "吐": size.where(size >= 100, 0), "抢": size < 0, "逃": size > 0,
                             "散": (size < 0) & (size > -1), "抛": (size > 0) & (size < 1)}).astype(float).groupby(stamp.floor("h")).sum()
    say.had = say.want.iloc[:51].reindex(columns=[*own.字, "末"]).fillna(0).assign(末=first + 250. * np.arange(1, 52) - 1)  # 补好了前 51 小时的样子
    return say


def right(chain, got, n):
    """每格只含一小时以前收完的事：和真相逐小时一样，头一根空着，别处不空。"""
    got = pd.DataFrame(got)
    return (got.index == chain.hours[:n]).all() and got.notna().all(axis=1).tolist() == [False] + [True] * (n - 1) and np.allclose(got.diff()[list(chain.want)].iloc[2:], chain.want.iloc[1:n - 1]) and np.allclose(got[list(chain.want)].iloc[1], 1 + chain.want.iloc[0])


def test_swap_live_fills_once_then_only_the_new_hour(chain, tmp_path):
    """头一回谁都不开，后台把两天归档和最近几小时补齐，连下一根要的也备好；下一根只问节点一小时；重启读存着的，不再下归档。"""
    kept = {"存": tmp_path / "账.feather"}
    assert chain.ask(kept) is None
    assert right(chain, chain.ask(kept), 54) and kept["账"].index[-1] == chain.hours[53]
    assert len([x for x in chain.asked if x.endswith("0.parquet")]) and not [x for x in chain.asked if "eth/logs" in x]
    chain.asked.clear()
    chain.now = chain.hours[55] + pd.Timedelta("1s")  # 下一根刚收
    assert right(chain, chain.ask(kept, 55), 55) and chain.now >= chain.hours[55] + pd.Timedelta("16min")
    assert set(chain.asked) == {"节点"} and len(chain.asked) <= 9
    chain.asked.clear()
    again = {"存": tmp_path / "账.feather"}
    chain.now = chain.hours[56] + pd.Timedelta("1s")
    assert chain.ask(again, 56) is None and right(chain, chain.ask(again, 56), 56) and set(chain.asked) == {"节点"}


def test_swap_live_legacy_keeps_other_fields(chain, monkeypatch, tmp_path):
    """旧小时账不含实收量，保留别的列和原件，新小时单独累计，重启也不混入旧额。"""
    path = tmp_path / "账.feather"
    old = chain.had.assign(要=100., 稳=100.)
    old.rename_axis("date").reset_index().to_feather(path)
    before = path.read_bytes()
    node = chain.own.swap_node
    monkeypatch.setattr(chain.own, "swap_node", lambda *args: node(*args).assign(要=97.8))
    for kept, asked in (({"账": old}, {"节点"}), ({"存": path}, {"节点"}), ({"存": path}, set())):
        chain.ask(kept)
        got = chain.ask(kept)
        assert got["要"].iloc[:52].isna().all() and np.allclose(got["要"].iloc[52:], [98.8, 196.6])
        assert got["稳"].iloc[51] == 5101 and np.allclose(got["买"].diff().iloc[2:], chain.want.买.iloc[1:53])
        assert path.read_bytes() == before and set(chain.asked) == asked
        chain.asked.clear()


def test_swap_live_receipt_gap_after_migration(s):
    """旧账前后都补到了实收量，只有最后连续的一段能算「要」，其余列仍从头累计。"""
    s.wear("ops/research/料/链上兑换.py")
    hours = pd.date_range("2024-05-01", periods=1600, freq="h")
    book = pd.DataFrame(100., hours[:-1], [*s.OWN.字, "末"])
    book.loc[hours[560:800], "要"] = np.nan
    kept = {"账": book.copy(), "要版本": 2, "线": SimpleNamespace(is_alive=lambda: True)}
    got = pd.DataFrame(s.OWN.实盘(hours, [], None, kept))
    pd.testing.assert_frame_equal(kept["账"], book)
    want = (1 + book[list(s.OWN.字)].cumsum()).reindex(hours).shift(1)
    want["要"] = 1 + book.要.iloc[800:].cumsum().shift(1, freq="h")
    pd.testing.assert_frame_equal(got, want)
    p = SimpleNamespace(r=["ETH"], 弃=got[["弃"]], 要=got[["要"]])
    assert s.SIG["泰达被抛"][2](p, 336).first_valid_index() == hours[801 + 768]


def test_swap_live_is_what_the_exam_read(chain, monkeypatch, tmp_path):
    """同样两天，「实盘」补的和「取数」给的逐小时一样，漏了一截、整天换成另一家的那天也一样。"""
    import requests
    chain.lost = set(range(5500 + 10 * 250, 5500 + 10 * 250 + 200))
    kept = {}
    chain.ask(kept)
    live = pd.DataFrame(chain.ask(kept))
    assert right(chain, live, 54) and any("eth/logs" in x for x in chain.asked)
    web = requests.Session()
    exam = pd.DataFrame(chain.own.取数(chain.hours[:48], [], lambda url, **params: web.get(url, 1, params=params).content, tmp_path)).diff()
    both = exam.dropna().index
    assert len(both) > 40 and np.allclose(exam.loc[both], live.diff().loc[both])


@pytest.mark.parametrize("case", ["断块", "两遍不一样", "出错", "少一块头"])
def test_swap_live_broken_node_means_no_data(chain, case):
    """节点那头断了块、答得不全、出错，那一刻就没有数；好了自己补上，补上的是对的。"""
    kept, turn = {"账": chain.had}, []
    heal = chain.now + pd.Timedelta("30min")
    def bad(call):
        if chain.now >= heal:
            chain.thin = set()
            return None
        turn.append(1)
        if case == "断块":
            chain.thin = set(range(5500 + 51 * 250 + 20, 5500 + 51 * 250 + 90))
        elif case == "两遍不一样":
            chain.thin = {5500 + 51 * 250 + 30} if len(turn) % 3 == 0 else set()
        elif case == "出错":
            return chain.reply(500)
        elif isinstance(call, list):
            return chain.reply(200, [{"id": 0, "result": []}, {"id": 1, "result": []}, {"id": 2, "result": None}])
    chain.node = bad
    seen = []
    nap = chain.naps.append
    chain.naps = SimpleNamespace(append=lambda x: (nap(x), seen.append(len(kept["账"]))))
    assert chain.ask(kept) is None and turn
    assert set(seen[:20]) == {51} and right(chain, chain.ask(kept), 54)


def test_swap_live_stops_when_told(chain):
    """节点说太频，照它给的秒数歇，没给就歇一小时。没人再问，后台三小时后自己停。"""
    kept, start = {"账": chain.had}, chain.now
    waits = iter(["700"])
    chain.node = lambda _: chain.reply(429, headers={"Retry-After": next(waits, "")})
    assert chain.ask(kept) is None and "不让问" in kept["错"]
    assert chain.naps[-len(chain.asked):][0] == 700 and set(chain.naps[-len(chain.asked):][1:]) == {3600} and len(chain.asked) <= 5
    assert chain.now > start and chain.ask(kept) is None


def test_swap_live_never_waits(s, monkeypatch):
    """网卡死也不等：问一次马上回来，同一时刻只有一条线，进程退出不用等它。"""
    import requests, threading, time
    s.wear("ops/research/料/链上兑换.py")
    stuck, asked = threading.Event(), []
    monkeypatch.setattr(requests, "Session", lambda: SimpleNamespace(get=lambda *a, **k: stuck.wait(30), post=lambda *a, **k: (asked.append(1), stuck.wait(30))))
    kept, start = {}, time.monotonic()
    hours = pd.date_range(end=pd.Timestamp.now("UTC").tz_localize(None).floor("h") - pd.Timedelta("1h"), periods=802, freq="h")
    lines = set()
    for _ in range(3):
        with pytest.raises(LookupError, match="还差 801 小时"):
            s.OWN.实盘(hours, [], None, kept)
        lines.add(kept["线"])
    assert time.monotonic() - start < 2 and len(lines) == 1 and kept["线"].daemon and len(asked) <= 1
    kept["到"] -= pd.Timedelta("9D")
    monkeypatch.setattr("time.sleep", lambda _: None)
    stuck.set()
    kept["线"].join(10)
    assert not kept["线"].is_alive()


def test_swap_live_reaches_the_strategy(s, monkeypatch, tmp_path):
    """抄进策略文件也能跑：后台没补好就不开，补好了每格有数。"""
    import runpy
    s.wear("ops/research/料/链上兑换.py")
    spec = ("小单往哪边顺", 5, 0, 0, 3, 0, 0)
    s.write(tmp_path, spec)
    code = runpy.run_path(str(tmp_path / f"{s.name(spec)}.py"))
    hours = pd.date_range("2024-05-01", periods=100, freq="h")
    book = pd.DataFrame(1., hours, [*s.OWN.字, "末"])
    monkeypatch.setitem(code["实盘"].__globals__, "swap_tend", lambda kept: kept.update(账=book))
    kept = {}
    try:
        code["实盘"](hours, [], None, kept)
    except LookupError:
        kept["线"].join(10)
    got = code["实盘"](hours, [], None, kept)
    assert set(got) == set(s.OWN.字) and got["稳"].tolist()[1:] == list(range(2, 101)) and np.isnan(got["稳"].iloc[0])
