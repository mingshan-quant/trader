"""原生缺口：Freqtrade 不提供登记三元组冻结。
Freeze matched triples before seeing evaluation currencies."""
import sys, ast, json, operator, time
from pathlib import Path
import numpy as np

def predict(expr, x, cols):
    def calc(node):
        if isinstance(node,ast.Name): return x[:,cols[int(node.id[1:])]]
        if isinstance(node,ast.Constant): return float(node.value)
        if isinstance(node,ast.UnaryOp) and isinstance(node.op,ast.USub): return -calc(node.operand)
        return {ast.Add:operator.add,ast.Sub:operator.sub,ast.Mult:operator.mul}[type(node.op)](calc(node.left),calc(node.right))
    return calc(ast.parse(expr,mode='eval').body)

def select(x,root):
    rng = np.random.default_rng(221222)
    seen, records, counts = [],[],[0,0]
    start=int(sys.argv[1]) if len(sys.argv)>1 else 0
    for k in range(start+(240 if start==134 else 80)):
        if k in (56,134) and k<=start:
            prior=json.loads((root/'frozen.json').read_text())
            assert json.loads(json.dumps(records))==prior['records'] and counts==prior['counts']
            records, counts, root = [], [0,0], Path('runs2' if k==56 else 'runs3')
        paths = [root/f'{kind}{k}' for kind in ['real','shuffle']]
        while not all(p.exists() for p in paths): time.sleep(.1)
        a,b = [json.loads(p.read_text()) for p in paths]
        assert a['cols']==b['cols']
        counts = [s+d['n'] for s,d in zip(counts,[a,b])]
        cols=a['cols']
        for c in sorted(a['eq'].keys() & b['eq'].keys(),key=int):
            expr=a['eq'][c]
            used={int(v.id[1:]) for v in ast.walk(ast.parse(expr)) if isinstance(v,ast.Name)}
            while True:
                rand=rng.choice(x.shape[1],len(cols),replace=False).tolist()
                if any(rand[i]!=cols[i] for i in used): break
            triple=[(expr,cols),(expr,rand),(b['eq'][c],cols)]
            values=np.stack([predict(e,x,z) for e,z in triple])
            if not np.isfinite(values).all() or min(values.std(1))<1e-9: continue
            mu,sd=values.mean(1),values.std(1)
            sig=(values[0]-mu[0])/sd[0]
            if seen and np.max(np.abs(np.array(seen)@sig/len(sig)))>=.95: continue
            records.append(dict(k=k,c=int(c),triple=triple,mu=mu.tolist(),sd=sd.tolist()))
            seen.append(sig)
            if len(records)==100:break
        print(k,len(records),counts,flush=True)
        if k<start: continue
        if len(records)==100:break
        (root/f'next{k}').touch()
    (root/'done').touch()
    (root/'frozen.json').write_text(json.dumps(dict(records=records,counts=counts)))
if __name__=='__main__':
    d=np.load('data/train.npz')['X']
    x=d.reshape(-1,d.shape[-1])
    select((x-x.mean(0))/x.std(0),Path('runs'))
