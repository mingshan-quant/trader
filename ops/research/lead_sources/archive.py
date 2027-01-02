"""本机存公开观察值。只按记录首次可见时间提供，来源之间不合计。"""
from pathlib import Path
import datetime as dt, json, os, sqlite3, time, re, hashlib

ROOT = Path(__file__).resolve().parent
JST = dt.timezone(dt.timedelta(hours=9))
START = int(dt.datetime(2027,1,2,tzinfo=dt.timezone.utc).timestamp()*1000)
def now():
    return time.time_ns()//1_000_000
def parse(raw):
    return json.loads(raw)
def encode(data):
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(',',':'), sort_keys=True)
def digest(data):
    return hashlib.sha256(encode(data).encode()).hexdigest()
def universe():
    data=parse((ROOT/'symbols.json').read_bytes())
    names=data['symbols']
    if len(set(names))!=40 or not all(re.fullmatch(r'[A-Z0-9]{1,22}USDT',s) for s in names):
        raise ValueError("需当月合约名单")
    return names

class Archive:
    def __init__(self,path=ROOT/'public.sqlite'):
        os.umask(0o077)
        self.db=sqlite3.connect(path,timeout=15)
        self.db.executescript("""
        PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS observations(
          provider TEXT,kind TEXT,symbol TEXT,occurred INTEGER,received INTEGER,
          identifier TEXT, data TEXT,
          UNIQUE(provider,kind,symbol,identifier));
        CREATE INDEX IF NOT EXISTS times ON observations(provider,kind,symbol,received);
        CREATE TABLE IF NOT EXISTS checks(provider TEXT,kind TEXT,at INTEGER,status TEXT,n INTEGER,
          PRIMARY KEY(provider,kind));
        """)
    def add(self, provider,kind,symbol,occurred,received,key,record):
        if not (START<=received and START<=occurred<=received+5000):return 0
        string=encode(record)
        if re.search(r'(?i)0x[0-9a-f]{40}',string):raise ValueError('address')
        return self.db.execute("INSERT OR IGNORE INTO observations VALUES(?,?,?,?,?,?,?)",
            (provider,kind,symbol,occurred,received,str(key),string)).rowcount
    def check(self,p,k,status,n=0):
        self.db.execute("INSERT OR REPLACE INTO checks VALUES(?,?,?,?,?)",(p,k,now(),status,n))
        self.db.commit()
    def close(self):
        self.db.commit()
        self.db.close()
    def last(self,p,k,s,asof):
        # 估算的风险档不当作真实强平，不提供给训练。
        if k == 'estimate' or p == 'panel.failures':return
        row=self.db.execute("SELECT occurred,received,data FROM observations WHERE provider=? AND kind=? AND symbol=? AND received<=? AND occurred<=? ORDER BY occurred DESC,received DESC LIMIT 1",(p,k,s,asof,asof)).fetchone()
        if row:
            data = parse(row[2])
            if data.get('trainable') is False or data.get('stale') or data.get('failed'):return
            if 'ttl' in data and asof - row[0] > data['ttl']:return
            return {'occurred':row[0],'received':row[1],'data':data}
