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


def test_later_withdrawals():
    from ops.risk.nav import later_withdrawals
    last = dict(away=["-0.05", "100200"])
    transfer = dict(ms=100300, amount="-4")
    assert later_withdrawals(last, [transfer, dict(ms=100400, amount="-3")])
    for r in (dict(ms=100200, amount="-1"), dict(ms=100100, amount="-2"), dict(ms=100400, amount="3")):
        assert not later_withdrawals(last, [transfer, r])
    assert not later_withdrawals(last, [])
    assert not later_withdrawals(dict(last, owed="1"), [transfer])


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


@pytest.mark.parametrize("kind", ["TRANSFER", "INTERNAL_TRANSFER", "CROSS_COLLATERAL_TRANSFER", "STRATEGY_UMFUTURES_TRANSFER"])
def test_sample_windows(kind):
    ex = Mock()
    ex.fapiPublicGetTime.return_value = {"serverTime": 106000}
    ex.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, positions=[], totalMarginBalance="100", totalWalletBalance="100")
    old = dict(read(100), held={"ETHUSDT": "1"})
    row = flow(7, -5, 104000, kind)
    paid = [row, flow(7, 5.1, 102000, "REALIZED_PNL"), flow(7, -0.1, 102001, "COMMISSION")]
    ex.fapiPrivateGetIncome.side_effect = [[], [row], paid, [*paid, dict(row, income="-5.00")], paid]
    beat = {}
    nav = sample(ex, old, beat=beat)
    assert beat.get("unposted") and not nav["ledger"] and nav["peak"] == "1" and not nav["locked"]
    for ms in (112000, 118000):
        ex.fapiPublicGetTime.return_value = {"serverTime": ms}
        beat = {}
        nav = sample(ex, nav, beat=beat)
        assert not beat.get("unposted") and len(nav["ledger"]) == 1 and not nav["locked"]
    assert nav["sure"] and nav["value"] == "21/20"
