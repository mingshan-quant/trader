import sys,json,hashlib,csv,io,zipfile
from pathlib import Path
from decimal import Decimal as D
from collections import Counter
sys.path.insert(0,'.')
from timecheck import tx,load,day
from settle import first_mark
U=900000
plans={(r['pair'],r['t']):r for r in map(lambda s:json.loads(s,parse_float=D),open('../r136r/SizeVoteA-prices.jsonl')) if r['action']=='exit'}
book={int(x['t']):x for x in csv.DictReader(open('../r136q/SizeVoteA.csv'))}
assert len(tx)==len(book)==314 and len(plans)==315
def exit_check(fills,x,r,earliest,strict):
 n=x['amount'];at=r['t'];q=r['quote']
 assert (r['order']=='buy')==x['is_short']
 for ts,p,a,ism in fills:
    if ts<earliest:continue
    if ts>=at+U:break
    if ism!=x['is_short']:continue
    delta=(p-q)*(1 if ism else -1)
    if delta<0 or (delta==0 and not strict):
        n-=a
        if n<=0:return ts
 return None
def calc(t,x):
 s=book[t]['s'];ledger=json.loads(Path(f'ledger/{t}.json').read_text())
 assert ledger['t']==t and ledger['s']==s
 h=x['close_timestamp'];last=plans[x['pair'],h]
 assert h-t in [32*U,33*U,34*U] and last['quote']==x['close_rate']
 seq=[plans[x['pair'],at] for at in range(t+32*U,h+1,U)]
 fills=load(s,t)
 stop=first_mark(s,t,x)
 ans=dict(t=t,h=h,n=len(seq),mark=stop)
 for k in ['touch','through']:
    strict=k=='through'
    f=ledger[k]
    if f['status']!='proxy_only':
        ans[k]=dict(state='no_entry');continue
    due=t+32*U+f['delay']
    stamp=exit_check(fills,x,last,h,strict)
    stamp_due=exit_check(fills,x,last,max(h,due),strict)
    early=[r['t'] for r in seq[:-1] if exit_check(fills,x,r,max(due,r['t']),strict) is not None]
    state=('absent' if stamp is None else 'before_due_only' if stamp_due is None else 'timed')
    if stamp_due is not None and stop is not None:
        if stamp_due>=stop+60000:state='mark_first'
        elif stamp_due>=stop:state='order_unclear'
    ans[k]=dict(state=state,delay=f['delay'],original=stamp,delayed=stamp_due,earlier_quotes=early)
 return ans
d=Path('../r149');out=d/'evidence'
for t,x in tx.items():
 if x['exit_reason']!='clock':continue
 file=out/f'{t}.json'
 if not file.exists() and (Path('ledger')/file.name).exists():
    res=calc(t,x)
    tmp=file.with_suffix('.tmp')
    with tmp.open('x')as f:json.dump(res,f)
    tmp.replace(file)
rows=[json.loads(p.read_text())for p in out.glob('*.json')]
for k in ['touch','through']:
 print(k,len(rows),dict(Counter(r[k]['state']for r in rows)),sum(bool(r[k].get('earlier_quotes'))for r in rows))
