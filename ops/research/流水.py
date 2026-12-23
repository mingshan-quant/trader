"""原生缺口：交易导出没有逐笔实付和交收。只在丞相按交易编号核对，订单号不出机。"""
import json
import logging
import os
import sys
from decimal import Decimal
from pathlib import Path


def verify(ok):
    if not ok:
        raise ValueError('未对平')


def statement(trade, api):
    base, quote = trade['pair'].split('/')
    verify(base.isalnum() and quote == 'USDT:USDT' and trade['is_open'] is False)
    symbol = base + 'USDT'
    start, end = trade['open_timestamp'] - 60000, trade['close_timestamp'] + 60000
    verify(0 < end - start < 604800000)
    query = dict(symbol=symbol, startTime=start, endTime=end, limit=1000)
    left = {}
    for order in trade['orders']:
        qty = Decimal(str(order['filled']))
        if not qty:
            continue
        number = str(order['order_id'])
        side = order['ft_order_side']
        if side == 'stoploss':
            side = 'buy' if trade['is_short'] else 'sell'
            stop = api.fapiPrivateGetAlgoOrder(dict(algoId=number))
            verify(str(stop['algoId']) == number and stop['algoStatus'] == 'FINISHED' and stop['symbol'] == symbol)
            number = str(stop['actualOrderId'])
        verify(number not in left and qty > 0)
        verify(side in ('buy', 'sell'))
        left[number] = side.upper(), qty
    fills = api.fapiPrivateGetUserTrades(query)
    verify(0 < len(fills) < 1000 and len({r['id'] for r in fills}) == len(fills))
    fills.sort(key=lambda r: int(r['time']))
    for row in fills:
        number = str(row['orderId'])
        side, qty = left[number]
        verify(row['side'] == side and row['symbol'] == symbol and 0 < Decimal(row['qty']) <= qty)
        left[number] = side, qty - Decimal(row['qty'])
    verify(not any(q for _, q in left.values()))
    income = api.fapiPrivateGetIncome(query)
    verify(len(income) < 1000 and len({(r['incomeType'], r['tranId']) for r in income}) == len(income))
    verify(all(r['symbol'] == symbol and r['incomeType'] in ('REALIZED_PNL', 'COMMISSION', 'FUNDING_FEE') for r in income))
    times = api.fapiPublicGetFundingRate(dict(symbol=symbol, startTime=start-86400000, limit=1000))
    stamps = sorted(int(r['fundingTime']) for r in times if r['symbol'] == symbol)
    if stamps[-1] < end:
        live = api.fapiPublicGetPremiumIndex(dict(symbol=symbol))
        verify(live['symbol'] == symbol and int(live['time']) > fills[-1]['time'])
        if stamps[-1] <= fills[-1]['time']:
            stamps.append(int(live['nextFundingTime']))
    bases = {}
    for hour in {int(r['time']) // 3600000 * 3600000 for r in (fills[0], fills[-1])}:
        bar, = api.fapiPublicGetKlines(dict(symbol=symbol, interval='1h', startTime=hour, endTime=hour+3599999, limit=1))
        verify(int(bar[0]) == hour and int(bar[6]) == hour+3599999)
        bases[str(hour)] = bar[1]
    return dict(orders_matched=len(left), funding_times=stamps, bases=bases,
                fills=[{k:r[k] for k in ('side','price','qty','quoteQty','commission','commissionAsset','realizedPnl','time')} for r in fills],
                bills=[{k:r[k] for k in ('incomeType','income','asset','time')} for r in income])


def read(number):
    import ccxt
    from freqtrade_client.ft_rest_client import FtRestClient
    cfg = json.loads(Path('/run/secrets/ft.json').read_bytes())
    x, a = cfg['exchange'], cfg['api_server']
    client = FtRestClient(os.environ['FT_URL'], a['username'], a['password'])
    native = client.trade(number)
    root = Path(os.getenv('RISK_DIR', '/freqtrade/user_data/risk'))
    trade, = [t for t in json.loads((root/'trades.json').read_bytes()) if t['trade_id'] == number]
    fields = ('trade_id','strategy','enter_tag','pair','amount','is_open','is_short','open_timestamp','close_timestamp',
              'open_rate','close_rate','stop_loss_abs','exit_reason','funding_fees','close_profit_abs')
    def orders(row):
        return sorted((o['order_id'], o['ft_order_side'], o['filled']) for o in row['orders'] if o['filled'])
    verify(all(trade[k] == native[k] for k in fields) and orders(trade) == orders(native))
    return dict(export_matches=True, trade={k:trade[k] for k in fields},
                **statement(native, ccxt.binanceusdm(dict(apiKey=x['key'], secret=x['secret']))))


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    try:
        print(json.dumps(read(int(sys.argv[1])), allow_nan=False))
    except Exception:
        sys.exit('未取得完整流水')
