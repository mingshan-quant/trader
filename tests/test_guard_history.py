"""守护重启时仍须保住峰值、锁和退出能力。仅用模拟账户与临时目录。"""
import errno
import json
from unittest.mock import call, patch

import pytest
import test_halt
from test_unlock import beats, click

from ops.risk import halt, unlock
from ops.risk.halt import Guard

fixture = test_halt.fixture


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


def setup_bot(root, ft):
    bot = ft.show_config.return_value
    ft.stopbuy.side_effect, ft.start.side_effect = lambda: bot.update(state="paused"), lambda: bot.update(state="running") or {"status": "starting"}
    (root / "ft.json").write_text('{"exchange": {"key": "", "secret": ""}, "api_server": {"username": "", "password": ""}}')
    return bot


def test_lost_halt_after_failed_journal_write(fixture):
    # 到线那拍只写成了全停和事件。两份账都没锁，标记丢失、权益回升后，不能只认断档就开工。
    root, ex, ft, now = fixture
    mark, account = root / "halt", ex.fapiPrivateV2GetAccount.return_value
    setup_bot(root, ft)
    with Guard(root, ex, ft) as g:
        account.update(totalMarginBalance="125")
        assert g.step() == "ready"
        copy, failed = g.journal.read_text(), False
        def full(path, data):
            nonlocal failed
            if path == g.journal and not failed:
                failed = True
                raise OSError("满了")
            unlock.put(path, data)
        now[0] += 6
        account.update(totalMarginBalance="100")
        with patch("ops.risk.halt.put", full):
            assert g.step() == "flat" and not (root / ".writer").read_bytes()
        assert failed and g.journal.read_text() == copy and not json.loads(copy)["state"]["nav"]["locked"]
        assert (root / "events" / (json.loads(mark.read_bytes())["id"] + ".json")).read_bytes() == mark.read_bytes()
        mark.rename(root / "丢失")
        now[0] += 6
        account.update(totalMarginBalance="110")
        with patch.object(ft, "status", side_effect=[[{"trade_id": 1}], []]):
            assert g.step() == "flat" and not (root / ".writer").read_bytes()
        ft.forceexit.assert_called_once_with("1", ordertype="market")
    if not mark.exists() and (root / "continuity").exists():
        click(*fixture, copy)  # 只确认断档，绝不确认全停
    assert not ft.start.called and mark.exists() and beats(*fixture) == "flat"
    assert json.loads(g.journal.read_text())["state"]["nav"]["peak"] == "5/4" and not (root / ".writer").read_bytes()


@pytest.fixture
def two_positions(fixture):
    _, ex, ft, _ = fixture
    positions = ex.fapiPrivateV3GetPositionRisk.return_value
    for i, coin, q in [(1, "ETH", "0.089"), (9, "ZEC", "0.1")]:
        s = coin + "USDT"
        price = "1650" if i == 1 else "110"
        positions.append(dict(symbol=s, positionAmt=q, isolated=True, entryPrice=price, markPrice=price))
        ex.fapiPrivateGetOpenAlgoOrders.return_value.append(dict(symbol=s, algoId=i, algoStatus="NEW", side="SELL",
            reduceOnly=True, orderType="STOP_MARKET", workingType="MARK_PRICE", quantity=q, triggerPrice="1600" if i == 1 else "105"))
        ft.status.return_value.append(dict(pair=coin + "/USDT:USDT", trade_id=i, is_short=False, amount=float(q),
            orders=[dict(order_id=str(i), is_open=True)]))
    ex.fapiPrivateV2GetAccount.return_value["positions"] = positions
    return fixture


# 旧例中首写报错，补写另走 replace_file。现在两处共用 put，每个指定拍只拦第一次。
def fail_write(monkeypatch, now, name, done, beats):
    pending = set(beats)
    def full(path, text, write=halt.put):
        if path.name == name and now[0] in pending:
            pending.remove(now[0])
            if done: write(path, text)
            raise OSError(errno.ENOSPC, "满了")
        write(path, text)
    monkeypatch.setattr(halt, "put", full)
    return pending


@pytest.mark.parametrize("name,done,beats", [
    ("journal.ndjson", False, (112,)), ("journal.ndjson", True, (112,)), (".tip", False, (106, 112)),
    ("journal.ndjson", False, (112, 118)),  # 连续两拍创新高，每拍首次写入都失败
])
def test_peak_survives_failed_write_and_restart(two_positions, monkeypatch, name, done, beats):
    # 新高那拍写账失败，或连续两拍指纹没换上。重启后刚好从高点跌两成，两个仓都要退。
    root, ex, ft, now = two_positions
    account = ex.fapiPrivateV2GetAccount.return_value
    pending = fail_write(monkeypatch, now, name, done, beats)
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
        assert not pending
    now[0] += 6
    account["totalMarginBalance"] = "120" if repeated else "100"
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt" and (root / "halt").exists() and not (root / ".writer").read_bytes()
        nav = halt.snapshot(g.journal)[1]["nav"]
        assert nav["peak"] == ("3/2" if repeated else "5/4") and nav["locked"]
        assert ft.forceexit.call_args_list == [call("1", ordertype="market"), call("9", ordertype="market")]


def test_restart_between_two_failed_peak_writes(two_positions):
    # 两次新高都没写进主账，每次之后各重启一次。第二次新高只在附档出现过。
    root, ex, ft, now = two_positions
    account = ex.fapiPrivateV2GetAccount.return_value
    def fail(path, data, put=halt.put):
        if path.name == "journal.ndjson": raise OSError(errno.ENOSPC, "满了")
        put(path, data)
    for equity in ("125", "150"):
        with Guard(root, ex, ft) as g, patch.object(halt, "put", fail):
            account["totalMarginBalance"] = equity
            assert g.step() == "hold" and not (root/".writer").read_bytes()
        now[0] += 6
    account["totalMarginBalance"] = "120"
    with Guard(root, ex, ft) as g:
        assert g.step() == "halt" and (root/"halt").exists()
        assert ft.forceexit.call_args_list == [call("1", ordertype="market"), call("9", ordertype="market")]
