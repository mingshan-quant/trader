from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode
from freqtrade.exchange import timeframe_to_prev_date, amount_to_contract_precision
from ops.decision import Minimum, limit_size
import ccxt
from decimal import ROUND_FLOOR,ROUND_CEILING
import pandas as pd
from statistics import median
from decimal import Decimal
from datetime import timedelta
from math import log
class PressureFadeA(IStrategy):
    can_short=True
    startup_candle_count=168
    stoploss=-.05
    minimal_roi={}
    def bot_start(self,**kwargs):
        if self.config.get("runmode") not in (RunMode.BACKTEST,RunMode.DRY_RUN) or self.config.get("dry_run") is not True:raise ValueError("仅本机隔离模拟")
        self.state={}
    def populate_exit_trend(self,dataframe,metadata):
        dataframe["exit_long"]=dataframe["exit_short"]=0
        return dataframe
    timeframe='1h'
    route="PressureFadeA"
    def informative_pairs(self):
        return [(p,self.dp.get_funding_rate_timeframe(),'funding_rate') for p in self.config['r181_universe']]
    def populate_indicators(self,dataframe,metadata):
        dates=dataframe.date+pd.Timedelta(hours=1)
        times=dates[dates.dt.hour==3]
        hist={}
        for p,tf,ct in sorted(self.informative_pairs()):
            b=self.dp.get_pair_dataframe(p,'1h','futures')
            f=self.dp.get_pair_dataframe(p,tf,ct)
            assert b.date.is_unique and f.date.is_unique
            hist[p]=(dict(zip(b.date,b.close)),dict(zip(f.date,f.funding_rate)))
        signals={}
        for t in times:
            end=t-pd.Timedelta(hours=1); prior=end-pd.Timedelta(days=1)
            stamps=[t-pd.Timedelta(hours=h) for h in (43,35,27,19,11,3)]
            q={}
            for p,(bars,paid) in hist.items():
                if end not in bars or prior not in bars or not all(i in paid for i in stamps):break
                v=[Decimal(str(paid[i]))for i in stamps]
                q[p]=(sum(v[:3]),sum(v[3:]),log(bars[end]/bars[prior]))
            if len(q)!=len(hist):continue
            ha,hb,hc=map(median,zip(*q.values()))
            choice=None;best=0
            for p,(a,b,c) in q.items():
                a-=ha;b-=hb;c-=hc
                gap=abs(a)-abs(b)
                if gap>best and a*b>0 and float(a)*c>0:
                    best=gap;choice=(p,-1 if a>0 else 1)
            if choice and choice[0]==metadata['pair']:signals[t]=choice[1]
        dataframe['assigned']=dates.map(signals).fillna(0).astype('int8') if signals else 0
        return dataframe

    def populate_entry_trend(self,dataframe,metadata):
        dataframe['enter_long']=dataframe.assigned.eq(1).astype('int8')
        dataframe['enter_short']=dataframe.assigned.eq(-1).astype('int8')
        dataframe['enter_tag']=type(self).__name__
        return dataframe

    def custom_entry_price(self,pair,current_time,proposed_rate,side,**kwargs):
        self.state.pop(pair,None)
        df,_=self.dp.get_analyzed_dataframe(pair,self.timeframe)
        last=df.iloc[-1]
        t=last.date+timedelta(hours=1)
        if t.hour!=3 or t!=timeframe_to_prev_date("15m",current_time) or last.assigned!={'long':1,'short':-1}[side]:return proposed_rate
        tick=Decimal(str(self.dp.market(pair)['precision']['price']))
        price=Decimal(str(last.close))+(-tick if side=='long' else tick)
        q=float((price/tick).to_integral_value(rounding=ROUND_FLOOR if side=="long" else ROUND_CEILING)*tick)
        self.state[pair]=(t,side,q,None)
        return q
    def custom_stake_amount(self,pair,current_time,current_rate,min_stake,max_stake,leverage,side,**kwargs):
        state=self.state.pop(pair,None)
        if state!=(timeframe_to_prev_date("15m",current_time),side,current_rate,None) or leverage!=1:return 0.
        m=self.dp.market(pair)
        step=m['precision']['amount']
        qty=m['limits']['amount']
        def fmt(v):return format(Decimal(str(v)),'f')
        rule=Minimum(pair.split('/')[0]+'USDT','limit',fmt(step),fmt(qty['min']),fmt(qty['max']),fmt(m['limits']['cost']['min']),fmt(step),fmt(current_rate),fmt(current_rate),int(current_time.timestamp()),'simulation')
        cashmin=max(min_stake,self.dp._exchange.get_min_pair_stake_amount(pair,current_rate,self.stoploss,leverage))
        target,cash=limit_size(rule,current_rate,leverage,cashmin,lambda p,v:amount_to_contract_precision(v,step,ccxt.TICK_SIZE,m['contractSize']))
        if cash>max_stake:return 0.
        self.state[pair]=(*state[:3],Decimal(target),cash/current_rate)
        return cash
    def confirm_trade_entry(self,pair,current_time,rate,amount,time_in_force,order_type,side,**kwargs):
        try:
            state=self.state.pop(pair,None)
            if not state or state[:3]!=(timeframe_to_prev_date("15m",current_time),side,rate):return False
            expected,raw=state[3:]
            if self.config['runmode']==RunMode.DRY_RUN:
                if amount!=raw:return False
                amount=self.dp._exchange.amount_to_contract_precision(pair,amount)
            return self.config['dry_run'] is True and time_in_force=='PO' and order_type=='limit' and expected==Decimal(str(amount))
        except Exception:return False
    hold_hours=20
    def order_filled(self,**kwargs):return None
    def custom_exit(self,pair,trade,current_time,**kwargs):
        t=trade.date_entry_fill_utc
        if t and not trade.has_open_orders and current_time>=t+timedelta(hours=self.hold_hours):return 'clock'
        return None


