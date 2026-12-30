"""远价限价买单见 limit_trade。原生成交逐笔按不利价复算，退出原因不限：市价两腿、双边同费率、1 倍、MARK 止损且没放宽过。普通离场按原生离场那一分钟取价，之后的成交量只用来确认停牌。
按不利入场价重算止损，MARK 更早碰到的，真钱会先被平掉，那一分钟也算一遍，取净额较差的。
合约停了的，归档还拿停牌价、零成交往后填，原生就一直拿着。真钱在停的那一刻被交易所按最后一小时指数均价交割，这里按最后有成交的那一小时里最不利的价算，之后的标记价、资金费和离场都不看。
参数为 ZIP、binance 数据目录、策略名、[到期分钟]、价档或逐合约 JSON（值可按 YYYY-MM 分月）、实际吃单 bp。到期分钟可省，写了就核 elapsed 那几笔正好拿满。"""
import ccxt, json, sys, pathlib
import numpy as np, pandas as pd
from decimal import Decimal
from freqtrade.data.btanalysis import load_backtest_stats, load_file_from_zip
from freqtrade.data.history import load_data
from freqtrade.enums import CandleType
from freqtrade.exchange import Exchange, price_to_precision, ROUND_UP, ROUND_DOWN
def check(ok, message):
    if not ok: raise ValueError(message)
def audit(bt, orders, data, tick, bp, minutes=None):
    check(all(orders[k]=="market" for k in ("entry","exit","stoploss")) and orders["stoploss_on_exchange"] and orders["stoploss_price_type"]=="mark", "委托类型")
    check(bt["trading_mode"]=="futures" and bt["timeframe_detail"]=="1m", "不适用")
    pairs = sorted({t["pair"] for t in bt["trades"]})
    ticks = tick if isinstance(tick, dict) else dict(zip(pairs, [tick], strict=True))
    f, m = ({p: x.set_index("date") for p,x in load_data(data, "1m", pairs, fill_up_missing=False, candle_type=k).items()}
            for k in (CandleType.FUTURES, CandleType.MARK))
    rate, price = (load_data(data, "1h", pairs, fill_up_missing=False, candle_type=k) for k in (CandleType.FUNDING_RATE, CandleType.MARK))
    due = {p: Exchange.combine_funding_and_mark(rate[p], price[p]).set_index("date") for p in pairs}
    # 末尾连着满 12 小时一笔成交都没有，就是停了，不是冷清：进得了币池的，交易所停机也没这么久。
    silence = pd.Timedelta("12h")
    ends = {p: x.index[x.volume>0][-1] for p,x in f.items()}
    gone = {p: end for p,end in ends.items() if f[p].index[-1]-end >= silence}
    for t in bt["trades"]:
        a, b = pd.to_datetime([t["open_timestamp"], t["close_timestamp"]], unit="ms", utc=True)
        pair, grid = t["pair"], pd.date_range(a, b, freq="min", unit="ms")
        check(a.floor("min")==a and b in grid, "开平时间")
        check(minutes is None or t["exit_reason"]!="elapsed" or len(grid)==minutes+1, "持时")
        q, s, fee = t["orders"][0]["amount"], (-1 if t["is_short"] else 1), bp/10000
        refs = [(v["ft_is_entry"], v["order_filled_timestamp"], v["amount"]) for v in t["orders"]]
        check(not t["is_open"] and q>0 and abs(t["amount"]-q)<1e-8 and refs==[(True,t["open_timestamp"],q),(False,t["close_timestamp"],q)], "成交时间或数量")
        check([v["ft_order_side"] for v in t["orders"]]==(["buy","sell"] if s>0 else ["sell","buy"]), "买卖方向")
        check(t["fee_open"]==fee==t["fee_close"] and t["leverage"]==1 and (t["stop_loss_abs"]-t["initial_stop_loss_abs"])*s>=0, "费率或止损")
        last = min(b, gone.get(pair, b))
        # 交割取足最后 60 分钟，开仓更晚也只往前补成交柱。
        exit_start = last - pd.Timedelta("59min") if last < b else last
        needed = pd.date_range(min(a, exit_start), max(b, last+silence), freq="min", unit="ms") if last < b else grid
        bars, mark = f[pair].reindex(needed), m[pair].reindex(grid)
        if last < b:
            # 缺柱可能漏掉成交，不能靠首尾时差认定停牌。原生开平仓两端仍核价。
            check((bars.volume[bars.index>last]==0).all(), "成交柱")
            bars = bars[(bars.index<=last) | bars.index.isin([a,b])]
        check(np.isfinite(bars[["low","high","volume"]]).all().all() and (bars.volume>=0).all()
              and (bars.low>0).all() and (bars.low<=bars.high).all(), "成交柱")
        z = (mark.low if s>0 else mark.high).loc[:last]
        check((np.isfinite(z)&(z>0)).all(), "MARK 柱")
        check(all(bars.low.at[x]<=t[k]<=bars.high.at[x] for x,k in ((a,"open_rate"),(b,"close_rate"))), "成交时间与行情")
        # 从费率和 MARK 开盘价重算。每个合约在 0、8、16 点都结算，那一行没有就是缺数，不当成零。
        flow = -s*q*(due[pair].open_fund*due[pair].open_mark).loc[grid[0]:grid[-1]]
        check(flow.reindex(grid[(grid.hour%8+grid.minute==0) & (grid<=last)]).notna().all(), "缺资金费")
        check(abs(flow.sum()-t["funding_fees"])<1e-9, "资金费")
        check(abs(q*s*(t["close_rate"]-t["open_rate"])-q*fee*(t["open_rate"]+t["close_rate"])+flow.sum()-t["profit_abs"])<1e-8, "原生净额")
        tick, entry = ticks[pair], (bars.high if s>0 else bars.low).at[a]
        if isinstance(tick, dict): tick = tick[a.strftime("%Y-%m")]
        def stop(px):
            return price_to_precision(px*(1+s*bt["stoploss"]),tick,ccxt.TICK_SIZE,rounding_mode=ROUND_UP if s>0 else ROUND_DOWN)
        check(tick>0 and stop(t["open_rate"])==t["initial_stop_loss_abs"], "止损精度")
        # 移动止损逐步收紧的过程原生不导出，MARK 只按初始止损核。
        touch = next(iter(z.index[(z-stop(entry))*s<=0]), last)
        check(all(bars.volume.loc[x]>0 for x in (grid[0],touch,last)), "成交分钟无量")
        def paid_at(at):
            if at<last or last==b:
                return bars.at[at, "low" if s>0 else "high"]
            # 零量柱可能沿用窗口前的收价，不是这一小时里的成交。
            near = bars.loc[exit_start:last]
            near = near[near.volume>0]
            return near.low.min() if s>0 else near.high.max()
        def leave(at):
            n, r, p, x, paid = (Decimal(str(v)) for v in (q,fee,entry,paid_at(at),flow.loc[:at].sum()))
            gross, cost = n*s*(x-p), n*r*(p+x)
            return dict(pair=pair,side=s,q=n,a=a,b=b,reason=t["exit_reason"],out=at,entry=p,exit=x,
                        native=t["profit_abs"],gross=gross,fee=cost,funding=paid,net=gross-cost+paid)
        yield min(map(leave, (last,touch)), key=lambda row: row["net"])


def limit_times(data, hour, bid, stop_price, *, delivery=False, minutes=60):
    """#497 只核买单首穿、MARK 止损、持仓时段与行情完整性。"""
    d = lambda v: Decimal(str(v))
    price = d(bid)
    check(price.is_finite() and price > 0 and stop_price == price*d(".75"), "挂价或止损价")
    start = data.index.get_loc(hour)
    check(hour == hour.floor("h") and (delivery or start+299 < len(data)), "挂单整点或退出窗口不足")
    crossing = [i for i in range(start, min(start+minutes,len(data)))
                if data.volume.iloc[i] > 0 and d(data.low.iloc[i])*1000 <= price*999]
    check(crossing, "没有有量穿价")
    t, last = crossing[0], crossing[-1]+240
    # 缺数据时不能借仓位筛选或提前止损缩小需要核对的窗口。
    span = data.iloc[t:last+1]
    check(span.index.equals(pd.date_range(span.index[0], periods=len(span), freq="min", unit=span.index.unit))
          and np.isfinite(span[["mark", "mark_low", "rate"]].to_numpy()).all()
          and (span.mark_low > 0).all() and (span.mark_low <= span.mark).all(), "缺标记价或资金费")
    end = next((j for j in range(t,min(t+240,len(data))) if d(data.mark_low.iloc[j]) <= stop_price), t+240)
    if end>=len(data):
        # 交割前没有止损且无法按期退出。先按时间和仓位复核是否真会成交。
        return dict(at=data.index[t], out=None)
    check(data.volume.iloc[end] > 0, "退出分钟缺成交")
    return dict(at=data.index[t], out=data.index[end])


def limit_trade(data, hour, bid, stop_price, *, delivery=False, minutes=60):
    """#497 一倍多仓，以本金 1 计。核资金费及两腿成本。"""
    times = limit_times(data, hour, bid, stop_price, delivery=delivery, minutes=minutes)
    if times["out"] is None:
        return times
    d = lambda v: Decimal(str(v))
    price = d(bid)
    t, end = data.index.get_loc(times["at"]), data.index.get_loc(times["out"])
    # 成交分钟也查止损，不能把先出现的高价当作成交后可以落袋的利润。
    # 第 240 分钟也只认市价卖出最不利价。另报按原开发开盘价的净额，不能用它判过。
    out = d(data.low.iloc[end])
    check(out.is_finite() and out > 0, "退出分钟缺成交")
    if end == t:
        out = min(price, out)
    qty = d(".05")/price
    fee = qty*(price*d(".0002") + out*d(".0005"))
    slip = qty*out*d(".0015")
    # 成交分钟按交收后入场，退出分钟仍在仓内。
    paid = qty*sum(d(data.mark.iloc[j])*d(data.rate.iloc[j]) for j in range(t+1,end+1) if data.rate.iloc[j])
    net = qty*(out-price)-fee-slip-paid
    original = net + qty*(d(data.open.iloc[end])-out)*d(".998") if end == t+240 else net
    return dict(at=data.index[t], out=data.index[end], entry=price, exit=out, q=qty, original=original,
                fee=fee, slippage=slip, funding=-paid, net=net)


if __name__ == "__main__":
    _, file, data, strategy, *minutes, tick, bp = sys.argv
    file = pathlib.Path(file)
    orders = json.loads(load_file_from_zip(file, file.stem + "_config.json"))["order_types"]
    pd.DataFrame(audit(load_backtest_stats(file)["strategy"][strategy],orders,pathlib.Path(data),json.loads(tick) if tick.startswith("{") else float(tick),float(bp),*map(int,minutes))).to_csv(sys.stdout,index=False)
