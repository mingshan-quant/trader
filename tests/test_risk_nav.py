from unittest.mock import Mock
from fractions import Fraction
import pytest
from ops.risk.nav import sample


def flow(id, amount, ms=100100, kind="TRANSFER"):
    return dict(asset="USDT", time=ms, incomeType=kind, tranId=id, income=str(amount))


def read(equity, old=None, *flows, ms=None):
    venue = Mock()
    moved = {r["id"]: r["amount"] for r in old["ledger"]} if old else {}
    moved.update({str(f["tranId"]): f["income"] for f in flows if f["incomeType"] == "TRANSFER" and f["asset"] == "USDT"})
    t = ms or (old["ms"] + 1000 if old else 100000)
    venue.fapiPublicGetTime.return_value = {"serverTime": t}
    venue.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, totalMarginBalance=str(equity), positions=[],
        totalWalletBalance=str(100 + sum(map(Fraction, moved.values()))))
    venue.fapiPrivateGetIncome.return_value = list(flows)
    return sample(venue, old)


def test_real_equity_exact_threshold_and_permanent():
    old = read(100)
    high = read(125, old)
    assert not read(100.01, high)["locked"]
    low = read(100, high)
    assert low["locked"] and low["peak"] == "5/4"
    assert read(150, low)["locked"]


def test_transfers_and_rebate_not_double_counted():
    old = read(100)
    post = read(125, old, flow(1, 25), flow(1, 25))
    assert (post["shares"], post["value"], len(post["ledger"])) == ("125", "1", 1)
    other = read(100, post, flow(2, -25, 101500))
    assert other["shares"] == "100" and not other["locked"]
    rebate = read(101, other, flow(3, 1, 102500, "COMMISSION_REBATE"))
    assert rebate["shares"] == "100" and rebate["value"] == "101/100"


def test_conservative_deposit_and_withdrawal():
    old = read(100)
    post = read(100, old, flow(1, 20))
    assert post["locked"] and post["shares"] == "125"
    assert read(60, old, flow(2, -20))["value"] == "3/4"
    mixed = read(110, old, flow(3, 30), flow(4, -10))
    assert Fraction(mixed["shares"]) == 100 + Fraction(30, 9) * 10 - 10
    assert read(20, old, flow(4, 30))["locked"]


@pytest.mark.parametrize("flows", [[flow(1, 1)] * 1000, [flow(1, 1), flow(1, 2)], [flow(3, 1, 101000)]])
def test_ambiguous_samples_do_not_advance(flows):
    old = read(100)
    with pytest.raises(ValueError):
        read(101, old, *flows)
    assert old["ms"] == 100000 and old["ledger"] == []


def test_transfer_in_other_coin_does_not_stop_the_measure():
    old = read(100)
    other = read(100, old, dict(flow(9, "0.01"), asset="BNB"))
    assert (other["value"], other["shares"], len(other["ledger"])) == ("1", "100", 1)
    assert read(80, other, dict(flow(9, "0.01"), asset="BNB"))["locked"]


@pytest.mark.parametrize("kind,amount", [
    ("CROSS_COLLATERAL_TRANSFER", -30), ("INTERNAL_TRANSFER", -30), ("STRATEGY_UMFUTURES_TRANSFER", 30),
])
def test_income_receipts(kind, amount):
    ex = Mock()
    rows = [flow(7, 5), flow(7, amount, kind=kind)]
    ex.fapiPrivateGetIncome.side_effect = lambda q: [r for r in rows if q.get("incomeType", r["incomeType"]) == r["incomeType"]]
    wallet = 105 + amount
    ex.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, totalMarginBalance=str(wallet), totalWalletBalance=str(wallet), positions=[])
    nav = read(100)
    for ms in (101000, 102000):
        ex.fapiPublicGetTime.return_value = dict(serverTime=ms)
        nav = sample(ex, nav)
        assert (nav["shares"], nav["value"], nav["locked"]) == (str(wallet), "1", False)
        assert len(nav["ledger"]) == 2 and nav["ledger"][0]["id"] == "7"
        assert nav["sure"] == (ms == 102000)


@pytest.mark.parametrize("n,loss", [(960, 22), (1008, 22), (1008, 2)])
def test_income_history(n, loss):
    venue = Mock()
    old = read(100)
    rows = [flow(i, "-0.001", old["ms"] + (1 + i // 8) * 14400000, "FUNDING_FEE") for i in range(n)]
    end = rows[-1]["time"] + 6000
    rows.append(flow(n, f"{n / 1000 - loss:.3f}", end - 1000, "REALIZED_PNL"))
    venue.fapiPrivateGetIncome.side_effect = lambda q: [
        r for r in rows if q["startTime"] <= r["time"] <= q["endTime"]][:q["limit"]]
    venue.fapiPublicGetTime.return_value = {"serverTime": end}
    venue.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, totalMarginBalance=str(100 - loss), totalWalletBalance=str(100 - loss), positions=[])
    nav = sample(venue, old, line=True)
    assert nav["locked"] == (loss >= 20) and nav["sure"] and nav["ms"] == end
    assert venue.fapiPrivateGetIncome.call_count == 2


@pytest.mark.parametrize("reverse", [False, True])
def test_income_order(reverse):
    venue = Mock()
    old = read(100)
    rows = [flow(i, 0, 100001 + i, "COMMISSION") for i in range(999)]
    rows.extend([flow(999, 5, 101000), flow(999, 10, 101000, "INTERNAL_TRANSFER")])
    if reverse: rows.reverse()
    venue.fapiPrivateGetIncome.side_effect = lambda q: [
        r for r in rows if q["startTime"] <= r["time"] <= q["endTime"]][:q["limit"]]
    venue.fapiPublicGetTime.return_value = {"serverTime": 102000}
    venue.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, totalMarginBalance="115", totalWalletBalance="115", positions=[])
    nav = sample(venue, old)
    assert nav["shares"] == "115" and len(nav["ledger"]) == 2
    assert venue.fapiPrivateGetIncome.call_count == 2


@pytest.mark.parametrize("pnl,qty,advance,locked", [
    ("0.05", "1", False, False), ("0.05", "1", True, False),
    ("-19.95", "1", False, True), ("0.05", "0.5", False, True),
])
def test_close_settlement(pnl, qty, advance, locked):
    ex = Mock()
    at = 101000
    trade = dict(symbol="AUSDT", side="SELL", positionSide="BOTH", time=100100, qty=qty, id=9,
                 realizedPnl=pnl, commission="0.05", commissionAsset="USDT")
    ex.fapiPrivateGetUserTrades.return_value = [trade]
    ex.fapiPrivateGetIncome.return_value = []
    account = dict(multiAssetsMargin=False, positions=[], totalMarginBalance="75", totalWalletBalance="75")
    ex.fapiPrivateV2GetAccount.return_value = account
    nav = dict(read(100), held={"AUSDT": "1"})
    for i in range(4):
        ex.fapiPublicGetTime.return_value = dict(serverTime=at)
        if i == 0 and advance: account.update(totalWalletBalance="100", totalMarginBalance="100")
        if i == 1: account.update(totalWalletBalance="75", totalMarginBalance="75")
        if i == 3: ex.fapiPrivateGetIncome.return_value = [flow(11, -25, 101100 if advance else 100200)]
        nav = sample(ex, nav)
        assert nav["locked"] == locked
        if locked: break
        assert nav["value"] == "1"
        if i in (1, 2): assert not nav["sure"]
        at += 6000
    if not locked: assert nav["shares"] == "75" and nav["sure"]


def test_settlement_in_parts():
    ex = Mock()
    trade = dict(symbol="AUSDT", side="BUY", positionSide="BOTH", time=100100, qty="0.5", id=3,
                 realizedPnl="-9.95", commission="0.05", commissionAsset="USDT")
    ex.fapiPrivateGetUserTrades.return_value = [trade, dict(trade, id=4)]
    ex.fapiPrivateGetIncome.return_value = [dict(flow(91, "-0.05", kind="COMMISSION"), symbol="AUSDT", tradeId="3")]
    ex.fapiPublicGetTime.return_value = dict(serverTime=101000)
    ex.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, positions=[], totalMarginBalance="75", totalWalletBalance="75")
    nav = sample(ex, dict(read(100), held={"AUSDT": "-1"}))
    assert nav["value"] == "4/5" and nav["locked"]


@pytest.mark.parametrize("remaining", ["0", "0.5"])
def test_settlement_sequence(remaining):
    ex = Mock()
    ex.fapiPrivateGetIncome.return_value = []
    ex.fapiPrivateGetUserTrades.return_value = [
        dict(symbol="AUSDT", side="SELL", positionSide="BOTH", time=101000, qty="1", id=9,
             realizedPnl="-14.95", commission="0.05", commissionAsset="USDT")]
    nav = dict(read(100), held={"AUSDT": "1", "BUSDT": "1"})
    for ms, qty, equity, wallet in [(106000, "1", "80.4", "84.9"), (112000, remaining, "79.4", "79.4")]:
        ex.fapiPublicGetTime.return_value = dict(serverTime=ms)
        ex.fapiPrivateV2GetAccount.return_value = dict(
            multiAssetsMargin=False, totalMarginBalance=equity, totalWalletBalance=wallet,
            positions=[dict(symbol="BUSDT", positionAmt=qty, isolated=True)])
        nav = sample(ex, nav)
        assert not nav["sure"]
        assert nav["locked"] == (qty == remaining)
    assert nav["value"] == "397/500"
