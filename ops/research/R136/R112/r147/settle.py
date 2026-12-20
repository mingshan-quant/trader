from pathlib import Path
import sys,os,time,io,json,csv,zipfile,hashlib
from decimal import Decimal as D
sys.path[:0]=['.','../r136r']
from timecheck import tx,day,entry,load
from sources import funding_ranges,market,START
marked={t:(s,k) for s,t,k in json.load(open('mark-plan.json'))}
def first_mark(s,t,x):
 if t not in marked:return None
 sym,k=marked[t];assert s==sym and k>0
 name=s+'-1m-'+day(t)+'.zip'
 f=Path('../r139/minute')/name
 if not f.exists():f=Path('minute')/name
 assert Path(str(f)+'.CHECKSUM').read_text().split()==[hashlib.sha256(f.read_bytes()).hexdigest(),name]
 with zipfile.ZipFile(f) as z:
    data=list(csv.DictReader(io.TextIOWrapper(z.open(f.stem+'.csv'))))
 assert [int(v['open_time']) for v in data]==list(range(t//86400000*86400000,t//86400000*86400000+86400000,60000))
 for v in data:
    h=int(v['open_time'])
    if h<t:continue
    yes=D(v['high'])>=x['initial_stop_loss_abs'] if x['is_short'] else D(v['low'])<=x['initial_stop_loss_abs']
    if yes:
        assert (h-t)//900000==k
        return h
 raise AssertionError('mark missing')
def take(rows,ts,x):
 total=D(0);q=x['amount'];first=None
 for h,p,a,ism in rows:
    if h<ts or ism==x['is_short']:continue
    if first is None:first=h
    v=min(a,q);q-=v;total+=v*p
    if not q:return total,first,h
 raise ValueError('missing exit proxy')
def settle(x,s,t,fills,tick):
 stamp=entry(fills,x,tick)
 if stamp is None:return dict(status='no_fill_proxy')
 due=stamp+28800000;stop=first_mark(s,t,x)
 direction=-1 if x['is_short'] else 1
 possible=[]
 if stop is None or due<stop+60000:possible.append(('clock',due))
 if stop is not None and due>=stop:
    possible.append(('stop_minute_open',stop))
    possible.append(('stop_minute_end',stop+60000))
 vals=[]
 for reason,trigger in possible:
    out,first,end=take(fills,trigger,x);v=x['open_rate']*x['amount']
    gross=direction*(out-v);fee=v*D('.0002')+out*D('.0005')
    lo=hi=D(0)
    for t0,fr,_,_,low,high in funding_ranges(s):
        if stamp<=t0<=end:
            edges=[-x['amount']*direction*D(fr)*D(p) for p in (low,high)]
            if stamp==t0 or t0>=first:edges.append(D(0))
            lo+=min(edges);hi+=max(edges)
    vals.append(dict(reason=reason,delay=first-trigger,gross=gross,fees=fee,funding_low=lo,funding_high=hi,low=gross-fee+lo,high=gross-fee+hi))
 return dict(status='proxy_only',delay=stamp-t,mark=stop,values=vals,low=min(v['low'] for v in vals),high=max(v['high'] for v in vals))
def evaluate(t):
 x=tx[t];s=x['pair'].split('/')[0]+'USDT';rows=load(s,t)
 assert rows and rows[0][0]>=t and rows[-1][0]>=t+8*3600000
 return dict(t=t,s=s,touch=settle(x,s,t,rows,False),through=settle(x,s,t,rows,True))
def run():
 out=Path('ledger');out.mkdir(exist_ok=True)
 assert len(tx)==314
 done=set(int(p.stem) for p in out.glob('*.json'))
 assert done.issubset(tx)
 while True:
    seen=0
    for t,x in tx.items():
        if t in done:continue
        s=x['pair'].split('/')[0]+'USDT';p=Path('raw')/f'{s}-aggTrades-{day(t)}.zip'
        if not p.exists() or time.time()-p.stat().st_mtime<2:continue
        r=evaluate(t)
        dest=out/f'{t}.json'
        tmp=dest.with_suffix('.tmp')
        with tmp.open('x')as f:json.dump(r,f,default=str)
        os.replace(tmp,dest);done.add(t);seen+=1
    if seen: print('processed',len(done),flush=True)
    if len(done)==314:break
    try:os.kill(int(Path('all.pid').read_text()),0)
    except ProcessLookupError:
        if not seen:break
    time.sleep(5)
 print('completed',len(done),'remaining',len(tx)-len(done),flush=True)
if __name__=='__main__':run()
