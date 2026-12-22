"""原生缺口：Freqtrade 不提供并行隔离迁移搜索。
XC, launch 18 isolated single-thread workers. Never reads score data."""
import sys,json,os
from pathlib import Path
import numpy as np
from search import fit
from time import monotonic
def inputs(root,c,h,k):
    xx=[];yy=[]
    rng=np.random.default_rng(221225+10000*c+100*h+k)
    for seg in [0,1]:
        with np.load(root/f'c{c}-{seg}.npz') as data:
            x,p=data['X'],data['P']
        candidates=np.arange(384,len(p)).reshape(-1,96)
        t=candidates[np.arange(len(candidates)),rng.integers(0,96,len(candidates))]
        t=t[t+h<len(p)]
        t=t[np.isfinite(x[t]).all((1,2)) & (p[t,:,4]*p[t+h,:,4]).all(1).astype(bool)]
        g=p[t+h,:,0]/p[t,:,0]-1
        xx.append(x[t]);yy.append(g-g.mean(1,keepdims=True))
    a=np.concatenate(xx).reshape(-1,10)
    return (a-a.mean(0))/a.std(0),np.concatenate(yy),a.mean(0),a.std(0)

if __name__=='__main__':
    worker,stage=map(int,sys.argv[1:])
    assert not os.access(os.environ['G'],os.R_OK)
    for n in range(worker,24*24*2,18):
        slot=n//2
        c=slot%6+1
        h=[1,4,16,96][(slot//6)%4]
        k=slot//24+24*stage
        arm=n%2
        path=Path('xc')/f'{c}_{h}_{k}_{arm}.json'
        if path.exists():continue
        seed=c*100000+h*100+k
        x,y,mu,sd=inputs(path.parent,c,h,k)
        if arm:
            seq=np.random.default_rng(221222+seed).permutation(np.arange(0,len(y),7))
            y=np.concatenate([y[i:i+7] for i in seq])
        start=monotonic()
        model,count=fit(x,y.ravel()*100,seed,iterations=24,seconds=120)
        eq={str(int(r.complexity)):str(r.equation) for r in model.equations_.itertuples() if 'x' in str(r.equation)}
        with path.open('x') as f:json.dump(dict(eq=eq,mu=mu.tolist(),sd=sd.tolist(),n=count,elapsed=monotonic()-start),f,allow_nan=False)
