import sys,csv,collections
from freqtrade.data.btanalysis import load_file_from_zip
from decimal import Decimal as D
from scipy.stats import t as stud
sys.path.insert(0,'.')
from sources import *
from datetime import datetime,timezone
import groups
if len(sys.argv)!=2: raise SystemExit("请指定本次新建的结果目录")
out=Path(sys.argv[1])
out.mkdir(mode=0o700)
U=900000
def dd(path):
 p=np.asarray([0]+[float(z) for z in path]);return float(max(np.maximum.accumulate(p)-p))
for k in ['q','r']:
 z,=Path('../r136'+k).glob('result-fixed/*/*.zip')
 obj=json.loads(load_file_from_zip(z, z.with_suffix('.json').name),parse_float=D)['strategy']
 for name,res in obj.items():
  if k=='q':
   dt,ans,_=groups.prepared(60)
   v=ans['Diffusion']; signals={START+3600000*(int(i)+1):(TICKERS[j],int(v[i,j]))for i,j in zip(*v.nonzero())}
  else:signals={t:(s,d) for t,s,d in json.load(open('../r136r/signals.json'))[name]}
  rows=[];x=np.zeros(24);monthly=np.zeros(11);curve=[];pnl=D(0);reasons=collections.Counter();missing=0;cross=0
  for tr in res['trades']:
   t=tr['open_timestamp'];h=tr['close_timestamp'];s=tr['pair'].split('/')[0]+'USDT';d=-1 if tr['is_short'] else 1
   assert signals[t]==(s,d) and SCORE_START<=t<=h<END
   a=tr['amount'];v=tr['open_rate']*a;w=tr['close_rate']*a;gross=d*(w-v)
   reasons[tr['exit_reason']]+=1
   stop=tr['exit_reason'] in ('stop_loss','force_exit')
   fee=v*D('.0002')+w*D('.0005'if stop else'.0002')
   m=market(s,15,True);cl=m.close.to_numpy()
   cross+=int(d*(tr['open_rate']-D(str(market(s,15).open.iloc[(t-START)//U])))>=0)
   flows=collections.Counter();top=D(0)
   missing+=int(s=='WIFUSDT' and t<=1782273600000<h+U)
   for ts,fr,_,_,lo,hi in funding_ranges(s):
    if t<=ts<h+U:
     options=[-a*d*D(u)*D(fr)for u in (lo,hi)]+([D(0)]if ts<t+U or ts>=h else [])
     flows[ts//U*U]+=min(options);top+=max(options)
   net=gross-fee+sum(flows.values());fund=D(0)
   for j in range(t,h,U):
    fund+=flows[j];curve.append(pnl+fund+d*(a*D(str(cl[(j-START)//U]))-v)-v*D('.0002'))
   pnl+=net;curve.append(pnl)
   x[(h-SCORE_START)//1209600000]+=float(net);monthly[datetime.fromtimestamp(h/1000,timezone.utc).month-1]+=float(net)
   rows.append(dict(t=t,h=h,s=s,d=d,gross=gross,fee=fee,after=gross-fee,low=net,high=gross-fee+top,reason=tr['exit_reason']))
  if name not in ('QueueDiffusion','SizeVoteA','SizeVoteI'): raise ValueError(name)
  with (out/(name+'.csv')).open('x')as f:
   w=csv.DictWriter(f,fieldnames=rows[0]);w.writeheader();w.writerows(rows)
  stat=x.mean()/x.std(ddof=1)*len(x)**.5
  print(name,len(signals),len(rows),reasons,'cross',cross,'missing',missing,{key:round(float(sum(a[key]for a in rows)),7)for key in ['gross','fee','after','low','high']},'dd',dd(curve),'t',stat,'p',stud.sf(stat,len(x)-1),'monthly',monthly.round(4))
