"""原生缺口：Freqtrade 不提供独立横截面核分。
Check cross-sectional scoring independently of expression search."""
import numpy as np
from scipy.stats import rankdata

def norm(x):
    x=x-x.mean(-1,keepdims=True)
    return x/np.where(x.std(-1,keepdims=True)>0,x.std(-1,keepdims=True),1)

def ranks(x):
    return norm(rankdata(x,axis=-1))

def positions(x,k):
    # Fractional equal weights at the cutoff avoid alphabetic preference.
    def leg(a):
        cut=np.partition(a,-k,axis=-1)[...,-k,None]
        top=a>cut
        same=a==cut
        return (top+same*(k-top.sum(-1,keepdims=True))/same.sum(-1,keepdims=True))/(2*k)
    return leg(x)-leg(-x)

def measures(x,y):
    z=y-y.mean(-1,keepdims=True)
    w=positions(x,3)
    ic=(ranks(x)*ranks(z)).mean(-1)
    g=(w*z).sum(-1)
    return np.array([ic.mean(),g.mean(),g.mean()-.001])

if __name__=='__main__':
    rng=np.random.default_rng(221223)
    x=norm(rng.normal(size=(2880,12)))
    eps=rng.normal(0,.01,x.shape)
    m=rng.normal(0,.015,(len(x),1))
    y=eps+m+.0002*x
    target=measures(x,y)
    plain=measures(x,eps+m)
    changed=measures(x,y-m+rng.normal(0,.015,m.shape))
    best=np.array([measures(rng.normal(size=x.shape),y) for _ in range(100)]).max(0)
    print('IC gross net',target,'without',plain,'changed',changed,'max noise',best)
    assert np.allclose(target,changed,atol=1e-14,rtol=0)
    assert (target[:2]>np.maximum(0,np.maximum(best,plain))[:2]).all()
    print('PASS')
