"""原生缺口：Freqtrade 不提供分期限独立训练。
Two independent PySR processes per horizon, frozen before scoring."""
import sys,time,json,hashlib
from pathlib import Path
import numpy as np
from search import fit
from freeze import predict

h=int(sys.argv[1])
arm=sys.argv[2]
folder=Path(f'xs{h}')
limit=int(sys.argv[3])
d=np.load('data/dev.npz')
X,P=d['X'],d['P']
t=np.arange(96,len(X)-h,24)
t=t[np.isfinite(X[t]).all((1,2))&(P[t,:,4]*P[t+h,:,4]).all(1)]
x=X[t].reshape(-1,10)
mu,sd=x.mean(0),x.std(0)
assert np.all(sd>0)
x=(x-mu)/sd
g=P[t+h,:,0]/P[t,:,0]-1
target=g-g.mean(1,keepdims=True)
rng=np.random.default_rng(221222+h)
seen=[];rows=[];counts=[0,0]
def waitfor(path):
    start=time.monotonic()
    while not path.exists():
        if time.monotonic()-start>150:raise TimeoutError(path)
        time.sleep(.1)
def publish(p,val):
    tmp=p.with_suffix('.tmp')
    tmp.write_text(json.dumps(val,allow_nan=False))
    tmp.replace(p)
for k in range(240):
    seed=h*1000+k
    path=folder/f'{arm}{k}'
    if not path.exists():
        y=target
        if arm=='shuffle':
            seq=np.random.default_rng(221222+seed).permutation(np.arange(0,len(y),7))
            y=np.concatenate([y[b:b+7] for b in seq])
        model,count=fit(x,y.ravel()*100,seed)
        equations={str(int(r.complexity)):str(r.equation) for r in model.equations_.itertuples() if 'x' in str(r.equation)}
        publish(path,dict(n=count,eq=equations))
    if arm=='shuffle':
        gate=folder/f'next{limit}_{k}'
        waitfor(gate)
        if gate.read_text()=='stop':break
        continue
    waitfor(folder/f'shuffle{k}')
    a,b=[json.loads((folder/f'{side}{k}').read_text()) for side in ('real','shuffle')]
    counts=[i+j['n'] for i,j in zip(counts,[a,b])]
    for c in sorted(a['eq'].keys() & b['eq'].keys(),key=int):
        expr=a['eq'][c]
        cols=list(range(10))
        while True:
            rand=rng.permutation(10).tolist()
            if any(rand[j]!=j and f'x{j}' in expr for j in cols):break
        triple=[(expr,cols),(expr,rand),(b['eq'][c],cols)]
        v=np.stack([predict(e,x,l) for e,l in triple])
        if not np.isfinite(v).all() or v.std(1).min()<1e-9:continue
        sig=(v[0]-v[0].mean())/v[0].std()
        if seen and np.max(np.abs(np.array(seen)@sig/len(sig)))>=.95:continue
        rows.append(dict(triple=triple,k=k,c=int(c)))
        seen.append(sig)
        if len(rows)==limit:break
    done=len(rows)==limit or k==239
    print('step',h,k,len(rows),counts,flush=True)
    (folder/f'next{limit}_{k}').write_text('stop' if done else 'next')
    if done:break
if arm=='real':
    if limit==200:
        prev=json.loads((folder/'first.json').read_text())['rows']
        assert json.loads(json.dumps(rows[:len(prev)]))==prev
    dest=folder/('first.json' if limit==100 else 'second.json')
    assert not dest.exists()
    publish(dest,dict(h=h,days=len(t),mu=mu.tolist(),sd=sd.tolist(),rows=rows,counts=counts))
    print('frozen',hashlib.sha256(dest.read_bytes()).hexdigest(),flush=True)
