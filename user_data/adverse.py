"""固定持时、同费率多合约市价两腿、固定 MARK 止损。参数为 ZIP、binance 数据目录、策略名、持有分钟、价档或逐合约 JSON（值可按 YYYY-MM 分月）、实际吃单 bp。"""
import ccxt, json, sys, pathlib
import numpy as np, pandas as pd
from decimal import Decimal
from freqtrade.data.btanalysis import load_backtest_stats, load_file_from_zip
from freqtrade.data.history import load_data
from freqtrade.enums import CandleType
from freqtrade.exchange import price_to_precision, ROUND_UP, ROUND_DOWN
def check(ok, message):
    if not ok: raise ValueError(message)
def audit(file, data, strategy, minutes, tick, bp):
    bt = load_backtest_stats(file)["strategy"][strategy]
    orders = json.loads(load_file_from_zip(file, file.stem + "_config.json"))["order_types"]
    check(all(orders[k]=="market" for k in ("entry","exit","stoploss")) and orders["stoploss_on_exchange"] and orders["stoploss_price_type"]=="mark", "委托类型")
    check(bt["trading_mode"]=="futures" and bt["timeframe_detail"]=="1m" and not bt["trailing_stop"] and not bt["use_custom_stoploss"], "不适用")
    pairs = sorted({t["pair"] for t in bt["trades"]})
    ticks = tick if isinstance(tick, dict) else dict(zip(pairs, [tick], strict=True))
    f, m = ({p: x.set_index("date") for p,x in load_data(data, "1m", pairs, fill_up_missing=False, candle_type=k).items()}
            for k in (CandleType.FUTURES, CandleType.MARK))
    for t in bt["trades"]:
        a, b = pd.to_datetime([t["open_timestamp"], t["close_timestamp"]], unit="ms", utc=True)
        pair, grid = t["pair"], pd.date_range(a, periods=minutes+1, freq="min",unit="ms")
        check(a.floor("min")==a and b in grid and (b==grid[-1] and t["exit_reason"]=="elapsed" or t["exit_reason"]=="stop_loss"), "持时")
        q, s, fee, funding = t["amount"], (-1 if t["is_short"] else 1), bp/10000, t["funding_fees"]
        refs = [(v["ft_is_entry"], v["order_filled_timestamp"], v["amount"]) for v in t["orders"]]
        check(not t["is_open"] and q>0 and refs==[(True,t["open_timestamp"],q),(False,t["close_timestamp"],q)], "成交时间或数量")
        check([v["ft_order_side"] for v in t["orders"]]==(["buy","sell"] if s>0 else ["sell","buy"]), "买卖方向")
        check(t["fee_open"]==fee==t["fee_close"] and t["leverage"]==1 and t["stop_loss_abs"]==t["initial_stop_loss_abs"], "费率或止损")
        bars, mark = (book[pair].reindex(grid) for book in (f, m))
        check(np.isfinite(bars[["low","high","volume"]]).all().all() and (bars.low>0).all() and (bars.low<=bars.high).all(), "成交柱")
        z = mark.low if s>0 else mark.high
        check((np.isfinite(z)&(z>0)).all(), "MARK 柱")
        tick, lo, hi = ticks[pair], bars.low.iloc[0], bars.high.iloc[0]
        if isinstance(tick, dict): tick = tick[a.strftime("%Y-%m")]
        def stop(px):
            return price_to_precision(px*(1+s*bt["stoploss"]),tick,ccxt.TICK_SIZE,rounding_mode=ROUND_UP if s>0 else ROUND_DOWN)
        check(tick>0 and stop(t["open_rate"])==t["stop_loss_abs"], "止损精度")
        early, late = sorted(next(iter(z.index[(z-stop(px))*s<=0]), grid[-1]) for px in (lo,hi))
        exits = bars.loc[early:late]
        check(bars.volume.iloc[0]>0 and (exits.volume>0).all(), "成交分钟无量")
        entry, exit = (hi, exits.low.min()) if s>0 else (lo, exits.high.max())
        q, fee, entry, exit, funding = (Decimal(str(x)) for x in (q,fee,entry,exit,funding))
        check(funding.is_finite(), "缺资金费")
        gross, cost = q*s*(exit-entry), q*fee*(entry+exit)
        yield dict(pair=pair,side=s,q=q,a=a,b=b,early=early,late=late,entry=entry,exit=exit,
                   native=t["profit_abs"],gross=gross,fee=cost,funding=funding,net=gross-cost+funding)
if __name__ == "__main__":
    _, file, data, strategy, minutes, tick, bp = sys.argv
    pd.DataFrame(audit(pathlib.Path(file),pathlib.Path(data),strategy,int(minutes),json.loads(tick) if tick.startswith("{") else float(tick),float(bp))).to_csv(sys.stdout,index=False)
