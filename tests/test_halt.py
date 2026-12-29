import errno, fcntl, json, os, subprocess, sys, time
from threading import Timer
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
    ft.show_config.return_value = {"state": "running", "dry_run": False, "margin_mode": "isolated"}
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
    # 非 USDT 划转只记一次零额，照常发许可，浮亏到线照常锁。
    ex.fapiPrivateGetIncome.return_value = [dict(asset="BNB", incomeType="TRANSFER", tranId=13, time=101000, income="17")]
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        assert int((root / ".writer").read_text()) > now[0]
        with pytest.raises(BlockingIOError), Guard(root, ex, ft):
            pass
        now[0] += 6
        assert g.step() == "ready"
        assert [row["amount"] for row in json.loads(g.journal.read_bytes())["state"]["nav"]["ledger"]] == ["0"]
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


@pytest.mark.parametrize("second,active,want", [
    ({}, ("9", "10"), "ready"),  # 原生补挂出第二张，也合格、也在库里
    ({}, ("9",), "hold"),  # 库外的
    ({"algoId": 9, "triggerPrice": "111"}, ("9",), "hold"),  # 同号异价不能确认保护
    ({"algoId": "9", "quantity": True}, ("9",), "hold"), ({"algoId": "9", "triggerPrice": True}, ("9",), "hold"), ({"algoId": "9", "triggerPrice": "0"}, ("9",), "hold"),
    ({"reduceOnly": False}, ("9", "10"), "hold"), ({"quantity": "0.05"}, ("9", "10"), "hold"),  # 在库里，但不合格
])
def test_second_stop(fixture, second, active, want):
    # 同一仓多挂了一张合格的只减仓止损，不停掉所有币的开仓。
    root, ex, ft, now = fixture
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[dict(order_id=i, is_open=True) for i in active])]
    stop = dict(symbol="AAVEUSDT", algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity="0.1", triggerPrice="110")
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    ex.fapiPrivateV2GetAccount.return_value["positions"] = [dict(symbol="AAVEUSDT", positionAmt="-0.1", isolated=True)]
    if second.get("algoId") == "9": stop.update(second)
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [stop | {"algoId": 9}, stop | {"algoId": 10} | second]
    with Guard(root, ex, ft) as g:
        assert g.step() == want
        if second.get("algoId") == 9:
            ft.show_config.return_value["state"] = "stopped"
            ex.fapiPrivateV3GetPositionRisk.return_value.append(dict(symbol="DOGEUSDT", positionAmt="6"))
            ex.fapiPrivateGetOpenAlgoOrders.return_value[1]["algoId"] = None
            now[0] += 6
            assert g.step() == "hold" and ft.start.call_count == 1
            alerts = {e["ts"]: e["reason"] for p in (root / "events").iterdir() if (e := json.loads(p.read_bytes()))["kind"] == "unresolved"}
            assert "冲突" in alerts[now[0] - 6] and "接管" in alerts.get(now[0], "")


@pytest.mark.parametrize("health,want", [
    (lambda now: {"last_process_ts": now - 120}, "hold"), (lambda now: {"last_process_ts": now - 119}, "ready"),
    (lambda now: {"last_process_ts": None}, "hold"), (lambda now: {}["读不到"], "hold"), (lambda now: {"last_process_ts": now + 3600}, "hold"),
], ids=["stuck", "fresh", "never", "unreadable", "future"])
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


@pytest.mark.parametrize("live,dry,sent", [("1", False, 1), ("1", None, 1), ("1", True, 0), ("0", False, 0)])
@pytest.mark.parametrize("down", ["死了", "卡住"])
@pytest.mark.parametrize("stop", [None, "0.05", "0.1"])
def test_naked_position_when_the_bot_is_gone(fixture, monkeypatch, live, dry, sent, down, stop):
    # 守护独立核实保护持续性。主程序失联、循环卡死时也不能把裸仓时限推迟。
    root, ex, ft, now = fixture
    now[0] += 1000
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", live)
    config = dict(state="running", margin_mode="isolated", dry_run=bool(dry))
    ft.show_config.return_value = config
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[dict(order_id="9", is_open=True)] * bool(stop))]
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="AAVEUSDT", algoId=9, algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity=stop, triggerPrice="110")] * bool(stop)
    ex.fapiPrivatePostOrder.side_effect = TimeoutError
    sent *= stop != "0.1"
    def gone(yes):
        # 死了是每个接口都不应答，卡住是接口照答、心跳停在很久以前。
        ft.health.side_effect = lambda: dict(last_process_ts=0 if yes else now[0])
        for api in (ft.health, ft.status, ft.show_config, ft.stopbuy) if yes and down == "死了" else (): api.side_effect = TimeoutError
        for api in (ft.status, ft.show_config, ft.stopbuy) if not yes else (): api.side_effect = None
    with Guard(root, ex, ft) as g:
        if dry is not None: g.config()
        gone(True)
        for elapsed in range(0, 30, 6):
            assert g.step() == "hold"
            ex.fapiPrivatePostOrder.assert_not_called()
            now[0] += 6
        g.step()
        assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["空"])] * sent
        ex.fapiPrivateGetOpenOrders.return_value = [dict(CLOSE["空"], orderId=31, reduceOnly=True, status="PARTIALLY_FILLED", origQty="0.2", executedQty="0.1")]
        now[0] += 60
        g.step()
        assert ex.fapiPrivatePostOrder.call_count == sent
        ex.fapiPrivateGetOpenOrders.return_value = []
        now[0] += 60
        g.step()
        assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["空"])] * 2 * sent and not (root / "halt").exists()
        assert any("没有止损" in p.read_text() for p in (root / "events").iterdir()) == bool(sent)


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


@pytest.mark.parametrize("restart", [False, True])
def test_full_disk_at_the_line(fixture, monkeypatch, restart):
    root, ex, ft, now = fixture
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "1")
    ft.status.side_effect = TimeoutError
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1")]
    from contextlib import ExitStack
    with patch("os.fsync", side_effect=OSError(errno.ENOSPC, "满了")), ExitStack() as stack:
        g = stack.enter_context(Guard(root, ex, ft))
        assert g.step() == "halt" and (root / "halt").exists()
        if restart:
            stack.close()
            g = stack.enter_context(Guard(root, ex, ft))
            assert g.step() == "halt"
        now[0] += 180
        assert g.step() == "halt" and not list(root.glob("tmp*"))
        ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])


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
            assert g.step() == "flat" and not (root / "halt").exists() and (root / "continuity").exists()
            now[0] += 6


def test_book_older_than_88_days(fixture):
    root, ex, ft, now = fixture
    now[0] += 88 * 86400
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and (root / "continuity").exists()


def test_isolated_before_entry(fixture):
    root, ex, ft, now = fixture
    with Guard(root, ex, ft) as g:
        for mode in ("isolated", "cross", None, "isolated"):
            if mode: ft.show_config.return_value["margin_mode"] = mode
            else: ft.show_config.return_value.pop("margin_mode")
            assert g.step() == ("ready" if mode == "isolated" else "margin")
            assert bool((root / ".writer").read_bytes()) == (mode == "isolated")
            now[0] += 6
        ft.show_config.return_value["margin_mode"] = "cross"
        ft.status.return_value = [{"trade_id": 1}]
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        assert g.step() == "halt"
        ft.forceexit.assert_called_once_with("1", ordertype="market")


def test_venue_isolation(fixture):
    root, ex, ft, now = fixture
    pos = dict(symbol="ETHUSDT", positionAmt=".3")
    ex.fapiPrivateV3GetPositionRisk.return_value = [pos]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="ETHUSDT", algoId=1, algoStatus="NEW",
        side="SELL", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity=".3", triggerPrice="1600")]
    ft.status.return_value = [dict(pair="ETH/USDT:USDT", is_short=False, amount=.3, trade_id=5, orders=[dict(order_id="1", is_open=True)])]
    with Guard(root, ex, ft) as g:
        for positions, good in (([dict(pos, isolated=True)], True), ([dict(pos, isolated=False)], False), ([pos], False),
                                ([], False), ([dict(pos, isolated="false")], False), ([dict(pos, isolated=True)], True)):
            ex.fapiPrivateV2GetAccount.return_value["positions"] = positions
            assert g.step() == ("ready" if good else "margin")
            assert bool((root / ".writer").read_bytes()) == good
            now[0] += 6
        # 同一合约不能以后到的一行抹掉冲突，数量相等只差小数位不拦。
        for rows in (ex.fapiPrivateV2GetAccount.return_value["positions"], ex.fapiPrivateV3GetPositionRisk.return_value):
            seen = []
            for q in (".4", "0", ".30"):
                rows.insert(0, dict(pos, positionAmt=q, isolated=True))
                seen.append((g.step(), bool((root / ".writer").read_bytes())))
                rows.pop(0)
                now[0] += 6
            assert seen == [("margin", False), ("margin", False), ("ready", True)]
        for rows in (ex.fapiPrivateV2GetAccount.return_value["positions"], ex.fapiPrivateV3GetPositionRisk.return_value):
            rows.append(dict(positionAmt="0"))
        assert g.step() != "ready" and not (root / ".writer").read_bytes()
        now[0] += 6
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        assert g.step() == "halt" and (root / "halt").exists()
        ft.forceexit.assert_called_once_with("5", ordertype="market")
        ft.status.return_value = []
        ft.show_config.return_value["state"] = "paused"
        ex.fapiPrivateV3GetPositionRisk.return_value = [dict(positionAmt="0")]
        for _ in range(3):
            now[0] += 30
            assert g.step() == "halt"
        ex.fapiPrivateGetOpenAlgoOrders.return_value = []
        assert (ex.fapiPrivateDeleteAlgoOrder.call_count, g.step()) == (0, "halt")
        ex.fapiPrivateV3GetPositionRisk.return_value = []
        assert g.step() == "flat"


@pytest.mark.parametrize("bad", [None, "symbol", "algoId", "covered", "no-trigger", "infinite", "account", "trigger", "no-pair", "same", "text", "invalid"])
def test_locked_unrelated_order(fixture, bad):
    root, ex, ft, now = fixture
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="ETHUSDT", positionAmt=q) for q in (".4", ".3")] + [dict(symbol="DOGEUSDT", positionAmt="6")]
    ft.status.return_value = [dict(pair="ETH/USDT:USDT", is_short=False, amount=.4, trade_id=9, orders=[dict(order_id="1", is_open=True)])]
    stray = dict(symbol="ETHUSDT", algoId=2, reduceOnly=False, closePosition=False, side="SELL", quantity=".1")
    if bad in ("symbol", "algoId"): del stray[bad]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="ETHUSDT", algoId=1, reduceOnly=True, quantity=".3",
        algoStatus="NEW", orderType="STOP_MARKET", workingType="MARK_PRICE", side="SELL", triggerPrice="1600"),
        stray, dict(symbol="AAVEUSDT", algoId=3, side="BUY", reduceOnly=False, closePosition=False)]
    if bad == "infinite":
        stops = ex.fapiPrivateGetOpenAlgoOrders.return_value
        stops.append(dict(stops[0], triggerPrice=float("inf")))
    if bad == "no-trigger":
        ft.status.return_value[0]["orders"].append(dict(order_id="4", is_open=True))
        stops = ex.fapiPrivateGetOpenAlgoOrders.return_value
        stops.extend([dict(stops[0], triggerPrice="1590"), dict(stops[0], algoId=4, triggerPrice=None)])
    if bad == "covered":
        ex.fapiPrivateV3GetPositionRisk.return_value.append(dict(symbol="AAVEUSDT", positionAmt=".3"))
        ft.status.return_value.append(dict(pair="AAVE/USDT:USDT", is_short=False, amount=.3, trade_id=10, orders=[dict(order_id="4", is_open=True)]))
        stops = ex.fapiPrivateGetOpenAlgoOrders.return_value
        stops.append(dict(stops[0], symbol="AAVEUSDT", algoId=4))
    duplicate = {"no-pair": 3, "same": 3, "text": "3", "invalid": {}}
    account = bad in ("account", "trigger") or bad in duplicate
    if account:
        ex.fapiPrivateV2GetAccount.return_value.update(totalMarginBalance="80" if bad == "trigger" else "100",
            positions=[dict(symbol="AAVEUSDT", positionAmt=".3", isolated=True)])
        stops = ex.fapiPrivateGetOpenAlgoOrders.return_value
        if bad in duplicate: stops.append(dict(stops[-1], algoId=duplicate[bad]))
        stops[2] = dict(stops[0], symbol="AAVEUSDT", algoId=3)
        if bad == "no-pair": del stops[2]["symbol"]
    with Guard(root, ex, ft) as g:
        if not account: g.lock()
        for _ in range(3):
            assert g.step() == ("hold" if account and bad != "trigger" else "halt")
            if bad == "trigger": ex.fapiPrivateV2GetAccount.side_effect = TimeoutError
            now[0] += 30
        ex.fapiPrivatePostOrder.assert_called_once_with(g.close_only("DOGEUSDT", "6"))
        if account: ex.fapiPrivateDeleteAlgoOrder.assert_not_called()
        else: ex.fapiPrivateDeleteAlgoOrder.assert_called_once_with(dict(symbol="AAVEUSDT", algoId=3))


@pytest.mark.parametrize("zero", [0, 1, None, "flip"])
def test_locked_stop_flags(fixture, zero):
    root, ex, ft, now = fixture
    order = dict(symbol="AAVEUSDT", algoId=3, reduceOnly=False, closePosition=False)
    stops = ex.fapiPrivateGetOpenAlgoOrders.return_value = [order, dict(order)]
    if zero in (None, "flip"): stops[1]["algoId"] = "3"
    else:
        stops[zero]["reduceOnly"] = 0
        ex.fapiPrivateV2GetAccount.return_value["positions"] = [dict(symbol="AAVEUSDT", positionAmt=".3")]
    with Guard(root, ex, ft) as g:
        g.lock()
        for oid in (3, "3", 3):
            if zero == "flip": stops[:] = [dict(order, algoId=oid)]
            assert g.step() == "halt"
            now[0] += 30
    assert ex.fapiPrivateDeleteAlgoOrder.call_count == (zero in (None, "flip"))


@pytest.mark.parametrize("bad", ["slow", "id", "quantity"])
def test_locked_stop_check(fixture, bad):
    (root, ex, ft, now), at = fixture, []
    def slow():
        now[0] += 10
        ex.fapiPrivateV2GetAccount.side_effect = None
        raise TimeoutError
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="DOGEUSDT", positionAmt="6")]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="AAVEUSDT", algoId=3, reduceOnly=True)]
    if bad == "slow": ex.fapiPrivateV2GetAccount.side_effect = slow
    if bad == "id": ex.fapiPrivateGetOpenAlgoOrders.return_value.append(dict(symbol="LINKUSDT", algoId={}))
    if bad == "quantity": ex.fapiPrivateV2GetAccount.return_value["positions"] = [dict(symbol="ETHUSDT", positionAmt=None), dict(symbol="AAVEUSDT", positionAmt="0")]
    with Guard(root, ex, ft) as g:
        g.lock()
        ex.fapiPrivatePostOrder.side_effect = lambda q: at.append(now[0] - 106) if q == g.close_only("DOGEUSDT", "6") else None
        for _ in range(21):
            assert g.step() == "halt"
            now[0] += 6
    assert len(at) == 2 and at[0] == 60 and 60 <= at[1] - at[0] < 66
    ex.fapiPrivateDeleteAlgoOrder.assert_called_with(dict(symbol="AAVEUSDT", algoId=3))


def test_self_stopped_bot_is_started_again(fixture):
    root, ex, ft, now = fixture
    with Guard(root, ex, ft) as g:
        ft.show_config.return_value["state"] = "stopped"
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        ft.show_config.return_value["state"] = "running"
        now[0] += 6
        assert g.step() == "ready"
        ft.start.assert_called_once_with()


@pytest.mark.parametrize("why", ["标记在", "硬链接", "账没了", "账没了又重启", "指纹对不上", "磁盘读不出", "多币种"])
def test_line_is_checked_when_the_book_cannot_be_kept(fixture, monkeypatch, why):
    # 账接不上只停发许可。跌不到两成不许动仓，跌到了当拍全停，旧账一个字不改。原来这时一直 hold，跌多少都不停。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    ft.status.return_value = [{"trade_id": 1}]
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold"  # 假交易库里那笔缺字段，不发许可，净值照记
    saved = (root / "journal.ndjson").read_bytes()
    if why == "标记在": (root / "continuity").touch()
    if why == "硬链接": os.link(root / ".tip", root / "continuity")  # deploy.sh 补峰值失败时就这样立断档
    if why == "指纹对不上": (root / ".tip").write_text("0" * 64)
    if why == "多币种": account["multiAssetsMargin"] = True
    if why == "磁盘读不出": monkeypatch.setattr(halt, "snapshot", Mock(side_effect=PermissionError))
    if why.startswith("账没了"): (root / "journal.ndjson").unlink()
    g = Guard(root, ex, ft).__enter__()
    for equity in ("100", "81", "81", "80"):
        if why.endswith("重启") and equity == "81":
            g.__exit__()
            g = Guard(root, ex, ft).__enter__()  # 重启后只能从当时的权益起算，再跌两成也停
            account["totalMarginBalance"] = "100"
            assert g.step() == "hold"
        now[0] += 6
        account["totalMarginBalance"] = equity
        assert g.step() == ("halt" if equity == "80" else "hold") and ft.forceexit.called == (root / "halt").exists() == (equity == "80")
        assert (root / "continuity").exists() == (why not in ("磁盘读不出", "多币种")) and not (root / ".writer").read_bytes()
    g.__exit__()
    if why[:3] != "账没了": assert (root / "journal.ndjson").read_bytes() == saved


@pytest.mark.parametrize("name,reads,income,want", [
    ("坏一拍", ["75", "100"], [], "hold"),  # 接口漏回一个仓，权益假跌，当场再读就好了
    ("真跌到线", ["80", "79"], [], "halt"),
    ("第二次读超时", ["75", TimeoutError], [], "halt"),
    ("第二次流水断了", ["75", "100"], [[], TimeoutError], "halt"),
    ("流水一直断着，坏一拍", ["75", "100"], TimeoutError, "hold"),
    ("流水一直断着，真跌到线", ["75", "75"], TimeoutError, "halt"),
])
def test_line_takes_two_reads(fixture, name, reads, income, want):
    # 到线当场再读全一次，两次都到线、或第二次没读全，都当拍锁、当拍平。只坏一拍的不锁不平，账记第二次的。
    root, ex, ft, now = fixture
    good, waits = ex.fapiPrivateV2GetAccount.return_value, []
    good["positions"] = [dict(symbol="AAVEUSDT", positionAmt="-0.1", isolated=True)]
    ft.status.return_value, ex.timeout = [{"trade_id": 1}], 10000
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold"
        now[0] += 6
        def account():
            waits.append(ex.timeout)
            equity = reads[len(waits) - 1]
            if equity is TimeoutError: raise equity
            return dict(good, totalMarginBalance=equity, positions=[] if equity == "75" else good["positions"])
        ex.fapiPrivateV2GetAccount.side_effect = account
        if income is TimeoutError or income: ex.fapiPrivateGetIncome.side_effect = income
        assert g.step() == want and waits == [10000, 1000] and ex.timeout == 10000
        assert ft.forceexit.called == (root / "halt").exists() == (want == "halt") and not (root / ".writer").read_bytes()
        if name == "坏一拍":
            nav = json.loads(g.journal.read_bytes())["state"]["nav"]
            assert (nav["value"], nav["peak"], nav["held"], nav["at"]) == ("1", "1", {"AAVEUSDT": "-0.1"}, now[0])


@pytest.mark.parametrize("gain", [30, 10, -25])
def test_income_after_gap(fixture, gain):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    account["positions"] = [dict(symbol="AAVEUSDT", positionAmt="-1", isolated=True)]
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        now[0] += 6
        account["totalMarginBalance"] = str(100 + max(0, gain))
        assert g.update(False)
        now[0] += 66
        account.update(totalMarginBalance=str(100 + gain), totalWalletBalance=str(100 + gain), positions=[])
        ex.fapiPrivateGetIncome.side_effect = TimeoutError
        assert not g.update(False) and not g.halted
        now[0] += 66
        assert not g.update(False) and not g.halted
    with Guard(root, ex, ft) as g:
        now[0] += 66
        ex.fapiPrivateGetIncome.side_effect = lambda q: [] if q.get("incomeType") else [
            dict(asset="USDT", incomeType="REALIZED_PNL", tranId=9, time=126000, income=str(gain))]
        g.step()
        nav = json.loads(g.journal.read_bytes())["state"]["nav"]
        assert (g.halted, nav["sure"], nav["value"], nav["shares"]) == (gain < 0, True, {30:"13/10", 10:"11/10", -25:"3/4"}[gain], "100")


def test_real_touch_and_bounce(fixture):
    root, ex, ft, now = fixture
    good = ex.fapiPrivateV2GetAccount.return_value
    good["positions"] = [dict(symbol="AAVEUSDT", positionAmt="-1", isolated=True)]
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        now[0] += 6
        ex.fapiPrivateV2GetAccount.side_effect = [dict(good, totalMarginBalance=v) for v in ("79.9", "80.5")]
        g.step()
        assert g.halted and (root / "halt").exists() and not (root / ".writer").read_bytes()


@pytest.mark.parametrize("side", ["BUY", "SELL"])
def test_guard_does_not_exit_protected_part(fixture, monkeypatch, side):
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr(time, "monotonic", time.time)
    sign = "-" if side == "BUY" else ""
    small = (sign + "0.089", .089, {"1": "0.089"}, "1")
    large = (sign + "0.332", .089, {"1": "0.089"}, "1")
    assert steps(fixture, [small, large, large, large, small], 30) == ["ready", "hold", side + " 0.243", "hold", "hold", "ready"]
    assert sum(json.loads(p.read_bytes())["reason"].startswith("守护收尾") for p in (fixture[0] / "events").glob("*.json")) == 1


@pytest.mark.parametrize("problem", ["流水慢", "断流", "长断流", "提现后亏损", "入金后亏损"])
def test_transfer_during_income_gap(fixture, problem):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    pnl = problem in ("流水慢", "断流")
    gain = .5 if pnl else 0
    flow = -30 if pnl else (50 if problem == "入金后亏损" else -50)
    if pnl: account["positions"] = [dict(symbol="AAVEUSDT", positionAmt="-1", isolated=True)]
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        if problem != "流水慢": ex.fapiPrivateGetIncome.side_effect = TimeoutError
        for at in (112, 118, 124, 130, 136):
            now[0] = at
            wallet = 100 + gain + flow * (at >= 130)
            loss = (12 if flow < 0 else 15) if at == 136 and problem.endswith("亏损") else 0
            account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(wallet-loss), positions=[])
            g.update(False)
            assert g.halted == (at == 136 and problem == "提现后亏损")
        if g.halted:
            assert (root/"halt").exists() and not (root/".writer").read_bytes()
            assert halt.F(g.line["value"]) == halt.F(19,25)
            return
        if problem == "长断流":
            now[0] += 7300
            g.update(False)
            ex.fapiPrivateGetIncome.side_effect = None
            now[0] += 6
            assert not g.update(False) and not g.halted
        now[0] += 6
        rows = [dict(asset="USDT", time=129000, incomeType="TRANSFER", income=str(flow), tranId=8)]
        if gain: rows.append(dict(asset="USDT", time=111000, incomeType="REALIZED_PNL", income=str(gain), tranId=9))
        ex.fapiPrivateGetIncome.side_effect = lambda q: [r for r in rows if q.get("incomeType") in (None, r["incomeType"])]
        g.update(False)
        assert g.halted == (problem == "提现后亏损")
        assert g.line["sure"]
        if problem.endswith("亏损"):
            assert g.line["value"] == ("19/25" if flow < 0 else "9/10")


@pytest.mark.parametrize("why", ["复读补入划转", "复读时反弹", "交收先后到", "流水恢复时反弹", "提现后反弹"])
def test_settle_on_reread(fixture, why):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    account["positions"] = [dict(symbol=s, positionAmt="1", isolated=True) for s in ("AAVEUSDT", "ETHUSDT")]
    def transfer(amount):
        return [dict(asset="USDT", time=111000, incomeType="TRANSFER", income=str(amount), tranId=8)]
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        account["positions"].pop()
        if why.startswith("复读"):
            now[0] += 6
            low = "75" if why == "复读补入划转" else "59"
            ex.fapiPrivateV2GetAccount.side_effect = [dict(account, totalWalletBalance="75", totalMarginBalance=v) for v in (low, "75")]
            ex.fapiPrivateGetIncome.side_effect = [[], [], transfer(-25), transfer(-25)]
            g.update(False)
            assert g.halted == (low == "59")
            if not g.halted: assert g.line["sure"] and g.line["value"] == "1"
            return
        ex.fapiPrivateGetIncome.side_effect = TimeoutError
        if why == "提现后反弹":
            beats = [(100, 100), (100, 100), (50, 50), (38, 50)]
            rows = transfer(-50)
        else:
            beats = [(101, 101), (101, 101), (79, 90)]
            if why == "流水恢复时反弹": beats.insert(2, (101, 101))
            rows = [dict(asset="USDT", time=111000, incomeType="REALIZED_PNL", income="-10", tranId=9)]
        for eq, wallet in beats:
            now[0] += 6
            account.update(totalMarginBalance=str(eq), totalWalletBalance=str(wallet))
            assert not g.update(False)
        if why == "交收先后到": assert g.halted
        if not g.halted:
            now[0] += 6
            account["totalMarginBalance"] = "45" if wallet == 50 else "85"
            ex.fapiPrivateGetIncome.side_effect = lambda q: [r for r in rows if q.get("incomeType") in (None, r["incomeType"])]
            g.update(False)
        assert g.halted and (root / "halt").exists()


def test_high_after_unknown_debit(fixture):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        ex.fapiPrivateGetIncome.side_effect = TimeoutError
        for equity in (90, 120, 120):
            now[0] += 6
            account.update(totalWalletBalance="90", totalMarginBalance=str(equity))
            assert not g.update(False) and not g.halted
        now[0] += 6
        ex.fapiPrivateGetIncome.side_effect = None
        ex.fapiPrivateGetIncome.return_value = [dict(asset="USDT", time=111000, incomeType="TRANSFER", income="-10", tranId=9)]
        assert g.update(False) and not g.halted
        assert g.line["value"] == g.line["peak"] == "4/3"


def test_touch_on_stop_fill(fixture):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    account["positions"] = [dict(symbol=s, positionAmt="1", isolated=True) for s in ("AAVEUSDT", "ETHUSDT")]
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        now[0] += 6
        ex.fapiPrivateV2GetAccount.side_effect = [dict(account, positions=account["positions"][1:], totalWalletBalance="90",
                                                      totalMarginBalance=v) for v in ("79.9", "80.5")]
        g.update(False)
        assert g.halted and (root / "halt").exists()


def test_another_book_does_not_trip_the_line(fixture):
    # 换成另一本账，自己读得通、指纹对不上：份额不是这个账户的，拿来比会当场误平。
    root, ex, ft, now = fixture
    (root / "另一本").mkdir()
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "1000"
    with Guard(root / "另一本", ex, ft) as g: g.step(init=True)
    (root / "journal.ndjson").write_bytes((root / "另一本/journal.ndjson").read_bytes())
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "100"
    now[0] += 6
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not (root / "halt").exists() and not ft.forceexit.called


def test_peak_survives_a_failed_write(fixture, monkeypatch):
    # 出新高那拍账写不下去，下一拍跌回来：高点还在手里，照它判停。
    root, ex, ft, now = fixture
    def full(path, text, write=halt.put):
        if path.name == "journal.ndjson" and now[0] == 106: raise OSError(errno.ENOSPC, "满了")
        write(path, text)
    monkeypatch.setattr(halt, "put", full)
    with Guard(root, ex, ft) as g:
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "125"
        assert g.step() == "hold"
        now[0] += 6
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "100"
        assert g.step() == "halt" and json.loads(g.journal.read_bytes())["state"]["nav"]["peak"] == "5/4"


@pytest.mark.parametrize("equity,want", [("100", "hold"), ("80", "halt")])
def test_line_does_not_wait_for_a_stuck_entry(fixture, monkeypatch, equity, want):
    # 开仓请求占着目录锁不回来：最多等 3 秒，照样比 20% 线，这一拍不发许可。
    root, ex, ft, now = fixture
    clock = iter(range(10 ** 6))
    monkeypatch.setattr("time.monotonic", lambda: next(clock))
    monkeypatch.setattr("time.sleep", lambda _: None)
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = equity
    ft.status.return_value = [{"trade_id": 1}] * (equity == "80")
    entry = os.open(root, os.O_RDONLY)
    fcntl.flock(entry, fcntl.LOCK_SH)
    back = Timer(2, os.close, [entry])  # 旧码会一直等到它放手
    back.start()
    with Guard(root, ex, ft) as g:
        assert g.step() == want and not (root / ".writer").read_bytes() and back.is_alive()
        back.join()
        now[0] += 6
        if want == "hold": assert g.step() == "ready"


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
    ft.status.return_value, ft.show_config.return_value = [], dict(state="running", dry_run=False, margin_mode="isolated")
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
    # 第 48 秒才入库，库里还没止损单，守护不能当成库外仓平掉。
    pytest.param(6, False, "空|" * 8 + "空库裸", "hold记" + " hold" * 49, id="late-booked"),
    # 停发满 10 分钟提醒一次，恢复过就重新算。超表示止损接口超时，末拍恢复。
    pytest.param(6, False, "超|" * 150, "hold " * 100 + "hold提醒 " + "hold " * 49 + "ready", id="stop-timeout"),
    (300, False, "空库7|空库9|空库7", "hold记 ready hold记 hold hold提醒 hold"),
])
def test_leftovers_of_unanswered_orders(fixture, beat, dry, script, want):
    (root, ex, ft, now), did, gone, start = fixture, [], set(), fixture[3][0]
    has = lambda mark: mark in script.split("|")[min((now[0] - start) // beat, script.count("|"))] and mark not in gone
    def stops():
        if has("超"): raise TimeoutError
        return [dict(symbol=s, algoId=int(m), algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET",
                     workingType="MARK_PRICE", quantity="0.1", triggerPrice="110") for m, s in STOPS.items() if has(m)]
    positions = lambda: [dict(symbol=q["symbol"], positionAmt="-" * (q["side"] == "BUY") + q["quantity"]) for m, q in CLOSE.items() if has(m)]
    ex.configure_mock(**{
        "fapiPrivateV2GetAccount.side_effect": lambda: dict(multiAssetsMargin=False, totalMarginBalance="79" if has("跌") else "100", totalWalletBalance="100", positions=[dict(p, isolated=True) for p in positions()]),
        "fapiPrivateGetOpenOrders.side_effect": lambda: [dict(symbol="AAVEUSDT", orderId=31, side="BUY", type="MARKET",
                                                            reduceOnly=True, status="NEW")] * has("?"),
        "fapiPrivateV3GetPositionRisk.side_effect": positions,
        "fapiPrivateGetOpenAlgoOrders.side_effect": stops,
        "fapiPrivatePostOrder.side_effect": lambda sent: [did.append("平" + m) or gone.add({}["拒"] if has("!") else m) for m, q in CLOSE.items() if q == sent],
        "fapiPrivateDeleteAlgoOrder.side_effect": lambda sent: [did.append("撤" + m) or gone.add(m) for m, s in STOPS.items() if sent == dict(symbol=s, algoId=int(m))]})
    ft.configure_mock(**{
        "status.side_effect": lambda: None if has("x") else [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[] if has("裸") else [dict(order_id="9", is_open=True)])] * has("库"),
        "show_config.side_effect": lambda: dict(state="paused" if ft.stopbuy.called else "running", dry_run=dry, margin_mode="isolated"),
        "forceexit.side_effect": lambda *a, **k: has("空") and gone.update("空库9"),
        "_post.side_effect": lambda path: did.append({"trades/5/reload": "对账"}[path]) or gone.update("库9")})
    with Guard(root, ex, ft) as g:
        for now[0] in range(start, start + beat * sum(w[0] in "hrf" for w in want.split()), beat):
            did.append(g.step() + "".join(sorted({"unresolved": "记", "halt": "锁", "stuck": "提醒"}[e["kind"]] for e in (
                json.loads(p.read_bytes()) for p in (root / "events").iterdir()) if e["ts"] == now[0])))
    assert " ".join(did) == want and ex.fapiPrivatePostOrder.call_count == want.count("平")
    assert did[-1] != "ready" or g.paused is None


@pytest.mark.parametrize("halt", [False, True])
@pytest.mark.parametrize("change", [
    {}, {"status": "PARTIALLY_FILLED", "origQty": "0.2", "executedQty": "0.1"},
    {"symbol": "DOGEUSDT"}, {"side": "SELL"}, {"type": "LIMIT"}, {"status": "CANCELED"},
    {"reduceOnly": False}, {"origQty": "0.05"},
])
def test_market_exit_in_flight(fixture, halt, change):
    # 市价平仓没回音，重启也以交易所为准。保护不了整仓的别单不能挡退出。
    root, ex, ft, now = fixture
    ft.show_config.return_value = dict(state="paused" if halt else "running", dry_run=False, margin_mode="isolated")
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
        # 仅在已有半仓在途时兼容两版。新守护只补剩余量，旧版由交易所限为只减仓。
        rest = ("0.1", "0.05") if change == {"origQty": "0.05"} else ("0.1",)
        assert ex.fapiPrivatePostOrder.call_args_list in [
            [call(CLOSE["空"])] + [call(dict(CLOSE["空"], quantity=q))] * (not pending) for q in rest
        ]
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
    (112, 1, "fapiPrivateV2GetAccount", 0, dict(multiAssetsMargin=False, totalMarginBalance="70", totalWalletBalance="99", positions=[]), "ready|取净值 10.0秒|halt"),
    # 转入 40 在途，另有浮盈 40。下一拍都没了，从峰值跌过两成，停着变全停不再写原因。
    (112, 1, "fapiPrivateV2GetAccount", 2, dict(multiAssetsMargin=False, totalMarginBalance="180", totalWalletBalance="140", positions=[]), "ready|钱在途 7.0秒|hold|halt"),
    (112, 2, "status", 10, None, "ready|对持仓 13.0秒|hold|ready"),
    (112, 2, "show_config", 13, {"state": "running", "margin_mode":"isolated"}, "ready|写许可 20.0秒|hold|ready"),  # 每步都过，整拍太慢，净值过期
    (106, 2, "show_config", 0, {"state":"running", "margin_mode":"isolated"}, "ready|逐仓未核平|margin {prev}|margin {digest}"),
    (106, 2, "status", 3, None, "对持仓 6.0秒|hold|ready"),  # 重启后第一拍就停
])
def test_log_names_the_step_that_stopped_the_permit(fixture, capsys, at, who, api, slow, reply, log):
    # 真跑 main 三拍，只在 at 秒那一拍让一个接口慢 slow 秒、回 reply。原因在状态前一行，除步骤名和秒数一个字不多。
    # 计时钟每问一次交易所另走一秒，和判断用的钟分开，各步的起点也就分得清。
    if "{digest}" in log: fixture[2].show_config.return_value["margin_mode"] = "cross"
    getattr(fixture[who], api).side_effect = lambda *a: fixture[3].__setitem__(0, at + slow) or reply if fixture[3][0] == at else DEFAULT
    with (patch("ccxt.binanceusdm", return_value=fixture[1]), patch("freqtrade_client.ft_rest_client.FtRestClient", return_value=fixture[2]),
          patch("pathlib.Path.read_bytes", return_value=b'{"exchange":{"key":1,"secret":2},"api_server":{"username":3,"password":4}}'),
          patch.dict("os.environ", RISK_DIR=str(fixture[0])), patch("sys.argv", ["halt"]), patch("os.umask"), patch("ops.risk.halt.Thread"),
          patch("time.monotonic", lambda: fixture[3][0] + len(fixture[1].mock_calls)), patch("time.sleep", side_effect=(fixture[3].__setitem__(0, fixture[3][0] + 6) for _ in "12")),
          pytest.raises(StopIteration)):
        main()
    assert capsys.readouterr().out.splitlines() == log.format(**json.loads((fixture[0]/"journal.ndjson").read_text())).split("|")


def play(fixture, seconds, account, transfers=(), beat=6):
    # account 按秒给出权益、钱包和仓位，止损和交易库跟着仓位走。transfers 是（记账秒、流水可查秒、金额，再加类型和币种），不写就是 USDT 划转。
    # 每拍结果记在 ft.log。返回落锁的秒数和最后一笔净值。
    root, ex, ft, now = fixture
    start = now[0]
    at = lambda i: account(now[0] - start)[i]
    ex.fapiPrivateV2GetAccount.side_effect = lambda: dict(
        multiAssetsMargin=False, totalMarginBalance=str(at(0)), totalWalletBalance=str(at(1)),
        positions=[dict(symbol="AAVEUSDT", positionAmt=str(at(2)), isolated=True)])
    ex.fapiPrivateV3GetPositionRisk.side_effect = lambda: [dict(symbol="AAVEUSDT", positionAmt=str(at(2)))]
    ex.fapiPrivateGetOpenAlgoOrders.side_effect = lambda: [dict(
        symbol="AAVEUSDT", algoId=9, algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET",
        workingType="MARK_PRICE", quantity=str(-at(2)), triggerPrice="110")] * bool(at(2))
    ft.status.side_effect = lambda: [dict(pair="AAVE/USDT:USDT", is_short=True, amount=-at(2), trade_id=5,
                                          orders=[dict(order_id="9", is_open=True)])] * bool(at(2))
    ex.fapiPrivateGetIncome.side_effect = lambda q: [row for row in (
        dict(dict(incomeType="TRANSFER", asset="USDT"), tranId=i, time=(start + ms) * 1000, income=str(amount),
             **dict(zip(("incomeType", "asset"), more)))
        for i,(ms, seen, amount, *more) in enumerate(transfers) if now[0] - start > seen)
        if q["startTime"] <= row["time"] <= q["endTime"] and q.get("incomeType") in (None, row["incomeType"])]
    with Guard(root, ex, ft) as g:
        while now[0] - start < seconds:
            ft.log(g.step())
            if g.halted:
                return now[0] - start, None
            now[0] += beat
        return None, json.loads(g.journal.read_bytes())["state"]["nav"]

@pytest.mark.parametrize("money,row,amount,held", [
    *((m, r, a, h) for m, r in [(200, 3806), (3806, 200), (3806, 3806), (260, 260)] for a in [-25, -.5, .5, 50] for h in [0, -1]),
    (-2, -2, 25, 0),  # 首拍就读到余额和划转，下一拍重启
])
def test_late_transfer(fixture, amount, money, row, held):
    # 提现和入金，余额与流水各自晚到或同时晚到，有仓没仓都不算盈亏，重启不重复计。
    seconds, beat = (6, 6) if row < 0 else (4000, 60)
    at, nav = play(fixture, seconds, lambda t: (100 + amount * (t > money),) * 2 + (held,), [(min(200, row), row, amount)], beat)
    assert at is None and (nav["value"], nav["peak"], nav["away"][0], len(nav["ledger"])) == ("1", "1", "0", 1)
    if row < 0:
        assert fixture[2].log.call_args == call("ready") and nav["shares"] == "125"
        with Guard(*fixture[:3]) as g:
            assert g.step() == "ready" and json.loads(g.journal.read_bytes())["state"]["nav"]["shares"] == "125"


@pytest.mark.parametrize("name,account,transfers", [
    ("插针", lambda t: (100 - 25 * (t > 20), 100, -1), ()),  # 只动浮亏
    ("止损已成交，亏损流水还没到", lambda t: (100 - 25 * (t > 20), 100 - 25 * (t > 20), -(t <= 20)), ()),
    ("止损已成交，钱包晚一拍才扣", lambda t: (100 - 25 * (t > 26), 100 - 25 * (t > 26), -(t <= 20)), ()),
    ("提现在途时插针", lambda t: (100 - 10 * (t > 8) - 20 * (t > 20), 100 - 10 * (t > 8), -1), [(8, 999, -10)]),
    ("流水接口坏了时插针", lambda t: (100 - 25 * (t > 20), 100, -1), [(-9, 0, "查不到")]),
    ("流水接口坏了时止损成交", lambda t: (100 - 25 * (t > 20), 100 - 25 * (t > 20), -(t <= 20)), [(-9, 0, "查不到")]),
])
def test_real_loss_locks_on_the_same_beat(fixture, name, account, transfers):
    # 真亏一拍不等。前三种的落锁时刻和只看总权益时相同。
    first = next(t for t in range(0, 60, 6) if account(t)[0] <= 80)
    assert play(fixture, 60, account, transfers)[0] == first

def test_restart_in_a_gap_does_not_take_a_withdrawal_for_a_loss(fixture):
    # 断档没解除，旧账停在有仓的时候。之后止损成交、又提了现，守护再重启、流水接口正好坏着：分不清就不当亏，之后真跌两成照停。
    root = fixture[0]
    assert play(fixture, 6, lambda t: (100, 100, -1))[0] is None
    (root / "continuity").touch()
    fixture[3][0] += 3600
    assert play(fixture, 60, lambda t: (70, 70, 0), [(-9, -9, "查不到")])[0] is None
    assert play(fixture, 60, lambda t: (70 - 20 * (t > 20), 70, -1), [(-9, -9, "查不到")])[0] == 24


@pytest.mark.parametrize("held", [0, -1])
def test_transfer_while_the_records_are_down(fixture, held):
    # 流水接口坏着时提现，再久也不当亏损。接口好了从旧账接上，一笔不漏。
    down = [lambda: (100 - 25 * (fixture[3][0] > 306),) * 2 + (held,)]
    assert play(fixture, 9000, lambda t: down[0](), [(200, 0, "查不到")], 60)[0] is None
    assert {c.args[0] for c in fixture[2].log.call_args_list[4:]} == {"hold"} and not (fixture[0] / "halt").exists()
    at, nav = play(fixture, 60, lambda t: down[0](), [(-8800, -1, -25)])
    assert at is None and (nav["value"], nav["peak"], nav["shares"]) == ("1", "1", "75") and fixture[2].log.call_args == call("ready")


FEE, PNL, COST = "FUNDING_FEE", "REALIZED_PNL", "COMMISSION"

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
    # 用过的流水不能再拿去解释同额的转出，别的划转也不当交收，建账前的转入晚到也不再计。没有来路的钱，两小时后才算盈亏。
    (6, -.1, [(801, 801), (800, 800), (800, 800)], [(3, 17, -1, FEE), (23, 24, -1)], "ready hold ready", "801/1000"),
    (6, -.1, [(797, 797)], [(17, 17, -5, "INTERNAL_TRANSFER")], "hold", "401/500"),
    (6, 0, [(802, 802)], [(-78183, -1, 100)], "ready", "401/500"),
    (3700, -.1, [(801, 801)] * 3, [], "hold hold ready", "801/1000"),
    (3700, -.1, [(1203, 1203)] * 4, [], "hold hold ready ready", "401/500"),
    # 平仓：真亏当拍入账，流水没来的下一拍认账，认过账才来的流水不能拿去解释后来的转出。钱包晚两拍才扣，也照样锁。
    # 和划转撞在一起，流水到了照流水分，同额也不互抵，混着划转的净值不抬峰值。
    (6, -.1, [(800.005, 800.005, 0)] * 2, [(17, 17, -.01, COST)], "hold ready", "160001/200000"),
    (6, -.1, [(802, 802, 0)] * 2 + [(797, 797, 0)], [(17, 29, -5, PNL)], "ready ready halt", None),
    (6, -.1, [(801, 801, 0)] * 3 + [(800, 800, 0)] * 2, [(17, 30, -1, PNL), (35, 36, -1)], "hold ready ready hold ready", "801/1000"),
    (6, -.1, [(802, 802, 0)], [(17, 17, -4.99, PNL), (17, 17, -.01, COST), (17, 18, 5)], "halt", None),
    (6, -.1, [(807, 807), (802, 802, 0)], [(17, 99, 5), (23, 99, -5, PNL)], "hold halt", None),
    (6, -.1, [(1103, 1103, 0)] * 3, [(17, 18, 1, PNL), (17, 24, 300)], "hold hold ready", "803/1000"),
    # 平仓那拍正好转入，两样流水都没到：多出来的钱不能认成赚的，不然净值和峰值一起抬高，跌掉的 19.8% 就清零了。
    (6, -.1, [(1203, 1203, 0)] * 4, [(17, 29, 401)], "hold hold ready ready", "401/500"),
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


@pytest.mark.parametrize("live,config,sent", [
    ("1", dict(dry_run=False), 1), ("0", dict(dry_run=False), 0), ("1", dict(dry_run=True), 0), ("1", {}, 0),
    ("0", None, 0), ("1", None, 1),
])
def test_halt_no_reply(fixture, monkeypatch, live, config, sent):
    # 从未读到配置时，只有正式守护可以在满三分钟后接管。
    root, ex, ft, now = fixture
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", live)
    ft.show_config.side_effect = [TimeoutError if config is None else dict(config, state="running", margin_mode="isolated")]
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

@pytest.mark.parametrize("live", ["1", "0"])
def test_halt_takes_over_and_rechecks_each_position(fixture, monkeypatch, live):
    # 中途答上一拍，仓没平，计时不重置。第一仓超时不能漏第二仓。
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
        with patch.object(ft, "status", return_value=[]):
            assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_not_called()
        now[0] += 1
        ex.fapiPrivatePostOrder.side_effect = TimeoutError
        assert g.step() == "halt"
        if live == "0": return ex.fapiPrivatePostOrder.assert_not_called()
        assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["多"]), call(CLOSE["空"])]
        ex.fapiPrivatePostOrder.reset_mock()
        ex.fapiPrivateGetOpenOrders.return_value = [dict(CLOSE["空"], reduceOnly=True, status="NEW", origQty="0.1", executedQty="0")]
        now[0] += 59
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_not_called()
        now[0] += 1
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["多"])

@pytest.mark.parametrize("halt,change", [(False, True), (True, True), (True, False)])
def test_stray_waits_for_same_amount_and_readable_books(fixture, halt, change):
    # 数量变了重新数。交易库或 dry_run 读不到，满了 60 秒也不动手，读到了才平。没平掉隔 60 秒再发，全停也一样。
    root, ex, ft, now = fixture
    if halt: (root / "halt").write_bytes(b"{}")
    at = []
    ex.fapiPrivatePostOrder.side_effect = lambda order: at.append((now[0] - 106, order["quantity"], order["reduceOnly"]))
    ex.fapiPrivateV3GetPositionRisk.side_effect = lambda: [dict(symbol="AAVEUSDT", positionAmt="0.1" if not change or now[0] < 106 + 54 else "0.2")]
    ft.status.side_effect = lambda: None if now[0] == 106 + 114 else []
    ft.show_config.side_effect = lambda: {}[0] if now[0] == 106 + 120 else dict(state="running", dry_run=False, margin_mode="isolated")
    with Guard(root, ex, ft) as g:
        for now[0] in range(106, 106 + (200 if change else 61), 6):
            assert g.step() == ("halt" if halt else "hold")
    assert at == ([(126, "0.2", "true"), (186, "0.2", "true")] if change else [(60, "0.1", "true")])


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
            short = held.startswith("-")
            ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="ETHUSDT", positionAmt=held)] if held else []
            ex.fapiPrivateV2GetAccount.return_value["positions"] = [dict(symbol="ETHUSDT", positionAmt=held, isolated=True)] if held else []
            ft.status.return_value = [dict(pair="ETH/USDT:USDT", is_short=short, amount=booked, trade_id=5, orders=[dict(order_id=k, is_open=True) for k in known])] if booked else []
            ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="ETHUSDT", algoId=int(k), algoStatus="NEW", side="BUY" if short else "SELL", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity=q, triggerPrice="1600") for k, q in hung.items()]
            did.append(g.step())
    ft.forceexit.assert_not_called()
    ft.stopbuy.assert_not_called()
    return did


BEFORE, AFTER = ("0.089", .089, {"1": "0.089"}, "1"), ("0.332", .332, {"2": "0.332"}, "2")

def test_step_without_stop_for_a_minute(fixture):
    # 两边数量一样、新止损一直没挂上：平仓归 Freqtrade（策略报 uncovered），守护不抢着平，只停发许可，满 10 分钟提醒。平掉了就恢复。
    beats = [BEFORE, *[("0.332", .332, {}, "")] * 21, ("", 0, {}, "")]
    assert steps(fixture, beats, 30) == ["ready", *["hold"] * 21, "ready"]
    assert [json.loads(p.read_bytes())["kind"] for p in (fixture[0] / "events").iterdir()] == ["stuck"]


@pytest.mark.parametrize("beat,beats,want", [
    # 加仓：成交还没入库，旧止损撤了新的没挂，新的挂上还没入库。每样停几拍，都不满一分钟：只停发许可，不平仓、不下单、不撤单。
    (6, [BEFORE, *[("0.332", .089, {"1": "0.089"}, "1")] * 3, *[("0.332", .332, {}, "")] * 3, *[("0.332", .332, {"2": "0.332"}, "")] * 3, AFTER], "ready " + "hold " * 9 + "ready"),
    # 减仓：旧止损数量大，只减仓，照样护得住全仓，不停。撤旧挂新那几拍才停。
    (6, [("0.178", .178, {"1": "0.178"}, "1"), *[("0.089", .178, {"1": "0.178"}, "1")] * 3, ("0.089", .089, {"1": "0.178"}, "1"), *[("0.089", .089, {}, "")] * 3, ("0.089", .089, {"2": "0.089"}, "2")], "ready hold hold hold ready hold hold hold ready"),
    # 加仓被交易所拒了、钱不够没加：两边都没变，止损还在，照常。
    (6, [BEFORE] * 4, "ready ready ready ready"),
    # 空仓扩大后先停发，仓与止损都补齐才恢复。止损编号和库里不一致又停发。
    (6, [("-0.1", .1, {"9": "0.1"}, "9"), *[("-0.2", .1, {"9": "0.1"}, "9")] * 2, ("-0.2", .2, {"9": "0.2"}, "9"), ("-0.2", .2, {"10": "0.2"}, "9")], "ready hold hold ready hold"),
    # 加仓没回音，交易库一直没记上，多出来的没有止损。满 60 秒只平多出来的，库里那份和它的止损不动。
    (30, [BEFORE, *[("0.332", .089, {"1": "0.089"}, "1")] * 3, BEFORE], "ready hold hold SELL 0.243 hold ready"),
    # 没平成，隔 60 秒再平。
    (30, [BEFORE, *[("0.332", .089, {"1": "0.089"}, "1")] * 5, BEFORE], "ready hold hold SELL 0.243 hold hold SELL 0.243 hold ready"),
    # 满一分钟以前入了库，不平。
    (30, [BEFORE, *[("0.332", .089, {"1": "0.089"}, "1")] * 2, AFTER], "ready hold hold ready"),
    # 减仓没回音，旧止损还护着：叫 Freqtrade 对账，不下单。
    (30, [("0.178", .178, {"1": "0.178"}, "1"), *[("0.089", .178, {"1": "0.178"}, "1")] * 3, ("0.089", .089, {"1": "0.178"}, "1")], "ready hold hold trades/5/reload hold ready"),
], ids=["add", "cut", "not-added", "short-stop", "add-lost", "add-lost-retry", "add-late", "cut-lost"])
def test_step_beats(fixture, beat, beats, want):
    assert " ".join(steps(fixture, beats, beat)) == want
    if beat == 6:
        assert not [e for e in (json.loads(p.read_bytes()) for p in (fixture[0] / "events").iterdir()) if "守护收尾" in e["reason"]]


@pytest.mark.parametrize("side,other", [("SELL", "BUY"), ("BUY", "SELL")], ids=["long", "short"])
@pytest.mark.parametrize("flying,sent", [
    ([], "0.243"), ([("0.243", "0")], None), ([("0.3", "0")], None),
    ([("0.243", "0.193")], "0.193"), ([("0.1", "0")], "0.143"), ([("0.1", "0"), ("0.143", "0")], None), ([("0.1", "0.05"), ("0.05", "0")], "0.143"),
    ([("0.243", None)], None),  # 余量读不清，等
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

@pytest.mark.parametrize("code,header,delay", [
    (429, "60", 60), (418, "300", 300), (429, "invalid", 60), (418, "3600", 3600),
    (429, "date", 90), (418, "date", 90), (418, None, 240), (429, None, 240), (429, "2", 2), (429, "3600", 3600),
])
@pytest.mark.parametrize("locked", [False, True])
def test_guard_recheck_after(tmp_path, monkeypatch, code, header, delay, locked):
    # 用原生客户端，只替换传输。等待跨重启，照常处理本地锁和各笔退出，恢复时重读。
    # 429 未给有效期限时用 60 秒，有明确期限时不提前重试。
    import ccxt
    from email.utils import formatdate
    from requests import Response
    now, requests, ft = [1800000000], [], Mock()
    busy = False
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda _: None)
    ft.status.return_value = []
    ft.show_config.return_value = dict(state="running", dry_run=True, margin_mode="isolated")
    ft.health.side_effect = lambda: dict(last_process_ts=now[0])

    def reply(method, url, **kwargs):
        requests.append(method)
        out = Response()
        out.status_code = 200
        if busy and len(requests) == 1:
            out.status_code = code
            if header: out.headers["Retry-After"] = formatdate(now[0]+90, usegmt=True) if header == "date" else header
            value = dict(code=-1003, msg="busy" if header else f"banned until {(now[0]+delay)*1000}")
        elif "/time" in url: value = dict(serverTime=now[0]*1000)
        elif "/account" in url: value = dict(multiAssetsMargin=False, totalMarginBalance="100", totalWalletBalance="100", positions=[])
        else: value = []
        out._content = json.dumps(value).encode()
        return out

    def client():
        ex = ccxt.binanceusdm(dict(apiKey="k", secret="s", rateLimit=10))
        ex.session.request = reply
        return ex

    with Guard(tmp_path, client(), ft) as g:
        assert g.step(init=True) == "initialized"
        now[0] += 6
        assert g.step() == "ready"
        now[0] += 6
        busy = True
        requests.clear()
        assert g.step() == "hold" and not (tmp_path / ".writer").read_bytes()
        busy = False
        now[0] += 1
        assert g.step() == "hold" and len(requests) == 1
    with Guard(tmp_path, client(), ft) as g:
        now[0] += delay - 2
        if locked:
            (tmp_path / "halt").write_bytes(b"{}")
            ft.status.return_value = [dict(trade_id=1), dict(trade_id=2)]
            ft.forceexit.side_effect = [TimeoutError, None]
            assert g.step() == "halt" and ft.stopbuy.called
            assert ft.forceexit.call_args_list == [call("1", ordertype="market"), call("2", ordertype="market")]
            ft.status.return_value = []
            ft.show_config.return_value["state"] = "paused"
        else: assert g.step() == "hold"
        assert len(requests) == 1 and not (tmp_path / ".writer").read_bytes()
        now[0] += 1
        assert g.step() == ("flat" if locked else "ready")
        assert len(requests) > 1 and set(requests) == {"GET"}
        assert bool((tmp_path / ".writer").read_bytes()) == (not locked)

def fail_write(monkeypatch, now, name, done, beats=(112,)):
    # 瞬时写失败，每拍首写报错。连续写不进的情况另在 os.replace 上模拟。
    pending = set(beats)
    def full(path, text, write=halt.put):
        if path.name == name and now[0] in pending:
            pending.remove(now[0])
            if done: write(path, text)
            raise OSError(errno.ENOSPC, "满了")
        write(path, text)
    monkeypatch.setattr(halt, "put", full)

@pytest.fixture
def two_positions(fixture):
    _, ex, ft, _ = fixture
    positions = ex.fapiPrivateV3GetPositionRisk.return_value
    for i, coin, q in [(1, "ETH", "0.089"), (9, "ZEC", "0.1")]:
        s = coin + "USDT"
        positions.append(dict(symbol=s, positionAmt=q, isolated=True))
        ex.fapiPrivateGetOpenAlgoOrders.return_value.append(dict(symbol=s, algoId=i, algoStatus="NEW", side="SELL",
            reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity=q, triggerPrice="1600" if i == 1 else "105"))
        ft.status.return_value.append(dict(pair=coin + "/USDT:USDT", trade_id=i, is_short=False, amount=float(q),
            orders=[dict(order_id=str(i), is_open=True)]))
    ex.fapiPrivateV2GetAccount.return_value["positions"] = positions
    return fixture


@pytest.mark.parametrize("name,done,beats", [
    ("journal.ndjson", False, (112,)), ("journal.ndjson", True, (112,)), (".tip", False, (106, 112)),
    ("journal.ndjson", False, (112, 118)),  # 连续两拍创新高，首次写入都失败
])
def test_peak_survives_failed_write_and_restart(two_positions, monkeypatch, name, done, beats):
    # 新高那拍写账失败，或连续两拍指纹没换上。重启后刚好从高点跌两成，两个仓都要退。
    root, ex, ft, now = two_positions
    account = ex.fapiPrivateV2GetAccount.return_value
    fail_write(monkeypatch, now, name, done, beats)
    repeated = 118 in beats
    with Guard(root, ex, ft) as g:
        assert g.step() == ("hold" if 106 in beats else "ready")
        assert bool((root / ".writer").read_bytes()) == (106 not in beats)
        for value in (["125", "150"] if repeated else ["125"]):
            now[0] += 6
            account["totalMarginBalance"] = value
            assert g.step() == "hold" and not (root / ".writer").read_bytes()
            # 退回旧版、部署读回和异机备份都要能直接认出同一份峰值。
            _, saved, digest, _ = halt.snapshot(g.journal)
            assert saved["nav"]["peak"] == ("5/4" if value == "125" else "3/2")
            assert g.tip.read_text() == digest and not (root / "continuity").exists()
    now[0] += 6
    account["totalMarginBalance"] = "120" if repeated else "100"
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt" and (root / "halt").exists() and not (root / ".writer").read_bytes()
        nav = halt.snapshot(g.journal)[1]["nav"]
        assert nav["peak"] == ("3/2" if repeated else "5/4") and nav["locked"]
        assert ft.forceexit.call_args_list == [call("1", ordertype="market"), call("9", ordertype="market")]


def test_restart_clears_before_notice_directory_recovers(fixture):
    # 全停后重启，建不出通知目录也要立即撤平，盘一好就按原编号补通知。
    root, ex, ft, now = fixture
    with Guard(root, ex, ft) as g:
        g.lock()
    saved, events = (root / "halt").read_bytes(), root / "events"
    events.rename(root / "移走")
    blocked = True
    def mkdir(path, *args, real=halt.Path.mkdir, **kwargs):
        if blocked and path == events: raise OSError(errno.ENOSPC, "满了")
        return real(path, *args, **kwargs)
    ft.show_config.return_value.update(state="paused")
    with patch.object(halt.Path, "mkdir", mkdir), Guard(root, ex, ft) as g:
        with patch.object(ft, "status", side_effect=[[{"trade_id": 1}], []]):
            assert g.step() == "flat" and not events.exists() and not (root / ".writer").read_bytes()
        ft.stopbuy.assert_called_once_with()
        ft.forceexit.assert_called_once_with("1", ordertype="market")
        blocked = False
        now[0] += 6
        assert g.step() == "flat"
        assert (events / (json.loads(saved)["id"] + ".json")).read_bytes() == (root / "halt").read_bytes() == saved


@pytest.mark.parametrize("problem", ["continuity", "income", "multi"])
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("deposit", [False, True])
def test_gap_halt_on_restart(two_positions, problem, restart, deposit):
    root, ex, ft, now = two_positions
    balance = ex.fapiPrivateV2GetAccount.return_value
    mark = root / "continuity"
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        book = g.journal.read_bytes(), g.tip.read_bytes()
        if problem == "continuity": mark.write_bytes(b"{}")
        if problem == "income": ex.fapiPrivateGetIncome.side_effect = TimeoutError
        if problem == "multi": balance["multiAssetsMargin"] = True
        now[0] += 6
        balance["totalMarginBalance"] = "150" if deposit else "125"
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        assert (g.journal.read_bytes(), g.tip.read_bytes()) == book
        if restart:
            g.__exit__()
            g = Guard(root, ex, ft).__enter__()
        try:
            now[0] += 6
            ex.fapiPrivateGetIncome.side_effect = None
            balance.update(totalMarginBalance="100", multiAssetsMargin=False)
            if deposit:
                balance.update(totalMarginBalance="350", totalWalletBalance="300")
                ex.fapiPrivateGetIncome.return_value = [dict(incomeType="TRANSFER", asset="USDT", tranId=1, time=117000, income="200")]
                assert g.step() in ("hold", "ready") and not (root / "halt").exists()
                nav = halt.snapshot(g.reserve if problem == "continuity" else g.journal)[1]["nav"]
                assert halt.F(nav["shares"]) == halt.F(700, 3) and halt.F(nav["peak"]) == halt.F(3, 2)
            else:
                assert g.step() == "halt" and ft.forceexit.call_count == 2
            if problem == "continuity":
                assert mark.read_bytes() == b"{}" and (g.journal.read_bytes(), g.tip.read_bytes()) == book
        finally:
            if restart: g.__exit__()


def test_gap_ordered_drawdown(two_positions):
    root, ex, ft, now = two_positions
    (root / "continuity").write_bytes(b"{}")
    for equity in ("120", "100", "140", "112"):
        with Guard(root, ex, ft) as g:
            ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = equity
            assert g.step() == ("halt" if equity == "112" else "hold")
            assert not (root / ".writer").read_bytes()
            now[0] += 6
    assert ft.forceexit.call_count == 2


@pytest.mark.parametrize("reply", ["晚到", "半成", "无回音", "只恢复心跳", "接手"])
def test_unprotected_two_positions(two_positions, monkeypatch, reply):
    root, ex, ft, now = two_positions
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "1")
    protect = ex.fapiPrivateGetOpenAlgoOrders.return_value.pop()
    ft.status.side_effect = TimeoutError
    ft.health.side_effect = TimeoutError
    ex.fapiPrivatePostOrder.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold"
        now[0] += 29
        if reply == "晚到":
            ex.fapiPrivateGetOpenAlgoOrders.return_value.append(protect)
        if reply == "半成":
            ex.fapiPrivateGetOpenOrders.return_value = [dict(symbol="ZECUSDT", side="SELL", type="MARKET",
                reduceOnly=True, status="PARTIALLY_FILLED", origQty="0.1", executedQty="0.05", orderId=23)]
        if reply in ("接手", "只恢复心跳"):
            ft.health.side_effect = lambda: dict(last_process_ts=now[0])
            if reply == "接手": ft.status.side_effect = None
        g.step()
        ex.fapiPrivatePostOrder.assert_not_called()
        now[0] += 1
        g.step()
        if reply == "接手":
            ft.forceexit.assert_called_once_with("9", ordertype="market")
            ex.fapiPrivatePostOrder.assert_not_called()
            now[0] += 6
            g.step()
        now[0] += 6
        g.step()
        if reply == "晚到":
            now[0] += 180
            g.step()
            ex.fapiPrivatePostOrder.assert_not_called()
        else:
            ex.fapiPrivatePostOrder.assert_called_once_with(dict(symbol="ZECUSDT", type="MARKET", side="SELL",
                quantity="0.05" if reply == "半成" else "0.1", reduceOnly="true"))
        assert not (root / "halt").exists() and not (root / ".writer").read_bytes()


@pytest.mark.parametrize("missing", ["journal", "tip"])
def test_latest_book_on_unreadable_beat(two_positions, missing):
    root, ex, ft, now = two_positions
    account = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        account["totalMarginBalance"] = "125"
        assert g.step() == "ready"
        now[0] += 6
        account["totalMarginBalance"] = "100"
        broken = getattr(g, missing)
        def read(path, *args, normal=halt.Path.read_text, **kwargs):
            if path == broken: raise PermissionError
            return normal(path, *args, **kwargs)
        with patch.object(halt.Path, "read_text", read):
            assert g.step() == "halt" and ft.forceexit.call_count == 2
        assert (root / "halt").exists() and not (root / ".writer").read_bytes()


def test_halt_during_unprotected_position(two_positions, monkeypatch):
    root, ex, ft, now = two_positions
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "1")
    ex.fapiPrivateGetOpenAlgoOrders.return_value.pop()
    ft.status.side_effect = ft.health.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold"
        now[0] += 24
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_not_called()
        now[0] += 6
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_called_once_with(g.close_only("ZECUSDT", "0.1"))


def test_tip_twice_then_restart(two_positions):
    root, ex, ft, now = two_positions
    balance = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        def refuse(src, dst, replace=os.replace):
            if dst == g.tip: raise OSError(errno.ENOSPC, "满了")
            replace(src, dst)
        with patch("os.replace", refuse):
            for equity in ("110", "125"):
                balance["totalMarginBalance"] = equity
                assert g.step() == "hold"
                now[0] += 6
    balance["totalMarginBalance"] = "100"
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt" and ft.forceexit.call_count == 2


def test_read_gap_peak_survives_restart(two_positions, monkeypatch):
    root, ex, ft, now = two_positions
    balance = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        now[0] += 6
        balance["totalMarginBalance"] = "125"
        with patch("ops.risk.halt.snapshot", side_effect=PermissionError):
            assert g.step() == "hold"
    now[0] += 6
    balance["totalMarginBalance"] = "100"
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt" and ft.forceexit.call_count == 2


def test_partial_exit_at_takeover(two_positions, monkeypatch):
    root, ex, ft, now = two_positions
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "1")
    ft.status.side_effect = TimeoutError
    ex.fapiPrivateGetOpenOrders.return_value = [dict(symbol="ZECUSDT", side="SELL", type="MARKET", reduceOnly=True,
        status="PARTIALLY_FILLED", origQty="0.1", executedQty="0.05", orderId=2)]
    with Guard(root, ex, ft) as g:
        g.lock()
        assert g.step() == "halt"
        now[0] += 180
        assert g.step() == "halt"
        assert ex.fapiPrivatePostOrder.call_args_list == [call(g.close_only("ETHUSDT","0.089")), call(g.close_only("ZECUSDT","0.05"))]

@pytest.mark.parametrize("wallets,rows,final,peak,locked", [
    ([50, 49.98, 49.98], [(111, -50, "TRANSFER"), (117, -.02, FEE)], 37.98, "1", True),
    ([80, 50, 50], [(111, -20, "TRANSFER"), (117, -30, "TRANSFER")], 38, "1", True),
    ([1100, 1100, 1100], [(111, 1000, "TRANSFER")], 1130, "113/110", False),
    ([1100, 1100, 1100], [(111, 1000, "TRANSFER")], 1110, "111/110", False),
    ([50, 49.98, 49.98], [(111, -50, "TRANSFER"), (117, -.02, FEE)], 46, "1", False),
])
def test_gap_uses_each_wallet_price(fixture, wallets, rows, final, peak, locked):
    root, ex, ft, now = fixture
    balance = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        ex.fapiPrivateGetIncome.side_effect = TimeoutError
        for i, amount in enumerate(wallets):
            now[0] += 6
            balance.update(totalWalletBalance=str(amount), totalMarginBalance=str(amount if i == 0 else final))
            assert not g.update(False)
            assert g.halted == (locked and i >= 1)
            if g.halted:
                assert (root/"halt").exists() and not (root/".writer").read_bytes()
                break
    if locked:
        with Guard(root, ex, ft) as g:
            assert g.step() in ("halt", "flat") and not (root/".writer").read_bytes()
        return
    # 重启后才收到各笔流水，核平再发许可。后段的浮动按划转后的份额算。
    with Guard(root, ex, ft) as g:
        now[0] += 6
        ex.fapiPrivateGetIncome.side_effect = lambda q: [
            dict(asset="USDT", incomeType=k, time=t*1000, tranId=t, income=str(amount))
            for t, amount, k in rows if q.get("incomeType") in (None, k)]
        g.update(False)
        assert g.line["sure"] and g.halted == locked
        assert g.line["peak"] == peak and g.line["shares"] == ("50" if wallets[-1] < 100 else "1100")
        assert halt.F(g.line["value"]) == halt.F(str(final)) / halt.F(g.line["shares"])


@pytest.mark.parametrize("amount", [30, 300])
def test_fee_then_deposit(fixture, amount):
    # 资金费先扣，入金到账，再查到资金费。入金前后的最低权益要各除以当时的份额。
    at, nav = play(fixture, 42, lambda t: (str(halt.F(100) - halt.F(1, 50)*(t>5) + amount*(t>11)),)*2 + (-1,),
                   [(5, 24, -.02, FEE), (11, 11, amount)])
    assert at is None and nav["sure"] and nav["peak"] == "1"
    assert halt.F(nav["value"]) == halt.F(4999, 5000)


@pytest.mark.parametrize("deposit,high,low,hit", [(1000, 30, 0, False), (100, 25, -1, False), (0, 30, 0, True), (20, 50, 10, True)])
def test_peak_while_deposit_pending(fixture, deposit, high, low, hit):
    root, ex, ft, now = fixture
    balance = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        ex.fapiPrivateGetIncome.side_effect = TimeoutError
        for mark in (0, high, low):
            now[0] += 6
            balance.update(totalWalletBalance=str(100 + deposit), totalMarginBalance=str(100 + deposit + mark))
            assert not g.update(False)
        assert g.halted == hit
        if not hit:
            now[0] += 6
            ex.fapiPrivateGetIncome.side_effect = None
            ex.fapiPrivateGetIncome.return_value = [dict(asset="USDT", time=111000, incomeType="TRANSFER", tranId=1, income=str(deposit))]
            assert g.update(False) and not g.halted
            assert halt.F(g.line["peak"]) == halt.F(100 + deposit + high, 100 + deposit)

@pytest.mark.parametrize("case", ["抵消后触线", "入金后回落", "入金后触线"])
def test_income_gap_matches_on_time(fixture, case):
    root, ex, ft, now = fixture
    balance = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        ex.fapiPrivateGetIncome.side_effect = TimeoutError
        if case == "抵消后触线":
            beats = [("100", "110"), ("100", "88.01")]
            rows = [(117000, "TRANSFER", ".02"), (117000, FEE, "-.02")]
        else:
            beats = [("200", "200"), ("200", "175" if case == "入金后回落" else "160")]
            rows = [(111000, "TRANSFER", "100")]
        for wallet, equity in beats:
            now[0] += 6
            balance.update(totalWalletBalance=wallet, totalMarginBalance=equity)
            assert not g.update(False)
        if case == "入金后触线":
            assert g.halted
            return
        assert not g.halted
    with Guard(root, ex, ft) as g:
        now[0] += 6
        ex.fapiPrivateGetIncome.side_effect = lambda q: [
            dict(asset="USDT", incomeType=k, time=t, tranId=i, income=v)
            for i, (t, k, v) in enumerate(rows) if q.get("incomeType") in (None, k)]
        if case == "抵消后触线": balance["totalMarginBalance"] = "95"
        g.update(False)
        assert g.halted == (case == "抵消后触线")
        assert g.line["peak"] == ("11/10" if g.halted else "1")
        if not g.halted: assert g.line["sure"] and g.line["value"] == "7/8"


def test_paid_exit_while_deposit_pending(fixture):
    # 0.88 时汇入 30，之后平一半，已查到的 24 亏损必须当拍计入。
    steps = [(100,100,-2), (88,100,-2), (118,130,-2), (106,106,-1)]
    at, _ = play(fixture, 60, lambda t: steps[min(t//6,3)], [(11, 70, 30), (17, 17, -24, PNL)])
    assert at == 18


@pytest.mark.parametrize("amount", [10, 25])
def test_unreported_deposit_with_price_changes(fixture, amount):
    def tick(t):
        cash = 100 + amount * (t > 0)
        return cash + (t//60 % 2), cash, -1
    at, nav = play(fixture, 7500, tick, beat=60)
    assert at is None and nav["sure"] and halt.F(nav["peak"]) <= halt.F(101, 100)
    assert halt.F(nav["shares"]) == 100 + amount


def test_late_round_trip_is_not_profit(fixture):
    at, nav = play(fixture, 54, lambda t: (100 + 30*(t == 6),)*2 + (-1,), [(5,25,30), (11,31,-30)])
    assert at is None and nav["sure"] and nav["value"] == nav["peak"] == "1"
    assert [r.args[0] for r in fixture[2].log.call_args_list][1:6] == ["hold"] * 5


@pytest.mark.parametrize("lag", [12, 3606])
def test_deposit_record_before_wallet_with_fee(fixture, lag):
    def tick(t):
        cash = 100 + 50*(t >= lag) - .02*(t >= 6)
        return cash, cash, -1
    at, nav = play(fixture, lag+24, tick, [(5,5,50), (5,5,-.02,FEE)])
    assert at is None and nav["sure"] and nav["value"] == "4999/5000" and nav["peak"] == "1"


def test_withdrawals_between_samples(fixture):
    # 第二笔流水的时间落在上一次取余额和读结束时间之间，下一拍才到账。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        ex.fapiPrivateGetIncome.side_effect = TimeoutError
        for cash in ("75", "50"):
            now[0] += 6
            account.update(totalWalletBalance=cash, totalMarginBalance=cash)
            assert not g.update(False) and not g.halted
        now[0] += 6
        ex.fapiPrivateGetIncome.side_effect = None
        ex.fapiPrivateGetIncome.return_value = [dict(asset="USDT", incomeType="TRANSFER", tranId=t, income="-25", time=t)
                                                for t in (111000, 111998)]
        assert g.update(False) and not g.halted
        assert g.line["value"] == g.line["peak"] == "1" and g.line["shares"] == "50"


@pytest.mark.parametrize("what", [FEE, "TRANSFER", "仍未到"])
def test_cut_rereads_unsettled_charge(fixture, what):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    calls = []
    def income(q):
        if now[0] < 130: return []
        if q.get("incomeType") == "TRANSFER": calls.append(now[0])
        rows = [(129, PNL, "-22")]
        if len(calls) > 1 and what != "仍未到": rows.append((123, what, "-0.02"))
        return [dict(asset="USDT", incomeType=k, time=t*1000, tranId=t, income=v)
                for t, k, v in rows if q.get("incomeType") in (None, k)]
    ex.fapiPrivateGetIncome.side_effect = income
    with Guard(root, ex, ft) as g:
        for t, wallet, equity in [(106,100,100), (112,100,89), (118,199,188), (124,198.98,187.98), (130,176.98,168.98)]:
            now[0] = t
            account.update(totalMarginBalance=str(equity), totalWalletBalance=str(wallet),
                           positions=[dict(symbol="ETHUSDT", positionAmt="1" if t == 130 else "2", isolated=True)])
            g.update(False)
        assert g.halted == (what == FEE)
        assert not g.line["sure"] and not (root/".writer").read_bytes()
        assert 2 <= len(calls) <= 3


@pytest.mark.parametrize("pnl,flow", [(-15, -10), (12, 10), (-15, 15), (12, -12)])
def test_close_with_late_transfer(fixture, pnl, flow):
    # 成交和平账同一拍，转账明细晚一拍。到账不能挪到钱包没变的下一拍。
    def tick(t):
        return (100, 100, -2) if t < 18 else (100+pnl+flow, 100+pnl+flow, -1)
    at, nav = play(fixture, 42, tick, [(16, 16, pnl, PNL), (17, 19, flow)])
    assert at is None and nav["sure"]
    assert halt.F(nav["value"]) == halt.F(100+pnl, 100)
    assert halt.F(nav["peak"]) == max(1, halt.F(100+pnl, 100))


@pytest.mark.parametrize("cause", ["回读", "往返", "连入", "再转出"])
def test_wallet_recovery_after_round_trip(fixture, cause):
    # 记账中断期间的进出不能永久扣住许可，也不能把划转后的余额拿去对划转前的份额。
    rows = []
    def tick(t):
        if cause in ("往返", "连入"):
            return (100 + 30*(t >= 60) + (30 if cause == "连入" else -30)*(t >= 120),)*2 + (-1,)
        cash = halt.F(100) - halt.F(t >= 60 and t != 120, 50) - 30*(cause == "再转出" and t >= 240)
        return str(cash), str(cash), -1
    if cause in ("回读", "再转出"): rows.append((59,59,-.02,FEE))
    if cause == "再转出": rows.append((239,241,-30))
    at, nav = play(fixture, 7800, tick, rows, beat=60)
    assert at is None and nav["sure"] and nav["peak"] == "1"
    assert halt.F(nav["value"]) == (1 if not rows else halt.F(4999, 5000))
    assert fixture[2].log.call_args == call("ready")


@pytest.mark.parametrize("cash,low,final,bills,hit", [
    ("99.98","79.99","100",[(COST,"-.02"), (FEE,".02")],True),
    ("100","80.01","99.98",[(FEE,"-.02")],False),
])
def test_settlement_dates_do_not_create_transfers(fixture, cash, low, final, bills, hit):
    # 同时记账、分两次交收。没有资金划转就不能在那次低点增减份额。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        ex.fapiPrivateGetIncome.side_effect = TimeoutError
        now[0] += 6
        account.update(totalWalletBalance=cash, totalMarginBalance=low)
        assert not g.update(False) and not g.halted
    with Guard(root, ex, ft) as g:
        now[0] += 6
        account.update(totalWalletBalance=final, totalMarginBalance="96")
        ex.fapiPrivateGetIncome.side_effect = lambda q: [
            dict(asset="USDT", time=111000, incomeType=k, tranId=i, income=x)
            for i,(k,x) in enumerate(bills) if q.get("incomeType") in (None,k)]
        g.update(False)
        assert g.halted == hit
        assert g.line["shares"] == "100"


@pytest.mark.parametrize("lag", [0, 6, 12])
@pytest.mark.parametrize("profit,drop", [(-15, 5), (-9, 11)])
def test_cut_transfer_keeps_conservative_price(fixture, lag, profit, drop):
    # 还有浮盈，减仓的交收和划出顺序不明。流水迟到也要保留划出两头取高的估计。
    def tick(t):
        if t < 18: return (110 if t else 100), 100, -2
        cash = halt.F(90+profit) - halt.F(1,100)
        return str(cash + 10 - drop*(t>=30)), str(cash), -1
    at, _ = play(fixture, 48, tick, [(17,17,profit,PNL), (17,17,-.01,COST), (17,17+lag,-10)])
    assert at == 30


@pytest.mark.parametrize("withdraw,hit", [(21, True), (22, True), (23, False)])
@pytest.mark.parametrize("delay", [0, 13])
def test_withdrawal_order_survives_delay(fixture, withdraw, hit, delay):
    # 同一拍扣 4.01、划出 25，下一拍入 50。先划出或先后不明时，后面的浮亏会碰线。
    def tick(t):
        if t < 24: return 100,100,-2
        cash = halt.F("70.99") + 50*(t >= 30)
        return str(cash - 20*(t >= 42)), str(cash), -1
    rows = [(22,22,-4,PNL), (22,22,-.01,COST), (withdraw,withdraw+delay,-25), (29,29,50)]
    at, nav = play(fixture, 60, tick, rows)
    assert at == (42 if hit else None)
    if not hit:
        assert nav["sure"] and halt.F(nav["value"]) == halt.F("100.99") * halt.F(".9599") / halt.F("120.99")

@pytest.mark.parametrize("delay", [0, 12])
def test_unordered_withdrawal_after_exit(fixture, delay):
    def tick(t):
        return (100,100,-2) if t < 18 else (75,75,-1)
    at, nav = play(fixture, 42, tick, [(17,17,-15,PNL), (17,17+delay,-10)])
    assert at is None and nav["sure"] and nav["peak"] == "1"
    assert halt.F(nav["value"]) == halt.F(75,90)


@pytest.mark.parametrize("delay", [0, 12])
def test_fee_and_withdrawal_without_a_close(fixture, delay):
    def tick(t):
        return (100,100,-1) if t < 18 else ("94.99","94.99",-2)
    at, nav = play(fixture, 42, tick, [(17,17,-.01,COST), (17,17+delay,-5)])
    assert at is None and nav["sure"] and nav["peak"] == "1"
    assert halt.F(nav["value"]) == halt.F("0.9999")


@pytest.mark.parametrize("when,paid,delay", [(5,6,0), (5,6,12), (5,12,12), (11,12,12)])
def test_funding_before_a_cut_with_pending_transfer(fixture, when, paid, delay):
    # 资金费确认时还少一条提现明细。回算新高不能等到下一次有流水。
    def tick(t):
        cash = halt.F(100) + halt.F(t>=paid,50) + 15*(t>=12) - halt.F("43.01")*(t>=18)
        return str(cash), str(cash), -1 if t>=18 else -2
    rows = [(when,delay,.02,FEE), (11,11,15), (17,17,-18,PNL), (17,17,-.01,COST), (17,31,-25)]
    at, _ = play(fixture, 48, tick, rows)
    assert at == 18


@pytest.mark.parametrize("reported", [11, 23, 29])
def test_funding_delivered_with_cut_after_deposit(fixture, reported):
    # 资金费提前一拍记账，减仓时才到账。不能从之前的划入里扣掉。
    def tick(t):
        cash = halt.F(100) + 15*(t>=12) - halt.F("23.99")*(t>=18)
        delta = (10 if t else 0) if t<18 else (-11 if t==30 else -6)
        return str(cash + delta), str(cash), -1 if t>=18 else -2
    rows = [(11,reported,.02,FEE), (11,17,15), (17,17,1,PNL), (17,17,-.01,COST), (17,31,-25)]
    at, nav = play(fixture, 48, tick, rows)
    assert at is None and nav["sure"] and halt.F(nav["peak"]) == halt.F("1.1")


@pytest.mark.parametrize("credit", [True,False])
def test_undecided_credit_during_cut(fixture, credit):
    # 先收到入金的钱，明细还没到，资金费按上一拍记。不能靠一个整点给两笔钱分先后。
    def tick(t):
        cash = halt.F(100) + 15*(t>=12) - halt.F("25.01")*(t>=18) + halt.F(credit and t>=18,50)
        return str(cash - 6*(t>=18) - 17*(t>=30)),str(cash),-1 if t>=18 else -2
    rows = [(11,29,15), (17,23,-10), (17,17,-15,PNL), (17,17,-.01,COST)]
    if credit: rows.append((11,17,.02,FEE))
    at, _ = play(fixture, 54, tick, rows)
    assert at == (30 if credit else 18)


@pytest.mark.parametrize("gap", [24, 300])
def test_late_debits_during_gap(fixture, gap):
    start = fixture[3][0]
    class Unavailable:
        def __iter__(self):
            if 12 <= fixture[3][0]-start < 12+gap: raise TimeoutError
            return iter(())
    def tick(t):
        if t < 12: return 100, 100, -1
        if t < 18: return 92, 100, -1
        return 85, 85, 0
    at, nav = play(fixture, 30+gap, tick, Unavailable())
    assert at is None and nav["shares"] == "100" and nav["value"] == "17/20"


def test_late_debits_two_fills(fixture):
    def tick(t):
        if t < 18: return 100, 100, -2
        return (85, 92.5, -1) if t < 24 else (85, 85, 0)
    at, nav = play(fixture, 54, tick, [(17,37,-7.5,PNL), (21,41,-7.5,PNL)])
    assert at is None and nav["shares"] == "100" and nav["value"] == "17/20"


def test_late_debits_after_transfer(fixture):
    def tick(t):
        if t < 12: return 100,100,-1
        return (138,150,-1) if t < 18 else (138,138,0)
    at, nav = play(fixture, 48, tick, [(11,29,50), (17,41,-12,PNL)])
    assert at is None and halt.F(nav["shares"]) == 100 + 50/halt.F(".88") and nav["value"] == "22/25"


def test_late_debits_preserve_peak(fixture):
    def tick(t):
        if t < 12: return 100,100,-2
        if t < 18: return 110,110,-2
        if t < 24: return 125,110,-2
        if t < 42: return 103,103,-1
        return 99,103,-1
    at, _ = play(fixture, 54, tick, [(11,29,10), (23,47,-7,PNL)])
    assert at == 42


def test_settlement_between_reads(fixture):
    # 先读到余额，随后成交，最后才读到这一拍的结束时刻。
    _, ex, _, now = fixture
    def clock(): return {"serverTime": now[0]*1000 + (-1 if ex.fapiPublicGetTime.call_count % 2 else 1)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        if t < 12: return 100,100,-1
        if t < 18: return 108,115,-1
        return 101,101,0
    at, nav = play(fixture, 48, tick, [(11,29,15), (12,23,-14,PNL)])
    assert at is None and halt.F(nav["shares"]) == 100 + 15/halt.F(".93") and nav["value"] == "3131/3600"


@pytest.mark.parametrize("execution", [6.08,6.11])
def test_debit_between_reads_with_funding(fixture, execution):
    _, ex, _, now = fixture
    def clock(): return {"serverTime": now[0]*1000 + 100*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        if not t: return 100,100,-3
        return (99.98,109.98,-3) if t==6 else (97.98,97.98,-1)
    rows = [(5,5,10), (5.5,17,-.02,FEE), (execution,11,-11,PNL), (11,17,-1,PNL)]
    at, nav = play(fixture, 30, tick, rows)
    assert at is None and halt.F(nav["shares"]) == 100 + 10/halt.F(".8998")
    assert halt.F(nav["value"]) == halt.F("97.98") / halt.F(nav["shares"])


@pytest.mark.parametrize("seen", [11,23])
def test_debit_between_reads_opposite_transfers(fixture, seen):
    # 同拍既入金又提现，即使流水迟到，仍各用自己的换算价。
    def tick(t):
        return (100,100,-1) if t < 12 else (100,110,-1)
    at, nav = play(fixture, 42, tick, [(10,seen,30), (11,seen,-20)])
    assert at is None and nav["sure"]
    assert halt.F(nav["shares"]) == 100 + 30/halt.F(".9") - 20


@pytest.mark.parametrize("flow,when,wait,x,y,dx,dy,fx,fy,hi,a,b,low,want", [
    (25,5,0,1,-7,4,4,1,1,-8,-5,-5,4,None), (10,5,0,1,-7,4,5,1,0,0,5,-5,0,None),
    (-15,5,3,5,-7,6,5,1,1,-8,5,2,11,42), (10,3,0,1,-1,4,2,1,1,0,0,-5,8,None),
    (50,5,0,5,-12,4,4,0,1,-8,-5,-5,0,None)])
def test_debit_between_reads_split_exit(fixture, flow, when, wait, x, y, dx, dy, fx, fy, hi, a, b, low, want):
    # 两次减仓先盈后亏。流水没来以前不把净亏当成全部交收，也不能把两笔都记在先减的那一拍。
    _, ex, _, now = fixture
    def clock(): return {"serverTime": now[0]*1000 + 100*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        cash = 100 + x*(t>=18) + y*(t>=24) + flow*(t>=when*6)
        floating = {12:hi,18:a,42:b-low}.get(t, b if t>=24 else 0)
        return cash+floating, cash, -3+(t>=18)+(t>=24)
    rows = [(when*6-1,(when+wait)*6-1,flow), (12.05 if fx else 17, 17+dx*6,x,PNL),
            (18.05 if fy else 23, 23+dy*6,y,PNL)]
    at, nav = play(fixture, 72, tick, rows)
    assert at == want
    if want is None:
        # 先平仓、后入金且两端没有浮动，入金用交收后净值。
        price = halt.F(100+x if when==3 else 100+x+y+b,100)
        assert nav["sure"] and halt.F(nav["shares"]) == 100 + flow/price


@pytest.mark.parametrize("paid,price", [(16,1), (17,"1.01"), (17.5,"1.01")])
@pytest.mark.parametrize("report", [17,29])
def test_debit_between_reads_deposit_order(fixture, paid, price, report):
    def tick(t):
        return (100,100,-2) if t<18 else (111,111,-1)
    at, nav = play(fixture, 42, tick, [(17,report,1,PNL), (paid,paid,10)])
    assert at is None and nav["sure"] and halt.F(nav["shares"]) == 100 + 10/halt.F(price)


@pytest.mark.parametrize("high,mid,lean,first", [(0,0,0,17), (0,5,2,17), (6,-9,0,12.05), (6,-5,0,17)])
def test_split_exit_with_one_withdrawal(fixture, high, mid, lean, first):
    # 一张划转回执不能解释两次余额扣款。两次减仓各自的交收没对全以前，不能先发出许可。
    _, ex, ft, _ = fixture
    def clock(): return {"serverTime": fixture[3][0]*1000 + 100*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        if t<18: return (100+high*(t==12),100,-3)
        return (86+mid,86,-2) if t<24 else (85+lean,85,-1)
    at, nav = play(fixture, 66, tick, [(17,17,-15), (first,29,1,PNL), (23,53,-1,PNL)])
    assert at is None and ft.log.call_args_list[4:9] == [call("hold")]*5
    price = halt.F(max(100+high,101+mid), 100)
    assert nav["sure"] and halt.F(nav["shares"]) == 100 - 15/price


@pytest.mark.parametrize("low,cross", [("76",42), ("76.01",None)])
def test_split_exit_during_income_lag(fixture, low, cross):
    # 高点 1.1，提现时份额变为 950/11。第一笔盈利的回执到达不应抹掉第二次减仓已扣的亏损。
    def tick(t):
        if t<18: return (110 if t==12 else 100),100,-3
        if t<24: return 86,86,-2
        return (low if t==42 else 80),85,-1
    rows = [(17,17,-15), (17,41,1,PNL), (23,53,-1,PNL)]
    at, nav = play(fixture, 66, tick, rows)
    assert at == cross
    if not cross: assert nav["sure"] and nav["shares"] == "950/11"


def test_split_exit_during_deposit_lag(fixture):
    # 入金在第一次减仓那拍到账，第二次减仓才拿到划转回执，不能按第二次的低价折算。
    def tick(t):
        if t<18: return (110 if t==12 else 100),100,-3
        if t<24: return 146,151,-2
        return (134 if t==42 else 145),150,-1
    rows = [(17,23,50), (17,29,1,PNL), (23,53,-1,PNL)]
    at, nav = play(fixture, 66, tick, rows)
    assert at is None and nav["sure"] and halt.F(nav["shares"]) == 100 + 50/halt.F(".96")


def test_split_exit_followed_by_deposit(fixture):
    # 先按实际扣款复核过的第二笔，不能在下一拍并入新入金。
    def tick(t):
        if t<18: return (106 if t==12 else 100),100,-3
        if t==18: return 101,101,-2
        cash = 100+10*(t>=30)
        return cash-5-11*(t==42),cash,-1
    at, nav = play(fixture, 72, tick, [(17,23,1,PNL), (23,35,-1,PNL), (29,53,10)])
    assert at is None and nav["sure"] and halt.F(nav["shares"]) == 100 + 10/halt.F(".95")


@pytest.mark.parametrize("first", [12.05,12.11])
def test_income_between_balances(fixture, first):
    _, ex, ft, now = fixture
    def clock(): return {"serverTime": now[0]*1000 + 100*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        if t<12: return 100,100,-3
        if t<18: return 117,125,-3
        if t<24: return 108,113,-2
        return (92 if t==42 else 103),101,-1
    rows = [(11,11,25), (first,41,-12,PNL), (18.05,23,-12,PNL)]
    at, _ = play(fixture, 72, tick, rows)
    assert at == 42


@pytest.mark.parametrize("reported", [23,29,41])
def test_income_between_balances_two_losses(fixture, reported):
    _, ex, ft, now = fixture
    def clock(): return {"serverTime": now[0]*1000 + 100*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        if t==0: return 100,100,-3
        if t==6: return 92,100,-3
        if t==12: return 120,110,-3
        if t==18: return 98,103,-2
        return 91,91,-1
    rows = [(11,11,10), (12.05,reported,-7,PNL), (18.05,53,-12,PNL)]
    at, _ = play(fixture, 66, tick, rows)
    assert at == 24


def test_income_between_balances_then_withdrawal(fixture):
    _, ex, _, now = fixture
    def clock(): return {"serverTime": now[0]*1000 + 100*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        if t<18: return 100,100,-3
        if t==18: return 102,97,-2
        cash = 90-15*(t>=30)
        return cash+2-8*(t==42),cash,-1
    rows = [(12.05,23,-3,PNL), (23,35,-7,PNL), (29,47,-15)]
    at, nav = play(fixture, 66, tick, rows)
    assert at is None and nav["sure"] and halt.F(nav["shares"]) == 100 - 15/halt.F(".92")


@pytest.mark.parametrize("flow,x,y,first,next_float,fall,at", [(10,-12,-1,5,2,11,42), (-15,5,-7,-5,0,8,None)])
def test_transfer_and_split_income_together(fixture, flow, x, y, first, next_float, fall, at):
    # 两笔减仓的净扣款可能夹着划转。两边都未回时不能先把游标推过它们。
    def tick(t):
        if t<18: return 100,100,-3
        cash = 100+flow+x+y*(t>=24)
        return cash+(first if t==18 else next_float)-fall*(t==42),cash,-2 if t==18 else -1
    rows = [(17,41,flow), (17,41,x,PNL), (23,35,y,PNL)]
    when, nav = play(fixture, 72, tick, rows)
    assert when == at
    if at is None: assert nav["sure"] and nav["shares"] == "85"


def test_old_deposit_before_delayed_settlement(fixture):
    def tick(t):
        if t < 18: return (92 if t==6 else 100),100,-3
        if t == 18: return 103,98,-2
        return (81 if t==42 else 92),97,-1
    at, _ = play(fixture, 72, tick, [(17,35,10),(17,41,-12,PNL),(23,53,-1,PNL)])
    assert at==42


@pytest.mark.parametrize("flow,x,y,prior,mid,post,drop,reported", [
    (-15,5,-7,-8,5,0,8,35), (10,-12,-7,-8,0,0,11,41)])
def test_old_transfer_before_last_receipt(fixture, flow, x, y, prior, mid, post, drop, reported):
    def tick(t):
        if t<18: return (100+prior if t==12 else 100),100,-3
        cash = 100+flow+x+y*(t>=24)
        return cash+(mid if t==18 else post)-drop*(t==42),cash,-2 if t==18 else -1
    rows = [(17,reported,flow), (16 if flow<0 else 17,53,x,PNL), (23,47,y,PNL)]
    at, _ = play(fixture, 72, tick, rows)
    assert at == 42


@pytest.mark.parametrize("report", [35,41])
def test_delayed_deposit_between_opposite_balance_moves(fixture, report):
    def tick(t):
        if t<18: return (106 if t==12 else 100),100,-3
        if t==18: return 98,103,-2
        return (90 if t==42 else 98),96,-1
    rows = [(17,report,10), (17,41,-7,PNL), (23,47,-7,PNL)]
    at, _ = play(fixture, 72, tick, rows)
    assert at == 42


@pytest.mark.parametrize("until", [36,72])
def test_opposite_balance_moves_wait_for_receipts(fixture, until):
    def tick(t):
        if t<18: return 100,100,-3
        if t==18: return 107,107,-2
        return 91,91,-1
    # 先实现 7，再亏 8，最后取走 8。流水倒序来，提现不改变当时的净值。
    rows = [(17,41,7,PNL), (21,35,-8,PNL), (23,59,-8)]
    at, nav = play(fixture, until, tick, rows)
    assert at is None
    if until==36:
        assert not nav["sure"] and nav["peak"]=="1"
    else:
        assert nav["sure"] and nav["value"]=="99/100" and nav["shares"]=="9100/99" and nav["peak"]=="107/100"


def test_opposite_balance_moves_no_transfer(fixture):
    def tick(t):
        if t<18: return 100,100,-3
        if t==18: return 110,105,-2
        return (85 if t==42 else 93),93,-1
    at, _ = play(fixture, 72, tick, [(17,53,5,PNL), (23,47,-12,PNL)])
    assert at==42


def prior_balance(root, **values):
    # a8bc69f 的账只有 away、owed，没有逐拍明细。新程序重开同一份账。
    book = root / "journal.ndjson"
    row = json.loads(book.read_bytes())
    nav = row["state"]["nav"]
    nav.update(base=82000, born=82000, sure=False, still=False, away=["0", "100000"])
    for k in ("pending_nav", "recheck", "reduced"): nav.pop(k, None)
    nav.update(values)
    row.pop("digest")
    row["digest"] = halt.sha256(halt.encode(row)).hexdigest()
    book.write_bytes(halt.encode(row) + b"\n")
    (root / ".tip").write_text(row["digest"])


@pytest.mark.parametrize("kind", ["profit", "loss", "deposit"])
def test_upgrade_with_unsettled_balance(fixture, kind):
    root = fixture[0]
    if kind == "profit":
        prior_balance(root, held={"AAVEUSDT":"-1"}, wallet="110", owed="10", value="21/25")
        def tick(t): return (84 if t<18 else 78),110,-1
        rows = [(-7,11,10,PNL)]
    elif kind == "loss":
        prior_balance(root, wallet="1759/20", owed="-241/20", value="1759/2000")
        def tick(t): return 87.95,87.95,0
        rows = [(-7,-1,-12,PNL), (-7,5,-.05,COST)]
    else:
        prior_balance(root, wallet="130", away=["30","100000"], still=True)
        def tick(t): return 130,130,0
        rows = [(-7,11,30)]
    at, final = play(fixture, 42, tick, rows)
    if kind == "profit": assert at == 18
    else:
        assert at is None and final["sure"] and final["peak"] == "1"
        assert (final["value"],final["shares"]) == (("1","130") if kind == "deposit" else ("1759/2000","100"))


@pytest.mark.parametrize("amount", [42.4, -42.4])
def test_transfer_at_balance_boundary(fixture, amount):
    _, ex, _, now = fixture
    def clock(): return {"serverTime": now[0]*1000 + 100*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        if t == 0: return 100,100,-1
        cash = 98.91 if t == 6 else round(98.91+amount,2)
        return cash,cash,0
    at, nav = play(fixture, 48, tick, [(3,23,-1.09,PNL),(6.065,11,amount)])
    assert at is None and nav["sure"] and nav["value"] == "9891/10000" and nav["peak"] == "1"


def test_round_trip_after_fee_timeout(fixture):
    def tick(t):
        cash = 100 if t == 0 else 129.98 if t == 60 else 99.98
        return cash,cash,-1
    at, nav = play(fixture, 7800, tick, [(59,59,-.02,FEE)], 60)
    assert at is None and nav["sure"] and nav["value"] == "4999/5000" and nav["peak"] == "1"


@pytest.mark.parametrize("debit,kind,want", [(-.02,FEE,"9889/10000"), (-2,PNL,"9691/10000"), (-24,PNL,None)])
def test_transfer_at_balance_boundary_with_settlement(fixture, debit, kind, want):
    _, ex, _, now = fixture
    def clock(): return {"serverTime": now[0]*1000 + 100*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        if t == 0: return 100,100,-2
        if t == 6: return 98.91,98.91,-1
        cash = round(141.31+debit,2)
        return cash,cash,-1 if kind == FEE else 0
    at, nav = play(fixture, 48, tick, [(3,23,-1.09,PNL),(6.065,11,42.4),(11,23,debit,kind)])
    if want is None: assert at == 12
    else: assert at is None and nav["sure"] and nav["value"] == want and nav["peak"] == "1"


def test_upgrade_after_income_before_commission(fixture):
    # 旧主线的 value 已经计入盈利，away 还在等另一条交收。不能把二者相加抬峰。
    prior_balance(fixture[0], held={"AAVEUSDT":"-1"}, wallet="5599/50",
                  value="28/25", peak="28/25", away=["599/50","100000"], still=True)
    def tick(t): return (103.98 if t<24 else 97.98),111.98,-1
    at, nav = play(fixture, 48, tick, [(-7,-1,12,PNL),(-7,23,-.02,COST)])
    assert at is None and nav["sure"] and nav["shares"] == "100" and nav["peak"] == "28/25"


@pytest.mark.parametrize("low,wallet,hit", [(83,105,48),(86,105,None),(83,81,None)])
def test_same_wallet_during_delayed_exit(fixture, low, wallet, hit):
    # 盈利的回执还在路上，剩余仓位从 107 回到 83。钱包另有划出时不能照搬原数。
    def tick(t):
        if t<18: return 100,100,-2
        if t==18: return 97,105,-1
        if t<48: return 107,105,-1
        return low,wallet,-1
    rows = [(17,53,5,PNL)]
    if wallet==81: rows.append((47,53,-24))
    at, _ = play(fixture, 72, tick, rows)
    assert at==hit


def test_same_wallet_while_commission_pending(fixture):
    def tick(t):
        if t<18: return 100,100,-2
        if t==18: return 94.98,102.98,-1
        return (104.98 if t<42 else 86.98 if t==42 else 80.98),102.98,-1
    at, _ = play(fixture, 72, tick, [(17,41,3,PNL), (17,53,-.02,COST)])
    assert at == 48


@pytest.mark.parametrize("profit,low", [(30,104),(1,81)])
def test_upgrade_after_offsetting_funding(fixture, profit, low):
    # 提现和新一期资金费相抵，不能拿刚来的交收对掉旧余额。
    root, ex, ft, now = fixture
    prior_balance(root, held={"AAVEUSDT":"-1"}, wallet=str(100+profit),
                  value=str(halt.F(100+profit,100)), owed=str(profit))
    rows = [(-8,5,profit,PNL), (-5.5,5,-1), (-5,-1,1,FEE)]
    at, nav = play(fixture, 24, lambda t: (low,100+profit,-1), rows)
    assert at is None and nav["sure"]
    assert ft.log.call_args_list[0] == call("hold")
    assert halt.F(nav["shares"]) == 100 - 100/halt.F(100+profit)


@pytest.mark.parametrize("first,at", [(83,0),(93,6)])
def test_funding_with_late_transfer_still_checks_line(fixture, first, at):
    prior_balance(fixture[0], held={"AAVEUSDT":"-1"}, wallet="105", value="23/20", owed="5")
    rows = [(-8,29,5,PNL), (-5.5,5,-5), (-5,-1,5,FEE)]
    when, _ = play(fixture, 42, lambda t: (first if t==0 else 83,105,-1), rows)
    assert when == at


def test_new_balance_ends_funding_recheck(fixture):
    prior_balance(fixture[0], held={"AAVEUSDT":"-1"}, wallet="101", value="101/100", owed="1")
    rows = [(-8,29,1,PNL), (-5.5,17,-1), (-5,-1,1,FEE)]
    when, nav = play(fixture, 12, lambda t: (100,101,-1) if t==0 else (95,96,-1), rows)
    assert when is None and not nav["sure"]
    assert "late_fee" not in nav["pending_nav"]
    assert halt.F(nav["pending_nav"].get("unsettled_high",95)) == 95


@pytest.mark.parametrize("pnl,fee,deposit,at", [(5,17,11,12),(17,11,-1,0),(11,5,5,12)])
def test_deposit_after_profit_on_unchanged_wallet(fixture,pnl,fee,deposit,at):
    prior_balance(fixture[0], held={"AAVEUSDT":"-1"}, wallet="101", value="103/100", owed="1")
    # 入金 1 见单后，低点 83 扣入金只剩 82，已低于 103 的八成。
    rows = [(-8,pnl,1,PNL),(-5.5,deposit,1),(-5,fee,-1,FEE)]
    when, _ = play(fixture, 42, lambda t: (83 if t==0 else 92,101,-1),rows)
    assert when == at


def test_new_reduction_while_fee_unconfirmed(fixture):
    prior_balance(fixture[0], held={"AAVEUSDT":"-2"}, wallet="101", value="111/100", owed="1")
    rows = [(-8,11,1.02,PNL),(-8,11,-.02,COST),(-3,11,-.98,PNL),(-3,11,-.02,COST),(-5,-1,1,FEE),(5,5,10)]
    def tick(t): return (100,101,-1) if t==0 else (98.5 if t==6 else 108,111,-1)
    when, _ = play(fixture, 24, tick, rows)
    assert when == 6


def test_recovered_before_fee_receipt(fixture):
    prior_balance(fixture[0], held={"AAVEUSDT":"-1"}, wallet="101", value="115/100", owed="1")
    rows = [(-8,17,1,PNL), (-5.5,11,-1), (-5,5,1,FEE)]
    when, _ = play(fixture,30,lambda t: (82 if t==0 else 95,101,-1),rows)
    assert when == 6


def test_later_peak_does_not_precede_earlier_low(fixture):
    prior_balance(fixture[0], held={"AAVEUSDT":"-1"}, wallet="102", value="101/100", owed="2")
    rows = [(-8,-1,2,PNL), (-5.5,17,-.02), (-5,11,.02,FEE)]
    when, nav = play(fixture,30,lambda t: (81 if t==0 else 103,102,-1),rows)
    assert when is None and nav["sure"]
    assert halt.F(nav["shares"]) == 100 - halt.F(2,101)


@pytest.mark.parametrize("low,hit", [(81.9,False),(79,True)])
def test_withdrawal_while_fee_and_profit_arrive_separately(fixture, low, hit):
    prior_balance(fixture[0], held={"AAVEUSDT":"-1"}, wallet="102", value="11/10", owed="2")
    rows = [(-8,17,2,PNL), (-5.5,-1,-11), (-5,29,11,FEE)]
    at, nav = play(fixture, 48, lambda t: (low,102,-1), rows)
    if hit:
        assert at is not None and at <= 18  # 最迟平仓交收到达时
    else:
        assert at is None and nav["sure"] and nav["shares"] == "90" and nav["value"] == "91/100"


@pytest.mark.parametrize("flow,loss,high,mid,low,stop", [
    (-15,-6,98,83,76,96), (15,-20,126,115,115,None), (0,-6,125,100,100,60)])
def test_peak_while_reviewing_debits(fixture, flow, loss, high, mid, low, stop):
    def tick(t):
        if t<18: return 100,100,-3
        if t<24: return 100,96,-2
        return (100+flow if t<36 else high if t<60 else mid if t<96 else low),96+flow+loss,-1
    rows = [(17,77,-4,PNL), (23,77,loss,PNL)]
    if flow: rows.append((22,77,flow))
    at, nav = play(fixture, 120, tick, rows)
    assert at == stop
    if stop is None:
        assert nav["sure"] and nav["shares"] == "115"
        assert halt.F(nav["peak"]) == halt.F(126,115)


def test_fill_after_balance_read(fixture):
    # 退出分两笔，第二笔在读完余额与读回结束时刻之间成交。下一拍才能拿到它的两条交收。
    _, ex, _, now = fixture
    def clock(): return {"serverTime": now[0]*1000 + 100*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    ex.fapiPublicGetTime.side_effect = clock
    def tick(t):
        if t == 0: return 100,100,-2
        if t == 6: return 102.02,101,-1
        return 102,102,0
    rows = [(s,s,v,k) for s in (5,6.065) for v,k in [(1.02,PNL),(-.02,COST)]]
    at, nav = play(fixture, 18, tick, rows)
    assert at is None and nav["sure"] and nav["owed"] == "0"
    assert len(nav["paid"]) == 4 and nav["value"] == "51/50"


@pytest.mark.parametrize("later", ["restart","expired","other"])
def test_peak_in_review_survives_reopen(fixture, later):
    def tick(t):
        if t<18: return 100,100,-3
        if t<24: return 100,96,-2
        return (125 if t>=36 else 100),90,-1
    _, nav = play(fixture, 48, tick)
    assert nav["peak"] == "1" and halt.F(nav["recheck"]["high"]) == halt.F(5,4)
    if later == "expired":
        fixture[3][0] += 7201
        at, nav = play(fixture, 6, lambda t: (110,90,-1))
        assert at is None and nav["peak"] == "5/4" and "recheck" not in nav
    elif later == "other":
        at, nav = play(fixture, 6, lambda t: (120,100,-1), [(-1,-1,10)])
        assert at is None and nav["late_cut"]["high"] == "5/4" and nav["peak"] == "1"
        fixture[3][0] += 601
        at, nav = play(fixture, 6, lambda t: (120,100,-1))
        assert at is None and nav["peak"] == "5/4" and "recheck" not in nav
    else:
        at, _ = play(fixture, 12, lambda t: (100,90,-1))
        assert at == 0


@pytest.mark.parametrize("post,late,stop", [(90,53,None),(75,53,54),(75,77,60)])
def test_partial_transfers_during_review(fixture,post,late,stop):
    # 钱包 79，入金晚到，提现更晚。不能只拿一半流水重判过去的低点，眼下触线仍要锁。
    def tick(t):
        if t<18: return 100,100,-3
        if t<24: return 100,96,-2
        if t<36: return 93,79,-1
        if t<42: return 88,79,-1
        if t<54: return 96,79,-1
        return post,79,-1
    rows = [(17,47,-4,PNL), (23,41,-7,PNL), (22,47,10), (22.5,late,-20)]
    when, nav = play(fixture, 96, tick, rows)
    if stop is None:
        assert when is None and nav["sure"] and halt.F(nav["shares"]) == halt.F(9330,103)
    else: assert when is not None and when<=stop


def test_late_deposit_after_rebound(fixture):
    # 旧份额上的谷底已弹回。迟到的入金单让这段回撤超过两成，平仓回执还没到也不能等。
    def tick(t):
        if t<18: return 100,100,-3
        if t<24: return 110,88,-2
        return (106 if t<36 else 92 if t<42 else 110),73,-1
    rows = [(17,59,-12,PNL), (22,47,6), (23,53,-21,PNL)]
    at, _ = play(fixture, 90, tick, rows)
    assert at == 48


@pytest.mark.parametrize("fee,low,when", [(False,92,60),(True,99,60),(False,95,None),(True,101,None)])
def test_high_across_opposite_closes(fixture, fee, low, when):
    # 两次减仓先盈后亏，回执还未到。插入一笔资金费，仍要从减仓后的浮盈高点判线。
    second = 24 if fee else 30
    rows = [(17,300,1,PNL), (second-1,300,-2,PNL)]
    if fee: rows.append((36,50,-.5,FEE))
    def tick(t):
        if t < 18: return 100,100,-4
        if t < second: return 117,101,-3
        charged = fee and t >= 42
        high = 124.5 if charged else 125 if fee and t>=36 else 117
        return (high if t<60 else low), (98.5 if charged else 99), -2
    at, nav = play(fixture, 324, tick, rows)
    assert at == when
    if when is None: assert nav["sure"] and nav["shares"] == "100"

@pytest.mark.parametrize("seen,low,when", [(44,100,54), (59,100,60), (44,100.01,None)])
def test_funding_preserves_reviewed_high(fixture, seen, low, when):
    # 减仓还在核账，之后的资金费已经对平。只差这一笔费用也不能丢掉收费前的高点。
    def tick(t):
        if t < 18: return 100,100,-4
        if t < 24: return 108,102,-3
        if t < 36: return (108 if t < 30 else 117),99,-2
        if t < 42: return 125,99,-2
        return (124.98 if t < 54 else low if t < 66 else 105),98.98,-2
    rows = [(17,65,2,PNL), (23,77,-3,PNL), (41,seen,-.02,FEE)]
    at, nav = play(fixture, 96, tick, rows)
    assert at == when
    if when is None: assert nav["sure"] and nav["shares"] == "100"

@pytest.mark.parametrize("fee,low,stop", [(False,92,66), (True,92,66), (False,97,None), (True,97,None)])
def test_high_after_late_deposit(fixture, fee, low, stop):
    # 两次减仓之间有一笔迟到的入金。复核原余额时看到的新高，之后再减仓或扣费仍然有效。
    def tick(t):
        if t < 18: return 100,100,-4
        if t < 24: return 100,98,-3
        if t < 30: return 105,95,-2
        if t < 66: return 120,95,-2
        return (low,94.9,-2) if fee else (low,92,-1)
    rows = [(17,300,-2,PNL), (22,47,5), (23,47,-8,PNL), (65,300,-.1,FEE) if fee else (65,300,-3,PNL)]
    at, nav = play(fixture, 318, tick, rows)
    assert at == stop
    if stop is None: assert nav["sure"]


@pytest.mark.parametrize("change,kind,low,stop", [(3,PNL,96,66), (3,PNL,96.1,None), (-1,PNL,96,66), (-1,PNL,96.1,None), (-.1,FEE,96,78), (-.1,FEE,96.1,None)])
def test_deferred_settlement_drawdown(fixture, change, kind, low, stop):
    # 两次减仓隔开一拍。后一次亏损和划入一起进钱包，先只看到划转。
    # 再减仓先按实际回撤判断。仓位没动等资金费核实，即使已反弹也要补判原低点。
    def tick(t):
        if t < 18: return 100,100,-5
        if t < 30: return 98,99,-4
        if t < 36: return 114,94,-3
        if t < 66: return 120,94,-3
        return (low if t < 78 else 99), 94+change, (-3 if kind==FEE else -2)
    rows = [(17,89,-1,PNL), (28,41,5), (29,53,-10,PNL), (65,77,change,kind)]
    assert play(fixture, 120, tick, rows)[0] == stop


@pytest.mark.parametrize("low,when", [(100,96), (100.1,None)])
def test_charge_at_start_of_pending(fixture, low, when):
    # 流水能在低点反弹后才送来。提款在上一段，首笔扣款核清后要带上原来最后一拍的高点。
    def tick(t):
        if t < 18: return 100,100,-5
        if t < 24: return 100,98,-4
        if t < 30: return 100,80,-3
        if t < 36: return 105,80,-3
        if t < 66: return 125,80,-3
        return (low if t < 78 else 109), 79.5, -3
    rows = [(17,89,-2,PNL), (22,77,-10), (23,59,-8,PNL), (65,95,-.5,FEE)]
    assert play(fixture, 126, tick, rows)[0] == when


@pytest.mark.parametrize("gain,high,loss,low,stop", [(1.5,126,5,96,60),(1,130,25,81,60),(1,125,5,100,60),(1,125,5,100.1,None)])
def test_close_and_drawdown_on_same_beat(fixture, gain, high, loss, low, stop):
    # 先止盈再止损。减仓和回撤同拍，平仓盈亏回执晚到不能把高点折掉。
    def tick(t):
        if t < 18: return 100,100,-4
        if t < 60: return (100 if t < 24 else high),100+gain,-3
        return low,100+gain-loss,-2
    rows = [(17,300,gain,PNL),(59,300,-loss,PNL)]
    assert play(fixture, 324, tick, rows)[0] == stop


@pytest.mark.parametrize("fee,low,when", [(-3,90,96), (-3,92,None), (.1,89,90), (.1,91,None)])
def test_late_transfer_after_another_settlement(fixture, fee, low, when):
    # 两次减仓夹着迟报入金。第三次减仓或资金费已经入账，逐拍对平时仍要判先前的低点。
    def tick(t):
        if t < 18: return 100,100,-5
        if fee < 0:
            if t < 30: return 100,96,-4
            if t < 36: return 114,92,-3
            if t < 66: return 110,92,-3
            return (low if t < 78 else 99),89,-2
        if t < 24: return 103,93,-4
        if t < 36: return 105,91,-3
        if t < 66: return 110,91,-3
        return (low if t < 78 else 99),91.1,-3
    rows = ([(17,89,-4,PNL), (28,47,8), (29,89,-12,PNL), (65,95,fee,PNL)] if fee < 0 else
            [(17,89,-7,PNL), (22,77,8), (23,59,-10,PNL), (65,77,fee,FEE)])
    at, nav = play(fixture, 120, tick, rows)
    assert at == when
    if when is None:
        assert nav["sure"] and "late_cut" not in nav
        assert halt.F(nav["shares"]) == (108 if fee < 0 else halt.F(10500,97))
        assert halt.F(nav["peak"]) == (halt.F(114,108) if fee < 0 else halt.F(103,100))
        fixture[3][0] += 7201
        at, nav = play(fixture, 6, lambda t: tick(121))
        assert at is None and nav["sure"]


@pytest.mark.parametrize("mode,low,stop", [
    ("rise",96,60), ("top",96,60), ("twice",96,60), ("top",100.8,60), ("twice",100.81,None)])
def test_reduced_at_the_high(fixture, mode, low, stop):
    # 止盈当拍见顶、止盈之后见顶、两次止盈，止损与下跌同拍。回执到得晚不能推迟真回撤。
    def tick(t):
        if t < 12: return 100,100,-4
        if t < 18: return (110 if mode=="top" else 100),100,-4
        if t < 36: return (126 if mode=="top" else 104),101.5,-3
        if t < 60: return (126,102.5,-2) if mode=="twice" else (126,101.5,-3)
        return (low,97.5,-1) if mode=="twice" else (low,96.5,-2)
    rows = [(17,300,1.5,PNL),(59,300,-5,PNL)]
    if mode=="twice": rows.insert(1,(35,300,1,PNL))
    assert play(fixture, 330, tick, rows)[0] == stop


@pytest.mark.parametrize("kind,raw,locked,sure,reads", [
    (FEE,"100",True,True,2), ("TRANSFER","100",False,True,2),
    ("timeout","100",False,False,2), ("missing","100",False,False,2), (FEE,"100.01",False,False,1)])
def test_debit_receipt_at_line(kind, raw, locked, sure, reads):
    # 初读相同。只在原始权益已触线且扣款未核时补查一次，不能重复采样余额或放行未知款。
    ex = Mock(timeout=10000)
    ex.fapiPublicGetTime.return_value = dict(serverTime=100000)
    balance = dict(multiAssetsMargin=False, totalMarginBalance="100", totalWalletBalance="100", positions=[])
    ex.fapiPrivateV2GetAccount.return_value = balance
    ex.fapiPrivateGetIncome.return_value = []
    old = halt.sample(ex, None)
    ex.fapiPublicGetTime.return_value = dict(serverTime=106000)
    balance["totalMarginBalance"] = "125"
    old = halt.sample(ex, old)
    assert old["peak"] == "5/4"
    ex.reset_mock()
    stamps = []
    def income(query):
        if query.get("incomeType") == "TRANSFER": stamps.append(ex.timeout)
        if len(stamps) < 2 or kind == "missing": return []
        if kind == "timeout": raise TimeoutError
        if query.get("incomeType",kind) != kind: return []
        return [dict(asset="USDT", incomeType=kind, tranId=1, time=110000, income="-0.1")]
    ex.fapiPrivateGetIncome.side_effect = income
    ex.fapiPublicGetTime.return_value = dict(serverTime=112000)
    balance.update(totalMarginBalance=raw, totalWalletBalance="99.9")
    nav = halt.sample(ex, old, old)
    assert nav["locked"] is locked and nav["sure"] is sure
    assert stamps == [10000,1000][:reads] and ex.timeout == 10000
    ex.fapiPrivateV2GetAccount.assert_called_once_with()


@pytest.mark.parametrize("extra,hit", [(0,True), (10,False), (None,False)])
def test_reread_after_old_transfer(extra, hit):
    # 同样的余额变化，可能是减仓盈利，也可能夹了划出。第一次只看到更早的划转。
    ex = Mock(timeout=10000)
    stamp = 100000
    rows = [(17,41,-7,PNL), (28,77,-10,"TRANSFER"), (29,59,-12,PNL)]
    reads = 0
    def income(q):
        nonlocal reads
        if q.get("incomeType") == "TRANSFER": reads += 1
        bills = rows.copy()
        if reads > 1 and extra is not None:
            bills.append((65,77,3+extra,PNL))
            if extra: bills.append((64,77,-extra,"TRANSFER"))
        return [dict(tranId=ms, asset="USDT", time=stamp+ms*1000, income=str(v), incomeType=k)
                for ms,seen,v,k in bills if seen < t and q.get("incomeType",k) == k and q["startTime"] <= stamp+ms*1000 <= q["endTime"]]
    ex.fapiPrivateGetIncome.side_effect = income
    nav = None
    for t in range(0,84,6):
        reads = 0
        ex.fapiPublicGetTime.return_value = dict(serverTime=stamp+t*1000)
        equity, wallet, qty = next((e,w,q) for u,e,w,q in [
            (18,100,100,-5),(30,100,93,-4),(36,99,71,-3),(66,125,71,-3),(78,101,74,-2),(84,99,74,-2)] if t<u)
        ex.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False, totalMarginBalance=str(equity),
            totalWalletBalance=str(wallet), positions=[dict(symbol="ETHUSDT", positionAmt=str(qty), isolated=True)])
        nav = halt.sample(ex, nav, nav)
        assert nav["locked"] == (t == 78 and hit)
    assert reads == 2 and ex.timeout == 10000
    assert nav["sure"] == (extra is not None)



@pytest.mark.parametrize("low,when", [(101,150), (112,None)])
def test_peak_before_more_reductions(fixture, low, when):
    # 前次减仓后见过的高点，不能被后两次减仓之间的划转抹掉。
    def tick(t):
        if t < 18: return 100,100,-6
        if t < 36: return 98,98,-5
        if t < 60: return 130,98,-5
        if t < 66: return 120,96,-4
        return (120 if t < 150 else low),93,-3
    rows = [(17,37,-2,PNL), (59,79,-2,PNL), (62,82,5), (65,85,-8,PNL)]
    assert play(fixture, 186, tick, rows)[0] == when


def test_peak_available_to_previous_version(fixture):
    def tick(t):
        if t < 18: return 100,100,-3
        return (98 if t < 36 else 130),98,-2
    _, nav = play(fixture, 48, tick, [(17,400,-2,PNL)])
    # 回滚读到的主账必须能直接比线。
    assert nav["peak"] == "13/10"
    assert play(fixture, 6, lambda t: (103,98,-2))[0] == 0


@pytest.mark.parametrize("low,stop", [(98,None), (87,66)])
def test_two_transfers_after_a_close(fixture, low, stop):
    # 第二次划出先报到，第一次划入夹在减仓里面。保留待核高点，不把它和新份额混用。
    def tick(t):
        if t < 18: return 100,100,-5
        if t < 30: return 100,93,-4
        if t < 36: return 95,93,-3
        if t < 66: return 125,93,-3
        return (low if t < 78 else 99),83,-3
    rows = [(17,107,-7,PNL), (28,113,8), (29,107,-8,PNL), (65,65,-10)]
    at, nav = play(fixture, 156, tick, rows)
    assert at == stop
    if stop is None:
        assert nav["sure"] and halt.F(nav["peak"]) == halt.F(125,100)*halt.F(87,95)


def test_high_during_another_transfer(fixture):
    def tick(t):
        if t<18: return 100,100,-3
        if t<24: return 100,96,-2
        return (125 if t>=36 else 100),90,-1
    _, nav = play(fixture, 48, tick)
    assert nav["peak"] == "1" and nav["recheck"]["high"] == "5/4"
    # 另一次入金报到，保留未核高点。重启后仍要用它判线。
    at, nav = play(fixture, 6, lambda t: (120,100,-1), [(-1,-1,10)])
    assert at is None and nav["late_cut"]["high"] == "5/4"
    assert play(fixture, 12, lambda t: (105,100,-1))[0] == 0

@pytest.mark.parametrize("kind,locked", [(FEE,True), ("TRANSFER",False), ("missing",False)])
@pytest.mark.parametrize("drop", [66,78])
def test_recheck_against_prior_balance(kind, locked, drop):
    # 已知的划出记在此前的一拍，扣款出现在高点之后。当拍再查一次，只按能核对的回执判线。
    ex = Mock(timeout=10000)
    reads = 0
    def income(q):
        nonlocal reads
        if q.get("incomeType") == "TRANSFER": reads += 1
        bills = [(28,-10,"TRANSFER")] if t >= 60 else []
        if t == drop and reads == 2 and kind != "missing": bills.append((65,-.1,kind))
        return [dict(tranId=s, asset="USDT", time=100000+s*1000, income=str(v), incomeType=k)
                for s,v,k in bills if q.get("incomeType",k) == k and q["startTime"] <= 100000+s*1000 <= q["endTime"]]
    ex.fapiPrivateGetIncome.side_effect = income
    nav = None
    for t in range(0,drop+6,6):
        reads = 0
        ex.fapiPublicGetTime.return_value = dict(serverTime=100000+t*1000)
        equity, wallet, qty = next((e,w,q) for u,e,w,q in [
            (18,100,100,-5),(30,100,96,-4),(36,99,78,-3),(66,120,78,-3),(drop,99,77.9,-3),(84,96,77.9,-3)] if t<u)
        ex.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False, totalMarginBalance=str(equity),
            totalWalletBalance=str(wallet), positions=[dict(symbol="ETHUSDT", positionAmt=str(qty), isolated=True)])
        nav = halt.sample(ex, nav, nav)
        assert nav["locked"] == (t == drop and locked)
    assert reads == 2 and ex.timeout == 10000
    if kind == "missing": assert not nav["sure"]


@pytest.mark.parametrize("receipt", [59,65,300])
@pytest.mark.parametrize("low,kind,reported,stop", [
    (100.8,PNL,65,66), (100.8,PNL,77,78), (100.9,PNL,77,None),
    (96,PNL,83,84), (100.8,"TRANSFER",77,None), (101,"TRANSFER",83,None)])
def test_debit_one_beat_after_reduction(fixture, receipt, low, kind, reported, stop):
    # 上次止盈流水和这次减仓交错。先见仓量变化，下一拍才扣款。只按对得上的交收回放低点。
    def tick(t):
        if t < 18: return 100,100,-4
        if t < 60: return 126,101.5,-3
        if t < 66: return 101,101.5,-2
        return (low if t < 72 else 107),96.5,-2
    rows = [(17,receipt,1.5,PNL),(59 if kind == PNL else 65,reported,-5,kind)]
    at, nav = play(fixture, 318, tick, rows)
    assert at == stop
    if at is None: assert nav["sure"]


@pytest.mark.parametrize("delta,transfer,high,first,low,post", [
    (-15,-1,120,114,99,96), (-10,-1,120,111,101,96), (-15,-5,130,118,103,100)])
def test_partial_debit_after_reduction(fixture, delta, transfer, high, first, low, post):
    # 前一笔回执已到，后一次扣款夹有提现。只看到部分亏损时，不能拿它解释整个余额。
    def tick(t):
        if t < 18: return 100,100,-4
        if t < 60: return high,101,-3
        if t < 66: return first,101,-2
        return (low if t < 78 else post),101+delta,-2
    rows = [(17,59,1,PNL), (59,71,delta-transfer,PNL), (65,95,transfer)]
    at, nav = play(fixture, 96, tick, rows)
    assert at is None and not nav["sure"]


def test_missing_debit_receipt_after_reduction(fixture):
    def tick(t):
        if t < 18: return 100,100,-4
        if t < 60: return 125,101,-3
        if t < 66: return 105,101,-2
        return 103,96,-2
    at, nav = play(fixture, 150, tick, [(17,59,1,PNL)])
    assert at is None and not nav["sure"] and nav["peak"] == "5/4"


@pytest.mark.parametrize("fees,low,back,stop", [
    (False,100,9999,66), (False,100,246,66), (False,104,9999,66), (False,104.01,9999,None),
    (True,103.9,9999,90), (True,104,9999,90), (True,104.01,9999,None)])
def test_verified_cost_after_reductions(fixture, fees, low, back, stop):
    # 第一笔平仓回执晚到，第二笔平仓后权益升到 130。没有划转，回落到 104 当拍就要锁。
    rows = [(17,32,-2,PNL), (35,35,-3,PNL)]
    if fees:
        rows += [(s,s,-.1,COST) for s in (59,65,71)]
    else:
        rows.append((59,59,-6,PNL))
    def tick(t):
        if t < 18: return 100,100,-6
        if t < 36: return 98,98,-5
        if t < 42: return 98,95,-4
        if fees:
            n = min(3, max(0, (t-60)//6+1))
            return (130-n/10 if t < 90 else low),95-n/10,-4-n
        # 第三次先到仓量，下一拍才到钱包和权益。弹回也不能跳过已触线的那拍。
        return (130 if t < 66 else low if t < back else 117),(95 if t < 66 else 89),(-4 if t < 60 else -3)
    assert play(fixture, 264, tick, rows)[0] == stop


@pytest.mark.parametrize("transfer,seen,stop", [(True,23,None),(True,17,None),(False,23,24),(False,17,18)])
def test_flat_close_before_debit(fixture, transfer, seen, stop):
    # 连着两次减仓，钱包直到下一拍才扣 10。也可能两次都打平，扣的是划出。
    rows = [(4,seen,.02,PNL),(5,seen,-.02,COST),(10,seen,.02 if transfer else -9.98,PNL),(11,seen,-.02,COST)]
    if transfer: rows.append((17,seen,-10))
    def tick(t):
        equity = 125 if t == 12 else 110 if t >= 24 else 100
        return equity,(90 if t >= 18 else 100),-3+(t>=6)+(t>=12)
    at, nav = play(fixture, 66, tick, rows)
    assert at == stop
    if seen == 23: assert fixture[2].log.call_args_list[3] == call("hold")
    if transfer: assert nav["sure"] and halt.F(nav["shares"]) == 92


@pytest.mark.parametrize("low,stop", [(80,120), (88,120), (88.01,None)])
def test_deferred_income_across_reductions(fixture, low, stop):
    # 第一笔盈利核平时第二笔只读到减仓，扣款又比回执早到。接着第三笔盈利，不丢第二笔。
    rows = [(23,53,2,PNL), (53,64,-15,PNL), (65,70,3,PNL)]
    def tick(t):
        if t < 12: return 100,100,-6
        if t < 24: return 110,100,-6
        if t < 54: return 110,102,-5
        if t < 60: return 110,102,-4
        if t < 66: return 95,87,-4
        return (95 if t < 120 else low),90,-3
    at, nav = play(fixture, 180, tick, rows)
    assert at == stop
    if stop is None: assert nav["sure"]


@pytest.mark.parametrize("low,stop", [(100,72), (104,72), (104.01,None)])
def test_verified_cost_with_position_reopened(fixture, low, stop):
    # 同拍止损又开回原量，平仓亏损已核平，没有划转。
    rows = [(23,38,-5,PNL), (35,35,-5,PNL), (59,59,-15,PNL)]
    def tick(t):
        if t < 24: return 100,100,-4
        if t < 36: return 95,95,-3
        if t < 48: return 90,90,-2
        if t < 60: return 130,90,-2
        return (115 if t < 72 else low),75,-2
    assert play(fixture, 96, tick, rows)[0] == stop


def test_deferred_credit_with_funding_and_deposit(fixture):
    # 后一笔盈利晚到，整点又同时扣资金费和入金。两笔相抵不能证明扣款和入金均未发生。
    fixture[3][0] = 3600 - 16
    rows = [(4,11,1.02,PNL), (5,11,-.02,COST), (10,17,10.02,PNL), (11,17,-.02,COST),
            (16,29,-1,FEE), (17,29,1)]
    def tick(t):
        if t < 6: return 100,100,-3
        if t < 12: return 101,101,-2
        if t < 18: return 110,101,-1
        return (88.5 if t == 18 else 99),111,-1
    assert play(fixture, 60, tick, rows)[0] == 18


@pytest.mark.parametrize("seen,low,stop", [(11,100,None), (29,100,None), (29,96.01,None), (29,96,48), (29,95.99,48)])
def test_first_reduction_with_delayed_deposit(fixture, seen, low, stop):
    # 减仓净亏 15 与入金 10 同拍。核清后份额 110，权益从 120 回到 96 才是两成。
    rows = [(10,seen,-15,PNL), (11,seen,10)]
    def tick(t):
        if t < 12: return 100,100,-3
        return (120 if t < 48 else low),95,-2
    at, nav = play(fixture, 84, tick, rows)
    assert at == stop
    if stop is None:
        assert nav["sure"] and nav["shares"] == "110" and nav["peak"] == "12/11"


@pytest.mark.parametrize("flow,low,stop", [(6,76,402), (6,85,402), (6,85.01,None), (-6,75,402), (-6,75.01,None), (0,80,402)])
def test_reduction_after_settled_transfer(fixture, flow, low, stop):
    # 两次减仓都先读到持仓变化，下一拍才扣款。中间的划转只改份额，第二次的亏损仍要计入。
    rows = [(5,11,-4,PNL), (395,401,-15,PNL)] + ([(199,199,flow)] if flow else [])
    def tick(t):
        if t < 6: return 100,100,-8
        if t < 12: return 96,100,-7
        if t < 204: return 96,96,-7
        if t < 402: return 96+flow,96+flow,-7 if t < 396 else -5
        return low,81+flow,-5
    at, nav = play(fixture, 426, tick, rows)
    assert at == stop
    if stop is None:
        assert nav["sure"] and halt.F(nav["shares"]) == 100 + halt.F(100*flow,96)


@pytest.mark.parametrize("flow,low,stop", [(-15,76,None), (-15,72.5,402), (15,94,402), (15,100,402), (15,100.01,None)])
def test_transfer_after_reduced_position(fixture, flow, low, stop):
    # 这次减仓打平。下拍才动的钱可能是另一笔迟报的划转，不能凭仓量变化就认成交亏损。
    def tick(t):
        if t < 6: return 100,100,-8
        if t < 12: return 96,100,-7
        if t < 204: return 96,96,-7
        if t < 402: return 102,102,-7 if t < 396 else -5
        return low,102+flow,-5
    at, nav = play(fixture, 432, tick, [(5,11,-4,PNL), (199,199,6), (401,414,flow)])
    assert at == stop
    if stop is None: assert nav["sure"]


@pytest.mark.parametrize("low,stop", [(92.5,24), (97.6,24), (97.61,None)])
def test_three_partial_closes_before_debits(fixture, low, stop):
    # 每次先看见仓量减少，余额迟一拍。成交明细逐笔对应，中间高点仍要算。
    def tick(t):
        if t < 6: return 100,100,-12
        if t < 12: return 100,100,-10
        if t < 18: return 122,99,-9
        if t < 24: return 122,98,-4
        return low,88,-4
    rows = [(5,11,-1,PNL), (11,14,-1,PNL), (17,17,-10,PNL)]
    assert play(fixture, 72, tick, rows)[0] == stop


@pytest.mark.parametrize("kind,low,later,stop", [
    (PNL,84.9,84.9,None), (PNL,84.9,110,None), (PNL,80,90,12), (PNL,80,80,12),
    ("TRANSFER",84.9,84.9,12), ("TRANSFER",84.9,105,12), ("TRANSFER",85,105,12), ("TRANSFER",85.01,105,None),
    (None,84.9,105,12)])
def test_credit_available_at_second_read(fixture, kind, low, later, stop):
    # 相同的第一拍。完整复读才有交收或划转凭据，按首读的权益复核，不用反弹后的价格换份额。
    rows, reads = [], fixture[1].fapiPrivateV2GetAccount
    initial = reads.call_count
    def tick(t):
        if t < 6: return 100,100,-6
        if t < 12: return 100,100,-4
        if reads.call_count > initial + 3 and kind and not rows:
            rows.append((5 if kind == PNL else 11,11,5,kind))
        return (low if reads.call_count <= initial + 3 else later),105,-4
    at, nav = play(fixture, 36, tick, rows)
    assert at == stop
    if stop is None: assert nav["sure"]


@pytest.mark.parametrize("low,stop", [(86,18), (87,18), (87.01,None)])
def test_debit_and_deposit_available_after_rebound(fixture, low, stop):
    # 钱包共多 5，其中 7 是划入、2 是亏损。迟到的两张回执要能核回价格反弹之前那一拍。
    def tick(t):
        if t < 6: return 100,100,-7
        if t < 12: return 100,100,-3
        return (low if t == 12 else 115),105,-3
    assert play(fixture, 36, tick, [(5,17,-2,PNL), (11,17,7)])[0] == stop


@pytest.mark.parametrize("seen,low,stop", [(17,80.5,18), (17,81,18), (17,81.01,None),
                                           (11,80.5,12), (11,81,12), (11,81.01,None)])
def test_credit_on_reread_during_funding(fixture, seen, low, stop):
    # 首读和复读的钱包一样，复读才查到盈利。整点资金费与入金相抵，回执到时按首读权益判线。
    at, _ = replay_credit(fixture, low, [(10,seen,-1,FEE), (11,seen,1)])
    assert at == stop


def replay_credit(fixture, low, more, intervening=None):
    fixture[3][0] = 3600 - 10
    rows, reads = [], fixture[1].fapiPrivateV2GetAccount
    initial = reads.call_count
    def tick(t):
        if t < 6: return 100,100,-6
        if t < 12: return 100,100,-4
        if reads.call_count > initial + 3 and not rows:
            rows.extend([(5,11,5.02,PNL), (5,11,-.02,COST), *more])
        if t >= 18 and intervening: return intervening
        return (low if reads.call_count <= initial + 3 else 81.1),105,-4
    return play(fixture, 42, tick, rows)


@pytest.mark.parametrize("next_read,extra", [
    ((95,105,-2), []), ((95,103,-2), [(17,17,-2,PNL)]),
    ((97,107,-4), [(17,17,2)]), ((95,107,-2), [(17,17,2,PNL)])])
def test_first_balance_survives_changes(fixture, next_read, extra):
    at, _ = replay_credit(fixture, 80.5, [(10,29,-1,FEE), (11,29,1), *extra], next_read)
    assert at == 30
    assert fixture[2].log.call_args_list[2:5] == [call("hold")] * 3


def test_first_balance_review_expires(fixture):
    # 没有后续流水，原有的两小时复核期结束后恢复。期间重启也不提前放行。
    at, nav = replay_credit(fixture, 80.5, [])
    assert at is None and not nav["sure"]
    assert fixture[2].log.call_args_list[2:] == [call("hold")] * 5
    fixture[3][0] = 3602 + 7200
    at, nav = play(fixture, 12, lambda t: (95,105,-4))
    assert at is None and nav["sure"] and "credit_low" not in nav
    assert fixture[2].log.call_args_list[-2:] == [call("hold"), call("ready")]

@pytest.mark.parametrize("points,rows,stop", [
    ({0:(100,100,-10), 12:(99,99,-9), 18:(99,99,-7), 24:(96,96,-4), 30:(75,75,-4)},
     [(11,17,-1,PNL), (17,23,-3,PNL), (23,29,-21,PNL)], 30),
    ({0:(100,100,-8), 12:(101,101,-7), 18:(101,101,-6), 24:(100,100,-6), 30:(100,100,-3), 36:(75,75,-3)},
     [(11,17,1,PNL), (17,29,-1,PNL), (29,65,-25,PNL)], 36),
    ({0:(100,100,-8), 6:(115,100,-8), 12:(115,101,-7), 18:(115,101,-6), 24:(115,100,-6),
      30:(100,100,-3), 36:(115,115,-3), 60:(105,115,-3)}, [(11,17,1,PNL), (17,29,-1,PNL), (29,41,15,PNL)], None),
    ({0:(100,100,-8), 6:(96,100,-7), 12:(96,96,-7), 204:(102,102,-7), 396:(102,102,-5), 408:(76,87,-5)},
     [(5,11,-4,PNL), (199,199,6), (395,407,-15,PNL)], 408),
    ({0:(100,100,-10), 12:(100,100,-7), 18:(97,97,-4), 24:(76,76,-4)}, [(11,17,-3,PNL), (17,23,-21,PNL)], 24),
    ({0:(100,100,-9), 6:(100,100,-8), 12:(100,99,-8), 30:(80,79,-8), 72:(80.1,79.1,-8)},
     [(1,11,-1,PNL), (21,29,-20), (69,77,.1,FEE)], None)])
def test_previous_receipt_during_close(fixture, points, rows, stop):
    # 上一次减仓的凭据不能拿来认定这次也已结清。另对照划出先到账和延迟两拍的扣款。
    def tick(t):
        return points[max(i for i in points if i <= t)]
    at, nav = play(fixture, max(points)+48, tick, rows)
    assert at == stop
    if stop is None: assert nav["sure"]


@pytest.mark.parametrize("points,rows,stop", [
    *(({0:(100,100,-7), 6:(102,102,-7), 12:(102,102,-4), 18:(92,92,-4), 24:(end,end,-4)},
       [(11,17,-10,PNL), (12,13,debit,PNL), (5,6,2)], stop)
      for end, debit, stop in [(76,-16,24), (81.6,-10.4,24), (81.61,-10.39,None)]),
    *(({0:(100,100,-6), 6:(100,100,-4), 12:(92,92,-4), 18:(72,72,-4), 42:(low,72,-4)},
       [(3,23,-8,PNL), (7,7,-20)], stop)
      for low, stop in [(62,42), (62.6,42), (62.61,None)])])
def test_transfer_split_close(fixture, points, rows, stop):
    # 先入金后分两次扣款，或划出凭据先于扣款，实付逐笔核齐后按正确份额比线。
    def tick(t):
        return points[max(i for i in points if i <= t)]
    at, nav = play(fixture, max(points)+48, tick, rows)
    assert at == stop
    if stop is None: assert nav["sure"]


@pytest.mark.parametrize("close", [False, True])
@pytest.mark.parametrize("low,other,seen,stop", [
    (82,1,11,12), (82,1,17,18), (82,1,29,30), (82.01,1,29,None),
    (80.5,-1,11,None), (80.5,-1,17,None), (80.5,-1,29,None),
    (80.5,-1,(17,17,17,29),None), (80.5,-1,(29,17,29,17),None),
    (82,1,(11,11,29,29),30), (80.5,-1,(11,11,29,29),None), (82,-1,(11,11,29,29),None),
    (82,1,(11,29,29,11),30), (80.5,-1,(11,29,29,11),None),
    (82,1,(29,11,29,11),30), (80.5,-1,(11,11,11,29),None)])
def test_split_funding_before_recovery(fixture, low, other, seen, stop, close):
    split_reports(fixture, low, other, seen, stop, close, 10)


@pytest.mark.parametrize("hour", [5.5,6])
@pytest.mark.parametrize("low,stop", [(82,18), (82.01,None)])
@pytest.mark.parametrize("reports", [17,(11,17,11,17),(11,17,17,17),(17,17,11,17)])
def test_funding_at_prior_sample(fixture, hour, low, stop, reports):
    # 整点落在上一次采样或稍早，交收和划转在下一次采样后才一起查到。
    split_reports(fixture, low, 1, reports, stop, False, hour)


@pytest.mark.parametrize("extra", [11.5,17])
@pytest.mark.parametrize("low,stop", [(82,18),(82.01,None)])
@pytest.mark.parametrize("amount", [20,-20])
@pytest.mark.parametrize("posted", [17,29])
def test_separate_deposit_after_funding(fixture, low, stop, extra, amount, posted):
    # 第三笔划转和前两笔一起报到，只有前两笔在首读时已经计入余额。
    split_reports(fixture, low, 1, posted, stop if stop is None else posted+1, False, 10, extra, amount)


def split_reports(fixture, low, other, seen, stop, close, hour, extra=0, amount=0):
    start=3600-hour
    # 两个币种在同一整点结算。分批报到的资金费、划转要对同一次首读复核。
    root, ex, ft, now = fixture
    fa, ta, fb, tb = seen if isinstance(seen, tuple) else (min(seen,17), min(seen,17), seen, seen)
    seen = max(fa, ta, fb, tb)
    rows = [(5,11,5.02,PNL,"A"), (5,11,-.02,COST,"A"),
            (hour,fa,-1,FEE,"A"), (10.5,ta,1,"TRANSFER",""),
            (hour,fb,-other,FEE,"B"), (11,tb,other,"TRANSFER","")]
    if extra: rows.append((extra,seen,amount,"TRANSFER",""))
    if close: rows.append((17,17,-2,PNL,"A"))
    def income(q):
        if ex.fapiPrivateV2GetAccount.call_count < 5: return []
        return [dict(symbol=s, tranId=j, incomeType=k, time=int((start+t)*1000), asset="USDT", income=str(v))
                for j,(t,late,v,k,s) in enumerate(rows) if now[0]-start > late and q.get("incomeType",k) == k
                and q["startTime"] <= (start+t)*1000 <= q["endTime"]]
    ex.fapiPrivateGetIncome.side_effect = income
    def read():
        t = now[0]-start
        closed = close and t >= 18
        equity = 100 if t < 12 else 95 if t >= 18 else low if ex.fapiPrivateV2GetAccount.call_count == 4 else 82.1
        later=amount if extra and t>=18 else 0
        return dict(multiAssetsMargin=False, totalMarginBalance=str(equity+later), totalWalletBalance=str(100+5*(t>=12)-2*closed+later),
                    positions=[dict(symbol="A", positionAmt="-6" if t < 6 else "-2" if closed else "-4", isolated=True),
                               dict(symbol="B", positionAmt="-1", isolated=True)])
    ex.fapiPrivateV2GetAccount.side_effect = read
    with Guard(root, ex, ft) as guard:
        for t in range(0,42,6):
            now[0] = start+t
            ready = guard.update(False)
            if guard.halted:
                assert t == stop
                return
            if 12 <= t <= seen: assert not ready
    assert stop is None and ready


@pytest.mark.parametrize("wallet,equity,events,due", [
    ([100,100,101,95,83,80,74], [], [(2,1),(3,-6),(4,-12),(4,-3),(5,-6)], 30),
    ([100,100,106,94,109,109,95], [], [(2,6),(3,-12),(7,15),(8,1),(7,-15)], None),
    ([100,100,97,102,103,103,103,113], [], [(2,-3),(3,-1),(3,6),(6,1),(9,10)], None),
    ([100,100,99,105,105,78,78,78], [100,108,102,105,105,78,91,73], [(1,-1),(3,6),(5,-12),(5,-15)], 30)])
def test_overlapping_close_receipts(fixture, wallet, equity, events, due):
    # 每六秒一笔，余额与成交凭据各自延后。没有划转，核清后份额仍为 100。
    def tick(t):
        i = min(t//6, len(wallet)-1)
        return (equity or wallet)[i],wallet[i],-10+min(i,len(events))
    rows = [(6*j-1,6*seen-1,amount,PNL) for j,(seen,amount) in enumerate(events,1)]
    at, nav = play(fixture, 84, tick, rows)
    assert at == due
    if at is None: assert nav["sure"] and nav["shares"] == "100"


@pytest.mark.parametrize("kind,stop", [(PNL,54), ("TRANSFER",None)])
def test_second_of_two_debits(fixture, kind, stop):
    # 两次减仓都先于钱包。末笔回执出现前，亏损和打平后划出有完全相同的余额。
    def tick(t):
        value = (100,100,85,88,88,88,82,67)[min(7,t//6)]
        return value,value,-10+min(t//6,5)
    rows = [(5,5,-15,PNL), (11,17,15,PNL), (17,17,-12,PNL), (23,35,-6,PNL),
            (29 if kind == PNL else 41,53,-15,kind)]
    at, nav = play(fixture, 84, tick, rows)
    assert at == stop
    assert fixture[2].log.call_args_list[7:9] == [call("hold")] * 2
    if at is None: assert nav["sure"]


@pytest.mark.parametrize("low,stop", [(84,36), (86.4,36), (86.41,None)])
def test_debit_after_partial_credit(fixture, low, stop):
    def tick(t):
        i = min(t//6,6)
        return (100,100,88,94,108,low,low)[i],(100,100,88,94,95,89,89)[i],-10+min(i,4)
    rows = [(5,11,-12,PNL), (11,35,6,PNL), (17,53,1,PNL), (23,35,-6,PNL)]
    at, nav = play(fixture, 84, tick, rows)
    assert at == stop
    if at is None: assert nav["sure"]


@pytest.mark.parametrize("other,low,stop", [
    (None,80.99,18), (None,81,None), ("未报",80.99,7218), ("未报",81,None),
    ("对冲",80.99,None), ("迟报",81.95,30), ("迟报",82.01,None),
    ("再划出",80.99,7218), ("再划出",81,None)])
def test_balance_between_funding_reports(fixture, other, low, stop):
    # 入金与资金费相抵，复读才对平。份额以首读为准，复核期间的低点也要跨重启补判。
    root, ex, ft, now = fixture
    rows=[(5,11,5.02,PNL,"A"), (5,11,-.02,COST,"A"), (10,11,-1,FEE,"A"), (10.5,11,1,"TRANSFER","")]
    if other in ("对冲","迟报"):
        change = -1 if other=="对冲" else 1
        rows.extend([(10,29,-change,FEE,"B"), (11,29,change,"TRANSFER","")])
    if other=="再划出": rows.append((23,29,-10,"TRANSFER",""))
    def income(q):
        if ex.fapiPrivateV2GetAccount.call_count < 5: return []
        return [dict(symbol=s, tranId=j, incomeType=k, time=int((3590+t)*1000), asset="USDT", income=str(v))
                for j,(t,late,v,k,s) in enumerate(rows) if now[0]-3590 > late and q.get("incomeType",k) == k
                and q["startTime"] <= (3590+t)*1000 <= q["endTime"]]
    ex.fapiPrivateGetIncome.side_effect = income
    def read():
        t=now[0]-3590
        first=82.01 if other=="迟报" else 81.01
        raw=100 if t<12 else low if t==18 else 95 if t>18 else first if ex.fapiPrivateV2GetAccount.call_count==4 else 82.1
        out=10 if other=="再划出" and t>=24 else 0
        if t==24 and out: raw=75
        positions=[dict(symbol="A",positionAmt="-6" if t<6 else "-4",isolated=True)]
        if other: positions.append(dict(symbol="B",positionAmt="-1",isolated=True))
        return dict(multiAssetsMargin=False,totalMarginBalance=str(raw),totalWalletBalance=str(105-out if t>=12 else 100),
                    positions=positions)
    ex.fapiPrivateV2GetAccount.side_effect=read
    # 连续采样推进收入查询起点，重启后要保留早先查到的资金费。
    for t in [0,6,12,18,24,30,618,1218,1818,7218]:
        with Guard(root,ex,ft) as guard:
            now[0]=3590+t
            ready=guard.update(False)
            if guard.halted:
                assert t==stop
                return
            if other and 12<=t<(7218 if other in ("未报","再划出") else 30): assert not ready
    assert stop is None and ready


@pytest.mark.parametrize("points,rows,stop", [
    ({0:(100,100,-9), 6:(100,100,-8), 12:(99,99,-7), 18:(101,101,-7), 24:(101,101,-6), 30:(103,103,-5), 36:(80,80,-5)},
     [(5,5,-1,PNL), (11,17,2,PNL), (23,23,2,PNL), (29,35,-23,PNL)], 36),
    ({0:(100,100,-9), 12:(99,99,-8), 18:(97,97,-6), 24:(77,82,-5)},
     [(5,5,-1,COST), (11,17,-1,PNL), (17,17,-1,PNL), (17,23,-10,PNL), (23,23,-5,PNL)], 24),
    ({0:(100,100,-12), 6:(101,101,-12), 12:(101,101,-11), 18:(102,102,-11),
      24:(102,102,-10), 30:(89,89,-9), 42:(81,81,-9)},
     [(5,11,1), (11,17,1,PNL), (23,35,-13,PNL), (29,41,-8,PNL)], 42),
    ({0:(100,100,-12), 6:(101,101,-12), 12:(101,101,-11), 18:(100,100,-10),
      30:(100,100,-9), 36:(99,99,-9), 42:(90,90,-9), 66:(78,90,-9)},
     [(5,11,1), (33,35,-1), (11,29,-2,PNL), (17,17,1,PNL), (29,29,-9,PNL)], 66),
    ({0:(100,100,-12), 6:(100,100,-11), 12:(87,87,-10), 24:(79,79,-10)},
     [(5,17,-13,PNL),(11,23,-8,PNL)], 24),
    ({0:(100,100,-5), 6:(103,103,-4), 18:(103,103,-3), 30:(78,78,-3)},
     [(5,17,3,PNL), (17,23,-25,PNL)], 30),
    ({0:(100,100,-5), 6:(101,101,-4), 18:(102,102,-4), 24:(102,102,-3), 30:(77,77,-3)},
     [(5,17,1,PNL), (17,23,1), (23,29,-25,PNL)], 30),
    ({0:(100,100,-5), 6:(99,99,-5), 12:(99,99,-4), 18:(98,98,-4), 24:(98,98,-3), 30:(75,75,-3)},
     [(5,11,-1), (11,17,-2,PNL), (17,23,1), (23,35,-23,PNL)], 36),
    ({0:(100,100,-5), 6:(94,94,-4), 24:(94,94,-3), 30:(74,74,-3)},
     [(5,17,-5,PNL), (5,23,-1), (23,29,-20,PNL)], 30),
    ({0:(100,100,-5), 6:(99,99,-4), 12:(99,99,-3), 18:(98,98,-3), 24:(80,80,-3)},
     [(5,11,-1,PNL), (11,17,-1,PNL), (23,29,-18)], None),
    ({0:(100,100,-5), 6:(99,99,-3), 18:(80,80,-3)},
     [(5,17,-1,PNL), (5,17,-19,PNL)], 18),
    ({0:(100,100,-11), 6:(100,100,-10), 12:(99,99,-9), 18:(80,80,-9)},
     [(5,5,-1,PNL), (11,17,1,PNL), (17,23,-20)], None),
    ({0:(100,100,-8), 6:(100,100,-6), 12:(99,99,-6), 18:(100,100,-6), 24:(100,100,-5), 36:(75,75,-5)},
     [(5,5,-1,PNL), (5,17,1,PNL), (23,700,-25,PNL)], 36),
    ({0:(100,100,-6), 6:(95,115,-5), 12:(95,115,-4), 18:(100,115,-3), 24:(90,105,-3), 30:(75,90,-3)},
     [(5,11,15,PNL), (11,17,-10,PNL), (17,47,-15,PNL)], 30),
    ({0:(100,100,-10), 6:(100,100,-9), 12:(115,115,-8), 18:(115,115,-7), 24:(91,111,-7)},
     [(5,11,15,PNL), (11,17,1,PNL), (17,17,-5,PNL)], 24)])
def test_receipt_boundaries_across_closes(fixture, points, rows, stop):
    # 同一毫秒可能有两笔成交，先见一张回执，仍须核清另一张。另对照减仓后真的划出。
    at, nav = play(fixture, max(points)+48, lambda t: points[max(i for i in points if i <= t)], rows)
    assert at == stop
    if at is None: assert nav["sure"]


def test_deposit_later_than_credit(fixture):
    # 记账时间早，入金却在下一拍才进钱包。不能按入金后的份额比首读。
    at, nav = replay_credit(fixture, 84.9, [(11,17,20)], (104.9,125,-4))
    assert at is None and nav["sure"]


def test_close_in_balance_window_then_withdraw(fixture):
    # 成交落在首次余额采样中间，到下一拍才入账。此后另有划出。
    _, ex, _, now = fixture
    ex.fapiPublicGetTime.side_effect = lambda: {"serverTime": int(now[0]*1000) + 750*(ex.fapiPublicGetTime.call_count % 2 == 0)}
    def tick(t):
        if t < 1: return 100,100,-9
        if t < 10: return 100,88,-8
        return 80,68,-8
    at, nav = play(fixture, 42, tick, [(.4,6.4,-12,PNL), (9.9,15.9,-20)], beat=6.85)
    assert at is None and nav["sure"]


@pytest.mark.parametrize("kind,stop", [(PNL,24), ("TRANSFER",None)])
def test_two_beats_before_first_close_receipt(fixture,kind,stop):
    # 没有先前的分批交收。平仓亏损和打平后划出的读数一样，等首次可查的凭据，期间不增险。
    def tick(t):
        if t < 6: return 100,100,-8
        if t < 18: return 100,100,-5
        return 80,80,-5
    rows=[(5,23,-20,PNL)] if kind==PNL else [(5,23,.02,PNL),(5,23,-.02,COST),(17,23,-20)]
    at, nav=play(fixture,48,tick,rows)
    assert at==stop
    assert fixture[2].log.call_args_list[3]==call("hold")
    if at is None: assert nav["sure"] and nav["shares"]=="80"


@pytest.mark.parametrize("balances,events,due", [
    ([100,100,100,97,79],[(1,-3),(8,-21),(4,3)],24),
    ([100,100,106,106,91,109,88],[(1,6),(3,-15),(3,3),(6,15),(6,-21)],None)])
def test_consecutive_receipt_windows(fixture, balances, events, due):
    # 连续减仓的两次余额读数可能相同。还没有核清的另一笔交收不能被省掉。
    def tick(t):
        value=balances[min(t//6,len(balances)-1)]
        return value,value,-10+min(t//6,len(events))
    rows=[(6*i-1,6*seen-1,v,PNL) for i,(seen,v) in enumerate(events,1)]
    assert play(fixture,84,tick,rows)[0]==due


@pytest.mark.parametrize("low,stop", [(88,60), (90.40,60), (90.41,None)])
def test_late_pair_after_balanced_wallet(fixture, low, stop):
    # 两笔分批到账的盈亏先后抵消。凭据齐时复核已恢复的低点和等号。
    ticks = [(100,100,-10), (113,100,-9), (113,105,-8), (105,105,-7), (108,105,-6),
             (94,99,-5), (96.41,105,-5), (low,93,-5), (99,93,-5)]
    rows = [(5,11,-1,PNL), (11,17,6,PNL), (17,23,-6,PNL), (23,59,6,PNL), (29,29,-12,PNL)]
    at, nav = play(fixture, 84, lambda t: ticks[min(t//6,8)], rows)
    assert at == stop
    if at is None: assert nav["sure"] and len(nav["paid"]) == 5
