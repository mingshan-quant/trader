from pathlib import Path
import sys,csv,io,hashlib,zipfile,json,logging
from functools import lru_cache
from decimal import Decimal
import pandas as pd
sys.path[:0]=['.','../r138','../r136r','../r081']
import dynamic
from sources import TICKERS,START,END
dynamic.NAMES[:]=TICKERS
from dynamic import pair,B
from fixture import ALL,dt,Offline
from live_input import Decision,ORIGIN,STEP
from common import quote
logging.disable(logging.CRITICAL)
r=Path('../r136r')
raw=(r/'signals.json').read_bytes()
assert hashlib.sha256(raw).hexdigest()==(r/'signal.sha256').read_text().split()[0]
expect={t:(s,v) for t,s,v in json.loads(raw)['SizeVoteA']}
price={a['t']:a for a in map(json.loads,open(r/'SizeVoteA-prices.jsonl')) if a['action']=='entry'}
assert len(expect)==332 and expect.keys()<=price.keys() and len(price)==350
assert all(t-B in expect and t%3600000==B for t in price.keys()-expect.keys())
@lru_cache(maxsize=25)
def month(s,ym):
 p=Path('../r136/raw/klines')/(s+'-15m-'+ym+'.zip')
 data=p.read_bytes()
 assert Path(str(p)+'.CHECKSUM').read_text().split()==[hashlib.sha256(data).hexdigest(),p.name]
 with zipfile.ZipFile(io.BytesIO(data))as z:
    it=csv.reader(io.TextIOWrapper(z.open(p.stem+'.csv')))
    assert next(it)[7:9]==['quote_volume','count']
    return {int(a[0]):[int(a[0]),*a[1:6],int(a[6]),a[7],int(a[8]),*a[9:]] for a in it}
class Before:
 def __init__(self,s):self.s=s
 def __getitem__(self,j):
    if j==t:return [j,'1','1','1','1','1',j+B-1,'1',1,'1','1','0']
    assert t-498*B<=j<t
    row=month(self.s,dt(j).strftime('%Y-%m'))[j]
    assert row[6]==j+B-1<t
    return row
grid=list(range(START+193*3600000,END-47*3600000,STEP))
assert len(grid)==648 and set(expect)<=set(grid)
def check():
 x=Offline({('klines',s):Before(s)for s in TICKERS})
 d=Decision(x._config);d.dp=x.dp;d.clock=lambda:dt(t+5000);d.bot_start()
 try:
    x.refresh(t+5000,ALL);d.bot_loop_start(dt(t+5000))
    got=None;anchor=None;ok=None
    target=pair(TICKERS[((t-ORIGIN)//STEP)%len(TICKERS)])
    f=d.populate_entry_trend(pd.DataFrame({'date':[pd.Timestamp(t-4*B,unit='ms',tz='UTC')]}),{'pair':target})
    assert d.last==t
    if d.intent:
        ts,p,sign,a=d.intent
        assert ts==t and p==target
        assert int(f.enter_long.iloc[-1])-int(f.enter_short.iloc[-1])==sign
        got=(p.split('/')[0]+'USDT',sign)
        if t in price:
            old=price[t]
            anchor=old['anchor']==a and old['anchored_at']==t-B
            ok=old['quote']==quote(p,a,'buy' if sign==1 else 'sell')
    else:assert not f.enter_long.iloc[-1] and not f.enter_short.iloc[-1]
    return dict(t=t,closed=d.last==t,valid=not d.fields.bad,expected=expect.get(t),got=got,anchor=anchor,price=ok)
 finally:d.close_input();x.loop.close()
for t in grid[int(sys.argv[1])*162:(int(sys.argv[1])+1)*162]:
 print(json.dumps(check()),flush=True)
