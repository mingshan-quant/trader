import sys,json,csv
from pathlib import Path
from decimal import Decimal as D
from collections import Counter,defaultdict
sys.path.insert(0,'.')
from timecheck import load,entry,tx
out=Path('../r151')
book={int(r['t']):r for r in csv.DictReader(open('../r136q/SizeVoteA.csv'))}
assert set(tx)==set(book) and len(tx)==314
if len(sys.argv)>1:
 for t in sorted(tx)[int(sys.argv[1])::4]:
    p=Path(f'ledger/{t}.json')
    if not p.exists():continue
    r=json.loads(p.read_bytes())
    x=tx[t];rows=load(book[t]['s'],t)
    side={}
    later=[v for v in rows if t+5000<=v[0]<t+900000]
    for k in ('touch','through'):
        a=entry(rows,x,k=='through');b=entry(later,x,k=='through')
        assert (a is None and r[k]['status']=='no_fill_proxy') or a==t+r[k]['delay']
        assert b is None or a<=b
        side[k]='both_missing' if a is None else 'lost' if b is None else 'moved' if b!=a else 'same'
    print(json.dumps([t,side]),flush=True)
else:
 rows={};z=defaultdict(Counter)
 for p in sorted(out.glob('part-*.jsonl')):
    for line in p.read_text().splitlines():
        t,g=json.loads(line);assert t not in rows;rows[t]=g
        for k,v in g.items():
            a=z[k+'_'+v];a['n']+=1;a['net_original']+=D(book[t]['low'])
 print(json.dumps(dict(n=len(rows),groups=z),default=str))
