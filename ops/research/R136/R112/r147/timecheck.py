from pathlib import Path
from decimal import Decimal as D
import sys,zipfile,csv,io,hashlib,json
sys.path.insert(0,'.')
from grab import day
p,=Path('../r136r/result-fixed/SizeVoteA').glob('*.zip')
from freqtrade.data.btanalysis import load_file_from_zip
tx={x['open_timestamp']:x for x in json.loads(load_file_from_zip(p, p.with_suffix('.json').name),parse_float=D)['strategy']['SizeVoteA']['trades']}
def load(s,t):
 f=Path('raw')/f'{s}-aggTrades-{day(t)}.zip'
 assert Path(str(f)+'.CHECKSUM').read_text().split()==[hashlib.sha256(f.read_bytes()).hexdigest(),f.name]
 with zipfile.ZipFile(f) as z:
    rows=[];last=0
    for r in csv.DictReader(io.TextIOWrapper(z.open(f.stem+'.csv'))):
        ts=int(r['transact_time'])
        assert ts>=last;last=ts
        if t<=ts<t+9*3600000:
            assert r['is_buyer_maker'] in ('false','true')
            rows.append((ts,D(r['price']),D(r['quantity']),r['is_buyer_maker']=='true'))
 return rows
def entry(rows,x,strict):
 t=x['open_timestamp'];n=x['amount'];k=x['open_rate']
 for ts,p,a,ism in rows:
    if ts>=t+900000:break
    if ism==x['is_short']:continue
    delta=(p-k)*(1 if ism else -1)
    if delta<0 or (delta==0 and not strict):
        n-=a
        if n<=0:return ts
if __name__=='__main__':
 for s,t,m in [('SUIUSDT',1775566800000,492),('INJUSDT',1777683600000,494)]:
    x=tx[t];assert x['is_short']
    rows=load(s,t)
    for strict in (False,True):
        stamp=entry(rows,x,strict)
        if stamp is None: print(s,strict,'missing');continue
        due=stamp+480*60000
        mark=t+m*60000
        order='before-mark' if due<mark else 'after-mark' if due>=mark+60000 else 'uncertain'
        proxy=next((ts-due,p,a)for ts,p,a,ism in rows if ts>=due and not ism)
        print(s,strict,stamp-t,order,mark-due,*proxy)
