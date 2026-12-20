from pathlib import Path
import hashlib,json
from functools import lru_cache
from decimal import Decimal
import pandas as pd
SRC=Path(__file__).resolve().parent
ROOT=SRC.parents[1]
START=1730419200000
SCORE_START=1735689600000
END=1767225600000
def sha(b):return hashlib.sha256(b).hexdigest()
def verify(path):
    for line in Path(path).read_text().splitlines():
        h,p=line.split('  ')
        assert sha((SRC/p).read_bytes())==h,p
verify(SRC/'frozen.sha256')
META=json.loads((SRC/'market_rules.json').read_bytes())
TICKERS=sorted(META['contracts'])
assert len(TICKERS)==29
@lru_cache
def info(s):
    d=META['contracts'][s]
    assert d['symbol']==s and d['status']=='TRADING' and d['contractType']=='PERPETUAL'
    f={r['filterType']:r for r in d['filters']}
    return dict(tick=f['PRICE_FILTER']['tickSize'],minimum=f['LOT_SIZE']['minQty'],step=f['LOT_SIZE']['stepSize'],maximum=f['LOT_SIZE']['maxQty'],cost=f['MIN_NOTIONAL']['notional'])
@lru_cache
def funding_ranges(s):
    assert s in TICKERS
    rec=json.loads((SRC/'data'/f'{s}-funding.json').read_bytes())
    interval=4 if s=='WIFUSDT' else 8
    assert len(rec)==426*24//interval and all(START+j*interval*3600000<=r[0]<START+j*interval*3600000+60000 and r[3]==interval and Decimal(r[4])<=Decimal(r[2])<=Decimal(r[5]) for j,r in enumerate(rec))
    return rec
def funding(s):
    return [r[:3] for r in funding_ranges(s)]
def market(s,minutes,mark=False):
    assert s in TICKERS and minutes in (15,60,240)
    tf={15:'15m',60:'1h',240:'4h'}[minutes]
    prefix=s+'-mark' if mark else s
    return pd.read_feather(SRC/'data'/f'{prefix}-{tf}.feather')
