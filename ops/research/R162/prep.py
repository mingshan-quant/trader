from pathlib import Path
import sys,os,json,time
S=Path.cwd().parents[1]/'funnel-funding/batch2'
sys.path.insert(0,str(S))
from sources import TICKERS,market,sha,verify,START,SCORE_START,END
import pandas as pd,numpy as np
assert Path.cwd()==Path.home() and sys.flags.isolated
verify(S/'sources.sha256')
TICKERS=[x for x in TICKERS if x not in ('BTCUSDT','ETHUSDT','SEIUSDT','WIFUSDT')]
assert len(TICKERS)==25
H=3600000
M=H//4
def frame(s):
 z=market(s,15)
 assert (z.date==pd.date_range(start=pd.Timestamp(START,unit='ms',tz='UTC'),freq='15min',periods=(END-START)//M)).all()
 return z[['close','low','high','volume']].to_numpy(float)
Z=np.stack([frame(s) for s in TICKERS],axis=1)
assert np.isfinite(Z).all() and (Z[:,:,:3]>0).all() and (Z[:,:,3]>=0).all()
C,L,G,V=Z.transpose(2,0,1)
P=np.log(C)
ret=np.diff(P,axis=0,prepend=P[:1])
names='ModalReturn ThinBridge RunHazard SilentBreak PeakOrder CalmTransfer VolumeMemory SpeedTrap'.split()
signals={k:[]for k in names}
supply={}
for tf in (1,4):
 ts=np.arange(SCORE_START+tf*H,END-24*H,(5 if tf==1 else 12)*H)
 idx=(ts-START-tf*H)//M-1
 assert np.all(START+(idx+1)*M==ts-tf*H)
 def win(x,n):
  return x[idx[:,None]+np.arange(1-n,1)]
 def keep(i,score,side):
  assert np.isfinite(score).all() and np.isfinite(side).all()
  rows=signals[names[i]];prev=None
  best=score.max(axis=1)
  for j in range(len(ts)):
   picks=np.flatnonzero(score[j]==best[j])
   if best[j]<=0 or len(picks)!=1:prev=None;continue
   k=picks[0];d=int(np.sign(side[j,k]))
   if not d:prev=None;continue
   cur=(TICKERS[k],d)
   if cur!=prev: rows.append([int(ts[j]),*cur])
   prev=cur
  weeks=len({(t-SCORE_START)//(7*24*H)for t,_,_ in rows})
  supply[names[i]]=dict(slots=len(ts),unique=len(rows),weeks=weeks,missing=max(0,37-weeks))
 if tf==1:
  c=win(C,96);v=win(V,96)
  lo=c.min(1);width=(c.max(1)-lo)/12
  bins=np.clip(((c-lo[:,None,:])/np.maximum(width[:,None,:],1e-25)).astype('int16'),0,11)
  a=np.stack([np.sum(v*(bins==k),axis=1)for k in range(12)],axis=1)
  mode=lo+(a.argmax(1)+.5)*width;d=np.log(mode/C[idx])
  ready=(width>0)&((a==a.max(1)[:,None,:]).sum(1)==1)
  keep(0,ready*a.max(1)/np.maximum(v.sum(1),1.e-20)*abs(d),d)
  diff=P[idx]-P[idx-4];mid=((C[idx]+C[idx-4])/2)[:,None,:]
  seen=((win(L,96)[:,:-4]<=mid)&(win(G,96)[:,:-4]>=mid)).sum(1)
  keep(1,abs(diff)/(seen+1),diff)
  sign=np.sign(ret).astype('int16')
  runs=np.zeros_like(sign)
  for j in range(1,len(sign)):runs[j]=(sign[j]!=0)*(1+runs[j-1]*(sign[j]==sign[j-1]))
  mask=(win(runs,673)[:,:-1]==runs[idx][:,None,:])&(win(sign,673)[:,:-1]==sign[idx][:,None,:])&(runs[idx][:,None,:]>0)
  count=mask.sum(1);same=(mask&(win(sign,672)==sign[idx][:,None,:])).sum(1)
  keep(2,(.5-(same+1)/(count+2))*np.sqrt(count),-sign[idx])
  quiet=((win(ret,96)[:,:-4]==0)&(v[:,:-4]>0)).mean(1)
  keep(3,quiet*abs(diff),diff)
 else:
  v=win(V,16);x=win(ret,16);y=abs(x)
  ready=((v==v.max(1)[:,None,:]).sum(1)==1)&((y==y.max(1)[:,None,:]).sum(1)==1)
  retmax=np.take_along_axis(x,y.argmax(1)[:,None,:],axis=1)[:,0]
  keep(4,(v.argmax(1)-y.argmax(1))*abs(retmax)*ready,-retmax)
  starts=idx[:,None]+16*np.arange(-42,1)
  cr=np.diff(P[starts],axis=1);peers=(cr.sum(2,keepdims=True)-cr)/24
  m=peers[:,:-1];z=cr[:,1:]
  m=m-m.mean(1,keepdims=True);z=z-z.mean(1,keepdims=True)
  cor=(m*z).sum(1)/np.maximum(np.sqrt((m*m).sum(1)*(z*z).sum(1)),1.e-30)
  a=peers[:,-1];b=cr[:,-1]
  keep(5,cor*abs(a-b)*(a*b<0),a)
  vols=win(V,672).reshape(len(ts),42,16,25).sum(2)
  oldvol=vols[:,5:41:6]
  out=(cr[:,5:41:6]*oldvol).sum(1)/np.maximum(vols[:,5:41].sum(1),1.e-20)
  keep(6,abs(out),out)
  move=P[idx]-P[idx-96]
  near=abs(win(P,97)-P[idx-96][:,None,:])<=abs(move[:,None,:])*.25
  steps=near[:,::-1].argmax(1)
  keep(7,abs(move)/np.maximum(steps,1),-move)
for fn,value in [('signals',signals),('supply',supply)]:
 with open(fn+'.json','x')as file:json.dump(value,file)
print(json.dumps(supply))