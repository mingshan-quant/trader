import json
from unittest.mock import DEFAULT, Mock, call, patch
import pytest
from ops.risk.halt import Guard, main


@pytest.fixture
def fixture(tmp_path, monkeypatch):
    now, ex, ft = [100], Mock(), Mock()
    monkeypatch.setattr("time.time", lambda: now[0])
    ex.fapiPublicGetTime.side_effect = lambda: {"serverTime": now[0] * 1000}
    ex.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False, totalMarginBalance="100", totalWalletBalance="100", positions=[])
    for empty in (ex.fapiPrivateGetIncome, ex.fapiPrivateGetOpenOrders, ex.fapiPrivateGetOpenAlgoOrders, ex.fapiPrivateV3GetPositionRisk, ft.status):
        empty.return_value = []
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
    # 平仓：真亏当拍入账，流水没来的下一拍认账，认过账才来的流水不能拿去解释后来的转出。钱包晚两拍才扣，也照样锁。
    # 和划转撞在一起，流水到了照流水分，同额也不互抵，混着划转的净值不抬峰值。
    (6, -.1, [(800.005, 800.005, 0)] * 2, [(17, 17, -.01, COST)], "hold ready", "160001/200000"),
    (6, -.1, [(802, 802, 0)] * 2 + [(797, 797, 0)], [(17, 29, -5, PNL)], "ready ready halt", None),
    (6, -.1, [(801, 801, 0)] * 3 + [(800, 800, 0)] * 2, [(17, 30, -1, PNL), (35, 36, -1)], "hold ready ready hold ready", "801/1000"),
    (6, -.1, [(802, 802, 0)], [(17, 17, -4.99, PNL), (17, 17, -.01, COST), (17, 18, 5)], "halt", None),
    (6, -.1, [(807, 807), (802, 802, 0)], [(17, 99, 5), (23, 99, -5, PNL)], "hold halt", None),
    (6, -.1, [(1103, 1103, 0)] * 3, [(17, 18, 1, PNL), (17, 24, 300)], "hold hold ready", "803/1000"),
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
