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


def test_income_history_round_trip():
    for first, again in [("15", "15.00"), ("15.00", "15"), ("-15.0", "-15.00")]:
        balance = 100 + int(Fraction(first))
        old = read(balance, read(100), flow(7, first))
        receipt = flow(7, again)
        assert read(balance, old, receipt) == read(balance, old)
        assert read(balance * 4 // 5, old, receipt)["locked"]
        assert old["ledger"] == [dict(id="7", ms=100100, amount=first)]
        for change in [dict(income=again + "00000000000000001"), dict(asset="BNB"), dict(time=100101)]:
            with pytest.raises(ValueError):
                read(balance, old, receipt | change)
    old = read(115, read(100), flow(7, 15))
    assert read(130, old, flow(8, "15.00"))["shares"] == "130"
    other = read(100, read(100), dict(flow(7, 15), asset="BNB"))
    for amount in ["15.00", "0.00"]:
        with pytest.raises(ValueError):
            read(100, other, flow(7, amount))


@pytest.mark.parametrize("fee,posted,end,peak,amount", [
    ("0.1", True, "104.32", "130.4", "130.4"), ("-0.1", False, "104.3", "130.5", "130.4"),
    ("-0.1", True, "104.4", "130.4", "130.4"), ("0.1", True, "104.32", "130.3", "140"),
], ids=range(4))
def test_previous_observation(fee, posted, end, peak, amount):
    venue = Mock()
    venue.fapiPublicGetTime.return_value = {"serverTime": 102000}
    wallet = str(105 + Fraction(fee))
    held = dict(symbol="X", positionAmt="1", isolated=True)
    venue.fapiPrivateV2GetAccount.return_value = dict(multiAssetsMargin=False,
        totalMarginBalance=end, positions=[held], totalWalletBalance=wallet)
    rows = [flow(1, 5)]
    if posted: rows.append(flow(2, fee, kind="FUNDING_FEE"))
    venue.fapiPrivateGetIncome.return_value = rows
    raw = Fraction("130.4")
    estimate = (raw - Fraction(fee)) / 105
    old = dict(read(105, read(100), rows[0]), wallet=wallet, held={"X": "1"}, sure=False,
               away=[fee, "101000"], base=100000, value=str(estimate), peak=str(min(estimate, raw / 105)),
               unsettled_peak=dict(raw=amount, estimate=str(estimate), since=100000, until=101000))
    current = sample(venue, old)
    if (Fraction(current["peak"]) * 105 != Fraction(peak) or current["sure"] != posted
            or current["locked"] != (5 * Fraction(end) <= 4 * Fraction(peak))
            or "unsettled_peak" in current or current["shares"] != "105"):
        pytest.fail("记录接续不符", pytrace=False)
