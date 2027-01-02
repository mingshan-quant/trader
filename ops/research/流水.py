"""原生缺口：交易导出没有逐笔实付和交收。只在丞相按交易编号核对，订单号不出机。"""
import fcntl
import json
from hashlib import sha256
import logging
import os
import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from time import time_ns


TRIAL = 'LeadLimit'
FIELDS = ('trade_id', 'strategy', 'enter_tag', 'pair', 'amount', 'is_open', 'is_short', 'open_timestamp',
          'close_timestamp', 'open_rate', 'close_rate', 'stop_loss_abs', 'exit_reason', 'funding_fees', 'close_profit_abs')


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
    # 整点后 15 秒内开仓也可能被收刚过去那一期。只认实收，不能把更早一笔仓的费用算进来。
    actual = {ms // 1000: v for ms, v in events}
    hour = a // 3600000 * 3600
    opening = 0 < a % 3600000 <= 15000 and hour in actual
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


def order_digest(trade):
    # 只留有成交委托的摘要，复用凭据时也能比对，单号不用跟着凭据传。
    rows = sorted((o['order_id'], o['ft_order_side'], str(Decimal(str(o['filled'])).normalize()))
                  for o in trade['orders'] if o['filled'])
    return sha256(json.dumps(rows).encode()).hexdigest()


def entry_fills(rows, side, number=None):
    # 在丞相逐笔核过交易所订单号，凭证只带摘要。拆成多笔的同一委托也按首成计。
    items = sorted((str(r['orderId'] if number is None else number), r['time'], str(Decimal(r['qty']).normalize()))
                   for r in rows if r['side'] == side)
    return sha256(json.dumps(items).encode()).hexdigest()


def opened(trade, proof):
    fills = proof['fills']
    first, created = fills[0]['time'], trade['open_timestamp']
    if trade['enter_tag'] != TRIAL:
        return abs(first - created) <= 60000
    # Freqtrade 的 open_timestamp 是建单时刻，order_filled_timestamp 可能是撤余确认时刻。
    side = 'sell' if trade['is_short'] else 'buy'
    entries = [o for o in trade.get('orders', ()) if o['filled'] and o['ft_order_side'] == side]
    if len(entries) != 1 or not proof.get('order_digest'):
        return False
    o, = entries
    sent = o.get('order_timestamp')
    return (o.get('order_type') == 'limit' and o.get('is_open') is False and o.get('order_id')
            and type(sent) is int and abs(sent - created) <= 60000 and sent <= first
            and proof.get('entry_fills') == entry_fills(fills, side.upper(), o['order_id']))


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
            verify(len(page) < 1000)
            rows += page
        return rows
    left, quotes = {}, {}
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
        # RPC 的 safe_price 是成交均价。逐单取原委托价，凭证只带买卖方向和价格。
        if trade.get('enter_tag') == TRIAL and order.get('order_type') == 'limit' and order.get('price') is None:
            offer = api.fapiPrivateGetOrder(dict(symbol=symbol, orderId=number))
            verify(str(offer['orderId']) == number and offer['symbol'] == symbol
                   and offer['side'] == side.upper() and offer['type'] == 'LIMIT'
                   and Decimal(offer['executedQty']) == qty and Decimal(offer['price']) > 0)
            quotes[side] = offer['price']
    fills = ask(api.fapiPrivateGetUserTrades)
    verify(fills and len({r['id'] for r in fills}) == len(fills))
    fills.sort(key=lambda r: int(r['time']))
    # 前后一分钟里可能挨着同合约的另一笔。它不夹在这一笔中间，就连同它的流水剔掉；夹在中间的，下面照旧报错。
    mine = [str(r['orderId']) in left for r in fills]
    i, j = mine.index(True), len(fills) - mine[::-1].index(True)
    lo, hi = int(fills[i-1]['time']) if i else start - 1, int(fills[j]['time']) if j < len(fills) else end + 1
    fills = fills[i:j]
    for row in fills:
        number = str(row['orderId'])
        side, qty = left[number]
        verify(row['side'] == side and row['symbol'] == symbol and 0 < Decimal(row['qty']) <= qty)
        left[number] = side, qty - Decimal(row['qty'])
    verify(not any(q for _, q in left.values()))
    income = ask(api.fapiPrivateGetIncome)
    for t in (int(r['time']) // 1000 * 1000 for r in income if r['incomeType'] == 'FUNDING_FEE' and Decimal(r['income'])):
        verify(not (i and t <= lo and fills[0]['time'] <= t + 15000 or j < len(mine) and lo < t <= fills[-1]['time'] and (i or hi <= t + 15000)))
    income = [r for r in income if lo < int(r['time']) < hi]
    verify(len({(r['incomeType'], r['tranId']) for r in income}) == len(income))
    verify(all(r['symbol'] == symbol and r['incomeType'] in ('REALIZED_PNL', 'COMMISSION', 'FUNDING_FEE') for r in income))
    times = api.fapiPublicGetFundingRate(dict(symbol=symbol, startTime=start-86400000, limit=1000))
    rates = sorted((int(r['fundingTime']), Decimal(r['fundingRate'])) for r in times if r['symbol'] == symbol)
    verify(rates)
    funding = dict(funding_times=[t for t, _ in rates], funding_zero=[t for t, rate in rates if rate == 0])
    if rates[-1][0] // 1000 <= fills[-1]['time'] // 1000:
        live = api.fapiPublicGetPremiumIndex(dict(symbol=symbol))
        verify(live['symbol'] == symbol and int(live['nextFundingTime']) > int(live['time']) > fills[-1]['time'])
        funding['next_funding'] = int(live['nextFundingTime'])
    bases, linked = {}, {}
    if trade.get('enter_tag') == TRIAL:
        if quotes: linked['limit_prices'] = quotes
        linked['entry_fills'] = entry_fills(fills, 'SELL' if trade['is_short'] else 'BUY')
    else:
        for hour in {int(r['time']) // 3600000 * 3600000 for r in (fills[0], fills[-1])}:
            bar, = api.fapiPublicGetKlines(dict(symbol=symbol, interval='1h', startTime=hour, endTime=hour+3599999, limit=1))
            verify(int(bar[0]) == hour and int(bar[6]) == hour+3599999)
            bases[str(hour)] = bar[1]
    return dict(orders_matched=len(left), order_digest=order_digest(trade), **linked, **funding, bases=bases,
                fills=[{k:r[k] for k in ('side','price','qty','quoteQty','commission','commissionAsset','realizedPnl','time')} for r in fills],
                bills=[{k:r[k] for k in ('incomeType','income','asset','time')} for r in income])


def matched(t, proof):
    """丞相写实付凭证与本机整圈入账用同一次序、数量、均价和逐项交收核对。"""
    D = Decimal
    require(proof['export_matches'] is True and proof['orders_matched'] >= 2 and
            all(proof['trade'][k] == t[k] for k in FIELDS), '导出和流水不属于同一笔')
    fills = proof['fills']
    a, b = fills[0]['time'], fills[-1]['time']
    require(t['is_open'] is False and type(t['is_short']) is bool and
            opened(t, proof) and abs(b - t['close_timestamp']) <= 60000 and a <= b, '成交时段不符')
    sides = ('SELL', 'BUY') if t['is_short'] else ('BUY', 'SELL')
    # 只有旧的精简记录只含核账字段。原生导出必须带委托，不靠某一两个可缺的字段辨认。
    if t.keys() - set(FIELDS) or proof['orders_matched'] > 2:
        require('orders' in t, '缺成交委托清单')
    if 'orders' in t:
        # 一进一出可由每边的成交总量复核。多张同方向委托只看合计会漏掉彼此抵消的变化。
        if 'order_digest' in proof:
            require(order_digest(t) == proof['order_digest'], '成交委托有变')
        elif 'orders' in proof['trade']:
            require(order_digest(t) == order_digest(proof['trade']), '成交委托有变')
        else:
            require(proof['orders_matched'] == 2, '缺逐单凭据')
        orders = [o for o in t['orders'] if o['filled']]
        require(len(orders) == len({o['order_id'] for o in orders}) == proof['orders_matched'], '成交委托有变')
        quantities = Counter()
        for o in orders:
            side, qty = o['ft_order_side'], D(str(o['filled']))
            require(qty > 0, '成交量不符')
            quantities[sides[1] if side == 'stoploss' else side.upper()] += qty
        for part in fills:
            quantities[part['side']] -= D(part['qty'])
        require(not any(quantities.values()), '成交方向或总量不符')
    entries = [r for r in fills if r['side'] == sides[0]]
    exits = [r for r in fills if r['side'] == sides[1]]
    # 按时间逐笔配：进了才能出，减过可以再加，最后一笔正好平光。均价照原生的算法，加仓摊进去，减仓不动它。
    held = spent = D(0)
    for i, r in enumerate(fills):
        qty = D(r['qty'])
        spent += D(r['quoteQty']) if r['side'] == sides[0] else -qty * spent / held if held else 0
        held += qty if r['side'] == sides[0] else -qty
        require(r['side'] in sides and (held > 0) == (i < len(fills) - 1) and held >= 0, '成交方向或次序不符')
        if r['side'] == sides[0]: average = spent / held
    require(entries and exits and sorted(fills, key=lambda r: r['time']) == fills, '成交方向或次序不符')
    # 原生平光以后，数量留的是最后一张平仓单的，均价按价位取整。滑点只量头一单和最后一单，中间几步看链路表。
    last, left = [], D(str(t['amount']))
    for r in reversed(exits):
        if left > 0:
            last.insert(0, r)
            left -= D(r['qty'])
    prices = [D(r['price']) for r in entries]
    near = D('1e-8') if len(set(prices)) == 1 else D(1).scaleb(min(x.as_tuple().exponent for x in prices))
    require(not left and abs(average - D(str(t['open_rate']))) <= near, '数量或均价不符')
    net, gross, fees, funding, events = paid(proof, sides[1])
    stop = t['exit_reason'] == 'stoploss_on_exchange'
    costs, cash = [], sum(D(r['quoteQty']) * (1 if r['side'] == 'SELL' else -1) for r in fills)
    lead = t['enter_tag'] == TRIAL
    first = entries if lead else [r for r in entries if r['time'] - a <= 60000]
    for side, parts, key, ts in zip(sides, (first, last), ('open_rate', 'close_rate'), (a, b)):
        sign = 1 if side == 'BUY' else -1
        amount = sum(D(r['qty']) for r in parts)
        total = sum(D(r['quoteQty']) for r in parts)
        fee = sum(D(r['commission']) for r in parts)
        require(key == 'open_rate' or abs(total / amount - D(str(t[key]))) <= D('1e-8'), '数量或均价不符')
        if key == 'close_rate' and t['exit_reason'] in ('force_exit', 'uncovered', 'sold_on_exchange'):
            continue
        # 限价从委托价量滑点，止损按本笔触发价。没有委托基准的紧急平仓只计实付。
        if key == 'close_rate' and (stop or lead and t['exit_reason'] in ('stop_loss', 'trailing_stop_loss')):
            base = D(str(t['stop_loss_abs']))
        elif lead:
            if key == 'close_rate' and t['exit_reason'] != 'target': continue
            limits = [o for o in orders if o['ft_order_side'] == side.lower() and o['order_type'] == 'limit']
            if len(limits) != 1: continue
            price = proof.get('limit_prices', {}).get(side.lower(), limits[0].get('price'))
            require(price is not None, '缺原限价委托')
            base = D(str(price))
        else:
            base = D(proof['bases'][str(ts // 3600000 * 3600000)])
        require(base > 0, '缺成交基准价')
        costs.append(float(round((sign * (total / amount / base - 1) + fee / total) * 10000, 4)))
    # 几个价进的，均价除不尽，交易所每笔盈亏截到第八位，合计会差一点尾数。一个价进的仍要分毫不差。
    require(abs(gross - cash) <= (0 if len(set(prices)) == 1 else D('1e-5')), '成交与毛额不平')
    delta = D(str(t['close_profit_abs'])) - net
    # 62 秒只影响核差。即使原生漏记了交收，实际净额仍全计。
    window = sum((v for ms, v in events if b - ms <= 62000), D(0))
    if stop and window and t['funding_fees'] is not None:
        native = D(str(t['funding_fees']))
        def matches(values):
            return abs(native - sum(values, D(0))) <= D('1e-12') or native == D(str(sum(map(float, values))))
        # 只有确认原生漏了末期才剔除，原生浮点尾差不影响实付。
        prior = [v for ms, v in events if b - ms > 62000]
        included = matches([v for _, v in events]) or (len(events) == 2 and native == window)
        missing = matches(prior) or (len(events) == 2 and native == 0)
        if missing and not included: delta += window
    return net, gross, fees, funding, costs, delta if stop else None


def write_trial(root, trade, proof):
    from ops.risk.nav import encode, replace_file
    number = trade['trade_id']
    verify(type(number) is int and number > 0)
    net = matched(trade, proof)[0]
    entry = 'SELL' if trade['is_short'] else 'BUY'
    quote = sum(Decimal(r['quoteQty']) for r in proof['fills'] if r['side'] == entry)
    verify(net.is_finite() and quote.is_finite() and quote > 0)
    receipt = dict(version=1, trade_id=number, pair=trade['pair'], is_short=trade['is_short'],
                   enter_tag=trade['enter_tag'], orders=proof['order_digest'],
                   net=format(net.normalize(), 'f'), quote=format(quote.normalize(), 'f'))
    path = root / f'trial-{number}.json'
    # 日账和逐笔核对可能同时写同一笔。只在读旧件和落盘之间互斥，不锁交易库或守护。
    directory = os.open(root, os.O_RDONLY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX)
        now = time_ns() // 1_000_000
        verify(now >= max(trade['close_timestamp'], proof['fills'][-1]['time']))
        try:
            old = json.loads(path.read_bytes())
            checked = old.get('checked_ms') if isinstance(old, dict) else None
            if (type(checked) is int and trade['close_timestamp'] <= checked <= now
                    and encode(old) == encode(dict(receipt, checked_ms=checked))):
                return
        except (FileNotFoundError, ValueError):
            pass
        replace_file(path, encode(dict(receipt, checked_ms=now)))
    finally:
        os.close(directory)


def read(number):
    import ccxt
    from freqtrade_client.ft_rest_client import FtRestClient
    cfg = json.loads(Path('/run/secrets/ft.json').read_bytes())
    x, a = cfg['exchange'], cfg['api_server']
    client = FtRestClient(os.environ['FT_URL'], a['username'], a['password'])
    native = client.trade(number)
    root = Path(os.getenv('RISK_DIR', '/freqtrade/user_data/risk'))
    trade, = [t for t in json.loads((root/'trades.json').read_bytes()) if t['trade_id'] == number]
    verify(all(trade[k] == native[k] for k in FIELDS) and order_digest(trade) == order_digest(native))
    proof = dict(export_matches=True, trade={k:trade[k] for k in FIELDS},
                 **statement(native, ccxt.binanceusdm(dict(apiKey=x['key'], secret=x['secret']))))
    # 哪个标签都先核齐再交出去。不齐的一旦被 book 存成凭据，以后就不会再查。
    if trade['enter_tag'] == TRIAL:
        write_trial(root, trade, proof)
        proof['trial_version'] = 1
    else:
        paid(proof, 'BUY' if trade['is_short'] else 'SELL')
    return proof


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    try:
        print(json.dumps(read(int(sys.argv[1])), allow_nan=False))
    except Exception:
        sys.exit('未取得完整流水')
