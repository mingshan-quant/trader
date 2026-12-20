"""Phase accounting. Do not substitute unobserved proxy fills or execution costs."""
from decimal import Decimal as D
from pathlib import Path
from collections import Counter
import json,csv
book={int(x['t']):x for x in csv.DictReader(open('../r136q/SizeVoteA.csv'))}
ledger={int(p.stem):json.loads(p.read_bytes()) for p in Path('ledger').glob('*.json')}
assert len(book)==314 and ledger.keys()==book.keys()
for t,r in ledger.items():
 assert r['t']==t and r['s']==book[t]['s']
def stats(times,method):
 counts=Counter()
 totals=Counter()
 n=0
 for t in sorted(times):
    x=ledger[t][method]
    counts[x['status']]+=1
    if x['status']!='proxy_only':continue
    n+=1
    lo=min(x['values'],key=lambda v:D(v['low']))
    hi=max(x['values'],key=lambda v:D(v['high']))
    assert D(x['low'])==D(lo['low']) and D(x['high'])==D(hi['high'])
    counts['before_5s']+=x['delay']<5000
    counts['clock_possible']+=any(v['reason']=='clock' for v in x['values'])
    counts['stop_possible']+=any(v['reason']!='clock' for v in x['values'])
    counts['sequence_ambiguous']+=len(x['values'])==3
    for v in (lo,hi):
        assert D(v['gross'])-D(v['fees'])+D(v['funding_low'])==D(v['low'])
        assert D(v['gross'])-D(v['fees'])+D(v['funding_high'])==D(v['high'])
    for key in ['gross','fees','funding_low','low']:totals[key]+=D(lo[key])
    totals['high']+=D(hi['high'])
    totals['original_same_rows']+=D(book[t]['low'])
    totals['after_fee']+=D(lo['gross'])-D(lo['fees'])
 return dict(n=n,counts=dict(counts),sum_low_path_and_alternative_net=dict(totals)if n else None)
A,B=({t for t in ledger if ledger[t][k]['status']=='proxy_only'}for k in ['touch','through'])
assert B<=A
parts=dict(both=A&B,touch_only=A-B,neither=set(book)-A)
results=dict(whole={k:stats(set(ledger),k)for k in ('touch','through')},parts={})
for name,times in parts.items():
 results['parts'][name]=dict(n=len(times),original_low=sum(D(book[t]['low']) for t in times),**{k:stats(times,k) for k in ('touch','through')})
results['complete']=len(A)==len(B)==len(book)
results['actual_costs_known']=False
results['first_order_eligible_from_this_work']=False
print(json.dumps(results,default=str,indent=2))
