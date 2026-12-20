from functools import lru_cache
import numpy as np
import pandas as pd
from sources import TICKERS,market,START,END,SCORE_START
from common import TrendExecution, quote
groups=[[i+'USDT' for i in s.split()] for s in (
'BTC ETH BNB XRP TRX','BCH LTC ETC DOGE','ARB OP APT SEI SUI SOL','ADA ATOM AVAX DOT NEAR','AAVE UNI RUNE INJ FIL LINK','1000PEPE 1000SHIB WIF')]
assert sorted(sum(groups,[]))==TICKERS
names='Sweep Retain Dissent Escape Diffusion Compression'.split()
M=900000
DAY=96*M
def panel():
    dates=pd.date_range(pd.to_datetime(START,unit='ms',utc=True),pd.to_datetime(END,unit='ms',utc=True),inclusive='left',freq='15min')
    keys='open high low close'.split()
    x={k:[] for k in keys}
    for s in TICKERS:
        f=market(s,15)
        assert f.date.tolist()==dates.tolist()
        for k in keys:x[k].append(f[k].to_numpy())
    y={k:np.stack(a,axis=1).astype(float) for k,a in x.items()}
    assert np.isfinite(list(y.values())).all() and (y['low']>0).all()
    return dates,y
def signals(n,dt,x):
    m=n//15
    assert len(dt)%m==0
    times=dt[::m]
    # 不使用当根 15m 行。允许在最后一根闭合后计算下一时点的意图。
    row=np.arange(m,len(dt)+1,m)
    stamp=START+row*M
    sel=(stamp>=SCORE_START)&(stamp<END-DAY)&((stamp-SCORE_START)%(DAY//3)==DAY//6)
    ix=row[sel]
    target=(ix//m)-1
    d=(stamp[sel]-SCORE_START)//DAY
    slot=(stamp[sel]%DAY)//(DAY//3)
    group=(d+slot)%len(groups)
    old=ix[:,None]-np.arange(1,29)[None,:]*96
    fresh=ix[:,None]-np.arange(1,m+1)[None,:]
    prev=fresh-m
    assert min(old.ravel())>=0 and np.all(old<ix[:,None]) and np.all(fresh<ix[:,None])
    o,h,l,c=[x[k] for k in ('open','high','low','close')]
    b=1-l/o
    a=h/o-1
    r=c/o-1
    bid=np.median(b[old],axis=1);ask=np.median(a[old],axis=1)
    direction=np.sign(c[ix-1]-o[ix-m])
    count=((b[fresh]>=bid[:,None,:]).sum(axis=1)-(a[fresh]>=ask[:,None,:]).sum(axis=1))
    gap=(np.maximum(0,b[fresh]-bid[:,None,:])-np.maximum(0,a[fresh]-ask[:,None,:])).mean(axis=1)
    sweep=np.where(count==0,0,count+gap/(2+2*abs(gap)))
    buy=np.where(b[old]>=bid[:,None,:],bid[:,None,:]+r[old],0).mean(axis=1)
    sell=np.where(a[old]>=ask[:,None,:],ask[:,None,:]-r[old],0).mean(axis=1)
    retain=np.where(direction<0,np.maximum(buy,0),np.where(direction>0,-np.maximum(sell,0),0))
    hi,lo=h[prev].max(axis=1),l[prev].min(axis=1)
    H,L=h[fresh].max(axis=1),l[fresh].min(axis=1)
    out=(c[ix-1]>hi).astype(int)-(c[ix-1]<lo).astype(int)
    same=(np.sign(c[fresh]-o[fresh])==direction[:,None,:]).mean(axis=1)
    ratio=np.divide(H-L,hi-lo,out=np.ones_like(H),where=hi>lo)
    compress=np.where((H<=hi)&(L>=lo),1-ratio,0)
    ans={k:np.zeros((len(times),len(TICKERS)),dtype=np.int8) for k in names}
    for idx,members in enumerate(groups):
        rows=np.nonzero(group==idx)[0]
        cols=np.array([TICKERS.index(s) for s in members])
        pick=np.ix_(rows,cols); p=direction[pick]
        k=len(cols)
        total=p.sum(axis=1,keepdims=True)
        dissent=np.where((abs(total)==k-2)&(abs(p).sum(axis=1,keepdims=True)==k)&(total*p<0),-p,0)
        escape=np.where(abs(out[pick]).sum(axis=1,keepdims=True)==1,out[pick],0)
        diffusion=np.where(abs(total)==k,(2-same[pick])*np.sign(total),0)
        majority=(p>0).sum(axis=1,keepdims=True)>k/2
        negative=(p<0).sum(axis=1,keepdims=True)>k/2
        compression=compress[pick]*(majority.astype(int)-negative.astype(int))
        for name,score in zip(names,(sweep[pick],retain[pick],dissent,escape,diffusion,compression),strict=True):
            assert np.isfinite(score).all()
            winners=abs(score)==abs(score).max(axis=1,keepdims=True)
            valid=winners&(winners.sum(axis=1,keepdims=True)==1)
            ans[name][np.ix_(target[rows],cols)]=np.where(valid,np.sign(score),0)
    offsets={int(stamp[sel][i])//1000:(bid[i],ask[i]) for i in range(len(ix))}
    assert all((abs(v).sum(axis=1)<=1).all() for v in ans.values())
    return times,ans,offsets
@lru_cache
def prepared(n):return signals(n,*panel())
def posted(pair,rate,sign,distance):
    side='buy' if sign==1 else 'sell'
    grid=quote(pair,rate,side)
    by_offset=quote(pair,rate,side,float(distance))
    return min(grid,by_offset) if sign==1 else max(grid,by_offset)
class QueueBase(TrendExecution):
    startup_candle_count=0
    ignore_buying_expired_candle_after=899
    hold_hours=2
    def populate_indicators(self,dataframe,metadata):
        n={'1h':60,'4h':240}[self.timeframe]
        dt,sg,self.offsets=prepared(n)
        assert dataframe.date.tolist()==dt.tolist()
        sym=metadata['pair'].split('/')[0]+'USDT'
        dataframe['xsignal']=sg[self.__class__.__name__[5:]][:,TICKERS.index(sym)]
        return dataframe
    def populate_entry_trend(self,dataframe,metadata):
        dataframe['enter_long']=(dataframe.xsignal==1).astype(int)
        dataframe['enter_short']=(dataframe.xsignal==-1).astype(int)
        return dataframe
    def custom_entry_price(self,pair,current_time,proposed_rate,side,**kwargs):
        self.pair_state.pop(pair,None)
        sign=1 if side=='long' else -1
        sym=pair.split('/')[0]+'USDT'
        distance=self.offsets[int(current_time.timestamp())][int(sign==-1)][TICKERS.index(sym)]
        price=posted(pair,proposed_rate,sign,distance)
        self.pair_state[pair]=(price,None)
        return price
