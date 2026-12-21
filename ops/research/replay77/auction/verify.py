import pandas as pd,sys,json,csv,zipfile,hashlib
from decimal import Decimal as D
from pathlib import Path
d=Path(sys.argv[1]);root=Path('ops/research/transfer')
names=json.loads((root/'coins.json').read_bytes())['exchange']['pair_whitelist']
for line in (root/'data.sha256').read_text().splitlines():
 digest,file=line.split();assert hashlib.sha256((d/file).read_bytes()).hexdigest()==digest
print('125 hashes')
w=Path(sys.argv[2])
with zipfile.ZipFile(next((w/'replay').rglob('*.zip'))) as z:
 obj=json.loads(z.read(next(f for f in z.namelist() if f.endswith('.json') and not f.endswith('config.json'))))['strategy']
move={}; burst={}
for p in names:
 h=pd.read_feather(d/(p.split('/')[0]+'_USDT_USDT-1h-futures.feather')).set_index('date').loc['2024-04-01':'2024-07-28']
 assert len(h)==119*24 and h.index.is_unique and h.volume.gt(0).all()
 level=h.high.shift(1).rolling(24).max()
 move[p]=h.close/level-1
 burst[p]=h.high/level-1
m=pd.DataFrame(move);b=pd.DataFrame(burst)
sig=(b.max(axis=1)>0)&b.index.hour.isin([7,15,23])&(b.index>=pd.Timestamp('2024-04-02 02:00',tz='UTC'))
reject=pd.Series([m.loc[t,b.loc[t].idxmax()]<0 for t in b.index[sig]],index=b.index[sig]).reindex(b.index,fill_value=False)
signals={}
for name in ('AU01','AnyAU01'):
 v=obj[name];rows=list(csv.DictReader((w/(name+'.csv')).open()))
 assert len(rows)==len(v['trades'])
 pulse=sig & reject if name=='AU01' else sig
 ids={}
 for r in rows:
    a=pd.Timestamp(r['a']); prior=a-pd.Timedelta(hours=1)
    assert pulse.loc[prior] and r['pair']==b.loc[prior].idxmax() and r['side']=='-1'
    assert D(r['gross'])-D(r['fee'])+D(r['funding'])==D(r['net'])
    assert a not in ids
    ids[a]=r
 signals[name]=ids
 print(name,'signals',pulse.sum(),'fills',len(rows),'stop',sum(t['exit_reason']=='stop_loss' for t in v['trades']),'dd',v['max_drawdown_abs'],'mark-diff',sum(not r['early']<=r['b']<=r['late'] for r in rows))
 for f in ['native','gross','fee','funding','net']:
    print(f,sum(D(r[f]) for r in rows))
 print('without best',sum(D(r['net']) for r in rows)-max(D(r['net']) for r in rows))
 print('by month', [(j,str(sum(D(r['net']) for t,r in ids.items() if t.month==j)))for j in (4,5,6,7)])
a,b=signals.values();print('equal',sum(r==b.get(t) for t,r in a.items()),'only-main',len(a.keys()-b.keys()),'only-control',len(b.keys()-a.keys()))
