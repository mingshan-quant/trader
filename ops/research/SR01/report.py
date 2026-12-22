"""原生缺口：Freqtrade 不提供收益去重汇总。
Summarize frozen batches, using one representative per return group."""
import sys, json
from pathlib import Path
import numpy as np
from scipy.stats import binomtest

def report(label,a,r,prior=None):
    v,m,p,n=a.transpose(2,0,1)
    good=(v>0)&(m>0)&(p>=3)
    print(label,len(v), 'positive/neutral/three/strong',*[s.sum(0).tolist() for s in (v>0,m>0,p>=3,good)])
    if not len(v):return
    mask=v[:,0]>0
    print('positive subset',int(mask.sum()),int(sum(m[mask,0]>0)),int(sum(p[mask,0]>=3)),np.round(np.array([v[mask,0],v[mask,0]-m[mask,0],m[mask,0]]).mean(1)*1e4,5))
    print('adjusted best bp',np.round(m.max(0)*1e4,5))
    if prior is None:return
    # 常数序列没有相关系数，不作代表，也不能掩盖其他历史匹配。
    valid=np.flatnonzero(np.ptp(r[:,0],axis=1))
    history=prior[np.ptp(prior,axis=1)>0] if prior.size else r[:0,0]
    rows=np.concatenate((r[valid,0],history))
    corr=np.abs(np.corrcoef(rows)) if len(rows)>1 else np.eye(len(rows))
    groups=valid.copy()
    for i,j in zip(*np.where(np.triu(corr[:len(valid),:len(valid)]>=.7,1))):
        x,y=sorted((groups[i],groups[j]))
        groups[groups==y]=x
    ix=np.unique(groups)
    print('groups',len(ix),'above max', (good&(v>v[:,2].max())).sum(0).tolist())
    tests=[]
    for s in (v>0,m>0,p>=3):
        z=s[ix]
        for j in (1,2):
            w,l=int(sum(z[:,0]&~z[:,j])),int(sum(~z[:,0]&z[:,j]))
            tests.append((w,l,binomtest(w,w+l,.5,alternative='greater').pvalue if w+l else 1))
    pv=np.array(tests)[:,2]
    order=np.argsort(pv)
    adj=np.minimum(1,np.maximum.accumulate(pv[order]*np.arange(6,0,-1)))[np.argsort(order)]
    print('wins/losses/p',tests,'Holm',adj)
    if prior.size:
        print('matches with previous',int((corr[:len(valid),len(valid):]>=.7).any(axis=1).sum()))

if __name__=='__main__':
    aa,rr,k=[],[],[]
    for s in sys.argv[1:]:
        d=Path(s)
        data=np.load(d/'receipts.npz')
        a,r=data['cube'][9],data['daily']
        report(d.name,a,r,np.concatenate(rr)[:,0] if rr else np.array([]))
        aa.append(a);rr.append(r)
        k.extend(row['k'] for row in json.loads((d/'frozen.json').read_text())['records'])
        if len(aa)==2:
            x,y=np.concatenate(aa),np.concatenate(rr)
            report('mixed',x,y,np.array([]))
            for g in (0,1):
                i=(np.array(k)%8>=4)==g
                report(['raw','relative'][g],x[i],y[i])
