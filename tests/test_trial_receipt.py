"""本机核账只使用合成交易库、离线交易所和 Freqtrade 原生交易对象。"""
import json
from datetime import datetime, UTC
from fractions import Fraction
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from freqtrade.enums import RunMode
from freqtrade.persistence import KeyValueStore, Order, Trade, init_db
from test_book import START, HOUR, exported, sold, exchange
from test_lead_limit import strategy, trade


@pytest.fixture
def closed(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVE_GUARD", "1")
    root = tmp_path / "risk"
    root.mkdir()
    t = exported(sold("-.01", "LeadLimit", "stoploss_on_exchange")) | dict(strategy="LeadLimit", leverage=10)
    t["orders"][0].update(is_open=False, order_timestamp=START, order_type="limit", price=100)
    api = exchange()
    rows = api.fapiPrivateGetIncome.side_effect({})
    beat = {"income": (START - HOUR, t["close_timestamp"] + 1, rows)}
    guard = SimpleNamespace(real=True, read_after=0, trial_api=api, beat=beat)
    client = Mock()
    client.trade.return_value = t
    return root, client, guard, t


def test_trial_export(closed, monkeypatch):
    from ops.risk import trial
    root, client, guard, t = closed
    init_db("sqlite://")
    bot = strategy(RunMode.LIVE)
    bot.config["user_data_dir"] = root.parent
    item = trade(t["pair"], short=True, key="7")
    item.id = t["trade_id"]
    item.is_open, item.close_profit_abs = False, 999.
    item.open_date = datetime.fromtimestamp(START / 1000, UTC)
    item.close_date = datetime.fromtimestamp(t["close_timestamp"] / 1000, UTC)
    item.orders.append(Order(ft_order_side="stoploss", ft_pair=item.pair, ft_is_open=False, ft_amount=.1,
                             ft_price=100., order_id="80", status="closed", filled=.1, average=100., cost=10.,
                             order_filled_date=item.close_date))
    Trade.session.add(item)
    Trade.commit()
    KeyValueStore.store_value("trial.LeadLimit", START // 1000)
    now = t["close_timestamp"] // 1000 + 18
    monkeypatch.setattr("time.time", lambda: now)
    monkeypatch.setattr(trial, "time_ns", lambda: now * 10**9)
    pair = "BTC/USDT:USDT"
    assert not bot._trial("LeadLimit", pair)
    trial.settle(root, client, guard, [t])
    assert bot._paid_return(item, now) == Fraction(-1, 1000)
    assert bot._trial("LeadLimit", pair)
    guard.trial_api.fapiPrivateGetIncome.assert_not_called()
    guard.trial_api.reset_mock()
    trial.settle(root, client, guard, [t])
    assert not guard.trial_api.method_calls
    assert client.trade.call_count == 1


@pytest.mark.parametrize("short", [True, False])
def test_trial_fee(closed, short):
    from ops.risk import trial
    root, client, guard, t = closed
    t["is_short"] = short
    t["orders"][0]["ft_order_side"] = "sell" if short else "buy"
    api = guard.trial_api
    f = api.fapiPrivateGetUserTrades.side_effect({})
    f[0].update(qty=".04", quoteQty="4", commission=".002", side="SELL" if short else "BUY")
    f[1]["side"] = "BUY" if short else "SELL"
    api.fapiPrivateGetUserTrades.side_effect = lambda _: [f[0], dict(f[0], id="4", qty=".06", quoteQty="6", commission=".003"), f[1]]
    moment = START + 2 * HOUR
    t["close_timestamp"] = moment + 2500
    f[1]["time"] = t["close_timestamp"]
    # 04:00 交收，平仓时实付和原生净额分开核。
    funding = ".002" if short else "-.002"
    bills = guard.beat["income"][2]
    bills[0].update(income="-.002")
    bills[1].update(time=t["close_timestamp"])
    bills.append(dict(bills[0], income="-.003", tranId="4"))
    bills.append(dict(bills[1], incomeType="FUNDING_FEE", time=moment, income=funding, tranId="9"))
    api.fapiPublicGetFundingRate.side_effect = lambda _: [
        dict(symbol="AAVEUSDT", fundingTime=START + h*HOUR, fundingRate=".0002") for h in (-2, 2, 6)]
    guard.beat.clear()
    api.fapiPrivateGetIncome.side_effect = lambda _: bills
    trial.settle(root, client, guard, [t])
    receipt = json.loads((root / "trial-2.json").read_bytes())
    assert receipt["quote"] == "10" and receipt["net"] == ("-0.008" if short else "-0.012")
    assert not getattr(guard, "ex", None)


@pytest.mark.parametrize("mode", ["演练", "退避", "未平", "其他标签", "缺费", "不同交易", "重复"])
def test_trial_source(closed, mode, monkeypatch):
    from ops.risk import trial
    root, client, guard, t = closed
    if mode == "演练": monkeypatch.setenv("LIVE_GUARD", "0")
    if mode == "退避": guard.read_after = 10**11
    if mode == "未平": t["is_open"] = True
    if mode == "其他标签": t["enter_tag"] = "other"
    if mode == "不同交易": client.trade.return_value = dict(t, close_rate=95)
    if mode == "缺费": guard.beat["income"][2].pop()
    trial.settle(root, client, guard, [t,t] if mode == "重复" else [t])
    assert not list(root.glob('trial-*'))
    if mode != "缺费": assert not guard.trial_api.method_calls
    if mode == "缺费":
        guard.beat.clear()
        monkeypatch.setattr(trial, "time_ns", lambda: guard.trial_retry[2][0])
        trial.settle(root, client, guard, [t])
        assert (root / "trial-2.json").is_file()


def test_trial_session(closed):
    from ops.risk import trial
    root, client, guard, t = closed
    base = Mock()
    guard.request_with_backoff = Mock()
    guard.trial_api.session = SimpleNamespace(request=base)
    trial.settle(root, client, guard, [t])
    wrapped = guard.trial_api.session.request
    wrapped("GET", "public")
    guard.request_with_backoff.assert_called_once_with("GET", "public", _request=base)
    assert wrapped is not base
    assert not base.called


def test_trial_snapshot(closed):
    from ops.risk import trial
    root, client, guard, t = closed
    rows = guard.beat["income"][2]
    rows.append(dict(rows[0], symbol="OTHERUSDT"))
    trial.settle(root, client, guard, [t])
    path = root / "trial-2.json"
    assert json.loads(path.read_bytes())["net"] == "-0.01"
    guard.trial_api.fapiPrivateGetIncome.assert_not_called()
    # 跨过当前页，只取这笔明细；已有凭证的订单摘要不符也要能补正。
    path.write_text(json.dumps(dict(json.loads(path.read_bytes()), orders="旧")))
    guard.beat["income"] = START+1, t["close_timestamp"]+1, rows
    trial.settle(root, client, guard, [t])
    guard.trial_api.fapiPrivateGetIncome.assert_called_once()
    assert json.loads(path.read_bytes())["orders"] != "旧"


def test_local_export(closed, monkeypatch):
    from ops.risk import halt
    root, client, guard, t = closed
    client.trades.return_value = {"trades": [t]}
    client.status.return_value = []
    # 一轮即退，验证没有 Mac 的进程调用也能在本地落盘。
    monkeypatch.setattr(halt.time, "sleep", Mock(side_effect=SystemExit))
    with pytest.raises(SystemExit):
        halt.export(root, client, guard)
    assert json.loads((root / "trades.json").read_bytes()) == [t]
    assert json.loads((root / "trial-2.json").read_bytes())["net"] == "-0.01"


@pytest.mark.parametrize("mode", range(5))
def test_trial_schedule(closed, monkeypatch, mode):
    from ops.risk import trial
    root, client, guard, t = closed
    clock = [t["close_timestamp"] * 10**6 + 10**9]
    monkeypatch.setattr(trial, "time_ns", lambda: clock[0])
    guard.halted = mode == 1
    guard.naked = {"A": (1, 0 if mode == 2 else None)}
    if mode == 3:
        guard.beat["meter"] = (clock[0] // 10**6, {"x-mbx-used-weight-1m": "2390"})
    if mode == 4:
        client.trade.side_effect = ValueError
    else:
        client.trade.side_effect = lambda number: dict(t, trade_id=number)
    orders = [t, dict(t, trade_id=3)]
    trial.settle(root, client, guard, orders)
    if mode in (1, 2, 3):
        assert not client.trade.called
        return
    assert client.trade.call_count == 1
    for i in range(1, 7):
        clock[0] += 15 * 10**9
        trial.settle(root, client, guard, orders)
    if mode == 4:
        assert [call.args[0] for call in client.trade.call_args_list] == [2, 3, 2, 3, 2]
    else:
        assert len(list(root.glob("trial-*.json"))) == 2


def test_trial_income_period(closed, monkeypatch):
    from ops.risk import trial
    root, client, guard, t = closed
    orders = [t, dict(t, trade_id=3)]
    client.trade.side_effect = lambda number: dict(t, trade_id=number)
    guard.beat.clear()
    now = t["close_timestamp"] * 10**6 + 10**9
    for seconds, expected in ((0, 1), (15, 1), (45, 1), (60, 2)):
        monkeypatch.setattr(trial, "time_ns", lambda: now + seconds * 10**9)
        trial.settle(root, client, guard, orders)
        assert guard.trial_api.fapiPrivateGetIncome.call_count == expected
        assert len(list(root.glob("trial-*.json"))) == expected
