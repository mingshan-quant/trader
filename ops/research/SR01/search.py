"""原生缺口：Freqtrade 不提供隔离符号搜索。
Run from the isolated directory. Julia and temporary models remain inside it."""
import time, json, sys, os
from pathlib import Path
import numpy as np
from scipy.stats import ttest_1samp
import pysr
from juliacall import Main as jl

seed = 221222
jl.seval("const SR01Calls = Threads.Atomic{Int64}(0)")
loss = """function loss112(tree, dataset::Dataset{T,L}, options)::L where {T,L}
    Threads.atomic_add!(Main.SR01Calls, 1)
    z, ok = eval_tree_array(tree, dataset.X, options)
    ok || return L(Inf)
    return sum(abs2, z .- dataset.y) / dataset.n
end"""
def fit(x,y,k,exam=False,iterations=5,seconds=30):
    start = time.monotonic()
    model = pysr.PySRRegressor(niterations=16 if exam else iterations, populations=3,
        population_size=32, ncycles_per_iteration=95, maxsize=13, binary_operators=["+","-","*"],
        unary_operators=[], loss_function=loss, precision=32, progress=False, verbosity=0,
        parallelism='serial', deterministic=True, random_state=seed+k, temp_equation_file=True,
        timeout_in_seconds=seconds, should_optimize_constants=True, model_selection="accuracy")
    before = int(jl.seval('SR01Calls[]'))
    model.fit(x.astype('float32'),y.astype('float32'))
    n = int(jl.seval('SR01Calls[]'))-before
    assert n>0
    print('eval',k,n,round(time.monotonic()-start,3),flush=True)
    return model,n

def exam(X,Y):
    cut = len(X)*2//3
    x = X.reshape(-1,X.shape[-1])[:,:4]
    n = cut*4
    x = (x-x[:n].mean(0))/x[:n].std(0)
    import secrets, hashlib
    pairs = [(i,j) for i in range(4) for j in range(4) if i!=j and {i,j}!={0,1}]
    i,j = secrets.choice(pairs)
    ticket = json.dumps([i,j,secrets.token_hex(32)])
    with Path('runs/draw.json').open('x') as f: f.write(ticket)
    print("commitment",hashlib.sha256(ticket.encode()).hexdigest(),flush=True)
    raw = x[:,i]-x[:,j]
    z = (raw-raw[:n].mean())/raw[:n].std()
    rng = np.random.default_rng(seed)
    y = .006*z+.012*rng.standard_normal(len(x))
    model,count = fit(x[:n],y[:n]*100,0,True)
    print(model.equations_[["complexity","loss","equation"]].to_string(index=False))
    pred = model.predict(x)
    truth = z[n:]
    corr = np.corrcoef(pred[n:],truth)[0,1]
    ret,long,short = Y[cut:,:,1,:].reshape(-1,3).T
    def score(signal):
        s = signal[n:]
        s = (s-signal[:n].mean())/signal[:n].std()
        return np.where(s>=.5,y[n:]+long-ret,np.where(s<=-.5,-y[n:]+short+ret,0)).reshape(-1,4).mean(1)
    random = [score(rng.standard_normal(len(x))-rng.standard_normal(len(x))) for _ in range(100)]
    wins = int((ttest_1samp(random,0,axis=1,alternative='greater').pvalue<=.05/100).sum())
    print('exam',i,j,str(model.sympy()),corr,score(z).mean(),score(pred).mean(),wins,count,flush=True)
    print("daily_return_corr",np.corrcoef(score(z),score(pred))[0,1])
    assert corr>=.85 and min(score(z).mean(),score(pred).mean())>0 and wins<=5
    Path('runs/fresh.ok').write_text(str(count))

def worker(X,Y,kind):
    assert Path('runs/exam.ok').is_file()
    start = int(sys.argv[2]) if len(sys.argv)>2 else 0
    out = Path({0:'runs',56:'runs2',134:'runs3'}[start])
    for k in range(start,start+(240 if start==134 else 80)):
        if (out/"done").exists(): break
        rng = np.random.default_rng(seed+k)
        cols = rng.choice(X.shape[-1],size=10,replace=False)
        x = X[:,:,cols].reshape(-1,len(cols))
        x = (x-x.mean(0))/x.std(0)
        y = Y[:,:,k%4,0]
        if start==134 or k%8>=4: y = y-y.mean(1,keepdims=True)
        if kind=='shuffle':
            y=np.concatenate([y[b:b+7] for b in rng.permutation(np.arange(0,len(y),7))])
        model,n = fit(x,y.ravel()*100,k)
        eq = {int(r.complexity):str(r.equation) for r in model.equations_.itertuples() if 'x' in str(r.equation)}
        path=out/f'{kind}{k}'
        path.with_suffix('.tmp').write_text(json.dumps(dict(cols=cols.tolist(),n=n,eq=eq)))
        path.with_suffix('.tmp').replace(path)
        while not (out/f'next{k}').exists() and not (out/"done").exists(): time.sleep(.05)

if __name__=='__main__':
    d=np.load('data/train.npz')
    if sys.argv[1]=='exam': exam(d['X'],d['Y'])
    else: worker(d['X'],d['Y'],sys.argv[1])
