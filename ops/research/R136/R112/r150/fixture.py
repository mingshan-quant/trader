"""R150 使用的封闭历史响应。省略旧夹具的其他月份加载器。"""
from pathlib import Path
import sys,asyncio,csv,json,hashlib,zipfile,io,threading,contextlib
from datetime import datetime,timezone,timedelta
from unittest.mock import patch
D=Path.cwd()
assert D==Path.home() and D.name=='r150' and sys.flags.isolated and __debug__
sys.path.insert(0,str(D))
from dynamic import NAMES,pair,B
from ccxt.pro.binance import binance
from ccxt.base.decimal_to_precision import number_to_string
from freqtrade.exchange.binance import Binance
from freqtrade.exchange import exchange as exchange_module
from freqtrade.data.dataprovider import DataProvider
from freqtrade.enums import TradingMode,CandleType,RunMode
import freqtrade,ccxt
assert freqtrade.__version__=='2026.11'
T=1736641800000
F=CandleType.FUTURES
K=CandleType.MARK
W='WIFUSDT'
ALL=[(pair(s),'15m',F)for s in NAMES]
MARK=(pair(W),'15m',K)
def dt(n):return datetime.fromtimestamp(n/1000,timezone.utc)
class Memory(binance):
    # Native fetch_ohlcv, request_klines, generated endpoint, parser. Never initialize HTTP.
    def __init__(self,raw):
        self.options={'defaultType':'swap'};self.timeframes={'15m':'15m'}
        self.number_to_string=number_to_string
        self.features={};self.has={'fetchMarkOHLCV':True}
        self.markets={pair(s):dict(linear=True,swap=True,inverse=False,id=s,symbol=pair(s),quote='USDT',spot=False)for s in NAMES}
        self.raw=raw;self.calls=[];self.returned=[];self.now=T+5000;self.change=lambda *v:v[-1]
    def __del__(self):pass
    async def request(self,path,api,method,params,config):
        assert api==['fapiPublic']and method=='GET' and path in ('klines','markPriceKlines')
        assert params['limit']==499 and params['interval']=='15m'
        s=params['symbol'];clock=self.now//B*B
        begin=params.get('startTime',clock-498*B);end=min(begin+499*B,clock+B)
        z=(path,s,begin)
        self.calls.append(z)
        if begin<clock-498*B:await asyncio.sleep(.005)
        rows=[self.raw[path,s][i].copy() for i in range(begin,end,B)]
        self.returned.append(z)
        return self.change(path,s,begin,clock,rows)
class Offline(Binance):
    def __init__(self,raw):
        self._api=self._api_async=Memory(raw);self._is_demo_trading=False
        self._config=dict(candle_type_def=F,runmode=RunMode.DRY_RUN,timeframe='15m',dry_run=True)
        self._ft_has={**self._ft_has_default,**Binance._ft_has,**Binance._ft_has_futures}
        self.trading_mode=TradingMode.FUTURES
        self._startup_candle_count=117
        self.required_candle_call_count=self.validate_required_startup_candles(117,'15m')
        self._exchange_ws=None
        self._klines={};self._pairs_last_refresh_time={};self._pairs_last_poll_time={}
        self._ohlcv_partial_candle=self._ft_has['ohlcv_partial_candle']
        self._ohlcv_late_candle_grace_ms=self._ft_has['ohlcv_late_candle_grace_secs']*1000
        self.loop=asyncio.new_event_loop();self._loop_lock=threading.Lock()
        self.dp=DataProvider(self._config,self)
    def __del__(self):pass
    def refresh(self,now,items):
        client=self._api_async;client.now=now;clock=now//B*B
        with patch.multiple(exchange_module,
            dt_ts=lambda a=None:now if a is None else int(a.timestamp()*1000),
            timeframe_to_prev_date=lambda tf,date=None:dt(clock if date is None else int(date.timestamp()*1000)//B*B),
            timeframe_to_next_date=lambda tf,date=None:dt(clock+B),
            date_minus_candles=lambda tf,n:dt(clock-n*B)):
            self.dp.refresh(items)
