import pathlib,sys,json,csv,collections
from decimal import Decimal as D
from freqtrade.data.btanalysis import load_backtest_stats
from unittest.mock import patch
from user_data import adverse
root,d=map(pathlib.Path,sys.argv[1:])
f=next(root.glob('replay/backtest_results/*.zip'))
tick=json.loads(pathlib.Path("ops/research/transfer/months.json").read_bytes())
for k,bt in load_backtest_stats(f)['strategy'].items():
    ts=bt["trades"]
    print(k,len(ts),collections.Counter(t["exit_reason"] for t in ts),'native',sum(D(str(t['profit_abs'])) for t in ts),'dd',bt['max_drawdown_abs'])
    bad=[t for t in ts if t["exit_reason"] not in ('elapsed','stop_loss') or (t['exit_reason']=='elapsed' and t['close_timestamp']-t['open_timestamp']!=259200000)]
    print('other',[(t['open_date'],t['close_date'],t['pair'],t['exit_reason'],t['profit_abs']) for t in bad])
    good=[t for t in ts if t not in bad]
    path=root/(k+'.csv')
    if bad:
        assert all(t['exit_reason']=='force_exit' for t in bad)
        with patch.object(adverse,'load_backtest_stats',return_value={'strategy':{k:{**bt,'trades':good}}}):
            r=list(adverse.audit(f,d,k,4320,tick,5))
        path=root/(k+'.closed.csv')
        with path.open('x') as out:
            w=csv.DictWriter(out,fieldnames=list(r[0]));w.writeheader();w.writerows(r)
    rows=list(csv.DictReader(path.open()))
    assert len(good)==len(rows)
    print('complete',len(rows), 'mark mismatch',sum(not t['early']<=t['b']<=t['late'] for t in rows))
    for field in ['native','gross','fee','funding','net']:print(field,sum(D(r[field]) for r in rows))
    net=sorted(D(r['net']) for r in rows)
    print('no top3',sum(net[:-3]),'mean',sum(net)/len(net),'by side',[(side,sum(D(r['net']) for r in rows if r['side']==side)) for side in ('1','-1')])
