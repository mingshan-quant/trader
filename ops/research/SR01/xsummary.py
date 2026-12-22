"""原生缺口：Freqtrade 不提供按训练收益代表聚合。
Aggregate daily by the first representative of each training-independent return group."""
import numpy as np,sys,json
from pathlib import Path

def groups(g):
    x=np.nan_to_num(g)
    c=np.nan_to_num(abs(np.corrcoef(x)))
    group=np.arange(len(x))
    for i,j in zip(*np.where(np.triu(c>=.7,1))):
        a,b=sorted((group[i],group[j]))
        group[group==b]=a
    return np.unique(group)

def block(x):
    z=np.add.reduceat(np.nan_to_num(x),np.arange(0,len(x),7))
    values=np.array([0.])
    for v in z:values=np.r_[values+v,values-v]
    return float(np.mean(values>=z.sum()-1e-12))

path=Path(sys.argv[1])
pvals=[]
for h in [1,4,24]:
    a=np.load(path/f'{h}.npy')
    meta=json.loads((path/f'{h}.json').read_text())
    ix=groups(a[:,0,0,:,1])
    means=np.nanmean(a[ix],axis=3)
    avg=means.mean(0)
    avg[...,1:3]*=1e4
    print(h,len(a),len(ix),meta['days'],meta['counts'],'IC, gross bp, net bp, turnover')
    print('representatives',avg[:,0].round(6).tolist())
    allmean=np.nanmean(a[:,:,0],axis=2)
    print('all',allmean.mean(0).round(8).tolist())
    print('shuffle ceiling',allmean[:,2,:3].max(0).round(8).tolist())
    print('true net positives',sum(allmean[:,0,2]>0),'true above both ceilings',sum((allmean[:,0,:2]>allmean[:,2,:2].max(0)).all(1)))
    print('sensitivity',avg[0].round(5).tolist())
    for j in [1,2]:
        for col in [0,1]:
            diff=a[ix,0,0,:,col]-a[ix,j,0,:,col]
            pvals.append(block(np.mean(diff,axis=0)))
p=np.array(pvals)
order=np.argsort(p)
adj=np.minimum(1,np.maximum.accumulate(p[order]*np.arange(12,0,-1)))[np.argsort(order)]
print('p',p.reshape(3,4).tolist(),'Holm',adj.reshape(3,4).tolist())
