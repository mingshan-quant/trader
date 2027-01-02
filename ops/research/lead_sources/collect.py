"""一次获取尚未落盘的公开数据。外部文字作为数据，禁止执行。"""
import argparse, datetime as dt, fcntl, os, time, math, re
from urllib.request import urlopen, Request
from urllib.parse import urlencode
from urllib.error import HTTPError
if __package__:
    from .archive import ROOT, Archive, START, digest, now, parse, universe, encode
else:
    from archive import ROOT, Archive, START, digest, now, parse, universe, encode
DAY = 86400000
PANEL='https://aba415319ming.github.io/market-dashboard/latest.json'
LOG='https://raw.githubusercontent.com/aba415319ming/market-dashboard/log/'
PUBLIC='https://fapi.binance.com'
KINDS={'oi':('/futures/data/openInterestHist',300000),'ratio':('/futures/data/globalLongShortAccountRatio',300000),
       'funding':('/fapi/v1/fundingRate',3600000),'minute':('/fapi/v1/klines',60000)}

def get(url,tag=None):
    headers={'If-None-Match':tag} if tag else {}
    with urlopen(Request(url,headers=headers),timeout=10) as r:
        raw=r.read()
        return raw,r.headers.get('ETag'),now()

def project(obj,names):
    return {k:obj[k] for k in names.split() if k in obj}

# Polymarket Gamma public-search 直接提供市场编号、交易簿最优价、成交量和各市场更新时间。
SUBJECTS = {'Iran': ('伊朗', r'\biran(?:ian|ians)?\b'), 'Israel': ('以色列', r'\bisrael(?:i|is)?\b'),
            'Hormuz': ('霍尔木兹', r'\bhormuz\b')}
SEARCH = 'https://gamma-api.polymarket.com/public-search?'
DENIED = {401,403,418,429,451}
MINUTE = 60000
MILITARY = re.compile(
    r'\b(?:war|military|army|troops?|strikes?|air[- ]?strikes?|attacks?|inva(?:de\w*|sion)|missiles?|'
    r'drones?|bomb(?:s|ed|ing|ardment)?|raid\w*|offensive|withdraw\w*|blockad\w*|hostilities|'
    r'cease[- ]?fire\w*|truce|armistice|peace|negotiat\w*|talks|diplomac\w*|'
    r'(?:nuclear|security) (?:deal|agreement)|reach(?:es)? (?:a |an )?(?:deal|agreement))\b', re.I)
PASSAGE = re.compile(
    r'\b(?:transit\w*|traffic|pass(?:age|ing|es)?|through|ship\w*|tankers?|vessels?|'
    r'(?:re)?open\w*|clos\w*|restrict\w*|navigat\w*|cross\w*)\b', re.I)
SPORT = re.compile(
    r'\b(?:sports?|soccer|football|tennis|baseball|basketball|world cup|olympic\w*|nba|nhl|nfl|'
    r'mlb|fifa|uefa|eurovision|talent show|mock draft|draft pick)\b', re.I)


def relevant(title, match):
    if not title or not re.search(match, title, re.I) or SPORT.search(title):
        return False
    return bool(MILITARY.search(title) or
                (re.search(SUBJECTS['Hormuz'][1],title,re.I) and PASSAGE.search(title)))


def timestamp(value):
    t = dt.datetime.fromisoformat(value.replace('Z', '+00:00'))
    if not t.tzinfo:
        raise ValueError('时区缺失')
    return int(t.timestamp() * 1000)


def choose(doc, subject, received):
    topic, match = SUBJECTS[subject]
    offers = []
    for event in doc.get('events') or []:
        for row in event.get('markets') or []:
            title = row.get('question')
            if (not relevant(title, match) or not row.get('active')
                    or row.get('closed') or row.get('archived') or not row.get('acceptingOrders')):
                continue
            try:
                outcomes = row['outcomes']
                if isinstance(outcomes, str):
                    outcomes = parse(outcomes)
                if outcomes != ['Yes','No']:
                    continue
                src = timestamp(row['updatedAt'])
                expiry = timestamp(row['endDate'])
                bid, ask = float(row['bestBid']), float(row['bestAsk'])
                vol = float(row.get('volumeNum', row.get('volume')))
                mid = str(row['id'])
                if (not mid.isdecimal() or not 0 < bid <= ask < 1 or not 0 <= vol < math.inf
                        or src > received + 5000 or expiry <= received or re.search(r'(?i)0x[a-f0-9]{40}', title)):
                    continue
            except (ValueError, TypeError, KeyError, AttributeError, OverflowError):
                continue
            ttl = min(expiry-src, 90*MINUTE)
            offers.append(dict(source='Polymarket', topic=topic, market_id=mid, question=title,
                               expiry_ms=expiry, bid=bid, ask=ask, volume=vol, value=(bid+ask)/2,
                               ttl=ttl, time=src, stale=received-src>ttl))
    if not offers:
        raise ValueError('无对应盘口')
    return max(offers, key=lambda x: (not x['stale'], x['volume'], x['market_id']))


def failed(db, kind, symbol, why):
    # 旧表的 occurred 必填，失败时占位。来源时刻留空，不能拿接收时刻回填。
    received = now()
    info = dict(source_ms=None, failed=True, stale=True, reason=why)
    db.add('panel.failures',kind,symbol,received,received,received,info)


def odds(db, subjects=SUBJECTS):
    blocked = ROOT/'polymarket.refused'
    for subject in subjects:
        label = SUBJECTS[subject][0]
        if blocked.exists():
            failed(db, 'probability',label,'暂停请求')
            continue
        try:
            raw, _, at = get(SEARCH+urlencode(dict(q=subject, events_status='active',limit_per_type=20)))
            row = choose(parse(raw), subject, at)
            row['failed'] = False
            written = db.add('panel.odds','probability',label,row['time'],at,digest([at//DAY,row]),row)
            db.check('polymarket',subject,'stale' if row['stale'] else 'ok',written)
            continue
        except HTTPError as exc:
            err = 'http '+str(exc.code)
            if exc.code in DENIED:
                blocked.touch()
        except (ValueError,KeyError,TypeError,AttributeError,OSError) as exc:
            err = type(exc).__name__
        failed(db, 'probability',label,err)
        db.check('polymarket',subject,err)


def correct_topics(db):
    count = 0
    with db.db:
        for rowid, raw in db.db.execute("""SELECT rowid,data FROM observations
                   WHERE provider='panel.odds' AND kind='probability' AND symbol IN ('war','peace')"""):
            record = parse(raw)
            if re.search(r'\bcuba(?:n)?\b',record.get('question',''),re.I):
                record['label'] = '古巴'
                db.db.execute("UPDATE observations SET symbol='古巴',data=? WHERE rowid=?", (encode(record),rowid))
                count += 1
        db.db.execute("""UPDATE observations SET kind='estimate',
                       data=json_set(data,'$.label','估算','$.trainable',json('false'))
                       WHERE provider IN ('panel.okx','panel.gate') AND kind='snapshot'""")
    return count


def extract(doc):
    for sym,c in doc['coins'].items():
        if sym not in ('BTC','ETH'):
            continue
        for kind,src,name in [('whale','hyperliquid','whales'),('loan','chain','loans')]:
            info = c.get(name) or {}
            if not info.get('at'):
                continue
            points = [project(x,'side price usd kind') for x in c.get('points',[]) if x.get('kind')==kind]
            payload = dict(summary=project(info,'source count checked total coverage partial backfillFailed forwardFailed activeUSD block'),
                           levels=points, ttl=(30 if kind == 'loan' else 15)*MINUTE)
            if kind=='loan':
                payload['large']=[project(x,'protocol chain side count low high price at fullPrice debtUSD collateralUSD usd')
                                  for x in info.get('large',[])]
            yield 'panel.'+src, 'snapshot', sym, info['at'], payload
        for kind,src in [('estimate','binance'),('okx','okx'),('gate','gate')]:
            source = (c.get('interests') or {}).get(src) or {}
            if not source.get('time'):
                continue
            points = [project(x,'side price usd kind') for x in c.get('points',[]) if x.get('kind')==kind]
            yield 'panel.'+src,'estimate',sym,source['time'],dict(levels=points,label='估算',trainable=False,ttl=15*MINUTE)
        events = ((c.get('extras') or {}).get('events') or {})
        for event in events.get('value') or []:
            if '期权' not in event['name']:
                yield 'panel.events','release','',events.get('time') or doc['generated'],project(event,'time name')
    risk = doc.get('risk') or {}
    if risk.get('oil') and risk['oil'].get('time') and risk['oil'].get('value') is not None:
        yield 'panel.oil','quote','',risk['oil']['time'],project(risk['oil'],'source kind label value time ttl')
    for row in risk.get('news') or []:
        yield 'panel.news','headline',row['source'],row['time'],project(row,'title time topic source')
    for row in risk.get('opens') or []:
        yield 'panel.events','session','',doc['generated'],project(row,'time label source')


def snapshots(db, raw, received):
    doc = parse(raw)
    if not START <= doc['generated'] <= received+5000:
        raise ValueError('来源时间无效')
    n = 0
    seen = set()
    for provider,kind,symbol,at,row in extract(doc):
        if not at or not START <= at <= received+5000:
            continue
        ttl = row.get('ttl',DAY)
        row.update(failed=False,stale=received-at>ttl,ttl=ttl)
        key = digest([received//DAY, None if provider=='panel.events' else at,row])
        n += db.add(provider,kind,symbol,at,received,key,row)
        seen.add((provider,symbol))
    if ('panel.oil','') not in seen:
        failed(db,'panel.oil','','缺少原油报价')
    if 'news' not in (doc.get('risk') or {}):
        failed(db,'panel.news','','缺少新闻')
    if not any('events' in (c.get('extras') or {}) for c in doc['coins'].values()):
        failed(db,'panel.events','','缺少日程')
    for provider in ('panel.chain','panel.hyperliquid'):
        for symbol in ('ETH','BTC'):
            if (provider,symbol) not in seen:
                failed(db,provider,symbol,'本次无来源时刻')
    return n

def logrows(db,raw,received):
    n=0
    for line in raw.splitlines():
        if not line:continue
        r=parse(line)
        if r['symbol'] not in ('BTC','ETH'):continue
        payload=project(r,'t layer bar algorithmVersion event kind time occurred priceTime status version direction probability invalid')
        n+=db.add('panel.log','event',r['symbol'],r['t'],received,digest(r),payload)
    return n

def panel(db):
    today=dt.datetime.now(dt.timezone.utc)
    # log 每日一份。只读今天起的文件，跨 UTC 午夜后再补前一日的末尾。
    entries=[('latest',PANEL,snapshots)]
    for day in (today,today-dt.timedelta(days=1)):
        if day.date()>=dt.date(2027,1,2):
            entries.append((day.date().isoformat(),day.strftime(LOG+'%Y/%Y-%m-%d.jsonl'),logrows))
    for kind,url,handler in entries:
        refused = ROOT/(kind+'.refused')
        tag = ROOT/(kind+'.etag')
        try:
            if refused.exists():
                state = '暂停请求'
            else:
                buf,etag,at=get(url,tag.read_text() if kind!='latest' and tag.exists() else None)
                changed=handler(db,buf,at)
                db.check('panel',kind,'ok',changed)
                if etag:tag.write_text(etag)
                continue
        except HTTPError as exc:
            if exc.code==304:
                db.check('panel',kind,'unchanged')
                continue
            if exc.code in DENIED:refused.touch()
            state = 'http '+str(exc.code)
        except (ValueError,TypeError,AttributeError,KeyError,OSError) as exc:
            state = type(exc).__name__
        if kind=='latest':
            for provider in ('panel.chain','panel.hyperliquid','panel.news','panel.events','panel.oil'):
                failed(db,provider,'',state)
        else:
            failed(db,'log',kind,state)
        db.check('panel',kind,state)

def items(k,rows,s,at):
    for row in rows:
        if k=='minute':
            if row[6]>=at:continue
            yield row[6],row[0],dict(zip(('t','o','h','l','c','v','T','q','n','V','Q'),row))
        elif row['symbol']==s:
            t=row.get('timestamp',row.get('fundingTime'))
            yield t,t,row

def snapshot_request(db,s,k,at):
    path,resolution=KINDS[k]
    params={'symbol':s}
    if k=='minute':
        # 只补近期 1 分钟收盘线，首次启动最多取 499 根。当前未闭合线不能落盘。
        end=at//60000*60000-1
        begin=max(START,end+1-resolution*499)
        have={row[0] for row in db.db.execute("SELECT occurred FROM observations WHERE provider='binance' AND symbol=? AND kind=? AND occurred BETWEEN ? AND ?",(s,k,begin,end))}
        missing=[t for t in range(begin+59999,end+1,resolution) if t not in have]
        if not missing:return
        params.update(startTime=missing[0]-59999,endTime=missing[-1],interval='1m',limit=499)
    else:
        latest,=db.db.execute("SELECT MAX(occurred) FROM observations WHERE provider='binance' AND symbol=? AND kind=?",(s,k)).fetchone()
        if latest and latest//resolution>=at//resolution:return
        if k=='funding':
            params.update(startTime=max(START,(latest or 0)+1),limit=100)
        else:
            params.update(period='5m',limit=8,startTime=max(START,(latest or 0)+1,at-8*resolution))
    return PUBLIC+path+'?'+urlencode(params)

def market(db):
    symbols=universe()
    if (ROOT/'binance.refused').exists():
        db.check('binance','rest','blocked');return
    for k in KINDS:
        n=errors=0
        for s in symbols:
            url=snapshot_request(db,s,k,now())
            if not url:continue
            try:
                raw,_,at=get(url)
                for occurred,key,value in items(k,parse(raw),s,at):
                    n+=db.add('binance',k,s,occurred,at,key,value)
                db.db.commit()
            except HTTPError as exc:
                if exc.code in {403,401,418,429,451}:
                    (ROOT/'binance.refused').touch()
                    db.check('binance',k,'denied '+str(exc.code),n)
                    return
                errors+=1
            except (KeyError,TypeError,ValueError,OSError):
                errors+=1
            time.sleep(.12)
        db.check('binance',k,'ok' if not errors else f'errors {errors}',n)

if __name__=='__main__':
    arg=argparse.ArgumentParser()
    arg.add_argument('--mode',choices=('panel','market','both','correct-topics'),default='both')
    mode=arg.parse_args().mode
    os.umask(0o077)
    with (ROOT/'.rest.lock').open('a') as lock:
        try:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:raise SystemExit(0)
        db=Archive()
        try:
            if mode!='market':
                print('古巴题更正',correct_topics(db))
                if mode=='correct-topics':raise SystemExit
                odds(db)
                panel(db)
            if mode!='panel':market(db)
            for row in db.db.execute("SELECT provider,kind,status,n FROM checks ORDER BY 1,2"):print(*row)
        finally: db.close()
