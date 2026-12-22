"""原生缺口：Freqtrade 不提供冻结后逐币日计分。
After freeze only. One score per currency-day, zero for no trade."""
import numpy as np
import pandas as pd
from pathlib import Path
import json, sys
from scipy.stats import binomtest
from freeze import predict

def score(train,folder):
    x=np.load(train)['X'].reshape(-1,29)
    blind=np.load(folder/'score.npz')
    b=(blind['X'].reshape(-1,29)-x.mean(0))/x.std(0)
    y=blind['Y']
    f=json.loads((folder/'frozen.json').read_text())
    assert len(f['records'])==100
    sig=np.stack([[(predict(e,b,c)-row['mu'][g])/row['sd'][g] for g,(e,c) in enumerate(row['triple'])] for row in f['records']]).reshape(100,3,-1,4)
    assert np.isfinite(sig).all()
    outputs=[]
    for z in (0,.25,.5,.75,1,1.5):
        side=np.where(abs(sig)>=z,np.sign(sig),0)
        for h in range(4):
            raw,long,short=y[:,:,h,:].transpose(2,0,1)
            ret=np.where(side>0,long,np.where(side<0,short,0))
            net=ret.mean((2,3))
            adj=(ret-side*raw.mean(1)[:,None]).mean((2,3))
            pos=(ret.mean(2)>0).sum(2)
            outputs.append(np.stack([net,adj,pos,(side!=0).sum((2,3))],axis=-1))
            if (z,h)==(.5,1): daily=ret.mean(3);primary=outputs[-1]
    cube=np.stack(outputs)
    maximum=cube[:,:,2,0].max()
    limit=np.full((100,3),primary[:,2,0].max())
    for j in range(100):limit[j,2]=np.delete(primary[:,2,0],j).max()
    v,m,p,n=primary.transpose(2,0,1)
    good=(v>0)&(m>0)&(p>=3)&(v>limit)
    hist=pd.read_csv(folder/'old.csv',index_col=0)
    assert len(hist)==daily.shape[-1]
    old=pd.DataFrame(daily[:,0].T,index=hist.index).apply(lambda s:hist.corrwith(s)).abs()
    corr=np.abs(np.corrcoef(daily[:,0]))
    group=np.arange(100)
    for a,b in zip(*np.where(np.triu(corr>=.7,1))):
        i,j=sorted([group[a],group[b]])
        group[group==j]=i
    kept=good[np.unique(group)]
    tests=[]
    for j in [1,2]:
        a,b=kept[:,0],kept[:,j]
        wins,losses=int(sum(a&~b)),int(sum(~a&b))
        tests.append([wins,losses,binomtest(wins,wins+losses,.5,alternative='greater').pvalue if wins+losses else 1.])
    keep=all(t[-1]<=.025 for t in tests) and all(good[:,0].sum()>good[:,j].sum() for j in (1,2))
    result=dict(evals=f['counts'],attempts=int(cube.size//4),primary_best=v.max(0).tolist(),
        primary_mean=v.mean(0).tolist(),net_positive=(v>0).sum(0).tolist(),all_best=cube[:,:,:,0].max((0,1)).tolist(),
        strong=((v>0)&(m>0)&(p>=3)).sum(0).tolist(),passes=good.sum(0).tolist(),eligible=np.flatnonzero(good[:,0]&(v[:,0]>maximum)).tolist(),
        groups=len(kept),group_pass=kept.sum(0).tolist(),tests=tests,met_original_rule=bool(keep),
        history=[hist.shape[1],int(old.notna().sum().sum()),float(old.max().max()),int((old.max()>=.7).sum())])
    np.savez(folder/'receipts.npz',cube=cube,daily=daily,group=group,good=good,old=old.to_numpy())
    (folder/'result.json').write_text(json.dumps(result,allow_nan=False))
    print(result)
if __name__=='__main__':score(sys.argv[1],Path(sys.argv[2]))
