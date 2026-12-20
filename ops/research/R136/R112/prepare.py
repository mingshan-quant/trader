import sys,json,collections
sys.path.insert(0,'.')
from sources import *
from decimal import Decimal as D
from fractions import Fraction as R
if len(sys.argv)!=2: raise SystemExit("请指定本次新建的结果目录")
out=Path(sys.argv[1])
out.mkdir(mode=0o700)
def write(k,v): (out/(k+'.json')).write_text(json.dumps(v,indent=1,allow_nan=False))
H=3600000;B=8*H;U=900000;K=10000
p={s:market(s,15).close.to_numpy()for s in TICKERS}
m={s:market(s,15,True).close.to_numpy()for s in TICKERS}
v={s:frame(s)[4] for s in TICKERS}
fin={s:funding_ranges(s)for s in TICKERS}
modes=['SizeVote']
hist=collections.Counter();intent=[];vol={};passed={};trace=[];orders={};book={};diag={}
def sg(a):return int(a>0)-int(a<0)
def vote(a,i):
 q,n=raw[a]
 ids=sorted(range(i-16,i),key=lambda j:R(str(q[j]))/int(n[j]))
 return sg(sum((R(str(p[a][j]))/R(str(p[a][j-1]))-1)*(1 if k>=8 else -1)for k,j in enumerate(ids)))
raw={s:frame(s)[[5,8]] for s in TICKERS}
assert all(np.all(n>0) and np.all(n==n.astype(int))for _,n in raw.values())
def offer(name,s,d,peers):
 g=min(abs(sum(R(str(z[a][i-1]))/R(str(z[a][i-17]))-1 for a in peers)/9)for z in (m,p))*K
 rr=fin[s][b-20:b:3];assert len(rr)==7 and all(0<=r[0]-(START+(b+1-(7-j)*3)*B)<60000 for j,r in enumerate(rr))
 fund=d*sum(R(r[1])for r in rr)*K/7
 hist[name+'_chose']+=1
 sd=0.
 for z in (m,p):
  x=z[s][i-689:i-16:32];assert len(x)==22
  sd=max(sd,float(np.std(np.diff(x)/x[:-1],ddof=1)*K))
 intent.append(dict(t=t,s=s,b=s,d=d,name=name,tag='entry',gross=float(g),sd=sd,sdDiff=2*sd,fA=float(fund),fI=-float(fund),peers=peers))
 vol[str(t)+s]=sd/K
for k,S in enumerate(range(START+8*24*H,END-2*24*H,12*H)):
 i=(S-START)//U;b=(S-START)//B;t=S+H
 a=TICKERS[k%10];peers=[s for s in TICKERS if s!=a]
 d,h=[sg(sum(vote(s,j) for s in peers)) for j in (i,i-96)]
 hist[str((d,h))]+=1
 if d*h<0:offer('SizeVote',a,d,peers)
for mode in modes:
 rows=[z for z in intent if z['name']==mode]
 passed[mode]=['A','I'];trace.extend(rows)
 book[mode]=[[r['t'],r['s'],r['s'],r['d']]for r in rows]
 for role,sig in [('A',1),('I',-1)]:
  orders[mode+role]=[[r['t'],r['s'],r['d']*sig]for r in rows]
print(hist)
for k,y in [('supply',dict(hist=hist,checks=diag)),('vol',vol),('passed',passed),('order',book),('signals',orders),('trace',trace),('intent',intent)]:write(k,y)
if not passed:raise SystemExit(4)
(out/'batches').write_text(''.join(k+'A '+k+'I\n'for k in passed));(out/'clocks').write_text('1h\n'*len(passed))
