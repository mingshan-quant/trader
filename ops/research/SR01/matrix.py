"""原生缺口：Freqtrade 不提供分半构造时序矩阵。
Build a registered half per invocation, with no access to future inputs."""
import numpy as np, pandas as pd,hashlib,sys
from pathlib import Path

TRAIN="AAVE LINK SOL AVAX 1000SHIB BNB DOT FIL LTC OP SUI UNI".split()
TEST="ADA APT ARB ATOM BCH DOGE ETC INJ NEAR RUNE TRX XRP".split()
def build(c):
    def read(k):
        f=Path(market)/(c+'_USDT_USDT-'+k+'.feather')
        assert hashlib.sha256(f.read_bytes()).hexdigest()==hashes[f.name]
        t=pd.read_feather(f).set_index('date')
        return t.loc[(t.index>=idx[0])&(t.index<=idx[-1])]
    t,m,f,minute=map(read,['1h-futures','1m-mark','1h-funding_rate','1m-futures'])
    assert t.index.equals(idx) and f.index.equals(idx[::8])
    assert minute.index.equals(m.index) and minute.index.equals(pd.date_range(idx[0],idx[-1],freq='min'))
    m=m.loc[idx].open;minute=minute.loc[idx]
    a=pd.read_csv(Path(clean)/(c+'.csv'),index_col=0,parse_dates=True)
    assert a.index.equals(idx)
    oi,top,take=np.log(a.oi),np.log(a.top),np.log(a['take'])
    basis=t.close/a.spot-1
    feat=pd.concat([f.funding_rate.reindex(idx,method='ffill'),f.funding_rate.rolling(3).mean().reindex(idx,method='ffill'),
        oi.diff(),oi.diff(24),top,top.diff(24),take,take.rolling(6).mean(),basis,basis.diff(24)],axis=1).shift(2)
    low,step,usd=limits[c]
    qty=np.maximum(low,np.ceil(usd/m/step)*step)
    valid=(minute.volume>=qty)&(minute.low>0)&(minute.high>=minute.open)&(minute.low<=minute.open)
    prices=np.stack([minute.open,minute.low,minute.high,f.funding_rate.reindex(idx,fill_value=0)*m,valid],axis=1)
    assert np.isfinite(prices).all()
    print(c,'shortfall',int((~valid).sum()),'missing',int(feat.iloc[96:].isna().any(axis=1).sum()),flush=True)
    return feat.to_numpy(),prices

if __name__=='__main__':
    _,market,clean,rules,group,out=sys.argv
    idx=pd.date_range('2024-04-01','2024-08-01',inclusive='left',freq='h',tz='UTC')
    hashes={n:h for h,n in map(str.split,Path('ops/research/transfer/data.sha256').read_text().splitlines())}
    limits={c:list(map(float,r)) for c,k,*r in map(str.split,Path(rules).read_text().splitlines()) if k=='rules'}
    X,P=[np.stack(v,axis=1) for v in zip(*(build(c) for c in {'train':TRAIN,'score':TEST}[group]))]
    valid=np.isfinite(X).all(axis=(1,2))
    X[valid]=(X[valid]-X[valid].mean(1,keepdims=True))/np.maximum(X[valid].std(1,keepdims=True),1e-12)
    X[~valid]=np.nan
    np.savez(out,X=X,P=P)
    print('joint',valid[96:].sum(),X.shape,hashlib.sha256(Path(out).read_bytes()).hexdigest())
