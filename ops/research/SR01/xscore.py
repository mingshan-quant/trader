"""原生缺口：Freqtrade 不提供训练币外横截面核分。
Out-of-training-coin cross-sectional comparison. One row per formula, arm, and UTC day."""
from pathlib import Path
import sys,json
import numpy as np
from freeze import predict
from rankcheck import norm,ranks,positions
from scipy.stats import rankdata

def smooth(a,w):
    if w==1:return a
    return np.lib.stride_tricks.sliding_window_view(a,w,axis=1).mean(-1)

def portfolio(a,excess,buffer,step):
    q=rankdata(a,axis=-1)
    ic=(norm(q)*ranks(excess)).mean(-1)
    w=positions(q,3)
    if buffer:
        pref=(q>=9).astype(float)-(q<=4).astype(float)
        for j in range(step,q.shape[1],step):
            dst=slice(j,j+step)
            prev=w[:,j-step:j][:,:q[:,dst].shape[1]]
            keep=(np.sign(prev)==pref[:,dst])&(pref[:,dst]!=0)
            w[:,dst]=positions(q[:,dst]+keep*pref[:,dst]*13,3)
    assert abs(w.sum(-1)).max()<1e-10
    return ic,w

def carry_cost(w,old,f,o,t,h):
    cum=np.cumsum(f,axis=0)
    opened=np.maximum(0,abs(w)-np.maximum(0,old*np.sign(w)))
    return w*((cum[t+h]-cum[t])/o[t])+opened*np.maximum(0,np.sign(w)*f[t]/o[t])

def score(sig,market,h,s,b):
    o,low,high,f,liq=market.transpose(2,0,1)
    t=np.arange(96,len(o)-h,h)
    good=np.isfinite(sig[0,t-s+1]).all(-1) & (liq[t]*liq[t+h]).all(1).astype(bool)
    a=sig[:,t-s+1].copy()
    assert np.isfinite(a[:,good]).all()
    a[:,~good]=0
    r=o[t+h]/o[t]-1
    excess=r-r.mean(-1,keepdims=True)
    ic,w=portfolio(a,excess,b,1)
    w[:,~good]=0
    # Trade changes in target weights at each boundary. Flat during gaps.
    dw=np.diff(w,axis=1,prepend=0.,append=0.)
    stamp=np.r_[t,t[-1]+h]
    buy=(high[stamp]*1.0005-o[stamp])/o[stamp]
    sell=(o[stamp]-low[stamp]*.9995)/o[stamp]
    exec_cost=np.maximum(dw,0)*buy+np.maximum(-dw,0)*sell
    # A holding pays settlements strictly after entry through its exit boundary.
    carry=carry_cost(w,w-dw[:,:-1],f,o,t,h)
    fee=exec_cost[:,:-1].sum(-1)
    turn=abs(dw[:,:-1]).sum(-1)
    fee[:,-1]+=exec_cost[:,-1].sum(-1)
    turn[:,-1]+=abs(dw[:,-1]).sum(-1)
    gross=(w*excess).sum(-1)
    net=gross-fee-carry.sum(-1)
    out=np.stack([ic,gross,net,turn],axis=-1)
    out[:,~good,:2]=np.nan
    # Use per-opportunity daily means. Costs of liquidation into a skipped period still count.
    out[:,:,2:]=np.where((~good)[None,:,None]&(out[:,:,3:]==0),np.nan,out[:,:,2:])
    days=(t-96)//24
    if h>=24:return out,days
    cnt=24//h
    pad=(-len(t))%cnt
    arr=np.pad(out,((0,0),(0,pad),(0,0)),constant_values=np.nan).reshape(len(out),-1,cnt,4)
    return np.nanmean(arr,axis=2),np.unique(days)

if __name__=='__main__':
    src,dev,dest=sys.argv[1:]
    d=np.load(dev)
    fields=d['X']
    book=json.loads(Path(src).read_text())
    x=((fields-book['mu'])/book['sd']).reshape(-1,10)
    h=book['h']
    rows=book['rows']
    assert len(rows)>0
    output=[]
    for k in range(0,len(rows),10):
        sig=np.stack([predict(e,x,c) for item in rows[k:k+10] for e,c in item['triple']]).reshape(-1,len(fields),12)
        # Mask a time even when the expression does not reference the missing source.
        sig[:,~np.isfinite(fields).all((1,2))]=np.nan
        part=[]
        for span in (h,2*h):
            for width in (1,6):
                tmp=smooth(sig,width)
                for buffer in (False,True):
                    a,t=score(tmp,d['P'],span,width,buffer)
                    z=np.full((len(sig),118,4),np.nan)
                    z[:,t]=a
                    part.append(z)
        output.append(np.stack(part,axis=1).reshape(-1,3,8,118,4))
        print(k,flush=True)
    out=np.concatenate(output)
    with Path(dest).open('xb') as o:np.save(o,out)
    print('saved',out.shape)
