"""UTC 日档。实时强平仅留本地。默认不连接网盘、不删除数据。"""
import argparse
import csv
from datetime import date, timedelta
import fcntl
import gzip
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import time
import unicodedata

DAY = 86400000
EPOCH = date(1970, 1, 1)
HERE = Path(__file__).resolve().parent
CHAIN, WHALES, ODDS, NEWS, OIL = CATS = ('链上借贷清算价', 'Hyperliquid大户仓位', '预测市场赔率', '新闻和重要数据公布时间', '原油')
COLUMNS = {
    CHAIN: ['symbol','view','levels','large'],
    WHALES: ['symbol','view','levels'],
    ODDS: ['topic','market_id','question','expiry_ms','bid','ask','volume','yes'],
    NEWS: ['kind','title','scheduled_ms'],
    OIL: ['kind','label','value']
}
ALLOWED = {('panel.chain','snapshot'):CHAIN, ('panel.hyperliquid','snapshot'):WHALES,
           ('panel.odds','probability'):ODDS, ('panel.news','headline'):NEWS,
           ('panel.events','release'):NEWS, ('panel.failures','panel.chain'):CHAIN,
           ('panel.failures','panel.hyperliquid'):WHALES, ('panel.failures','panel.events'):NEWS,
           ('panel.failures','panel.news'):NEWS, ('panel.failures','probability'):ODDS,
           ('panel.oil','quote'):OIL, ('panel.failures','panel.oil'):OIL}
COMMON = ['archive_ms','source_ms','received_ms','provider','mode','failed','stale','reason']
TTL = {'panel.chain':1800000, 'panel.hyperliquid':900000, 'panel.oil':5400000}
PREFIX = '按来源时刻/UTC日档/'
REMOTE_SUMMARY = '汇总.csv'
SUMMARY = ['日期','种类','行数','齐不齐']
VENUES = ('binance','bybit','okx')

def compact(d):
    return json.dumps(d, ensure_ascii=False, sort_keys=True, separators=(',',':'), allow_nan=False)

def fields(d,keys):
    return {k:d[k] for k in keys.split() if k in d and d[k] is not None and isinstance(d[k],(str,float,int))}

def safe(row):
    s = unicodedata.normalize('NFKC', compact(row))
    if re.search(r'(?i)(?:0x)?[0-9a-f]{40}', s):
        raise ValueError('记录含地址')
    return row

def csvbytes(rows):
    out=io.StringIO(newline='')
    csv.writer(out,lineterminator='\n').writerows(rows)
    return out.getvalue().encode()

def observations(db, until):
    # 只查五类。持仓量推算的 estimate 和三家真实 liquidation 均不上传。
    query = ','.join('(?,?)' for _ in ALLOWED)
    rows = db.execute(f"""SELECT provider,kind,symbol,occurred,received,data FROM observations
       WHERE (provider,kind) IN (VALUES {query}) AND received<? AND occurred<?
       ORDER BY max(received,occurred),received,rowid""", [f for pair in ALLOWED for f in pair]+[until,until])
    for p,k,s,t,r,txt in rows:
        c = ALLOWED[p,k]
        d = json.loads(txt)
        known = max(t,r)
        source = p
        failed = p=='panel.failures'
        ttl = d.get('ttl',TTL.get(p,DAY))
        stale = failed or d.get('stale',False) or r-t>ttl
        if failed:
            source = 'Polymarket' if k=='probability' else k
            values = [s]+['']*(len(COLUMNS[c])-1)
            if c==NEWS:
                values[0]='headline' if k=='panel.news' else 'release'
            key=(p,k,s)
            t=''
        elif k=='snapshot':
            if s not in ('BTC','ETH'):continue
            tag='loan' if c==CHAIN else 'whale'
            levels=[fields(x,'side price usd') for x in d['levels'] if x.get('kind')==tag]
            values=[s,'points',compact(sorted(levels,key=compact))]
            if c==CHAIN:
                large=[fields(x,'protocol chain side count low high price fullPrice debtUSD collateralUSD usd')
                       for x in d.get('large',[])]
                values.append(compact(sorted(large,key=compact)))
            key=(p,s)
        elif k=='probability':
            source = d.get('source',p)
            title = d['question']
            if re.search(r'\bcuba(?:n)?\b',title,re.I):
                s='古巴'
            values = [s,d.get('market_id',''),title,d.get('expiry_ms',''),d.get('bid',''),
                      d.get('ask',''),d.get('volume',''),float(d['value'])]
            if not 0<=values[-1]<=1:raise ValueError('赔率无效')
            key=(p,s)
        elif k=='quote':
            source = d.get('source',p)
            values = [d.get('kind','oil'), d.get('label','原油'), d['value']]
            key = (p,source,*values[:2])
        elif k=='headline':
            source=d.get('source',s)
            values=[k,d['title'],'']
            key=(p,s,d['title'],t)
        else:
            values=[k,d['name'],d['time']]
            key=(p,d['name'])
        yield c,key,safe([known,t,r,source,'live',int(failed),int(stale),d.get('reason',''),*values])


def bundles(db,until):
    prev={}; group={}; period=None
    for cat,key,row in observations(db,until):
        day=EPOCH+timedelta(days=row[0]//DAY)
        if period!=day:
            if group:yield period,group
            period=day;group={};prev.clear()
        if row[5] or prev.get(key)!=row[5:]:
            group.setdefault(cat,[]).append(row)
            prev[key]=row[5:]
    if group:yield period,group


def encode(cat,rows):
    cols = COMMON+COLUMNS[cat]
    if cat==ODDS:
        # 每个题号独立一列。旧快照没有编号，按题目全文分列，不与直采题拼接。
        def column(row):
            if row[5]:return None
            key,title=row[len(COMMON)+1:len(COMMON)+3]
            return 'yes_'+(key or 'legacy_'+hashlib.sha256(title.encode()).hexdigest()[:16])
        names = sorted({column(row) for row in rows if not row[5]})
        rows = [row+[row[-1] if name==column(row) else '' for name in names] for row in rows]
        cols += names
    raw=csvbytes([cols,*rows])
    result=io.BytesIO()
    with gzip.GzipFile(fileobj=result,mode='wb',filename='',mtime=0) as gz:gz.write(raw)
    return result.getvalue()

def md5(raw):
    return hashlib.md5(raw,usedforsecurity=False).hexdigest()

def save(local,data,*,directory=False):
    local.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
    if local.exists() and not directory:
        if local.read_bytes()!=data:raise ValueError('本地日文件不一致 '+local.name)
        return
    with tempfile.NamedTemporaryFile(dir=local.parent,delete=False) as tmp:
        tmp.write(data)
        tmp.flush()
        os.fsync(tmp.fileno())
    path=Path(tmp.name)
    try:
        if directory:os.replace(path,local)
        else:os.link(path,local)
    finally:path.unlink(missing_ok=True)

class Drive:
    def __init__(self,remote,runner=subprocess.run):
        if not re.fullmatch('[a-zA-Z][a-zA-Z0-9_-]*',remote):raise ValueError('需要专用远端名')
        self.base=remote+':'
        self.runner=runner

    def command(self,*args):
        r=self.runner(['rclone',*map(str,args),'--drive-scope','drive.file','--retries','1','--low-level-retries','1'],
                      capture_output=True,timeout=180,stdin=subprocess.DEVNULL)
        if r.returncode:
            raise RuntimeError('rclone '+args[0]+' 失败 '+str(r.returncode))
        return r.stdout

    def listing(self):
        raw=self.command('lsjson',self.base,'--recursive','--files-only','--hash-type','MD5')
        files={}
        for row in json.loads(raw):
            if not row['Path'].startswith(PREFIX):continue
            path=row['Path'][len(PREFIX):]
            if path in files:raise ValueError('远端重名')
            files[path]=next((v.lower() for k,v in row.get('Hashes',{}).items() if k.lower()=='md5'),'')
        return files

    def read(self,path):
        return self.command('cat',self.base+PREFIX+path)

    def send(self,file,path,*,append=False):
        args=[] if append else ['--immutable','--ignore-existing']
        self.command('copyto',file,self.base+PREFIX+path,'--checksum',*args)

def immutable(drive,listing,path,local,expected):
    if path not in listing:
        drive.send(local,path)
    elif listing[path]!=expected:
        raise ValueError('远端已有同名异档 '+path)
    if md5(drive.read(path))!=expected:
        raise ValueError('读回 MD5 不符 '+path)
    listing[path]=expected

def prune_liquidations(db,now):
    # 仅对明确选中的采集库和三家逐笔动手，逐家报告，完全独立于云端授权。
    result={}
    with db:
        for venue in VENUES:
            cur=db.execute("""DELETE FROM observations WHERE provider=? AND kind='liquidation'
                 AND typeof(received)='integer' AND received<?""",(venue,now-7*DAY))
            result[venue]=cur.rowcount
    return result

def known_index(data):
    if not data:return {}
    stream=csv.reader(io.StringIO(data.decode()))
    if next(stream)!=SUMMARY:raise ValueError('目录格式不同')
    rows={}
    for row in stream:
        key=tuple(row[:2])
        if (len(row)!=4 or key in rows or row[1] not in CATS or
            date.fromisoformat(row[0]).isoformat()!=row[0] or not row[2].isdigit()):
            raise ValueError('日期或种类异常')
        rows[key]=row
    return rows

def run(db,out,now,drive=None,prune=False):
    out=Path(out)/PREFIX
    today=now//DAY
    until=today*DAY
    listing=drive.listing() if drive else {}
    info=HERE/'README.md'
    old=b''
    if drive:
        immutable(drive,listing,'README.md',info,md5(info.read_bytes()))
        if REMOTE_SUMMARY in listing:
            old=drive.read(REMOTE_SUMMARY)
            if md5(old)!=listing[REMOTE_SUMMARY] or not old.endswith(b'\n'):
                raise ValueError('远端目录校验失败')
    directory=known_index(old)
    new=[]; expired=[]; verified=0; produced=0; found=set()
    ledger=out/'已校验.json'
    receipts=json.loads(ledger.read_text()) if ledger.exists() else {}
    for day,group in bundles(db,until):
        for cat,rows in group.items():
            name=f'{cat}/{day.year}/{day}.csv.gz'
            path=out/name
            key=(str(day),cat)
            found.add(key)
            # 当前上游只记录变化，没有完整的全天每次探测记录。不能宣称采集齐全。
            index=[*key,str(len(rows)),'未证齐']
            if key in directory and directory[key]!=index:raise ValueError('历史汇总冲突 '+name)
            blob=encode(cat,rows)
            checksum=md5(blob)
            past=(day-EPOCH).days+1<=today-7
            if path.exists() or listing.get(name)!=checksum or key not in directory or not past:save(path,blob)
            if drive:
                if name in listing and key in directory and listing[name]==checksum and not path.exists():
                    pass
                else:
                    immutable(drive,listing,name,path,checksum)
                    if past and path.exists():expired.append((path,checksum))
                receipts[name]=checksum
                verified+=1
            if key not in directory:new.append(index)
            produced+=1
    for day,cat in directory:
        if (day,cat) in found:continue
        name=f'{cat}/{day[:4]}/{day}.csv.gz'
        path=out/name
        expected=receipts.get(name)
        if name in listing:
            if expected and listing[name]!=expected:raise ValueError('远端已存内容变化 '+name)
            continue
        if not expected or not path.is_file() or path.is_symlink() or md5(path.read_bytes())!=expected:
            raise ValueError('网盘和本地源都缺 '+name)
        immutable(drive,listing,name,path,expected)
        verified+=1
    # 没有采集证据的日期只报告缺项，不创建一份堵住日后补传的空文件。
    seen=found|set(directory)
    first=min([today,(date(2027,1,2)-EPOCH).days]+[(date.fromisoformat(d)-EPOCH).days for d,_ in seen])
    gaps=[[str(EPOCH+timedelta(days=d)),c] for d in range(first,today) for c in CATS
          if (str(EPOCH+timedelta(days=d)),c) not in seen]
    save(out/'缺日期.csv',csvbytes([SUMMARY[:2],*gaps]),directory=True)
    combined=(old or csvbytes([SUMMARY]))+csvbytes(sorted(new))
    manifest=out/REMOTE_SUMMARY
    save(manifest,combined,directory=True)
    if drive:
        if combined!=old:
            if drive.listing().get(REMOTE_SUMMARY)!=listing.get(REMOTE_SUMMARY):
                raise ValueError('目录被其他进程更新')
            drive.send(manifest,REMOTE_SUMMARY,append=bool(old))
        if md5(drive.read(REMOTE_SUMMARY))!=md5(combined):raise ValueError('目录读回 MD5 不符')
        save(ledger,compact(receipts).encode(),directory=True)
        if prune:
            for path,checksum in expired:
                if not path.is_symlink() and md5(path.read_bytes())==checksum:path.unlink()
    return dict(gaps=len(gaps),days_files=produced,verified=verified,added=len(new),expired=len(expired) if prune else 0)

def readonly(path):
    return sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)

def main():
    os.umask(0o077)
    cli=argparse.ArgumentParser()
    cli.add_argument('--db',required=True,type=Path)
    cli.add_argument('--out',type=Path,required=True)
    cli.add_argument('--history',type=Path,help='接受旧定时任务参数。旧档已上传，不在新目录重复写入。')
    cli.add_argument('--remote')
    cli.add_argument('--expire',action='store_true')
    opts=cli.parse_args()
    now=time.time_ns()//1000000
    opts.out.mkdir(mode=0o700,parents=True,exist_ok=True)
    with (opts.out/'.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        if opts.expire:
            conn=sqlite3.connect(opts.db.resolve().as_uri()+'?mode=rw',uri=True,timeout=10)
            try:print('expired_local_only',prune_liquidations(conn,now))
            finally:conn.close()
        db=readonly(opts.db)
        try:
            print(run(db,opts.out,now,Drive(opts.remote) if opts.remote else None,opts.expire))
        finally:
            db.close()
if __name__=='__main__':main()
