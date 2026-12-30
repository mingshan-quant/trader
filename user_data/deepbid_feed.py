"""#497 只读输入。接收已核公开归档、已收线行情和守护当拍原始回执。这里没有下单或交易所请求。"""
import fcntl, json, time
from hashlib import sha256
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction

import pandas as pd
import numpy as np

from user_data import DeepBid
from user_data.deepbid_live import HOUR, committed, dec, plan, quote, utc


# 币安 USDⓈ-M 2025-12-29 更新，条件单跨币共用，exchangeInfo 已撤逐币字段。
ALGO_LIMIT = 200


def need(value):
    if not value:
        raise ValueError("远价买单输入未核平")


def at(raw):
    return pd.Timestamp(int(raw), unit="ms", tz="UTC")


def symbol(pair):
    need(pair.endswith("/USDT:USDT"))
    return pair.removesuffix("/USDT:USDT") + "USDT"


def unique(rows, key):
    need(isinstance(rows, (list,tuple)))
    result = {}
    for row in rows:
        k = row[key]
        need(isinstance(k,str) and k and k not in result)
        result[k] = row
    return result


def month_board(month, universe, verified):
    """沿用已核前月成交额的七列。universe 为当月历史加密 USDT 永续全目录，不能用在市名单倒推。"""
    names = set(universe)
    need(len(names)==len(universe))
    amounts = {}
    for name,period,state,_,_,raw,_ in verified:
        need(period==month and name not in amounts and state=="已核" and name in names)
        value = dec(raw)
        need(value>=0)
        amounts[name] = value
    need(names==amounts.keys() and len(DeepBid.pool(amounts))==40)
    return amounts


def permissions(status, symbols, request_ok, order_ok, slots, market_ok):
    """消费现有量化交易状态和额度检查的回执，任何未核准项都不发新单。
    slots[name] 为扣掉未结订单后还能挂的普通单数、条件单数。market_ok 由本拍过滤器校验提供。
    """
    if request_ok is not True or order_ok is not True:
        return {}
    confirmed = {}
    flags = status["indicators"]
    for name in symbols:
        try:
            ordinary, conditional = slots[name]
            entries = flags[name]
            need(entries and ordinary>=1 and conditional>=1 and market_ok[name] is True)
            need(all(x["isLocked"] is False and 0<=dec(x["value"])<dec(x["triggerValue"])
                     for x in (*entries,*flags.get("ACCOUNT",()))))
            confirmed[name] = True
        except (KeyError,ValueError,TypeError,ArithmeticError):
            continue
    return confirmed


def funding(now, info, premium):
    """原始 fundingInfo 和 premiumIndex。调整上限缺失不猜默认值。"""
    details, quotes = unique(info,"symbol"), unique(premium,"symbol")
    terms = {}
    for name in details.keys() & quotes.keys():
        try:
            raw, q = details[name], quotes[name]
            cap, mark = dec(raw["adjustedFundingRateCap"]), dec(q["markPrice"])
            hours = dec(raw["fundingIntervalHours"])
            start, due = at(q["time"]), at(q["nextFundingTime"])
            need(0<cap<1 and mark>0 and hours in (1,2,4,8))
            interval = timedelta(hours=int(hours))
            need(0<=(now-start).total_seconds()<=12 and now<due<=start+interval)
            terms[name] = (mark,cap,due,interval)
        except (ValueError, ArithmeticError, TypeError, LookupError, OverflowError):
            continue
    return terms


class Market:
    """book(上月字符串) 返回历史名单、核过的七列和各币连续预热起点。
    bars(symbol, kind, start, end) 返回币安原始分钟行或带 UTC 索引的 DataFrame。
    terms() 返回采集时刻、资金费规则、标记价。只消费本机已有数据，不在交易循环补历史。
    """
    def __init__(self, book, bars, terms, clock):
        self.book, self.bars, self.terms, self.clock = book,bars,terms,clock
        self.prepared = None

    def _read(self, name, kind, start, end, columns):
        start, end = pd.Timestamp(utc(start)), pd.Timestamp(utc(end))
        need(start==start.floor("min") and end==end.floor("min") and start<end<=utc(self.clock()))
        raw = self.bars(name,kind,start,end)
        if isinstance(raw,pd.DataFrame):
            x = raw[list(columns)].astype(float)
        else:
            need(all(r[6]==r[0]+59999 for r in raw))
            index = pd.to_datetime([r[0] for r in raw],unit="ms",utc=True)
            x = pd.DataFrame({k:[float(r[i]) for r in raw] for k,i in columns.items()},index=index)
        need(isinstance(x.index,pd.DatetimeIndex) and str(x.index.tz)=="UTC"
             and x.index.equals(pd.date_range(start,end,freq="min",inclusive="left",unit=x.index.unit))
             and np.isfinite(x.to_numpy()).all())
        for k in columns:
            need((x[k]>=0).all() if k=="volume" else (x[k]>0).all())
        return x

    def prices(self,hour):
        hour = pd.Timestamp(utc(hour))
        need(hour==hour.floor("h") and hour<=utc(self.clock()))
        if self.prepared and self.prepared[0]==hour:
            return self.prepared[1:]
        first = hour.normalize().replace(day=1)-pd.offsets.MonthBegin()
        month = first.strftime("%Y-%m")
        names, rows, warm = self.book(month)
        amounts = month_board(month,names,rows)
        closes = {}
        for name in DeepBid.pool(amounts):
            try:
                # 在榜的连续区间向前取一个自然月，新上市从确认后的首个完整小时算。
                begin = pd.Timestamp(utc(warm[name]))
                need(begin==begin.floor("h") and begin<hour and begin<first+pd.offsets.MonthBegin())
                closes[name] = self._read(name,"klines",begin,hour,{"close":4}).close
            except (ValueError,LookupError,TypeError,OSError,ArithmeticError):
                continue
        if len(closes)==40:
            self.prepared = hour,amounts,closes
        return amounts,closes

    def minute(self,name,start,end):
        x = self._read(name,"klines",start,end,{"low":3,"volume":5})
        y = self._read(name,"markPriceKlines",start,end,{"mark_low":3})
        return x.join(y,validate="one_to_one")

    def current(self,now):
        collected, info, premium = self.terms()
        need(0<=(now-utc(collected)).total_seconds()<=12)
        return funding(now,info,premium)


@dataclass(frozen=True)
class Account:
    """守护同一拍的 V2、V3、普通单、条件单、FT 状态。exited 以客户单号为键，取核过的实付累计平量。
    limits 为已核每币允许增险的布尔值，含量化、请求、下单、止损名额。没有回复不当作允许。
    day 为当日 UTC 起点已留存的净值账，other 为其他策略已核的剩余止损风险。均不含凭据。
    """
    observed: object
    balance: dict
    positions: list
    orders: list
    stops: list
    trades: list
    exited: dict
    limits: dict
    nav: dict
    day: dict | None
    other: dict
    halted: bool
    current: object = None

    @classmethod
    def guard(cls, root, snapshot, *, halted, **frame):
        """snapshot 为守护既有的 nav.snapshot。只取本拍主账，账缺失仍交回独立撤平输入。"""
        nav = {}
        try:
            stopped = (root/"halt").exists()
            halted = halted or stopped
            _,state,tip,_ = snapshot(root/"journal.ndjson")
            halted = halted or state["nav"]["locked"]
            need((root/".tip").read_text()==tip and not (root/"continuity").exists()
                 and not (root/".line").exists())
            nav = state["nav"]
        except Exception:
            pass
        return cls(nav=nav,halted=halted,**frame)

    def fresh(self,now):
        need(0<=(now-utc(self.observed)).total_seconds()<=12 and type(self.halted) is bool)

    def state(self,now,intent):
        """当前币的保护回报不能依赖月榜、资金费、许可、别币的在途单或当日收益。"""
        self.fresh(now)
        b = intent.bid
        name = symbol(b.pair)
        rows = [r for r in self.positions if r["symbol"]==name]
        need(len(rows)<=1)
        q = dec(rows[0]["positionAmt"]) if rows else Decimal(0)
        need(q>=0 and (not rows or rows[0]["positionSide"]=="BOTH"))
        try:
            mark = dec(rows[0]["markPrice"]) if rows else None
            if mark is not None and mark<=0:
                mark = None
        except (LookupError,ValueError,ArithmeticError):
            mark = None
        try:
            active = [r for r in self.orders if r["symbol"]==name]
            seen = {}
            for o in active:
                need(o["orderId"] and seen.setdefault(str(o["orderId"]),o)==o)
            active = list(seen.values())
            sell = [o for o in active if o["side"]=="SELL"]
            pending = Decimal(0)
            for o in sell:
                need(o["type"]=="MARKET" and o["reduceOnly"] is True
                     and o["status"] in ("NEW","PARTIALLY_FILLED") and 0<=dec(o["executedQty"])<=dec(o["origQty"]))
                pending += dec(o["origQty"])-dec(o["executedQty"])
            pending = min(pending,q)
        except Exception:
            pending = None
        try:
            stops = [r for r in self.stops if r["symbol"]==name]
            need(len({str(o["algoId"]) for o in stops})==len(stops))
            covered = bool(q and mark and stops) and all(
                o["algoStatus"]=="NEW" and o["orderType"]=="STOP_MARKET" and o["workingType"]=="MARK_PRICE"
                and o["side"]=="SELL" and b.stop<=dec(o["triggerPrice"])<mark
                and (o.get("closePosition") is True or o["reduceOnly"] is True and dec(o["quantity"])>=q)
                for o in stops)
        except Exception:
            covered = False
        exited,matched = None,False
        try:
            exited = dec(self.exited[b.key])
            local = [t for t in self.trades if t["pair"]==b.pair]
            need(len(local)<=1 and (local or not q and intent.terminal))
            opened = {str(o["order_id"]) for t in local for o in t["orders"] if o["is_open"]}
            remote = [str(o["orderId"]) for o in active]+[str(o["algoId"]) for o in stops]
            need(len(set(remote))==len(remote) and opened==set(remote))
            buy = [o for o in active if o["side"]=="BUY"]
            need(all(o["side"] in ("BUY","SELL") for o in active))
            need(len(buy)==int(not intent.terminal))
            for o in buy:
                need(o["clientOrderId"]==b.key and o["type"]=="LIMIT" and o["reduceOnly"] is False
                     and o["timeInForce"]=="GTX" and o["status"] in ("NEW","PARTIALLY_FILLED")
                     and dec(o["origQty"])==b.quantity and dec(o["executedQty"])==intent.cumulative
                     and dec(o["price"])==b.price)
            if local:
                t = local[0]
                need(t["is_short"] is False and t["enter_tag"]=="DeepBid" and dec(t["leverage"])==1
                     and (dec(t["amount"])==q or not q and buy and not intent.cumulative))
            matched = bool(pending is not None and exited>=0 and q+exited==intent.cumulative
                           and sum(v for _,v in intent.fills.values())==intent.cumulative)
        except Exception:
            pass
        return dict(position=q,exited=exited,mark=mark,covered=covered,pending=pending,matched=matched,halted=self.halted)

    def budget(self,now,history):
        self.fresh(now)
        b,n = self.balance,self.nav
        need(not self.halted and n["locked"] is False and n["sure"] is True
             and 0<=(now-at(n["ms"])).total_seconds()<=12 and b["multiAssetsMargin"] is False)
        held = unique(self.positions,"symbol")
        amounts = {s:dec(v["positionAmt"]) for s,v in held.items() if dec(v["positionAmt"])}
        source = unique(b["positions"],"symbol")
        need(amounts=={s:dec(p["positionAmt"]) for s,p in source.items() if dec(p["positionAmt"])}
             =={s:dec(v) for s,v in n["held"].items()})
        need(all(source[s]["isolated"] is True and held[s]["positionSide"]=="BOTH" for s in amounts))
        live = {k:x for k,x in history.items() if not x.flat}
        symbols = {symbol(x.bid.pair) for x in live.values()}
        need(len(symbols)==len(live))
        positions = {}
        for k,intent in live.items():
            state = self.state(now,intent)
            need(k==intent.bid.key and state["matched"] and not state["pending"]
                 and (not state["position"] or state["covered"]))
            positions[k] = state["position"],state["exited"]
        # 其他策略必须有已核的仓位和止损预算，不能漏掉外来普通单或把它认成自己的。
        need(self.other.keys()==amounts.keys()-symbols and all(dec(loss)>0 for loss in self.other.values()))
        need(all(o["symbol"] in symbols for o in self.orders)
             and all(o["symbol"] in amounts for o in self.stops)
             and all(symbol(t["pair"]) in symbols | self.other.keys() for t in self.trades))
        for s in self.other:
            need(any(o["symbol"]==s for o in self.stops))
        shares,peak,value = (Fraction(n[k]) for k in ("shares","peak","value"))
        need(min(shares,peak,value)>0 and Fraction(n["wallet"])==Fraction(b["totalWalletBalance"]))
        equity = min(shares*value,Fraction(b["totalMarginBalance"]))
        room = equity - shares*peak*Fraction(4,5)
        available = dec(b["availableBalance"])
        need(room>0 and available>=0)
        return positions, sum(map(dec,self.other.values())), Decimal(room.numerator)/room.denominator, available


class Feed:
    """permit 回调重读现有守护许可。通过本层不能替代 Freqtrade 发单前的最后一次核准。"""
    def __init__(self,market,account,permit,exchange,pairs):
        self.market,self.account,self.allowed = market,account,permit
        self.exchange,self.pairs = exchange,frozenset(pairs)

    def prices(self,hour):
        return self.market.prices(hour)

    def minute(self,name,start,end):
        return self.market.minute(name,start,end)

    def hour(self,hour):
        return (*self.prices(hour),self.market.current(utc(self.market.clock())))

    def state(self,now,intent):
        return self.account().state(utc(now),intent)

    def nav(self,now):
        now = pd.Timestamp(utc(now))
        account = self.account()
        account.fresh(now)
        start,current = account.day,account.nav
        need(start and start["sure"] is True and current["sure"] is True
             and 0<=(at(start["ms"])-now.normalize()).total_seconds()<12
             and at(start["ms"])<=at(current["ms"]) and 0<=(now-at(current["ms"])).total_seconds()<=12)
        def value(n):
            v = Fraction(n["value"])
            need(v>0)
            return Decimal(v.numerator)/v.denominator
        return value(start),value(current)

    def _plan(self,now,history,existing=None):
        need(self.allowed() is True)
        hour = pd.Timestamp(utc(now)).floor("h")
        amounts,closes = self.prices(hour)
        rates = self.market.current(now)
        account = (self.account((now,amounts,closes,rates,self.exchange))
                   if isinstance(self.account,Frame) else self.account())
        positions,other,room,available = account.budget(now,history)
        tied,occupied = committed(hour,history,positions,rates,other)
        # 在途买单先留保护位，部分成交撤余未确认仍能增仓。已核足额的终态仓只计现有止损。
        need(isinstance(account.orders,list) and isinstance(account.stops,list))
        left = ALGO_LIMIT-len(account.stops)-sum(not history[k].terminal for k in positions)
        need(tied<room and left>=0)
        def recheck():
            end = max(now,utc(self.market.clock()))
            account.fresh(end)
            need((end-now).total_seconds()<=12 and end<hour+HOUR and self.allowed() is True)
            need(account.current is None or account.current() is True)

        def eligible(name):
            pair = name[:-4]+"/USDT:USDT"
            return (pair in self.pairs and name not in account.other and account.limits.get(name) is True
                    and name in rates and pair in self.exchange.markets)
        if existing is not None:
            x = history[existing.key]
            need(x.bid==existing and not x.flat and not x.terminal and not x.cumulative
                 and existing.hour==hour and eligible(symbol(existing.pair)))
            name = symbol(existing.pair)
            current = self.exchange.markets[existing.pair]
            need(current["id"]==name and current["symbol"]==existing.pair and
                 quote(hour,existing.rank,closes[name],current,self.exchange.get_min_pair_stake_amount)==existing)
            recheck()
            return {existing.pair:existing},{},tied
        markets = {}
        for name in DeepBid.pool(amounts):
            pair = name[:-4]+"/USDT:USDT"
            if eligible(name) and (pair in occupied or left):
                markets[name] = self.exchange.markets[pair]
                if pair not in occupied: left -= 1
        result = plan(hour,amounts,closes,markets,rates,self.exchange.get_min_pair_stake_amount,
                      min(room,tied+available),history=history,positions=positions,other=other)
        recheck()
        return result

    def plan(self,now,history):
        try:
            return self._plan(utc(now),history)
        except Exception:
            return {},{"*":"行情、守护或账户输入未核平"},None

    def permit(self,now,bid,history):
        try:
            existing = bid if bid.key in history else None
            return self._plan(utc(now),history,existing)[0].get(bid.pair)==bid
        except Exception:
            return False


def checked(path, tip=None):
    item = json.loads(path.read_bytes())
    digest = item.pop("digest")
    data = item if tip is not None else item["data"]
    raw = json.dumps(data,sort_keys=True,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()
    need(sha256(raw).hexdigest()==digest and (tip is None or tip==digest))
    return data


class Frame:
    """本机只读。receipts(tip, ms) 按同一拍返回 tip、ms、exited、limits、other。"""
    def __init__(self,root,receipts):
        self.root,self.receipts = root,receipts

    def permitted(self,tip=None,until=None):
        root = self.root
        try:
            with (root/".writer").open("rb") as owner:
                try:
                    fcntl.flock(owner,fcntl.LOCK_SH | fcntl.LOCK_NB)
                except BlockingIOError:
                    with (root / "journal.ndjson").open("rb") as grant:
                        try: fcntl.flock(grant, fcntl.LOCK_SH | fcntl.LOCK_NB)
                        except BlockingIOError: pass
                        else: return False
                    deadline = int(owner.read())
                    return (deadline>=time.time() and (until is None or until==deadline)
                            and not any((root/k).exists() for k in ("halt","continuity",".line"))
                            and (tip is None or tip==(root/".tip").read_text()))
        except Exception:
            pass
        return False

    def __call__(self,entry=None):
        root = self.root
        data = checked(root/".deepbid")
        tip,until = data.pop("tip"),data.pop("until")
        data["observed"] = at(data["observed"])
        confirm = None
        halted,nav,day,exited,limits,other = (root/"halt").exists(),{},None,{},{},{}
        try:
            need(tip and tip==(root/".tip").read_text())
            n = checked(root/"journal.ndjson",tip)["state"]["nav"]
            halted = halted or n["locked"]
            need(not (root/"continuity").exists() and not (root/".line").exists())
            nav = n
            try:
                day = checked(root/".deepbid-day")
                need(day["sure"] is True and day["born"]==n["born"]
                     and day["ms"]//86400000==n["ms"]//86400000
                     and day["ms"]%86400000<12000 and day["ms"]<=n["ms"] and Fraction(day["value"])>0)
            except Exception:
                day = None
            proof = (self.receipts(tip,n["ms"],(*entry,data)) if entry and isinstance(self.receipts,Receipts)
                     else self.receipts(tip,n["ms"]))
            need(proof["tip"]==tip and proof["ms"]==n["ms"])
            exited = dict(proof["exited"])
            confirm = proof.get("confirm")
            if day and self.permitted(tip,until):
                other,limits = dict(proof["other"]),dict(proof["limits"])
        except Exception:
            pass  # 任一外部证据不明，仍把同拍保护回执交给撤平。
        return Account(**data,nav=nav,day=day,exited=exited,limits=limits,other=other,halted=halted,
                       current=lambda: self.permitted(tip,until) and (confirm is None or confirm() is True))


def sold(x,trade,ms):
    """交易所逐笔、交易库委托和原单三者必须对平，止损只认回读的成交子单。"""
    name=symbol(x.bid.pair)
    need(x.order_id and x.trade_id and trade["trade_id"]==x.trade_id and trade["tag"]=="DeepBid"
         and trade["is_short"] is False and dec(trade["leverage"])==1)
    remaining,seen,bought={},set(),{}
    for order in trade["orders"]:
        side,qty=order["ft_order_side"],dec(order["filled"])
        need(qty>=0 and side in ("buy","sell","stoploss"))
        if side=="buy": need(str(order["order_id"])==x.order_id)
        if qty:
            oid=str(order["actual"] if side=="stoploss" else order["order_id"])
            need(oid not in remaining)
            remaining[oid]=qty if side=="buy" else -qty
    actual=Decimal(0)
    for f in trade.get("fills",[]):
        k,oid,q=str(f["id"]),str(f["orderId"]),dec(f["qty"])
        need(f["symbol"]==name and k not in seen and f["side"] in ("BUY","SELL")
             and 0<q<=abs(remaining[oid]) and (remaining[oid]>0)==(f["side"]=="BUY")
             and x.bid.hour<=at(f["time"])<=at(ms))
        seen.add(k)
        if f["side"]=="BUY":
            bought[k]=at(f["time"]),q
            remaining[oid]-=q
        else:
            actual+=q
            remaining[oid]+=q
    need(not any(remaining.values()) and bought==x.fills and actual<=x.cumulative
         and sum(q for _,q in bought.values())==x.cumulative)
    return actual


def quota(proof,rules,now,public):
    """交易所上限和已用数分开。只认同账户同出口、同一计数窗口。"""
    def window(row):
        unit,seconds={"SECOND":("s",1),"MINUTE":("m",60),"HOUR":("h",3600),"DAY":("d",86400)}[row["interval"]]
        length=row["intervalNum"]
        need(type(length) is int and length>0)
        key={"ORDERS":"order-count","REQUEST_WEIGHT":"used-weight"}[row["rateLimitType"]]
        return f"x-mbx-{key}-{length}{unit}",length*seconds*1000
    active={}
    for r in proof["limits"]:
        key,_=window(r)
        need(r["rateLimitType"]=="ORDERS" and key not in active)
        active[key]=r["limit"]
    seen=set()
    bounds=dict(proof.get("bounds",{}))
    longest=max(span for _,span in map(window,proof["limits"]))
    ms=round(now.timestamp()*1000)
    used,observed=public
    need(0<=(now-utc(observed)).total_seconds()<=12)
    headers=proof["meters"]+[[round(observed.timestamp()*1000),{"x-mbx-used-weight-1m":used}]]
    for r in rules["rateLimits"]:
        key,span=window(r)
        need(key not in seen)
        seen.add(key)
        if r["rateLimitType"]=="ORDERS": need(active.pop(key)==r["limit"])
        counts=[h[key] for t,h in headers if key in h and t//span==ms//span and 0<=ms-t<=12000]
        if key in bounds:
            at,start,cap=bounds.pop(key)
            need(r["rateLimitType"]=="ORDERS" and all(type(i) is int for i in (at,start,cap))
                 and 0<=ms-at<=12000 and at//span==ms//span and at-start>=longest and cap>=0)
            counts.append(cap)
        cost=proof["required"][key]
        need(counts and all(type(c) is int and c>=0 for c in counts)
             and type(cost) is int and cost>0 and type(r["limit"]) is int and max(counts)+cost<=r["limit"])
    need(not active and not bounds and seen==proof["required"].keys() and any("-order-count-" in k for k in seen)
         and any("-used-weight-" in k for k in seen))


def available(rule,b,mark,account):
    need(rule["status"]=="TRADING" and rule["contractType"]=="PERPETUAL" and rule["marginAsset"]=="USDT"
         and rule["quoteAsset"]=="USDT" and "GTX" in rule["timeInForce"]
         and {"LIMIT","MARKET","STOP_MARKET"}<=set(rule["orderTypes"]))
    f=unique(rule["filters"],"filterType")
    for key in ("LOT_SIZE","MARKET_LOT_SIZE"):
        lot=f[key]
        need(dec(lot["minQty"])<=b.quantity<=dec(lot["maxQty"]) and b.quantity%dec(lot["stepSize"])==0)
    p=f["PRICE_FILTER"]
    for price in (b.price,b.stop):
        need(dec(p["minPrice"])<=price<=dec(p["maxPrice"]) and price%dec(p["tickSize"])==0)
    need(b.price<=mark*dec(f["PERCENT_PRICE"]["multiplierUp"]) and b.stop<mark
         and b.margin>=dec(f["MIN_NOTIONAL"]["notional"]) and b.step==dec(f["LOT_SIZE"]["stepSize"]))
    regular=sum(o["symbol"]==rule["symbol"] for o in account["orders"])
    stops=sum(o["symbol"]==rule["symbol"] for o in account["stops"])
    # 逐币总数包括条件单。新挂留买单和止损两席，复核已挂买单只需再留止损。
    total=dec(f["MAX_NUM_ORDERS"]["limit"])-regular-stops
    conditional=ALGO_LIMIT-len(account["stops"])
    if "MAX_NUM_ALGO_ORDERS" in f:
        conditional=min(conditional,dec(f["MAX_NUM_ALGO_ORDERS"]["limit"])-stops)
    return (total if regular else total-1),conditional


def foreign(data,proof,rates,market,now):
    """按在手到止损的距离，另扣退出费用、滑点和剩余最大持有期的资金费压力。"""
    costs={}
    for p in data["positions"]:
        name,q=p["symbol"],dec(p["positionAmt"])
        if not q: continue
        t=proof["trades"][name]
        if t["tag"]=="DeepBid": continue
        short=q<0
        need(t["tag"]==("RangeShort" if short else "RangeLong") and t["is_short"] is short
             and dec(t["amount"])==abs(q) and dec(t["leverage"])==1 and p["positionSide"]=="BOTH")
        stops=[o for o in data["stops"] if o["symbol"]==name]
        local=[v for v in data["trades"] if symbol(v["pair"])==name]
        need(len(local)==1 and local[0]["is_short"] is short and dec(local[0]["amount"])==abs(q))
        known={str(o["order_id"]) for o in local[0]["orders"] if o["is_open"]}
        mark,cap,due,interval=rates[name]
        spot,entry=dec(p["markPrice"]),dec(t["open_rate"])
        need(min(spot,entry,mark)>0 and now<due<=now+interval)
        if short:
            _,info,_=market.terms()
            cap=-dec(unique(info,"symbol")[name]["adjustedFundingRateFloor"])
        need(0<cap<1 and interval>=HOUR)
        periods=0
        while due<=now+72*HOUR:
            periods+=1
            due+=interval
        for o in stops:
            level=dec(o["triggerPrice"])
            need(str(o["algoId"]) in known and o["algoStatus"]=="NEW" and o["orderType"]=="STOP_MARKET"
                 and o["workingType"]=="MARK_PRICE" and o["side"]==("BUY" if short else "SELL")
                 and (o.get("closePosition") is True or o["reduceOnly"] is True and dec(o["quantity"])>=abs(q)))
            if short:
                need(max(spot,mark)<level<=entry*Decimal("1.05"))
            else:
                need(0<entry*Decimal(".95")<=level<min(spot,mark))
            stress=max(abs(spot-level),abs(mark-level))+max(spot,mark,level)*(Decimal(".002")+cap*periods)
            costs[name]=max(costs.get(name,0),abs(q)*stress)
        need(name in costs)
    return costs


class Receipts:
    """同一拍只读凭据。保护不等行情、限额或别仓核算。"""
    def __init__(self,root,history,market,settled,proof_root=None,budget=None):
        self.budget=budget
        self.dedicated=proof_root is not None
        self.proof_root=root if proof_root is None else proof_root
        self.root,self.history,self.market,self.settled=root,history,market,settled

    def __call__(self,tip,ms,entry=None):
        result=dict(tip=tip,ms=ms,exited={},other={},limits={})
        try:
            proof=checked(self.proof_root/".deepbid-proof")
            now=utc(self.market.clock())
            need(proof["tip"]==tip and proof["ms"]==ms and at(ms)<=at(proof["observed"])<=now
                 and (now-at(ms)).total_seconds()<=12)
        except Exception:
            proof=None
        for key,x in self.history().items():
            if x.flat or not x.sent or not x.order_id or key!=x.bid.key: continue
            try:
                if not x.cumulative and x.terminal and not x.fills:
                    q=Decimal(0)  # 原客户号已读回零成交终态。
                elif x.cumulative and x.terminal and (not proof or symbol(x.bid.pair) not in proof["trades"]):
                    q=dec(self.settled.exited(x))
                    need(q==x.cumulative)
                else:
                    q=sold(x,proof["trades"][symbol(x.bid.pair)],ms)
                result["exited"][key]=q
            except Exception:
                continue
        if not entry or not proof: return result
        try:
            stamp,amounts,closes,rates,exchange,data=entry
            need(0<=(now-stamp).total_seconds()<=12)
            rules=self.market.rules(now)
            quota(proof,rules,now,self.market.weight(now))
            status=proof["status"]
            need(0<=(now-at(status["updateTime"])).total_seconds()<=12)
            need(unique(status["indicators"]["ACCOUNT"],"indicator"))
            by=unique(rules["symbols"],"symbol")
            result["other"]=foreign(data,proof,rates,self.market,now)
            slots={}
            for rank,name in enumerate(DeepBid.pool(amounts)):
                try:
                    need(unique(status["indicators"][name],"indicator"))
                    venue=exchange.markets[name[:-4]+"/USDT:USDT"]
                    need(venue["id"]==name)
                    b=quote(pd.Timestamp(stamp).floor("h"),rank,closes[name],venue,exchange.get_min_pair_stake_amount)
                    slots[name]=available(by[name],b,rates[name][0],data)
                except Exception:
                    continue
            def confirm():
                final=utc(self.market.clock())
                need(0<=(final-at(status["updateTime"])).total_seconds()<=12
                     and proof==checked(self.proof_root/".deepbid-proof")
                     and rules==self.market.rules(final) and rates==self.market.current(final))
                current=proof
                need(not self.dedicated or self.budget is not None)
                if self.budget is not None:
                    seen,pending,bounds=self.budget.proof("fapi")
                    current=dict(proof,required=pending,bounds=bounds,meters=[*proof["meters"],*seen])
                quota(current,rules,final,self.market.weight(final))
                return True
            result["confirm"]=confirm
            result["limits"]=permissions(status,slots,True,True,slots,dict.fromkeys(slots,True))
        except Exception:
            pass
        return result
