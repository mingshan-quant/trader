"""本机封闭历史模拟专用。只允许 Backtesting。"""
from datetime import datetime,timedelta
from decimal import Decimal as D,ROUND_FLOOR,ROUND_CEILING
from functools import lru_cache
import math
import ccxt
from freqtrade.enums import RunMode
from freqtrade.strategy import IStrategy
from freqtrade.exchange import amount_to_contract_precision
from sources import info

@lru_cache
def spec(pair):
    return info(pair.split(':')[0].replace('/',''))
def quote(pair,proposed_rate,order_side,entry_offset=None):
    tick=D(spec(pair)['tick'])
    price=D(str(proposed_rate))
    buy=order_side=='buy'
    if entry_offset is None:price+=(-tick if buy else tick)
    else:price*=D(1)+(-1 if buy else 1)*D(str(entry_offset))
    price=(price/tick).to_integral_value(rounding=ROUND_FLOOR if buy else ROUND_CEILING)*tick
    if not price.is_finite() or price<=0:raise ValueError('无有效拟价')
    return float(price)

from sources import market,START,END
import json
from pathlib import Path

@lru_cache
def closed_15(s):
    f=market(s,15)
    return {int(t.timestamp()*1000)+900000:float(q)for t,q in zip(f.date,f.close)}

class TrendExecution(IStrategy):
    def note(self,action,current_time,**kwargs):
        with Path(self.route+'-prices.jsonl').open('a')as f:
            print(json.dumps(dict(route=self.route,t=int(current_time.timestamp()*1000),action=action,**kwargs),allow_nan=False),file=f)
    def previous(self,pair,current_time,proposal,order,action):
        stamp=int(current_time.timestamp()*1000)
        assert START+900000<=stamp<END and stamp%900000==0
        anchor=closed_15(pair.split("/")[0]+"USDT")[stamp]
        p=quote(pair,anchor,order)
        self.note(action,current_time,pair=pair,order=order,anchor=anchor,anchored_at=stamp-900000,proposal=proposal,quote=p)
        return p
    def confirm_trade_exit(self,pair,trade,rate,current_time,exit_reason,**kwargs):
        self.note('exit_check',current_time,rate=rate,reason=exit_reason)
        return super().confirm_trade_exit(pair=pair,trade=trade,rate=rate,current_time=current_time,exit_reason=exit_reason,**kwargs)

    INTERFACE_VERSION=3
    timeframe='1h'
    startup_candle_count=168
    minimal_roi={}
    stoploss=-.05
    position_adjustment_enable=False
    process_only_new_candles=True
    can_short=True
    order_types=dict(entry='limit',exit='limit',stoploss='market',stoploss_on_exchange=True,stoploss_price_type='mark',emergency_exit='market')
    order_time_in_force=dict(entry='PO',exit='PO')
    unfilledtimeout=dict(entry=15,exit=15,unit='minutes',exit_timeout_count=0)
    hold_hours=8
    entry_offset=None
    pair_state=None
    def bot_start(self,**kwargs):
        if self.config.get('runmode')!=RunMode.BACKTEST or self.config.get('dry_run') is not True:
            raise ValueError("仅支持本地历史回测")
        self.pair_state={}
        self.audit=[]
    def populate_exit_trend(self,dataframe,metadata):
        dataframe['exit_long']=0;dataframe['exit_short']=0
        return dataframe
    def leverage(self,**kwargs):return 1.
    def custom_entry_price(self,pair,current_time,proposed_rate,side,**kwargs):
        q=self.previous(pair,current_time,proposed_rate,'buy' if side=='long' else 'sell','entry')
        self.pair_state[pair]=(q,None)
        return q
    def custom_stake_amount(self,pair,current_rate,min_stake,max_stake,leverage,current_time,**kwargs):
        self.note('entry_check',current_time,rate=current_rate)
        try:
            q,_=self.pair_state[pair]
            if q!=current_rate or leverage!=1:return 0.
            r=spec(pair)
            ex=self.dp._exchange
            live=ex.get_min_pair_stake_amount(pair,q,self.stoploss,leverage)
            if not all(math.isfinite(z) and z>0 for z in (live,min_stake)):return 0.
            money=max(min_stake,live)
            step=D(r['step'])
            def qty(v):return D(str(amount_to_contract_precision(v/q,float(step),ccxt.TICK_SIZE,1.)))
            smallest=max(D(r['minimum']),(D(r['cost'])/D(str(q))/step).to_integral_value(rounding=ROUND_CEILING)*step)
            if qty(money)<smallest:money=math.nextafter(float(smallest*D(str(q))),math.inf)
            amount=qty(money)
            if amount<smallest or amount>D(r['maximum']) or amount%step or money>max_stake:return 0.
            if amount-step>=smallest and (amount-step)*D(str(q))>=D(str(live)):return 0.
            if amount!=max(smallest,qty(live)):return 0.
            self.pair_state[pair]=(q,amount)
            return money
        except Exception:return 0.
    def confirm_trade_entry(self,pair,current_time,rate,amount,time_in_force,order_type,side,**kwargs):
        try:
            q,expected=self.pair_state.pop(pair)
            ok=bool(self.config['runmode']==RunMode.BACKTEST and self.config['dry_run'] and time_in_force=='PO' and order_type=='limit' and q==rate and expected==D(str(amount)))
            self.audit.append((pair,int(current_time.timestamp()),side,ok))
            self.note('entry_final',current_time,rate=rate,amount=amount,ok=ok)
            return ok
        except Exception:return False
    def order_filled(self,pair,trade,order,current_time,**kwargs):
        if order.ft_order_side==trade.entry_side and trade.get_custom_data(key='confirmed') is None:
            trade.set_custom_data(key='confirmed',value=current_time.isoformat())
    def custom_exit(self,pair,trade,current_time,**kwargs):
        if trade.has_open_orders:return None
        t=trade.get_custom_data(key='confirmed')
        if t and current_time>=datetime.fromisoformat(t)+timedelta(hours=self.hold_hours):return 'clock'
        return None
    def custom_exit_price(self,pair,trade,proposed_rate,current_time,**kwargs):
        return self.previous(pair,current_time,proposed_rate,'buy' if trade.is_short else 'sell','exit')
