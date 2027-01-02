"""公开推送。只有收到订阅确认或真实行情才记连接成功，拒绝即停。"""
import argparse, asyncio, fcntl, os
if __package__:
    from .archive import ROOT, Archive, digest, encode, now, parse, universe
else:
    from archive import ROOT, Archive, digest, encode, now, parse, universe
URL={'binance':'wss://fstream.binance.com/market/stream',
     'bybit':'wss://stream.bybit.com/v5/public/linear'}
def subscription(provider, names):
    if provider=='binance':
        return {'method':'SUBSCRIBE','params':['!forceOrder@arr']+[s.lower()+'@kline_1m' for s in names]+[s.lower()+'@markPrice' for s in names],'id':1}
    listed=parse((ROOT/'bybit-instruments.json').read_bytes())['symbols']
    return {'op':'subscribe','args':['allLiquidation.'+s for s in names if s in listed]}
def packets(provider,msg,_received):
    if provider=='binance':
        e=msg.get('data',msg)
        if e.get('e')=='forceOrder':
            o=e['o']
            yield 'liquidation',o['s'],o['T'],digest(o),dict(time=o['T'],order_side=o['S'],bankruptcy_or_order_px=o['p'],avg_fill_px=o.get('ap'),quantity=o['q'],filled=o.get('z'),status=o.get('X'))
        elif e.get('e')=='kline' and e['k']['x']:
            k=e['k']
            yield 'minute',e['s'],k['T'],k['t'],{x:k[x] for x in ['t','T','o','h','l','c','v','q','V','Q','n']}
        elif e.get('e')=='markPriceUpdate':
            # 每币每分钟保留首份标记价及当时预测资金费，不当作实付。
            yield 'mark',e['s'],e['E'],e['E']//60000,dict(mark=e['p'],index=e['i'],indicative_rate=e['r'],next_funding=e['T'])
    elif provider=='bybit' and msg.get('topic','').startswith('allLiquidation.'):
        seen={}
        for e in msg['data']:
            ident=digest(e)
            seen[ident]=seen.get(ident,0)+1
            if seen[ident]>1:ident+=':'+str(seen[ident])
            yield 'liquidation',e['s'],e['T'],ident,dict(time=e['T'],position_side=e['S'],bankruptcy_px=e['p'],quantity=e['v'])
async def pinger(ws):
    while True:
        await asyncio.sleep(18)
        await ws.send('{"op":"ping"}')
async def listen(db,provider,names,deadline):
    from websockets.asyncio.client import connect
    from websockets.exceptions import InvalidStatus
    marker=ROOT/(provider+'.refused')
    if marker.exists():
        db.check(provider,'socket','blocked');return
    while now()<deadline:
        ping=None
        try:
            async with connect(URL[provider],open_timeout=12,close_timeout=4,ping_interval=24,ping_timeout=20) as ws:
                await ws.send(encode(subscription(provider,names)))
                if provider=='bybit':ping=asyncio.create_task(pinger(ws))
                cnt=0;last=0;flush=0;seen={}
                while now()<deadline:
                    try: raw=await asyncio.wait_for(ws.recv(),timeout=min(42,max(.05,(deadline-now())/1000)))
                    except TimeoutError:
                        if now()>=deadline:return
                        raise
                    at=now()
                    msg=parse(raw)
                    if msg.get('code') or msg.get('success') is False:
                        marker.touch()
                        db.check(provider,'socket','refused');return
                    if msg.get('success') is True or msg.get('id')==1 and 'result' in msg:
                        db.check(provider,'socket','subscribed');last=at
                    for k,s,t,key,d in packets(provider,msg,at):
                        if k=='mark':
                            if seen.get(s)==key:continue
                            seen[s]=key
                        cnt+=db.add(provider,k,s,t,at,key,d)
                        if k=='liquidation' or at-flush>=1000:db.db.commit();flush=at
                    if at-last>30000:db.check(provider,'socket','connected',cnt);last=at
        except InvalidStatus as ex:
            status=ex.response.status_code
            if 400<=status<500:
                marker.touch()
                db.check(provider,'socket','denied '+str(status));return
            db.check(provider,'socket','http '+str(status))
        except Exception as ex:
            db.check(provider,'socket',type(ex).__name__)
        finally:
            if ping:ping.cancel()
            db.db.commit()
        await asyncio.sleep(min(35,max(0,(deadline-now())/1000)))
async def main(seconds):
    names=universe()
    db=Archive()
    try:
        deadline=now()+1000*seconds
        await asyncio.gather(*[listen(db,v,names,deadline) for v in URL])
    finally:db.close()
if __name__=='__main__':
    p=argparse.ArgumentParser()
    p.add_argument('--seconds',type=int,default=300)
    a=p.parse_args()
    os.umask(0o077)
    with (ROOT/'.socket.lock').open('a') as f:
        try:fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise SystemExit(0)
        asyncio.run(main(a.seconds))
