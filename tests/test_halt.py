"""隔离验收。只模拟已核准的权益读回及交易所与 FT 返回值。"""
from unittest.mock import Mock, call

from ops.risk.halt import Guard, check
from ops.risk.nav import Policy, Sample


def point(n, at=100):
    return Sample(str(n), at, "snapshot", at, (), True)


def test_halt_retry_and_flat(tmp_path):
    client, venue = Mock(), Mock()
    client.show_config.return_value = {"state": "paused"}
    venue.fapiPrivateGetOpenOrders.return_value = []
    venue.fapiPrivateGetOpenAlgoOrders.return_value = []
    venue.fapiPrivateV3GetPositionRisk.return_value = [{"positionAmt": "-1"}]
    with Guard(tmp_path / "risk") as g:
        g.provision(point(100), Policy(5, "0"), 100)
        client._post.side_effect = TimeoutError
        client.status.return_value = [{"trade_id": 1}, {"trade_id": 2}]
        client.forceexit.side_effect = [TimeoutError, {"result": "Created"}]
        assert check(g, point(80, 101), 101, client, venue) == ("halt", False)
        client._post.assert_called_once_with("stopentry")
        assert client.forceexit.call_args_list == [call(1, ordertype="market"), call(2, ordertype="market")]
        client._post.side_effect = None
        client.status.return_value = []
        assert check(g, None, 102, client, venue) == ("halt", False)
        venue.fapiPrivateV3GetPositionRisk.return_value = []
        for read in (venue.fapiPrivateGetOpenOrders, venue.fapiPrivateGetOpenAlgoOrders):
            for result in ([{}], None):
                read.return_value = result
                assert check(g, None, 103, client, venue) == ("halt", False)
            read.return_value = []
        assert check(g, point(101, 104), 104, client, venue) == ("halt", True)
        client.stop.assert_not_called()
        client.start.assert_not_called()


def test_entry_permission_expires_and_stays_locked(tmp_path, monkeypatch):
    from user_data.strategies.Production import Production
    strategy = Production({"user_data_dir": tmp_path})
    monkeypatch.setattr("time.time", lambda: 100)
    assert not strategy.confirm_trade_entry()
    with Guard(tmp_path / "risk") as g:
        g.provision(point(100), Policy(5, "0"), 100)
        assert strategy.confirm_trade_entry()
        monkeypatch.setattr("time.time", lambda: 106)
        assert not strategy.confirm_trade_entry()
        assert g.observe(point(80, 106), 106) == "halt"
        assert not strategy.confirm_trade_entry()
        assert strategy.confirm_trade_exit(pair="X", trade=None, order_type="market", amount=1,
                                           rate=10, time_in_force="GTC", exit_reason="force_exit",
                                           current_time=None)
    assert not strategy.confirm_trade_entry()


def test_ccxt_unproven_transfer_and_equity(tmp_path, monkeypatch):
    from ops.risk.halt import poll
    from ops.risk.nav import Transfer
    client, exchange = Mock(), Mock()
    monkeypatch.setattr("time.time", lambda: 102)
    exchange.fapiPublicGetTime.return_value = {"serverTime": 102000}
    exchange.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, totalMarginBalance="100", totalWalletBalance="125",
        totalUnrealizedProfit="-25")
    exchange.fapiPrivateGetIncome.return_value = [
        dict(incomeType="TRANSFER", income="25", asset="USDT", time=101000, tranId=7)]
    with Guard(tmp_path) as g:
        g.provision(point(100), Policy(5, "0"), 100)
        assert poll(g, client, exchange) == ("hold", False)
        assert g.nav.shares == "100"
        client._post.assert_not_called()
        client.forceexit.assert_not_called()
        flow = Transfer(1, "7", 101, "25", "100", 101, "receipt", "0", "before")
        assert poll(g, client, exchange, proofs=(flow,)) == ("halt", False)
        assert (g.nav.shares, g.nav.value) == ("125", "4/5")
        exchange.reset_mock()
        assert poll(g, client, exchange) == ("halt", False)
        exchange.fapiPrivateV2GetAccount.assert_not_called()


def test_unconfirmed_pinned_through_client_errors(tmp_path):
    from ops.risk.halt import serve
    from ops.board import add, ingest
    board = tmp_path / "明山看板.md"
    board.write_text("# 明山看板\n进度\n\n## 按日归档\n\n")
    client, venue, stop = Mock(), Mock(), Mock()
    with Guard(tmp_path / "risk") as g:
        g.provision(point(100), Policy(5, "0"), 100)
        g.observe(point(80, 101), 101)
        client.status.side_effect = TimeoutError
        stop.wait.side_effect = [False, True]
        serve(g, client, venue, interval=1, stop=stop)
        assert client.status.call_count == 2
        folder = g.root / "events"
        assert ingest(folder, root=tmp_path) == 2
        for i in range(10):
            add("异常", "其他异常", str(i), root=tmp_path)
        assert not ingest(folder, root=tmp_path)
        front = board.read_text().split("## 按日归档")[0].strip()
        assert "账户全停" in front and "撤平未确认" in front
        assert len(front.splitlines()) <= 5


def test_mirror_then_restart(tmp_path):
    from ops.risk.halt import mirror, serve
    peer = tmp_path / "backup"
    with Guard(tmp_path) as g:
        g.provision(point(100), Policy(5, "0"), 100)
        tip = mirror(tmp_path, peer)
    with Guard(tmp_path) as g:
        serve(g, Mock(), Mock(), interval=1, stop=Mock(), peer=peer, trusted_tip=tip)
        assert g.nav.shares == "100" and g.status(101) == "hold"
        g.observe(point(80, 102), 102)
        mirror(tmp_path, peer)
        assert (peer / "halt").exists()


def test_proofs_during_serve(tmp_path, monkeypatch):
    from ops.risk.halt import serve
    from ops.risk.nav import Transfer
    client, exchange, stop = Mock(), Mock(), Mock()
    monkeypatch.setattr("time.time", lambda: 102)
    exchange.fapiPublicGetTime.return_value = {"serverTime": 102000}
    exchange.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, totalMarginBalance="125", totalWalletBalance="125", totalUnrealizedProfit="0")
    exchange.fapiPrivateGetIncome.return_value = [
        dict(incomeType="TRANSFER", income="25", asset="USDT", time=101000, tranId=7)]
    flow = Transfer(1, "7", 101, "25", "100", 101, "receipt", "0", "before")
    proofs = Mock(side_effect=[(), (flow,)])
    stop.wait.side_effect = [False, True]
    with Guard(tmp_path) as g:
        g.provision(point(100), Policy(5, "0"), 100)
        serve(g, client, exchange, interval=1, stop=stop, proofs=proofs)
        assert g.status(102) == "ready" and g.nav.shares == "125" and g.nav.value == "1"
        event, = (tmp_path / "events").glob("*.json")
        assert '"kind":"hold"' in event.read_text()
        assert len(g.path.read_text().splitlines()) == 1
