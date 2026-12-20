import json,sys,csv
from pathlib import Path
from collections import Counter,defaultdict
from decimal import Decimal as D
sys.path.insert(0,'.')
from timecheck import tx,load,entry
book={int(b['t']):b for b in csv.DictReader(open('../r136q/SizeVoteA.csv'))}
by=defaultdict(Counter);data=[]
for t,x in tx.items():
 r=json.loads(Path(f'ledger/{t}.json').read_bytes())
 if r['through']['status']!='no_fill_proxy':continue
 assert r['touch']['status']=='proxy_only'
 a=x['amount'];q=x['open_rate'];s=book[t]['s']
 fills=[z for z in load(s,t) if z[0]<t+900000]
 assert entry(fills,x,True) is None and entry(fills,x,False)==t+r['touch']['delay']
 good=[(h,p,v) for h,p,v,m in fills if x['is_short']!=m and (p>=q if x['is_short'] else p<=q)]
 assert sum(v for h,p,v in good)>=a
 later=[z for z in good if z[0]>=t+5000]
 vol=sum((v for h,p,v in later),D(0))
 k='none' if not vol else 'short' if vol<a else 'enough'
 assert (k=='enough')==(entry([z for z in fills if z[0]>=t+5000],x,False)!=None)
 g=by[k]
 g['n']+=1;g['net_original']+=D(book[t]['low']);g['market_touch']+=D(r['touch']['low'])
 g['before5']+=r['touch']['delay']<5000
 g['strict_price_seen']+=any(p!=q for h,p,v in good)
 data.append(dict(t=t,delay=r['touch']['delay'],final=good[-1][0]-t,ratio=vol/a,status=k))
assert len(data)==15
assert sum(g['net_original'] for g in by.values())==D('0.924287514537508571')
assert sum(g['market_touch'] for g in by.values())==D('0.853297098537508571')
with open('../r152/detail.json','x')as f:json.dump(data,f,default=str)
print(json.dumps(dict(groups=by,earliest_last=min(r['final'] for r in data),latest_last=max(r['final'] for r in data),min_ratio=min(r['ratio'] for r in data if r['status']=='enough')),default=str))
