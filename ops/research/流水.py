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


def opening_funding_second(ms):
    # 整点后 15 秒内开仓也可能被收刚过去那一期。
    return ms // 3600000 * 3600 if 0 < ms % 3600000 <= 15000 else None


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
    # 公开费率时间有毫秒尾差，按交收秒对齐。表盖过平仓就逐期对，结算周期可能中途改变。
    # 只有拿下一期预告补表尾时，才要求从开仓前起等间隔，防漏掉末期。
    times = [ms // 1000 for ms in proof['funding_times']]
    zero = {ms // 1000 for ms in proof.get('funding_zero', [])}
    error = '交收缺期、重复或与成交时刻重叠'
    require(times and times[0] < a // 1000 and all(x < y for x, y in zip(times, times[1:])) and zero.issubset(times), error)
    if times[-1] <= b // 1000:
        preview = proof.get('next_funding', 0) // 1000
        i = max(k for k, s in enumerate(times) if s < a // 1000)
        require(i >= 1 and preview > b // 1000 and
                all(y-x == preview-times[-1] for x, y in zip(times[i-1:], times[i:])), error)
        times.append(preview)
    # 连续固定 8 小时的旧表仍按原期次核。变档按 replay.settled 的 UTC 下一整点判，防费率和流水一起缺。
    if len(times) < 3 or any(y-x != 8*3600 for x, y in zip(times, times[1:])):
        for x, y in zip(times, times[1:]):
            if x <= b // 1000 and y >= a // 1000:
                require(any(y == (x // step + 1) * step for step in (3600, 7200, 14400, 28800)), error)
    # 只认实收，不能把更早一笔仓的费用算进来。
    actual = {ms // 1000: v for ms, v in events}
    hour = opening_funding_second(a)
    opening = hour in actual
    due = {s for s in times if a // 1000 <= s <= b // 1000 or opening and s == hour}
    require(len(actual) == len(events) and due - zero <= actual.keys() <= due
            and not any(actual[s] for s in zero & actual.keys())
            and all(a < ms < b or opening and ms // 1000 == hour and ms < a for ms, _ in events), error)
    funding = sum((v for _, v in events), Decimal(0))
    gross = sum(Decimal(r['realizedPnl']) for r in fills)
    fees = sum(Decimal(r['commission']) for r in fills)
    net = gross - fees + funding
    require(net == sum(v for _, _, v in rows), '收支不平')
    return net, gross, fees, funding, events


def evidence(net, native):
    # cost-编号.json 的原文。策略和 book 都按它的指纹认「核清」，写法只留这一处。
    from ops.risk.nav import encode
    return encode({'净额': str(net), '原生': str(Decimal(str(native)))})


def record(trade, net, root):
    # 「量成本」每平一笔，在丞相记下实付净额，策略核对后才开下一笔（#284）。流水不齐，read 先抛错，走不到这里，大将军重跑 book。
    # 已记下的不符不让后来的相符盖掉，要等核清。要重记，先移走本机 核对/ 里那份 receipt 再跑 book。
    if (trade['enter_tag'] or '').split('.')[0] != '量成本':
        return
    from ops.risk.nav import replace_file
    native, path = trade['close_profit_abs'], root/f"cost-{trade['trade_id']}.json"
    if not path.exists() or abs(Decimal(str(native)) - net) > Decimal('0.0001'):
        replace_file(path, evidence(net, native))


def statement(trade, api):
    base, quote = trade['pair'].split('/')
    verify(base.isalnum() and quote == 'USDT:USDT' and trade['is_open'] is False)
    symbol = base + 'USDT'
    start, end = trade['open_timestamp'] - 60000, trade['close_timestamp'] + 60000
    verify(start < end)
    # 交易所一次最多查 7 天。两头的毫秒都算在内，所以下一段从上一段末尾加 1 毫秒起，不漏不重。
    # 资金流水交易所只留三个月，更早的查不到，paid 会认出不齐。
    week = 604800000
    def ask(fetch):
        rows = []
        for a in range(start, end + 1, week):
            page = fetch(dict(symbol=symbol, startTime=a, endTime=min(a + week - 1, end), limit=1000))
            verify(len(page) < 1000 and all(r['symbol'] == symbol for r in page))
            rows += page
        return rows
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
    fills = ask(api.fapiPrivateGetUserTrades)
    verify(fills and len({r['id'] for r in fills}) == len(fills))
    fills.sort(key=lambda r: int(r['time']))
    # 前后一分钟内同合约的别笔连同流水剔掉，夹在本笔中间的照旧报错。
    mine = [i for i, r in enumerate(fills) if str(r['orderId']) in left]
    verify(mine)
    i, j = mine[0], mine[-1] + 1
    lo = int(fills[i-1]['time']) if i else start - 1
    after = fills[j] if j < len(fills) else None
    hi = int(after['time']) if after else end + 1
    fills = fills[i:j]
    a, b = int(fills[0]['time']), int(fills[-1]['time'])
    # 别笔同毫秒时分不清两笔的流水，不能把本笔的费用一起截掉。
    verify(lo < a and b < hi)
    for row in fills:
        number = str(row['orderId'])
        side, qty = left[number]
        verify(row['side'] == side and 0 < Decimal(row['qty']) <= qty)
        left[number] = side, qty - Decimal(row['qty'])
    verify(not any(q for _, q in left.values()))
    income = ask(api.fapiPrivateGetIncome)
    verify(len({(r['incomeType'], r['tranId']) for r in income}) == len(income))
    verify(all(r['incomeType'] in ('REALIZED_PNL', 'COMMISSION', 'FUNDING_FEE') for r in income))
    times = api.fapiPublicGetFundingRate(dict(symbol=symbol, startTime=start-86400000, limit=1000))
    rates = sorted((int(r['fundingTime']), Decimal(r['fundingRate'])) for r in times if r['symbol'] == symbol)
    verify(rates)
    # 两笔之间的交收，两边都要核。平仓同秒分不清归属，只从前笔剔除后笔开仓能认的那一条。
    fees = [r for r in income if r['incomeType'] == 'FUNDING_FEE']
    for r in fees:
        ms = int(r['time'])
        if i and lo <= ms < a:
            close, entry = lo, a
        elif after and b < ms <= hi:
            require(after['side'] in ('BUY', 'SELL') and Decimal(after['qty']) > 0
                    and not Decimal(after['realizedPnl']), '后笔开仓成交不符')
            close, entry = b, hi
        else:
            continue
        sec, value = ms // 1000, Decimal(r['income'])
        require(close // 1000 < sec == opening_funding_second(entry) and ms < entry
                and sum(int(v['time']) // 1000 == sec for v in fees) == 1
                and r['asset'] == 'USDT' and value.is_finite()
                and any(t // 1000 == sec and rate.is_finite() and (rate != 0 or value == 0) for t, rate in rates),
                '相邻两笔之间的交收归属不明')
        if entry == hi: income.remove(r)
    income = [r for r in income if lo < int(r['time']) < hi]
    funding = dict(funding_times=[t for t, _ in rates], funding_zero=[t for t, rate in rates if rate == 0])
    if rates[-1][0] // 1000 <= fills[-1]['time'] // 1000:
        live = api.fapiPublicGetPremiumIndex(dict(symbol=symbol))
        verify(live['symbol'] == symbol and int(live['nextFundingTime']) > int(live['time']) > fills[-1]['time'])
        funding['next_funding'] = int(live['nextFundingTime'])
    bases = {}
    for hour in {int(r['time']) // 3600000 * 3600000 for r in (fills[0], fills[-1])}:
        bar, = api.fapiPublicGetKlines(dict(symbol=symbol, interval='1h', startTime=hour, endTime=hour+3599999, limit=1))
        verify(int(bar[0]) == hour and int(bar[6]) == hour+3599999)
        bases[str(hour)] = bar[1]
    return dict(orders_matched=len(left), **funding, bases=bases,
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
    # 哪个标签都先核齐再交出去。不齐的一旦被 book 存成凭据，以后就不会再查。
    net, *_ = paid(proof, 'BUY' if trade['is_short'] else 'SELL')
    record(trade, net, root)
    return proof


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    try:
        print(json.dumps(read(int(sys.argv[1])), allow_nan=False))
    except Exception:
        sys.exit('未取得完整流水')
