from pathlib import Path
import sys
sys.path[:0]=['.','../r136r','../r139']
from sources import market,START
from timecheck import tx,day
import json
plan=[]
U=900000
for t,x in tx.items():
 s=x['pair'].split('/')[0]+'USDT'
 i=(t-START)//U;z=float(x['initial_stop_loss_abs'])
 m=market(s,15,True).iloc[i:i+33]
 hit=m.index[(m.low<=z) if not x['is_short'] else (m.high>=z)]
 if len(hit):plan.append((s,t,int(hit[0])-i))
print('marked',len(plan),flush=True)
with open('mark-plan.json','x') as f:json.dump(plan,f)
