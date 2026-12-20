"""R081. Single-instance attachment to an existing async public OHLCV feed. No fetching."""
from decimal import Decimal
from math import isfinite
from dynamic import B,NAMES

class ClockFields:
    def __init__(self,exchange):
        self.owner=exchange
        self.client=exchange._api_async
        self.rows={s:{} for s in NAMES}
        self.epoch=None
        self.done=None
        self.window=None
        raw=self.client.fapiPublicGetKlines
        if getattr(raw,'_attached',False):
            raise RuntimeError('already attached')
        self.original=raw
        async def keep(params):
            # Only the ordinary linear endpoint on this exact instance. Return the same object.
            w=self.window
            result=await raw(params)
            if (w is not None and w is self.window and self.client is exchange._api_async
                    and params.get('interval')=='15m' and params.get('symbol') in self.rows):
                symbol=params['symbol']
                try:
                    self.add(w,symbol,result,params)
                except (KeyError,TypeError,ValueError,IndexError,ArithmeticError,OverflowError):
                    w['bad'].add(symbol)
            return result
        keep._attached=True
        self.keep=keep
        self.client.fapiPublicGetKlines=keep

    def detach(self):
        if self.client.fapiPublicGetKlines is self.keep:
            self.client.fapiPublicGetKlines=self.original
        self.window=None

    def begin(self,now):
        # Called before the owner's normal refresh. A closed sample can never depend on later arrivals.
        t=now//B*B
        if t!=self.epoch:
            self.epoch=t
            self.bad=set()
            self.carrier=False
        self.window={"t":t,"seen":{s:set()for s in NAMES},"bad":self.bad}
        for s in NAMES:
            self.rows[s]={k:v for k,v in self.rows[s].items() if t-689*B<=k<t-B}

    def add(self,w,s,batch,params):
        t=w['t']
        if not isinstance(batch,list) or len(batch)>params['limit']:raise ValueError
        # A cached overlapping row cannot prove a supposedly complete current page.
        start=params.get("startTime",t-(params["limit"]-1)*B)
        expected=range(max(t-689*B,start),min(t-B,start+params["limit"]*B),B)
        got=set()
        for a in batch:
            k=a[0]
            if type(k)is not int or k%B:raise ValueError
            if s==NAMES[-1] and k==t-B:self.carrier=(a[6]==t-1)
            if not t-689*B<=k<t-B:continue
            if k in w['seen'][s] or k<params.get('startTime',0)or a[6]!=k+B-1:raise ValueError
            w['seen'][s].add(k)
            got.add(k)
            amount=Decimal(a[7])*10**8
            if (not isinstance(a[7],str) or not amount.is_finite() or amount<=0 or amount>2**57
                    or int(amount)!=amount or type(a[8])is not int or a[8]<=0):raise ValueError
            prices=tuple(float(v)for v in a[1:6])
            if len(prices)!=5 or any(not isfinite(p) or p<=0 for p in prices):raise ValueError
            rec=(*prices,int(amount),a[8])
            if self.rows[s].setdefault(k,rec)!=rec:raise ValueError
        if not got.issuperset(expected):raise ValueError
