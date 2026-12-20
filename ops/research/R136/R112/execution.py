import sys,csv,zipfile,collections,requests,concurrent.futures
sys.path.insert(0,'.')
from sources import *
from decimal import Decimal as D
p,=Path('result-fixed/SizeVoteA').glob('*.zip')
with zipfile.ZipFile(p) as z: trades=json.loads(z.read(p.stem+'.json'),parse_float=D)['strategy']['SizeVoteA']['trades']
net={int(x['t']):D(x['low']) for x in csv.DictReader(open('../r136q/SizeVoteA.csv'))}
urls=[];tags=collections.defaultdict(list)
for x in trades:
 t=x['open_timestamp'];h=x['close_timestamp'];s=x['pair'].split('/')[0]+'USDT';d=1 if not x['is_short']else -1
 i=(t-START)//900000;j=(h-START)//900000
 m=market(s,15,True).iloc[i:j+1];l=market(s,15)
 z=x['initial_stop_loss_abs']
 hits=m.index[(m.low<=float(z)) if d>0 else (m.high>=float(z))]
 stop=x['exit_reason']=='stop_loss'
 if stop:
  date=pd.Timestamp(h,unit='ms').strftime('%Y-%m-%d')
  urls.append(f'https://data.binance.vision/data/futures/um/daily/bookTicker/{s}/{s}-bookTicker-{date}.zip')
 for key,b in [('stop',stop),('different',bool(len(hits))!=stop or (stop and len(hits) and hits[0]!=j)),('strict_cross',d*(x['open_rate']-D(str(l.open.iloc[i])))>0),('touch',x['open_rate']==D(str(l.open.iloc[i]))),('exit_cross',not stop and -d*(x['close_rate']-D(str(l.open.iloc[j])))>=0)]:
  if b:tags[key].append(net[t])
for k,v in tags.items():print(k,len(v),float(sum(v)),float(sum(net.values())-sum(v)))
with concurrent.futures.ThreadPoolExecutor(3)as ex:
 print(collections.Counter(ex.map(lambda u:requests.head(u,timeout=12).status_code,urls)))
