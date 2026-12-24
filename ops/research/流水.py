"""原生缺口：交易导出没有逐笔实付和交收。只在丞相按交易编号核对，订单号不出机。"""
import json
import logging
import os
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path


def verify(ok):
    if not ok:
        raise ValueError('未对平')


def require(ok, message):
    if not ok:
        raise ValueError(message)


def paid(proof, close):
    """按成交核对交易所流水，齐了才给实付净额。close 是平仓方向。"""
    fills = proof['fills']
    a, b = fills[0]['time'], fills[-1]['time']
    charges = Counter()
    for r in fills:
        price, qty, quote, fee, gross = (Decimal(r[k]) for k in ('price', 'qty', 'quoteQty', 'commission', 'realizedPnl'))
        require(r['commissionAsset'] == 'USDT' and price > 0 and qty > 0 and price * qty == quote
                and fee >= 0 and (r['side'] == close or not gross), '成交额、手续费或盈亏不符')
        for kind, value in (('COMMISSION', -fee), ('REALIZED_PNL', gross)):
            if value:
                charges[kind, r['time'], value] += 1
    rows = [(r['incomeType'], int(r['time']), Decimal(r['income'])) for r in proof['bills']]
    require(all(r['asset'] == 'USDT' for r in proof['bills']) and
            Counter(r for r in rows if r[0] != 'FUNDING_FEE') == charges, '交易所实付流水不齐')
    events = sorted((ms, value) for kind, ms, value in rows if kind == 'FUNDING_FEE')
    # 公开费率时间有毫秒尾差，按交收秒对齐。覆盖持仓前后各一次交收，防末期流水尚未到达。
    times = [ms // 1000 for ms in proof['funding_times']]
    if 'next_funding' in proof:
        times.append(proof['next_funding'] // 1000)
    i = max(k for k, s in enumerate(times) if s < a // 1000)
    j = min(k for k, s in enumerate(times) if s > b // 1000)
    require(i >= 1 and all(times[k] - times[k - 1] == times[i] - times[i - 1] > 0 for k in range(i+1, j+1))
            and [ms // 1000 for ms, _ in events] == times[i+1:j] and all(a < ms < b for ms, _ in events),
            '交收缺期、重复或与成交时刻重叠')
    funding = sum((v for _, v in events), Decimal(0))
    gross = sum(Decimal(r['realizedPnl']) for r in fills)
    fees = sum(Decimal(r['commission']) for r in fills)
    net = gross - fees + funding
    require(net == sum(v for _, _, v in rows), '收支不平')
    return net, gross, fees, funding, events


def record(trade, proof, root):
    # 「量成本」每平一笔，在丞相记下实付净额，策略核对后才开下一笔（#284）。流水不齐就抛错，不写，大将军重跑 book。
    # 已记下的不符不让后来的相符盖掉，要等核清。要重记，先移走本机 核对/ 里那份 receipt 再跑 book。
    if (trade['enter_tag'] or '').split('.')[0] != '量成本':
        return
    from ops.risk.nav import encode, replace_file
    net, *_ = paid(proof, 'BUY' if trade['is_short'] else 'SELL')
    native, path = Decimal(str(trade['close_profit_abs'])), root/f"cost-{trade['trade_id']}.json"
    if not path.exists() or abs(native - net) > Decimal('0.0001'):
        replace_file(path, encode({'净额': str(net), '原生': str(native)}))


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
    proof = dict(export_matches=True, trade={k:trade[k] for k in fields},
                 **statement(native, ccxt.binanceusdm(dict(apiKey=x['key'], secret=x['secret']))))
    record(trade, proof, root)
    return proof


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    try:
        print(json.dumps(read(int(sys.argv[1])), allow_nan=False))
    except Exception:
        sys.exit('未取得完整流水')
