"""Frozen formula scoring in the held-out currency half. No Julia or fitting."""
import sys,json,time
import numpy as np
from pathlib import Path
from scipy.stats import rankdata
from freeze import predict
from rankcheck import norm,positions,ranks

def daily(a):
    # Entries from 00 UTC, ending at the last timestamp with an observable exit.
    pad=(-a.shape[1])%96
    z=np.pad(a,((0,0),(0,pad)),constant_values=np.nan)
    z=z.reshape(len(z),-1,96)
    return np.nansum(z,2)/np.maximum(1,np.isfinite(z).sum(2))

def measure(sig,p,h,buffer):
    o,low,high,f,liq=p.T.transpose(0,2,1)
    t=np.arange(384,len(o)-h)
    a=sig[:,t]
    ok=np.isfinite(a).all(2)&(liq[t]*liq[t+h]).all(1).astype(bool)
    a[~ok]=0
    raw=o[t+h]/o[t]-1
    excess=raw-raw.mean(1,keepdims=True)
    q=rankdata(a,axis=2)
    ic=(norm(q)*ranks(excess)).mean(2)
    w=positions(q,3)
    if buffer:
        # Treat the h staggered offsets as separate portfolios.
        pref=(q>=9).astype(float)-(q<=4).astype(float)
        for start in range(h,len(t),h):
            count=min(h,len(t)-start)
            dst=slice(start,start+count)
            prev=w[:,start-h:start-h+count]
            keep=(np.sign(prev)==pref[:,dst])&(pref[:,dst]!=0)
            w[:,dst]=positions(q[:,dst]+keep*pref[:,dst]*13,3)
    w[~ok]=0
    assert abs(w.sum(2)).max()<1e-10
    old=np.zeros_like(w)
    old[:,h:]=w[:,:-h]
    changes=w-old
    def fee(v,time):
        return ((np.maximum(v,0)*(high[time]*1.0005/o[time]-1))+
                np.maximum(-v,0)*(1-low[time]*.9995/o[time])).sum(2)
    cost=fee(changes,t)
    turn=abs(changes).sum(2)
    cost[:,-h:]+=fee(-w[:,-h:],t[-h:]+h)
    turn[:,-h:]+=abs(w[:,-h:]).sum(2)
    cum=np.cumsum(f,0)
    opened=np.maximum(0,abs(w)-np.maximum(0,old*np.sign(w)))
    funding=w*((cum[t+h]-cum[t])/o[t])+opened*np.maximum(0,np.sign(w)*f[t]/o[t])
    gross=(w*excess).sum(2)
    net=gross-cost-funding.sum(2)
    for z in (ic,gross):z[~ok]=np.nan
    skip=(~ok)&(turn==0)
    net[skip]=np.nan
    turn[skip]=np.nan
    return np.stack([daily(v) for v in (ic,gross,net,turn)],axis=2),ok.sum(1)

def run(root,c,h,stage,kind):
    rows=json.loads((root/f'xcbooks/{c}-{h}-{stage}.json').read_text())['rows']
    n0=len(json.loads((root/f'xcbooks/{c}-{h}-0.json').read_text())['rows']) if stage else 0
    specs=[(h,1,False)] if kind==0 else [(span,sw,buf) for span in (h,2*h) for sw in (1,24) for buf in (False,True)][1:]
    results=[]
    for seg in range(2):
        data=np.load(root/f'testxc/c{c}-{seg}.npz')
        X,P=data['X'],data['P']
        out=[]
        for i in range(n0,len(rows),4):
            arr=[]
            for r in rows[i:i+4]:
                x=((X-r['mu'])/r['sd']).reshape(-1,10)
                arr.extend([predict(e,x,col) for e,col in r['triple']])
            z=np.stack(arr).reshape(-1,len(X),12)
            assert np.array_equal(np.isfinite(z).all((0,2)),np.isfinite(X).all((1,2)))
            part=[]
            for span,sw,buf in specs:
                sig=z if sw==1 else np.pad(np.lib.stride_tricks.sliding_window_view(z,sw,axis=1).mean(-1),((0,0),(sw-1,0),(0,0)),constant_values=np.nan)
                v,n=measure(sig,P,span,buf)
                if not i or i==n0:print('cells',seg,span,sw,buf,int(n.min()),flush=True)
                part.append(v.mean(1) if kind else v)
            out.append(np.stack(part,1))
        results.append(np.concatenate(out))
    v=(results[0]*129+results[1]*76)/205 if kind else np.concatenate(results,2)[:,0]
    with (root/f'xcbooks/{c}-{h}-{stage}-{kind}.npy').open('xb') as dest:np.save(dest,v.reshape(-1,3,*v.shape[1:]))
    print('done',c,h,len(rows)-n0,flush=True)
if __name__=='__main__':
    run(Path(sys.argv[1]),*map(int,sys.argv[2:]))
