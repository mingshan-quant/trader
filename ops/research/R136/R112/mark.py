from pathlib import Path
import pandas as pd,datetime,json,requests,io,zipfile,hashlib
from decimal import Decimal as D
def minute(s,t):
 date=pd.Timestamp(t,unit='ms').strftime('%Y-%m-%d')
 key=f'{s}-1m-{date}.zip'
 p=Path('minute')/key
 url=f'https://data.binance.vision/data/futures/um/daily/markPriceKlines/{s}/1m/'+key
 def retrieve(url,p):
  if not p.exists():
   r=requests.get(url,timeout=15);r.raise_for_status();p.write_bytes(r.content)
  return p.read_bytes()
 h=retrieve(url+'.CHECKSUM',Path(str(p)+'.CHECKSUM')).decode().split()
 b=retrieve(url,p);assert [hashlib.sha256(b).hexdigest(),key]==h
 with zipfile.ZipFile(io.BytesIO(b)) as z:x=pd.read_csv(io.BytesIO(z.read(key[:-4]+'.csv')))
 assert list(x.open_time)==list(range(t//86400000*86400000,(t//86400000+1)*86400000,60000))
 return x
for line in open('diff.log'):
 if 'USDT ' not in line:continue
 s,t,h,d,stop,*_,z=line.split();t,h,d=map(int,(t,h,d))
 df=minute(s,t)
 if t//86400000!=h//86400000:df=pd.concat([df,minute(s,h)])
 hit=df[(df.open_time>=t)&(df.open_time<h+900000)&((df.low<=float(z))if d>0 else(df.high>=float(z)))]
 print(s,pd.Timestamp(h,unit='ms'),stop,'first MARK minute relative to exit',(int(hit.iloc[0].open_time)-h)//60000 if len(hit) else 'none')
