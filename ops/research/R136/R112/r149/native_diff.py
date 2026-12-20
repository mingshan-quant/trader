import sys,json
from pathlib import Path
from decimal import Decimal as D
sys.path[:0]=['.','../r136r']
from freqtrade.optimize.backtesting import Backtesting,HIGH_IDX,LOW_IDX
from sources import START,market
from timecheck import tx,load
U=900000
def match(lo,hi,q):
 row=[None]*12;row[LOW_IDX]=float(lo);row[HIGH_IDX]=float(hi)
 return bool(Backtesting._get_order_filled(None,float(q),tuple(row)))
for path in sorted(Path('../r149/evidence').glob('*.json')):
 r=json.loads(path.read_bytes());t=r['t'];x=tx[t]
 if not any(r[key]['state']=='before_due_only' for key in ('touch','through')):continue
 h=x['close_timestamp'];s=r.get('s',x['pair'].split('/')[0]+'USDT')
 data=load(s,t);q=x['close_rate']
 candle=market(s,15).iloc[(h-START)//U]
 assert match(candle.low,candle.high,q)
 for key in ('touch','through'):
    if r[key]['state']!='before_due_only':continue
    delay=r[key]['delay'];due=t+32*U+delay
    prices=[p for ts,p,_,_ in data if due<=ts<h+U]
    assert prices
    print(s,t,key,'elapsed-ms',delay,'exit',q,'min/max',min(prices),max(prices),'FT',match(min(prices),max(prices),q),'reached',min(prices)<=q if x['is_short'] else max(prices)>=q)
