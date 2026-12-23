import json
from unittest.mock import Mock, call
import pytest
from ops.risk.halt import Guard


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    now, ex, ft = [100], Mock(), Mock()
    monkeypatch.setattr("time.time", lambda: now[0])
    ex.fapiPublicGetTime.side_effect = lambda: {"serverTime": now[0] * 1000}
    ex.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False, totalMarginBalance="100", totalWalletBalance="100", positions=[])
    ex.fapiPrivateGetIncome.return_value = []
    ex.fapiPrivateGetOpenOrders.return_value = []
    ex.fapiPrivateGetOpenAlgoOrders.return_value = []
    ex.fapiPrivateV3GetPositionRisk.return_value = []
    ft.status.return_value = []
    ft.show_config.return_value = {"state": "running"}
    with Guard(tmp_path, ex, ft) as guard:
        assert guard.step(init=True) == "initialized"
        assert not (tmp_path / ".writer").read_bytes()
    now[0] += 6
    return tmp_path, ex, ft, now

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
        ft.forceexit.assert_not_called()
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
    # account 按秒给出权益、钱包和仓位，transfers 是（划转秒、流水可查秒、金额）。返回落锁的秒数和最后一笔净值。
    root, ex, ft, now = fixture
    start = now[0]
    def book():
        equity, wallet, amount = account(now[0] - start)
        return dict(multiAssetsMargin=False, totalMarginBalance=str(equity), totalWalletBalance=str(wallet),
                    positions=[dict(symbol="AAVEUSDT", positionAmt=str(amount))])
    ex.fapiPrivateV2GetAccount.side_effect = book
    ex.fapiPrivateGetIncome.side_effect = lambda q: [
        dict(asset="USDT", incomeType="TRANSFER", tranId=i, time=(start + at) * 1000, income=str(amount))
        for i, (at, seen, amount) in enumerate(transfers)
        if now[0] - start > seen and q["startTime"] <= (start + at) * 1000 <= q["endTime"]]
    with Guard(root, ex, ft) as g:
        while now[0] - start < seconds:
            g.step()
            if g.halted:
                return now[0] - start, None
            now[0] += beat
        return None, json.loads(g.journal.read_bytes())["state"]["nav"]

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
