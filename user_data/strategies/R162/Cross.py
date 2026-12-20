from common import TrendExecution
from pathlib import Path
import json,pandas as pd
from datetime import timedelta
from functools import lru_cache
from sources import sha
@lru_cache
def schedule(route):
    p=Path.cwd()/'signals.json'
    assert sha(p.read_bytes())==Path('signal.sha256').read_text().split()[0]
    rows=json.loads(p.read_bytes())[route]
    return {(pd.Timestamp(t,unit='ms',tz='UTC'),s):side for t,s,side in rows}
class Allocation(TrendExecution):
    timeframe="1h"
    def populate_indicators(self,dataframe,metadata):
        s=metadata['pair'].split('/')[0]+'USDT'
        sched=schedule(self.route)
        dataframe['assigned']=[sched.get((t,s),0) for t in dataframe.date+pd.Timedelta(self.timeframe)]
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
        if not trade.has_open_orders and trade.date_entry_fill_utc and current_time>=trade.date_entry_fill_utc+timedelta(hours=self.period):
            return "clock"
        return None
class ModalReturn(Allocation):
    timeframe="1h"
    route="ModalReturn"
    period=3
class ThinBridge(Allocation):
    timeframe="1h"
    route="ThinBridge"
    period=3
class RunHazard(Allocation):
    timeframe="1h"
    route="RunHazard"
    period=3
class SilentBreak(Allocation):
    timeframe="1h"
    route="SilentBreak"
    period=3
class PeakOrder(Allocation):
    timeframe="4h"
    route="PeakOrder"
    period=8
class CalmTransfer(Allocation):
    timeframe="4h"
    route="CalmTransfer"
    period=8
class VolumeMemory(Allocation):
    timeframe="4h"
    route="VolumeMemory"
    period=8
class SpeedTrap(Allocation):
    timeframe="4h"
    route="SpeedTrap"
    period=8
