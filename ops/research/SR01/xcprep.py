"""原生缺口：Freqtrade 不提供按迁移段切分行情。
Only the two registered transfer segments. One side of the split per run."""
import sys,os,hashlib,zipfile,io
import pandas as pd,numpy as np
from pathlib import Path
from matrix import TRAIN, TEST

out=Path(sys.argv[2])
root,folder=map(Path,[os.environ['G'],os.environ['DD']])
pool={'train':TRAIN,'test':TEST}[sys.argv[1]]
rules={c:list(map(float,r)) for c,k,*r in map(str.split,(root/'lagXS.log').read_text().splitlines()) if k=='rules'}
hashes={n:v for v,n in map(str.split,Path('ops/research/transfer/data.sha256').read_text().splitlines())}
months=[f'2024-{m:02}' for m in range(4,11)]
def prepare(c):
    def get(s):
        f=folder/f'{c}_USDT_USDT-{s}.feather'
        if s!='15m-futures':assert hashlib.sha256(f.read_bytes()).hexdigest()==hashes[f.name]
        return pd.read_feather(f).set_index('date')
    bars=get('15m-futures')
    trade=get('1m-futures')
    mark=get('1m-mark')
    fr=get('1h-funding_rate').funding_rate
    pp=root/'raw'
    lines=[]
    for p in sorted(pp.glob(c+'USDT-metrics-*.zip')):
        if p.name.endswith('2024-08-12.zip'):continue
        with zipfile.ZipFile(p) as z:lines.append(z.read(z.namelist()[0]).split(b'\n',1)[1].strip())
    assert len(lines)==213,(c,len(lines))
    a=pd.read_csv(io.BytesIO(b'\n'.join(lines)),header=None,usecols=[0,2,5,7],names=['t','oi','top','active'])
    a.index=pd.to_datetime(a.pop('t'),utc=True)
    a=a.sort_index()
    a=a.loc[~a.index.duplicated(keep=False)].apply(pd.to_numeric,errors='coerce')
    a=a.where((a>0)&np.isfinite(a))
    spot=pd.concat([pd.read_csv(pp/(c.removeprefix('1000')+'USDT-15m-'+m+'.zip'),header=None,usecols=[0,4]) for m in months])
    spot.index=pd.to_datetime(spot[0],unit='ms',utc=True)
    spot=spot[4]*(1000 if c.startswith('1000') else 1)
    for j,(lo,hi) in enumerate([('2024-04-01','2024-08-12'),('2024-08-13','2024-11-01')]):
        ix=pd.date_range(lo,hi,inclusive='left',freq='15min',tz='UTC')
        t=trade.loc[ix]
        b=bars.loc[ix]
        assert np.allclose(t.open,b.open,rtol=0,atol=1e-10)
        f=fr.reindex(ix[::32])
        assert not f.isna().any()
        m=mark.reindex(ix).open
        qty,step,usd=rules[c]
        good=(t.volume>=np.maximum(qty,np.ceil(usd/m/step)*step))&(t.low>0)
        prices=np.stack([t.open,t.low,t.high,f.reindex(ix,fill_value=0)*m,good],1)
        assert np.isfinite(prices).all()
        fset=[f]
        for w in (3,6,9):fset.extend([f.rolling(w).mean(),f.rolling(w).std(),f-f.shift(w-1)])
        aa=a.loc[(a.index>=ix[0])&(a.index<=ix[-1])].reindex(ix,method='ffill',tolerance=pd.Timedelta('15min'))
        oi=np.log(aa.oi)
        def stats(x):return [x]+[q for w in (4,24,96) for q in (x.diff(w),x.rolling(w).mean(),x.rolling(w).std())]
        rr=b.close.pct_change()
        vol=np.log1p(b.volume)
        cols=[pd.concat(fset,axis=1).reindex(ix,method='ffill').shift(8),
              pd.concat([v for w in (1,4,16,48,96) for v in (oi.diff(w),oi.diff().rolling(max(2,w)).std())],axis=1).shift(8),
              pd.concat(stats(np.log(aa.top)),axis=1).shift(8),
              pd.concat(stats(np.log(aa.active)),axis=1).shift(8),
              pd.concat(stats(b.close/spot.reindex(ix)-1),axis=1).shift(5),
              pd.concat([(b.high-b.low)/b.open]+[v for w in (4,24,96) for v in (b.close.pct_change(w),rr.rolling(w).std(),vol-vol.rolling(w).mean())],axis=1).shift(5)]
        np.savez(out/f'{c}-{j}.npz',P=prices,X=np.stack(cols))
        print(c,j,len(ix),int((~good).sum()),flush=True)
if __name__=='__main__':
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(6) as poolx:list(poolx.map(prepare,pool))
    for j in (0,1):
        batch=[np.load(out/f'{c}-{j}.npz') for c in pool]
        p=np.stack([d['P'] for d in batch],axis=1)
        for k in range(6):
            x=np.stack([d['X'][k] for d in batch],axis=1)
            ok=np.isfinite(x).all((1,2))
            x[~ok]=np.nan
            x[ok]=(x[ok]-x[ok].mean(1,keepdims=True))/np.maximum(x[ok].std(1,keepdims=True),1e-12)
            np.savez(out/f'c{k+1}-{j}.npz',X=x,P=p)
            print('points',k+1,j,[(int((ok[384:-h]&p[384:-h,:,4].all(1)&p[384+h:,:,4].all(1)).sum()),int(ok[384:-h:h].sum())) for h in [1,4,16,96]],flush=True)
