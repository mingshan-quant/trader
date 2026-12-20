from pathlib import Path
import json,csv,collections
records=[json.loads(l)for i in range(4) for l in Path(f'a{i}.jsonl').read_text().splitlines()]
assert len(records)==648 and all(b['t']-a['t']==43200000 for a,b in zip(records,records[1:]))
want={r['t'] for r in records if r['expected']}
prices=list(map(json.loads,open('../r136r/SizeVoteA-prices.jsonl')))
executed={int(x['t'])for x in csv.DictReader(open('../r136q/SizeVoteA.csv'))}
counts={}
for kind in ('entry','entry_check','entry_final'):
 z=[x for x in prices if x['action']==kind]
 times={x['t'] for x in z}
 assert len(times)==len(z)
 if kind=='entry':
    assert times-want=={t+900000 for t in want-executed}
 else:assert times==want
 if kind=='entry_final':assert all(x['ok'] for x in z)
 counts[kind]=len(z)
errors=[r for r in records if (not r['closed'] or not r['valid'] or r['got']!=r['expected'] or (r['expected'] and not(r['anchor'] and r['price'])))]
print(json.dumps(dict(clocks=len(records),intents=len(want),none=len(records)-len(want),matching_anchor=sum(r['anchor']==True for r in records),matching_price=sum(r['price']==True for r in records),fills=len(executed),total_errors=len(errors),counts=counts,examples=errors[:2])))
