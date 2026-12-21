"""Additional power diagnosis with the production search budget."""
import numpy as np
from scipy.stats import ttest_1samp
from search import seed, fit
import secrets, json, hashlib
from pathlib import Path

d=np.load('data/train.npz')
X,Y=d['X'],d['Y']
cut=len(X)*2//3
n=4*cut
cols=np.random.default_rng(seed+134).choice(X.shape[-1],10,replace=False)
x=X[:,:,cols].reshape(-1,len(cols))
x=(x-x[:n].mean(0))/x[:n].std(0)
pairs=[(i,j) for i in range(10) for j in range(10) if i!=j and {cols[i],cols[j]} not in ({0,1},{0,2})]
i,j=secrets.choice(pairs)
ticket=json.dumps([i,j,secrets.token_hex(32)])
with Path('runs/diagnostic.json').open('x') as f:f.write(ticket)
print('commit',hashlib.sha256(ticket.encode()).hexdigest(),flush=True)
raw=x[:,i]-x[:,j]
z=(raw-raw[:n].mean())/raw[:n].std()
y=.006*z+.012*np.random.default_rng(seed).standard_normal(len(x))
model,count=fit(x[:n],y[:n]*100,134)
pred=model.predict(x)
ret,long,short=Y[cut:,:,1,:].reshape(-1,3).T
def score(signal,gross):
    a=(signal[n:]-signal[:n].mean())/signal[:n].std()
    s=np.where(abs(a)>=.5,np.sign(a),0)
    g=s*gross[n:]
    c=np.where(s>0,long-ret,np.where(s<0,short+ret,0))
    return np.array([g,g+c]).reshape(2,-1,4).mean(2)
truth=score(z,y)[1]
recover=score(pred,y)[1]
print('cols',cols,'pair',i,j,'model',model.sympy(),'evals',count)
print('corr',np.corrcoef(z[n:],pred[n:])[0,1],'daily',np.corrcoef(truth,recover)[0,1],'means',truth.mean(),recover.mean())
rng=np.random.default_rng(seed+134)
u=X.reshape(-1,X.shape[-1])
u=(u-u[:n].mean(0))/u[:n].std(0)
pool=[(a,b) for a in range(u.shape[1]) for b in range(a)]
null=.012*rng.standard_normal(len(x))
noise=np.array([score(u[:,a]-u[:,b],null) for a,b in rng.permutation(pool)[:100]])
print('false gross/net',(ttest_1samp(noise,0,alternative='greater',axis=2).pvalue<=.05/100).sum(0))
