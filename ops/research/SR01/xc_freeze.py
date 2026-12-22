"""原生缺口：Freqtrade 不提供按种子冻结前沿。
Collect frontiers in seed order. Keep the same 12-coin time grid for correlations."""
from pathlib import Path
import json,sys
import numpy as np
from freeze import predict
base,dest=map(Path,sys.argv[1:3])
stage=int(sys.argv[3])
for c in range(1,7):
    ref=[]
    for j in [0,1]:
        a=np.load(base/f'c{c}-{j}.npz')['X'][384::96]
        ref.append(a[np.isfinite(a).all((1,2))])
    ref=np.concatenate(ref).reshape(-1,10)
    for h in (1,4,16,96):
        rng=np.random.default_rng(221225+1000*c+h)
        hits=[];seen=[];counts=[0,0];times=[];seen_total=0
        for k in range((stage+1)*24):
            a,b=[json.loads((base/f'{c}_{h}_{k}_{arm}.json').read_text()) for arm in (0,1)]
            assert a['mu']==b['mu'] and a['sd']==b['sd']
            x=(ref-a['mu'])/a['sd']
            counts[0]+=a['n'];counts[1]+=b['n']
            times.extend([a['elapsed'],b['elapsed']])
            for complexity in sorted(a['eq'].keys()&b['eq'].keys(),key=int):
                e=a['eq'][complexity]
                original=list(range(10))
                while True:
                    perm=rng.permutation(10).tolist()
                    if any(perm[i]!=i and f'x{i}' in e for i in original):break
                triple=[(e,original),(e,perm),(b['eq'][complexity],original)]
                v=np.stack([predict(z,x,ids) for z,ids in triple])
                seen_total+=1
                if not np.isfinite(v).all() or v.std(1).min()<1e-9:continue
                sig=(v[0]-v[0].mean())/v[0].std()
                if seen and np.max(abs(np.array(seen)@sig/len(sig)))>=.95:continue
                if len(hits)>=(1+k//24)*100:break
                hits.append(dict(k=k,triple=triple,mu=a['mu'],sd=a['sd']))
                seen.append(sig)
        if stage:
            prev=json.loads((dest/f'{c}-{h}-0.json').read_text())['rows']
            assert json.loads(json.dumps(hits[:len(prev)]))==prev
        print(c,h,len(hits),seen_total,counts,round(max(times),3),flush=True)
        with (dest/f'{c}-{h}-{stage}.json').open('x') as f:json.dump(dict(rows=hits,counts=counts,elapsed=times),f)
