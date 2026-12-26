import errno, json, os, subprocess, sys, time
from contextlib import ExitStack
from unittest.mock import DEFAULT, Mock, call, patch
import pytest
from ops.risk import halt
from ops.risk.halt import Guard, main


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    now, ex, ft = [100], Mock(), Mock()
    monkeypatch.setattr("time.time", lambda: now[0])
    ex.fapiPublicGetTime.side_effect = lambda: {"serverTime": now[0] * 1000}
    ex.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False, totalMarginBalance="100", totalWalletBalance="100", positions=[])
    for empty in (ex.fapiPrivateGetIncome, ex.fapiPrivateGetOpenOrders, ex.fapiPrivateGetOpenAlgoOrders, ex.fapiPrivateV3GetPositionRisk, ft.status):
        empty.return_value = []
    ft.show_config.return_value = {"state": "running", "dry_run": False}
    ft.health.side_effect = lambda: {"last_process_ts": now[0]}
    with Guard(tmp_path, ex, ft) as guard:
        assert guard.step(init=True) == "initialized"
        assert not (tmp_path / ".writer").read_bytes()
    now[0] += 6
    return tmp_path, ex, ft, now

@pytest.mark.parametrize("value,seconds", [(None, 6), ("30", 30)])
def test_guard_seconds(tmp_path, monkeypatch, value, seconds):
    # 正式的不设，6 秒；演练和验收设 30。许可管到取净值那一刻加两拍。
    env = {k: v for k, v in os.environ.items() if k != "GUARD_SECONDS"} | ({"GUARD_SECONDS": value} if value else {})
    assert subprocess.check_output([sys.executable, "-B", "-c", "from ops.risk.halt import Guard; print(Guard.interval)"], env=env, text=True) == f"{seconds}\n"
    monkeypatch.setattr(Guard, "interval", seconds)
    monkeypatch.setattr("time.time", lambda: 100)
    ex = Mock()
    ex.fapiPublicGetTime.return_value = {"serverTime": 100000}
    ex.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False, totalMarginBalance="100", totalWalletBalance="100", positions=[])
    ex.fapiPrivateGetIncome.return_value = []
    with Guard(tmp_path, ex, Mock()) as guard:
        assert guard.update(True) and guard.until == 100 + 2 * seconds


def test_lock_order_failing_pair_does_not_stop_others(fixture):
    root, ex, ft, now = fixture
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        assert int((root / ".writer").read_text()) > now[0]
        with pytest.raises(BlockingIOError), Guard(root, ex, ft):
            pass
        now[0] += 6
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        ft.status.return_value = [{"trade_id": 1}, {"trade_id": 2}]
        ft.forceexit.side_effect = [TimeoutError, None]
        ft.stopbuy.side_effect = TimeoutError
        assert g.step() == "halt"
        assert ft.forceexit.call_args_list == [call("1", ordertype="market"), call("2", ordertype="market")]
        assert (root / "halt").exists() and not (root / ".writer").read_bytes()
    ft.status.return_value = []
    ft.show_config.return_value = {"state": "paused"}
    ex.fapiPrivateV2GetAccount.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        for api, row in [(ex.fapiPrivateGetOpenOrders, {}), (ex.fapiPrivateGetOpenAlgoOrders, {}),
                         (ex.fapiPrivateV3GetPositionRisk, dict(symbol="X", positionAmt="1"))]:
            api.return_value = [row]
            assert g.step() == "halt"
            api.return_value = []
        assert g.step() == "flat" and (root / "halt").exists()
        assert not (root / ".writer").read_bytes()

def test_live_protection_coverage(fixture):
    root, ex, ft, now = fixture
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5,
                                   orders=[dict(order_id="9", is_open=True)])]
    order = dict(symbol="AAVEUSDT", algoId=9, algoStatus="NEW", side="BUY", reduceOnly=True,
                 orderType="STOP_MARKET", workingType="MARK_PRICE", quantity="0.1", triggerPrice="110")
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [order]
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        ex.fapiPrivateV3GetPositionRisk.return_value[0]["positionAmt"] = "-0.2"
        now[0] += 6
        assert g.step() == "hold"
        now[0] += 6
        assert g.step() == "hold"
        ft.forceexit.assert_not_called()
        order["quantity"] = "0.2"
        ft.status.return_value[0]["amount"] = 0.2
        now[0] += 6
        assert g.step() == "ready"
        order["algoId"] = 10
        now[0] += 6
        assert g.step() == "hold"

@pytest.mark.parametrize("second,active,want", [
    ({}, ("9", "10"), "ready"),  # 原生补挂出第二张，也合格、也在库里
    ({}, ("9",), "hold"),  # 库外的
    ({"reduceOnly": False}, ("9", "10"), "hold"), ({"quantity": "0.05"}, ("9", "10"), "hold"),  # 在库里，但不合格
])
def test_second_stop(fixture, second, active, want):
    # 同一仓多挂了一张合格的只减仓止损，不停掉所有币的开仓。
    root, ex, ft, now = fixture
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[dict(order_id=i, is_open=True) for i in active])]
    stop = dict(symbol="AAVEUSDT", algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity="0.1", triggerPrice="110")
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [stop | {"algoId": 9}, stop | {"algoId": 10} | second]
    with Guard(root, ex, ft) as g:
        assert g.step() == want


@pytest.mark.parametrize("health,want", [
    (lambda now: {"last_process_ts": now - 121}, "hold"), (lambda now: {"last_process_ts": now - 5}, "ready"),
    (lambda now: {"last_process_ts": None}, "hold"), (lambda now: {}["读不到"], "hold"),
], ids=["stuck", "fresh", "never", "unreadable"])
def test_stuck_loop_stops_the_permit(fixture, health, want):
    # 状态还是 running，循环却停了，不发许可。库外的仓照样满 60 秒平掉。
    root, ex, ft, now = fixture
    ft.health.side_effect = lambda: health(now[0])
    now[0] += 1000  # 假时钟从 100 秒起，太小，「从没跑过」会被当成刚跑过
    with Guard(root, ex, ft) as g:
        assert g.step() == want and bool((root / ".writer").read_bytes()) == (want == "ready")
        ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
        for _ in range(12):
            now[0] += 6
            assert g.step() == "hold"
        ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])


@pytest.mark.parametrize("name,done", [("journal.ndjson", False), ("journal.ndjson", True), (".tip", False), (".tip", True)])
def test_failed_write_stops_one_beat(fixture, monkeypatch, name, done):
    # 账或指纹写盘失败一次，没换上和换上了才出错各一遍：停这一拍，下一拍接着发，不算断档。重启也接得上。
    root, ex, ft, now = fixture
    def full(path, text, write=halt.put):
        if path.name == name and now[0] == 112:
            if done: write(path, text)
            raise OSError(errno.ENOSPC, "满了")
        write(path, text)
    monkeypatch.setattr(halt, "put", full)
    with Guard(root, ex, ft) as g:
        for now[0], want in ((106, "ready"), (112, "hold"), (118, "ready")):
            assert g.step() == want
    now[0] += 6
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready" and not (root / "continuity").exists()


@pytest.mark.parametrize("bad", [1, 2, 9])
def test_lock_is_written_until_it_lands(fixture, monkeypatch, bad):
    # 到线那几拍锁写不下去，照样撤单平仓；盘一好就补上。锁不能只在内存里，重启要还在。
    root, ex, ft, now = fixture
    tries = []
    def full(path, text, write=halt.put):
        if path.name == "halt":
            tries.append(now[0])
            if len(tries) <= bad: raise OSError(errno.ENOSPC, "满了")
        write(path, text)
    monkeypatch.setattr(halt, "put", full)
    with Guard(root, ex, ft) as g, patch.object(g, "clear", return_value=True) as clear:
        assert g.step() == "ready"
        ex.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False, totalMarginBalance="70", totalWalletBalance="70", positions=[])
        ex.fapiPrivateGetIncome.return_value = [dict(asset="USDT", income="-30", time=(now[0] + 1) * 1000, tranId=9, incomeType="REALIZED_PNL", symbol="AAVEUSDT", tradeId="9")]
        for beat in range(1, 12):
            now[0] += 6
            assert g.step() == "flat" and not (root / ".writer").read_bytes() and clear.call_count == beat
        assert (root / "halt").exists()
    with Guard(root, ex, ft) as g, patch.object(g, "clear", return_value=True):
        assert g.step() == "flat"


def peak_drop(fixture, last="21/20"):
    # 换前 100 份，峰值 1.10。和换版试验一样，只有峰值降到 1.05，账和指纹仍对得上。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        for equity in ("110", "105"):
            account["totalMarginBalance"] = equity
            assert g.step() == "ready"
            now[0] += 6
    row = json.loads(g.journal.read_bytes())
    nav = row["state"]["nav"]
    assert (nav["peak"], nav["value"]) == ("11/10", "21/20")
    note = dict(kind="continuity", id="a" * 32, ts=now[0], reason="换版后净值峰值倒退，请明山处理",
                side="", quantity="", symbol="", peak_floor=nav["peak"])
    nav.update(peak="21/20", value=last)
    row.pop("digest")
    row["digest"] = halt.sha256(halt.encode(row)).hexdigest()
    g.journal.write_bytes(halt.encode(row) + b"\n")
    g.tip.write_text(row["digest"])
    (root / "continuity").write_bytes(halt.encode(note))
    return account, note


@pytest.mark.parametrize("restart", [False, True])
def test_peak_drop_stops_at_the_original_line(fixture, restart):
    root, ex, ft, now = fixture
    account, note = peak_drop(fixture)
    ft.forceexit.return_value = {"error": "Failed to exit trade."}  # 明确拒单，下一拍仍应重试
    account["positions"] = ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="AAVEUSDT", algoId=9, algoStatus="NEW", side="BUY",
        reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity="0.1", triggerPrice="110")]
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[dict(order_id="9", is_open=True)])]
    beats = []
    with ExitStack() as stack:
        g = stack.enter_context(Guard(root, ex, ft))
        for money in (105, 89, 88, 80):
            if restart and money in (88, 80):
                stack.close()
                g = stack.enter_context(Guard(root, ex, ft))
            account["totalMarginBalance"] = str(money)
            result = g.step()
            book = halt.snapshot(g.journal)[1]["nav"]
            beats.append((money, result, book["peak"], book["value"], book["locked"], (root / "halt").exists()))
            assert not (root / ".writer").read_bytes() and (root / "continuity").read_bytes() == halt.encode(note)
            now[0] += 6
    assert beats == [(105, "hold", "11/10", "21/20", False, False), (89, "hold", "11/10", "89/100", False, False),
                     (88, "halt", "11/10", "22/25", True, True), (80, "halt", "11/10", "22/25", True, True)]
    assert ft.stopbuy.call_count == 2 and ft.forceexit.call_args_list == [call("5", ordertype="market")] * 2
    assert (root / "events" / (note["id"] + ".json")).read_bytes() == halt.encode(note)
    assert sum(json.loads(p.read_bytes())["kind"] == "halt" for p in (root / "events").glob("*.json")) == 1
    ft.status.return_value = ex.fapiPrivateV3GetPositionRisk.return_value = ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    ft.show_config.return_value["state"] = "paused"
    account["totalMarginBalance"] = "150"
    with Guard(root, ex, ft) as g:
        assert g.step() == "flat" and (root / "halt").exists() and (root / "continuity").read_bytes() == halt.encode(note)
        assert not (root / ".writer").read_bytes()
    ft.start.assert_not_called()
    ex.fapiPrivatePostOrder.assert_not_called()


def test_peak_drop_keeps_a_new_high_across_restart(fixture):
    root, ex, ft, now = fixture
    account, note = peak_drop(fixture)
    for money, state in [(120, "hold"), (97, "hold"), (96, "halt")]:
        account["totalMarginBalance"] = str(money)
        with Guard(root, ex, ft) as g:
            assert g.step() == state and not (root / ".writer").read_bytes()
            assert halt.snapshot(g.journal)[1]["nav"]["peak"] == "6/5"
            assert (root / "continuity").read_bytes() == halt.encode(note)
        now[0] += 6


def test_peak_drop_already_hit_in_last_snapshot(fixture):
    # 退峰后账上已到原线。下一拍余额读不回，也不能漏掉已经看到的那一拍。
    root, ex, ft, now = fixture
    _, note = peak_drop(fixture, last="22/25")
    ex.fapiPrivateV2GetAccount.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt" and ft.stopbuy.called
        nav = halt.snapshot(g.journal)[1]["nav"]
        assert (nav["value"], nav["peak"], nav["locked"]) == ("22/25", "11/10", True)
        assert (root / "halt").exists() and (root / "continuity").read_bytes() == halt.encode(note)
        assert not (root / ".writer").read_bytes()


def test_peak_drop_between_sample_and_permit(fixture):
    root, ex, ft, now = fixture
    def checked():
        Guard(root, None, None).event("continuity", "换版后净值峰值倒退，请明山处理", peak_floor="11/10")
        return {"last_process_ts": now[0]}
    ft.health.side_effect = checked
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        marker = (root / "continuity").read_bytes()
        assert json.loads(marker)["peak_floor"] == "11/10"
        now[0] += 6
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "88"
        assert g.step() == "halt" and (root / "continuity").read_bytes() == marker


@pytest.mark.parametrize("fault", ["ordinary", "wrong-kind", "bad-id", "zero", "bad-number", "float", "tip", "corrupt", "stale"])
def test_peak_drop_cannot_bypass_a_gap(fixture, fault):
    root, ex, ft, now = fixture
    account, note = peak_drop(fixture)
    if fault == "ordinary": note.pop("peak_floor")
    if fault == "wrong-kind": note["kind"] = "halt"
    if fault == "bad-id": note["id"] = "?"
    if fault == "zero": note["peak_floor"] = "0"
    if fault == "bad-number": note["peak_floor"] = "11/0"
    if fault == "float": note["peak_floor"] = 1.1
    if fault == "tip": (root / ".tip").write_text("0" * 64)
    if fault == "corrupt": (root / "journal.ndjson").write_text("{}\n")
    if fault == "stale": now[0] += 88 * 86400 + 1
    (root / "continuity").write_bytes(halt.encode(note))
    before = [(root / f).read_bytes() for f in ("journal.ndjson", ".tip", "continuity")]
    account["totalMarginBalance"] = "80"
    ex.fapiPrivateV2GetAccount.reset_mock()
    for _ in range(2):
        with Guard(root, ex, ft) as g:
            assert g.step() == "hold" and not (root / ".writer").read_bytes()
            assert [(root / f).read_bytes() for f in ("journal.ndjson", ".tip", "continuity")] == before
            assert not (root / "halt").exists()
        now[0] += 6
    ex.fapiPrivateV2GetAccount.assert_not_called()


@pytest.mark.parametrize("first", ["gap", "peak"])
def test_peak_drop_cannot_replace_the_first_marker(fixture, first):
    # 守护和换版先后都看见锁还没有。在第二个写者落盘前插入第一个，不起线程。
    root, ex, ft, now = fixture
    marker, sync = root / "continuity", os.fsync
    def report(peak):
        g = Guard(root, None, None)
        if peak: g.event("continuity", "换版后净值峰值倒退，请明山处理", peak_floor="11/10")
        else: g.event(*halt.GAP)
    def race(fd):
        if not marker.exists():
            with patch("os.fsync", sync):
                report(first == "peak")
            saved.append(marker.read_bytes())
        sync(fd)
    saved = []
    with patch("os.fsync", race):
        report(first != "peak")
    assert saved == [marker.read_bytes()]
    assert [p.read_bytes() for p in (root / "events").glob("*.json")] == saved
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "88"
    with Guard(root, ex, ft) as g:
        assert g.step() == ("hold" if first == "gap" else "halt")
        assert not (root / ".writer").read_bytes() and marker.read_bytes() == saved[0]


def test_lock_only_in_the_book_is_left_alone(fixture):
    # 账里记着锁、标记却没有，不是这一次到的线。守护照样停、照样平，但不自己补标记，等明山看断档。
    root, ex, ft, now = fixture
    row = json.loads((root / "journal.ndjson").read_bytes())
    row["state"]["nav"]["locked"] = True
    row.pop("digest")
    row["digest"] = halt.sha256(halt.encode(row)).hexdigest()
    (root / "journal.ndjson").write_bytes(halt.encode(row) + b"\n")
    (root / ".tip").write_text(row["digest"])
    with Guard(root, ex, ft) as g, patch.object(g, "clear", return_value=True):
        for _ in range(3):
            assert g.step() == "flat" and not (root / "halt").exists()
            assert (root / "continuity").exists()
            now[0] += 6


@pytest.mark.parametrize("age,want", [(88 * 86400, "ready"), (88 * 86400 + 1, "hold")])
def test_old_book_needs_confirmation(fixture, age, want):
    root, ex, ft, now = fixture
    now[0] = 100 + age
    with Guard(root, ex, ft) as g:
        assert g.step() == want
        assert (root / "continuity").exists() == (want == "hold")
        assert bool((root / ".writer").read_bytes()) == (want == "ready")
    ft.stopbuy.assert_not_called()


def test_self_stopped_bot_is_started_again(fixture):
    root, ex, ft, now = fixture
    ft.show_config.return_value["state"] = "stopped"
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        ft.start.assert_called_once_with()
        now[0] += 6
        ft.show_config.return_value["state"] = "running"
        assert g.step() == "ready"
        ft.start.assert_called_once_with()


@pytest.mark.parametrize("error,broken", [(PermissionError, False), (OSError, False), (FileNotFoundError, True)])
def test_unreadable_book_is_not_a_gap(fixture, error, broken):
    # 账一时读不出，停这一拍；文件没了才落断档。
    root, ex, ft, now = fixture
    with Guard(root, ex, ft) as g:
        with patch("ops.risk.halt.snapshot", side_effect=error):
            assert g.step() == "hold"
        now[0] += 6
        assert g.step() == ("hold" if broken else "ready") and (root / "continuity").exists() == broken


def test_one_beat_is_quick(tmp_path):
    # 真 ccxt、main 自己建的那个连接，只把网络换成假的：一拍排队不到 1.5 秒，按 6 秒一拍，每分钟的权重不到上限一半。
    waits, weights = [], []
    with patch("pathlib.Path.read_bytes", return_value=b'{"exchange":{"key":"k","secret":"s"},"api_server":{"username":3,"password":4}}'), patch("sys.argv", ["halt"]), \
            patch("os.umask"), patch("ops.risk.halt.Guard", side_effect=InterruptedError) as made, pytest.raises(InterruptedError):
        main()
    ex, ft = made.call_args[0][1], Mock()
    clock = iter(range(int(time.time() * 1000) - 100, 10 ** 14))  # 每问一次走一毫秒。两拍挨得太近落在同一毫秒，守护会当钟没走
    ex.fetch = lambda url, *_: dict(serverTime=next(clock)) if "/time" in url else dict(
        multiAssetsMargin=False, totalMarginBalance="100", totalWalletBalance="100", positions=[]) if "/account" in url else []
    ex.throttle = lambda cost, queue=ex.throttle: weights.append(cost) or queue(cost)
    ft.status.return_value, ft.show_config.return_value = [], dict(state="running", dry_run=False)
    ft.health.side_effect = lambda: dict(last_process_ts=int(time.time()))
    with patch("time.sleep", waits.append), Guard(tmp_path, ex, ft) as g:
        g.step(init=True)
        waits.clear(), weights.clear()
        assert g.step() == "ready" and len(weights) == 7
    assert sum(waits) < 1.5 and sum(weights) * 60 / (sum(waits) + Guard.interval) < 1200


# 假交易所。空、多是空仓和多仓，写的是正好平掉它的那张只减仓单；数字是止损单，9 在库里，7、8 在库外，8 是别的币。
CLOSE = {"空": dict(symbol="AAVEUSDT", side="BUY", type="MARKET", quantity="0.1", reduceOnly="true"),
         "多": dict(symbol="DOGEUSDT", side="SELL", type="MARKET", quantity="100", reduceOnly="true")}
STOPS = {"7": "AAVEUSDT", "8": "LINKUSDT", "9": "AAVEUSDT"}

@pytest.mark.parametrize("beat,dry,script,want", [
    # 一拍 30 秒，第三拍正好满 60 秒。script 一拍一段，写两边此刻有什么，最后一段一直不变。库是交易库里那笔空单，跌是浮亏到线，x 是交易库读不到，! 是交易所拒绝平仓。
    # want 是守护的动作和每拍的状态，状态后面跟当拍新写的事件：记 unresolved，锁 halt，提醒 stuck。
    # 三种没回音：进场、挂止损、平仓。
    (30, False, "空", "hold记 hold 平空 hold记 ready"),
    # 空仓的在途市价减仓缺数量。它自己不重发，另一合约多仓仍能平，全停也一样。
    (30, False, "空多?", "hold记 hold 平多 hold记 hold"),
    (30, False, "跌空多?", "halt记锁 halt 平多 halt记 halt"),
    (30, False, "空库97", "hold记 hold 撤7 hold记 ready"),
    (30, False, "库9", "hold hold 对账 hold记 ready"),
    # 演练只写事件，说不清是不是演练也一样。只有两拍对不上，不动手，好过一拍就重新数。全停后照样收。
    (30, True, "多7库", "hold记 hold hold记 hold"),
    (30, None, "空", "hold记 hold hold记 hold"),
    (30, False, "空|空|空库9|空|空|空库9", "hold记 hold ready hold记 hold ready"),
    (30, False, "跌空", "halt记锁 halt 平空 halt记 flat"),
    (30, False, "跌空库97", "halt记锁 halt 撤7 halt记 flat"),
    (30, False, "跌库9", "halt记锁 halt 对账 halt记 flat"),
    # 库外的止损可能是唯一的保护：先平仓，仓没了才撤；仓在库里的，等库里那张挂上才撤。
    (30, False, "空7", "hold记 hold 平空 hold记 撤7 hold记 ready"),
    (30, False, "空库7|空库7|空库7|空库7|空库97", "hold记 hold hold hold 撤7 hold记 ready"),
    # 少读一拍就隔了 60 秒没人看着，重新数。平仓被拒不挡别的，隔 60 秒再平。
    (30, False, "空|空|空x|空", "hold记 hold hold hold hold 平空 hold记 ready"),
    (30, False, "跌空|空|空x|空", "halt记锁 halt halt halt halt 平空 halt记 flat"),
    (30, False, "多8|多8|多8!|多8", "hold记 hold 平多 撤8 hold记 hold 平多 hold记 ready"),
    # 停发满 10 分钟提醒一次，恢复过就重新算。
    (300, False, "空库7|空库9|空库7", "hold记 ready hold记 hold hold提醒 hold"),
])
def test_leftovers_of_unanswered_orders(fixture, beat, dry, script, want):
    (root, ex, ft, now), did, gone, start = fixture, [], set(), fixture[3][0]
    has = lambda mark: mark in script.split("|")[min((now[0] - start) // beat, script.count("|"))] and mark not in gone
    ex.configure_mock(**{
        "fapiPrivateV2GetAccount.side_effect": lambda: dict(multiAssetsMargin=False, totalMarginBalance="79" if has("跌") else "100", totalWalletBalance="100", positions=[]),
        "fapiPrivateGetOpenOrders.side_effect": lambda: [dict(symbol="AAVEUSDT", orderId=31, side="BUY", type="MARKET",
                                                            reduceOnly=True, status="NEW")] * has("?"),
        "fapiPrivateV3GetPositionRisk.side_effect": lambda: [dict(symbol=q["symbol"], positionAmt="-" * (q["side"] == "BUY") + q["quantity"]) for m, q in CLOSE.items() if has(m)],
        "fapiPrivateGetOpenAlgoOrders.side_effect": lambda: [dict(symbol=s, algoId=int(m), algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET",
                                                                  workingType="MARK_PRICE", quantity="0.1", triggerPrice="110") for m, s in STOPS.items() if has(m)],
        "fapiPrivatePostOrder.side_effect": lambda sent: [did.append("平" + m) or gone.add({}["拒"] if has("!") else m) for m, q in CLOSE.items() if q == sent],
        "fapiPrivateDeleteAlgoOrder.side_effect": lambda sent: [did.append("撤" + m) or gone.add(m) for m, s in STOPS.items() if sent == dict(symbol=s, algoId=int(m))]})
    ft.configure_mock(**{
        "status.side_effect": lambda: None if has("x") else [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[dict(order_id="9", is_open=True)])] * has("库"),
        "show_config.side_effect": lambda: dict(state="paused" if ft.stopbuy.called else "running", dry_run=dry),
        "forceexit.side_effect": lambda *a, **k: has("空") and gone.update("空库9"),
        "_post.side_effect": lambda path: did.append({"trades/5/reload": "对账"}[path]) or gone.update("库9")})
    with Guard(root, ex, ft) as g:
        for now[0] in range(start, start + beat * sum(w[0] in "hrf" for w in want.split()), beat):
            did.append(g.step() + "".join(sorted({"unresolved": "记", "halt": "锁", "stuck": "提醒"}[e["kind"]] for e in (
                json.loads(p.read_bytes()) for p in (root / "events").iterdir()) if e["ts"] == now[0])))
    assert " ".join(did) == want


@pytest.mark.parametrize("halt", [False, True])
@pytest.mark.parametrize("change", [
    {}, {"status": "PARTIALLY_FILLED", "origQty": "0.2", "executedQty": "0.1"},
    {"symbol": "DOGEUSDT"}, {"side": "SELL"}, {"type": "LIMIT"}, {"status": "CANCELED"},
    {"reduceOnly": False}, {"origQty": "0.05"},
])
def test_market_exit_in_flight(fixture, halt, change):
    # 市价平仓没回音，重启也以交易所为准。保护不了整仓的别单不能挡退出。
    root, ex, ft, now = fixture
    ft.show_config.return_value = dict(state="paused" if halt else "running", dry_run=False)
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    if halt:
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "79"
    ex.fapiPrivatePostOrder.side_effect = TimeoutError
    waiting = "halt" if halt else "hold"
    with Guard(root, ex, ft) as g:
        for _ in range(3):
            now[0] += 30
            assert g.step() == waiting
        ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])
    ex.fapiPrivateGetOpenOrders.return_value = [dict(dict(symbol="AAVEUSDT", orderId=81, side="BUY", reduceOnly=True,
        type="MARKET", status="NEW", origQty="0.1", executedQty="0"), **change)]
    with Guard(root, ex, ft) as g:
        for _ in range(3):
            now[0] += 30
            assert g.step() == waiting and not (root / ".writer").read_bytes()
        pending = not change or change.get("status") == "PARTIALLY_FILLED"
        rest = "0.05" if change == {"origQty": "0.05"} else "0.1"
        assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["空"])] + [call(dict(CLOSE["空"], quantity=rest))] * (not pending)
        ex.fapiPrivateGetOpenOrders.return_value = []
        if pending:
            now[0] += 30
            assert g.step() == waiting
            assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["空"])] * 2
        ex.fapiPrivateV3GetPositionRisk.return_value = []
        now[0] += 30
        assert g.step() == ("flat" if halt else "ready") and ex.fapiPrivatePostOrder.call_count == 2

def test_continuity_and_restart(fixture):
    root, ex, ft, now = fixture
    journal = root / "journal.ndjson"
    saved = journal.read_bytes()
    with Guard(root, ex, ft) as g:
        with pytest.raises(ValueError):
            g.step(init=True)
        assert g.step() == "ready"
        for error in (TimeoutError, None, TimeoutError, TimeoutError):
            now[0] += 6
            ex.fapiPrivateV2GetAccount.side_effect = error
            assert g.step() == ("hold" if error else "ready")
            assert bool((root / ".writer").read_bytes()) == (error is None)
        assert not list((root/"events").iterdir())
    journal.write_bytes(saved)
    with Guard(root, ex, ft) as g:
        ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="X", algoId=7)]
        assert g.step() == g.step() == "hold" and (root / "continuity").exists()
        assert sum(json.loads(p.read_bytes())["kind"] == "unresolved" for p in (root/"events").glob("*.json")) == 1
        assert json.loads(journal.read_bytes())["state"]["sequence"] == 1

@pytest.mark.parametrize("at,who,api,slow,reply,log", [
    (112, 1, "fapiPrivateV2GetAccount", 10, None, "ready|取净值 13.0秒|hold|ready"),
    # 浮亏到线，同时有钱在途，算净值没过。
    (112, 1, "fapiPrivateV2GetAccount", 1, dict(multiAssetsMargin=False, totalMarginBalance="70", totalWalletBalance="99", positions=[]), "ready|取净值 6.0秒|halt"),
    # 转入 40 在途，另有浮盈 40。下一拍都没了，从峰值跌过两成，停着变全停不再写原因。
    (112, 1, "fapiPrivateV2GetAccount", 2, dict(multiAssetsMargin=False, totalMarginBalance="180", totalWalletBalance="140", positions=[]), "ready|钱在途 7.0秒|hold|halt"),
    (112, 2, "status", 10, None, "ready|对持仓 13.0秒|hold|ready"),
    (112, 2, "show_config", 13, {"state": "running"}, "ready|写许可 20.0秒|hold|ready"),  # 每步都过，整拍太慢，净值过期
    (106, 2, "status", 3, None, "对持仓 6.0秒|hold|ready"),  # 重启后第一拍就停
])
def test_log_names_the_step_that_stopped_the_permit(fixture, capsys, at, who, api, slow, reply, log):
    # 真跑 main 三拍，只在 at 秒那一拍让一个接口慢 slow 秒、回 reply。原因在状态前一行，除步骤名和秒数一个字不多。
    # 计时钟每问一次交易所另走一秒，和判断用的钟分开，各步的起点也就分得清。
    getattr(fixture[who], api).side_effect = lambda *a: fixture[3].__setitem__(0, at + slow) or reply if fixture[3][0] == at else DEFAULT
    with (patch("ccxt.binanceusdm", return_value=fixture[1]), patch("freqtrade_client.ft_rest_client.FtRestClient", return_value=fixture[2]),
          patch("pathlib.Path.read_bytes", return_value=b'{"exchange":{"key":1,"secret":2},"api_server":{"username":3,"password":4}}'),
          patch.dict("os.environ", RISK_DIR=str(fixture[0])), patch("sys.argv", ["halt"]), patch("os.umask"), patch("ops.risk.halt.Thread"),
          patch("time.monotonic", lambda: fixture[3][0] + len(fixture[1].mock_calls)), patch("time.sleep", side_effect=(fixture[3].__setitem__(0, fixture[3][0] + 6) for _ in "12")),
          pytest.raises(StopIteration)):
        main()
    assert capsys.readouterr().out.splitlines() == log.split("|")

def test_transfer_without_proof_and_recovery(fixture):
    root, ex, ft, now = fixture
    with Guard(root, ex, ft) as g:
        ex.fapiPrivateGetIncome.return_value = [
            dict(asset="USDT", incomeType="TRANSFER", tranId=7, time=104000, income="25")]
        ex.fapiPrivateV2GetAccount.return_value.update(totalMarginBalance="125", totalWalletBalance="125")
        assert g.step() == "ready"
        nav = json.loads(g.journal.read_bytes())["state"]["nav"]
        assert nav["value"] == "1" and nav["shares"] == "125"
    now[0] += 6
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        assert json.loads(g.journal.read_bytes())["state"]["nav"]["shares"] == "125"

def play(fixture, seconds, account, transfers=(), beat=6):
    # account 按秒给出权益、钱包和仓位，止损和交易库跟着仓位走。transfers 是（记账秒、流水可查秒、金额，再加类型和币种），不写就是 USDT 划转。
    # 每拍结果记在 ft.log。返回落锁的秒数和最后一笔净值。
    root, ex, ft, now = fixture
    start = now[0]
    at = lambda i: account(now[0] - start)[i]
    ex.fapiPrivateV2GetAccount.side_effect = lambda: dict(
        multiAssetsMargin=False, totalMarginBalance=str(at(0)), totalWalletBalance=str(at(1)),
        positions=[dict(symbol="AAVEUSDT", positionAmt=str(at(2)))])
    ex.fapiPrivateV3GetPositionRisk.side_effect = lambda: [dict(symbol="AAVEUSDT", positionAmt=str(at(2)))]
    ex.fapiPrivateGetOpenAlgoOrders.side_effect = lambda: [dict(
        symbol="AAVEUSDT", algoId=9, algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET",
        workingType="MARK_PRICE", quantity=str(-at(2)), triggerPrice="110")] * bool(at(2))
    ft.status.side_effect = lambda: [dict(pair="AAVE/USDT:USDT", is_short=True, amount=-at(2), trade_id=5,
                                          orders=[dict(order_id="9", is_open=True)])] * bool(at(2))
    ex.fapiPrivateGetIncome.side_effect = lambda q: [row for row in (
        dict(dict(incomeType="TRANSFER", asset="USDT"), tranId=ms, time=(start + ms) * 1000, income=str(amount),
             **dict(zip(("incomeType", "asset"), more)))
        for ms, seen, amount, *more in transfers if now[0] - start > seen)
        if q["startTime"] <= row["time"] <= q["endTime"] and q.get("incomeType") in (None, row["incomeType"])]
    with Guard(root, ex, ft) as g:
        while now[0] - start < seconds:
            ft.log(g.step())
            if g.halted:
                return now[0] - start, None
            now[0] += beat
        return None, json.loads(g.journal.read_bytes())["state"]["nav"]

@pytest.mark.parametrize("held", [0, -1])
@pytest.mark.parametrize("amount", [-25, -.5, .5, 50])
@pytest.mark.parametrize("money,row", [(200, 3806), (3806, 200), (3806, 3806), (260, 260)])
def test_late_transfer(fixture, amount, money, row, held):
    # 提现和入金，余额与流水各自晚到或同时晚到，有仓没仓都不算盈亏，对平以后照常放行。
    at, nav = play(fixture, 4000, lambda t: (100 + amount * (t > money),) * 2 + (held,), [(200, row, amount)], 60)
    assert at is None and (nav["value"], nav["peak"], nav["away"][0], len(nav["ledger"])) == ("1", "1", "0", 1)

@pytest.mark.parametrize("name,account,transfers", [
    ("插针", lambda t: (100 - 25 * (t > 20), 100, -1), ()),  # 只动浮亏
    ("止损已成交，亏损流水还没到", lambda t: (100 - 25 * (t > 20), 100 - 25 * (t > 20), -(t <= 20)), ()),
    ("止损已成交，钱包晚一拍才扣", lambda t: (100 - 25 * (t > 26), 100 - 25 * (t > 26), -(t <= 20)), ()),
    ("提现在途时插针", lambda t: (100 - 10 * (t > 8) - 20 * (t > 20), 100 - 10 * (t > 8), -1), [(8, 999, -10)]),
])
def test_real_loss_locks_on_the_same_beat(fixture, name, account, transfers):
    # 真亏一拍不等。前三种的落锁时刻和只看总权益时相同。
    first = next(t for t in range(0, 60, 6) if account(t)[0] <= 80)
    assert play(fixture, 60, account, transfers)[0] == first

FEE, PNL, COST = "FUNDING_FEE", "REALIZED_PNL", "COMMISSION"


def test_transfer_delay_preserves_higher_peak(fixture):
    # 浮盈把峰值推到 1.2。平仓先见 50 的划入，到账后 150 份，下一拍浮亏到 0.96 必须锁。
    beats = [(120, 100, -.1), (100, 100, 0), (150, 150, 0), (144, 150, -.1)]
    at, _ = play(fixture, 24, lambda t: beats[t // 6], [(5, 5, 50)])
    assert at == 18
    assert [c.args[0] for c in fixture[2].log.call_args_list] == ["ready", "hold", "ready", "halt"]


@pytest.mark.parametrize("amount,first,second,want", [
    pytest.param(401, 802, 1203, "ready", id="deposit"),
    pytest.param(-401, 802, 401, "ready", id="withdrawal"),
    pytest.param(401, 1203, 1203, "ready", id="balance-first"),
    pytest.param(401, 802, 641, "halt", id="loss-before-deposit"),
    pytest.param(-401, 802, 641, "halt", id="loss-before-withdrawal"),
    pytest.param(401, 802, 802, "hold", id="still-waiting"),
])
def test_exit_between_transfer_and_balance(fixture, amount, first, second, want):
    # 105 秒记划转，106 秒平仓。流水和余额分两拍读到，中间重启，流水只返回一次。
    root, ex, ft, now = fixture
    root, now[0] = root / "转账", 100
    account = ex.fapiPrivateV2GetAccount.return_value
    account.update(totalMarginBalance="802", totalWalletBalance="802", positions=[dict(symbol="ETHUSDT", positionAmt="-0.1")])
    row = dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=105000, income=str(amount))
    with Guard(root, ex, ft) as g:
        assert g.step(init=True) == "initialized"
        now[0] = 106
        account.update(totalMarginBalance=str(first), totalWalletBalance=str(first), positions=[])
        ex.fapiPrivateGetIncome.return_value = [row] if first == 802 else []
        state = g.step()
        nav = json.loads(g.journal.read_bytes())["state"]["nav"]
        assert (state, nav["sure"], nav["shares"], nav["value"], nav["peak"], nav["locked"]) == ("hold", False, "802", "1", "1", False)
        assert not g.writer.tell() and not (root / "halt").exists()
    now[0] = 112
    account.update(totalMarginBalance=str(second), totalWalletBalance=str(second))
    ex.fapiPrivateGetIncome.return_value = [] if first == 802 else [row]
    with Guard(root, ex, ft) as g:
        assert g.step() == want
        nav = json.loads(g.journal.read_bytes())["state"]["nav"]
        assert nav["peak"] == "1" and len(nav["ledger"]) == int(want == "ready")
        assert len(nav.get("unposted", [])) == int(want != "ready")
        assert nav["shares"] == (str(second) if want == "ready" else "802")
        assert nav["value"] == ("641/802" if want == "halt" else "1")
        assert nav["sure"] == bool((root / ".writer").read_bytes()) == (want == "ready")
        assert nav["locked"] == (root / "halt").exists() == (want == "halt")
    if want == "halt":
        now[0] += 6
        account.update(totalMarginBalance="1203", totalWalletBalance="1203")
        with Guard(root, ex, ft) as g:
            assert g.step() == "halt" and (root / "halt").exists() and not (root / ".writer").read_bytes()


@pytest.mark.parametrize("beat,held,beats,rows,want,value", [
    # 空仓转出，流水晚一拍：不论多少都不算亏，对平前不放行。
    (6, 0, [(797, 797)] * 2, [(17, 18, -5)], "hold ready", "401/500"),
    (6, 0, [(752, 752)] * 2, [(17, 18, -50)], "hold ready", "401/500"),
    # 浮亏到线，同时转入，流水晚一拍：先到的钱盖不住浮亏，当拍就锁。
    (6, -.1, [(798, 802)], [], "halt", None),
    (6, -.1, [(803, 807)], [(17, 18, 5)], "halt", None),
    (6, -.1, [(848, 852)], [(17, 18, 50)], "halt", None),
    (6, -.1, [(803, 807)], [(17, 18, 5), (17, 17, "查不到", FEE)], "halt", None),
    # 真实交收算盈亏，不改份额。资金费按整点记账、稍后才扣，流水晚到就等。手续费用别的币付，与钱包无关。
    (6, -.1, [(801, 801)], [(3, 17, -1, FEE), (17, 17, -.002, COST, "BNB")], "ready", "801/1000"),
    (6, -.1, [(801, 801)] * 2, [(17, 18, -1.0000003, FEE)], "hold ready", "801/1000"),
    (6, -.1, [(797, 797)], [(17, 17, -5, FEE)], "halt", None),
    (6, -.1, [(797, 797)] * 2, [(17, 18, -5, FEE)], "hold halt", None),
    (6, -.1, [(803, 803)], [(17, 17, -4, FEE), (17, 18, 5)], "halt", None),
    # 用过的流水不能再拿去解释同额的转出，别的划转也不当交收，建账前的转入晚到也不再计。两小时对不上，多算划入，少算亏。
    (6, -.1, [(801, 801), (800, 800), (800, 800)], [(3, 17, -1, FEE), (23, 24, -1)], "ready hold ready", "801/1000"),
    (6, -.1, [(797, 797)], [(17, 17, -5, "INTERNAL_TRANSFER")], "hold", "401/500"),
    (6, 0, [(802, 802)], [(-78183, -1, 100)], "ready", "401/500"),
    (3700, -.1, [(801, 801)] * 3, [], "hold hold ready", "801/1000"),
    (3700, -.1, [(1203, 1203)] * 4, [], "hold hold ready ready", "401/500"),
    (3700, -.1, [(1203, 1203, 0)] * 4, [], "hold hold ready ready", "401/500"),
    (6, -.1, [(1203, 1203, 0)] * 3, [(17, 24, 406)], "hold hold halt", None),
    (6, -.1, [(1203, 1203, 0), (1198, 1198, 0), (1198, 1198, 0)], [(17, 24, 401), (23, 23, -5)], "hold hold ready", "401/500"),
    (6, -.1, [(1203, 1203, 0), (1202, 1202, 0), (1202, 1202, 0)], [(17, 24, 401), (23, 23, -1, FEE)], "hold hold ready", "801/1000"),
    (6, -.1, [(1203, 1203)] + [(1202, 1202, 0)] * 3, [(17, 24, 401)], "hold hold hold ready", "801/1000"),
    (6, -.1, [(807, 807, -.05), (802, 802, 0)], [], "hold halt", None),
    (6, -.1, [(800, 800, 0)], [(17, 17, -401)], "halt", None),  # 只扣了 2，不能拿还没扣的 401 抵亏
    # 平仓：真亏当拍入账，流水没来的下一拍认账，认过账才来的流水不能拿去解释后来的转出。钱包晚两拍才扣，也照样锁。
    # 和划转撞在一起，流水到了照流水分，同额也不互抵，混着划转的净值不抬峰值。
    (6, -.1, [(800.005, 800.005, 0)] * 2, [(17, 17, -.01, COST)], "hold ready", "160001/200000"),
    (6, -.1, [(802, 802, 0)] * 2 + [(797, 797, 0)], [(17, 29, -5, PNL)], "ready ready halt", None),
    (6, -.1, [(801, 801, 0)] * 3 + [(800, 800, 0)] * 2, [(17, 30, -1, PNL), (35, 36, -1)], "hold ready ready hold ready", "801/1000"),
    (6, -.1, [(802, 802, 0)], [(17, 17, -4.99, PNL), (17, 17, -.01, COST), (17, 18, 5)], "halt", None),
    (6, -.1, [(807, 807), (802, 802, 0)], [(17, 99, 5), (23, 99, -5, PNL)], "hold halt", None),
    (6, -.1, [(1103, 1103, 0)] * 3, [(17, 18, 1, PNL), (17, 24, 300)], "hold hold ready", "803/1000"),
    # 减仓与划转同拍：亏损流水晚到也不漏锁；转出和资金费对平不能误锁。
    (6, -.1, [(801, 801, -.05)], [(17, 17, 5), (17, 18, -6, PNL)], "halt", None),
    (6, -.1, [(778, 778, 0)], [(17, 17, -25), (17, 17, 1, FEE)], "ready", "803/1000"),
    # 加仓只有手续费，同拍少掉的其余是转出。
    (6, -.1, [(796.99, 796.99, -.2)] * 2, [(17, 17, -.01, COST), (17, 18, -5)], "hold ready", "80199/100000"),
])
def test_wallet_moves_must_match_the_records(fixture, beat, held, beats, rows, want, value):
    # 份额 1000、峰值 1，真亏到权益和钱包都是 802 并稳定，日本时间 06:45。
    fixture[3][0] = 78300 - 3 * beat
    beats = [(1000, 1000, held - .1), (802, 802, held), (802, 802, held)] + [(*b, held)[:3] for b in beats]
    _, nav = play(fixture, beat * len(beats), lambda t: beats[t // beat],
                  [(-1, -1, 900), (5, 5, -198, PNL), *rows], beat)
    assert [c.args[0] for c in fixture[2].log.call_args_list][3:] == want.split() and (nav or {}).get("value") == value
    assert bool((fixture[0] / ".writer").read_bytes()) == want.endswith("ready") and fixture[2].stopbuy.called == (nav is None)


@pytest.mark.parametrize("amount,side,quantity", [("-0.1", "BUY", "0.1"), ("1000", "SELL", "1000"), ("-0.00012345", "BUY", "0.00012345")])
def test_stray_position_is_closed_after_a_minute(fixture, amount, side, quantity):
    # 交易所有、交易库没有：满 60 秒才平，只减仓，只发一次；交易库读不到或中途入库就不动手。
    root, ex, ft, now = fixture
    row = dict(symbol="AAVEUSDT", positionAmt=amount)
    ex.fapiPrivateV3GetPositionRisk.return_value = [row]
    with Guard(root, ex, ft) as g:
        for _ in range(10):
            assert g.step() == "hold"
            now[0] += 6
        ex.fapiPrivatePostOrder.assert_not_called()
        ft.status.return_value = None
        g.step()
        ex.fapiPrivatePostOrder.assert_not_called()
        ft.status.return_value = []
        g.step()
        ex.fapiPrivatePostOrder.assert_called_once_with(
            dict(symbol="AAVEUSDT", side=side, type="MARKET", quantity=quantity, reduceOnly="true"))
        now[0] += 6
        g.step()
        assert ex.fapiPrivatePostOrder.call_count == 1
        ex.fapiPrivateV3GetPositionRisk.return_value = []
        now[0] += 6
        assert g.step() == "ready" and not g.astray


def test_known_or_late_booked_position_is_left_alone(fixture):
    root, ex, ft, now = fixture
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    with Guard(root, ex, ft) as g:
        for second in range(0, 300, 6):
            if second == 48:
                ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[])]
            g.step()
            now[0] += 6
        ex.fapiPrivatePostOrder.assert_not_called()


def test_stray_position_is_closed_while_halted(fixture):
    root, ex, ft, now = fixture
    (root / "halt").write_bytes(b"{}")
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="0.1")]
    with Guard(root, ex, ft) as g:
        for _ in range(11):
            assert g.step() == "halt"
            now[0] += 6
        ex.fapiPrivatePostOrder.assert_called_once()


def test_ten_minutes_without_permit_is_reported_once(fixture):
    root, ex, ft, now = fixture
    kinds = lambda: [json.loads(p.read_bytes())["kind"] for p in (root / "events").glob("*.json")]
    ex.fapiPrivateGetOpenAlgoOrders.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        for _ in range(100):
            assert g.step() == "hold"
            now[0] += 6
        assert not kinds()
        for _ in range(50):
            g.step()
            now[0] += 6
        assert kinds() == ["stuck"]
        ex.fapiPrivateGetOpenAlgoOrders.side_effect = None
        assert g.step() == "ready" and g.paused is None


@pytest.mark.parametrize("halted", [False, True])
@pytest.mark.parametrize("config", [{"state": "running", "dry_run": True}, {"state": "running"}])
def test_drill_never_touches_the_real_account(fixture, halted, config):
    # 演练的交易库是空的，守护读的是正式账户：真仓在，一张单也不发。
    root, ex, ft, now = fixture
    if halted: (root / "halt").write_bytes(b"{}")
    ft.show_config.return_value = config
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="0.1")]
    with Guard(root, ex, ft) as g:
        for _ in range(40):
            assert g.step() == ("halt" if halted else "hold")
            now[0] += 6
        ex.fapiPrivatePostOrder.assert_not_called()


def test_other_asset_does_not_freeze_nav(fixture):
    root, ex, ft, now = fixture
    ex.fapiPrivateGetIncome.return_value = [dict(asset="BNB", incomeType="TRANSFER", tranId=13, time=101000, income="17")]
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        now[0] += 6
        assert g.step() == "ready"  # 下一拍还查得到同一条，不重复记
        assert [row["amount"] for row in json.loads(g.journal.read_bytes())["state"]["nav"]["ledger"]] == ["0"]
        now[0] += 6
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        assert g.step() == "halt"
        assert (root / "halt").exists() and not (root / ".writer").read_bytes()


@pytest.mark.parametrize("live,config,sent", [
    ("1", dict(dry_run=False), 1), ("0", dict(dry_run=False), 0), ("1", dict(dry_run=True), 0), ("1", {}, 0),
    ("0", None, 0), ("1", None, 1),
])
def test_halt_no_reply(fixture, monkeypatch, live, config, sent):
    # 正式守护重启后一次也连不上，仍须接管。明示演练、配置缺项都不许发。
    root, ex, ft, now = fixture
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", live)
    ft.show_config.side_effect = [TimeoutError if config is None else dict(config, state="running")]
    with Guard(root, ex, ft) as g:
        assert g.step() == ("hold" if config is None else "ready")
        ft.stopbuy.side_effect = ft.status.side_effect = ft.show_config.side_effect = TimeoutError
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "79"
        ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
        now[0] += 6
        for gap in (0, 179):
            now[0] += gap
            assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_not_called()
        now[0] += 1
        assert g.step() == "halt"
        assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["空"])] * sent
        assert not (root / ".writer").read_bytes()

@pytest.mark.parametrize("restart", [False, True])
def test_full_disk_at_the_line(fixture, monkeypatch, restart):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    ft.show_config.side_effect = ft.status.side_effect = TimeoutError
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    with ExitStack() as stack:
        g = stack.enter_context(Guard(root, ex, ft))
        with patch("os.fsync", side_effect=OSError(errno.ENOSPC, "盘满")):
            assert g.step() == "halt" and (root / "halt").exists()
            if restart:
                stack.close()
                g = stack.enter_context(Guard(root, ex, ft))
            for gap in (6, 173, 7):
                now[0] += gap
                assert g.step() == "halt" and not (root / ".writer").read_bytes()
                if gap != 7: ex.fapiPrivatePostOrder.assert_not_called()
            ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])
            assert not list(root.rglob("tmp*"))
        now[0] += 6
        assert g.step() == "halt"
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt"
    [alert] = [p for p in (root / "events").glob("*.json") if json.loads(p.read_bytes())["kind"] == "halt"]
    assert json.loads(alert.read_bytes())["id"] == alert.stem and (root / "halt").exists()


@pytest.mark.parametrize("live,dry", [("1", False), ("0", False), ("1", True)])
def test_restart_full_disk_with_two_exits(fixture, monkeypatch, live, dry):
    # 到线时写盘失败，进程重启。两笔在途还有 0.03 和 0.01，仓从 0.12 变成 0.1。
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", live)
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    ft.status.side_effect = TimeoutError
    ft.show_config.return_value = dict(state="running", dry_run=dry)
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="DOGEUSDT", positionAmt="0.12")]
    with Guard(root, ex, ft) as g, patch("os.fsync", side_effect=OSError(errno.ENOSPC, "盘满")):
        assert g.step() == "halt"
        assert (root / "halt").samefile(g.tip)
    now[0] += 6
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt"
        ex.fapiPrivateV3GetPositionRisk.return_value[0]["positionAmt"] = "0.1"
        ex.fapiPrivateGetOpenOrders.return_value = [dict(CLOSE["多"], reduceOnly=True, status=status, origQty=q, executedQty=done)
            for status, q, done in [("PARTIALLY_FILLED", "0.05", "0.02"), ("NEW", "0.01", "0")]]
        ex.reset_mock()
        now[0] += 180
        assert g.step() == "halt" and not (root / ".writer").read_bytes()
        send = live == "1" and not dry
        assert ex.fapiPrivatePostOrder.call_args_list == [call(dict(CLOSE["多"], quantity="0.06"))] * send
        if send:
            assert [c[0] for c in ex.mock_calls] == ["fapiPrivateGetOpenOrders", "fapiPrivateGetOpenAlgoOrders", "fapiPrivateV3GetPositionRisk", "fapiPrivatePostOrder"]
        assert not list(root.rglob("tmp*")) and (root / "halt").exists()
        assert sum(json.loads(p.read_bytes())["kind"] == "halt" for p in (root / "events").glob("*.json")) == 1
        ft.forceexit.assert_not_called()


def test_halt_marker_survives_lost_notification(fixture):
    root, ex, ft, now = fixture
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    def full(path, data, write=halt.put):
        if path.parent == root / "events": raise OSError(errno.ENOSPC, "盘满")
        write(path, data)
    with Guard(root, ex, ft) as g, patch.object(halt, "put", full):
        assert g.step() == "halt"
        with pytest.raises(OSError): g.event("unlock", "假解锁")
    marker = (root / "halt").read_bytes()
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt"
    assert (root / "halt").read_bytes() == (root / "events" / (json.loads(marker)["id"] + ".json")).read_bytes() == marker


def test_write_the_locked_book_even_if_link_fails(fixture):
    root, ex, ft, now = fixture
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    def full(path, data, write=halt.put):
        if path.name == "halt": raise OSError(errno.ENOSPC, "盘满")
        write(path, data)
    with Guard(root, ex, ft) as g, patch.object(halt, "put", full), patch("os.link", side_effect=OSError):
        assert g.step() == "halt"
        assert json.loads(g.journal.read_bytes())["state"]["nav"]["locked"]
    now[0] += 6
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "100"
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt" and (root / "continuity").exists()


@pytest.mark.parametrize("live,reply", [("1", False), ("1", True), ("0", True)])
def test_halt_takes_over_and_rechecks_each_position(fixture, monkeypatch, live, reply):
    # 连续失联或中途答上一拍，第一仓超时不能漏第二仓，重试前先扣掉在途单。
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", live)
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "78"
    ex.fapiPrivateV3GetPositionRisk.return_value = [
        dict(symbol="DOGEUSDT", positionAmt="100"), dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    ft.status.side_effect = ft.stopbuy.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt"
        now[0] += 179
        if reply: ft.status.side_effect = None
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_not_called()
        ft.status.side_effect = TimeoutError
        now[0] += 2 if reply else 1
        ex.fapiPrivatePostOrder.side_effect = TimeoutError
        assert g.step() == "halt"
        assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["多"]), call(CLOSE["空"])] * (live == "1")
        ex.fapiPrivatePostOrder.reset_mock()
        ex.fapiPrivateGetOpenOrders.return_value = [dict(CLOSE["空"], reduceOnly=True, status="NEW", origQty="0.1", executedQty="0")]
        now[0] += 59
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_not_called()
        now[0] += 1
        assert g.step() == "halt"
        if live == "1": ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["多"])
        else: ex.fapiPrivatePostOrder.assert_not_called()


@pytest.mark.parametrize("live,dry,booked", [("0", False, .1), ("1", True, .1), ("1", False, .1), ("1", False, .01)])
def test_halt_while_bot_answers(fixture, monkeypatch, live, dry, booked):
    # 库外仓在第 180 秒同时到收尾和接管时点。库内仓有止损，且 0.04 正在减，余下只补 0.06。
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", live)
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    ft.show_config.return_value = dict(state="paused", dry_run=dry)
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=booked, trade_id=1, orders=[dict(order_id="9", is_open=True)])]
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="DOGEUSDT", positionAmt="100"), dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="AAVEUSDT", algoId=9, algoStatus="NEW", side="BUY", reduceOnly=True,
        orderType="STOP_MARKET", workingType="MARK_PRICE", quantity="0.1", triggerPrice="110")]
    ex.fapiPrivateGetOpenOrders.return_value = [dict(CLOSE["空"], orderId=12, reduceOnly=True, status="PARTIALLY_FILLED", origQty="0.07", executedQty="0.03")]
    with Guard(root, ex, ft) as g:
        for now[0] in range(106, 106 + 187, 6):
            assert g.step() == "halt"
    early = [call(CLOSE["多"])] + [call(dict(CLOSE["空"], quantity="0.05"))] * (booked == .01)
    expected = early * 2 + [call(CLOSE["多"]), call(dict(CLOSE["空"], quantity="0.06"))]
    assert ex.fapiPrivatePostOrder.call_args_list == (expected if live == "1" and not dry else [])
    ex.fapiPrivateDeleteAlgoOrder.assert_not_called()
    ft.forceexit.assert_not_called()


@pytest.mark.parametrize("live,dry", [("1", False), ("0", False), ("1", True)])
def test_native_exit_when_readback_is_down(fixture, monkeypatch, live, dry):
    # 守护读回故障不能拦住机器人自己撤平，演练不碰真仓。
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", live)
    ft.show_config.return_value = dict(state="paused", dry_run=dry)
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", trade_id=1, amount=.1, is_short=True, orders=[])]
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "79"
    ex.fapiPrivateGetOpenOrders.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt"
    assert ft.forceexit.call_args_list == [call("1", ordertype="market")] * (live == "1" and not dry)
    ex.fapiPrivatePostOrder.assert_not_called()


@pytest.mark.parametrize("api", ["fapiPrivateGetOpenOrders", "fapiPrivateGetOpenAlgoOrders", "fapiPrivateV3GetPositionRisk"])
def test_take_over_waits_for_readback(fixture, monkeypatch, api):
    root, ex, ft, now = fixture
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "1")
    ft.status.side_effect = TimeoutError
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt"
        now[0] += 180
        with patch.object(ex, api, return_value=None):
            assert g.step() == "halt"
            ex.fapiPrivatePostOrder.assert_not_called()
        now[0] += 6
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])


@pytest.mark.parametrize("late", [False, True])
def test_native_and_takeover_share_pending_exit(fixture, monkeypatch, late):
    # 原生退出和接管都可能超时。同一仓不能两条路一起发，另一仓照常撤平。
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    trades = [dict(pair=s + "/USDT:USDT", trade_id=i, amount=.1, is_short=True, orders=[])
              for i, s in enumerate(("AAVE", "ETH"))]
    ft.forceexit.side_effect = ex.fapiPrivatePostOrder.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        ft.status.side_effect = TimeoutError
        assert g.step() == "halt"
        ft.status.side_effect = None
        ft.status.return_value = trades
        if late:  # 接管前六秒原生刚发出
            now[0] += 174
            assert g.step() == "halt"
        for now[0] in (286, 292):
            assert g.step() == "halt"
            assert ft.forceexit.call_args_list == [call(i, ordertype="market") for i in (("0", "1") if late else ("1",))]
            assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["空"])] * (not late)
        if late:  # 原生超时满一分钟仍未平，不能反复抢在接管前重发。
            now[0] = 340
            assert g.step() == "halt"
            ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])


@pytest.mark.parametrize("rejected", [True, False])
def test_takeover_falls_back_to_native(fixture, monkeypatch, rejected):
    from ccxt import InvalidOrder
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    with Guard(root, ex, ft) as g:
        ft.status.side_effect = TimeoutError
        assert g.step() == "halt"
        now[0] += 180
        ft.status.side_effect = None
        ft.status.return_value = [dict(pair="AAVE/USDT:USDT", trade_id=1, amount=.1, is_short=True, orders=[])]
        if rejected: ex.fapiPrivatePostOrder.side_effect = InvalidOrder("拒单")
        else: ex.fapiPrivateGetOpenOrders.side_effect = TimeoutError
        assert g.step() == "halt"
    assert ex.fapiPrivatePostOrder.call_count == int(rejected)
    ft.forceexit.assert_called_once_with("1", ordertype="market")


def test_take_over_does_not_repeat_an_unanswered_exit(fixture, monkeypatch):
    # 第 174 秒库外仓刚发过减仓没回音，第 180 秒接管不能再发一次。
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    ex.fapiPrivatePostOrder.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        for second in range(0, 241, 6):
            now[0] = 106 + second
            ft.status.side_effect = None if 114 <= second < 180 else TimeoutError
            assert g.step() == "halt"
            assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["空"])] * ((second >= 174) + (second >= 240))


@pytest.mark.parametrize("halt", [False, True])
def test_stray_waits_for_same_amount_and_readable_books(fixture, halt):
    # 数量变了重新数。交易库或 dry_run 读不到，满了 60 秒也不动手，读到了才平。没平掉隔 60 秒再发，全停也一样。
    root, ex, ft, now = fixture
    if halt: (root / "halt").write_bytes(b"{}")
    at = []
    ex.fapiPrivatePostOrder.side_effect = lambda order: at.append((now[0] - 106, order["quantity"], order["reduceOnly"]))
    ex.fapiPrivateV3GetPositionRisk.side_effect = lambda: [dict(symbol="AAVEUSDT", positionAmt="0.1" if now[0] < 106 + 54 else "0.2")]
    ft.status.side_effect = lambda: None if now[0] == 106 + 114 else []
    ft.show_config.side_effect = lambda: {}[0] if now[0] == 106 + 120 else dict(state="running", dry_run=False)
    with Guard(root, ex, ft) as g:
        for now[0] in range(106, 106 + 200, 6):
            assert g.step() == ("halt" if halt else "hold")
    assert at == [(126, "0.2", "true"), (186, "0.2", "true")]

def test_unfinished_halt_is_reported_after_ten_minutes(fixture):
    # 全停后平不掉，满 10 分钟提醒一次。平掉了重新算，不把平着的时间算进去。
    root, ex, ft, now = fixture
    (root / "halt").write_bytes(b"{}")
    ft.show_config.return_value = dict(state="paused", dry_run=False)
    stuck = lambda: [e["ts"] - 106 for p in (root / "events").iterdir() if (e := json.loads(p.read_bytes()))["kind"] == "stuck"]
    ex.fapiPrivateV3GetPositionRisk.side_effect = lambda: [dict(symbol="AAVEUSDT", positionAmt="0.1")] * (not 136 <= now[0] < 106 + 900)
    with Guard(root, ex, ft) as g:
        for now[0] in range(106, 106 + 1500, 30):
            assert g.step() == ("flat" if 136 <= now[0] < 106 + 900 else "halt") and not stuck()
        for now[0] in range(106 + 1500, 106 + 3000, 30):
            assert g.step() == "halt"
    assert stuck() == [1500]


def steps(fixture, beats, beat=6):
    """分步加减仓那几秒。一拍一段：交易所的仓, 交易库的仓, 交易所的止损单（编号:数量）, 库里记着的止损编号。返回每拍状态和守护发出去的动作。"""
    root, ex, ft, now = fixture
    did, start = [], now[0]
    ex.fapiPrivatePostOrder.side_effect = lambda q: did.append(f"{q['side']} {q['quantity']}" if (q["type"], q["reduceOnly"]) == ("MARKET", "true") else "不是只减仓")
    ex.fapiPrivateDeleteAlgoOrder.side_effect = lambda q: did.append(f"撤 {q['algoId']}")
    ft._post.side_effect = lambda path: did.append(path)
    with Guard(root, ex, ft) as g:
        for i, (held, booked, hung, known) in enumerate(beats):
            now[0] = start + i * beat
            ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="ETHUSDT", positionAmt=held)] if held else []
            ft.status.return_value = [dict(pair="ETH/USDT:USDT", is_short=False, amount=booked, trade_id=5, orders=[dict(order_id=k, is_open=True) for k in known])] if booked else []
            ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="ETHUSDT", algoId=int(k), algoStatus="NEW", side="SELL", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity=q, triggerPrice="1600") for k, q in hung.items()]
            did.append(g.step())
    ft.forceexit.assert_not_called()
    ft.stopbuy.assert_not_called()
    return did


BEFORE, AFTER = ("0.089", .089, {"1": "0.089"}, "1"), ("0.332", .332, {"2": "0.332"}, "2")

@pytest.mark.parametrize("beats,want", [
    # 加仓：成交还没入库，旧止损撤了新的没挂，新的挂上还没入库。每样停几拍，都不满一分钟：只停发许可，不平仓、不下单、不撤单。
    ([BEFORE, *[("0.332", .089, {"1": "0.089"}, "1")] * 3, *[("0.332", .332, {}, "")] * 3, *[("0.332", .332, {"2": "0.332"}, "")] * 3, AFTER], "ready " + "hold " * 9 + "ready"),
    # 减仓：旧止损数量大，只减仓，照样护得住全仓，不停。撤旧挂新那几拍才停。
    ([("0.178", .178, {"1": "0.178"}, "1"), *[("0.089", .178, {"1": "0.178"}, "1")] * 3, ("0.089", .089, {"1": "0.178"}, "1"), *[("0.089", .089, {}, "")] * 3, ("0.089", .089, {"2": "0.089"}, "2")], "ready hold hold hold ready hold hold hold ready"),
    # 加仓被交易所拒了、钱不够没加：两边都没变，止损还在，照常。
    ([BEFORE] * 4, "ready ready ready ready"),
], ids=["add", "cut", "not-added"])
def test_step_in_flight(fixture, beats, want):
    assert " ".join(steps(fixture, beats)) == want
    assert not [e for e in (json.loads(p.read_bytes()) for p in (fixture[0] / "events").iterdir()) if "守护收尾" in e["reason"]]


def test_step_without_stop_for_a_minute(fixture):
    # 两边数量一样、新止损一直没挂上：平仓归 Freqtrade（策略报 uncovered），守护不抢着平，只停发许可，满 10 分钟提醒。平掉了就恢复。
    beats = [BEFORE, *[("0.332", .332, {}, "")] * 21, ("", 0, {}, "")]
    assert steps(fixture, beats, 30) == ["ready", *["hold"] * 21, "ready"]
    assert [json.loads(p.read_bytes())["kind"] for p in (fixture[0] / "events").iterdir()] == ["stuck"]


@pytest.mark.parametrize("beats,want", [
    # 加仓没回音，交易库一直没记上，多出来的没有止损。满 60 秒只平多出来的，库里那份和它的止损不动。
    ([BEFORE, *[("0.332", .089, {"1": "0.089"}, "1")] * 3, BEFORE], "ready hold hold SELL 0.243 hold ready"),
    # 没平成，隔 60 秒再平。
    ([BEFORE, *[("0.332", .089, {"1": "0.089"}, "1")] * 5, BEFORE], "ready hold hold SELL 0.243 hold hold SELL 0.243 hold ready"),
    # 满一分钟以前入了库，不平。
    ([BEFORE, *[("0.332", .089, {"1": "0.089"}, "1")] * 2, AFTER], "ready hold hold ready"),
    # 减仓没回音，旧止损还护着：叫 Freqtrade 对账，不下单。
    ([("0.178", .178, {"1": "0.178"}, "1"), *[("0.089", .178, {"1": "0.178"}, "1")] * 3, ("0.089", .089, {"1": "0.178"}, "1")], "ready hold hold trades/5/reload hold ready"),
], ids=["add-lost", "add-lost-retry", "add-late", "cut-lost"])
def test_step_without_answer(fixture, beats, want):
    assert " ".join(steps(fixture, beats, 30)) == want


@pytest.mark.parametrize("side,other", [("SELL", "BUY"), ("BUY", "SELL")], ids=["long", "short"])
@pytest.mark.parametrize("flying,sent", [
    ([], "0.243"), ([("0.243", "0")], None), ([("0.3", "0")], None),
    ([("0.243", "0.193")], "0.193"), ([("0.1", "0")], "0.143"), ([("0.1", "0"), ("0.143", "0")], None), ([("0.1", "0.05"), ("0.05", "0")], "0.143"),
    ([("0.243", None)], None), ([("0.1", "0.11")], None),  # 余量读不清，等
    ([("0.243", "0", dict(type="LIMIT"))], "0.243"), ([("0.243", "0", dict(symbol="AAVEUSDT"))], "0.243"),
    ([("0.243", "0", dict(side="other"))], "0.243"), ([("0.243", "0", dict(reduceOnly=False))], "0.243"),
])
def test_extra_already_being_closed(fixture, side, other, flying, sent):
    # 平多余那一截的市价单还在撮合，只补发差的。在路上的加补发的不许超过多出来的，不然平到库里管着的那份。
    root, ex, ft, now = fixture
    sign, start = "-" * (side == "BUY"), now[0]
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="ETHUSDT", positionAmt=sign + "0.332")]
    ft.status.return_value = [dict(pair="ETH/USDT:USDT", is_short=side == "BUY", amount=.089, trade_id=5, orders=[dict(order_id="1", is_open=True)])]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="ETHUSDT", algoId=1, algoStatus="NEW", side=side, reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity="0.089", triggerPrice="1600")]
    rows = [dict(dict(symbol="ETHUSDT", orderId=31 + i, side=side, type="MARKET", reduceOnly=True, status="PARTIALLY_FILLED" if done != "0" else "NEW", origQty=q, executedQty=done), **(more[0] if more else {}))
            for i, (q, done, *more) in enumerate(flying)]
    ex.fapiPrivateGetOpenOrders.return_value = [dict(r, side=other if r["side"] == "other" else r["side"]) for r in rows]
    with Guard(root, ex, ft) as g:
        for now[0] in range(start, start + 66, 6): assert g.step() == "hold"
    assert ex.fapiPrivatePostOrder.call_args_list == ([call(dict(symbol="ETHUSDT", side=side, type="MARKET", quantity=sent, reduceOnly="true"))] if sent else [])
    ex.fapiPrivateDeleteAlgoOrder.assert_not_called()


@pytest.mark.parametrize("fault", ["detail", "error", "orders"])
def test_halt_preserves_native_exits(fixture, monkeypatch, fault):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    ft.status.return_value = [dict(pair=s + "/USDT:USDT", trade_id=i, amount=.1, is_short=True, orders=[])
                              for i, s in enumerate(("AAVE", "ETH"))]
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    if fault != "orders":
        ft.show_config.return_value = {fault: "Service Unavailable"}
    else:
        ex.fapiPrivateGetOpenOrders.return_value = [None, dict(CLOSE["空"], reduceOnly=True, status="NEW", origQty=".1", executedQty="0")]
    with Guard(root, ex, ft) as g:
        for now[0] in (106, 286):
            assert g.step() == "halt"
    # 异常回包不挡原生撤平，能辨认的在途单仍须等；守护接管先读清订单。
    # 第二拍已由接管平 0 号仓，交易所没有的 1 号仍交给原生。
    ids = ("1", "1") if fault == "orders" else ("0", "1", "1")
    assert ft.forceexit.call_args_list == [call(i, ordertype="market") for i in ids]
    assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["空"])] * (fault != "orders")


def test_pending_deposit_preserves_floating_peak(fixture):
    beats = [(100, 100, -.1), (130, 100, -.1), (105, 105, -.1)]
    at, _ = play(fixture, 18, lambda t: beats[t // 6], [(5, 5, 5)])
    assert at == 12
    assert [c.args[0] for c in fixture[2].log.call_args_list] == ["ready", "hold", "halt"]
