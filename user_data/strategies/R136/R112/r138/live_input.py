from fractions import Fraction
from datetime import datetime,timezone
from freqtrade.strategy import IStrategy
from freqtrade.enums import RunMode
from dynamic import B,NAMES,pair
from capture import ClockFields

ORIGIN=1735689600000+193*3600000
STEP=12*3600000
def sign(a):return int(a>0)-int(a<0)
class Decision(IStrategy):
    timeframe='1h'
    can_short=True
    startup_candle_count=117
    stoploss=-.05
    process_only_new_candles=False
    def informative_pairs(self):
        return [(pair(s),'15m') for s in NAMES]
    def bot_start(self,**kwargs):
        assert self.config['runmode']==RunMode.DRY_RUN and self.config['dry_run'] is True
        self.last=None;self.intent=None
        owner=self.dp._exchange
        self.fields=ClockFields(owner)
        c=self.fields
        async def observe(params):
            if params.get('interval')=='15m' and params.get('symbol') in c.rows:
                stamp=int(self.clock().timestamp()*1000)
                if c.epoch!=stamp//B*B:c.begin(stamp)
            return await c.keep(params)
        self.hook=observe
        c.client.fapiPublicGetKlines=observe
    def close_input(self):
        c=self.fields
        if c.client.fapiPublicGetKlines is self.hook:c.client.fapiPublicGetKlines=c.keep
        c.detach()
    def clock(self):return datetime.now(timezone.utc)
    def bot_loop_start(self,current_time,**kwargs):
        self.intent=None
        now=int(current_time.timestamp()*1000)
        k=(now-ORIGIN)//STEP
        t=ORIGIN+k*STEP
        c=self.fields
        if self.last==t or now>=t+B or c.epoch!=t or c.bad:return
        if self.dp._exchange._api_async is not c.client or c.client.fapiPublicGetKlines is not self.hook:return
        own=NAMES[k%len(NAMES)]
        totals=[0,0]
        for s in NAMES:
            df=self.dp.get_pair_dataframe(pair(s),'15m')
            rows={int(r.date.timestamp()*1000):r for r in df.tail(117).itertuples()}
            if len(rows)!=117 or min(rows)!=t-117*B or max(rows)!=t-B:return
            if own==s:
                anchor=rows[t-B].close
                continue
            for n,end in enumerate([t-4*B,t-100*B]):
                steps=[];prev=None
                for j in range(end-17*B,end,B):
                    rec=c.rows[s].get(j)
                    if j not in rows or not rec or rec[:5]!=tuple(rows[j][2:]):return
                    px=Fraction(str(rows[j].close))
                    if prev:steps.append((Fraction(rec[5],rec[6]),j,px/prev-1))
                    prev=px
                totals[n]+=sign(sum((1 if i>=8 else -1)*r for i,(_,_,r) in enumerate(sorted(steps))))
        self.last=t
        if totals[0]*totals[1]<0:self.intent=t,pair(own),sign(totals[0]),anchor
    def populate_indicators(self,dataframe,metadata):return dataframe
    def populate_entry_trend(self,dataframe,metadata):
        dataframe['enter_long']=0;dataframe['enter_short']=0
        if self.intent and metadata['pair']==self.intent[1] and int(dataframe.date.iloc[-1].timestamp()*1000)+4*B==self.intent[0]:
            col='enter_long' if self.intent[2]>0 else 'enter_short'
            dataframe.loc[dataframe.index[-1],col]=1
        return dataframe
    def populate_exit_trend(self,dataframe,metadata):return dataframe
