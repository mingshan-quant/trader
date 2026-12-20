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
        self.last=None;self.intent=None;self.pending=None
        owner=self.dp._exchange
        self.fields=ClockFields(owner)
        c=self.fields
        async def observe(params):
            if params.get('interval')=='15m' and params.get('symbol') in c.rows:
                stamp=int(self.clock().timestamp()*1000)
                if c.epoch!=stamp//B*B:c.begin(stamp)
                else:c.window["at"]=stamp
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
        self.pending=None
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
                if c.anchors.get(s)!=anchor:return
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
        # 15m 数据先齐时，等目标合约的 1h 柱也闭合后才消费本钟。
        direction=sign(totals[0]) if totals[0]*totals[1]<0 else 0
        self.pending=t,pair(own),direction,anchor

    def populate_indicators(self,dataframe,metadata):return dataframe

    def _current_hour(self, dataframe, t):
        return (dataframe is not None and not dataframe.empty
                and dataframe.date.iloc[-1] == datetime.fromtimestamp((t-4*B)/1000, timezone.utc)
                and t <= int(self.clock().timestamp()*1000) < t+B)

    def populate_entry_trend(self, dataframe, metadata):
        dataframe['enter_long'] = 0
        dataframe['enter_short'] = 0
        if not self.pending:
            return dataframe
        t, target, direction, _ = self.pending
        if metadata['pair'] != target or not self._current_hour(dataframe, t):
            return dataframe
        if direction:
            col = 'enter_long' if direction > 0 else 'enter_short'
            dataframe.loc[dataframe.index[-1], col] = 1
            self.intent = self.pending
        self.last = t
        self.pending = None
        return dataframe

    def get_entry_signal(self, pair, timeframe, dataframe):
        # 空主柱或本轮分析失败时，DataProvider 仍可能保留上轮的方向。
        if not self.intent or pair != self.intent[1] or timeframe != self.timeframe:
            return None, None
        t, _, direction, _ = self.intent
        if not self._current_hour(dataframe, t):
            return None, None
        side, tag = super().get_entry_signal(pair, timeframe, dataframe)
        if side != ('long' if direction > 0 else 'short'):
            return None, None
        return side, tag

    def populate_exit_trend(self,dataframe,metadata):return dataframe
