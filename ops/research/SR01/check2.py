from rankcheck import norm,measures
from scipy.stats import spearmanr
import numpy as np

rng=np.random.default_rng(221224)
x=norm(rng.normal(size=(4*2880,12)))
eps=rng.normal(0,.01,x.shape)
m=rng.normal(0,.015,(len(x),1))
y=eps+m+.0002*x
target=measures(x,y)
plain=measures(x,eps+m)
changed=measures(x,y-m+rng.normal(0,.015,m.shape))
noise=[]
for _ in range(100):
    r=rng.normal(size=x.shape)
    t=measures(r,y)
    noise.append([t,t-measures(r,eps+m)])
best=np.array(noise).max(0)
ordered=np.take_along_axis(y,np.argsort(x,axis=1),axis=1)
ref=(ordered[:,-3:].mean()-ordered[:,:3].mean())/2
assert abs(ref-target[1])<1e-14
from rankcheck import ranks,positions
ic=(ranks(x)*ranks(y-y.mean(1,keepdims=True))).mean(1)
assert np.allclose([spearmanr(v,w).statistic for v,w in zip(x[:120],y[:120])],ic[:120])
assert np.allclose(positions(x,3).sum(1),0)
print('IC gross net',target,'without',plain,'changed',changed,'max noise',best,'delta',target-plain)
assert np.allclose(target,changed,atol=1e-14,rtol=0)
assert (target[:2]>np.maximum(0,np.maximum(best[0],plain))[:2]).all()
assert ((target-plain)[:2]>best[1,:2]).all()
print("PASS")
