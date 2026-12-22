"""原生缺口：交易库不含逐笔实付精度和最不利分钟价对照。仅核已平仓，未确认不写结算。"""
from decimal import Decimal as D
import time
def reconcile(ex,t):
    if t["is_open"] or type(t["is_short"]) is not bool or not t["pair"].endswith("/USDT:USDT"): return
    s,opening = t["pair"].removesuffix("/USDT:USDT")+"USDT", ("SELL" if t["is_short"] else "BUY")
    legs={}
    for o in t["orders"]:
        k=str(o["order_id"])
        q=D(str(o["filled"]))
        if o["ft_order_side"]=="stoploss":
            a=ex.fapiPrivateGetAlgoOrder({"algoId":k})
            if str(a["algoId"])!=k or a["symbol"]!=s: return
            child=a.get("actualOrderId")
            if a["algoStatus"]=="CANCELED" and not q and child in (0,"0","",None): continue
            if not child or not q or a["algoStatus"]!="FINISHED": return
            k=str(child)
        elif o["is_open"]: return
        if q:
            if k in legs or q<0: return
            legs[k]=("SELL" if o["ft_is_entry"] == t["is_short"] else "BUY",q)
    span=dict(symbol=s,startTime=t["open_timestamp"]-60000,endTime=t["close_timestamp"]+60000,limit=1000)
    # 账户成交查询最多跨七天。按毫秒切成不重叠的闭区间，保留整笔核对。
    rows=[fill for start in range(span["startTime"],span["endTime"]+1,604800000)
          for fill in ex.fapiPrivateGetUserTrades(dict(span,startTime=start,endTime=min(start+604799999,span["endTime"])))]
    if len(rows)>=1000 or len({r["id"] for r in rows})!=len(rows): return
    fills=sorted((r for r in rows if str(r["orderId"]) in legs),key=lambda r:(int(r["time"]),int(r["id"])))
    if not fills: return
    a,b=int(fills[0]["time"]),int(fills[-1]["time"])
    if not span["startTime"]<=a<b<=span["endTime"] or any(a<=int(r["time"])<=b and str(r["orderId"]) not in legs for r in rows): return
    entry=exit_value=qty=paid=pnl=adverse_entry=adverse_exit=D(0)
    candles={}
    for r in fills:
        k=str(r["orderId"])
        side,left=legs[k]
        if r["symbol"]!=s or r["commissionAsset"]!="USDT" or r["side"]!=side: return
        q,v=D(r["qty"]),D(r["quoteQty"])
        if not (0<q<=left and v>0): return
        legs[k]=(side,left-q)
        m=int(r["time"])//60000*60000
        if m not in candles:
            c=ex.fapiPublicGetKlines(dict(symbol=s,interval="1m",startTime=m,limit=1))[0]
            if int(c[0])!=m or int(c[6])>=int(time.time()*1000): return
            candles[m]=D(c[3]),D(c[2])
        low,high=candles[m]
        if not 0<low<=D(r["price"])<=high: return
        if side==opening:
            if exit_value: return
            entry+=v
            qty+=q
            adverse_entry+=(low if t["is_short"] else high)*q
        else:
            exit_value+=v
            qty-=q
            adverse_exit+=(high if t["is_short"] else low)*q
        paid+=D(r["commission"])
        pnl+=D(r["realizedPnl"])
    if not all(x.is_finite() for x in (entry,exit_value,pnl,paid)) or qty or not entry or any(q for _,q in legs.values()) or abs((entry-exit_value if t["is_short"] else exit_value-entry)-pnl)>D("0.000001"): return
    times=sorted(int(r["fundingTime"]) for r in ex.fapiPublicGetFundingRate(dict(symbol=s, startTime=a-86400000,limit=1000)) if r["symbol"]==s)
    if times and times[-1]<=b:
        live=ex.fapiPublicGetPremiumIndex(dict(symbol=s))
        if live["symbol"]==s and b<int(live["time"])<int(live["nextFundingTime"]): times.append(int(live["nextFundingTime"]))
    # 开仓前最近两次公开交收定出实际周期。从那时到平仓后第一次交收，逐期间隔都须相同，按秒比较周期，忽略公开时点的毫秒尾差。缺期、变频或历史不足都未决，更晚的变频不看。
    # 若交收在仓外，核对整秒基准和公开原时点的 15 秒区间，别因毫秒尾差提前确认零费用。
    if not 3<=len(times)<1000 or times[1]>=a or times[-1]<=b or any(a-15000<=x<=a or (b<=x and x//1000*1000<=b+15000) for x in times) or any(after//1000 + before//1000 != 2*(point//1000) for before,point,after in zip(times,times[1:],times[2:]) if point<=b and after>=a): return
    fees=ex.fapiPrivateGetIncome(dict(span,incomeType="FUNDING_FEE"))
    if len(fees)>=1000 or any(r["symbol"]!=s or r["asset"]!="USDT" or r["incomeType"]!="FUNDING_FEE" for r in fees): return
    # 超出首末成交 15 秒的流水属于相邻仓位。更近的不丢弃，对不上就未决。
    fees=[r for r in fees if a-15000<=int(r["time"])<=b+15000]
    # 沿用本次核对的 15 秒窗口。流水与交收都须在成交边界内并一一对应，否则未决。
    if len({r["tranId"] for r in fees})!=len(fees) or sorted([x for x in times if a<int(r["time"])<b and a<x<b and abs(x-int(r["time"]))<=15000] for r in fees)!=[[x] for x in sorted(times) if a<x<b]: return
    funding=sum((D(r["income"]) for r in fees),D(0))
    fee=D("0.0005")
    net=pnl-paid+funding
    proxy=(adverse_entry-adverse_exit if t["is_short"] else adverse_exit-adverse_entry)-(adverse_entry+adverse_exit)*fee+funding
    if not (net.is_finite() and proxy.is_finite()): return
    return dict(net=str(net),entry_quote=str(entry),exit_quote=str(exit_value),commission=str(paid),fee_model=str((entry+exit_value)*fee),funding=str(funding),minute_proxy=str(proxy),delta=str(net-proxy))

from .nav import replace_file, encode
def collect(root, client, ex):
    for t in client.trades(limit=50, order_by_id=False)["trades"]:
        if t["strategy"] != "BouncePair": continue
        path = root / ("closed-" + str(t["trade_id"]) + ".json")
        if path.exists(): continue
        try:
            v = reconcile(ex, t)
            if v:
                replace_file(path,encode(dict(v,tag=t["enter_tag"],pair=t["pair"],opened=t["open_timestamp"],closed=t["close_timestamp"])))
        except Exception:
            continue
