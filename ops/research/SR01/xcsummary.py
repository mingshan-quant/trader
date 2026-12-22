"""原生缺口：Freqtrade 不提供配对周块检验。
Six category paired tests. One 7-day block sign per UTC block and draw."""
import numpy as np,json,sys
from pathlib import Path
def groups(g):
    x=np.nan_to_num(g)
    c=np.nan_to_num(abs(np.corrcoef(x)))
    group=np.arange(len(x))
    for i,j in zip(*np.where(np.triu(c>=.7,1))):
        a,b=sorted((group[i],group[j]))
        group[group==b]=a
    return np.unique(group)

root=Path(sys.argv[1]);stage=int(sys.argv[2])
samples=[];stats=[]
for c in range(1,7):
    for h in [1,4,16,96]:
        v=np.concatenate([np.load(root/f'{c}-{h}-{s}-0.npy') for s in range(stage+1)])
        ix=groups(v[:,0,:,1])
        means=v[ix].mean(axis=(0,2))
        sigs=v.mean(2)
        info=dict(c=c,h=h,n=len(v),groups=len(ix),avg=means.tolist(),
            ceilings=sigs[:,2,:2].max(0).tolist(),beats=int((sigs[:,0,:2]>sigs[:,2,:2].max(0)).all(1).sum()))
        stats.append(info)
        for j in (1,2):
            for col in (0,1):
                delta=(v[ix,0,:,col]-v[ix,j,:,col]).mean(0)
                samples.append(np.r_[np.add.reduceat(delta[:129],np.arange(0,129,7)),np.add.reduceat(delta[129:],np.arange(0,len(delta)-129,7))])
x=np.array(samples).T
rng=np.random.default_rng(221225)
hits=np.zeros(96)
for k in range(32):
    signs=2*rng.integers(2,size=(4096-int(k==31),len(x)))-1
    hits+=((signs@x)>=x.sum(0)-1e-14).sum(0)
p=(hits+1)/131072
order=np.argsort(p)
adj=np.minimum(1,np.maximum.accumulate(p[order]*np.arange(96,0,-1)))[np.argsort(order)]
for i,r in enumerate(stats):
    r['p']=p[4*i:4*i+4].tolist();r['holm']=adj[4*i:4*i+4].tolist()
    r['win']=max(r['holm'])<=.025 and min(r['avg'][0][:2])>0
    print(r['c'],r['h'],r['n'],r['groups'],np.round(np.array(r['avg'])[:,:3]*[1,10000,10000],5).tolist(),r['beats'],r['win'])
print('min',min(p),min(adj),'wins',sum(a['win'] for a in stats),'sets',sum(a['n'] for a in stats))
with (root/f'summary{stage}.json').open('x') as f:json.dump(stats,f,allow_nan=False)
