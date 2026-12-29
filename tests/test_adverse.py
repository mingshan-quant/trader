"""原生缺口：Freqtrade 回测按开盘价、止损价和 ROI 价记成交，不按同一分钟的最不利价复算。这里用原生回测造出到期、止损、移动止损、ROI、离场信号、回测时段到头六种退出，核复算结果，再逐项改错，看报在哪一项。
主线这份会拿去跑后来的 PR，所以策略和配置都自带，只借同目录 test_native.py 的固定市场规格起回测，换生产策略不会误红。分钟行情只有 2024-04-26 和 2024-07-22 两个 UTC 日。"""
import csv, json, runpy, shutil, subprocess, sys, pytest
import pandas as pd
from pathlib import Path
from freqtrade.data.btanalysis import load_backtest_stats

HERE = Path(__file__).parent
CONFIG = dict(
    strategy="Probe", timeframe="1h", stoploss=-0.05, minimal_roi={}, side="short", leave=None, max_open_trades=1,
    trading_mode="futures", margin_mode="isolated", stake_currency="USDT", stake_amount=10,
    exchange=dict(name="binance", pair_whitelist=["AAVE/USDT:USDT"]), pairlists=[dict(method="StaticPairList")],
    entry_pricing=dict(price_side="other", use_order_book=True), exit_pricing=dict(price_side="other", use_order_book=True),
    order_types=dict(entry="market", exit="market", stoploss="market", stoploss_on_exchange=True, stoploss_price_type="mark"))
# 零点那根收线后开仓，01:00 成交，21:00 到期。leave 写几点，几点那根收线就给离场信号。
PROBE = """from freqtrade.strategy import IStrategy
class Probe(IStrategy):
    can_short = True
    def populate_indicators(self, bars, metadata):
        return bars
    def populate_entry_trend(self, bars, metadata):
        return bars.assign(**{"enter_" + self.config["side"]: (bars.date.dt.hour == 0).astype(int)})
    def populate_exit_trend(self, bars, metadata):
        return bars.assign(**{"exit_" + self.config["side"]: (bars.date.dt.hour == self.config["leave"]).astype(int)})
    def custom_exit(self, pair, trade, current_time, **kwargs):
        return current_time.hour == 21 and "elapsed"
"""
# 同一笔每次改错一项，要报在那一项上。头一条和末一条改得导出自身前后一致，只有行情能揭穿；改止损那条是放宽过的。
WRONG = [
    ("成交时间与行情", lambda t: {**{k: t[k] + 3600000 for k in ("open_timestamp", "close_timestamp")},
                         "orders": [{**v, "order_filled_timestamp": v["order_filled_timestamp"] + 3600000} for v in t["orders"]]}),
    ("持时", lambda t: {"exit_reason": "elapsed", "close_timestamp": t["close_timestamp"] - 60000}),
    ("买卖方向", lambda t: {"is_short": not t["is_short"]}),
    ("费率或止损", lambda t: {"fee_close": 0.0004}),
    ("费率或止损", lambda t: {"stop_loss_abs": 1e9 * t["is_short"]}),
    ("原生净额", lambda t: {"profit_abs": t["profit_abs"] + 1e-6}),
    ("资金费", lambda t: {k: t[k] + 1e-6 for k in ("funding_fees", "profit_abs")}),
]


# 每行依次为时段、改动的配置、原生退出原因、复算用的离场分钟、净额。
@pytest.mark.parametrize("period,change,reason,out,net", [
    ("20240426-20240427", {}, "elapsed", "21:00", -0.10375918),
    ("20240722-20240723", {}, "elapsed", "21:00", 0.30559903),
    ("20240722-20240723", {"stoploss": -0.006}, "stop_loss", "01:06", -0.0889095),  # 两分钟后还有更高价，不读
    ("20240426-20240427", {"stoploss": -0.0252, "side": "long"}, "stop_loss", "13:20", -0.2368176),  # MARK 没碰到止损也按原生离场算，当成拿到 21:00 就成了赚
    ("20240426-20240427", {"stoploss": -0.0155}, "elapsed", "14:13", -0.1521719),  # 按不利入场价，MARK 先到止损
    ("20240722-20240723", {"stoploss": -0.052, "side": "long"}, "elapsed", "07:29", -0.535677),  # 做多同上
    ("1714089600-1714150800", {}, "force_exit", "17:00", -0.03372418),  # 回测时段到头，原生平掉
    ("20240722-20240723", {"minimal_roi": {"0": 0.03}}, "roi", "05:23", 0.252261),
    ("20240722-20240723", {"trailing_stop": True, "trailing_stop_positive": 0.015}, "trailing_stop_loss", "09:56", 0.32365963),
    ("20240426-20240427", {"leave": 15}, "exit_signal", "16:00", -0.01171318),  # 恰在交收那一分钟离场，这次资金费也算
])
def test_adverse(tmp_path, period, change, reason, out, net):
    (tmp_path / "Probe.py").write_text(PROBE)
    subprocess.run([sys.executable, HERE / "test_native.py", "backtesting", "-c", "-", "--userdir", tmp_path, "--strategy-path", tmp_path,
                    "--datadir", HERE / "fb", "--timerange", period, "--timeframe-detail", "1m", "--fee", "0.0005", "--cache", "none",
                    "--export", "trades"], input=json.dumps({**CONFIG, **change}), text=True, check=True)
    assert [(t["q"], t.get("reason"), t.get("out", "")[11:16], round(float(t["net"]), 8)) for t in csv.DictReader(subprocess.check_output(
        [sys.executable, "user_data/adverse.py", next(tmp_path.glob("backtest_results/*.zip")), HERE / "fb", "Probe", "1200",
         '{"AAVE/USDT:USDT":{"2024-04":0.01,"2024-07":0.01}}', "5"], text=True).splitlines())] == [("0.1", reason, out, net)]
    assert [str(pytest.raises(ValueError, list, runpy.run_path("user_data/adverse.py")["audit"](
        {**bt, "trades": [{**t, **wrong(t)}]}, CONFIG["order_types"], HERE / "fb", 0.01, 5, 1200)).value)
        for bt in load_backtest_stats(tmp_path / "backtest_results")["strategy"].values() for t in bt["trades"] for _, wrong in WRONG
    ] == [message for message, _ in WRONG]


@pytest.mark.parametrize("side,change,out,net", [("short", {}, "09:59", None), ("long", {}, "09:59", None), ("short", {"stoploss": -0.0078}, "01:07", -0.0869085)])
def test_contract_gone(tmp_path, side, change, out, net):
    # 合约 10:00 停了：归档拿停牌价、零成交填到底，标记价和资金费断了，原生拿到 21:00。按停以前那一小时里最不利的价算；停以前先碰到止损的，照旧按止损那一分钟。
    data = tmp_path / "data"
    shutil.copytree(HERE / "fb", data)
    end = pd.Timestamp("2024-07-22 10:00", tz="UTC")
    for file in (data / "futures").glob("AAVE*"):
        x = pd.read_feather(file)
        late = x.date >= end
        if file.stem.endswith(("-futures", "-1m-futures")):
            x.loc[late, ["open", "high", "low", "close"]] = x.close[~late].iloc[-1]
            x.loc[late, "volume"] = 0.
        elif file.stem.endswith("-1m-mark") or "funding" in file.stem: x = x[~late]
        x.reset_index(drop=True).to_feather(file)
    (tmp_path / "Probe.py").write_text(PROBE)
    subprocess.run([sys.executable, HERE / "test_native.py", "backtesting", "-c", "-", "--userdir", tmp_path, "--strategy-path", tmp_path, "--datadir", data, "--timerange", "20240722-20240723",
                    "--timeframe-detail", "1m", "--fee", "0.0005", "--cache", "none", "--export", "trades"], input=json.dumps({**CONFIG, "side": side, "stoploss": -.3, **change}), text=True, check=True)
    row, = csv.DictReader(subprocess.check_output([sys.executable, "user_data/adverse.py", next(tmp_path.glob("backtest_results/*.zip")), data, "Probe", "0.01", "5"], text=True).splitlines())
    hour = pd.read_feather(next((data / "futures").glob("AAVE*-1m-futures.feather"))).set_index("date").loc[end - pd.Timedelta("1h"):end - pd.Timedelta("1min")]
    assert (row["b"][11:16], row["out"][11:16]) == ("21:00", out)
    assert float(row["exit"]) == (hour.high.max() if side == "short" else hour.low.min()) if net is None else float(row["net"]) == pytest.approx(net)


@pytest.mark.parametrize("short,extreme,bad_price", [(False, "09:10", False), (True, "09:00", False), (False, "09:59", True)])
def test_late_delivery(tmp_path, short, extreme, bad_price):
    # 09:45 开仓，10:00 停牌。交割取 09:00 到 09:59，停牌后的零量占位价不影响取价。
    def at(hm):
        return pd.Timestamp("2024-07-22 " + hm, tz="UTC")
    dates = pd.date_range(at("08:59"), at("21:59"), freq="min")
    bars = pd.DataFrame(dict(date=dates, open=100., high=100., low=100., close=100., volume=(dates < at("10:00")).astype(float)))
    data = tmp_path / "futures"
    data.mkdir()
    for file in (HERE / "fb" / "futures").glob("AAVE*-1h-*.feather"):
        shutil.copy(file, data)
    bars.to_feather(data / "AAVE_USDT_USDT-1m-mark.feather")
    bars.loc[bars.date.isin([at("08:59"), at("10:00")]), ["low", "high"]] = [50., 150.]
    bars.loc[bars.date == at(extreme), ["low", "high"]] = [80., 120.]
    if bad_price:
        bars.loc[bars.date == at("10:05"), "low"] = 101.
    path = data / "AAVE_USDT_USDT-1m-futures.feather"
    bars.to_feather(path)

    a, b = (at(hm).value // 1000000 for hm in ("09:45", "10:06"))
    orders = [dict(ft_is_entry=entry, order_filled_timestamp=t, amount=1, ft_order_side="buy" if entry != short else "sell")
              for entry, t in [(True, a), (False, b)]]
    stop = 130 if short else 70
    trade = dict(pair="AAVE/USDT:USDT", is_short=short, is_open=False, amount=1, orders=orders, open_timestamp=a, close_timestamp=b,
                 open_rate=100, close_rate=100, fee_open=0.0005, fee_close=0.0005, leverage=1, initial_stop_loss_abs=stop, stop_loss_abs=stop,
                 funding_fees=0, profit_abs=-0.1, exit_reason="elapsed")
    bt = dict(trading_mode="futures", timeframe_detail="1m", trades=[trade], stoploss=-0.3)
    audit = runpy.run_path("user_data/adverse.py")["audit"]
    row, = audit(bt, CONFIG["order_types"], tmp_path, 0.01, 5)
    assert (row["out"], row["entry"], row["exit"]) == (at("09:59"), 100, 120 if short else 80)
    # 缺柱不能把停牌提前到 09:58，原生平仓后缺柱也不能凑足 12 小时零量来认定交割。
    for missing in ("09:00", "09:10", "09:59", "10:05", "10:06", "21:58"):
        bars[bars.date != at(missing)].reset_index(drop=True).to_feather(path)
        with pytest.raises(ValueError, match="成交柱"):
            list(audit(bt, CONFIG["order_types"], tmp_path, 0.01, 5))
    # 09:00 零量沿用上一分钟收价，把它算作成交会夸大交割亏损。
    stale = 150. if short else 50.
    bars.loc[bars.date == at(extreme), ["low", "high"]] = 100.
    bars.loc[bars.date == at("08:59"), "close"] = stale
    bars.loc[bars.date == at("09:00"), ["open", "high", "low", "close", "volume"]] = [stale] * 4 + [0.]
    bars.loc[bars.date == at("09:10"), ["low", "high"]] = [80., 120.]
    bars.to_feather(path)
    row, = audit(bt, CONFIG["order_types"], tmp_path, 0.01, 5)
    assert row["exit"] == (120 if short else 80)
    bars.loc[bars.date == at("09:10"), "volume"] = -1.
    bars.to_feather(path)
    with pytest.raises(ValueError, match="成交柱"):
        list(audit(bt, CONFIG["order_types"], tmp_path, 0.01, 5))


def test_bid_fee_funding_and_mark():
    from decimal import Decimal as D
    from user_data.adverse import limit_trade
    t = pd.date_range("2024-05-02 22:00", periods=300, freq="min", tz="UTC")
    x = pd.DataFrame(dict(open=100., low=100., volume=1., mark=98., mark_low=98., rate=0.), index=t)
    x.loc[t[1], ["low","volume"]] = [80.,0.]
    x.loc[t[2],"low"] = 99.90000001
    x.loc[t[3],"low"] = 99.9
    x.loc[t[4],"low"] = 50.  # 成交线跌穿止损，MARK 没到。
    x.loc[t[3],"rate"] = .1  # 交收后才入场
    x.loc[t[120],"rate"] = .01
    x.loc[t[243],["open","low","rate"]] = [103.,102.,-.005]
    def read():
        return limit_trade(x,t[0],100,D("75"))
    trade = read()
    assert trade["at"]==t[3] and trade["out"]==t[243] and trade["exit"]==102
    assert trade["q"]==D(".0005") and trade["funding"]==-D(".0005")*98*D(".005")
    assert trade["fee"]==D(".0005")*(D(".0002")*100+D(".0005")*102)
    assert trade["slippage"]==D(".0005")*102*D(".0015")
    assert trade["net"]==D(".001")-trade["fee"]-trade["slippage"]+trade["funding"]
    x.loc[t[4], "mark_low"] = 75
    assert read()["out"]==t[4] and read()["exit"]==50
    x.loc[t[3], "mark_low"] = 75
    assert read()["out"]==t[3] and read()["net"]<0 and read()["funding"]==0
    x.loc[t[244], "mark_low"] = float("nan")  # 第二次穿价的最迟退出时刻，即使本笔已经止损也应核。
    with pytest.raises(ValueError,match="缺标记价"):
        read()


def test_bid_insufficient_price_or_window():
    from user_data.adverse import limit_trade
    t = pd.date_range("2024-05-02", periods=300, freq="min", tz="UTC")
    x = pd.DataFrame(dict(open=100.,low=99.91,volume=1.,mark=100.,mark_low=99.,rate=0.),index=t)
    x.loc[t[60],"low"]=99.9  # 原单已经撤掉
    with pytest.raises(ValueError,match="没有有量"):
        limit_trade(x,t[0],100,75)
    with pytest.raises(ValueError,match="窗口"):
        limit_trade(x.iloc[:-1],t[0],100,75)
    with pytest.raises(ValueError,match="止损价"):
        limit_trade(x,t[0],100,74)
