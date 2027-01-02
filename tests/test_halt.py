import errno, json, os, signal, subprocess, sys, time
from multiprocessing import get_context
from unittest.mock import DEFAULT, Mock, call, patch
import pytest
from ops.risk import halt
from ops.risk.halt import Guard, main


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    now, ex, ft = [100], Mock(), Mock()
    monkeypatch.setattr("time.time", lambda: now[0])
    monkeypatch.setattr("time.monotonic", lambda: now[0])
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
    ({"algoId": "9", "quantity": True}, ("9",), "hold"), ({"algoId": "9", "triggerPrice": True}, ("9",), "hold"),
    ({"reduceOnly": False}, ("9", "10"), "hold"), ({"quantity": "0.05"}, ("9", "10"), "hold"),  # 在库里，但不合格
])
def test_second_stop(fixture, second, active, want):
    # 同一仓多挂了一张合格的只减仓止损，不停掉所有币的开仓。
    root, ex, ft, now = fixture
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[dict(order_id=i, is_open=True) for i in active])]
    stop = dict(symbol="AAVEUSDT", algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity="0.1", triggerPrice="110")
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1", entryPrice="105", markPrice="105")]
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
    (lambda now: {"last_process_ts": now - 121}, "hold"), (lambda now: {"last_process_ts": now - 5}, "ready"),
    (lambda now: {"last_process_ts": None}, "hold"), (lambda now: {}["读不到"], "hold"), (lambda now: {"last_process_ts": now + 3600}, "hold"),
], ids=["stuck", "fresh", "never", "unreadable", "future"])
def test_stuck_loop_stops_the_permit(fixture, health, want, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    # 状态还是 running，循环却停了，不发许可。库外的仓照样满 30 秒平掉。
    root, ex, ft, now = fixture
    ft.health.side_effect = lambda: health(now[0])
    now[0] += 1000  # 假时钟从 100 秒起，太小，「从没跑过」会被当成刚跑过
    with Guard(root, ex, ft) as g:
        assert g.step() == want and bool((root / ".writer").read_bytes()) == (want == "ready")
        ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1", entryPrice="105", markPrice="105")]
        for _ in range(12):
            now[0] += 6
            assert g.step() == "hold"
        ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])


@pytest.mark.parametrize("live,dry,sent", [("1", False, 1), ("1", None, 1), ("1", True, 0), ("0", False, 0)])
@pytest.mark.parametrize("down", ["死了", "卡住"])
@pytest.mark.parametrize("stop", [None, "0.05", "0.1"])
def test_guard_cycle_offline(fixture, monkeypatch, live, dry, sent, down, stop):
    from pathlib import Path
    live_config = Path("ops/compose.yaml").read_text()
    assert 'LIVE_GUARD: "1"' in live_config and "DRY_RUN" not in live_config
    assert json.loads(Path("user_data/config-production.public.json").read_bytes())["dry_run"] is False
    # 交易所止损足额就不动。None 表示守护重启后一次都没读到过 dry_run。
    # 平仓没回音，隔 60 秒先看在途再补发。
    root, ex, ft, now = fixture
    now[0] += 1000
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", live)
    config = dict(state="running", margin_mode="isolated", dry_run=bool(dry))
    ft.show_config.return_value = config
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[dict(order_id="9", is_open=True)] * bool(stop))]
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1", entryPrice="105", markPrice="105")]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="AAVEUSDT", algoId=9, algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity=stop, triggerPrice="110")] * bool(stop)
    ex.fapiPrivatePostOrder.side_effect = TimeoutError
    sent *= stop != "0.1"
    def gone(yes):
        # 死了是每个接口都不应答，卡住是接口照答、心跳停在很久以前。
        ft.health.side_effect = lambda: dict(last_process_ts=0 if yes else now[0])
        for api in (ft.health, ft.status, ft.show_config, ft.stopbuy) if yes and down == "死了" else (): api.side_effect = TimeoutError
        for api in (ft.status, ft.show_config, ft.stopbuy) if not yes else (): api.side_effect = None
    with Guard(root, ex, ft) as g:
        if dry is not None:
            with patch.object(ex, "fapiPrivateV3GetPositionRisk", return_value=[]): g.step()
        for seconds in (24, 30):
            gone(True)
            for _ in range(0, seconds, 6):
                now[0] += 6
                assert g.step() == "hold"
            ex.fapiPrivatePostOrder.assert_not_called()
            if seconds == 24:
                gone(False)
                now[0] += 6
                with patch.object(ex, "fapiPrivateV3GetPositionRisk", return_value=[]): g.step()
                if dry is None: g.real = None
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


@pytest.mark.parametrize("initial", ["0.1", "0.15", "-0.15"])
def test_partial_exit_at_takeover(fixture, monkeypatch, initial):
    root, ex, ft, now = fixture
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "1")
    ft.status.side_effect = TimeoutError
    zec = dict(symbol="ZECUSDT", positionAmt=initial)
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="ETHUSDT", positionAmt="0.089"), zec]
    pending = [dict(symbol="ZECUSDT", side="SELL", type="MARKET", reduceOnly=True,
        status="PARTIALLY_FILLED", origQty="0.1", executedQty="0.05", orderId=2)]
    if initial == "0.1": ex.fapiPrivateGetOpenOrders.return_value = pending
    with Guard(root, ex, ft) as g:
        g.lock()
        assert g.step() == "halt"
        start = now[0]
        if initial != "0.1":
            # 第 24 秒只剩 0.1，其中 0.05 在途。同向减仓沿用原时点，反向开出的仓重新计时。
            now[0] += 24
            zec["positionAmt"] = "0.1"
            ex.fapiPrivateGetOpenOrders.return_value = pending
            assert g.step() == "halt"
            assert ex.fapiPrivatePostOrder.call_args_list == [call(g.close_only("ETHUSDT","0.089")),
                call(g.close_only("ZECUSDT",initial)), call(g.close_only("ZECUSDT","0.05"))]
        now[0] = start + 30
        assert g.step() == "halt"
        middle = [call(g.close_only("ZECUSDT",initial))] if initial != "0.1" else []
        assert ex.fapiPrivatePostOrder.call_args_list == [call(g.close_only("ETHUSDT","0.089")), *middle, call(g.close_only("ZECUSDT","0.05"))]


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
        if income: ex.fapiPrivateGetIncome.side_effect = income
        assert g.step() == want and waits == [10000, 1000] and ex.timeout == 10000
        assert ft.forceexit.called == (root / "halt").exists() == (want == "halt") and not (root / ".writer").read_bytes()
        if name == "坏一拍":
            nav = json.loads(g.journal.read_bytes())["state"]["nav"]
            assert (nav["value"], nav["peak"], nav["held"], nav["at"]) == ("1", "1", {"AAVEUSDT": "-0.1"}, now[0])


@pytest.mark.parametrize("gain,early", [(30, False), (-25, False), (30, True)], ids=["30", "-25", "before-peak"])
def test_income_after_gap(fixture, gain, early):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    account["positions"] = [dict(symbol="AAVEUSDT", positionAmt="-1", isolated=True)]
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        now[0] += 6
        if early: ex.fapiPrivateGetIncome.side_effect = TimeoutError
        account["totalMarginBalance"] = str(100 + max(0, gain))
        assert g.update(False) != early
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
        assert (g.halted, nav["sure"], nav["value"], nav["shares"]) == (gain < 0, True, {30:"13/10", -25:"3/4"}[gain], "100")


@pytest.mark.parametrize("missing", [False, True])
def test_real_touch_and_bounce(fixture, missing):
    root, ex, ft, now = fixture
    good = ex.fapiPrivateV2GetAccount.return_value
    good["positions"] = [dict(symbol="AAVEUSDT", positionAmt="-1", isolated=True)]
    with Guard(root, ex, ft) as g:
        assert g.update(False)
        now[0] += 6
        if missing: ex.fapiPrivateGetIncome.side_effect = [TimeoutError, []]
        ex.fapiPrivateV2GetAccount.side_effect = [dict(good, totalMarginBalance=v) for v in ("79.9", "80.5")]
        g.step()
        assert g.halted and (root / "halt").exists() and not (root / ".writer").read_bytes()


@pytest.mark.parametrize("stop", [True, False], ids=["stop-filled", "late-pnl"])
def test_full_read_at_line_stays_locked(fixture, stop):
    # 首读的仓和上一拍一样全。复读时止损已成交，或上一拍减仓的亏损才入账，都不能抹掉真触线。
    root, ex, ft, now = fixture
    position = dict(symbol="AAVEUSDT", positionAmt="-1", isolated=True)
    account = ex.fapiPrivateV2GetAccount
    account.return_value.update(totalWalletBalance="1000", totalMarginBalance="1000", positions=[position])
    with Guard(root / "guard", ex, ft) as g:
        assert g.update(True)
        if not stop:
            now[0] += 6
            account.return_value.update(totalWalletBalance="999", totalMarginBalance="999", positions=[dict(position, positionAmt="-0.5")])
            assert not g.update(False)
            loss = dict(asset="USDT", incomeType="REALIZED_PNL", tranId=1, time=now[0]*1000, income="-1")
            ex.fapiPrivateGetIncome.side_effect = [[], [], [], [loss]]
        now[0] += 6
        again = dict(account.return_value, totalMarginBalance="800.2")
        if stop: again.update(totalMarginBalance="800.6", totalWalletBalance="800.6", positions=[])
        account.side_effect = [dict(account.return_value, totalMarginBalance="799.5"), again]
        g.step()
        assert g.halted and (g.root / "halt").exists() and not (g.root / ".writer").read_bytes()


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
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1", entryPrice="105", markPrice="105")]
    from contextlib import ExitStack
    with patch("os.fsync", side_effect=OSError(errno.ENOSPC, "满了")), ExitStack() as stack:
        g = stack.enter_context(Guard(root, ex, ft))
        assert g.step() == "halt" and (root / "halt").exists()
        if restart:
            ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])
            ex.fapiPrivateGetOpenOrders.return_value = [dict(CLOSE["空"], orderId=8, reduceOnly=True,
                status="NEW", origQty="0.1", executedQty="0")]
            stack.close()
            g = stack.enter_context(Guard(root, ex, ft))
            assert g.step() == "halt"
        now[0] += 30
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
    pos = dict(symbol="ETHUSDT", positionAmt=".3", entryPrice="1650", markPrice="1650")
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
@pytest.mark.parametrize("flying,priced", [(False, True), (True, True), (False, False), (True, False)])
def test_locked_unrelated_order(fixture, bad, monkeypatch, flying, priced):
    monkeypatch.setenv("LIVE_GUARD", "1")
    root, ex, ft, now = fixture
    prices = dict(entryPrice="1650", markPrice="1650") if priced else {}
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="ETHUSDT", positionAmt=q, **prices) for q in (".4", ".3")] + [dict(symbol="DOGEUSDT", positionAmt="6")]
    ft.status.return_value = [dict(pair="ETH/USDT:USDT", is_short=False, amount=.4, trade_id=9, orders=[dict(order_id="1", is_open=True)])]
    ex.fapiPrivateGetOpenOrders.return_value = [dict(symbol="ETHUSDT", orderId=8, type="MARKET", side="SELL",
        status="NEW", reduceOnly=True, origQty="0.4", executedQty="0")] if flying else []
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
    if priced and bad in ("infinite", "no-trigger"):
        # 1 号回执自相矛盾，另用交易库认得的 5 号证明这笔仓仍有止损。
        stops.append(dict(stops[0], algoId=5))
        ft.status.return_value[0]["orders"].append(dict(order_id="5", is_open=True))
    if bad == "covered":
        ex.fapiPrivateV3GetPositionRisk.return_value.append(dict(symbol="AAVEUSDT", positionAmt=".3", entryPrice="1650", markPrice="1650"))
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
        start = now[0]
        for elapsed in (0, 24, 30, 60):
            now[0] = start + elapsed
            assert g.step() == ("hold" if account and bad != "trigger" else "halt")
            if bad == "trigger": ex.fapiPrivateV2GetAccount.side_effect = TimeoutError
            if g.halted:
                expected = [call(g.close_only("DOGEUSDT", "6"))]
                if not flying: expected.append(call(g.close_only("ETHUSDT","0.3")))
                if bad == "covered": expected.append(call(g.close_only("AAVEUSDT","0.3")))
                assert ex.fapiPrivatePostOrder.call_args_list == expected * (1 + (elapsed == 60))
            elif elapsed < 30: ex.fapiPrivatePostOrder.assert_not_called()
            elif priced or flying: ex.fapiPrivatePostOrder.assert_called_once_with(g.close_only("DOGEUSDT", "6"))
            else: assert ex.fapiPrivatePostOrder.call_args_list == [call(g.close_only("DOGEUSDT", "6")), call(g.close_only("ETHUSDT", "0.3"))]
        if account: ex.fapiPrivateDeleteAlgoOrder.assert_not_called()
        else: ex.fapiPrivateDeleteAlgoOrder.assert_called_once_with(dict(symbol="AAVEUSDT", algoId=3))


@pytest.mark.parametrize("zero", [0, 1, None, "flip"])
def test_locked_stop_flags(fixture, zero, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    root, ex, ft, now = fixture
    order = dict(symbol="AAVEUSDT", algoId=3, reduceOnly=False, closePosition=False)
    stops = ex.fapiPrivateGetOpenAlgoOrders.return_value = [order, dict(order)]
    if zero in (None, "flip"): stops[1]["algoId"] = "3"
    else:
        stops[zero]["reduceOnly"] = 0
        ex.fapiPrivateV2GetAccount.return_value["positions"] = [dict(symbol="AAVEUSDT", positionAmt=".3", entryPrice="1650", markPrice="1650")]
    with Guard(root, ex, ft) as g:
        g.lock()
        for oid in (3, "3", 3):
            if zero == "flip": stops[:] = [dict(order, algoId=oid)]
            assert g.step() == "halt"
            now[0] += 30
    assert ex.fapiPrivateDeleteAlgoOrder.call_count == (zero in (None, "flip"))


@pytest.mark.parametrize("bad", ["slow", "id", "quantity"])
def test_locked_stop_check(fixture, bad, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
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
    assert at[0] == 0 and len(at) >= 2 and all(60 <= b-a < 66 for a,b in zip(at, at[1:]))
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
    (30, False, "空", "hold记 平空 hold记 ready ready"),
    # 空仓的在途市价减仓缺数量。它自己不重发，另一合约多仓仍能平，全停也一样。
    (30, False, "空多?", "hold记 平多 hold记 hold hold"),
    (30, False, "跌空多?", "halt记锁 平多 halt记 halt halt"),
    (30, False, "空库97", "hold记 hold 撤7 hold记 ready"),
    (30, False, "库9", "hold hold 对账 hold记 ready"),
    # 演练只写事件，说不清是不是演练也一样。只有两拍对不上，不动手，好过一拍就重新数。全停后照样收。
    (30, True, "多7库", "hold记 hold hold记 hold"),
    (30, None, "空", "hold记 hold hold记 hold"),
    (30, False, "空|空|空库9|空|空|空库9", "hold记 平空 hold记 hold ready ready hold"),
    (30, False, "跌空", "halt记锁 平空 halt记 flat flat"),
    (30, False, "跌空库97", "halt记锁 halt 撤7 halt记 flat"),
    (30, False, "跌库9", "halt记锁 halt 对账 halt记 flat"),
    # 库外的止损可能是唯一的保护：先平仓，仓没了才撤；仓在库里的，等库里那张挂上才撤。
    (30, False, "空7", "hold记 hold 平空 hold记 撤7 hold记 ready"),
    (30, False, "空库7|空库7|空库7|空库7|空库97", "hold记 hold hold hold 撤7 hold记 ready"),
    # 交易库回执中断或交易所拒绝不影响其他操作。
    (30, False, "空|空|空x|空", "hold记 平空 hold记 hold ready ready ready ready"),
    (30, False, "跌空|空|空x|空", "halt记锁 平空 halt记 halt flat flat flat flat"),
    (30, False, "多8|多8|多8!|多8", "hold记 平多 hold记 撤8 hold记 ready ready ready"),
    # 第 48 秒才入库，先前已平，等回执对账。
    pytest.param(6, False, "空|" * 8 + "空库裸", "hold记" + " hold" * 4 + " 平空 hold记 ready ready hold" + " hold" * 9 + " 对账 hold记" + " ready" * 31, id="late-booked"),
    # 停发满 10 分钟提醒一次，恢复过就重新算。超表示止损接口超时，末拍恢复。
    pytest.param(6, False, "超|" * 150, "hold " * 100 + "hold提醒 " + "hold " * 49 + "ready", id="stop-timeout"),
    (300, False, "空库7|空库9|空库7", "hold记 ready hold记 hold hold提醒 hold"),
])
def test_leftovers_of_unanswered_orders(fixture, beat, dry, script, want, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    (root, ex, ft, now), did, gone, start = fixture, [], set(), fixture[3][0]
    has = lambda mark: mark in script.split("|")[min((now[0] - start) // beat, script.count("|"))] and mark not in gone
    def stops():
        if has("超"): raise TimeoutError
        return [dict(symbol=s, algoId=int(m), algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET",
                     workingType="MARK_PRICE", quantity="0.1", triggerPrice="110") for m, s in STOPS.items() if has(m)]
    positions = lambda: [dict(symbol=q["symbol"], positionAmt="-" * (q["side"] == "BUY") + q["quantity"], entryPrice="105", markPrice="105") for m, q in CLOSE.items() if has(m)]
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
    want = {"跌空多?": "平多 halt记记锁 halt halt halt", "跌空": "平空 halt记记锁 flat flat flat",
            "跌空|空|空x|空": "平空 halt记记锁 flat halt flat flat flat flat"}.get(script, want)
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
def test_market_exit_in_flight(fixture, halt, change, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    # 市价平仓没回音，重启也以交易所为准。保护不了整仓的别单不能挡退出。
    root, ex, ft, now = fixture
    ft.show_config.return_value = dict(state="paused" if halt else "running", dry_run=False, margin_mode="isolated")
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1", entryPrice="105", markPrice="105")]
    if halt:
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "79"
    ex.fapiPrivatePostOrder.side_effect = TimeoutError
    waiting = "halt" if halt else "hold"
    with Guard(root, ex, ft) as g:
        for _ in range(2 if halt else 3):
            now[0] += 30
            assert g.step() == waiting
        ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["空"])
    ex.fapiPrivateGetOpenOrders.return_value = [dict(dict(symbol="AAVEUSDT", orderId=81, side="BUY", reduceOnly=True,
        type="MARKET", status="NEW", origQty="0.1", executedQty="0"), **change)]
    with Guard(root, ex, ft) as g:
        for _ in range(2 if halt else 3):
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
    ex.fapiPrivateV3GetPositionRisk.side_effect = lambda: [dict(symbol="AAVEUSDT", positionAmt=str(at(2)), entryPrice="105", markPrice="105")]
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
    # 入场成交只扣手续费，同拍钱包减少的其余金额是转出。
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
def test_stray_position_is_closed_after_timeout(fixture, amount, side, quantity, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    # 只按交易所实仓，满 30 秒且没有保护时只减仓平一次。
    root, ex, ft, now = fixture
    row = dict(symbol="AAVEUSDT", positionAmt=amount)
    ex.fapiPrivateV3GetPositionRisk.return_value = [row]
    with Guard(root, ex, ft) as g:
        for _ in range(30 // 6):
            assert g.step() == "hold"
            now[0] += 6
        ex.fapiPrivatePostOrder.assert_not_called()
        ft.status.return_value = None
        g.step()
        assert ex.fapiPrivatePostOrder.call_count == 1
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
    # 从未读到配置时，只有正式守护可以接管。
    root, ex, ft, now = fixture
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", live)
    ft.show_config.side_effect = [TimeoutError if config is None else dict(config, state="running", margin_mode="isolated")]
    with Guard(root, ex, ft) as g:
        assert g.step() == ("hold" if config is None else "ready")
        ft.stopbuy.side_effect = ft.status.side_effect = ft.show_config.side_effect = TimeoutError
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "79"
        ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1", entryPrice="105", markPrice="105")]
        now[0] += 6
        for gap in (0, 29):
            now[0] += gap
            assert g.step() == "halt"
        assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["空"])] * sent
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
        dict(symbol="DOGEUSDT", positionAmt="100"), dict(symbol="AAVEUSDT", positionAmt="-0.1", entryPrice="105", markPrice="105")]
    ft.status.side_effect = ft.stopbuy.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        ex.fapiPrivatePostOrder.side_effect = TimeoutError
        assert g.step() == "halt"
        now[0] += 29
        with patch.object(ft, "status", return_value=[]):
            assert g.step() == "halt"
        assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["多"]),call(CLOSE["空"])] * (live == "1")
        now[0] += 1
        ex.fapiPrivatePostOrder.side_effect = TimeoutError
        assert g.step() == "halt"
        if live == "0": return ex.fapiPrivatePostOrder.assert_not_called()
        assert ex.fapiPrivatePostOrder.call_args_list == [call(CLOSE["多"]), call(CLOSE["空"])]
        ex.fapiPrivatePostOrder.reset_mock()
        ex.fapiPrivateGetOpenOrders.return_value = [dict(CLOSE["空"], reduceOnly=True, status="NEW", origQty="0.1", executedQty="0")]
        now[0] += 29
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_not_called()
        now[0] += 1
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_called_once_with(CLOSE["多"])

@pytest.mark.parametrize("halt,change", [(False, True), (True, True), (True, False)])
def test_stray_waits_for_same_amount_and_readable_books(fixture, halt, change, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    # 数量增加了重新数，交易库暂时失联不重置计时。没平掉隔 60 秒再发，全停也一样。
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
    if halt:
        assert at == ([(0,"0.1","true"), (54,"0.2","true"), (114,"0.2","true"), (174,"0.2","true")] if change else [(0,"0.1","true"), (60,"0.1","true")])
    else: assert at == ([(30, "0.1", "true"), (84, "0.2", "true"), (144, "0.2", "true")] if change else [(30, "0.1", "true")])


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


def reconcile_positions(fixture, beats, beat=6):
    """依次送入实仓、账面仓、止损单及库内止损编号，返回每拍状态和守护动作。"""
    root, ex, ft, now = fixture
    did, start = [], now[0]
    ex.fapiPrivatePostOrder.side_effect = lambda q: did.append(f"{q['side']} {q['quantity']}" if (q["type"], q["reduceOnly"]) == ("MARKET", "true") else "不是只减仓")
    ex.fapiPrivateDeleteAlgoOrder.side_effect = lambda q: did.append(f"撤 {q['algoId']}")
    ft._post.side_effect = lambda path: did.append(path)
    with Guard(root, ex, ft) as g:
        for i, (held, booked, hung, known) in enumerate(beats):
            now[0] = start + i * beat
            short = held.startswith("-")
            price = "1550" if short else "1650"
            ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="ETHUSDT", positionAmt=held, entryPrice=price, markPrice=price)] if held else []
            ex.fapiPrivateV2GetAccount.return_value["positions"] = [dict(symbol="ETHUSDT", positionAmt=held, isolated=True)] if held else []
            ft.status.return_value = [dict(pair="ETH/USDT:USDT", is_short=short, amount=booked, trade_id=5, orders=[dict(order_id=k, is_open=True) for k in known])] if booked else []
            ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="ETHUSDT", algoId=int(k), algoStatus="NEW", side="BUY" if short else "SELL", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity=q, triggerPrice="1600") for k, q in hung.items()]
            did.append(g.step())
    ft.forceexit.assert_not_called()
    ft.stopbuy.assert_not_called()
    return did


MATCHED_089, MATCHED_332 = ("0.089", .089, {"1": "0.089"}, "1"), ("0.332", .332, {"2": "0.332"}, "2")

def test_missing_stop_blocks_permit_until_flat(fixture):
    # 持仓一致，Freqtrade 正常应答，止损缺失。守护停发许可，满 10 分钟提醒，平仓后恢复。
    beats = [MATCHED_089, *[("0.332", .332, {}, "")] * 21, ("", 0, {}, "")]
    assert reconcile_positions(fixture, beats, 30) == ["ready", *["hold"] * 21, "ready"]
    assert [json.loads(p.read_bytes())["kind"] for p in (fixture[0] / "events").iterdir()] == ["stuck"]


@pytest.mark.parametrize("beat,beats,want", [
    # 成交先于入账，随后止损换单，最后新单入库。同仓连续缺保护 30 秒就按实仓平。
    (6, [MATCHED_089, *[("0.332", .089, {"1": "0.089"}, "1")] * 3, *[("0.332", .332, {}, "")] * 3, *[("0.332", .332, {"2": "0.332"}, "")] * 3, MATCHED_332], "ready " + "hold " * 5 + "SELL 0.332 " + "hold " * 4 + "ready"),
    # 实仓小于账面仓，停发至核平。较大的只减仓止损仍能覆盖全仓，换单空档再停发。
    (6, [("0.178", .178, {"1": "0.178"}, "1"), *[("0.089", .178, {"1": "0.178"}, "1")] * 3, ("0.089", .089, {"1": "0.178"}, "1"), *[("0.089", .089, {}, "")] * 3, ("0.089", .089, {"2": "0.089"}, "2")], "ready hold hold hold ready hold hold hold ready"),
    # 持仓和止损一直与库里一致，照常发许可。
    (6, [MATCHED_089] * 4, "ready ready ready ready"),
    # 空头实仓多于账面仓，持仓和止损都核平才恢复。止损编号不一致又停发。
    (6, [("-0.1", .1, {"9": "0.1"}, "9"), *[("-0.2", .1, {"9": "0.1"}, "9")] * 2, ("-0.2", .2, {"9": "0.2"}, "9"), ("-0.2", .2, {"10": "0.2"}, "9")], "ready hold hold ready hold"),
    # 成交回执迟到，实仓多出的部分没有止损。满 30 秒只平多出的部分，库里的仓和止损不动。
    (30, [MATCHED_089, *[("0.332", .089, {"1": "0.089"}, "1")] * 3, MATCHED_089], "ready hold SELL 0.243 hold hold ready"),
    # 没平成，隔 60 秒再平。
    (30, [MATCHED_089, *[("0.332", .089, {"1": "0.089"}, "1")] * 5, MATCHED_089], "ready hold SELL 0.243 hold hold SELL 0.243 hold hold ready"),
    # 等到库里记全时，已按多出的部分发过一次。
    (30, [MATCHED_089, *[("0.332", .089, {"1": "0.089"}, "1")] * 2, MATCHED_332], "ready hold SELL 0.243 hold ready"),
    # 实仓持续少于账面仓，止损还有效。让 Freqtrade 对账，不下单。
    (30, [("0.178", .178, {"1": "0.178"}, "1"), *[("0.089", .178, {"1": "0.178"}, "1")] * 3, ("0.089", .089, {"1": "0.178"}, "1")], "ready hold hold trades/5/reload hold ready"),
], ids=["fill-before-book", "smaller-position", "unchanged", "short-stop", "excess", "excess-retry", "late-booking", "reload-book"])
def test_position_and_stop_receipts(fixture, beat, beats, want, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    assert " ".join(reconcile_positions(fixture, beats, beat)) == want
    if beat == 6:
        assert sum("守护收尾" in json.loads(p.read_bytes())["reason"] for p in (fixture[0] / "events").iterdir()) == want.count("SELL")


@pytest.mark.parametrize("side,other", [("SELL", "BUY"), ("BUY", "SELL")], ids=["long", "short"])
@pytest.mark.parametrize("flying,sent", [
    ([], "0.243"), ([("0.243", "0")], None), ([("0.3", "0")], None),
    ([("0.243", "0.193")], "0.193"), ([("0.1", "0")], "0.143"), ([("0.1", "0"), ("0.143", "0")], None), ([("0.1", "0.05"), ("0.05", "0")], "0.143"),
    ([("0.243", None)], None),  # 余量读不清，等
    ([("0.243", "0", dict(type="LIMIT"))], "0.243"), ([("0.243", "0", dict(symbol="AAVEUSDT"))], "0.243"),
    ([("0.243", "0", dict(side="other"))], "0.243"), ([("0.243", "0", dict(reduceOnly=False))], "0.243"),
])
def test_extra_already_being_closed(fixture, side, other, flying, sent, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    # 平多余那一截的市价单还在撮合，只补发差的。在路上的加补发的不许超过多出来的，不然平到库里管着的那份。
    root, ex, ft, now = fixture
    sign, start = "-" * (side == "BUY"), now[0]
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="ETHUSDT", positionAmt=sign + "0.332", entryPrice="1550" if sign else "1650", markPrice="1550" if sign else "1650")]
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
            if header: out.headers["Retry-After"] = formatdate(now[0]+delay, usegmt=True) if header == "date" else header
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


@pytest.fixture
def key_audit(fixture, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    ex = fixture[1]
    ex.timeout = 10000
    check = ex.sapiGetAccountApiRestrictions
    check.return_value = dict(enableWithdrawals=False, ipRestrict=True)
    return (*fixture, check)


def key_events(root):
    return [json.loads(p.read_bytes())["reason"] for p in (root / "events").iterdir()]


@pytest.mark.parametrize("fields", [("enableWithdrawals",), ("ipRestrict",), ("enableWithdrawals", "ipRestrict")])
def test_key_restrictions(key_audit, fields):
    root, ex, ft, now, check = key_audit
    for k in fields: check.return_value[k] = not check.return_value[k]
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        now[0] += 6
        assert g.step() == "hold" and check.call_count == 1
        assert key_events(root) == ["、".join(fields)]
    now[0] += 6
    check.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold"  # 重启又查不到，已知异常不能放行。
        now[0] += 6
        ft.status.return_value = [{"trade_id": 1}]
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        assert g.step() == "halt" and not (root / ".writer").read_bytes()
        ft.forceexit.assert_called_once_with("1", ordertype="market")
        assert check.call_count == 2  # 到线先撤平，不查权限。


def test_key_restrictions_timeout(key_audit):
    root, ex, ft, now, check = key_audit
    waits = []
    def timeout():
        waits.append(ex.timeout)
        raise TimeoutError
    check.side_effect = timeout
    with Guard(root, ex, ft) as g:
        for h in range(26):
            now[0] = 106 + h * 3600
            assert g.step() == "ready" and ex.timeout == 10000
            now[0] += 30
            assert g.step() == "ready" and check.call_count == h + 1
            assert key_events(root) == ["连续 24 小时未读到权限"] * int(h >= 24)
        assert waits == [1000] * 26
        check.side_effect = None
        now[0] += 3600
        assert g.step() == "ready" and check.call_count == 27
        now[0] += 3600
        assert g.step() == "ready" and check.call_count == 27
        now[0] += 86400
        assert g.step() == "ready" and check.call_count == 28
    # 正常答复后从头计时。每个小时都重启也只提醒一次。
    check.side_effect = TimeoutError
    for hour in range(26):
        now[0] += 3600
        with Guard(root, ex, ft) as g:
            assert g.step() == "ready"
        assert len(key_events(root)) == 1 + (hour >= 24)
    assert check.call_count == 54


def test_key_timeout_does_not_repeat_early(key_audit):
    root, ex, ft, now, check = key_audit
    check.side_effect = TimeoutError
    for seconds in (0, 6, 3599, 3600):
        now[0] = 106 + seconds
        with Guard(root, ex, ft) as g:
            assert g.step() == "ready"
        assert check.call_count == 1 + (seconds >= 3600)


def test_key_checked_while_margin_stopped(key_audit):
    root, ex, ft, now, check = key_audit
    ft.show_config.return_value["margin_mode"] = "cross"
    check.return_value["ipRestrict"] = False
    with Guard(root, ex, ft) as g:
        assert g.step() == "margin" and key_events(root) == ["ipRestrict"]
        now[0] += 6
        ft.show_config.return_value["margin_mode"] = "isolated"
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        now[0] += 6
        del ft.show_config.return_value["dry_run"]
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        check.assert_called_once_with()


def test_key_restriction_restarts_after_save_error(key_audit):
    root, ex, ft, now, check = key_audit
    check.return_value["ipRestrict"] = False
    def fail(path, data, put=halt.put):
        if path.name == ".restricted": raise OSError
        put(path, data)
    with Guard(root, ex, ft) as g, patch.object(halt, "put", fail):
        assert g.step() == "hold"
        now[0] += 6
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
    now[0] += 6
    check.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        now[0] += 3600
        check.side_effect = None
        check.return_value["ipRestrict"] = True
        assert g.step() == "ready"


@pytest.mark.parametrize("restart", [False, True])
def test_key_first_tick_after_midnight(key_audit, restart):
    root, ex, ft, now, check = key_audit
    check.side_effect = [TimeoutError, dict(enableWithdrawals=False, ipRestrict=False)]
    now[0] = 53994  # 日本时间 23:59:54
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        now[0] += 6
        if not restart:
            assert g.step() == "hold" and check.call_count == 2
            return
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and check.call_count == 2


@pytest.mark.parametrize("code, delay, case", [(429, 60, "halt"), (429, 60, "stray"), (418, 3600, "halt"), (418, 7200, "restart")])
def test_key_limit_keeps_futures_live(tmp_path, monkeypatch, code, delay, case):
    # 真 ccxt，只换传输。日本日界和守护重启都不能提前重查，合约端按正常节奏读回和退出。
    import ccxt
    from requests import Response
    start = 1728000000 + (53994 if case == "restart" else 0)
    now, checks, exits, ft = [start - 6], [], [], Mock()
    monkeypatch.setattr(time, "time", lambda: now[0])
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(time, "sleep", lambda _: None)
    monkeypatch.setenv("LIVE_GUARD", "1")
    ft.status.return_value = []
    ft.show_config.return_value = dict(state="running", dry_run=False, margin_mode="isolated")
    ft.health.side_effect = lambda: dict(last_process_ts=now[0])

    def reply(method, url, **kwargs):
        out = Response()
        out.status_code = 200
        positions = [dict(symbol="TESTUSDT", positionAmt="1", isolated=True)] if case == "stray" and now[0] > start else []
        if "/sapi/" in url:
            checks.append(now[0])
            out.status_code = code
            if case != "restart": out.headers["Retry-After"] = str(delay)
            value = dict(code=-1003, msg="busy" if case != "restart" else f"banned until {(start+delay)*1000}")
        elif "/time" in url: value = dict(serverTime=now[0]*1000)
        elif "/account" in url:
            equity = "79" if case == "halt" and now[0] > start else "100"
            value = dict(multiAssetsMargin=False, totalMarginBalance=equity, totalWalletBalance="100", positions=positions)
        elif "/positionRisk" in url: value = positions
        elif method == "POST":
            exits.append(now[0])
            value = {}
        else: value = []
        out._content = json.dumps(value).encode()
        return out

    ex = ccxt.binanceusdm(dict(apiKey="k", secret="s", rateLimit=10))
    ex.session.request = reply
    with Guard(tmp_path, ex, ft) as g:
        assert g.step(init=True) == "initialized"
        now[0] = start
        g.step()
    with Guard(tmp_path, ex, ft) as g:
        if case == "restart":
            for seconds in (6, 3600, delay-1, delay):
                now[0] = start + seconds
                g.step()
            assert checks == [start, start + delay]
        else:
            for seconds in range(6, 67, 6):
                now[0] = start + seconds
                g.step()
                if g.halted or exits: break
            if case == "halt": assert g.halted and now[0] == start + 6 and ft.stopbuy.called
            else: assert exits == [start + 6 + 30]
        assert not (tmp_path/".read-after").exists()


@pytest.mark.parametrize("why,restart", [(w, r) for w in ("标记在", "硬链接", "账没了", "指纹对不上", "磁盘读不出") for r in (False, True)]
                         + [("附档写不进", False)])
def test_line_is_watched_while_the_book_is_broken(fixture, monkeypatch, why, restart):
    # 断档只停许可，20% 线照比，断档期间的新高也算。没到线不动仓，到线当拍全停。主账一个字不改。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    ft.status.return_value = [{"trade_id": 1}]
    g = Guard(root, ex, ft).__enter__()
    assert g.step() == "hold"
    journal, tip = root / "journal.ndjson", root / ".tip"
    if why in ("标记在", "附档写不进"): (root / "continuity").touch()
    if why == "硬链接": os.link(tip, root / "continuity")
    if why == "指纹对不上": tip.write_text("0" * 64)
    if why == "账没了": journal.unlink()
    read, write = halt.snapshot, halt.put
    def snapshot(path):
        if path == journal and why == "磁盘读不出": raise PermissionError
        return read(path)
    def put(path, data):
        if path.name == ".line" and why == "附档写不进": raise OSError(errno.ENOSPC, "满")
        return write(path, data)
    monkeypatch.setattr(halt, "snapshot", snapshot)
    monkeypatch.setattr(halt, "put", put)
    saved = journal.read_bytes() if journal.exists() else None
    for equity, want in (("100", "hold"), ("125", "hold"), ("101", "hold"), ("100", "halt")):
        if restart and equity == "101":
            g.__exit__()
            g = Guard(root, ex, ft).__enter__()
        now[0] += 6
        account["totalMarginBalance"] = equity
        assert g.step() == want and not (root / ".writer").read_bytes()
        assert ft.forceexit.called == (root / "halt").exists() == (want == "halt")
    g.__exit__()
    assert (root / "continuity").exists() == (why != "磁盘读不出")
    assert (journal.read_bytes() if journal.exists() else None) == saved


def test_transfer_during_a_gap_is_not_a_loss(fixture):
    # 断档时空仓转出一半，单位净值不变，不许误停；之后真亏两成照停。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        (root / "continuity").touch()
        now[0] += 6
        assert g.step() == "hold"
        ex.fapiPrivateGetIncome.return_value = [dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=now[0] * 1000 + 1000, income="-50")]
        account.update(totalMarginBalance="50", totalWalletBalance="50")
        for equity, want in (("50", False), ("50", False), ("41", False), ("40", True)):
            now[0] += 6
            account["totalMarginBalance"] = equity
            g.step()
            assert (root / "halt").exists() == want


@pytest.mark.parametrize("restart", [False, True, "附档暂时读不出"])
def test_peak_after_temporary_read_error(fixture, restart):
    root, ex, ft, now = fixture
    account, line = ex.fapiPrivateV2GetAccount.return_value, root / ".line"
    g = Guard(root, ex, ft).__enter__()
    assert g.step() == "ready"
    now[0] += 6
    account["totalMarginBalance"] = "125"
    with patch.object(halt, "snapshot", side_effect=PermissionError):
        assert g.step() == "hold" and not (root / "continuity").exists()
    assert halt.snapshot(line)[1]["nav"]["peak"] == "5/4"
    if restart:
        g.__exit__()
        g = Guard(root, ex, ft).__enter__()
    now[0] += 6
    account["totalMarginBalance"] = "101"
    if restart == "附档暂时读不出":
        def read(path, snapshot=halt.snapshot):
            if path == line: raise PermissionError
            return snapshot(path)
        with patch.object(halt, "snapshot", read):
            assert g.step() == "hold"
        now[0] += 6
    assert g.step() == "ready" and not line.exists()
    g.__exit__()
    now[0] += 6
    account["totalMarginBalance"] = "100"
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt" and (root / "halt").exists()


@pytest.mark.parametrize("restart,full", [(False, False), (True, False), (False, True)])
def test_peak_after_failed_journal_write(fixture, restart, full):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    g = Guard(root, ex, ft).__enter__()
    assert g.step() == "ready"
    def refuse(path, data, put=halt.put):
        if full or path == g.journal and now[0] == 112: raise OSError(errno.ENOSPC, "满")
        put(path, data)
    with patch.object(halt, "put", refuse):
        now[0] += 6
        account["totalMarginBalance"] = "125"
        assert g.step() == "hold"
        if restart:
            g.__exit__()
            g = Guard(root, ex, ft).__enter__()
        now[0] += 6
        account["totalMarginBalance"] = "100"
        ft.status.return_value = [{"trade_id": 1}]
        assert g.step() == "halt" and (root / "halt").exists()
        ft.forceexit.assert_called_once_with("1", ordertype="market")
    g.__exit__()


@pytest.mark.parametrize("case,want", [
    ("一直没有", ["0.1", "0.1"]), ("不足额", ["0.1", "0.1"]), ("旁边有库外单", ["0.1", "0.1"]),
    ("到期前一拍补上", []), ("中间补上一拍", []), ("平仓单在路上", []), ("演练", []), ("不是正式守护", []),
])
def test_guard_cycle_online(fixture, monkeypatch, case, want):
    # 主程序在应答。守护按期限只减仓平掉，隔 60 秒再发。
    root, ex, ft, now = fixture
    now[0] += 1000
    monkeypatch.setattr("time.monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "0" if case == "不是正式守护" else "1")
    ft.show_config.return_value = dict(state="running", margin_mode="isolated", dry_run=case == "演练")
    good = dict(symbol="AAVEUSDT", algoId=9, algoStatus="NEW", side="BUY", reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity="0.1", triggerPrice="110")
    ft.status.return_value = [dict(pair="AAVE/USDT:USDT", is_short=True, amount=0.1, trade_id=5, orders=[dict(order_id="9", is_open=True)])]
    ex.fapiPrivateV3GetPositionRisk.return_value = [dict(symbol="AAVEUSDT", positionAmt="-0.1", entryPrice="105", markPrice="105")]
    ex.fapiPrivateV2GetAccount.return_value["positions"] = [dict(symbol="AAVEUSDT", positionAmt="-0.1", isolated=True)]
    if case == "平仓单在路上":
        ex.fapiPrivateGetOpenOrders.return_value = [dict(symbol="AAVEUSDT", side="BUY", type="MARKET", orderId=31, reduceOnly=True, status="NEW", origQty="0.1", executedQty="0")]
    if case == "旁边有库外单": ex.fapiPrivateGetOpenOrders.return_value = [dict(symbol="DOGEUSDT", orderId=77, type="LIMIT", side="BUY", status="NEW")]
    with Guard(root, ex, ft) as g:
        last = 30 if case == "中间补上一拍" else 90
        for beat in range(0, last+1, 6):
            covered = case == "到期前一拍补上" and beat >= 24 or case == "中间补上一拍" and beat == 12
            ex.fapiPrivateGetOpenAlgoOrders.return_value = [good] if covered else [good | {"quantity": "0.05"}] if case == "不足额" else []
            assert g.step() == ("ready" if covered and case != "旁边有库外单" else "hold")
            assert ex.fapiPrivatePostOrder.call_count == min(len(want), int(beat >= 30) + int(beat >= 90))
            now[0] += 6
    assert [c.args[0]["quantity"] for c in ex.fapiPrivatePostOrder.call_args_list] == want
    assert all(c.args[0]["reduceOnly"] == "true" and c.args[0]["side"] == "BUY" for c in ex.fapiPrivatePostOrder.call_args_list)
    assert not (root / "halt").exists() and not ft.forceexit.called


@pytest.mark.parametrize("amount,expected", [("100", "halt"), ("101", "ready")])
def test_guard_record_sequence(fixture, amount, expected):
    root, ex, ft, now = fixture
    guard_position(ex, ft)
    account = ex.fapiPrivateV2GetAccount.return_value
    journal, line = root / "journal.ndjson", root / ".line"
    def read(path, snapshot=halt.snapshot):
        if path == journal or path == line and now[0] == 118: raise OSError(errno.EIO, "EIO")
        return snapshot(path)
    with Guard(root, ex, ft) as g:
        states = [g.step()]
    for value in ("125", "110"):
        now[0] += 6
        account["totalMarginBalance"] = value
        with Guard(root, ex, ft) as g:
            with patch.object(halt, "snapshot", read):
                states.append(g.step())
            if value == "110":
                now[0] += 6
                account["totalMarginBalance"] = amount
                ex.fapiPrivateV2GetAccount.reset_mock()
                states.append(g.step())
    locked = expected == "halt"
    nav = halt.snapshot(journal)[1]["nav"]
    if (states != ["ready", "hold", "hold", expected] or nav["peak"] != "5/4" or nav["shares"] != "100"
            or nav["locked"] != locked or (root / "halt").exists() != locked or ft.forceexit.called != locked
            or bool((root / ".writer").read_bytes()) == locked or ex.fapiPrivateV2GetAccount.call_count != 1 + locked):
        pytest.fail("记录核对不符", pytrace=False)


@pytest.mark.parametrize("marked", [True, False])
@pytest.mark.parametrize("case,amounts,stop", [
    ("同仓", (100, 125, 101, 100), True),
    ("首拍已到线", (100, 125, 100), True),
    ("恢复时流水断", (100, 125, 101, 100), True),
    ("重启", (100, 125, 101, 100), True),
    ("临时份额多", (110, 137.5, 111, 110), True),
    ("临时份额少", (90, 112.5, 100, 95), False),
    ("划转", (125, 125, 100, 100), False),
    ("迟到的等额划转", (100, 125, 101, 100), False),
    ("恢复前转入", (100, 150, 350, 350), False),
    ("恢复前转出", (100, 125, 75, 60), True),
    ("换仓", (100, 125, 101, 100), False),
    ("不同账", (100, 125, 101, 100), False),
])
def test_peak_when_journal_returns_during_gap(fixture, monkeypatch, case, amounts, stop, marked):
    # 重启前没有判线附档，前两拍主账读错。原仓未变时，按同一份额核这两拍的高点。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    account["positions"] = [dict(symbol="ETHUSDT", positionAmt="1", isolated=True, entryPrice="84", markPrice="84")]
    ex.fapiPrivateV3GetPositionRisk.return_value = account["positions"]
    ft.status.return_value = [dict(trade_id=1, pair="ETH/USDT:USDT", is_short=False, amount=1, orders=[])]
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold"
    journal, tip = root / "journal.ndjson", root / ".tip"
    if case == "首拍已到线":  # 止损齐全，主账恢复当拍仍必须停，不能发出许可。
        ft.status.return_value[0]["orders"] = [dict(order_id="9", is_open=True)]
        ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="ETHUSDT", algoId=9, algoStatus="NEW", side="SELL",
            closePosition=True, orderType="STOP_MARKET", workingType="MARK_PRICE", triggerPrice="80")]
    if marked: (root / "continuity").touch()
    before = journal.read_bytes(), tip.read_bytes()
    def read(path, snapshot=halt.snapshot):
        if path == journal and beat < 2: raise PermissionError
        return snapshot(path)
    monkeypatch.setattr(halt, "snapshot", read)
    g = Guard(root, ex, ft).__enter__()
    if case == "换仓": account["positions"][0]["positionAmt"] = "2"
    for beat, amount in enumerate(amounts):
        now[0] += 6
        if beat == 2 and case == "重启":
            g.__exit__()
            g = Guard(root, ex, ft).__enter__()
        if case == "恢复时流水断":
            ex.fapiPrivateGetIncome.side_effect = TimeoutError if beat == 2 else None
        if beat == 2 and case == "不同账":
            _, row, digest, _ = halt.snapshot(journal)
            new = halt.entry(row["nav"], row["sequence"], digest)
            journal.write_bytes(halt.encode(new) + b"\n")
            tip.write_text(new["digest"])
            before = journal.read_bytes(), tip.read_bytes()
        if beat == 2 and case in ("恢复前转入", "恢复前转出"):
            delta = 200 if case == "恢复前转入" else -50
            account["totalWalletBalance"] = str(100 + delta)
            ex.fapiPrivateGetIncome.return_value = [
                dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=119000, income=str(delta))]
        if case == "划转":
            account["totalWalletBalance"] = "125" if beat < 2 else "100"
            if beat == 2:
                ex.fapiPrivateGetIncome.return_value = [
                    dict(asset="USDT", incomeType="TRANSFER", tranId=i, time=ms, income=value)
                    for i, ms, value in [(1, 107000, "25"), (2, 119000, "-25")]]
        if beat == 2 and case == "迟到的等额划转":
            ex.fapiPrivateGetIncome.return_value = [
                dict(asset="USDT", incomeType="TRANSFER", tranId=i, time=113000+i, income=v)
                for i, v in enumerate(("25", "-25"))]
        account["totalMarginBalance"] = str(amount)
        ex.fapiPrivateV2GetAccount.reset_mock()
        lock = stop and beat == len(amounts) - 1
        assert g.step() == ("halt" if lock else "hold")
        assert ex.fapiPrivateV2GetAccount.call_count == 1 + lock
        if beat == 2 and case in ("恢复前转入", "恢复前转出"):
            nav = halt.snapshot(root / ".line" if marked else journal)[1]["nav"]
            assert nav["value"] == nav["peak"] == ("3/2" if case == "恢复前转入" else "5/4")
        assert ft.forceexit.called == (root / "halt").exists() == lock
        assert (root / "continuity").exists() == marked and not (root / ".writer").read_bytes()
        if marked or beat < 2 or case == "恢复时流水断" and beat == 2:
            assert before == (journal.read_bytes(), tip.read_bytes())
        else:
            assert not (root / ".line").exists() and tip.read_text() == halt.snapshot(journal)[2]
    g.__exit__()


@pytest.mark.parametrize("case", ["复机即跌", "复机后跌", "新高重启", "原峰", "转出后浮亏", "补到的转出", "钱包不明"])
def test_line_after_history_expires(fixture, case):
    # 停一百天，原账和指纹只读。回来的第一拍就看浮亏，不能把转出算成亏损。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    if case == "原峰":
        account["totalMarginBalance"] = "125"
        with Guard(root, ex, ft) as g:
            assert g.step() == "ready"
    journal, tip = root / "journal.ndjson", root / ".tip"
    before = journal.read_bytes(), tip.read_bytes()
    ft.status.return_value = [{"trade_id": 1}]
    now[0] += 100 * 86400
    out = dict(asset="USDT", incomeType="TRANSFER", tranId=7, time=(now[0] - 30) * 1000, income="-50")
    if case == "转出后浮亏": ex.fapiPrivateGetIncome.return_value = [out]
    if case in ("转出后浮亏", "补到的转出", "钱包不明"): account["totalWalletBalance"] = "50"
    amounts = {
        "复机即跌": [70], "复机后跌": [100, 70], "新高重启": [125, 101, 100], "原峰": [101, 100],
        "转出后浮亏": [50, 41, 40], "补到的转出": [50, 50, 41, 40], "钱包不明": [50, 50, 41, 40],
    }[case]
    for i, equity in enumerate(amounts):
        if i == 1 and case == "补到的转出": ex.fapiPrivateGetIncome.return_value = [out]
        if i == 1 and case == "钱包不明": now[0] += 7206
        account["totalMarginBalance"] = str(equity)
        stop = i == len(amounts) - 1
        ex.fapiPrivateV2GetAccount.reset_mock()
        with Guard(root, ex, ft) as g:
            assert g.step() == ("halt" if stop else "hold")
            assert ex.fapiPrivateV2GetAccount.call_count == (2 if stop else 1)
        assert ft.forceexit.called == (root / "halt").exists() == stop
        assert (root / "continuity").exists() and not (root / ".writer").read_bytes()
        assert before == (journal.read_bytes(), tip.read_bytes())
        now[0] += 6


@pytest.mark.parametrize("case,amounts", [
    ("晚到时已到线", (40, 40)), ("晚到接回原峰", (45, 44)),
    ("晚到后仍保留新高", (45, 62.5, 51, 50)), ("复机后才转出", (75, 50, 41, 40)),
    ("转空再划入", (0, 0, 42, 41, 40)),
])
def test_stale_wallet_on_restart(fixture, case, amounts):
    # 每拍重启，交易所能补回的钱不能漏算，后来新转出的钱也不能拿去填复机前的差额。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    if case != "转空再划入":
        account["positions"] = [dict(symbol="ETHUSDT", positionAmt="1", isolated=True, entryPrice="84", markPrice="84")]
        ex.fapiPrivateV3GetPositionRisk.return_value = account["positions"]
        ft.status.return_value = [dict(trade_id=1, pair="ETH/USDT:USDT", amount=1, is_short=False, orders=[])]
        with Guard(root, ex, ft) as g:
            for equity in (("110", "100") if case == "晚到接回原峰" else ("100",)):
                account["totalMarginBalance"] = equity
                assert g.update(False)
                now[0] += 6
    journal = (root / "journal.ndjson").read_bytes()
    now[0] += 100 * 86400
    start = now[0]
    out = dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=(start - 10)*1000, income="-50")
    for i, amount in enumerate(amounts):
        wallet = 50
        if case == "转空再划入":
            rows = [dict(out, income="-100")]
            if i >= 2: rows = [dict(out, time=(start+7)*1000, tranId=2, income="50")]
            else: wallet = 0
            ex.fapiPrivateGetIncome.return_value = rows
        elif case == "复机后才转出":
            if i: ex.fapiPrivateGetIncome.return_value = [dict(out, time=(start+1)*1000, income="-25")]
            else: wallet = 75
        elif case.startswith("晚到") and i >= (2 if case.endswith("新高") else 1):
            ex.fapiPrivateGetIncome.return_value = [out]
        account.update(totalMarginBalance=str(amount), totalWalletBalance=str(wallet))
        stop = i == len(amounts) - 1
        with Guard(root, ex, ft) as g:
            result = g.step()
        assert result == ("halt" if stop else "hold")
        assert (root / "continuity").exists() and (root / "halt").exists() == stop
        assert (root / "journal.ndjson").read_bytes() == journal and not (root / ".writer").read_bytes()
        line = halt.snapshot(root / ".line")[1]["nav"]
        if i == 2 and case.endswith("新高"): assert line["peak"] == "5/4"
        if i == 1 and case == "复机后才转出": assert not line["sure"]
        now[0] += 6


@pytest.mark.parametrize("kind,wallet,high,low", [("FUNDING_FEE", 99, "125", "99"), ("TRANSFER", 50, "62.5", "49.5")])
@pytest.mark.parametrize("retry", [False, True])
def test_stale_retry_attachment(fixture, kind, wallet, high, low, retry):
    # 断档中主账过期，附档仍在逐拍对账。重启后附档一时读不出，读通就须按原峰值和原份额判线。
    root, ex, ft, now = fixture
    line, account = root / ".line", ex.fapiPrivateV2GetAccount.return_value
    (root / "continuity").touch()
    ft.status.return_value = [dict(trade_id=1)]
    account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(wallet))
    ex.fapiPrivateGetIncome.return_value = [
        dict(asset="USDT", incomeType=kind, tranId=1, time=101000, income=str(wallet-100))]
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold"
        ex.fapiPrivateGetIncome.return_value = []
        now[0] += 50 * 86400
        account["totalMarginBalance"] = high
        assert g.step() == "hold"
    before = line.read_bytes()
    nav = halt.snapshot(line)[1]["nav"]
    assert nav["sure"] and nav["peak"] == "5/4"
    now[0] += 50 * 86400
    with Guard(root, ex, ft) as g:
        if retry:
            def read(path, snapshot=halt.snapshot):
                if path == line: raise PermissionError
                return snapshot(path)
            account["totalMarginBalance"] = str(wallet + 1)
            with patch.object(halt, "snapshot", read):
                assert g.step() == "hold" and line.read_bytes() == before
            now[0] += 6
        account["totalMarginBalance"] = low
        assert g.step() == "halt"
        assert (root / "halt").exists() and ft.forceexit.called and not (root / ".writer").read_bytes()
        assert halt.snapshot(line)[1]["nav"]["peak"] == "5/4"


@pytest.mark.parametrize("case", ["断流中回撤", "恢复时回撤", "转出", "转入", "高点后转入"])
def test_guard_watches_while_income_is_missing(fixture, case):
    # 断流只判线，可信游标不能动。重启后还要记得原峰值，恢复要补到两小时前的划转且只算一次。
    root, ex, ft, now = fixture
    account, income = ex.fapiPrivateV2GetAccount.return_value, ex.fapiPrivateGetIncome
    journal, tip = root / "journal.ndjson", root / ".tip"
    before = journal.read_bytes(), tip.read_bytes()
    old = halt.snapshot(journal)[1]["nav"]
    amount = {"转出": -50, "转入": 100, "高点后转入": 50}.get(case, 0)
    wallet = 100 + amount
    stamp = (now[0] + (1 if case == "高点后转入" else -1)) * 1000
    income.side_effect = TimeoutError
    for i in range(2):
        if case in ("转出", "转入") or i and case == "高点后转入":
            account.update(totalMarginBalance=str(wallet + 25 * (case == "高点后转入")), totalWalletBalance=str(wallet))
        else:
            account["totalMarginBalance"] = "125" if not i else "101"
        with Guard(root, ex, ft) as g:
            assert g.step() == "hold" and not (root / ".writer").read_bytes()
        assert (journal.read_bytes(), tip.read_bytes()) == before
        assert not (root / "halt").exists() and not (root / "continuity").exists()
        line = halt.snapshot(root / ".line")[1]["nav"]
        assert all(line[k] == old[k] for k in ("ms", "ledger", "shares", "wallet"))
        assert line["peak"] == ("1" if case in ("转出", "转入") else "5/4")
        now[0] += 7206
    if case != "断流中回撤":
        row = dict(asset="USDT", incomeType="TRANSFER", tranId=7, time=stamp, income=str(amount))
        income.side_effect = lambda q: [row] if amount and q["startTime"] <= stamp <= q["endTime"] else []
    if not amount: account["totalMarginBalance"] = "100"
    with Guard(root, ex, ft) as g:
        if not amount:
            assert g.step() == "halt" and (root / "halt").exists()
            return
        for _ in range(2):
            assert g.step() == "ready" and not (root / ".line").exists()
            nav = halt.snapshot(journal)[1]["nav"]
            assert nav["value"] == nav["peak"] == ("5/4" if case == "高点后转入" else "1")
            assert len(nav["ledger"]) == 1
            now[0] += 6
        account["totalMarginBalance"] = str(int(account["totalMarginBalance"]) * 4 // 5)
        assert g.step() == "halt"


@pytest.mark.parametrize("case", ["两仓", "先回落", "止盈后提现", "等额提现", "扣费后减半", "两仓真跌"])
@pytest.mark.parametrize("restore", [False, True])
def test_income_cut_needs_verified_flows(fixture, case, restore):
    # 止盈后钱包变化也可能含划转、资金费。缺流水时不能凭它把另一个仓的浮亏算两次。
    root, ex, ft, now = fixture
    account, income = ex.fapiPrivateV2GetAccount.return_value, ex.fapiPrivateGetIncome
    def set_balance(wallet, equity, *positions):
        account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(equity), positions=[
            dict(symbol=s, positionAmt=str(q), isolated=True, unrealizedProfit=str(v)) for s, q, v in positions])
    rows = []
    def post(kind, delta):
        rows.append(dict(asset="USDT", incomeType=kind, tranId=len(rows)+1, time=now[0]*1000-1, income=str(delta)))
    def read(q):
        return [r for r in rows if q.get("incomeType", r["incomeType"]) == r["incomeType"]]
    with Guard(root, ex, ft) as g:
        if case == "先回落":
            set_balance(100, 118, ("A", 1, 18), ("B", 1, 0))
            assert g.update(False)
            now[0] += 6
        gain = 6 if case == "先回落" else 30
        loss = {"两仓": -25, "两仓真跌": -25, "先回落": -6}.get(case, 0)
        other = [("B", 1, loss)] if loss else []
        if case == "扣费后减半":
            set_balance(100, 125, ("A", 1, 25))
            assert g.update(False)
            now[0] += 6
            set_balance(100, 105, ("A", 1, 5))
            assert g.update(False)
            now[0] += 6
            post("FUNDING_FEE", "-0.01")
            income.side_effect = TimeoutError
            set_balance("99.99", "123.99", ("A", 1, 24))
            assert not g.update(False) and not g.halted
            now[0] += 6
            post("REALIZED_PNL", 12)
            set_balance("111.99", "104.99", ("A", "0.5", -7))
            want = "10499/10000"
        else:
            set_balance(100, 100 + gain + loss, ("A", 1, gain), *other)
            assert g.update(False)
            now[0] += 6
            post("REALIZED_PNL", gain)
            out = {"止盈后提现": 50, "等额提现": 30}.get(case, 0)
            if out: post("TRANSFER", -out)
            if case == "两仓真跌": loss, other = -50, [("B", 1, -50)]
            set_balance(100 + gain - out, 100 + gain - out + loss, *other)
            want = str(halt.F(100 + gain + loss, 100))
        before = g.journal.read_bytes(), g.tip.read_bytes()
        if account["positions"]: ft.status.return_value = [dict(trade_id=1)]
        income.side_effect = [TimeoutError, read({"incomeType": "TRANSFER"}), rows] if restore else TimeoutError
        stop = case == "两仓真跌" and restore
        assert g.step() == ("halt" if stop else "hold") and ft.forceexit.called == (root / "halt").exists() == stop
        assert not (root / ".writer").read_bytes()
        if not restore:
            assert before == (g.journal.read_bytes(), g.tip.read_bytes())
            now[0] += 6
            income.side_effect = read
            g.step()
        assert g.halted == (case == "两仓真跌")
        assert halt.snapshot(g.journal)[1]["nav"]["value"] == want
        if restore and not account["positions"]:
            now[0] += 6
            income.side_effect = read
            assert g.step() == "ready" and (root / ".writer").read_bytes()


@pytest.mark.parametrize("case", ["早年回执", "先记后到", "重启附档读错", "主账读通", "主账仍断"])
def test_income_high_before_deposit(fixture, monkeypatch, case):
    # 断流时见过 150，钱包还没变。高点后收到 200，不能只带回峰值却按旧净值发份额。
    root, ex, ft, now = fixture
    account, income = ex.fapiPrivateV2GetAccount.return_value, ex.fapiPrivateGetIncome
    journal, line = root / "journal.ndjson", root / ".line"
    def read(path, snapshot=halt.snapshot):
        if path == bad: raise PermissionError
        return snapshot(path)
    monkeypatch.setattr(halt, "snapshot", read)
    bad = None
    if case.startswith("主账"):
        bad = journal
        with Guard(root, ex, ft) as g: assert g.step() == "hold"
        now[0] += 6
        if case == "主账读通": bad = None
    income.side_effect = TimeoutError
    account["totalMarginBalance"] = "150"
    with Guard(root, ex, ft) as g: assert g.step() == "hold"
    now[0] += 6
    if case == "重启附档读错":
        bad = line
        account.update(totalWalletBalance="99.99", totalMarginBalance="149.99")
    with Guard(root, ex, ft) as g:
        if bad == line:
            assert g.step() == "hold"
            now[0] += 6
        bad = None
        late = case == "重启附档读错"
        account.update(totalWalletBalance="299.99" if late else "300", totalMarginBalance="349.99" if late else "350")
        stamp = 105000 if case == "先记后到" else (now[0]-2)*1000
        rows = [dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=stamp, income="200")]
        if case == "早年回执": rows.append(dict(rows[0], tranId=2, time=90000, income="100"))
        if late: rows.append(dict(rows[0], tranId=3, time=111000, incomeType="FUNDING_FEE", income="-0.01"))
        income.side_effect = lambda q: [r for r in rows if r["incomeType"] == q.get("incomeType", r["incomeType"])]
        assert g.step() == "ready" and not g.halted
        nav = halt.snapshot(journal)[1]["nav"]
        assert nav["peak"] == "3/2" and nav["value"] == ("14999/10000" if late else "3/2")
        assert len(nav["ledger"]) == 1 + (case == "早年回执")


@pytest.mark.parametrize("second", [False, True])
def test_income_unknown_deposit(fixture, second):
    root, ex, ft, now = fixture
    journal = root / "journal.ndjson"
    before = journal.read_bytes()
    ex.fapiPrivateV2GetAccount.return_value.update(totalWalletBalance="500", totalMarginBalance="480")
    row = dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=105000, income="400")
    ex.fapiPrivateGetIncome.side_effect = [TimeoutError, [row]] if second else TimeoutError
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not g.halted and not (root / ".writer").read_bytes()
        assert journal.read_bytes() == before


def test_income_attachment_reaches_backup(fixture):
    from ops.backup import attachment
    root, ex, ft, now = fixture
    peer = root / "peer"
    peer.mkdir()
    def read(path, snapshot=halt.snapshot):
        if path == root / "journal.ndjson": raise PermissionError
        return snapshot(path)
    with Guard(root, ex, ft) as g:
        with patch.object(halt, "snapshot", read): assert g.step() == "hold"
        attachment(root, peer)
        ex.fapiPrivateGetIncome.side_effect = TimeoutError
        for value, result in (("125", "hold"), ("100", "halt")):
            now[0] += 6
            ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = value
            assert g.step() == result
            attachment(root, peer)
            nav = halt.snapshot(peer / ".line")[1]["nav"]
            assert (nav["at"], nav["ms"], nav["peak"], nav["locked"]) == (now[0], 100000, "5/4", result == "halt")


def test_income_high_without_guard_restart(fixture):
    # 主账连着两拍读错，第一拍流水还在。第二拍同一份额涨到 1.5，随后入金仍按 1.5 发份额。
    root, ex, ft, now = fixture
    account, income = ex.fapiPrivateV2GetAccount.return_value, ex.fapiPrivateGetIncome
    account["positions"] = [dict(symbol="ETHUSDT", positionAmt="1", isolated=True, entryPrice="84", markPrice="84")]
    ex.fapiPrivateV3GetPositionRisk.return_value = account["positions"]
    ft.status.return_value = [dict(trade_id=1, pair="ETH/USDT:USDT", is_short=False, amount=1, orders=[dict(order_id="9", is_open=True)])]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(symbol="ETHUSDT", algoId=9, algoStatus="NEW", side="SELL",
        closePosition=True, orderType="STOP_MARKET", workingType="MARK_PRICE", triggerPrice="80")]
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        before = g.journal.read_bytes()
        def read(path, snapshot=halt.snapshot):
            if path == g.journal: raise PermissionError
            return snapshot(path)
        with patch.object(halt, "snapshot", read):
            for amount in ("100", "150"):
                now[0] += 6
                if amount == "150": income.side_effect = TimeoutError
                account["totalMarginBalance"] = amount
                assert g.step() == "hold" and not (root / ".writer").read_bytes()
        assert g.journal.read_bytes() == before
        now[0] += 6
        account.update(totalMarginBalance="350", totalWalletBalance="300")
        income.side_effect = None
        income.return_value = [dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=(now[0]-1)*1000, income="200")]
        assert g.step() == "ready" and not (root / "halt").exists() and not ft.forceexit.called
        nav = halt.snapshot(g.journal)[1]["nav"]
        assert nav["peak"] == nav["value"] == "3/2" and nav["shares"] == "700/3" and len(nav["ledger"]) == 1


@pytest.mark.parametrize("restart", [False, True])
def test_income_deposit_during_read_error(fixture, restart):
    # 断流时权益涨到 150，下拍入金 200，恰在这拍读不到主账或重启后读不到附档。
    root, ex, ft, now = fixture
    account, income = ex.fapiPrivateV2GetAccount.return_value, ex.fapiPrivateGetIncome
    bad = root / (".line" if restart else "journal.ndjson")
    def read(path, snapshot=halt.snapshot):
        if path == bad: raise PermissionError
        return snapshot(path)
    from contextlib import ExitStack
    with ExitStack() as stack:
        g = stack.enter_context(Guard(root, ex, ft))
        before = g.journal.read_bytes(), g.tip.read_bytes()
        income.side_effect = TimeoutError
        account["totalMarginBalance"] = "150"
        assert g.step() == "hold"
        if restart:
            stack.close()
            g = stack.enter_context(Guard(root, ex, ft))
        now[0] += 6
        account.update(totalMarginBalance="350", totalWalletBalance="300")
        income.side_effect = None
        income.return_value = [dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=(now[0]-1)*1000, income="200")]
        with patch.object(halt, "snapshot", read):
            assert g.step() == "hold" and not (root / ".writer").read_bytes()
        assert (g.journal.read_bytes(), g.tip.read_bytes()) == before
        now[0] += 6
        assert g.step() == "ready" and not (root / "halt").exists()
        nav = halt.snapshot(g.journal)[1]["nav"]
        assert nav["peak"] == nav["value"] == "3/2" and nav["shares"] == "700/3" and len(nav["ledger"]) == 1
        now[0] += 6
        account["totalMarginBalance"] = "280"
        assert g.step() == "halt" and (root / "halt").exists()


PRODUCTION = halt.Path(halt.__file__).resolve().parents[2] / "user_data/config-production.public.json"
CONFIGURED = json.loads(PRODUCTION.read_text())
STATIC_TAGS = [tag for tag in CONFIGURED["撤下"] if tag not in CONFIGURED.get("逐笔止损", {})]
TAGS = ("合成",)


def register(monkeypatch, **rates):
    config = json.loads(PRODUCTION.read_text())
    config["按标签止损"].update(rates)
    source = halt.Path.read_text
    monkeypatch.setattr(halt.Path, "read_text", lambda p, *a, **kw: json.dumps(config) if p == PRODUCTION else source(p, *a, **kw))


def guard_position(ex, ft, short=False):
    symbol = "ETHUSDT"
    held = dict(symbol=symbol, positionAmt="-1" if short else "1", entryPrice="100", markPrice="100", isolated=True)
    ex.fapiPrivateV3GetPositionRisk.return_value = [held]
    ex.fapiPrivateV2GetAccount.return_value["positions"] = [held]
    ft.status.return_value = [dict(pair="ETH/USDT:USDT", trade_id=1, is_short=short, amount=1, open_rate=100,
                                   strategy=CONFIGURED["strategy"], enter_tag=STATIC_TAGS[-1 if short else 0] if STATIC_TAGS else None,
                                   orders=[dict(order_id="9", is_open=True)])]
    stop = dict(symbol=symbol, algoId=9, algoStatus="NEW", side="BUY" if short else "SELL", reduceOnly=True,
                orderType="STOP_MARKET", workingType="MARK_PRICE", quantity="1", triggerPrice="105" if short else "95")
    ex.fapiPrivateGetOpenAlgoOrders.return_value = [stop]
    return held, stop


@pytest.mark.parametrize("mode", range(6))
def test_guard_window(fixture, monkeypatch, mode):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    row, stop = guard_position(ex, ft)
    start = now[0]
    ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    g = Guard(root, ex, ft).__enter__()
    for t in range(0, 31, 6):
        now[0] = start + t
        if mode in (1, 2, 3, 4) and t == 24:
            g.__exit__()
            g = Guard(root, ex, ft).__enter__()
        if mode in (0, 2): row["positionAmt"] = str(t + 1)
        if mode == 3: ex.fapiPrivateGetOpenAlgoOrders.return_value = [stop] if t == 18 else []
        if mode == 4 and t == 18: row["positionAmt"] = "-1"
        if mode == 5: row["positionAmt"] = str(31 - t)
        g.step()
        if t < 30 and ex.fapiPrivatePostOrder.called: pytest.fail("周期核对不符", pytrace=False)
    g.__exit__()
    want = [call(g.close_only("ETHUSDT", row["positionAmt"]))] * (mode not in (3, 4))
    if ex.fapiPrivatePostOrder.call_args_list != want: pytest.fail("周期核对不符", pytrace=False)


@pytest.mark.parametrize("mode", range(9))
def test_guard_channel(fixture, monkeypatch, mode):
    from urllib.parse import parse_qs, urlsplit
    from requests import Response
    import ccxt
    root, _, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr(time, "sleep", lambda _: None)
    ft.status.side_effect = TimeoutError
    ex = ccxt.binanceusdm(dict(apiKey="k", secret="s", rateLimit=10))
    sent, checks, ticks = [], [], []
    def reply(method, url, **kwargs):
        endpoint = urlsplit(url).path.split("/")[-1]
        out = Response()
        out.status_code = 200
        value = []
        if endpoint == "positionRisk":
            q = "0.4" if mode == 6 and sent else "1"
            value = [dict(symbol="ETHUSDT", positionAmt=q)]
            if mode == 7 and sent: value = []
        if method == "POST":
            body = kwargs["data"]
            row = parse_qs(body.decode() if isinstance(body, bytes) else body)
            sent.append(row)
            ticks.append(now[0] - start)
            if len(sent) == 1:
                if mode in (0, 6, 7):
                    out.status_code, value = 400, dict(code=-2022, msg="rejected")
                else: raise TimeoutError
            else: value = dict(status="NEW")
        elif endpoint == "order":
            checks.append(parse_qs(urlsplit(url).query).get("origClientOrderId"))
            if mode in (1, 5): out.status_code, value = 400, dict(code=-2013, msg="absent")
            elif mode == 2: raise TimeoutError
            else:
                state = {3:"FILLED", 4:"NEW", 8:"REJECTED"}[mode]
                value = dict(symbol="ETHUSDT", status=state, clientOrderId=checks[-1][0], side="SELL",
                             reduceOnly=True, type="MARKET", executedQty="1" if mode == 3 else "0")
        out._content = json.dumps(value).encode()
        return out

    ex.session.request = reply
    start = now[0]
    with Guard(root, ex, ft) as g:
        g.lock()
        g.step()
        if mode != 5:
            now[0] += 6
            g.step()
    if mode == 5:
        with Guard(root, ex, ft) as g:
            now[0] += 6
            g.step()
    want = [0,0] if mode in (0, 6) else [0,6] if mode in (1, 5, 8) else [0]
    keys = [row.get("newClientOrderId") for row in sent]
    if (ticks != want or not all(keys) or len({key[0] for key in keys}) != len(keys)
            or mode in (1, 2, 3, 4, 5, 8) and checks != keys[:1]
            or any(row.get("reduceOnly") != ["true"] for row in sent)
            or mode == 6 and sent[-1]["quantity"] != ["0.4"]):
        pytest.fail("回执核对不符", pytrace=False)


@pytest.mark.parametrize("mode", range(23))
def test_guard_observations(fixture, monkeypatch, mode):
    from urllib.parse import parse_qs, urlsplit
    from requests import Response
    import ccxt
    root, _, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr(time, "sleep", lambda _: None)
    ft.status.side_effect = TimeoutError
    ex = ccxt.binanceusdm(dict(apiKey="k", secret="s", rateLimit=10))
    start, sent, reads = now[0], [], {}
    count = {4: 5, 5: 8, 7: 8, 21: 5, 22: 8}.get(mode, 1)
    held = {f"S{i}USDT": "1" for i in range(count)}
    def reply(method, url, **kwargs):
        tick = now[0] - start
        endpoint = urlsplit(url).path.split("/")[-1]
        out = Response()
        out.status_code = 200
        value = []
        if endpoint == "time": value = dict(serverTime=now[0]*1000)
        elif endpoint == "account":
            value = dict(multiAssetsMargin=False, totalWalletBalance="100", totalMarginBalance="100", positions=[])
        elif endpoint == "positionRisk":
            reads[tick] = reads.get(tick, 0) + 1
            stamp = 136000 + (mode == 2)
            value = [dict(symbol=s,positionAmt=q,updateTime=stamp) for s,q in held.items()]
            if mode == 8 and held: value.insert(0,dict(value[0],positionAmt="0.8"))
        elif endpoint == "openOrders" and mode in (6, 18, 19) and tick >= 36:
            value = [dict(symbol="S0USDT", orderId=9, type="MARKET", status="NEW", side="SELL",
                          reduceOnly=True, origQty="1", executedQty="0")]
            if mode == 19: value[0].update(origQty="0.4", executedQty="0.1", status="PARTIALLY_FILLED")
        elif method == "POST":
            data = kwargs["data"]
            row = parse_qs(data.decode() if isinstance(data,bytes) else data)
            sent.append((tick,row["quantity"][0],row["reduceOnly"][0]))
            if count > 1:
                reject = mode == 7 or mode in (21, 22) and int(row["symbol"][0][1]) % 2 == (tick // 6) % 2
                out.status_code, value = (400, dict(code=-2022,msg="reject")) if reject else (503, dict(code=-1008,msg="busy"))
            elif len(sent) == 1:
                if mode in (1, 2, 3): held["S0USDT"] = "0.5"
                raise TimeoutError
            else:
                held.clear()
                value = dict(status="FILLED")
        elif endpoint == "order":
            if count > 1 or mode == 8: out.status_code, value = 400, dict(code=-2013,msg="absent")
            elif mode in (0,6): raise TimeoutError
            else:
                key = parse_qs(urlsplit(url).query)["origClientOrderId"][0]
                value = dict(symbol="S0USDT", clientOrderId=key, status="FILLED",executedQty="1",updateTime=136000)
                if mode == 9: value = {}
                if mode == 10: value = None
                if mode == 11: value = "<body></body>"
                if mode in (12,18,19): value.update(status="NEW")
                if mode == 13: value.update(status="PARTIALLY_FILLED")
                if mode == 14: value.update(clientOrderId="other")
                if mode == 15: value.update(symbol="S9USDT")
                if mode == 16: value.pop("updateTime")
                if mode == 17: value.update(updateTime=137000)
                if mode == 20: value.update(executedQty="bad")
        out._content = json.dumps(value).encode()
        return out
    ex.session.request = reply
    g = Guard(root, ex, ft).__enter__()
    try:
        for tick in range(0, 631, 6):
            now[0] = start + tick
            if mode in (9, 12) and tick == 30: g.lock()
            if (mode == 3 and tick == 36) or (mode == 13 and tick == 84):
                g.__exit__()
                g = Guard(root, ex, ft).__enter__()
            g.step()
    finally: g.__exit__()
    if count > 1:
        if mode in (21, 22) and (len(sent) != count*102 or any(row[1:] != ("1", "true") for row in sent)):
            pytest.fail("周期核对不符",pytrace=False)
        if len(sent) < count or any(v > 2 + (mode == 7 and t == 30 or mode in (21, 22) and t in (30, 36)) for t,v in reads.items()):
            pytest.fail("周期核对不符",pytrace=False)
    else:
        expected = [(30, "1", "true")]
        if mode == 8: expected.append((36, "1", "true"))
        elif mode in (1, 2, 3): expected.append((36, "0.5", "true"))
        elif mode not in (6, 18): expected.append((90, "0.7" if mode == 19 else "1", "true"))
        if sent != expected or bool(held) != (mode in (6, 18)): pytest.fail("周期核对不符",pytrace=False)


@pytest.mark.parametrize("mode", range(7))
def test_guard_closing(fixture, monkeypatch, mode):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "0" if mode == 4 else "1")
    guard_position(ex, ft)
    ft.forceexit.side_effect = TimeoutError
    if mode != 0: ft.status.side_effect = ft.show_config.side_effect = TimeoutError
    ex.fapiPrivateGetOpenAlgoOrders.side_effect = TimeoutError
    if mode == 5: ex.fapiPrivateGetOpenOrders.side_effect = TimeoutError
    if mode == 6: ex.fapiPrivateGetOpenAlgoOrders.side_effect = None
    if mode in (2, 3):
        ex.fapiPrivateGetOpenOrders.return_value = [dict(symbol="ETHUSDT", orderId=8, type="MARKET",
            side="SELL", reduceOnly=True, status="NEW", origQty="1" if mode == 2 else "0.4", executedQty="0")]
    with Guard(root, ex, ft) as g:
        g.lock()
        want = [call(g.close_only("ETHUSDT", "0.6" if mode == 3 else "1"))] * (mode not in (2, 4))
        for _ in range(7):
            if g.step() != "halt" or ex.fapiPrivatePostOrder.call_args_list != want:
                pytest.fail("核对未通过", pytrace=False)
            now[0] += 6
        ft.status.side_effect = ft.show_config.side_effect = None
        ft.status.return_value = []
        ft.show_config.return_value.update(state="paused")
        ex.fapiPrivateV3GetPositionRisk.return_value = ex.fapiPrivateGetOpenOrders.return_value = []
        if mode == 6: ex.fapiPrivateGetOpenAlgoOrders.side_effect = TimeoutError
        if g.step() != "halt": pytest.fail("核对未通过", pytrace=False)
        ex.fapiPrivateGetOpenAlgoOrders.side_effect = ex.fapiPrivateGetOpenOrders.side_effect = None
        ex.fapiPrivateGetOpenAlgoOrders.return_value = []
        if g.step() != "flat": pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(4))
def test_guard_release(fixture, monkeypatch, mode):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "0" if mode == 2 else "1")
    ft.show_config.return_value.update(state="paused", dry_run=mode == 3)
    ft.forceexit.side_effect = TimeoutError
    ft.status.return_value = [dict(pair="BTC/USDT:USDT", trade_id=2, amount=.02, is_short=False,
                                  orders=[dict(order_id="41", is_open=True)])]
    receipt = dict(symbol="BTCUSDT", orderId=41, status="NEW", type="LIMIT", side="BUY", reduceOnly=False)
    ex.fapiPrivateGetOpenOrders.return_value = [receipt]
    if mode == 1: receipt.update(type="MARKET", reduceOnly=True)
    with Guard(root, ex, ft) as g:
        g.lock()
        for dt in (0, 179, 1, 6):
            now[0] += dt
            if g.step() != "halt": pytest.fail("核对未通过", pytrace=False)
            count = int(mode == 0) * ({180:1, 186:2}.get(now[0] - 106, 0))
            if ex.fapiPrivateDeleteOrder.call_args_list != [call(dict(symbol="BTCUSDT", orderId=41))] * count:
                pytest.fail("核对未通过", pytrace=False)
        ft.status.return_value = ex.fapiPrivateGetOpenOrders.return_value = []
        if g.step() != "flat": pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(2))
def test_guard_available(fixture, mode):
    import fcntl
    from threading import Thread
    root, ex, ft, now = fixture
    guard_position(ex, ft)
    with Guard(root, ex, ft) as g:
        if g.step() != "ready": pytest.fail("核对未通过", pytrace=False)
        now[0] += 6
        if mode: ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        result = []
        lock = os.open(root, os.O_RDONLY)
        worker = Thread(target=lambda: result.append(g.step()), daemon=True)
        try:
            fcntl.flock(lock, fcntl.LOCK_SH)
            worker.start()
            worker.join(2)
            ok = result == ["halt" if mode else "hold"] and not (root / ".writer").read_bytes()
        finally:
            os.close(lock)
            worker.join(2)
        if not ok or ft.forceexit.called != bool(mode): pytest.fail("核对未通过", pytrace=False)
        if not mode:
            now[0] += 6
            if g.step() != "ready": pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(6))
def test_guard_distance(fixture, monkeypatch, mode):
    from pathlib import Path
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    source = Path("user_data/config-production.public.json")
    config = json.loads(source.read_bytes())
    distance = -.04 if mode < 2 else -.06
    config["守护止损"] = distance
    ft.show_config.return_value.update(stoploss=distance)
    original = Path.read_text
    def read(p, *args, **kwargs):
        return json.dumps(config) if p.name in ("config-production.public.json", "config.json") else original(p, *args, **kwargs)
    monkeypatch.setattr(Path, "read_text", read)
    _, stop = guard_position(ex, ft, mode % 2 == 1)
    stop["triggerPrice"] = ("95", "105", "94", "106", "93", "107")[mode]
    with Guard(root, ex, ft) as g:
        got = []
        for _ in range(6):
            got.append(g.step())
            now[0] += 6
        expected = mode in (2, 3)
        if got != ["ready" if expected else "hold"]*6 or ex.fapiPrivatePostOrder.call_count != int(not expected):
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(5))
def test_guard_sizes(fixture, monkeypatch, mode):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD","1")
    row, stop = guard_position(ex, ft, mode == 2)
    ex.markets = {}
    ex.fapiPublicGetExchangeInfo.return_value = {"symbols":[dict(symbol="ETHUSDT", filters=[
        dict(filterType="LOT_SIZE", minQty="0.01", stepSize="0.01"),
        dict(filterType="MARKET_LOT_SIZE", minQty="0.01", stepSize="0.01"),
        dict(filterType="MIN_NOTIONAL", notional="5")])]}
    amount = ("0.05", "1", "0.06", "0.02", "0.05")[mode]
    row["positionAmt"] = ("-" if mode == 2 else "") + amount
    stop["quantity"] = amount
    ft.status.return_value[0]["amount"] = float(amount)
    if mode == 4: ex.fapiPublicGetExchangeInfo.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        for _ in range(6):
            if g.step() != ("ready" if mode in (0, 3) else "hold"):
                pytest.fail("核对未通过", pytrace=False)
            now[0] += 6
        if ft.forceexit.called or ex.fapiPrivatePostOrder.called:
            pytest.fail("核对未通过", pytrace=False)
        if mode in (1, 2, 4) and not any((root / "events").iterdir()):
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(6))
def test_guard_balance(fixture, mode):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount
    values = [(0, 0), (0, 0)]
    if mode == 1: values[1] = (100, 0)
    if mode == 2: values[1] = (80, -20)
    if mode == 3: values = [(80, -20), (0, 0)]
    if mode == 4: values = [(0, -100), (100, 0)]
    if mode == 5: values = [(0, 0)]
    account.side_effect = [dict(account.return_value, totalMarginBalance=str(q), totalUnrealizedProfit=str(u)) for q, u in values]
    with Guard(root, ex, ft) as g:
        old = g.journal.read_bytes()
        result = g.step()
        if (result != ("halt" if mode in (2, 3, 4) else "hold") or (root / ".writer").read_bytes()
                or mode in (0, 5) and g.journal.read_bytes() != old):
            pytest.fail("核对未通过", pytrace=False)


def test_guard_balance_income(fixture):
    root, ex, ft, now = fixture
    ex.fapiPrivateV2GetAccount.return_value.update(totalWalletBalance="500", totalMarginBalance="0", totalUnrealizedProfit="-20")
    row = dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=105000, income="400")
    ex.fapiPrivateGetIncome.side_effect = [TimeoutError, [row]]
    with Guard(root, ex, ft) as g:
        old = g.journal.read_bytes()
        if (g.step() != "hold" or g.halted or (root / "halt").exists() or (root / ".writer").read_bytes()
                or g.journal.read_bytes() != old):
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("rebound", [False, True])
def test_guard_balance_sequence(fixture, rebound):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount
    account.return_value.update(totalMarginBalance="84", totalWalletBalance="84")
    ex.fapiPrivateGetIncome.return_value = [dict(asset="USDT", incomeType=PNL, tranId=1, time=101000, income="-16")]
    with Guard(root, ex, ft) as g:
        if g.step() != "ready": pytest.fail("核对未通过", pytrace=False)
        now[0] += 6
        held, _ = guard_position(ex, ft)
        prices = iter([("95.5", "-4.5"), ("96.5", "-3.5") if rebound else ("95.5", "-4.5")])
        def read():
            held["markPrice"], profit = next(prices)
            return dict(account.return_value, totalMarginBalance="0", totalUnrealizedProfit=profit, positions=[held.copy()])
        account.side_effect = read
        if g.step() != "halt" or not ft.forceexit.called or not (root / "halt").exists() or (root / ".writer").read_bytes():
            pytest.fail("核对未通过", pytrace=False)
    now[0] += 6
    held["markPrice"] = "96.5"
    account.side_effect = None
    account.return_value.update(totalMarginBalance="80.5", totalUnrealizedProfit="-3.5")
    with Guard(root, ex, ft) as g:
        if g.step() != "halt" or (root / ".writer").read_bytes(): pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(8))
def test_guard_sequence(fixture, monkeypatch, mode):
    root, ex, ft, now = fixture
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setenv("LIVE_GUARD", "1")
    _, stop = guard_position(ex, ft)
    duration = 0 if mode in (6, 7) else 30
    sent, start = [], now[0]
    ex.fapiPrivatePostOrder.side_effect = lambda row: sent.append((now[0]-start, row))
    with Guard(root, ex, ft) as g:
        if mode in (6, 7): g.lock()
        for t in range(0, duration+61, 6):
            now[0] = start + t
            if mode == 1 and t == 18 or mode == 2 and t == 0 or mode in (6, 7):
                ft.health.side_effect = ft.show_config.side_effect = ft.status.side_effect = TimeoutError
            if mode == 2 and t == 18:
                ft.health.side_effect = lambda: {"last_process_ts": now[0]}
                ft.show_config.side_effect = ft.status.side_effect = None
            ex.fapiPrivateGetOpenAlgoOrders.return_value = [stop] if mode == 7 else []
            if mode == 3:
                ex.fapiPrivateGetOpenOrders.return_value = [dict(symbol="ETHUSDT", orderId=8, type="MARKET",
                    side="SELL", reduceOnly=True, status="PARTIALLY_FILLED", origQty="0.7", executedQty="0.3")]
            if mode == 4:
                ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(stop, symbol="BTCUSDT", algoId=6), dict(stop, symbol="BTCUSDT", algoId=6, quantity="0.5")]
            if mode == 5:
                ex.fapiPrivateGetOpenAlgoOrders.return_value = [dict(stop, algoId=t+1, quantity="0.5")]
            assert g.step() == ("halt" if mode in (6, 7) else "hold")
        assert sent == [(t, g.close_only("ETHUSDT", "0.6" if mode == 3 else "1")) for t in (duration, duration+60)]


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("case", range(8))
def test_guard_price(fixture, short, case):
    root, ex, ft, now = fixture
    position, stop = guard_position(ex, ft, short)
    if case == 1: stop["triggerPrice"] = "105.01" if short else "94.99"
    if case == 2: position["markPrice"] = stop["triggerPrice"]
    if case == 3: position.pop("entryPrice")
    if case == 4: position.pop("markPrice")
    if case == 5: stop["triggerPrice"] = "101" if short else "99"
    if case == 6: position["markPrice"] = "106" if short else "94"
    if case == 7:
        position["markPrice"] = "90" if short else "110"
        stop["triggerPrice"] = "95" if short else "105"
    with Guard(root, ex, ft) as g:
        assert g.step() == ("ready" if case in (0, 5, 7) else "hold")
        assert bool((root / ".writer").read_bytes()) == (case in (0, 5, 7))


@pytest.mark.parametrize("case", range(18))
def test_guard_receipt(fixture, case):
    root, ex, ft, now = fixture
    guard_position(ex, ft)
    order = dict(pair="BTC/USDT:USDT", order_id="41", ft_order_side="buy", is_open=True, order_type="limit",
                 status="open", filled=0, amount=.02, remaining=.02, safe_price=100.01)
    trade = dict(pair=order["pair"], trade_id=2, amount=.02, is_short=False, orders=[order])
    ft.status.return_value.append(trade)
    receipt = dict(symbol="BTCUSDT", orderId=41, status="NEW", type="LIMIT", side="BUY", reduceOnly=False,
                   origQty="0.02", executedQty="0", price="100.0100")
    ex.fapiPrivateGetOpenOrders.return_value = [receipt]
    if case == 1: receipt.update(executedQty="0.01", status="PARTIALLY_FILLED")
    if case == 2: receipt.update(side="SELL")
    if case == 3: receipt.update(origQty="0.03")
    if case == 4: receipt.update(symbol="SOLUSDT")
    if case == 5: receipt.update(orderId=42)
    if case == 6: receipt.update(type="MARKET")
    if case == 7: receipt.pop("executedQty")
    if case == 8: order.update(filled=.01)
    if case == 9: order.update(ft_order_side="sell")
    if case == 10: trade["orders"].append(dict(order))
    if case == 11: ex.fapiPrivateGetOpenOrders.return_value.append(dict(receipt))
    if case == 12: order.update(pair="SOL/USDT:USDT")
    if case == 13: receipt.update(price="100.02")
    if case == 14: receipt.pop("price")
    if case == 15: order.pop("safe_price")
    if case == 16:
        order.update(safe_price=0)
        receipt.update(price="0")
    if case == 17: trade["orders"].append(dict(order, order_id="42", filled=.01, is_open=False))
    with Guard(root, ex, ft) as g:
        for _ in range(12):
            assert g.step() == ("ready" if case == 0 else "hold")
            assert bool((root / ".writer").read_bytes()) == (case == 0)
            now[0] += 6
        if not case: ft._post.assert_not_called()


@pytest.mark.parametrize("live,dry", [("1", False), ("1", True), ("0", False)])
def test_guard_inventory(fixture, monkeypatch, live, dry):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", live)
    ft.show_config.return_value.update(state="paused", dry_run=dry)
    orders = ex.fapiPrivateGetOpenOrders.return_value
    orders.extend([dict(symbol=s, orderId=i, status="NEW", type="LIMIT", side="BUY", reduceOnly=False)
                   for i, s in enumerate(("BTCUSDT", "ETHUSDT"), 1)])
    stops = ex.fapiPrivateGetOpenAlgoOrders.return_value
    stops.append(dict(symbol="SOLUSDT", algoId=3, reduceOnly=False, closePosition=False))
    ex.fapiPrivateDeleteOrder.side_effect = [TimeoutError, {}]
    with Guard(root, ex, ft) as g:
        g.lock()
        assert g.step() == "halt"
        if live == "1" and not dry:
            assert ex.fapiPrivateDeleteOrder.call_args_list == [call(dict(symbol=o["symbol"], orderId=o["orderId"])) for o in orders]
        orders.clear()
        for _ in range(11):
            now[0] += 6
            assert g.step() == "halt" and not (root / ".writer").read_bytes()
        if live == "1" and not dry:
            ex.fapiPrivateDeleteAlgoOrder.assert_called_once_with(dict(symbol="SOLUSDT", algoId=3))
        else: assert not ex.fapiPrivateDeleteOrder.called and not ex.fapiPrivateDeleteAlgoOrder.called
        stops.clear()
        now[0] += 6
        assert g.step() == "flat"


@pytest.mark.parametrize("case", range(5))
def test_guard_last_read(fixture, monkeypatch, case):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    _, stop = guard_position(ex, ft)
    ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    with Guard(root, ex, ft) as g:
        if case == 1: g.lock()
        wait = "halt" if case == 1 else "hold"
        if case == 4: ft.status.return_value.append(dict(pair="SOL/USDT:USDT", orders=[], amount=1, is_short=False))
        for _ in range(5):
            assert g.step() == wait
            now[0] += 6
        if case in (0, 1): ex.fapiPrivateGetOpenAlgoOrders.side_effect = [[], [stop]]
        if case == 2: ex.fapiPrivateV3GetPositionRisk.side_effect = [ex.fapiPrivateV3GetPositionRisk.return_value, []]
        if case == 3: ex.fapiPrivateGetOpenOrders.side_effect = [[], [dict(symbol="ETHUSDT", orderId=8,
            type="MARKET", side="SELL", reduceOnly=True, status="NEW", origQty="1", executedQty="0")]]
        assert g.step() == wait
        assert ex.fapiPrivatePostOrder.call_count == (case in (1, 4))


@pytest.mark.parametrize("case", range(5))
@pytest.mark.parametrize("tag", [*TAGS, "未登记"])
def test_guard_registered_price(fixture, monkeypatch, tag, case):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    register(monkeypatch, 合成=-.25)
    held, stop = guard_position(ex, ft, case in (2, 4))
    ft.status.return_value[0]["enter_tag"] = tag
    stop["triggerPrice"] = ("75", "74.99", "125", "75", "125.01")[case]
    fit = tag == "合成" and case in (0, 2, 3)
    with Guard(root, ex, ft) as g:
        assert g.step() == ("ready" if fit else "hold")
        ft.status.side_effect = TimeoutError
        if case == 3: held["entryPrice"] = "101"
        for _ in range(6):
            now[0] += 6
            assert g.step() == "hold"
        assert ex.fapiPrivatePostOrder.call_count == (case == 3 or not fit)


@pytest.mark.parametrize("source", ["show_config", "status"])
def test_guard_readback_events(fixture, monkeypatch, source):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    _, stop = guard_position(ex, ft)
    probe = getattr(ft, source)
    probe.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold" and not (root / ".writer").read_bytes()
        assert not list((root / "events").iterdir())
        ex.fapiPrivateGetOpenAlgoOrders.return_value.append(dict(stop, quantity="0.5"))
        now[0] += 6
        assert g.step() == "hold" and any("冲突" in p.read_text() for p in (root / "events").iterdir())
        now[0] += 30
        assert g.step() == "hold"
        ex.fapiPrivatePostOrder.assert_called_once_with(g.close_only("ETHUSDT", "1"))
        assert not any("交易库接管" in p.read_text() for p in (root / "events").iterdir())
        probe.side_effect = None
        ft.status.return_value = []
        ex.fapiPrivateGetOpenAlgoOrders.return_value = [stop]
        now[0] += 6
        assert g.step() == "hold" and any("交易库接管" in p.read_text() for p in (root / "events").iterdir())


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("case", range(8))
def test_guard_execution_prices(fixture, monkeypatch, short, case):
    from ccxt import TICK_SIZE
    from freqtrade.exchange.exchange_utils import price_to_precision
    from freqtrade.persistence import Trade
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    row, stop = guard_position(ex, ft, short)
    row.update(entryPrice="2499.996" if short else "2500.004", markPrice="2500")
    rate = price_to_precision(float(row["entryPrice"]), .01, TICK_SIZE)
    # 立即成交按原均价初挂，先回 open 则初挂按委托价。随后同样按交易库价格收紧。
    trade = Trade(amount=1, fee_open=0, is_short=short, price_precision=.01, precision_mode_price=TICK_SIZE, leverage=1, open_rate=rate)
    trade.adjust_stop_loss(float(row["entryPrice"]) if case in (5, 6) else rate, -.05, initial=True)
    trade.adjust_stop_loss(rate, -.05)
    stop["triggerPrice"] = str(trade.stop_loss)
    local = ft.status.return_value[0]
    local.update(open_rate=rate, price_precision=.01, precision_mode=TICK_SIZE, stop_loss_abs=trade.stop_loss)
    if case == 1: stop.update(triggerPrice="2625.01" if short else "2374.99")
    if case == 2: local.pop("price_precision")
    if case == 3: local.update(open_rate=rate + (1 if short else -1))
    if case == 6: stop.update(triggerPrice="2625" if short else "2375")
    if case == 7: local.pop("stop_loss_abs")
    with Guard(root, ex, ft) as g:
        for beat in range(7):
            if case == 4 and beat == 1: ft.status.side_effect = TimeoutError
            assert g.step() == ("ready" if case in (0, 5) or case == 4 and beat == 0 else "hold")
            now[0] += 6
        assert ex.fapiPrivatePostOrder.call_count == (case in (1, 2, 3, 6, 7))


@pytest.mark.parametrize("part", range(4))
def test_guard_order_readback(fixture, monkeypatch, part):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    guard_position(ex, ft)
    ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    flight = [dict(symbol="ETHUSDT",orderId=8,type="MARKET",side="SELL",reduceOnly=True,
                   status="PARTIALLY_FILLED",origQty="0.7",executedQty="0.3")]
    with Guard(root, ex, ft) as g:
        g.lock()
        ft.status.side_effect = TimeoutError
        ex.fapiPrivateGetOpenOrders.side_effect = [
            flight if part in (1, 3) else [], TimeoutError if part < 2 else flight if part == 2 else []]
        if part == 2: ex.fapiPrivateGetOpenAlgoOrders.side_effect = [[], TimeoutError]
        assert g.step() == "halt"
        ex.fapiPrivatePostOrder.assert_called_once_with(g.close_only("ETHUSDT", "0.6" if part else "1"))


@pytest.mark.parametrize("mode", range(3))
@pytest.mark.parametrize("quantity", ["0", "0.8"])
def test_guard_quantity_readback(fixture, monkeypatch, mode, quantity):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    row, _ = guard_position(ex, ft)
    ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    ex.fapiPrivateV3GetPositionRisk.return_value.insert(0, dict(row, positionAmt=quantity))
    if mode == 1: ft.status.return_value = []
    if mode == 2: ft.status.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        if mode == 2: g.lock()
        for _ in range(6):
            assert g.step() == ("halt" if mode == 2 else "hold")
            assert not (root / ".writer").read_bytes()
            now[0] += 6
        ex.fapiPrivatePostOrder.assert_called_once_with(g.close_only("ETHUSDT", "1"))


@pytest.mark.parametrize("code", [429, 418, 503])
def test_guard_exchange_response(fixture, monkeypatch, code):
    import ccxt
    from requests import Response
    root, _, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr(time, "sleep", lambda _: None)
    ft.status.side_effect = TimeoutError
    calls = []
    point = 4
    def reply(method, url, **kwargs):
        calls.append(method)
        out = Response()
        out.status_code = 200
        if len(calls) == point:  # 初读后再核时收到平台回执。
            out.status_code = code
            if code in (418, 429): out.headers["Retry-After"] = "12"
            value = dict(code=-1008 if code == 503 else -1003, msg="busy")
        elif "/positionRisk" in url: value = [dict(symbol="ETHUSDT", positionAmt="1")]
        elif method == "POST":
            assert "reduceOnly=true" in str(kwargs.get("data"))
            value = {}
        else: value = []
        out._content = json.dumps(value).encode()
        return out

    ex = ccxt.binanceusdm(dict(apiKey="k", secret="s", rateLimit=10))
    ex.session.request = reply
    with Guard(root, ex, ft) as g:
        g.lock()
        assert g.step() == "halt"
        if code == 503: assert calls == ["GET"] * point + ["POST"]
        else:
            now[0] += 11
            assert g.step() == "halt" and calls == ["GET"] * point
            now[0] += 1
            assert g.step() == "halt" and calls == ["GET"] * (point + 6) + ["POST"]


@pytest.mark.parametrize("lost,locked,protected", [(False, False, False), (True, False, False), (False, True, False), (True, True, True)])
@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("delta", [-6, 6])
def test_guard_intervals(fixture, monkeypatch, lost, locked, protected, repeat, delta):
    root, ex, ft, now = fixture
    start, due, sent = now[0], 0 if locked else 30, []
    change = due + 42 if repeat else 12
    # 每拍仍走 6 秒，系统钟从慢 1 秒校成慢 7 秒，或反过来。
    monkeypatch.setattr(time, "time", lambda: now[0] - 1 - max(delta, 0) + (delta if now[0] - start >= change else 0))
    monkeypatch.setenv("LIVE_GUARD", "1")
    guard_position(ex, ft)
    if not protected: ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    if lost: ft.health.side_effect = ft.show_config.side_effect = ft.status.side_effect = TimeoutError
    order = dict(symbol="ETHUSDT", orderId=8, type="MARKET", side="SELL", reduceOnly=True,
                 status="PARTIALLY_FILLED", origQty="0.7", executedQty="0.3")
    ex.fapiPrivateGetOpenOrders.return_value = [order]
    ex.fapiPrivatePostOrder.side_effect = lambda row: sent.append((now[0] - start, row))
    with Guard(root, ex, ft) as g:
        if locked: g.lock()
        for t in range(0, due + 127, 6):
            now[0] = start + t
            if t == due + 72:  # 上次补发的也在途，已够退出全部余仓。
                ex.fapiPrivateGetOpenOrders.return_value.append(dict(order, orderId=10, status="NEW", origQty="0.6", executedQty="0"))
            assert g.step() == ("halt" if locked else "hold")
        assert sent == [(t, g.close_only("ETHUSDT", "0.6")) for t in (due, due + 60)]


def test_astray_retries_after_clock_rollback(fixture, monkeypatch):
    # 第 90 秒系统钟回拨一小时。多余止损没撤成、账面数量仍偏大，两件都该每 60 秒重试。
    root, ex, ft, now = fixture
    start, cancelled, reloaded = now[0] + 3600, [], []
    monkeypatch.setattr(time, "time", lambda: now[0] - (3600 if now[0] - start >= 90 else 0))
    monkeypatch.setenv("LIVE_GUARD", "1")
    _, stop = guard_position(ex, ft)
    ft.status.return_value[0]["amount"] = 2
    ex.fapiPrivateGetOpenAlgoOrders.return_value.append(dict(stop, algoId=10))
    ex.fapiPrivateDeleteAlgoOrder.side_effect = lambda order: cancelled.append((now[0] - start, order["algoId"]))
    ft._post.side_effect = lambda path: reloaded.append((now[0] - start, path))
    with Guard(root, ex, ft) as g:
        for t in range(0, 181, 6):
            now[0] = start + t
            assert g.step() == "hold"
    assert cancelled == [(t, 10) for t in (60, 120, 180)]
    assert reloaded == [(t, "trades/1/reload") for t in (60, 120, 180)]


@pytest.mark.parametrize("mode", range(10))
def test_guard_record_link(fixture, mode):
    root, ex, ft, now = fixture
    guard_position(ex, ft)
    balance = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        if g.step() != "ready": pytest.fail("初始状态不符", pytrace=False)
        def replace(src, dst, original=os.replace):
            if dst == g.tip:
                if mode == 6: original(src, dst)
                raise OSError(errno.ENOSPC, "满")
            original(src, dst)
        values = {0: ("125",), 2: ("110", "125", "115"), 3: ("125",), 5: ("110", "88")}.get(mode, ("110", "125"))
        with patch("os.replace", replace):
            for amount in values:
                now[0] += 6
                balance["totalMarginBalance"] = amount
                if g.step() != ("halt" if amount == "88" else "hold") or (root / ".writer").read_bytes():
                    pytest.fail("周期核对不符", pytrace=False)
        if mode in (3, 7, 8):
            if mode != 3:
                _, state, _, parent = halt.snapshot(g.journal)
                other = halt.entry(dict(state["nav"], peak="2"), state["sequence"]-1, parent)
                halt.put(g.journal, halt.encode(other) + b"\n")
            g.tip.write_text("0"*64)
    now[0] += 6
    balance["totalMarginBalance"] = "101" if mode in (4, 7) else "100"
    with Guard(root, ex, ft) as g:
        if mode == 9:
            balance["totalMarginBalance"] = "150"
            with patch.object(halt, "snapshot", side_effect=PermissionError):
                if g.step() != "hold": pytest.fail("周期核对不符", pytrace=False)
            now[0] += 6
            balance["totalMarginBalance"] = "120"
        result = g.step()
        if mode in (3, 7):
            if result != "hold" or ft.forceexit.called or not (root / "continuity").exists():
                pytest.fail("记录核对不符", pytrace=False)
        elif mode == 4:
            if result != "ready" or ft.forceexit.called or halt.snapshot(g.journal)[1]["nav"]["peak"] != "5/4":
                pytest.fail("记录核对不符", pytrace=False)
        elif result != "halt" or not (root / "halt").exists() or not ft.forceexit.called:
            pytest.fail("记录核对不符", pytrace=False)
        if bool((root / ".writer").read_bytes()) != (mode == 4): pytest.fail("周期核对不符", pytrace=False)


@pytest.mark.parametrize("case", ["恢复", "已平", "未恢复", "已有更高峰"])
def test_peak_saved_after_halt(fixture, case):
    # 先到 1.25，回落两成时仍写不进盘。先撤平，能写时只补同代附档，不再靠账户读数。
    from ops.backup import attachment
    root, ex, ft, now = fixture
    guard_position(ex, ft)
    line, marker = root / ".line", root / "halt"
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        before = g.journal.read_bytes(), g.tip.read_bytes()
        with patch("os.replace", side_effect=OSError(errno.ENOSPC, "满")):
            for amount, want in (("125", "hold"), ("100", "halt")):
                now[0] += 6
                ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = amount
                assert g.step() == want and not (root / ".writer").read_bytes()
        assert marker.samefile(g.tip) and ft.forceexit.call_count == 1 and not line.exists()
        nav, seq, digest = g.watched
        assert nav["locked"] and nav["peak"] == "5/4"
        if case == "已有更高峰":
            saved = halt.encode(halt.entry(dict(nav, peak="3/2"), seq, digest)) + b"\n"
            line.write_bytes(saved)
        if case == "已平":
            ft.show_config.return_value["state"] = "paused"
            for method in (ft.status, ex.fapiPrivateV3GetPositionRisk, ex.fapiPrivateGetOpenAlgoOrders): method.return_value = []
        ex.fapiPrivateV2GetAccount.side_effect = TimeoutError
        now[0] += 6
        with patch("os.replace", side_effect=PermissionError if case == "未恢复" else os.replace):
            assert g.step() == ("flat" if case == "已平" else "halt")
        assert ft.forceexit.call_count == (1 if case == "已平" else 2)
        assert marker.samefile(g.tip) and (g.journal.read_bytes(), g.tip.read_bytes()) == before
        if case == "未恢复":
            assert not line.exists()
            return
        if case == "已有更高峰": assert line.read_bytes() == saved
        peer = root / "peer"
        peer.mkdir()
        attachment(root, peer)
        assert (peer / ".line").read_bytes() == line.read_bytes()
    now[0] += 6
    with Guard(root, ex, ft) as restarted:
        assert restarted.step() == ("flat" if case == "已平" else "halt")
        expected = dict(nav, peak="3/2") if case == "已有更高峰" else nav
        assert restarted.attachment() == (json.loads(halt.encode(expected)), seq, digest)
        assert ex.fapiPrivateV2GetAccount.call_count == 5 and not (root / ".writer").read_bytes()


@pytest.mark.parametrize("mode", range(5))
def test_guard_balance_followup(fixture, mode):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount
    rows = [dict(asset="USDT", incomeType=PNL, tranId=1, time=101000, income="-16")]
    ex.fapiPrivateGetIncome.return_value = rows
    account.return_value.update(totalMarginBalance="84", totalWalletBalance="84")
    with Guard(root, ex, ft) as g:
        held, stop = guard_position(ex, ft)
        other = dict(held, symbol="BTCUSDT")
        account.return_value["positions"] = [held, other]
        ex.fapiPrivateV3GetPositionRisk.return_value = [held, other]
        ft.status.return_value.append(dict(ft.status.return_value[0], pair="BTC/USDT:USDT", trade_id=2,
                                           orders=[dict(order_id="10", is_open=True)]))
        ex.fapiPrivateGetOpenAlgoOrders.return_value.append(dict(stop, symbol="BTCUSDT", algoId=10))
        if g.step() != "ready": pytest.fail("核对未通过", pytrace=False)
        now[0] += 6
        held, _ = guard_position(ex, ft)
        held["markPrice"] = "95.5"
        rows.append(dict(asset="USDT", incomeType=PNL, tranId=2, time=107000, income="-0.2" if mode else "4.8"))
        if not mode:
            rows.append(dict(asset="USDT", incomeType="TRANSFER", tranId=3, time=108000, income="-5"))
        ex.fapiPrivateGetIncome.side_effect = [TimeoutError, rows, rows]
        account.return_value.update(totalWalletBalance="83.8", totalUnrealizedProfit="-4.5", totalMarginBalance="79.3")
        account.side_effect = [account.return_value, dict(account.return_value, totalMarginBalance="0")]
        if mode >= 2:
            held["markPrice"] = "95.9"
            ex.fapiPrivateGetIncome.side_effect = [TimeoutError, TimeoutError]
            first = dict(account.return_value, totalWalletBalance="84", totalUnrealizedProfit="-4.1",
                         totalMarginBalance="79.9", positions=[])
            account.side_effect = [first, dict(first, positions=[held] if mode != 4 else [],
                                               totalMarginBalance="79.9" if mode == 2 else "0")]
        locked = mode in (1, 4)
        if (g.step() != ("halt" if locked else "hold") or (root / ".writer").read_bytes()
                or (root / "halt").exists() != locked or ft.forceexit.called != locked):
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(4))
def test_guard_readback(fixture, mode):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    marker = root / "halt"
    if mode in (1, 2):
        ft.show_config.return_value["state"] = "paused"
        account["totalMarginBalance"] = "80"
        with Guard(root, ex, ft) as g:
            assert g.step() == "flat"
        if mode == 2:
            marker.unlink()
    stat = halt.Path.stat

    def read(path, *args, **kwargs):
        if path == marker:
            raise OSError(errno.EIO, "read")
        return stat(path, *args, **kwargs)

    with Guard(root, ex, ft) as g:
        if mode == 0 and g.step() != "ready":
            pytest.fail("核对未通过", pytrace=False)
        if mode == 3:
            ft.show_config.return_value["state"] = "paused"
            account["totalMarginBalance"] = "80"
        now[0] += 6
        if mode:
            ft.status.side_effect = [[dict(trade_id=1)], []]
        with patch.object(halt.Path, "stat", read):
            state = g.step()
        if (state != ("flat" if mode else "hold") or ft.forceexit.call_count != int(bool(mode))
                or (root / ".writer").read_bytes() or (mode == 2 and marker.exists())):
            pytest.fail("核对未通过", pytrace=False)
        if not mode:
            now[0] += 6
            assert g.step() == "ready"
    if mode == 3:
        now[0] += 6
        account["totalMarginBalance"] = "100"
        ft.status.side_effect = None
        with Guard(root, ex, ft) as g:
            if g.step() != "flat" or (root / ".writer").read_bytes():
                pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(2))
def test_guard_recovery_order(fixture, mode):
    root, ex, ft, now = fixture
    guard_position(ex, ft)
    account = ex.fapiPrivateV2GetAccount.return_value
    def check(g, want):
        now[0] += 6
        if g.step() != want or bool((root / ".writer").read_bytes()) != (want == "ready"):
            pytest.fail("守护回读不符", pytrace=False)
    with Guard(root, ex, ft) as g:
        check(g, "ready")
        if mode: (root / "continuity").touch()
        saved = g.journal.read_bytes(), g.tip.read_bytes()
        account["totalMarginBalance"] = "125"
        with patch("os.fsync", side_effect=OSError(errno.ENOSPC, "满")):
            check(g, "hold")
        with patch.object(ex, "fapiPrivateV2GetAccount", side_effect=TimeoutError):
            check(g, "hold")
        if saved != (g.journal.read_bytes(), g.tip.read_bytes()) or ft.forceexit.called:
            pytest.fail("恢复核对不符", pytrace=False)
    account["totalMarginBalance"] = "100"
    with Guard(root, ex, ft) as g:
        check(g, "halt")
        if not (root / "halt").exists() or ft.forceexit.call_count != 1:
            pytest.fail("退出回读不符", pytrace=False)


@pytest.mark.parametrize("mode", range(8))
def test_guard_balance_sequence_review(fixture, mode):
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount
    with Guard(root, ex, ft) as g:
        held, _ = guard_position(ex, ft)
        if g.step() != "ready": pytest.fail("核对未通过", pytrace=False)
        now[0] += 6
        def balance(zero, price):
            return dict(account.return_value, totalWalletBalance="105", totalMarginBalance="0" if zero else str(price + 5),
                        totalUnrealizedProfit=str(price - 100), positions=[dict(held, markPrice=str(price))])
        price = 79.5 if mode == 4 else 79
        account.side_effect = [balance(mode in (1, 3), price), balance(mode in (2, 3), 78 if mode == 5 else price)]
        rows = [dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=108000, income="5")]
        if mode == 6: rows.extend(dict(rows[0], tranId=i, income=str(v)) for i, v in ((2, 1), (3, -1)))
        ex.fapiPrivateGetIncome.side_effect = [TimeoutError, TimeoutError if mode == 7 else rows, rows]
        locked = mode < 4
        if (g.step() != ("halt" if locked else "hold") or (root / ".writer").read_bytes()
                or (root / "halt").exists() != locked or ft.forceexit.called != locked):
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("cycles", range(1, 7))
@pytest.mark.parametrize("value", ["100", "101"])
def test_guard_history_resume(fixture, cycles, value):
    import stat
    root, ex, ft, now = fixture
    guard_position(ex, ft)
    account = ex.fapiPrivateV2GetAccount.return_value
    def sync(fd, original=os.fsync):
        if stat.S_ISDIR(os.fstat(fd).st_mode): raise OSError(errno.EIO, "同步")
        original(fd)
    with Guard(root, ex, ft) as guard:
        if guard.step() != "ready": pytest.fail("初始状态不符", pytrace=False)
        with patch("os.fsync", sync):
            for _ in range(cycles):
                now[0] += 6
                if guard.step() != "hold" or (root / ".writer").read_bytes():
                    pytest.fail("周期核对不符", pytrace=False)
        now[0] += 6
        account["totalMarginBalance"] = "125"
        guard.step()
    now[0] += 6
    account["totalMarginBalance"] = value
    with Guard(root, ex, ft) as guard:
        stop = value == "100"
        result = guard.step()
        if (result != ("halt" if stop else "ready") or ft.forceexit.call_count != int(stop)
                or (root / "halt").exists() != stop or bool((root / ".writer").read_bytes()) == stop
                or (root / "continuity").exists() or halt.snapshot(guard.journal)[1]["nav"]["peak"] != "5/4"):
            pytest.fail("周期核对不符", pytrace=False)


@pytest.mark.parametrize("flow,quote,last,units", [
    (-50, 150, 75, "200/3"), (-50, 150, 80, "200/3"), (-50, 150, 81, "200/3"),
    (50, 100, 119, "150"), (50, 100, 120, "150"), (50, 100, 121, "150"),
])
def test_guard_accounting_sequence(fixture, flow, quote, last, units):
    root, ex, ft, now = fixture
    balance = ex.fapiPrivateV2GetAccount.return_value
    balance.update(totalWalletBalance=str(100 + flow), totalMarginBalance=str(quote + flow))
    ex.fapiPrivateGetIncome.return_value = [dict(incomeType="TRANSFER", asset="USDT", tranId=1, time=105000, income=str(flow))]
    def save(path, data, write=halt.put):
        if path.name == "journal.ndjson": raise OSError(errno.ENOSPC, "满")
        write(path, data)
    with Guard(root, ex, ft) as g, patch.object(halt, "put", save):
        if g.step() != "hold": pytest.fail("核对未通过", pytrace=False)
    balance["totalMarginBalance"] = str(last)
    now[0] += 6
    with Guard(root, ex, ft) as g:
        g.step()
        book = halt.snapshot(g.journal)[1]["nav"]
        locked = 5 * last <= 4 * halt.F(units) * halt.F(quote, 100)
        if (book["shares"] != units or book["locked"] != locked or (root / "halt").exists() != locked
                or halt.F(book["value"]) * halt.F(units) != last or halt.F(book["peak"]) != halt.F(quote, 100)):
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("cycle", [0, 1, 2, 3])
@pytest.mark.parametrize("flow,series", [(-90, ("10", "12.9", "12.9")), (100, ("190", "250", "200"))])
def test_accounting_history(fixture, cycle, flow, series):
    root, ex, ft, now = fixture
    balance = ex.fapiPrivateV2GetAccount.return_value
    balance["totalWalletBalance"] = str(100 + flow)
    ex.fapiPrivateGetIncome.return_value = [
        dict(incomeType="TRANSFER", asset="USDT", tranId=1, time=105000, income=str(flow))]
    ft.status.return_value = [{"trade_id": 1}]

    def save(path, data, write=halt.put):
        if cycle == 1 or path.name == "journal.ndjson":
            raise OSError(errno.ENOSPC, "满")
        write(path, data)

    if cycle == 3:
        series = (*series[:2], series[1], series[1], series[2])
    guard = Guard(root, ex, ft).__enter__()
    try:
        with patch.object(halt, "put", save):
            for i, equity in enumerate(series):
                if cycle >= 2 and i:
                    guard.__exit__()
                    guard = Guard(root, ex, ft).__enter__()
                balance["totalMarginBalance"] = equity
                locked = flow > 0 and i == len(series) - 1
                status = guard.step()
                nav = guard.watched[0]
                if (status != ("halt" if locked else "hold") or ft.forceexit.called != locked
                        or (root / "halt").exists() != locked or (root / ".writer").read_bytes()
                        or nav["shares"] != ("10" if flow < 0 else "1900/9")
                        or halt.F(nav["value"]) * halt.F(nav["shares"]) != halt.F(equity)):
                    pytest.fail("核对未通过", pytrace=False)
                now[0] += 6
    finally:
        guard.__exit__()


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("flow,kind,moved,last", [
    (-90, "FUNDING_FEE", "-0.01", "12.89"), (-90, "REALIZED_PNL", "2.9", "12.9"),
    (-90, "TRANSFER", "1", "13.9"), (100, "FUNDING_FEE", "-0.01", "200"),
    (100, "REALIZED_PNL", "0", "200")])
def test_guard_sequence_end(fixture, restart, flow, kind, moved, last):
    root, ex, ft, now = fixture
    held, _ = guard_position(ex, ft)
    balance = ex.fapiPrivateV2GetAccount.return_value
    rows = ex.fapiPrivateGetIncome.return_value

    def save(path, data, write=halt.put):
        if path.name == "journal.ndjson":
            raise OSError(errno.ENOSPC, "满")
        write(path, data)

    guard = Guard(root, ex, ft).__enter__()
    try:
        guard.step()
        for i, value in enumerate(("10", "12.9", last) if flow < 0 else ("190", "250", last)):
            now[0] += 6
            if i and restart:
                guard.__exit__()
                guard = Guard(root, ex, ft).__enter__()
            if i != 1:
                rows.append(dict(asset="USDT", incomeType=kind if i else "TRANSFER", tranId=i+1,
                                 time=now[0]*1000-3000, income=moved if i else str(flow)))
            wallet = 100 + flow + (float(moved) if i == 2 else 0)
            if i == 2 and kind == "REALIZED_PNL":
                balance["positions"] = []
                ft.status.return_value = ex.fapiPrivateV3GetPositionRisk.return_value = []
                ex.fapiPrivateGetOpenAlgoOrders.return_value = []
            held["markPrice"] = str(100 + float(value) - wallet)
            balance.update(totalMarginBalance=value, totalWalletBalance=str(wallet))
            with patch.object(halt, "put", save if i < 2 else halt.put):
                guard.step()
            if (root / "halt").exists() != (i == 2 and flow > 0):
                pytest.fail("核对未通过", pytrace=False)
        book = halt.snapshot(guard.journal)[1]["nav"]
        if book["shares"] != ("1900/9" if flow > 0 else "1390/129" if kind == "TRANSFER" else "10"):
            pytest.fail("核对未通过", pytrace=False)
    finally:
        guard.__exit__()


@pytest.mark.parametrize("case,values,flow,at,stop", [
    (0, (120, 100, 98, 9.8, 13, 12.3), -88.2, 3, None),
    (1, (90, 195, 200, 161), 100, 1, 3),
    (2, (150, 15.5, 15.5, 15.5), -130, 1, None),
    (3, (150, 100, 78, 76), -100, 1, 2),
    (4, (150, 149.98, 149.98, 149.98), 0, 1, None),
])
def test_guard_accounting_clock(fixture, case, values, flow, at, stop):
    root, ex, ft, now = fixture
    held, _ = guard_position(ex, ft)
    balance = ex.fapiPrivateV2GetAccount.return_value
    rows = ex.fapiPrivateGetIncome.return_value
    wallet = 100

    def save(path, data, write=halt.put):
        if path.name == "journal.ndjson":
            raise OSError(errno.ENOSPC, "满")
        write(path, data)

    with Guard(root, ex, ft) as guard:
        guard.step()
    for i, value in enumerate(values):
        now[0] += 7201 if case == 4 and i == 2 else 6
        if i == 0 and case >= 2:
            wallet += 50
            rows.append(dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=now[0]*1000-3000, income="50"))
        if i == at:
            wallet = wallet + flow if flow else value
            stamp = now[0]*1000-3000
        if flow and i == at + (case >= 2):
            rows.append(dict(asset="USDT", incomeType="TRANSFER", tranId=2, time=stamp, income=str(flow)))
        balance.update(totalWalletBalance=str(wallet), totalMarginBalance=str(value))
        held["markPrice"] = str(100 + value - wallet)
        fail = (i >= 2 if case == 0 else True) if case < 2 else i == 0
        with Guard(root, ex, ft) as guard, patch.object(halt, "put", save if fail else halt.put):
            state = guard.step()
        if ((root / "halt").exists() != (stop is not None and i >= stop)
                or case == 4 and i == 3 and state != "ready"):
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("failures,flow,extra,values,units,peak,stop", [
    (("journal.ndjson",), -90, 0, (10, 12.9, 12.9, 12.9, 12.9), "10", "129/100", False),
    ((".line",), -90, 0, (10, 12.9, 12.9, 12.9, 12.9), "10", "129/100", False),
    ((".line",), -90, 1, (10, 12.9, 13.9, 13.9, 13.9), "1390/129", "129/100", False),
    ((), -90, 0.02, (10, 12.9, 12.92, 12.92, 12.92, 12.92), "1292/129", "129/100", False),
    ((".line",), -90, 0, (10, 12.9, 15, 12), "10", "3/2", True),
    ((".line",), 100, 0, (190, 250, 250, 201), "1900/9", "45/38", False),
    ((".line",), -90, 1, (10, 12.9, 13.9, 11.13), "1390/129", "129/100", False),
    ((), 0, 0.02, (100, 129, 129.02, 129.02, 129.02, 129.02), "12902/129", "129/100", False),
    ((".line", ".line"), -90, 1, (10, 12.9, 13.9, 12, 11.13), "1390/129", "129/100", False),
    (("both",), -90, 0, (10, 12.9, 15, 12), "10", "3/2", True),
    ((".line", "account"), -90, 0, (10, 12.9, 12.9, 12.9, 12.9), "10", "129/100", False),
    ((".line",), -90, 0, (10, 12.9, 10.32, 12.9), "10", "129/100", True),
    ((".line",), -90, 0, (10, 12.9, 10.33, 12.9), "10", "129/100", False),
], ids=range(13))
def test_guard_accounting_restart(fixture, failures, flow, extra, values, units, peak, stop):
    root, ex, ft, now = fixture
    held, _ = guard_position(ex, ft)
    account = ex.fapiPrivateV2GetAccount.return_value
    writes = 2 if failures else len(values) - 1
    with Guard(root, ex, ft) as guard:
        if guard.step() != "ready": pytest.fail("初始状态不符", pytrace=False)
    rows = ex.fapiPrivateGetIncome.return_value
    if flow:
        rows.append(dict(asset="USDT", incomeType="TRANSFER", time=now[0]*1000+1000, tranId=1, income=str(flow)))

    def save(path, data, write=halt.put):
        if path.name == "journal.ndjson" and i < writes:
            raise OSError(errno.ENOSPC, "满")
        write(path, data)

    def read(path, snapshot=halt.snapshot):
        if source in (path.name, "both"):
            raise PermissionError
        return snapshot(path)

    def check(nav, value):
        if (nav["shares"] != units or nav["peak"] != peak or nav["locked"] != stop
                or halt.F(nav["value"]) * halt.F(units) != halt.F(str(value))):
            pytest.fail("记录核对不符", pytrace=False)

    guard = Guard(root, ex, ft).__enter__()
    try:
        for i, value in enumerate(values):
            now[0] += 7201 if not failures and i == 3 else 6
            source = failures[i-2] if 2 <= i < 2 + len(failures) else None
            ex.fapiPrivateV2GetAccount.side_effect = TimeoutError if source == "account" else None
            wallet = 100 + flow + (extra if i >= 2 else 0)
            held["markPrice"] = str(100 + value - wallet)
            account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(value))
            if i == 2:
                if failures and extra:
                    rows.append(dict(asset="USDT", incomeType="TRANSFER", time=now[0]*1000-1000, tranId=2, income=str(extra)))
                guard.__exit__()
                guard = Guard(root, ex, ft).__enter__()
            locked = stop and i == len(values) - 1
            want = "hold" if i < writes or source else "halt" if locked else "ready"
            with patch.object(halt, "put", save), patch.object(halt, "snapshot", read):
                if (guard.step() != want or ft.forceexit.called != locked or (root / "halt").exists() != locked
                        or bool((root / ".writer").read_bytes()) != (want == "ready")):
                    pytest.fail("核对未通过", pytrace=False)
            if not failures and i == writes - 1: check(halt.snapshot(root / ".line")[1]["nav"], value)
    finally:
        guard.__exit__()
    if stop and values[-2] < values[-1]:
        check(guard.watched[0], values[-2])
    else:
        check(halt.snapshot(root / "journal.ndjson")[1]["nav"], values[-1])


@pytest.mark.parametrize("kind,at,amount,values,stop", [
    ("FUNDING_FEE", 2, -1, (110, 125, 110, 99.9), True),
    ("FUNDING_FEE", 0, -1, (110, 125, 99.9), True),
    ("both", 0, 0, (110, 125, 110, 99.9), True),
    ("REALIZED_PNL", 2, 1, (110, 125, 110, 99.9), True),
    ("TRANSFER", 2, -5, (110, 125, 120, 95.9), True),
    ("timeout", 1, 0, (110, 125, 99.9), True),
    ("TRANSFER", 2, -50, (120, 100, 50, 50), False),
    ("both", 0, -90, (10, 12.5, 11, 9.99), True),
    ("out", 1, -80, (90, 10, 10), False),
    ("out", 1, -80, (90, 10, 8), True),
    ("out", 1, -60, (90, 19), True),
    ("FUNDING_FEE", 2, -1, (110, 115, 124, 99.9), True),
    ("both_timeout", 2, 0, (110, 125, 110, 99.9), True),
    ("TRANSFER", 2, -70, (98, 125, 39, 39), False),
    ("TRANSFER", 1, 80, (87, 234, 203.4), False),
    ("both_rebound", 0, 0, (124, 95, 119, 115), True),
    ("deposit_timeout", 0, 110, (218.4, 252, 191.1), True),
    ("both_rebound", 0, 0, (124, 95, 115), True),
    ("fee_timeout", 0, -1, (100.98, 126.72, 103.95, 100.98, 98.01), False),
    ("both_late", 0, 110, (222.6, 245.7, 197.4, 222.6, 264.6), False),
    ("both_rebound_timeout", 2, -50, (112, 86, 58.5, 49.5), True),
    ("both_late", 1, -90, (122, 10.6, 11.2), False),
    ("both_late", 1, -70, (114, 29.4, 33.3, 38.7), False),
    ("both_late", 1, -90, (122, 10.6, 10.28), True),
    ("deposit_fee", 1, 12, (100, 137.4, 107.4), True),
    ("deposit_fee", 1, 80, (96, 234, 189), False),
    ("deposit_fee", 1, 80, (125, 265, 210), True),
    ("deposit_fee", 2, 12, (100, 100, 137.4, 107.4), True),
], ids=range(28))
def test_guard_observation_resume(fixture, kind, at, amount, values, stop):
    # 对照同样的账户和流水。重启前一拍只写附档，重启后到末拍才读通。
    root, ex, ft, now = fixture
    account = ex.fapiPrivateV2GetAccount.return_value
    clean = root / "clean"
    rebound = kind.startswith("both_rebound")
    deposit = 0
    if kind == "deposit_fee":
        deposit, kind, amount = amount, "FUNDING_FEE", -0.1
    now[0] = 100
    with Guard(clean, ex, ft) as guard:
        assert guard.step(init=True) == "initialized"

    def run(path):
        held, order = guard_position(ex, ft)
        if kind == "out":
            held["positionAmt"] = order["quantity"] = "5"
            ft.status.return_value[0]["amount"] = 5
        ft.forceexit.reset_mock()
        account.update(totalWalletBalance="100", totalMarginBalance="100")
        rows = ex.fapiPrivateGetIncome.return_value = []
        now[0] = 106

        def save(p, data, write=halt.put):
            if p.name == "journal.ndjson": raise OSError(errno.ENOSPC, "满")
            write(p, data)

        def read(p, snapshot=halt.snapshot):
            if p.name == ".line" or (p.name == "journal.ndjson" and kind.startswith("both") and i == 1):
                raise PermissionError
            return snapshot(p)

        def step(g, i):
            now[0] += 6
            wallet = 100 + (amount if i >= at else 0)
            if deposit and i >= at:
                wallet += deposit
                if i == at:
                    rows.append(dict(asset="USDT", incomeType="TRANSFER", tranId=2, time=now[0]*1000-4000, income=str(deposit)))
            if kind == "REALIZED_PNL" and i == at:
                held["positionAmt"] = order["quantity"] = "0.5"
                ft.status.return_value[0]["amount"] = 0.5
            held["markPrice"] = str(100 + (values[i] - wallet) / float(held["positionAmt"]))
            account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(values[i]))
            income = {"fee_timeout": "FUNDING_FEE", "both_late": "TRANSFER"}.get(kind, kind)
            late = income in ("FUNDING_FEE", "REALIZED_PNL", "TRANSFER")
            if amount and i == at + late:
                rows.append(dict(asset="USDT", incomeType=income if late else "TRANSFER", tranId=1,
                                 time=now[0]*1000-3000-6000*late, income=str(amount)))
            timeout = kind.endswith("timeout") and i == max(1, at)
            ex.fapiPrivateGetIncome.side_effect = TimeoutError if timeout else None
            return g.step()

        with Guard(path, ex, ft) as guard:
            assert guard.step() == "ready"
            with patch.object(halt, "put", save if path == root else halt.put):
                state = step(guard, 0)
            if path == root and (state != "hold" or (path / ".writer").read_bytes()):
                pytest.fail("核对未通过", pytrace=False)
        with Guard(path, ex, ft) as guard:
            for i in range(1, len(values)):
                blocked = path == root and (i == 1 or i < len(values)-1)
                with patch.object(halt, "snapshot", read if blocked else halt.snapshot):
                    state = step(guard, i)
                if deposit == 12 and i == at:
                    nav = guard.watched[0]
                    if state != "hold" or nav["sure"] or nav["shares"] != "112" or nav["peak"] != "275/224":
                        pytest.fail("周期核对不符", pytrace=False)
                if path == clean and rebound and i == 1: break
                if blocked and i < len(values)-1 and (state != "hold" or (path / ".writer").read_bytes()):
                    pytest.fail("周期核对不符", pytrace=False)
            result = state, ft.forceexit.call_count, (path / "halt").exists(), bool((path / ".writer").read_bytes())
            if len(values) == 2: return result  # 断读当拍已经停，主账没有续写。
            # 恢复后才查明前面已到线，取守护当拍追认的记录和盘好的触线拍比。
            nav = guard.watched[0] if path == root and rebound else halt.snapshot(guard.journal)[1]["nav"]
            if deposit == 12 and nav["peak"] != "275/224":
                pytest.fail("接续记录不符", pytrace=False)
            return (*result, nav["peak"], nav["shares"], nav["value"], nav["locked"])

    expected = run(clean)
    if expected[:4] != ("halt" if stop else "ready", int(stop), stop, not stop) or run(root) != expected:
        pytest.fail("接续记录不符", pytrace=False)


def settlement_positions(ex, ft, saved):
    account = ex.fapiPrivateV2GetAccount.return_value
    held, stop = guard_position(ex, ft)
    other = dict(held, symbol="BTCUSDT")
    account["positions"].append(other)
    ex.fapiPrivateV3GetPositionRisk.return_value.append(other)
    ft.status.return_value.append(dict(ft.status.return_value[0], pair="BTC/USDT:USDT", trade_id=2,
                                       orders=[dict(order_id="10", is_open=True)]))
    ex.fapiPrivateGetOpenAlgoOrders.return_value.append(dict(stop, symbol="BTCUSDT", algoId=10))
    held["positionAmt"] = stop["quantity"] = "10"
    ft.status.return_value[0]["amount"] = 10

    def save(path, data, write=halt.put):
        if not saved and path.name == "journal.ndjson": raise OSError(errno.ENOSPC, "满")
        write(path, data)

    def read(path, snapshot=halt.snapshot):
        if path.name == ".line": raise PermissionError
        return snapshot(path)

    return held, other, save, read


def prepare_settlement(fixture, saved):
    root, ex, ft, now = fixture
    held, other, save, read = settlement_positions(ex, ft, saved)
    with Guard(root, ex, ft) as guard:
        assert guard.step() == "ready"
        now[0] += 6
        with patch.object(halt, "put", save):
            assert guard.step() == ("ready" if saved else "hold")
    return held, other, read


def close_second_position(ex, ft):
    for records in (ex.fapiPrivateV2GetAccount.return_value["positions"], ex.fapiPrivateV3GetPositionRisk.return_value,
                    ft.status.return_value, ex.fapiPrivateGetOpenAlgoOrders.return_value):
        records.pop()


def prepare_settlement_restart(fixture, *, close, equity, wallet):
    root, ex, ft, now = fixture
    held, _, save, read = settlement_positions(ex, ft, saved=False)
    account = ex.fapiPrivateV2GetAccount.return_value

    def step(guard, equity, wallet):
        now[0] += 6
        account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(equity))
        held["markPrice"] = str(round(100 + (equity - wallet) / 10, 3))
        return guard.step()

    with Guard(root, ex, ft) as guard:
        assert guard.step() == "ready"
        assert step(guard, 125, 100) == "ready"
        if close: close_second_position(ex, ft)
        with patch.object(halt, "put", save):
            assert step(guard, equity, wallet) == "hold"
        assert halt.snapshot(root / ".line")[1]["nav"]["peak"] == "5/4"
    return step, read


@pytest.mark.parametrize("withdrawal,drawdown,early", [
    (w, d, False) for w in (12, 30, 45, 60) for d in (19, 20, 22, 25, 30)
] + [(60, 30, True)])
def test_guard_resume_withdrawal_at_restart(fixture, withdrawal, drawdown, early):
    root, ex, ft, now = fixture
    if early:  # 先转出，重启时才平仓，转出回执恰好核平附档的在途款。
        step, read = prepare_settlement_restart(fixture, close=False, equity=102-withdrawal, wallet=100-withdrawal)
        close_second_position(ex, ft)
    else:
        step, read = prepare_settlement_restart(fixture, close=True, equity=102, wallet=100.9)
    rows = ex.fapiPrivateGetIncome.return_value

    # 重启首拍收到转出回执，下一拍补齐平仓流水。两拍间没有划转，份额不变。
    stamp = now[0]*1000
    moved, closed = (stamp-3000, stamp+3000) if early else (stamp+3000, stamp-3000)
    rows.append(dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=moved, income=str(-withdrawal)))
    equity, wallet = 125 - withdrawal, round(100.9 - withdrawal, 1)
    units = str(equity / halt.F("1.25"))
    with Guard(root, ex, ft) as guard:
        with patch.object(halt, "snapshot", read):
            assert step(guard, equity, wallet) == "hold" and not (root / ".writer").read_bytes()
            nav = guard.watched[0]
            assert not nav["sure"] and nav["shares"] == units and nav["value"] == "5/4"
        rows.extend([dict(asset="USDT", incomeType=PNL, tranId=2, time=closed, income="1"),
                     dict(asset="USDT", incomeType=COST, tranId=3, time=closed+100, income="-0.1")])
        locked = drawdown >= 20
        assert step(guard, equity * (100 - drawdown) / 100, wallet) == ("halt" if locked else "ready")
        nav = halt.snapshot(guard.journal)[1]["nav"]
        assert nav["locked"] == locked and nav["peak"] == "5/4" and nav["shares"] == units
        assert halt.F(nav["value"]) == halt.F("1.25") * halt.F(100 - drawdown, 100)
        assert (root / "halt").exists() == locked and bool((root / ".writer").read_bytes()) != locked
        assert ft.forceexit.call_args_list == [call("1", ordertype="market")] * locked


def test_guard_resume_late_withdrawal_at_restart(fixture):
    root, ex, ft, now = fixture
    step, read = prepare_settlement_restart(fixture, close=False, equity=115, wallet=90)
    rows = ex.fapiPrivateGetIncome.return_value
    stamp = now[0]*1000
    # 转出回执晚于下一笔转入，恢复时两笔划转和平仓流水才齐。
    with Guard(root, ex, ft) as guard:
        close_second_position(ex, ft)
        rows.append(dict(asset="USDT", incomeType="TRANSFER", tranId=4, time=stamp+4000, income="5"))
        with patch.object(halt, "snapshot", read):
            assert step(guard, 120, 95.9) == "hold" and not (root / ".writer").read_bytes()
        for i, (kind, offset, amount) in enumerate((("TRANSFER", -4000, "-10"), (PNL, 3000, "1"), (COST, 3100, "-0.1")), 1):
            rows.append(dict(asset="USDT", incomeType=kind, tranId=i, time=stamp+offset, income=amount))
        assert step(guard, 96, 95.9) == "halt"
        assert halt.snapshot(guard.journal)[1]["nav"]["locked"]
        assert (root / "halt").exists() and not (root / ".writer").read_bytes()
        ft.forceexit.assert_called_once_with("1", ordertype="market")


@pytest.mark.parametrize("saved", (False, True))
@pytest.mark.parametrize("flow,values,units,peak,locked", [
    (12, (137, 136.9, 102.75), "136900/1249", "5/4", True),
    (12, (137, 136.9, 109.61), "136900/1249", "5/4", False),
    (-12, (113, 112.9, 90.4), "452/5", "5/4", True),
    (-12, (113, 112.9, 90.41), "452/5", "5/4", False),
    (-60, (22, 30, 23), "100/3", "1", True),
    (-60, (60, 50, 50, 45), "500/11", "6/5", False),
], ids=range(6))
def test_guard_resume_transfer_before_settlement(fixture, saved, flow, values, units, peak, locked):
    # 钱包先变，次拍平掉一仓。按划转流水到达的那拍计份，交收补齐时份额应不变。
    root, ex, ft, now = fixture
    held, other, read = prepare_settlement(fixture, saved)
    account = ex.fapiPrivateV2GetAccount.return_value
    rows = ex.fapiPrivateGetIncome.return_value
    first, *waiting, transfer, last = values

    def step(equity, wallet, other_pnl=0):
        now[0] += 6
        account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(equity))
        held["markPrice"] = str(round(100 + (equity - wallet - other_pnl) / 10, 3))
        return guard.step()

    with Guard(root, ex, ft) as guard:
        with patch.object(halt, "snapshot", read):
            other["markPrice"] = "101"
            assert step(first, 100 + flow, other_pnl=1) == "hold" and not (root / ".writer").read_bytes()
            nav = guard.watched[0]
            assert not nav["sure"] and nav["shares"] == "100" and nav["peak"] == peak

            stamp = now[0]*1000 - 3000
            close_second_position(ex, ft)
            for equity in waiting:
                assert step(equity, 100.9 + flow) == "hold" and not (root / ".writer").read_bytes()
                assert guard.watched[0]["value"] == "11/10" and guard.watched[0]["peak"] == peak
            rows.append(dict(asset="USDT", incomeType="TRANSFER", tranId=1, time=stamp, income=str(flow)))
            assert step(transfer, 100.9 + flow) == "hold" and not (root / ".writer").read_bytes()
            nav = guard.watched[0]
            assert not nav["sure"] and nav["shares"] == units and nav["peak"] == peak

        for i, (kind, amount) in enumerate(((PNL, "1"), (COST, "-0.1")), 2):
            rows.append(dict(asset="USDT", incomeType=kind, tranId=i, time=stamp+6000+i, income=amount))
        assert step(last, 100.9 + flow) == ("halt" if locked else "ready")
        nav = halt.snapshot(guard.journal)[1]["nav"]
        assert nav["locked"] == locked and nav["peak"] == peak and nav["shares"] == units
        assert (root / "halt").exists() == locked and bool((root / ".writer").read_bytes()) != locked
        assert ft.forceexit.call_args_list == [call("1", ordertype="market")] * locked


@pytest.mark.parametrize("saved,prior", [(False, False), (True, False), (False, True)])
@pytest.mark.parametrize("flow,values,units,peak,locked", [
    (12, (112.9, 142.9, 112.9), "112", "143/112", True),
    (60, (152.9, 160.9, 128.81), "152900/929", "1", True),
    (12, (152.9, 142.9, 114.41), "112", "143/112", False),
], ids=range(3))
def test_guard_resume_settlement(fixture, saved, prior, flow, values, units, peak, locked):
    root, ex, ft, now = fixture
    held, _, read = prepare_settlement(fixture, saved)
    account = ex.fapiPrivateV2GetAccount.return_value
    rows = ex.fapiPrivateGetIncome.return_value

    # 同拍入金和平仓，盈亏、手续费分两拍到齐。
    with Guard(root, ex, ft) as guard:
        with patch.object(halt, "snapshot", read):
            if prior:
                now[0] += 6
                assert guard.step() == "hold" and not (root / ".writer").read_bytes()
            close_second_position(ex, ft)
            wallet = 100.9 + flow
            stamp = now[0]*1000 + 3000

            def step(kind, amount):
                i = len(rows)
                now[0] += 6
                rows.append(dict(asset="USDT", incomeType=kind, tranId=i+1, time=stamp+i, income=str(amount)))
                account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(values[i]))
                held["markPrice"] = str(round(100 + (values[i] - wallet) / 10, 3))
                return guard.step()

            assert step("TRANSFER", flow) == "hold" and not (root / ".writer").read_bytes()
            assert step(PNL, 1) == "hold" and not (root / ".writer").read_bytes()
            assert guard.watched[0]["peak"] == peak and guard.watched[0]["shares"] == units
        assert step(COST, -0.1) == ("halt" if locked else "ready")
        nav = halt.snapshot(guard.journal)[1]["nav"]
        assert nav["locked"] == locked and nav["peak"] == peak and nav["shares"] == units
        assert (root / "halt").exists() == locked and bool((root / ".writer").read_bytes()) != locked
        assert ft.forceexit.call_args_list == [call("1", ordertype="market")] * locked


@pytest.mark.parametrize("reverse", (False, True))
def test_guard_resume_pages(fixture, reverse):
    root, ex, ft, now = fixture
    rows = [dict(asset="USDT", incomeType="COMMISSION", tranId=i, time=101000+i, income="0") for i in range(1000)]
    rows[0].update(incomeType="TRANSFER", income="1")
    if reverse: rows.reverse()
    ex.fapiPrivateGetIncome.side_effect = lambda q: [r for r in rows if q["startTime"] <= r["time"] <= q["endTime"]][:q["limit"]]
    ex.fapiPrivateV2GetAccount.return_value.update(totalWalletBalance="101", totalMarginBalance="101")

    def save(path, data, write=halt.put):
        if path.name == "journal.ndjson": raise OSError(errno.ENOSPC, "满")
        write(path, data)

    with Guard(root, ex, ft) as guard, patch.object(halt, "put", save):
        for seconds in (0, 7201):
            now[0] += seconds
            assert guard.step() == "hold"
    now[0] += 6
    with Guard(root, ex, ft) as guard:
        if guard.step() != "ready": pytest.fail("周期核对不符", pytrace=False)
        nav = halt.snapshot(guard.journal)[1]["nav"]
        if nav["shares"] != "101" or len(nav["ledger"]) != 1 or nav["value"] != "1":
            pytest.fail("接续记录不符", pytrace=False)


@pytest.mark.parametrize("extra", [False, True], ids=["a", "b"])
@pytest.mark.parametrize("kind,late,unread",
                         [(kind, late, unread) for kind, late in ((None, False), (COST, False), (COST, True),
                                                                  (FEE, False), (FEE, True), ("TRANSFER", False),
                                                                  ("TRANSFER", True)) for unread in (False, True)],
                         ids=list("abcdefghijklmn"))
def test_guard_settlement_continuation(fixture, kind, late, unread, extra):
    root, ex, ft, now = fixture
    amount, equity, first = (-6, 119, 59) if kind == "TRANSFER" else (-0.05 if kind else 0, 102, 65)
    step, read = prepare_settlement_restart(fixture, close=False, equity=equity, wallet=100+amount)
    close_second_position(ex, ft)
    rows, stamp = ex.fapiPrivateGetIncome.return_value, now[0]*1000

    def record(kind, amount, offset):
        rows.append(dict(asset="USDT", incomeType=kind, tranId=len(rows)+1, time=stamp+offset, income=str(amount)))

    if kind and not late: record(kind, amount, -3000)
    record("TRANSFER", -60, 3000)
    wallet = round(40.9+amount, 2)
    with Guard(root, ex, ft) as guard:
        with patch.object(halt, "snapshot", read if unread else halt.snapshot):
            states = [step(guard, first, wallet)]
        if extra and kind:
            if step(guard, first, wallet) != "hold": pytest.fail("接续记录不符", pytrace=False)
        if late: record(kind, amount, -3000)
        record(PNL, 1, 4000)
        record(COST, -0.1, 4100)
        for percent in (90, 81, 80):
            states.append(step(guard, first * percent / 100, wallet))
        nav = halt.snapshot(guard.journal)[1]["nav"]
        if not (states == ["hold", "ready", "ready", "halt"] and halt.F(nav["shares"]) == halt.F(first*4, 5)
                and nav["peak"] == "5/4" and nav["locked"] and (root / "halt").exists()
                and not (root / ".writer").read_bytes() and ft.forceexit.call_count == 1):
            pytest.fail("接续记录不符", pytrace=False)


@pytest.mark.parametrize("amount,kind,wait", [
    (-30, "TRANSFER", False), (-30, "INTERNAL_TRANSFER", False),
    (50, "TRANSFER", True), (-30, "TRANSFER", True),
], ids=list("abcd"))
def test_guard_settlement_sequence(fixture, amount, kind, wait):
    root, ex, ft, now = fixture
    settlement_positions(ex, ft, saved=True)
    account = ex.fapiPrivateV2GetAccount.return_value
    rows = ex.fapiPrivateGetIncome.return_value
    states = []

    def step(equity, balance):
        now[0] += 6
        account.update(totalWalletBalance=str(balance), totalMarginBalance=str(equity))
        states.append(guard.step())

    def receipt(label, cash, stamp):
        rows.append(dict(asset="USDT", incomeType=label, tranId=len(rows)+1, time=stamp, income=str(cash)))

    with Guard(root, ex, ft) as guard:
        step(100, 100)
        step(100+amount, 100+amount)
        stamp = now[0]*1000
        close_second_position(ex, ft)
        receipt("TRANSFER", -5, stamp+3000)
        wallet = round(95.9+amount, 2)
        step(round(94.9+amount, 2), wallet)
        if not wait:
            receipt(kind, amount, stamp-3000)
            receipt(PNL, 1, stamp+2000)
            receipt(COST, -0.1, stamp+2100)
            step(95+amount, wallet)
            expected = ["ready", "hold", "hold", "ready"]
            if kind == "INTERNAL_TRANSFER":
                step(95+amount, wallet)
                expected.insert(-1, "hold")
        else:
            step((95+amount)*0.805, wallet)
            step((95+amount)*0.795, wallet)
            expected = ["ready", "hold", "hold", "hold", "halt"]
        if (states != expected or (root / "halt").exists() != wait
                or bool((root / ".writer").read_bytes()) == wait or ft.forceexit.called != wait):
            pytest.fail("接续记录不符", pytrace=False)


@pytest.mark.parametrize("amount, delay, drop", [(50, 9000, 1), (26, 9000, 1), (12, 9000, .89), (50, 18, 1),
                                               (50, 3600, 1), (50, 9000, .78), (50, 18, .78),
                                               (50, 18, .805), (50, 18, .8)], ids=list("abcdefghi"))
def test_guard_record_cycle(fixture, amount, delay, drop):
    from contextlib import ExitStack
    root, ex, ft, now = fixture
    held, _, save, read = settlement_positions(ex, ft, saved=delay != 18)
    account = ex.fapiPrivateV2GetAccount.return_value
    rows = ex.fapiPrivateGetIncome.return_value

    def step(g, value, wallet, dt=6):
        now[0] += dt
        account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(value))
        held["markPrice"] = str(round(100 + (value - wallet) / 10, 6))
        return g.step()

    def add(kind, cash, stamp):
        rows.append(dict(asset="USDT", incomeType=kind, tranId=len(rows)+1, time=stamp, income=str(cash)))

    with ExitStack() as stack:
        g = stack.enter_context(Guard(root, ex, ft))
        g.step()
        with patch.object(halt, "put", save):
            if step(g, 100+amount, 100+amount) != "hold": pytest.fail("记录不符", pytrace=False)
        stamp = now[0]*1000
        if delay == 18:
            stack.close()
            g = stack.enter_context(Guard(root, ex, ft))
        close_second_position(ex, ft)
        add("TRANSFER", -5, stamp+3000)
        value, wallet = round(94.9+amount, 2), round(95.9+amount, 2)
        with patch.object(halt, "snapshot", read if delay == 18 else halt.snapshot):
            if step(g, value, wallet) != "hold": pytest.fail("记录不符", pytrace=False)
        add(PNL, 1, stamp+3000)
        add(COST, -0.1, stamp+3000)
        if drop in (.805, .8):
            state = step(g, round(value*drop, 6), wallet)
            if (state != ("hold" if drop > .8 else "halt") or (root/".writer").read_bytes()
                    or (root/"halt").exists() != (drop == .8) or ft.forceexit.called != (drop == .8)):
                pytest.fail("记录不符", pytrace=False)
            return
        if step(g, value, wallet) != "hold" or (root/".writer").read_bytes(): pytest.fail("记录不符", pytrace=False)
        if delay < 7200: add("TRANSFER", amount, stamp-3000)
        state = step(g, value, wallet, min(delay, 7218)-12)
        if state == "halt" or delay < 7200 and state != "ready": pytest.fail("记录不符", pytrace=False)
        state = step(g, round(value*drop, 4), wallet)
        stop = drop < .8
        if ((state == "halt") != stop or ft.forceexit.called != stop or (root/"halt").exists() != stop
                or (stop or delay < 7200) and bool((root/".writer").read_bytes()) == stop or g.watched[0]["peak"] != "1"):
            pytest.fail("记录不符", pytrace=False)


@pytest.mark.parametrize("restart", [True, False], ids=["a", "b"])
def test_guard_record_order(fixture, restart):
    from contextlib import ExitStack
    root, ex, ft, now = fixture
    held, _, save, read = settlement_positions(ex, ft, saved=False)
    account = ex.fapiPrivateV2GetAccount.return_value
    rows = ex.fapiPrivateGetIncome.return_value

    def post(i, kind, value, stamp):
        rows.append(dict(asset="USDT", tranId=i, incomeType=kind, time=stamp, income=str(value)))

    def tick(equity, wallet, expected="hold"):
        now[0] += 6
        held["markPrice"] = str(round(100 + (equity-wallet)/10, 6))
        account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(equity))
        state = guard.step()
        if (state != expected or (root/"halt").exists() != (expected == "halt")
                or ft.forceexit.called != (expected == "halt") or bool((root/".writer").read_bytes()) != (expected == "ready")):
            pytest.fail("接续记录不符", pytrace=False)

    with ExitStack() as stack:
        guard = stack.enter_context(Guard(root, ex, ft))
        tick(100, 100, "ready")
        first = 150 if restart else 70
        tick(first, first)
        stamp = now[0]*1000
        if restart:
            with patch.object(halt, "put", save):
                tick(150, 150)
            stack.close()
            guard = stack.enter_context(Guard(root, ex, ft))
            close_second_position(ex, ft)
            with patch.object(halt, "snapshot", read):
                tick(149.9, 150.9)
                post(4, "TRANSFER", -5, stamp+15000)
                tick(144.9, 145.9)
            post(1, "TRANSFER", 50, stamp-3000)
            tick(144.9, 145.9)
        else:
            tick(40, 40)
            close_second_position(ex, ft)
            post(2, "TRANSFER", -30, stamp+3000)
            tick(39.9, 40.9)
            post(1, "TRANSFER", -30, stamp-3000)
        post(2 if restart else 3, PNL, 1, stamp+10000)
        post(3 if restart else 4, COST, -.1, stamp+10001)
        value = 144.9 if restart else 39.9
        tick(value, value+1, "ready")
        tick(round(value*.805, 5), value+1, "ready")
        tick(round(value*.8, 5), value+1, "halt")


@pytest.mark.parametrize("saved", [False, True], ids=["a", "b"])
def test_guard_balance_order(fixture, saved):
    root, ex, ft, now = fixture
    held, other, save, _ = settlement_positions(ex, ft, saved=saved)
    other["markPrice"] = "101"
    rows = ex.fapiPrivateGetIncome.return_value
    account = ex.fapiPrivateV2GetAccount.return_value

    def tick(value, wallet, expected):
        now[0] += 6
        held["markPrice"] = str(round(100 + (value-wallet)/10, 6)) if len(account["positions"]) == 1 else "99.9"
        account.update(totalMarginBalance=str(value), totalWalletBalance=str(wallet))
        if (guard.step() != expected or (root/"halt").exists() != (expected == "halt")
                or ft.forceexit.called != (expected == "halt") or bool((root/".writer").read_bytes()) != (expected == "ready")
                or guard.watched[0]["peak"] != "1"):
            pytest.fail("核对不符", pytrace=False)

    def add(i, kind, amount, offset):
        rows.append(dict(asset="USDT", tranId=i, incomeType=kind, time=stamp+offset, income=str(amount)))

    with Guard(root, ex, ft) as guard:
        tick(100, 100, "ready")
        stamp = now[0]*1000
        with patch.object(halt, "put", save):
            tick(126, 126, "hold")
            tick(96, 96, "hold")
        close_second_position(ex, ft)
        add(2, "TRANSFER", -30, 9000)
        tick(95.9, 96.9, "hold")
        add(3, PNL, 1, 16000)
        add(4, COST, -.1, 16001)
        tick(95.9, 96.9, "hold")
        add(1, "TRANSFER", 26, 3000)
        tick(95.9, 96.9, "ready")
        tick(77.2, 96.9, "ready")
        tick(76.72, 96.9, "halt")


@pytest.mark.parametrize("a,b,lag,delay,mid,end,units,locked", [
    (-7, 11, 4, 1, 96.731012, 82.793425, "96627/929", True),
    (29, -5, 2, 4, 115.316393, 99.568885, "124", False),
], ids=list("ab"))
def test_prior_observation(fixture, a, b, lag, delay, mid, end, units, locked):
    _, ex, ft, now = fixture
    settlement_positions(ex, ft, saved=True)
    acc = ex.fapiPrivateV2GetAccount.return_value
    feed = [(1+lag, "TRANSFER", a, 109000), (2+delay, "REALIZED_PNL", 1, 114000),
            (2+delay, "COMMISSION", -.1, 114100), (2, "TRANSFER", b, 115000)]
    nav = None
    for i in range(max(1+lag, 2+delay)+1):
        if i == 2: close_second_position(ex, ft)
        equity = (100, 100+a, 99.9+a+b, mid)[i] if i < 4 else end
        wallet = equity if i < 2 else 100.9+a+b
        acc.update(totalWalletBalance=str(wallet), totalMarginBalance=str(equity))
        ex.fapiPrivateGetIncome.return_value = [
            dict(asset="USDT", incomeType=k, tranId=n, time=t, income=str(v))
            for n, (due, k, v, t) in enumerate(feed, 1) if i >= due]
        nav = halt.sample(ex, nav)
        if i == 1:
            if a < 0:
                nav["first_cash"] = [106000, 112000, str(equity), str(a), "100", "1", 0, str(wallet)]
            else:
                nav["credit_quote"] = [str(a), 106000, 112000, str(equity), "100", "1"]
        now[0] += 6
    if not nav["sure"] or nav["locked"] != locked or nav["shares"] != units:
        pytest.fail("记录不符", pytrace=False)


@pytest.mark.parametrize("mode", range(6))
@pytest.mark.parametrize("readable", [True, False])
def test_guard_restart_record_cycle(fixture, mode, readable):
    root, ex, ft, now = fixture
    guard_position(ex, ft)
    balance = ex.fapiPrivateV2GetAccount.return_value
    line = root / ".line"
    peak = 150 if mode % 3 == 2 else 125
    stop = mode < 3
    with Guard(root, ex, ft) as g:
        if g.step() != "ready": pytest.fail("初始状态不符", pytrace=False)
        def replace(src, dst, original=os.replace):
            if mode == 2 and dst == g.journal and g.halted:
                nav, seq, digest = g.watched
                row = halt.entry(dict(nav, peak="2", locked=False), seq, digest)
                line.write_bytes(halt.encode(row) + b"\n")
            if dst in (g.journal, root / "halt"):
                raise OSError(errno.ENOSPC, "满")
            original(src, dst)
        def beat(value):
            now[0] += 6
            balance["totalMarginBalance"] = str(value)
            return g.step()
        if mode % 3 == 0:
            if beat(peak) != "ready": pytest.fail("周期核对不符", pytrace=False)
        def stat(path, *args, original=type(root).stat, **kwargs):
            if not readable and path == root / "halt": raise OSError(errno.EIO, "读")
            return original(path, *args, **kwargs)
        with (patch("os.replace", replace), patch("os.link", side_effect=OSError(errno.ENOSPC, "满")),
              patch.object(type(root), "stat", stat)):
            if mode % 3 and beat(peak) != "hold": pytest.fail("周期核对不符", pytrace=False)
            if beat(peak * 4 // 5 + int(not stop)) != ("halt" if stop else "hold"):
                pytest.fail("周期核对不符", pytrace=False)
        if ft.forceexit.called != stop or (root / ".writer").read_bytes():
            pytest.fail("周期核对不符", pytrace=False)
    ft.forceexit.reset_mock()
    with Guard(root, ex, ft) as g:
        if beat(200 if mode == 2 else peak) != ("halt" if stop else "ready") or ft.forceexit.called != stop:
            pytest.fail("周期核对不符", pytrace=False)
        saved = halt.snapshot(line if line.exists() else g.journal)[1]["nav"]
        if saved["locked"] != stop or saved["peak"] != ("2" if mode == 2 else "3/2" if peak == 150 else "5/4"):
            pytest.fail("记录核对不符", pytrace=False)


@pytest.mark.parametrize("mode", range(7))
def test_guard_record_presence(fixture, monkeypatch, mode):
    root, ex, ft, now = fixture
    marker = root / "halt"
    if mode in (1, 2, 3): guard_position(ex, ft)
    with Guard(root, ex, ft) as g:
        if mode == 1: os.link(g.tip, marker)
        elif mode < 4: g.lock()
    original = marker.read_bytes() if mode < 4 else None
    stat = halt.Path.stat
    def read(path, *args, **kwargs):
        if path == marker: raise OSError(errno.ENOENT if mode in (0, 1, 4, 6) else errno.EIO, "读取")
        return stat(path, *args, **kwargs)
    def save(path, data, write=halt.put):
        if path.name in ("journal.ndjson", ".line"): raise OSError(errno.ENOSPC, "满")
        write(path, data)
    locked = mode < 4 or mode == 6
    with Guard(root, ex, ft) as g:
        now[0] += 6
        with monkeypatch.context() as m:
            m.setattr(halt.Path, "stat", read)
            if mode in (3, 4, 6): m.setattr(os, "listdir", Mock(side_effect=PermissionError))
            if mode == 6:
                ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
                m.setattr(halt, "put", save)
            if (g.step() != ("halt" if locked else "hold") or (root / ".writer").read_bytes()
                    or ft.forceexit.called != (mode in (1, 2, 3)) or ft.stopbuy.called != locked):
                pytest.fail("核对未通过", pytrace=False)
        now[0] += 6
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "100"
    with Guard(root, ex, ft) as g:
        if g.step() != ("halt" if locked else "ready") or original is not None and marker.read_bytes() != original:
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("case", range(4))
def test_guard_distance_table(fixture, monkeypatch, case):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    register(monkeypatch, A=-.08, B=-.03)
    _, stop = guard_position(ex, ft, bool(case % 2))
    ft.status.return_value[0]["enter_tag"] = "AB"[case // 2]
    stop["triggerPrice"] = ("92", "108", "96", "104")[case]
    with Guard(root, ex, ft) as g:
        for _ in range(6):
            state = g.step()
            now[0] += 6
    if (state == "ready") != (case < 2) or ex.fapiPrivatePostOrder.called != (case >= 2):
        pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(4))
def test_guard_order_cycle(fixture, monkeypatch, mode):
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    pos, _ = guard_position(ex, ft)
    start = now[0]
    pos["updateTime"] = (start - 1) * 1000
    ft.status.return_value[0]["orders"] = []
    ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    seen = []
    ex.fapiPrivatePostOrder.side_effect = lambda row: seen.append((now[0] - start, row["quantity"]))
    def ordinary(query=None):
        if query is None and (mode == 1 or now[0] - start == 24 or mode == 0 and now[0] - start < 30): raise TimeoutError
        if mode == 1:
            return [dict(symbol="ETHUSDT", orderId=8, type="MARKET", side="SELL", reduceOnly=True,
                         status="NEW", origQty="1", executedQty="0")]
        return []
    ex.fapiPrivateGetOpenOrders.side_effect = ordinary
    with Guard(root, ex, ft) as g:
        for t in range(0, 61, 6):
            now[0] = start + t
            if mode == 2 and t == 24:
                ex.fapiPrivateV2GetAccount.return_value["positions"] = [dict(pos, positionAmt="0", updateTime=now[0] * 1000)]
                ex.fapiPrivateV3GetPositionRisk.return_value = []
            if mode == 2 and t == 30:
                pos["updateTime"] = now[0] * 1000
                ft.status.return_value[0]["trade_id"] = 2
                ex.fapiPrivateV2GetAccount.return_value["positions"] = ex.fapiPrivateV3GetPositionRisk.return_value = [pos]
            g.step()
            if (root / ".writer").read_bytes(): pytest.fail("核对未通过", pytrace=False)
    if seen != ([] if mode == 1 else [(60 if mode == 2 else 30, "1")]):
        pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("side", [None, False, True])
@pytest.mark.parametrize("change,want", [
    (dict(totalMarginBalance="100.00000001"), "hold"), (dict(totalMarginBalance="99"), "hold"), (dict(totalMarginBalance="119"), "hold"),
    (dict(totalWalletBalance="100.00000001"), "hold"), (dict(totalWalletBalance="99"), "hold"),
    (dict(totalUnrealizedProfit="0.00000001"), "hold"), (dict(totalUnrealizedProfit="-21"), "hold"),
    (dict(totalUnrealizedProfit="21"), "hold"), (dict(totalUnrealizedProfit=None), "hold"),
    (dict(totalMarginBalance="80"), "halt"), (dict(totalMarginBalance="80", totalUnrealizedProfit="-20"), "halt"),
    (dict(totalMarginBalance="100.000", totalUnrealizedProfit="-0.00"), "ready"),
    (dict(totalMarginBalance="101.5", totalUnrealizedProfit="1.50000000"), "ready"), ({}, "ready"),
])
def test_guard_balance_permit(fixture, side, change, want):
    # 同一次读回的三项总数齐全却对不上，只停这一拍许可，净值照记，下一拍对上就恢复。缺浮盈亏这一项的照旧。
    root, ex, ft, now = fixture
    if side is not None: guard_position(ex, ft, side)
    row = ex.fapiPrivateV2GetAccount.return_value
    with Guard(root, ex, ft) as g:
        for update, state in ((dict(totalUnrealizedProfit="0"), "ready"), (change, want), (None, "halt" if want == "halt" else "ready")):
            before, saved = json.loads(g.journal.read_bytes())["state"]["sequence"], dict(row)
            if update is None: row.pop("totalUnrealizedProfit")
            else: row.update(update)
            result, permit = g.step(), (root / ".writer").read_bytes()
            stopped = state == "halt"
            if (result != state or bool(permit) != (state == "ready") or (root / "halt").exists() != stopped
                    or not stopped and json.loads(g.journal.read_bytes())["state"]["sequence"] != before + 1
                    or ft.forceexit.called != (stopped and side is not None) or ex.fapiPrivatePostOrder.called):
                pytest.fail("核对未通过", pytrace=False)
            if update is change:
                row.update(saved)
                now[0] += 6
                if g.step() != ("halt" if stopped else "ready"): pytest.fail("核对未通过", pytrace=False)
            now[0] += 6


def test_guard_balance_first(fixture):
    # 建账不发许可，照旧建成。对上以后才发。
    root, ex, ft, now = fixture
    row = ex.fapiPrivateV2GetAccount.return_value
    row["totalUnrealizedProfit"] = "1"
    with Guard(root / "new", ex, ft) as g:
        states = [g.step(init=True)]
        for profit in ("1", "0"):
            now[0] += 6
            row["totalUnrealizedProfit"] = profit
            states.append(g.step())
    if states != ["initialized", "hold", "ready"]: pytest.fail("核对未通过", pytrace=False)


def stop_main(fixture, *beats, rest=None):
    # 子进程真跑 main，每拍前依次调一个 beats，拍完按 rest 换掉睡眠。多跑一拍就退出 1，超时退出 -14。
    root, ex, ft, now = fixture
    config, step, turns = root.parent / (root.name + ".json"), Guard.step, iter(beats)
    config.write_text(json.dumps(dict(exchange=dict(key="k", secret="s"), api_server=dict(username="u", password="p"))))
    def beat(guard):
        next(turns)()
        result = step(guard)
        now[0] += 6
        return result
    def child():
        signal.alarm(20)
        with (patch("ccxt.binanceusdm", return_value=ex), patch("freqtrade_client.ft_rest_client.FtRestClient", return_value=ft),
              patch.dict("os.environ", RISK_DIR=str(root), FT_PRIVATE_CONFIG=str(config)), patch("sys.argv", ["halt"]), patch("ops.risk.halt.Thread"),
              patch.object(Guard, "step", beat), patch("time.sleep", rest or (lambda _: os.kill(os.getpid(), signal.SIGTERM)))):
            main()
    process = get_context("fork").Process(target=child)
    process.start()
    process.join()
    now[0] += 6 * len(beats) + 6
    return process.exitcode


def priced_account(fixture, short):
    root, ex, ft, now = fixture
    held, _ = guard_position(ex, ft, short)
    account, rows = ex.fapiPrivateV2GetAccount.return_value, []
    ex.fapiPrivateGetIncome.side_effect = lambda q: [r for r in rows if q["startTime"] <= r["time"] <= q["endTime"]
                                                     and q.get("incomeType") in (None, r["incomeType"])]
    def price(equity, flow=0):
        cash = int(account["totalWalletBalance"]) + flow
        if flow: rows.append(dict(asset="USDT", incomeType="TRANSFER", tranId=len(rows) + 1, time=now[0] * 1000 - 1000, income=str(flow)))
        held["markPrice"] = str(100 + (cash - equity if short else equity - cash))
        account.update(totalMarginBalance=str(equity), totalWalletBalance=str(cash), totalUnrealizedProfit=str(equity - cash))
    return price


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("equity,flow,again,want", [
    (79, 0, 100, "halt"), (125, 0, 100, "halt"), (100, 0, 100, "ready"), (99, 0, 100, "ready"), (110, 0, 100, "ready"),
    (160, 60, 135, "hold"), (160, 60, 127, "halt"), (41, -59, 41, "ready"), (41, -59, 32, "halt"),
])
def test_main_stop_record(fixture, monkeypatch, short, equity, flow, again, want):
    # 停机后的下一次和没停过的读同一本账，多空一样，平值照常。退出码另核。
    root, ex, ft, now = fixture
    price, busy = priced_account(fixture, short), []
    def full(*args, write, **kwargs):
        if busy: raise OSError(errno.ENOSPC, "满")
        return write(*args, **kwargs)
    monkeypatch.setattr(halt, "put", lambda *args, write=halt.put: full(*args, write=write))
    monkeypatch.setattr(os, "link", lambda *args, write=os.link: full(*args, write=write))
    def moved():
        price(equity, flow)
        busy.append(1)
    def rest(_):
        if busy:
            busy.clear()
            os.kill(os.getpid(), signal.SIGTERM)
    code = stop_main(fixture, lambda: price(100), moved, rest=rest)
    # 子进程改的假账户不回到这里，重启前按同一笔划转补上。
    now[0] -= 12
    price(100, flow)
    now[0] += 12
    price(again)
    with Guard(root, ex, ft) as g:
        if code not in (0, -signal.SIGTERM) or g.step() != want or ft.forceexit.called != (want == "halt") or (root / "continuity").exists():
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("mode", range(5))
def test_main_stop_exit(fixture, monkeypatch, mode, short):
    # 停机不多跑一拍，也不打断正在做的退出。写不进照退，原有的锁和账一个字不动。
    root, ex, ft, now = fixture
    price, sent, marker = priced_account(fixture, short), root.parent / (root.name + ".sent"), root / "halt"
    ft.forceexit.side_effect = lambda *args, **kwargs: sent.touch()
    def files(): return {p.name: p.read_bytes() for p in root.iterdir() if p.name in ("halt", "journal.ndjson", ".tip", ".line")}
    def kill(*args): os.kill(os.getpid(), signal.SIGTERM)
    def broken(*args): raise OSError(errno.ENOSPC, "满")
    def last():
        price(100 if mode == 3 else 79)
        if mode == 0:
            monkeypatch.setattr(halt, "put", broken)
            monkeypatch.setattr(os, "link", broken)
        if mode == 1: ft.stopbuy.side_effect = kill
        if mode == 2: ft.status.side_effect = kill
        if mode == 3: ex.fapiPrivateV3GetPositionRisk.side_effect = lambda: kill() or DEFAULT
    if mode == 4:
        with Guard(root, ex, ft) as g: g.lock()
    before = files()
    code = stop_main(fixture, *([lambda: price(100)] * (mode != 4)), last,
                     rest=(lambda _: None if now[0] == 112 else kill()) if mode in (0, 3) else None if mode == 4 else lambda _: None)
    after = files()
    if code or sent.exists() != (mode in (0, 1, 4)) or marker.exists() != (mode in (1, 2, 4)):
        pytest.fail("核对未通过", pytrace=False)
    if mode == 4 and before != after: pytest.fail("记录核对不符", pytrace=False)
    if mode == 3:
        with Guard(root, ex, ft) as g:
            if g.step() != "ready" or halt.snapshot(root / "journal.ndjson")[1]["sequence"] != 4: pytest.fail("周期核对不符", pytrace=False)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("equity,want", [(125, "halt"), (100, "ready")])
def test_main_stop_attachment(fixture, monkeypatch, short, equity, want):
    # 附档一启动就读不出，停机时读得出了，先并上再退。
    root, ex, ft, now = fixture
    price, line, busy = priced_account(fixture, short), root / ".line", []
    with Guard(root, ex, ft) as g:
        if g.step() != "ready": pytest.fail("初始状态不符", pytrace=False)
        nav, seq, digest = g.watched
        saved = halt.encode(halt.entry(nav, seq, digest)) + b"\n"
        line.write_bytes(saved)
    now[0] += 6
    def read(path, snapshot=halt.snapshot):
        if busy and path == line: raise PermissionError
        return snapshot(path)
    monkeypatch.setattr(halt, "snapshot", read)
    def first():
        busy.append(1)
        price(equity)
    def rest(_):
        busy.clear()
        os.kill(os.getpid(), signal.SIGTERM)
    code = stop_main(fixture, first, rest=rest)
    price(100)
    with Guard(root, ex, ft) as g:
        if code not in (0, -signal.SIGTERM) or g.step() != want or ft.forceexit.called != (want == "halt"):
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("peak,equity,flow,again,want", [(110, 60, -40, 55, "halt"), (110, 60, -40, 60, "ready"), (124, 180, 60, 158, "ready")])
def test_main_stop_midway(fixture, monkeypatch, short, peak, equity, flow, again, want):
    # 正要重读附档时来信号，那拍照常做完，份额和峰值仍按附档接。
    root, ex, ft, now = fixture
    price, line, fault = priced_account(fixture, short), root / ".line", set()
    def save(path, data, write=halt.put):
        if "写" in fault and path.name == "journal.ndjson": raise OSError(errno.ENOSPC, "满")
        write(path, data)
    def read(path, snapshot=halt.snapshot):
        if path == line and "读" in fault: raise PermissionError
        if path == line and "停" in fault:
            fault.remove("停")
            os.kill(os.getpid(), signal.SIGTERM)
        return snapshot(path)
    monkeypatch.setattr(halt, "put", save)
    monkeypatch.setattr(halt, "snapshot", read)
    with Guard(root, ex, ft) as g:
        first = g.step()
        now[0] += 6
        price(peak)
        fault.add("写")
        if (first, g.step()) != ("ready", "hold"): pytest.fail("初始状态不符", pytrace=False)
    now[0] += 6
    def moved():
        fault.add("读")
        price(equity, flow)
    def back():
        fault.symmetric_difference_update("读停")
    code = stop_main(fixture, moved, back, rest=lambda _: None)
    fault.clear()
    now[0] -= 18
    price(equity, flow)
    now[0] += 18
    price(again)
    with Guard(root, ex, ft) as g:
        if code not in (0, -signal.SIGTERM) or g.step() != want or ft.forceexit.called != (want == "halt"):
            pytest.fail("核对未通过", pytrace=False)


def test_guard_record_sequence_archived(fixture):
    root, ex, ft, now = fixture
    held, _, save, read = settlement_positions(ex, ft, saved=False)
    account = ex.fapiPrivateV2GetAccount.return_value
    feed = [(1, "TRANSFER", -60, 109000), (6, "TRANSFER", -6, 121000),
            (4, "TRANSFER", 5, 127000), (5, "REALIZED_PNL", 1, 126000), (5, "COMMISSION", -.1, 126100)]

    def step(g, i, wallet, equity, want):
        account.update(totalWalletBalance=str(wallet), totalMarginBalance=str(equity))
        held["markPrice"] = str(round(100 + (equity-wallet)/10, 7))
        ex.fapiPrivateGetIncome.return_value = [
            dict(asset="USDT", incomeType=k, tranId=n, time=t, income=str(v))
            for n, (due, k, v, t) in enumerate(feed, 1) if i >= due]
        if (g.step() != want or (root/"halt").exists() != (want == "halt")
                or ft.forceexit.called != (want == "halt") or bool((root/".writer").read_bytes()) != (want == "ready")):
            pytest.fail("记录不符", pytrace=False)
        now[0] += 6

    with Guard(root, ex, ft) as g:
        step(g, 0, 100, 100, "ready")
        with patch.object(halt, "put", save):
            step(g, 1, 40, 40, "hold")
    with Guard(root, ex, ft) as g:
        with patch.object(halt, "snapshot", read):
            step(g, 2, 40, 34.8, "hold")
            step(g, 3, 34, 28.8, "hold")
            close_second_position(ex, ft)
            step(g, 4, 39.9, 33.7, "hold")
        step(g, 5, 39.9, 33.7, "hold")
        step(g, 6, 39.9, 33.7, "ready")
        step(g, 7, 39.9, 30.33, "halt")


def resume_book(fixture, seconds, equity=100, wallet=100):
    root, ex, ft, now = fixture
    root = root / "resume"
    pos, _ = guard_position(ex, ft)
    account = ex.fapiPrivateV2GetAccount.return_value
    def mark(equity, wallet=100):
        pnl = round(equity - wallet, 2)
        pos.update(markPrice=str(round(100 + pnl, 2)), unrealizedProfit=str(pnl))
        account.update(totalMarginBalance=str(equity), totalWalletBalance=str(wallet), totalUnrealizedProfit=str(pnl))
    mark(100)
    with Guard(root, ex, ft) as g:
        assert g.step(init=True) == "initialized"
        (root / "continuity").touch()
        now[0] += seconds
        mark(equity, wallet)
        assert g.step() == "hold"
    return root, ex, ft, now, mark


@pytest.fixture
def resume_account(fixture):
    return resume_book(fixture, 44 * 86400)


@pytest.mark.parametrize("age", [900, 101 * 86400])
@pytest.mark.parametrize("missing,moves,second,stop_at", [
    # 钱包变动拍、流水可见拍、类型、金额。
    ("journal.ndjson", [(1, 1, FEE, -0.01)], 100, 2),
    (".tip", [(1, 1, FEE, 0.01)], 100, 2),
    ("journal.ndjson", [(1, 1, "TRANSFER", 1)], 100, 2),
    ("journal.ndjson", [(2, 3, FEE, -0.01)], 100, 2),
    ("journal.ndjson", [(2, 2, "TRANSFER", -1)], 100, 2),
    ("journal.ndjson", [(1, 1, FEE, -0.01)], 105, None),
    ("journal.ndjson", [(2, 2, "TRANSFER", -50)], 80, None),
    ("journal.ndjson", [(1, 1, FEE, -0.01)], 116, 3),
    ("journal.ndjson", [(2, 3, FEE, -0.01)], 116, 3),
    ("journal.ndjson", [(1, 3, FEE, -0.01), (2, 2, "TRANSFER", -10)], 90, 2),
    ("journal.ndjson", [(1, 1, "TRANSFER", -10), (2, 2, "TRANSFER", -10)], 90, 2),
    ("journal.ndjson", [(1, 1, "TRANSFER", -10), (2, 2, "TRANSFER", -30)], 100, None),
], ids=range(12))
def test_guard_resume_partial_read(fixture, age, missing, moves, second, stop_at):
    root, ex, ft, now, mark = resume_book(fixture, age)
    start = now[0]
    def step(g, i, equity, *blocked):
        def read(path, *args, original=halt.Path.read_text, **kwargs):
            if path.name in blocked: raise PermissionError
            return original(path, *args, **kwargs)
        now[0] += 6
        ex.fapiPrivateGetIncome.return_value = [
            dict(asset="USDT", incomeType=kind, tranId=at, time=(start + 6 * at - 1) * 1000, income=str(amount))
            for at, posted, kind, amount in moves if posted <= i]
        mark(equity, round(100 + sum(amount for at, _, _, amount in moves if at <= i), 2))
        stop = i == stop_at
        with patch.object(halt.Path, "read_text", read):
            assert g.step() == ("halt" if stop else "hold")
        assert (root / "halt").exists() == stop and not (root / ".writer").read_bytes()
        assert ft.forceexit.called == stop
        if stop:
            ft.stopbuy.assert_called_once_with()
            ft.forceexit.assert_called_once_with("1", ordertype="market")
    with Guard(root, ex, ft) as g:
        step(g, 1, 130, "journal.ndjson", ".line")
        step(g, 2, second, missing)
        if stop_at is None: step(g, 3, second)
    if stop_at == 3:
        with Guard(root, ex, ft) as g: step(g, 3, 100)


@pytest.mark.parametrize("reverse", [False, True])
def test_guard_resume_page_overlap(fixture, reverse):
    root, ex, ft, now, mark = resume_book(fixture, 900)
    now[0] += 6
    ms = now[0] * 1000
    rows = [dict(asset="USDT", incomeType=FEE, tranId=1, time=ms-1000, income="-0.01")]
    rows.extend(dict(asset="USDT", incomeType=COST, tranId=i+2, time=ms+(1 if i < 300 else 500), income="0") for i in range(1100))
    rows.append(dict(asset="USDT", incomeType="TRANSFER", tranId=1102, time=ms+510, income="30"))
    if reverse: rows.reverse()
    ex.fapiPrivateGetIncome.side_effect = lambda q: [r for r in rows if q["startTime"] <= r["time"] <= q["endTime"]][:q["limit"]]
    def read(path, snapshot=halt.snapshot):
        if path.name == "journal.ndjson" or first and path.name == ".line": raise PermissionError
        return snapshot(path)
    with Guard(root, ex, ft) as g, patch.object(halt, "snapshot", read):
        first = True
        mark(130, 99.99)
        assert g.step() == "hold" and not ft.forceexit.called
        first = False
        now[0] += 6
        mark(122, 129.99)
        assert g.step() == "halt" and (root / "halt").exists()
        ft.forceexit.assert_called_once_with("1", ordertype="market")


@pytest.mark.parametrize("first,again", [(130, 110), (110, 130)])
def test_guard_resume_twice(fixture, first, again):
    root, ex, ft, now, mark = resume_book(fixture, 900)
    def read(path, snapshot=halt.snapshot):
        if path.name in blocked: raise PermissionError
        return snapshot(path)
    for high, low, missing in [(first, 116, ("journal.ndjson",)), (again, 100, ())]:
        with Guard(root, ex, ft) as g, patch.object(halt, "snapshot", read):
            for equity, blocked in [(high, ("journal.ndjson", ".line")), (low, missing)]:
                now[0] += 6
                mark(equity, 99.99)
                assert g.step() == ("hold" if blocked else "halt")
                assert ft.forceexit.called == (root / "halt").exists() == (not blocked)
                assert not (root / ".writer").read_bytes()
    ft.forceexit.assert_called_once_with("1", ordertype="market")


def test_guard_resume_unsettled_line(fixture):
    root, ex, ft, now, mark = resume_book(fixture, 101 * 86400, 95, 99.99)
    assert not halt.snapshot(root / ".line")[1]["nav"]["sure"]
    row = dict(asset="USDT", incomeType=FEE, tranId=1, time=now[0] * 1000 - 1000, income="-0.01")
    with Guard(root, ex, ft) as g:
        now[0] += 6
        mark(105, 99.99)
        with patch.object(halt, "snapshot", side_effect=PermissionError):
            assert g.step() == "hold" and not ft.forceexit.called
        now[0] += 6
        mark(78, 99.99)
        ex.fapiPrivateGetIncome.return_value = [row]
        assert g.step() == "halt" and (root / "halt").exists()
        ft.forceexit.assert_called_once_with("1", ordertype="market")


@pytest.mark.parametrize("restore_at", [1, 2, 3])
def test_guard_peak_on_resume(resume_account, restore_at):
    root, ex, ft, now, mark = resume_account
    files = [root / name for name in ("journal.ndjson", ".tip", "continuity")]
    saved = [p.read_bytes() for p in files]
    line = root / ".line"
    before = line.read_bytes()
    def read(path, snapshot=halt.snapshot):
        if path == line and i < restore_at: raise PermissionError
        return snapshot(path)
    now[0] += 57 * 86400
    with Guard(root, ex, ft) as g, patch.object(halt, "snapshot", read):
        for i, equity in enumerate((130, 105, 104)):
            mark(equity)
            ex.fapiPrivateV2GetAccount.reset_mock()
            stop = equity == 104
            assert g.step() == ("halt" if stop else "hold")
            assert ex.fapiPrivateV2GetAccount.call_count == 1 + stop
            assert ft.forceexit.called == (root / "halt").exists() == stop
            assert not (root / ".writer").read_bytes() and saved == [p.read_bytes() for p in files]
            if i < restore_at: assert line.read_bytes() == before
            else: assert halt.snapshot(line)[1]["nav"]["peak"] == "13/10"
            now[0] += 6


def test_guard_resume_journal(resume_account):
    root, ex, ft, now, mark = resume_account
    now[0] += 44 * 86400 + 12 * 3600
    def read(path, snapshot=halt.snapshot):
        if path == root / ".line" or path == root / "journal.ndjson" and first: raise PermissionError
        return snapshot(path)
    with Guard(root, ex, ft) as g, patch.object(halt, "snapshot", read):
        first = True
        mark(85)
        assert g.step() == "hold" and not ft.forceexit.called
        first = False
        now[0] += 6
        mark(79)
        assert g.step() == "halt" and (root / "halt").exists()
        ft.forceexit.assert_called_once_with("1", ordertype="market")


@pytest.mark.parametrize("wallet", [99.99, 100.01])
@pytest.mark.parametrize("fee", [False, True])
def test_guard_resume_income(resume_account, wallet, fee):
    root, ex, ft, now, mark = resume_account
    now[0] += 57 * 86400
    def read(path, snapshot=halt.snapshot):
        if path == root / ".line": raise PermissionError
        return snapshot(path)
    with Guard(root, ex, ft) as g:
        mark(130)
        with patch.object(halt, "snapshot", read):
            assert g.step() == "hold"
        now[0] += 6
        mark(129, wallet)
        with patch.object(ex, "fapiPrivateGetIncome", side_effect=TimeoutError):
            assert g.step() == "hold"
        assert not (root / ".writer").read_bytes() and not (root / "halt").exists() and not ft.forceexit.called
        if fee:
            ex.fapiPrivateGetIncome.return_value = [dict(asset="USDT", incomeType=FEE, tranId=1,
                time=now[0] * 1000 - 1000, income=str(round(wallet - 100, 2)))]
        now[0] += 6
        mark(104, wallet if fee else 100)
        assert g.step() == "halt" and (root / "halt").exists()
        ft.forceexit.assert_called_once_with("1", ordertype="market")


@pytest.mark.parametrize("missing", ["journal.ndjson", ".tip"])
def test_guard_resume_alternating_reads(resume_account, missing):
    root, ex, ft, now, mark = resume_account
    now[0] += 6
    mark(120)
    with Guard(root, ex, ft) as g:
        assert g.step() == "hold"
    line = root / ".line"
    assert halt.snapshot(line)[1]["nav"]["peak"] == "6/5"
    now[0] += 47 * 86400
    def read(path, *args, original=halt.Path.read_text, **kwargs):
        if path == blocked: raise PermissionError
        return original(path, *args, **kwargs)
    with Guard(root, ex, ft) as g:
        mark(103)
        with patch.object(halt.Path, "read_text", read):
            for blocked in (line, root / missing):
                assert g.step() == "hold" and not ft.forceexit.called
                now[0] += 6
        _, saved, _, parent = halt.snapshot(line)
        mark(92)
        assert g.step() == "halt" and (root / "halt").exists()
        ft.stopbuy.assert_called_once_with()
        ft.forceexit.assert_called_once_with("1", ordertype="market")
        assert saved["nav"]["peak"] == "6/5" and parent == (root / ".tip").read_text()


@pytest.mark.parametrize("saved", [False, True])
@pytest.mark.parametrize("kind,late,wallet,values,locked", [
    (FEE, False, 99.99, (130, 110.99, 100.99), True),
    (FEE, True, 99.99, (130, 110.99, 100.99), True),
    (FEE, False, 99.99, (105, 129.99, 100.99), True),
    ("TRANSFER", False, 50, (130, 80, 80), False),
], ids=range(4))
def test_guard_resume_funding(resume_account, saved, kind, late, wallet, values, locked):
    root, ex, ft, now, mark = resume_account
    if not saved: (root / ".line").unlink()
    now[0] += 47 * 86400
    def read(path, snapshot=halt.snapshot):
        if path == root / ".line" or first and path == root / "journal.ndjson": raise PermissionError
        return snapshot(path)
    with Guard(root, ex, ft) as g:
        with patch.object(halt, "snapshot", read):
            first = True
            mark(values[0])
            assert g.step() == "hold"
            first = False
            now[0] += 6
            row = dict(asset="USDT", incomeType=kind, tranId=1, time=now[0] * 1000 - 1000, income=str(round(wallet - 100, 2)))
            if not late: ex.fapiPrivateGetIncome.return_value = [row]
            mark(values[1], wallet)
            assert g.step() == "hold" and not ft.forceexit.called
        now[0] += 6
        ex.fapiPrivateGetIncome.return_value = [row]
        mark(values[2], wallet)
        assert g.step() == ("halt" if locked else "hold")
        assert (root / "halt").exists() == locked and not (root / ".writer").read_bytes()
        assert ft.stopbuy.call_args_list == [call()] * locked
        assert ft.forceexit.call_args_list == [call("1", ordertype="market")] * locked


@pytest.mark.parametrize("back,lag", [(1, 2), (2, 1), (3, 2), (4, 2), (5, 2)])
@pytest.mark.parametrize("last", [135.21, 135.20])
def test_guard_resume_credit(fixture, back, lag, last):
    root, ex, ft, now, mark = resume_book(fixture, 50 * 86400)
    now[0] += 50 * 86400
    def read(path, snapshot=halt.snapshot):
        if path.name == ".line" and i < back: raise PermissionError
        return snapshot(path)
    with Guard(root, ex, ft) as g, patch.object(halt, "snapshot", read):
        for i, equity in enumerate((130, 169, 156, 143, last)):
            now[0] += 6
            if i == 1 + lag:
                ex.fapiPrivateGetIncome.return_value = [dict(asset="USDT", incomeType="TRANSFER", tranId=1,
                    time=(now[0] - lag * 6 - 3) * 1000, income="39")]
            mark(equity, 139 if i else 100)
            stop = i == 4 and last == 135.20
            assert g.step() == ("halt" if stop else "hold")
            assert ft.forceexit.called == (root / "halt").exists() == stop


@pytest.mark.parametrize("age", [900, 44 * 86400, 101 * 86400])
@pytest.mark.parametrize("kind,beats,lag,locked,units,peak", [
    # 每拍的权益和钱包、流水延迟拍数、末拍是否触线、核平后的份额和峰值。
    ("TRANSFER", [(82, 100), (32, 50), (31, 49), (30.07, 49)], 1, True, "3100/82", 1),
    ("TRANSFER", [(130, 130), (131, 131), (131, 131)], 1, False, 131, 1),
    ("TRANSFER", [(10, 10), (100, 10), (80, 10)], 1, True, 10, 10),
    ("TRANSFER", [(50, 50), (100, 50), (80, 50)], 2, True, 50, 2),
    ("TRANSFER", [(130, 130), (150, 130), (122, 130)], 2, False, 130, "150/130"),
    (FEE, [(99, 99), (109, 99), (88.05, 99)], 2, False, 100, None),
    (FEE, [(101, 101), (111, 101), (88, 101)], 2, True, 100, "11/10"),
], ids=["withdrawals", "deposits", "peak", "late-withdrawal", "late-deposit", "funding", "funding-credit"])
def test_guard_resume_posted(fixture, age, kind, beats, lag, locked, units, peak):
    root, ex, ft, now, mark = resume_book(fixture, age)
    def read(path, snapshot=halt.snapshot):
        if not i and path.name in ("journal.ndjson", ".line"): raise PermissionError
        return snapshot(path)
    previous, rows = 100, []
    _, saved, _, parent = halt.snapshot(root / ".line")
    nav = saved["nav"]
    with Guard(root, ex, ft) as g, patch.object(halt, "snapshot", read):
        for i, (equity, wallet) in enumerate([(100, 100), (100, 100), *beats]):
            now[0] += 6
            mark(equity, wallet)
            if wallet != previous:
                rows.append(dict(asset="USDT", incomeType=kind, tranId=i,
                                 time=now[0] * 1000 - 1000, income=str(wallet - previous)))
                previous = wallet
            ex.fapiPrivateGetIncome.return_value = [row for row in rows if row["tranId"] + lag <= i]
            stop = locked and i == len(beats) + 1
            assert g.step() == ("halt" if stop else "hold")
            assert ft.forceexit.called == (root / "halt").exists() == stop
            if i:
                _, saved, _, tip = halt.snapshot(root / ".line")
                assert tip == parent and halt.F(saved["nav"]["peak"]) >= halt.F(nav["peak"])
                nav = saved["nav"]
    assert ft.forceexit.call_args_list == [call("1", ordertype="market")] * locked
    assert nav["sure"] and halt.F(nav["shares"]) == halt.F(units)
    if peak is not None: assert halt.F(nav["peak"]) == halt.F(peak)


@pytest.mark.parametrize("age", [900, 44 * 86400, 101 * 86400])
def test_guard_resume_tip_restart(fixture, age):
    root, ex, ft, now, mark = resume_book(fixture, age)
    def read(path, *args, original=halt.Path.read_text, **kwargs):
        if path.name in (".tip", ".line"): raise PermissionError
        return original(path, *args, **kwargs)
    with Guard(root, ex, ft) as g:
        now[0] += 6
        mark(130)
        with patch.object(halt.Path, "read_text", read):
            assert g.step() == "hold"
        now[0] += 6
        mark(160)
        assert g.step() == "hold" and not ft.forceexit.called
    with Guard(root, ex, ft) as g:
        now[0] += 6
        mark(119)
        assert g.step() == "halt" and (root / "halt").exists()
        ft.forceexit.assert_called_once_with("1", ordertype="market")


def dynamic_position(fixture, monkeypatch, short=False, reserve=.05, **settings):
    root, ex, ft, now = fixture
    config = json.loads(PRODUCTION.read_text())
    if not config.get("逐笔止损"): config["逐笔止损"] = {"合成": {"杠杆": 10, "强平预留": .05}}
    config.update(amount_reserve_percent=reserve, **settings)
    read = halt.Path.read_text
    monkeypatch.setattr(halt.Path, "read_text", lambda p, *a, **kw: json.dumps(config) if p == PRODUCTION else read(p, *a, **kw))
    monkeypatch.setenv("LIVE_GUARD", "1")
    ft.show_config.return_value.update(stoploss=-1)
    row, stop = guard_position(ex, ft, short)
    row.update(liquidationPrice="108" if short else "92", updateTime=10)
    stop["triggerPrice"] = "107.6" if short else "92.4"
    t = ft.status.return_value[0]
    t.update(enter_tag=next(iter(config["逐笔止损"])), leverage=10, stop_loss_abs=float(stop["triggerPrice"]),
             liquidation_price=float(row["liquidationPrice"]))
    t["orders"][0].update(ft_order_side="stoploss")
    return row, t, stop


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("case", range(9))
def test_guard_paired_orders(fixture, monkeypatch, short, case):
    root, ex, ft, now = fixture
    row, t, stop = dynamic_position(fixture, monkeypatch, short)
    direction, price = ("buy", 94) if short else ("sell", 106)
    order = dict(order_id="10", ft_order_side=direction, order_type="limit", status="open", is_open=True,
                 pair=t["pair"], amount=1, safe_price=price, filled=0, remaining=1)
    t["orders"].append(order)
    target = dict(symbol=row["symbol"], orderId=10, side=direction.upper(), type="LIMIT", status="NEW",
                  reduceOnly=True, origQty="1", executedQty="0", price=str(price))
    ex.fapiPrivateGetOpenOrders.return_value = [target]
    if case == 1: target.update(reduceOnly=False)
    if case == 2: target.update(price=str(price + 1))
    if case == 3: target.update(side="SELL" if short else "BUY")
    if case == 4: target.update(executedQty=".2", status="PARTIALLY_FILLED")
    if case == 5: order.update(order_id="11")
    if case == 6: order.update(order_type="market")
    if case == 7: target.update(origQty="2")
    if case == 8: t.update(leverage=1)
    with Guard(root, ex, ft) as g:
        for _ in range(7):
            if g.step() != ("margin" if case == 8 else "hold" if case else "ready"): pytest.fail("核对未通过", pytrace=False)
            now[0] += 6
    if ex.fapiPrivatePostOrder.called: pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("short", [False, True])
@pytest.mark.parametrize("case", range(4))
def test_guard_registered_levels(fixture, monkeypatch, short, case):
    root, ex, ft, now = fixture
    row, t, stop = dynamic_position(fixture, monkeypatch, short)
    if case == 1: t.update(stop_loss_abs=103 if short else 97)
    if case == 2:
        stop["triggerPrice"] = "107.7" if short else "92.3"
        t.update(stop_loss_abs=float(stop["triggerPrice"]))
    if case == 3:
        t.update(stop_loss_abs=103 if short else 97)
        stop["triggerPrice"] = "103.1" if short else "96.9"
    with Guard(root, ex, ft) as g:
        for _ in range(6):
            if g.step() != ("hold" if case else "ready"): pytest.fail("核对未通过", pytrace=False)
            now[0] += 6
        if ex.fapiPrivatePostOrder.call_count != int(bool(case)): pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("price,step,minimum,qty,reserve", [
    ("3.42", ".01", ".01", "2.19", .05), ("2.5", "1", "1", "3", .05), ("90", ".001", ".1", ".11", .10)])
def test_guard_native_amounts(fixture, monkeypatch, price, step, minimum, qty, reserve):
    root, ex, ft, now = fixture
    row, t, stop = dynamic_position(fixture, monkeypatch, reserve=reserve, 按权益定金额=False)
    ex.markets = {}
    ex.fapiPublicGetExchangeInfo.return_value = {"symbols":[dict(symbol="ETHUSDT", filters=[
        dict(filterType="LOT_SIZE", minQty=minimum, stepSize=step), dict(filterType="MIN_NOTIONAL", notional="5")])]}
    t.update(open_rate_requested=float(price), stop_loss_abs=97)
    stop["triggerPrice"] = "97"
    with Guard(root, ex, ft) as g:
        for quantity, status in [(qty, "ready"), (str(float(qty)+float(step)), "hold")]:
            row.update(positionAmt=quantity)
            t.update(amount=float(quantity))
            stop.update(quantity=quantity)
            if g.step() != status or ex.fapiPrivatePostOrder.called: pytest.fail("核对未通过", pytrace=False)
            now[0] += 6

@pytest.mark.parametrize("short", [False, True])
def test_guard_keeps_tighter_level(fixture, monkeypatch, short):
    root, ex, ft, now = fixture
    row, t, stop = dynamic_position(fixture, monkeypatch, short)
    with Guard(root, ex, ft) as g:
        for price, status in (((103 if short else 97), "ready"), ((104 if short else 96), "hold")):
            t.update(stop_loss_abs=price)
            stop.update(triggerPrice=str(price))
            if g.step() != status: pytest.fail("核对未通过", pytrace=False)
            now[0] += 6


def test_guard_registered_handoff(fixture, monkeypatch):
    from ccxt import TICK_SIZE
    root, ex, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    config = json.loads(PRODUCTION.read_text())
    tag = "停开但有仓"
    config["撤下"] = {tag: {"天": 0}}
    read = halt.Path.read_text
    monkeypatch.setattr(halt.Path, "read_text", lambda p, *a, **kw: json.dumps(config) if p == PRODUCTION else read(p, *a, **kw))
    pos, stop = guard_position(ex, ft)
    pos.update(entryPrice="2500.004", markPrice="2500", updateTime=10)
    trade = ft.status.return_value[0]
    trade.update(strategy=config["strategy"], enter_tag=tag, open_rate=2500, price_precision=.01,
                 precision_mode=TICK_SIZE, stop_loss_abs=2375)
    trade["orders"][0]["ft_order_side"] = "stoploss"
    stop["triggerPrice"] = "2375"
    with Guard(root, ex, ft) as g:
        if g.step() != "ready": pytest.fail("核对未通过", pytrace=False)
        g.share("ready")
        g.publisher.join(2)
    # 主程序重启时仍用原仓按价位取整后核过的止损，不能因标签已停开而丢失。
    ft.status.side_effect = TimeoutError
    with Guard(root, ex, ft) as g:
        for _ in range(7):
            now[0] += 6
            if g.step() != "hold" or ex.fapiPrivatePostOrder.called: pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(9))
def test_guard_fill_clock(fixture, monkeypatch, mode):
    root, ex, ft, now = fixture
    short = mode in (1, 2, 4)
    pos, stop = guard_position(ex, ft, short)
    start, sent, wakes = now[0] - 6, [], []
    pos["updateTime"] = start * 1000
    ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    ex.fapiPrivateGetUserTrades.return_value = []
    if mode == 4:
        pos["updateTime"] += 4000
        ex.fapiPrivateGetUserTrades.return_value = [
            dict(symbol="ETHUSDT", side="SELL", time=start * 1000 + lag, qty=quantity)
            for lag, quantity in [(-1000, "1"), (0, ".3"), (4000, ".7")]]
    if mode == 5:
        ft.status.return_value[0].update(open_fill_timestamp=pos.pop("updateTime"))
        ft.health.side_effect = lambda: dict(last_process_ts=0)
    else:
        ft.status.side_effect = ft.show_config.side_effect = TimeoutError
    if mode == 2:
        ex.fapiPrivateGetOpenOrders.return_value = [dict(symbol="ETHUSDT", orderId=4, side="BUY", type="MARKET",
            reduceOnly=True, status="PARTIALLY_FILLED", origQty=".6", executedQty=".2")]
    if mode in (6, 7):
        pos["updateTime"] -= 1750
        start -= 1.75
    ex.fapiPrivatePostOrder.side_effect = lambda order: sent.append((now[0] - start, order))

    def wait(delay):
        elapsed = now[0] - start
        wakes.append(elapsed)
        if elapsed >= 36 or not 0 < delay <= 6: raise StopIteration
        now[0] += delay
        if mode == 7:
            ex.fapiPrivateV3GetPositionRisk.side_effect = TimeoutError if elapsed == 19.75 else None
        if mode == 8 and elapsed == 24:
            ex.fapiPrivateV3GetPositionRisk.return_value.append(dict(pos, symbol="BTCUSDT", updateTime=now[0]*1000))
            ex.fapiPrivateGetUserTrades.side_effect = lambda _: now.__setitem__(0, now[0]+1)
        if mode == 3 and elapsed == 18: ex.fapiPrivateGetOpenAlgoOrders.return_value = [stop]
        if mode == 1 and elapsed == 12:
            pos.pop("updateTime")
            raise StopIteration

    config = root / "config.json"
    config.write_text(json.dumps(dict(exchange=dict(key="", secret=""), api_server=dict(username="", password=""))))
    monkeypatch.setenv("FT_PRIVATE_CONFIG", str(config))
    monkeypatch.setenv("RISK_DIR", str(root))
    monkeypatch.setenv("LIVE_GUARD", "1")
    with (patch("ccxt.binanceusdm", return_value=ex), patch("freqtrade_client.ft_rest_client.FtRestClient", return_value=ft),
          patch("time.sleep", side_effect=wait), patch("sys.argv", ["halt"]), patch("os.umask"),
          patch("ops.risk.halt.Thread"), patch("signal.signal")):
        for _ in range(2 if mode == 1 else 1):
            with pytest.raises(StopIteration): main()
    qty = "-0.6" if mode == 2 else pos["positionAmt"]
    expected = [] if mode == 3 else [(30, Guard(root, ex, ft).close_only("ETHUSDT", qty))]
    if sent != expected or 30 not in wakes or 36 not in wakes:
        pytest.fail("周期核对不符", pytrace=False)


def test_guard_minute(fixture, monkeypatch):
    import ccxt, random
    from collections import Counter
    from urllib.parse import parse_qs, urlsplit
    from requests import Response

    root, _, ft, now = fixture
    monkeypatch.setenv("LIVE_GUARD", "1")
    monkeypatch.setattr(time, "sleep", lambda t: now.__setitem__(0, now[0] + t))
    ft.status.side_effect = ft.show_config.side_effect = TimeoutError
    ex = ccxt.binanceusdm(dict(apiKey="k", secret="s", rateLimit=10))
    weights, sent, rng = Counter(), [], random.Random(1)
    now[0] = 120
    opened = {f"S{i}USDT": now[0] + rng.randrange(30000)/1000 for i in range(37)}

    def request(method, url, **kwargs):
        now[0] += .02
        api = urlsplit(url).path.split("/")[-1]
        weights[int(now[0] // 60)] += dict(time=1, account=5, income=30, positionRisk=5,
            openOrders=40, openAlgoOrders=40, userTrades=5).get(api, 0)
        rows = [dict(symbol=s, positionAmt="1", isolated=True, updateTime=round(t*1000))
                for s, t in opened.items() if t <= now[0] and s not in sent]
        data = []
        if api == "time": data = dict(serverTime=int(now[0]*1000))
        elif api == "positionRisk": data = rows
        elif api == "account":
            data = dict(multiAssetsMargin=False, totalWalletBalance="100", totalMarginBalance="100", positions=rows)
        elif method == "POST":
            body = kwargs["data"]
            q = parse_qs(body.decode() if isinstance(body, bytes) else body)
            symbol = q["symbol"][0]
            if q["reduceOnly"] == ["true"] and now[0] - opened[symbol] >= 30: sent.append(symbol)
            data = dict(status="FILLED")
        response = Response()
        response.status_code, response._content = 200, json.dumps(data).encode()
        return response

    ex.session.request = request
    with Guard(root, ex, ft) as g:
        while now[0] < 210:
            g.step()
            now[0] += g.delay()
    if max(weights.values()) > 2400 or sorted(sent) != sorted(opened):
        pytest.fail("周期权重或数量核对不符", pytrace=False)


def resting_entries(ex, ft, count=37):
    for i in range(1, count + 1):
        coin = "ETH" if i == 1 else f"X{i}"
        pair = f"{coin}/USDT:USDT"
        order = dict(pair=pair, order_id=str(i), ft_order_side="buy", is_open=True, order_type="limit",
                     status="open", filled=0, amount=.05, remaining=.05, safe_price=100)
        ft.status.return_value.append(dict(pair=pair, trade_id=i, amount=.05, is_short=False, orders=[order]))
        ex.fapiPrivateGetOpenOrders.return_value.append(dict(symbol=coin + "USDT", orderId=i, status="NEW", type="LIMIT",
            side="BUY", reduceOnly=False, origQty="0.05", executedQty="0", price="100"))


@pytest.mark.parametrize("mode", range(10))
def test_guard_entry_snapshot(fixture, monkeypatch, mode):
    root, ex, ft, now = fixture
    resting_entries(ex, ft)
    path = root / ".guard-entry.json"
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        issued = now[0]
        now[0] += 6
        account = ex.fapiPrivateV2GetAccount.return_value
        if mode == 0: ft.health.side_effect = TimeoutError
        if mode == 1: account.update(totalWalletBalance="101", totalMarginBalance="101")
        if mode == 2: ft.status.side_effect = TimeoutError
        if mode == 3: account["totalUnrealizedProfit"] = "1"
        if mode == 4: ft.status.return_value.pop()
        if mode == 5: (root / "continuity").touch()
        if mode == 6: account["totalMarginBalance"] = "80"
        if mode == 7: ex.fapiPrivateGetOpenOrders.return_value[0]["price"] = "101"
        if mode == 8:
            def slow():
                now[0] += 15
                return ft.status.return_value
            ft.status.side_effect = slow
        if mode == 9: ex.fapiPrivateGetOpenOrders.return_value.pop()
        result = g.step()
        if result != ("halt" if mode == 6 else "hold") or (root / ".writer").read_bytes():
            pytest.fail("核对未通过", pytrace=False)
    state = json.loads(path.read_bytes())
    if state["last"] != issued or state["blocked"] != (3 <= mode <= 7) or state["equity"] != "100":
        pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("mode", range(4))
def test_guard_permit_retry(fixture, monkeypatch, mode):
    import fcntl
    root, ex, ft, now = fixture
    resting_entries(ex, ft)
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        now[0] += 6
        if mode == 2: ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "80"
        lock = os.open(root, os.O_RDONLY)
        slept = []
        def wait(seconds):
            slept.append(seconds)
            if mode in (0, 3): fcntl.flock(lock, fcntl.LOCK_UN)
        monkeypatch.setattr(time, "sleep", wait)
        try:
            if mode == 3:
                monkeypatch.setattr(g, "key_allowed", lambda: fcntl.flock(lock, fcntl.LOCK_SH) or True)
            else: fcntl.flock(lock, fcntl.LOCK_SH)
            got = g.step()
        finally: os.close(lock)
        if got != ["ready", "hold", "halt", "ready"][mode] or (mode == 2 and slept) or sum(slept) > 2:
            pytest.fail("核对未通过", pytrace=False)
        if mode in (0, 3) and (not slept or int((root / ".writer").read_text()) != now[0] + 2 * g.interval):
            pytest.fail("核对未通过", pytrace=False)
        if mode == 1 and (not slept or json.loads((root / ".guard-entry.json").read_bytes())["blocked"]):
            pytest.fail("核对未通过", pytrace=False)


@pytest.mark.parametrize("restart", [False, True])
def test_guard_equity_amounts(fixture, monkeypatch, restart):
    from contextlib import ExitStack
    root, ex, ft, now = fixture
    row, trade, stop = dynamic_position(fixture, monkeypatch, 按权益定金额=True, max_open_trades=20)
    ex.markets = {}
    ex.fapiPublicGetExchangeInfo.return_value = {"symbols":[dict(symbol="ETHUSDT", filters=[
        dict(filterType="LOT_SIZE", minQty=".001", stepSize=".001"), dict(filterType="MIN_NOTIONAL", notional="1")])]}
    ex.fapiPrivateV2GetAccount.return_value["positions"] = []
    ex.fapiPrivateV3GetPositionRisk.return_value = []
    ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    ft.status.return_value = []
    with ExitStack() as stack:
        g = stack.enter_context(Guard(root, ex, ft))
        assert g.step() == "ready"
        now[0] += 6
        resting_entries(ex, ft, 1)
        assert g.step() == "ready"
        now[0] += 6
        ex.fapiPrivateGetOpenOrders.return_value = []
        ex.fapiPrivateV2GetAccount.return_value.update(positions=[row], totalMarginBalance="95")
        ex.fapiPrivateV3GetPositionRisk.return_value = [row]
        ex.fapiPrivateGetOpenAlgoOrders.return_value = [stop]
        ft.status.return_value = [trade]
        if restart:
            stack.close()
            g = stack.enter_context(Guard(root, ex, ft))
        for quantity, status in [(".050", "ready"), (".051", "hold")]:
            row.update(positionAmt=quantity)
            trade.update(amount=float(quantity))
            stop.update(quantity=quantity)
            if g.step() != status or ex.fapiPrivatePostOrder.called: pytest.fail("核对未通过", pytrace=False)
            now[0] += 6

@pytest.mark.parametrize("failed", [False, True])
def test_guard_amount_receipt(fixture, monkeypatch, failed):
    import fcntl
    root, ex, ft, now = fixture
    dynamic_position(fixture, monkeypatch, 按权益定金额=True, max_open_trades=20)
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready"
        issued = g.entries.read_bytes()
        now[0] += 6
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "96"
        stale = []
        def write(path, data, put=halt.put):
            if path == g.entries:
                lock = os.open(root, os.O_RDONLY)
                try:
                    try: fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                    except BlockingIOError: pass
                    else:
                        if (root / ".writer").read_bytes() and g.entries.read_bytes() == issued: stale.append(True)
                finally: os.close(lock)
                if failed: raise OSError
            put(path, data)
        monkeypatch.setattr(halt, "put", write)
        got = g.step()
        if got != ("hold" if failed else "ready") or stale: pytest.fail("核对未通过", pytrace=False)
        if failed and ((root / ".writer").read_bytes() or issued != g.entries.read_bytes()):
            pytest.fail("核对未通过", pytrace=False)


def test_guard_clock_with_reads(fixture, monkeypatch):
    from ops.risk import halt
    root, ex, ft, now = fixture
    pos, _ = guard_position(ex, ft)
    start = now[0] - 6
    pos["updateTime"] = start * 1000
    ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    ex.fapiPrivateGetUserTrades.return_value = []
    ft.status.side_effect = ft.show_config.side_effect = TimeoutError
    sent = []
    monkeypatch.setenv("LIVE_GUARD", "1")
    def wait(seconds):
        now[0] += seconds
    def reading(*args, **kwargs):
        wait(.75)
        return original(*args, **kwargs)
    original = halt.venue
    monkeypatch.setattr(halt, "venue", reading)
    monkeypatch.setattr(time, "sleep", wait)
    ex.fapiPrivatePostOrder.side_effect = lambda _: sent.append(now[0] - start)
    with Guard(root, ex, ft) as g:
        for _ in range(10):
            g.step()
            if sent: break
            wait(g.delay())
    if sent != [30]: pytest.fail("周期核对不符", pytrace=False)
    for request in (ex.fapiPrivateGetOpenOrders, ex.fapiPrivateGetOpenAlgoOrders):
        if request.call_args.args != ({"symbol": "ETHUSDT"},):
            pytest.fail("周期核对不符", pytrace=False)
