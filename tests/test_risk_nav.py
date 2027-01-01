import json
from unittest.mock import Mock
from fractions import Fraction
import pytest
from ops.risk.halt import follows, sample_balance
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


def account(beats, rows):
    """逐拍给（权益, 钱包, 仓量），rows 是（第几拍查得到, 类型, 金额, 发生在第几拍）。取数抛错就当场失败。"""
    ex, nav, out = Mock(), None, []
    for i, (equity, wallet, amount) in enumerate(beats):
        ex.fapiPublicGetTime.return_value = {"serverTime": 100000 + 6000 * i}
        ex.fapiPrivateV2GetAccount.return_value = dict(
            multiAssetsMargin=False, totalMarginBalance=str(equity), totalWalletBalance=str(wallet),
            positions=[dict(symbol="ETHUSDT", positionAmt=amount, isolated=True)] if amount else [])
        ex.fapiPrivateGetIncome.side_effect = lambda q: [
            flow(n, value, 99000 + 6000 * at, kind) for n, (seen, kind, value, at) in enumerate(rows)
            if i >= seen and q["startTime"] <= 99000 + 6000 * at <= q["endTime"]]
        nav = json.loads(json.dumps(sample(ex, nav)))
        out.append(nav)
        if nav["locked"]: break
    return out


def follow(beats, rows):
    return account([(*b, "0.5") for b in beats], rows)


@pytest.mark.parametrize("last,stop", [("156", True), ("156.01", False)])
def test_resume_pending_credit_peak(last, stop):
    # 复机后同仓，入账性质尚未核清。按划转或交收，从 195 跌到 156 都已回撤两成。
    ex = Mock()
    ex.fapiPrivateGetIncome.return_value = []
    nav = dict(follow([(100, 100)], [])[0], resume_peak=True)
    for i, equity in enumerate(("150", "195", last), 1):
        ex.fapiPublicGetTime.return_value = {"serverTime": 100000 + 6000 * i}
        ex.fapiPrivateV2GetAccount.return_value = dict(
            multiAssetsMargin=False, totalMarginBalance=equity, totalWalletBalance="150",
            positions=[dict(symbol="ETHUSDT", positionAmt="0.5", isolated=True)])
        nav, _ = sample_balance(ex, json.loads(json.dumps(nav)), line=True, beat={})
        assert not nav["sure"] and nav["locked"] == (i == 3 and stop)
    assert nav["peak"] == "13/10"


@pytest.mark.parametrize("offset", ["-0.01", "0", "0.01"])
@pytest.mark.parametrize("lag", range(8))
@pytest.mark.parametrize("amount", [-35, 50])
def test_late_transfer_keeps_units(amount, lag, offset):
    # 平价划转，钱包当拍变、回执晚到。峰值 1.30，末拍恰在线上或差一分钱。回执没到也按同一条线判。
    units = 100 + amount
    values = [units * Fraction(p, 100) for p in (100, 130, 118, 117, 116, 115, 104)]
    values[-1] += Fraction(offset)
    navs = follow([(100, 100), *[(v, units) for v in values]], [(1 + lag, "TRANSFER", amount, 1)])
    last, stop = navs[-1], Fraction(offset) <= 0
    assert len(navs) == 8 and last["locked"] == stop
    assert [n["sure"] for n in navs[1:]] == [i >= lag for i in range(7)]
    peaks = [Fraction(n["peak"]) for n in navs]
    assert peaks == sorted(peaks)
    if lag < 7:
        assert (Fraction(last["shares"]), peaks[-1]) == (units, Fraction(13, 10))
        assert Fraction(last["value"]) == values[-1] / units


@pytest.mark.parametrize("late", [2, 3])
def test_late_transfer_and_fee(late):
    # 两笔划转隔一拍到账，资金费夹在中间。各按自己那一拍计份，资金费算亏。
    rows = [(1 + late, "TRANSFER", 50, 1), (2 + late, "FUNDING_FEE", -1, 2), (3 + late, "INTERNAL_TRANSFER", -30, 3)]
    beats = [(100, 100), (150, 150), (164, 149), (134, 119), (134, 119), (134, 119), (134, 119), (134, 119)]
    nav = follow(beats, rows)[-1]
    units = 150 - 30 / Fraction(164, 150)
    assert nav["sure"] and Fraction(nav["shares"]) == units and Fraction(nav["value"]) == 134 / units


def test_transfer_right_after_internal_transfer():
    # 内部划转当拍计份、下一拍才复核完。这时又转出且回执晚到，也按转出那一拍计份。
    beats = [(100, 100), (150, 150), (120, 120), (156, 120), (132, 120), (126, 120), (124, 120)]
    navs = follow(beats, [(1, "INTERNAL_TRANSFER", 50, 1), (5, "TRANSFER", -30, 2)])
    assert [n["sure"] for n in navs] == [True, False, False, False, False, True, True] and navs[-1]["locked"]
    assert (navs[-1]["shares"], navs[-1]["peak"]) == ("120", "13/10")


def test_unexplained_wallet_loss_still_counts():
    # 一直没有回执的减少，两小时后照旧算亏。
    ex = Mock()
    ex.fapiPrivateGetIncome.return_value = []
    nav = None
    for now, equity in ((100000, 100), (106000, 79), (112000, 79), (7400000, 79)):
        ex.fapiPublicGetTime.return_value = {"serverTime": now}
        ex.fapiPrivateV2GetAccount.return_value = dict(
            multiAssetsMargin=False, totalMarginBalance=str(equity), totalWalletBalance=str(equity), positions=[])
        nav = sample(ex, nav)
        assert nav["locked"] == (now == 7400000)
    assert nav["value"] == "79/100"


def test_late_transfer_after_peak_reset():
    # 全停解除后峰值从当时净值重算，先前留下的峰值不能再抬回来。恢复时换过份额的，线不能变晚。
    beats = [(100, 100), (150, 150), (195, 150), (177, 150)]
    nav = follow(beats, [(3, "TRANSFER", 50, 1)])[-1]
    pending = follow(beats, [])[-1]
    for old, value in ((nav, "118/100"), (pending, pending["value"])):
        ex = Mock()
        ex.fapiPublicGetTime.return_value = {"serverTime": 124000}
        ex.fapiPrivateV2GetAccount.return_value = dict(
            multiAssetsMargin=False, totalMarginBalance="177", totalWalletBalance="150",
            positions=[dict(symbol="ETHUSDT", positionAmt="0.5", isolated=True)])
        ex.fapiPrivateGetIncome.return_value = []
        again = sample(ex, dict(old, peak=value, value=value))
        assert Fraction(again["peak"]) == Fraction(value) and not again["locked"]
    ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "156"
    moved = dict(nav, shares="140", value="177/140", peak="13/10")
    assert sample(ex, moved)["locked"]


PNL = "REALIZED_PNL"


@pytest.mark.parametrize("beats,rows,stop,units", [
    # 出金没回执时止盈，盈利分两次才查全，或先减后平。都没有回撤，不停。
    ([(100, 100, "1"), ("113.3", 100, "1"), ("33.3", 20, "1"), ("33.3", "33.3", ""), ("33.3", "33.3", "")],
     [(4, "TRANSFER", -80, 2), (3, PNL, "5.3", 3), (4, PNL, 8, 3)], None, None),
    ([(100, 100, "1"), (120, 100, "1"), (60, 40, "1"), (60, 48, "0.6"), (60, 60, ""), (60, 60, "")],
     [(5, "TRANSFER", -60, 2), (3, PNL, 8, 3), (5, PNL, 12, 4)], None, 50),
    # 平了又开回同样的仓，盈利一笔都没查到。回撤一成四，不停。
    ([(100, 100, "1"), ("113.102", 100, "1"), ("63.102", 50, "1"), ("54.241", "54.241", "1")],
     [(9, "TRANSFER", -50, 2), (9, PNL, "4.241", 3)], None, None),
    # 入金没回执时大亏平仓又开，亏损只查到一部分。真亏到线，当拍停。
    ([(100, 100, "1"), ("88.4", 100, "1"), ("288.4", 300, "1"), (248, 248, "1")],
     [(9, "TRANSFER", 200, 2), (3, PNL, -21, 3), (9, PNL, -31, 3)], 3, None),
    # 入金远大于原权益，回执只到一部分也要一直有净值可判。末拍从 1.3 回撤到 1.03，停。
    ([(100, 100, "1"), (1000, 1000, "1"), (890, 1000, "1"), (910, 1000, "1"), (1300, 1000, "1"), (1030, 1000, "1")],
     [(3, "TRANSFER", 900, 1)], 5, 1000),
    ([(100, 100, "1"), (300, 300, "1"), (250, 250, "1"), (225, 250, "1"), (225, 250, "1"), (200, 250, "1")],
     [(9, "TRANSFER", 200, 1), (3, "TRANSFER", -50, 2)], 5, None),
    # 几乎转空又转入，先只查到转出。末拍从 305 跌到 243，停。
    ([(100, 100, "1"), (5, 5, "1"), (305, 305, "1"), (250, 305, "1"), (250, 305, "1"), (250, 305, "1"), (243, 305, "1")],
     [(4, "TRANSFER", -95, 1), (9, "TRANSFER", 300, 2)], 6, None),
    # 出金额恰好等于止盈额，盈利先到。账面抵平也没有回撤，不停。
    ([(100, 100, "1"), (120, 100, "1"), (100, 80, "1"), (100, 100, ""), (100, 100, ""), (100, 100, ""), (100, 100, "")],
     [(6, "TRANSFER", -20, 2), (3, PNL, 10, 3), (4, PNL, 10, 3)], None, None),
    ([(100, 100, "1"), (122, 100, "1"), (127, 105, "1"), (105, 83, "1"), *[(105, 105, "")] * 4],
     [(4, "TRANSFER", 5, 2), (7, "TRANSFER", -22, 3), (4, PNL, 11, 4), (5, PNL, 11, 4)], None, None),
    # 先只查到转出，下一拍两笔都到，同拍又减仓、亏损晚一拍才查到。102 份从 1.2 恰好回撤到 0.96，当拍停，不等下一拍反弹。
    ([(100, 100, "1"), (120, 100, "1"), (202, 202, "1"), (102, 102, "1"), (102, 102, "1"), ("97.92", 100, "0.5"), (110, 100, "0.5")],
     [(5, "TRANSFER", 102, 2), (4, "TRANSFER", -100, 3), (6, PNL, -2, 5)], 5, None),
    # 只查到转出，又无盈亏减仓，划入还没查到。同样到 0.96 当拍停。
    ([(100, 100, "1"), (120, 100, "1"), (202, 202, "1"), (102, 102, "1"), (102, 102, "0.5"), ("97.92", 102, "0.5")],
     [(9, "TRANSFER", 102, 2), (3, "TRANSFER", -100, 3)], 5, None),
    # 只查到转出，减仓盈利还没到，那一拍净值新高 1.02。下一拍 0.816 恰好到线，停。
    ([(100, 100, "1"), (202, 202, "1"), (82, 82, "1"), ("83.64", "82.41", "0.75"), ("66.912", "82.41", "0.75")],
     [(4, "TRANSFER", 102, 1), (2, "TRANSFER", -120, 2), (4, PNL, "0.41", 3)], 4, 82),
    # 划转在 0.9 时发生，回执分两拍到，又亏着减仓。真值没低过 0.808，后来的权益不能给先前的划转定价，不停。
    ([(100, 100, "1"), (90, 100, "1"), (40, 50, "1"), (42, 50, "1"), ("38.64", 50, "1"), ("36.708", "46.677", "0.75"),
      ("39.645", "46.677", "0.75"), ("41.627", "46.677", "0.75"), ("35.911", "35.911", "")],
     [(5, "TRANSFER", 50, 2), (4, "TRANSFER", -100, 2), (7, PNL, "-3.323", 5), (8, PNL, "-10.766", 8)], None, Fraction(400, 9)),
    # 只查到转出，又划入一笔也没回执，像盈利也像划转。按划转到了线就停。
    ([(100, 100, "1"), (300, 300, "1"), (150, 150, "1"), (200, 200, "1"), (160, 200, "1")],
     [(9, "TRANSFER", 200, 1), (2, "TRANSFER", -150, 2), (9, "TRANSFER", 50, 3)], 4, None),
    # 同一拍一进一出，只有转出晚一拍查到。齐了以后按那一拍的权益计份，不拿涨过的权益。
    ([(100, 100, "1"), (150, 150, "1"), (180, 150, "1"), (165, 150, "1")],
     [(3, "TRANSFER", 200, 1), (2, "TRANSFER", -150, 1)], None, 150),
    # 只查到转出以后，减仓同拍又划入或转出，回执和盈亏都晚到。说不清是哪样，不能抬峰值，也不能当成亏损。
    ([(100, 100, "1"), (300, 300, "1"), (150, 150, "1"), (250, 250, "1"), *[(404, 402, "0.5")] * 4],
     [(3, "TRANSFER", 200, 1), (2, "TRANSFER", -150, 2), (5, "TRANSFER", 100, 3), (6, PNL, 2, 4), (7, "TRANSFER", 150, 4)],
     None, 250 + Fraction(37500, 254)),
    ([(100, 100, "1"), (469, 469, "1"), (157, 157, "1"), (338, 338, "1"), (468, "465.75", "0.75")],
     [(4, "TRANSFER", 369, 1), (2, "TRANSFER", -312, 2), (3, "TRANSFER", 181, 3), (4, "TRANSFER", 200, 4), (5, "TRANSFER", -73, 4), (5, PNL, "0.75", 4)],
     None, None),
    # 只查到转出时又亏着减仓，亏损没到，和转出分不清。先算盈亏，40 份恰好到 0.8，当拍停。
    ([(100, 100, "1"), (300, 300, "1"), (40, 40, "1"), (32, 36, "0.5"), (40, 36, "0.5")],
     [(6, "TRANSFER", 200, 1), (2, "TRANSFER", -260, 2), (6, PNL, -4, 3)], 3, None),
    # 只查到转出以后减仓盈利，盈利回执没到但账已对平，峰值要跟上。从 1.1 回撤到 0.88，停。
    ([(100, 100, "1"), (52, 52, "1"), (52, 52, "1"), (52, 52, "1"), ("54.6", "53.3", "0.5"), ("57.2", "53.3", "0.5"), ("45.76", "53.3", "0.5")],
     [(4, "TRANSFER", 102, 1), (2, "TRANSFER", -150, 1), (9, PNL, "1.3", 4)], 6, None),
    # 只查到转出时无盈亏减仓，回执到齐后要能对平，不能一直停发。
    ([(100, 100, "1"), (150, 150, "1"), (50, 50, "1"), (50, 50, "0.25"), (51, 50, "0.25"), (52, 50, "0.25")],
     [(5, "TRANSFER", 50, 1), (2, "TRANSFER", -100, 2)], None, 50),
    # 划入以前权益已经是负的，当拍停，不能让新划入的钱盖过去。
    ([(100, 100, "1"), (125, 235, "1"), (125, 235, "1")], [(1, "TRANSFER", 140, 1), (2, "TRANSFER", -5, 1)], 1, None),
    # 减仓当拍已经亏了 27，划转核清后交收仍在途。150 份跌到 120 当拍停，不等反弹。
    ([(100, 100, "1"), (300, 300, "1"), (150, 150, "1"), (123, 123, "0.5"), (123, 123, "0.5"), (120, 123, "0.5"), (123, 123, "0.5")],
     [(4, "TRANSFER", 200, 1), (2, "TRANSFER", -150, 2), (6, PNL, -27, 3)], 5, None),
    # 第一次减仓已核平，下一拍再次减仓亏 30。到线当拍停，不等第二次交收回执。
    ([(100, 100, "1"), (300, 300, "1"), (150, 150, "1"), (150, 150, "0.5"), *[(120, 120, "0.25")] * 3],
     [(6, "TRANSFER", 200, 1), (2, "TRANSFER", -150, 2), (3, PNL, "0.01", 3), (3, "COMMISSION", "-0.01", 3), (5, PNL, -30, 4)],
     4, None),
])
def test_late_transfer_with_trades(beats, rows, stop, units):
    navs = account(beats, rows)
    assert (len(navs) - 1 if navs[-1]["locked"] else None) == stop
    if units: assert Fraction(navs[-1]["shares"]) == units
    peaks = [Fraction(n["peak"]) for n in navs]
    assert peaks == sorted(peaks)


def test_late_transfer_after_unlock():
    # 待核时全停，解除后峰值设成当时净值。先前的峰值不能接回来。
    navs = account([(100, 100, "1"), (200, 200, "1"), (240, 200, "1"), (190, 200, "1")], [])
    assert navs[-1]["locked"]
    old = account([(100, 100, "1"), (200, 200, "1"), (240, 200, "1"), (224, 200, "1")], [])[-1]
    old.update(locked=False, peak=old["value"])
    ex = Mock()
    ex.fapiPublicGetTime.return_value = {"serverTime": 124000}
    ex.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, totalMarginBalance="224", totalWalletBalance="200",
        positions=[dict(symbol="ETHUSDT", positionAmt="1", isolated=True)])
    ex.fapiPrivateGetIncome.return_value = []
    assert sample(ex, old)["peak"] == old["peak"]


@pytest.mark.parametrize("amount,deposit", [("29.99", 6), ("30", 6), ("40", 6), ("40", 4)])
def test_withdrawal_after_partial_receipt_and_reduction(amount, deposit):
    # 减仓的已实现盈亏和手续费抵平，下一拍只转出。逐拍从序列化的账接着算，回执齐后核份额。
    units = 150 - Fraction(amount)
    beats = [(100, 100, "1"), (300, 300, "1"), (150, 150, "1"), (150, 150, "0.5"), *[(units, units, "0.5")] * 3]
    rows = [(deposit, "TRANSFER", 200, 1), (2, "TRANSFER", -150, 2), (6, PNL, "0.01", 3),
            (6, "COMMISSION", "-0.01", 3), (5, "TRANSFER", "-" + amount, 4)]
    navs = account(beats, rows)
    assert not any(n["locked"] for n in navs)
    assert not any(n["sure"] for n in navs[1:max(deposit, 5)])
    full = navs[-1]
    assert full["sure"] and Fraction(full["shares"]) == units and full["value"] == full["peak"] == "1"


@pytest.mark.parametrize("deposit", [4, 6])
@pytest.mark.parametrize("pnl", [-1, 1])
def test_withdrawal_after_unconfirmed_pnl(pnl, deposit):
    # 减仓当拍的钱包变动是盈亏，下一拍的转出按减仓后的净值计份。两笔回执都晚到。
    before, after = 150 + pnl, 110 + pnl
    beats = [(100, 100, "1"), (300, 300, "1"), (150, 150, "1"), (before, before, "0.5"), *[(after, after, "0.5")] * 3]
    rows = [(deposit, "TRANSFER", 200, 1), (2, "TRANSFER", -150, 2), (6, PNL, pnl, 3), (5, "TRANSFER", -40, 4)]
    nav = account(beats, rows)[-1]
    assert not nav["locked"] and nav["sure"]
    assert Fraction(nav["shares"]) == Fraction(150 * after, before)
    assert Fraction(nav["value"]) == Fraction(before, 150)


def test_partial_receipt_keeps_book():
    # 只查到大额转出。账留在原处不发许可，到线照停；已停的不拿半截回执续账，回执到齐才算得出。
    beats = [(100, 100, "1"), (300, 300, "1"), (150, 150, "1")]
    rows = [(9, "TRANSFER", 200, 1), (2, "TRANSFER", -150, 2)]
    before, held = account(beats, rows)[1:]
    assert all(held[k] == before[k] for k in ("shares", "value", "peak", "ledger", "wallet", "held", "away"))
    assert not held["sure"] and not held["locked"]
    assert follows(before, held)  # 主账这时写不进，补存的附档下一拍要接得上
    halted = account([*beats, (120, 150, "1")], rows)[-1]
    assert halted["locked"] and halted["ledger"] == before["ledger"]
    ex = Mock()
    ex.fapiPublicGetTime.return_value = {"serverTime": 124000}
    ex.fapiPrivateV2GetAccount.return_value = dict(
        multiAssetsMargin=False, totalMarginBalance="120", totalWalletBalance="150",
        positions=[dict(symbol="ETHUSDT", positionAmt="1", isolated=True)])
    ex.fapiPrivateGetIncome.return_value = [flow(1, -150, 111000, "TRANSFER")]
    with pytest.raises(ValueError): sample(ex, halted)
    ex.fapiPrivateGetIncome.return_value.append(flow(0, 200, 105000, "TRANSFER"))
    full = sample(ex, halted)
    assert full["locked"] and full["sure"] and (full["shares"], full["value"]) == ("150", "4/5")
