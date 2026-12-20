from common import TrendExecution
from decimal import Decimal
import pandas as pd
from datetime import timedelta

class WeeklyCarry(TrendExecution):
    route="WeeklyCarry"
    timeframe="1h"
    hold_hours=168
    def informative_pairs(self):
        return [(pair,self.dp.get_funding_rate_timeframe(),'funding_rate')
                for pair in self.config['exchange']['pair_whitelist']]

    def populate_indicators(self,dataframe,metadata):
        # Only for the frozen 2025 comparison. The last complete week ends before Jan 1.
        from sources import SCORE_START,END
        dates=dataframe.date+pd.Timedelta(hours=1)
        take=dates[(dates.dt.weekday==0)&(dates.dt.hour==1)]
        times=[t for t in take if SCORE_START<=t.value//10**6<=END-604800000]
        indicators={}
        if times:
            histories={}
            for pair,tf,ct in self.informative_pairs():
                df=self.dp.get_pair_dataframe(pair,tf,ct)
                histories[pair]=dict(zip(df.date,df.funding_rate))
            for t in times:
                # In this frozen panel each symbol had 21 actual eight-hour settlements.
                instants=pd.date_range(t-pd.Timedelta(hours=161),periods=21,freq='8h')
                if not all(i in rows for i in instants for rows in histories.values()):
                    continue
                values={p:sum(Decimal(str(rows[i])) for i in instants) for p,rows in histories.items()}
                chosen=max(values,key=lambda p:abs(values[p]))
                if metadata['pair']==chosen and values[chosen]:
                    indicators[t]=-1 if values[chosen]>0 else 1
        dataframe['assigned']=dates.map(indicators).fillna(0).astype('int8') if indicators else 0
        return dataframe
    def populate_entry_trend(self,dataframe,metadata):
        dataframe['enter_long']=dataframe.assigned.eq(1).astype('int8')
        dataframe['enter_short']=dataframe.assigned.eq(-1).astype('int8')
        dataframe['enter_tag']=type(self).__name__
        return dataframe
    def custom_stake_amount(self,pair,current_time,**kwargs):
        if int(current_time.timestamp())%int(pd.Timedelta(self.timeframe).total_seconds()):return 0.
        return super().custom_stake_amount(pair=pair,current_time=current_time,**kwargs)
    def order_filled(self,**kwargs):return None
    def custom_exit(self,pair,trade,current_time,**kwargs):
        t=trade.date_entry_fill_utc
        if t and not trade.has_open_orders and current_time>=t+timedelta(hours=self.hold_hours):return 'clock'
        return None
