from pathlib import Path
import sys,json
from decimal import Decimal as D
import numpy as np
S=Path.cwd().parents[1]/'funnel-funding/batch2'
sys.path.insert(0,str(S))
from sources import TICKERS,market,verify,START,SCORE_START,END
verify(S/'sources.sha256')
syms=[s for s in TICKERS if s not in ('BTCUSDT','ETHUSDT','SEIUSDT','WIFUSDT')]
assert syms==sorted(syms) and len(syms)==25
trials=[];refs=[];seq={'MarkPressure':[],'NoGap':[]}
for n,s in enumerate(syms):
 p,m=market(s,15),market(s,15,True)
 assert p.date.equals(m.date) and list(p.date.dt.as_unit('ms').astype('int64'))==list(range(START,END,900000))
 for t in range(SCORE_START+(1+2*n)*3600000,END-86400000,50*3600000):
  j=(t-START)//900000-1
  c,g,o=[D(str(y))for y in (p.close.iloc[j],m.close.iloc[j],p.open.iloc[j])]
  if c==o:continue
  sign=1 if c>o else -1;dv=sign*(c-g)*10000/g;move=abs(c/o-1)*10000
  event=(int((t-SCORE_START)//604800000),s,-sign,t,move)
  if dv>7:trials.append(event);seq['MarkPressure'].append([t,s,-sign])
  if abs(dv)<=2:refs.append(event);seq['NoGap'].append([t,s,-sign])
for k in seq:seq[k].sort()
pairs=[];used=set()
for w,s,d,t,b in sorted(trials,key=lambda e:e[3]):
 q=[(abs(r-b),abs(y-t),y)for a,z,h,y,r in refs if w==a and s==z and h==d and y not in used and abs(r-b)<=10]
 if q:
  _,_,y=min(q);used.add(y);pairs.append((w,s,d,t,y))
out=dict(test=len(trials),control=len(refs),weeks=len({v[0]for v in trials}),matches=len(pairs),matched_weeks=len({v[0]for v in pairs}))
for k,x in [('supply',out),('signals',seq),('paired',pairs)]:
 with open(k+'.json','x')as f:json.dump(x,f)
print(out)