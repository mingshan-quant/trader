"""原生缺口：Freqtrade 不提供分段导出开发样本。
SR01. Export only the registered development slice, one half at a time."""
import math, hashlib, sys
from pathlib import Path
import numpy as np
import pandas as pd

def features(t, m):
    c, v = t.close, t.volume
    d, r = c/m.close-1, c.pct_change()
    cols = [r, d, (t.high-t.low)/c, (c-t.low)/(t.high-t.low+1e-12)]
    for l in (6,12,24,48,72):
        cols += [c.pct_change(l-1), r.rolling(l-1).std(), v/v.rolling(l).mean()-1,
                 d.rolling(l).mean(), d-d.shift(l-1)]
    return pd.concat(cols, axis=1)

def build(coin, market, hashes, limits):
    def get(key, freq):
        f = market/f'{coin}_USDT_USDT-{key}.feather'
        assert hashlib.sha256(f.read_bytes()).hexdigest() == hashes[f.name], f.name
        t = pd.read_feather(f).set_index('date')
        t = t.loc[(t.index >= '2024-04-01') & (t.index < '2024-08-01')]
        assert t.index.equals(pd.date_range('2024-04-01','2024-08-01',freq=freq,inclusive='left',tz='UTC')), f.name
        assert np.isfinite(t.to_numpy()).all()
        return t
    t, m, minute, mark, f = [get(*k) for k in [('1h-futures','1h'),('1h-mark','1h'),
        ('1m-futures','1min'),('1m-mark','1min'),('1h-funding_rate','8h')]]
    fee = f.funding_rate.reindex(t.index,fill_value=0).to_numpy()*m.open.to_numpy()
    qty, step, usd = limits[coin]
    i = np.arange(96,len(t)-16,24)
    X = features(t,m)
    blind = np.stack([features(t.iloc[:a-1],m.iloc[:a-1]).iloc[-1].to_numpy() for a in i])
    np.testing.assert_allclose(X.iloc[i-2],blind,atol=1e-10,rtol=1e-7)
    # Future close is not available at the cutoff.
    def cheat(a): return a.close.shift(-2)/a.close-1
    assert np.isfinite(cheat(t).iloc[i-2]).all()
    assert all(pd.isna(cheat(t.iloc[:a-1]).iloc[-1]) for a in i)
    entry = minute.iloc[i*60].reset_index(drop=True)
    amount = np.maximum(qty,np.ceil(usd / mark.open.to_numpy()[i*60]/step)*step)
    values = []
    for h in (4,8,12,16):
        end = minute.iloc[(i+h)*60].reset_index(drop=True)
        good = (entry.volume >= amount) & (end.volume >= amount)
        assert good.all(), (coin,h,good.sum())
        funding = np.array([fee[a+1:a+h+1].sum() for a in i])
        raw = end.open/entry.open-1
        both = [raw]
        for side, buy, sell in [(1,entry.high,end.low),(-1,end.high,entry.low)]:
            cost = .0005*(buy+sell) + side*funding + np.maximum(0,side*fee[i])
            both.append((sell-buy-cost)/entry.open)
        values.append(np.stack(both,axis=-1))
    print(coin,len(i),'min_qty',amount.min(),'max_qty',amount.max(),'cutoff_ok')
    return blind, np.stack(values,axis=1)

if __name__=='__main__':
    _,market,sha,rules,group,out=sys.argv
    hashes = {name:digest for digest,name in map(str.split,Path(sha).read_text().splitlines())}
    limits = {c:list(map(float,r)) for c,k,*r in map(str.split,Path(rules).read_text().splitlines()) if k=='rules'}
    coins = {'train':'AAVE LINK SOL AVAX','score':'ADA APT ARB ATOM'}[group].split()
    X,Y = [np.stack(items,axis=1) for items in zip(*(build(c,Path(market),hashes,limits) for c in coins))]
    assert np.isfinite(X).all() and np.isfinite(Y).all()
    np.savez(out,X=X,Y=Y)
    print(X.shape,Y.shape,hashlib.sha256(Path(out).read_bytes()).hexdigest())
