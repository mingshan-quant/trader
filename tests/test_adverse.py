"""原生缺口：Freqtrade 回测按开盘价、止损价和 ROI 价记成交，不按同一分钟的最不利价复算。这里用原生回测造出到期、止损、移动止损、ROI、离场信号、回测时段到头六种退出，核复算结果，再逐项改错，看报在哪一项。
主线这份会拿去跑后来的 PR，所以策略和配置都自带，只借同目录 test_native.py 的固定市场规格起回测，换生产策略不会误红。分钟行情只有 2024-04-26 和 2024-07-22 两个 UTC 日。"""
import csv, json, runpy, subprocess, sys, pytest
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
