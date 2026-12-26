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


def test_deposit_on_exit_waits_for_the_record():
    venue = Mock()
    account = dict(multiAssetsMargin=False, totalMarginBalance="802", totalWalletBalance="802",
                   positions=[dict(symbol="AAVEUSDT", positionAmt="-0.1")])
    venue.fapiPrivateV2GetAccount.return_value = account
    venue.fapiPrivateGetIncome.return_value = []
    venue.fapiPublicGetTime.return_value = {"serverTime": 100000}
    nav = sample(venue, None)
    account.update(positions=[], totalMarginBalance="1203", totalWalletBalance="1203")
    for ms in (106000, 112000):
        venue.fapiPublicGetTime.return_value = {"serverTime": ms}
        nav = sample(venue, nav)
        assert (nav["sure"], nav["peak"], nav["value"], nav["shares"]) == (False, "1", "1", "802")
    venue.fapiPublicGetTime.return_value = {"serverTime": 118000}
    venue.fapiPrivateGetIncome.return_value = [flow(1, 401, 105000)]
    nav = sample(venue, nav)
    assert (nav["sure"], nav["peak"], nav["value"], nav["shares"]) == (True, "1", "1", "1203")


@pytest.mark.parametrize("amount", [401, -401])
def test_settlement_before_transfer_reaches_wallet(amount):
    # 划转和交收都有流水，钱包只扣了 1。再等一拍仍不能改份额或放行。
    venue = Mock()
    wallet = dict(multiAssetsMargin=False, totalMarginBalance="802", totalWalletBalance="802",
                  positions=[dict(symbol="ETHUSDT", positionAmt="-0.1")])
    venue.fapiPrivateV2GetAccount.return_value = wallet
    venue.fapiPublicGetTime.return_value = {"serverTime": 100000}
    venue.fapiPrivateGetIncome.return_value = []
    nav = sample(venue, None)
    wallet.update(totalMarginBalance="801", totalWalletBalance="801", positions=[])
    venue.fapiPrivateGetIncome.return_value = [flow(1, amount, 105000), flow(2, -1, 105001, "REALIZED_PNL")]
    for ms in (106000, 112000):
        venue.fapiPublicGetTime.return_value = {"serverTime": ms}
        nav = sample(venue, nav)
        assert (nav["value"], nav["shares"], nav["peak"], nav["locked"], nav["sure"]) == ("801/802", "802", "1", False, False)
    wallet.update(totalMarginBalance=str(801 + amount), totalWalletBalance=str(801 + amount))
    venue.fapiPublicGetTime.return_value = {"serverTime": 118000}
    nav = sample(venue, nav)
    assert (nav["value"], len(nav["ledger"]), nav["sure"], nav["locked"]) == ("801/802", 1, True, False)


@pytest.mark.parametrize("amount", [401, -401])
def test_transfer_with_no_wallet_entry_after_two_hours(amount):
    # 钱包一直没记这笔钱。两小时是无流水钱包变动的估算期限，不能到点就当已收付。
    venue = Mock()
    account = dict(multiAssetsMargin=False, totalMarginBalance="802", totalWalletBalance="802",
                   positions=[dict(symbol="ETHUSDT", positionAmt="-0.1")])
    venue.fapiPrivateV2GetAccount.return_value = account
    venue.fapiPublicGetTime.return_value = {"serverTime": 100000}
    venue.fapiPrivateGetIncome.return_value = []
    nav = sample(venue, None)
    account["positions"] = []
    for ms in (106000, 7307000, 7313000):
        venue.fapiPublicGetTime.return_value = {"serverTime": ms}
        venue.fapiPrivateGetIncome.return_value = [flow(1, amount, 105000)] if ms == 106000 else []
        if ms == 7313000:
            account.update(totalMarginBalance=str(802 + amount), totalWalletBalance=str(802 + amount))
        nav = sample(venue, nav)
        assert (nav["value"], nav["peak"], nav["locked"]) == ("1", "1", False)
        assert len(nav["ledger"]) == int(ms == 7313000)
        assert len(nav.get("unposted", [])) == int(ms != 7313000)
        assert (nav["shares"], nav["sure"]) == ((str(802 + amount), True) if ms == 7313000 else ("802", False))


def test_delayed_transfers_keep_both_sides():
    # 先见两笔反向划转，再看到交收亏损及余额。份额应与三者同拍到齐完全相同。
    venue = Mock()
    account = dict(multiAssetsMargin=False, totalMarginBalance="802", totalWalletBalance="802",
                   positions=[dict(symbol="ETHUSDT", positionAmt="-0.1")])
    venue.fapiPrivateV2GetAccount.return_value = account
    venue.fapiPublicGetTime.return_value = {"serverTime": 100000}
    venue.fapiPrivateGetIncome.return_value = []
    nav = sample(venue, None)
    account["positions"] = []
    venue.fapiPrivateGetIncome.return_value = [flow(1, 401, 105000), flow(2, -201, 105001)]
    venue.fapiPublicGetTime.return_value = {"serverTime": 106000}
    nav = sample(venue, nav)
    assert not nav["sure"] and nav["shares"] == "802"
    account.update(totalWalletBalance="902", totalMarginBalance="902")
    venue.fapiPrivateGetIncome.return_value = [flow(3, -100, 105002, "REALIZED_PNL")]
    venue.fapiPublicGetTime.return_value = {"serverTime": 112000}
    nav = sample(venue, nav)
    assert nav["sure"] and Fraction(nav["shares"]) == 802 + Fraction(401 * 802, 702) - 201
    assert nav["peak"] == "1" and not nav["locked"] and len(nav["ledger"]) == 2


def test_fee_after_two_hours_of_waiting():
    venue = Mock()
    account = dict(multiAssetsMargin=False, totalMarginBalance="100", totalWalletBalance="100", positions=[])
    venue.fapiPrivateV2GetAccount.return_value = account
    nav = None
    # 同一笔划入一直未到，先扣手续费，下一拍才见流水。划入只在到账时增份额。
    for ms, wallet, rows in [(100000, 100, []), (106000, 100, [flow(1, 20)]), (7307000, 99, []),
                             (7313000, 99, [flow(2, -1, 7306000, "COMMISSION")]), (7319000, 119, [flow(2, -1, 7306000, "COMMISSION")])]:
        venue.fapiPublicGetTime.return_value = {"serverTime": ms}
        venue.fapiPrivateGetIncome.return_value = rows
        account.update(totalMarginBalance=str(wallet), totalWalletBalance=str(wallet))
        nav = sample(venue, nav)
        assert not nav["locked"] and nav["sure"] == (ms in (100000, 7319000))
        if wallet < 119: assert nav["shares"] == "100"
    assert nav["value"] == "99/100" and Fraction(nav["shares"]) == 100 + Fraction(2000, 99)

def snapshot(venue, old, balance, equity, quantity, *rows):
    venue.fapiPublicGetTime.return_value = {"serverTime": old["ms"] + 1000 if old else 100000}
    venue.fapiPrivateV2GetAccount.return_value = dict(
        totalMarginBalance=str(equity), totalWalletBalance=str(balance), multiAssetsMargin=False,
        positions=[dict(symbol="BTCUSDT", positionAmt=str(quantity))] if quantity else [])
    venue.fapiPrivateGetIncome.return_value = list(rows)
    return sample(venue, old)


def test_cash_before_transfer_keeps_settled_peak():
    ex = Mock()
    old = snapshot(ex, None, 100, 100, 2)
    rows = flow(1, 5), flow(2, 10, kind="REALIZED_PNL")
    peak = snapshot(ex, old, 110, 130, 1, *rows)
    assert (peak["peak"], peak["sure"]) == ("13/10", False)
    assert snapshot(ex, peak, 115, 105, 1, *rows)["locked"]


def test_close_with_existing_float_before_pnl():
    ex = Mock()
    old = snapshot(ex, None, 100, 100, 1)
    top = snapshot(ex, old, 100, 130, 1)
    sold = snapshot(ex, top, 130, 130, 0)
    assert (sold["value"], sold["locked"], sold["sure"]) == ("13/10", False, False)
    paid = snapshot(ex, sold, 130, 130, 0, flow(1, 30, ms=101100, kind="REALIZED_PNL"))
    assert paid["sure"] and not paid["locked"] and paid["shares"] == "100"


@pytest.mark.parametrize("first", [-25, 50])
def test_opposite_credits_post_separately(first):
    ex = Mock()
    rows = flow(1, -25), flow(2, 50)
    old = snapshot(ex, None, 100, 100, 0)
    wait = snapshot(ex, old, 100, 100, 0, *rows)
    one = snapshot(ex, wait, 100 + first, 100 + first, 0, *rows)
    assert (one["shares"], one["value"], one["locked"], one["sure"]) == (str(100 + first), "1", False, False)
    both = snapshot(ex, one, 125, 125, 0, *rows)
    assert (both["shares"], both["value"], both["locked"], both["sure"]) == ("125", "1", False, True)
    assert len(both["ledger"]) == 2


def test_rollback_does_not_skip_uncredited_withdrawal():
    ex = Mock()
    old = snapshot(ex, None, 100, 100, 0)
    row = flow(1, -25)
    wait = snapshot(ex, old, 100, 100, 0, row)
    assert not wait["sure"] and wait["ledger"] == old["ledger"]
    # 旧版只看已入账的 ledger，重读划转时也应当能认到这一笔。
    legacy = {k: v for k, v in wait.items() if k in old}
    paid = snapshot(ex, legacy, 75, 75, 0, row)
    assert (paid["shares"], paid["value"], paid["locked"], paid["sure"]) == ("75", "1", False, True)

def test_cursor_keeps_waiting_transfer_reachable_by_previous_guard():
    ex = Mock()
    row = flow(1, -25)
    old = snapshot(ex, None, 100, 100, 0)
    wait = snapshot(ex, old, 100, 100, 0, row)
    ex.fapiPublicGetTime.return_value = {"serverTime": 7330000}
    pending = sample(ex, wait)
    assert pending["at"] == 7330 and not pending["sure"]
    assert pending["ms"] + 1 - 7200000 <= row["time"]
    # 开始时钟不能退到上一次实际读数之前。
    ex.fapiPublicGetTime.return_value = {"serverTime": 7329999}
    with pytest.raises(ValueError):
        sample(ex, pending)
