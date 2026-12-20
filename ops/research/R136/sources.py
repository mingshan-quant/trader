from pathlib import Path
import json,hashlib,io,zipfile
import numpy as np,pandas as pd
from functools import lru_cache
from importlib.util import spec_from_file_location,module_from_spec
base=Path(__file__).resolve().parent.parent
src=base/'funnel-funding/batch2'
spec=spec_from_file_location('_known',src/'sources.py')
orig=module_from_spec(spec);spec.loader.exec_module(orig)
orig.verify(src/'sources.sha256')
info,sha,verify=orig.info,orig.sha,orig.verify
Q=Path(__file__).resolve().parent.name=='r136q'
SCORE_START=1767225600000
START=SCORE_START-61*86400000*Q
END=SCORE_START+334*86400000
TICKERS=orig.TICKERS if Q else [a+'USDT' for a in '1000PEPE 1000SHIB ADA APT ATOM DOGE INJ SUI TRX XRP'.split()]
@lru_cache(None)
def load(s,kind):
 assert s in TICKERS
 d=base/'r136/raw';f='fundingRate' if kind=='fundingRate' else '15m'
 if f=='15m':d=d/kind
 rows=[]
 for i in list(range(1,12))+([0] if kind=="markPriceKlines" else []):
  p=d/f'{s}-{f}-2026-{i:02d}.zip'
  if i==0:p=d/f"{s}-15m-2026-06-29.zip"
  b=p.read_bytes();assert Path(str(p)+'.CHECKSUM').read_text().split()==[sha(b),p.name]
  with zipfile.ZipFile(io.BytesIO(b))as z:rows.append(pd.read_csv(io.BytesIO(z.read(p.stem+'.csv')),dtype={'last_funding_rate':str}))
 x=pd.concat(rows,ignore_index=True)
 if f=='15m':
  x=x.sort_values("open_time").reset_index(drop=True)
  assert np.array_equal(x.open_time,np.arange(SCORE_START,END,900000)),s
  assert (x.high>=x[['open','close']].max(axis=1)).all() and (x.low<=x[['open','close']].min(axis=1)).all() and (x.low>0).all()
  assert bool(x.volume.sum()>0)==(kind=='klines')
 return x
def frame(s):
 return load(s,'klines')['open high low close volume quote_volume taker_buy_volume taker_buy_quote_volume count'.split()].to_numpy(dtype=float).T
@lru_cache(None)
def market(s,minutes,mark=False):
 x=load(s,'markPriceKlines' if mark else 'klines')
 z=x[['open','high','low','close','volume']].astype(float).copy()
 z.insert(0,'date',pd.to_datetime(x.open_time,unit='ms',utc=True))
 if Q:
  pre=orig.market(s,15,mark).iloc[-61*96:]
  z=pd.concat([pre[z.columns],z],ignore_index=True)
 assert np.array_equal(z.date.dt.as_unit('ms').astype('int64'),np.arange(START,END,900000))
 if minutes==15:return z
 assert minutes in [60,240]
 return z.resample(str(minutes)+'min',on='date').agg(dict(open='first',high='max',low='min',close='last',volume='sum')).reset_index()
@lru_cache(None)
def funding_ranges(s):
 z=load(s,'fundingRate');m=market(s,15,True)
 assert z.calc_time.is_monotonic_increasing and z.calc_time.is_unique
 rows=[]
 for t,i,v in z.itertuples(index=False,name=None):
  assert SCORE_START<=t<END and t%900000<60000
  bar=m.iloc[(t-START)//900000]
  rows.append([t,v,str(bar.open),i,str(bar.low),str(bar.high)])
 return rows
def funding(s):return [r[:3]for r in funding_ranges(s)]
