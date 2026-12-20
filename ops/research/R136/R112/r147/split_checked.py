import sys,csv,json
from pathlib import Path
from decimal import Decimal as D
from collections import Counter,defaultdict
sys.path[:0]=['.','../r136r']
from timecheck import tx
from sources import market,START
book={int(b['t']):b for b in csv.DictReader(open('../r136q/SizeVoteA.csv'))}
assert len(book)==len(tx)==314
U=900000
extra=[]
for t,x in tx.items():
 h=x['close_timestamp']
 if h<t+33*U:continue
 s=book[t]['s'];i=(t-START)//U
 m=market(s,15,True).iloc[i+33:(h-START)//U+1]
 z=float(x['initial_stop_loss_abs'])
 hit=m.index[(m.low<=z) if not x['is_short'] else (m.high>=z)]
 if len(hit):extra.append([s,t,int(hit[0])-i])
print('additional_mark',extra,flush=True)
if len(sys.argv)>1:sys.exit()
for sym,ts,idx in extra:
    rec=json.loads(Path("../r149/evidence",str(ts)+".json").read_text())
    assert rec["mark"] is not None and rec["mark"]<ts+idx*U
from freqtrade.enums import ExitCheckTuple,ExitType
from freqtrade.optimize.backtesting import Backtesting,OPEN_IDX
from sources import funding_ranges
def calc(w,fee,h):
    lo=hi=D(0)
    for ts,fr,_,_,bot,top in funding_ranges(s):
        if t<=ts<h+U:
            edges=[-a*d*D(r)*D(fr) for r in (bot,top)]
            if ts<t+U or ts>=h:edges.append(D(0))
            lo+=min(edges);hi+=max(edges)
    gross=d*(w-v);fees=v*D('.0002')+w*fee
    return gross,fees,lo,hi,gross-fees+lo,gross-fees+hi

groups=defaultdict(Counter);passive=defaultdict(Counter);c=Counter()
for t,x in tx.items():
    t=x['open_timestamp'];b=book[t];s=b['s'];d=int(b['d']);a=x['amount'];v=x['open_rate']*a;z=x['initial_stop_loss_abs']
    i=(t-START)//U
    assert t==START+i*U
    h=x['close_timestamp'];st=x['exit_reason']=='stop_loss'
    orig=calc(x['close_rate']*a,D('.0005' if st else '.0002'),h)
    assert orig[4:]==(D(b['low']),D(b['high']))
    feeonly=calc(x['close_rate']*a,D('.0005'),h)
    m=market(s,15,True).iloc[i:i+32]
    hit=m.index[(m.low<=float(z)) if d>0 else (m.high>=float(z))]
    if len(hit):
        when=START+int(hit[0])*U
        w=z
        c['trigger_before_8h']+=1
        if when==t:c['opening_bar_uncertain']+=1
    else:
        when=t+32*U
        f=market(s,15).iloc[i+32]
        row=[None]*10;row[OPEN_IDX]=f.open
        w=D(str(Backtesting._get_close_rate(None,tuple(row),None,f.date,ExitCheckTuple(exit_type=ExitType.CUSTOM_EXIT),480)))
        c['clock']+=1
    c['changed_stop']+=bool(len(hit))!=st
    c['changed_time']+=h!=when

    mkt=calc(a*w,D('.0005'),when)
    leg=json.loads(Path('ledger',str(t)+'.json').read_text())
    touch,through=(leg[k]['status']=='proxy_only' for k in ('touch','through'))
    assert touch or not through
    group='both' if through else 'touch_only' if touch else 'neither'
    for name in [group,'all']:
        g=groups[name];g['n']+=1
        for label,item in [('old',orig),('fee',feeonly),('bar',mkt)]:
            g[label]+=item[4]
        for k in ['touch','through']:
            if leg[k]['status']=='proxy_only':
                g[k]+=D(leg[k]['low'])
                g[k+'_covered']+=1
    if not st:
        r=json.loads(Path('../r149/evidence',str(t)+'.json').read_bytes())
        assert r['t']==t and r['h']==h
        for k in ['touch','through']:
            g=passive[k+'_'+r[k]['state']]
            g['n']+=1;g['old']+=orig[4];g['fee']+=feeonly[4];g['bar']+=mkt[4]
f=json.loads(Path('final.json').read_bytes())
assert [groups['all'][k]for k in ['old','fee','bar']]==list(map(D,'0.467740583641231796 -0.023459480578768204 0.329898837937440696'.split()))
for k in ('touch','through'):
    assert groups['all'][k]==D(f['whole'][k]['sum_low_path_and_alternative_net']['low'])
    assert sum(x['n']for key,x in passive.items() if key.startswith(k+'_'))==300
print(json.dumps(dict(groups=groups,passive=passive,common_delta=groups['both']['touch']-groups['both']['through'],touch_extra=groups['touch_only'].get('touch')),default=str,indent=1))
