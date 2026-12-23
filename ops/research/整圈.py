"""原生缺口：交易库的净额可能缺最后一期资金费，且不记录实际滑点。按成交和交收核账，凭据不全时不把估算值写成实付。"""
from collections import Counter
from fractions import Fraction
from decimal import Decimal as D
from datetime import datetime, timezone, timedelta
import json
import re


def require(ok, message):
    if not ok:
        raise ValueError(message)


def jst(ms):
    return datetime.fromtimestamp(ms // 1000, timezone(timedelta(hours=9))).strftime('%F %T') + f'.{ms % 1000:03d}'


def settle(t, proof):
    fields = ('trade_id', 'strategy', 'enter_tag', 'pair', 'amount', 'is_open', 'is_short', 'open_timestamp',
              'close_timestamp', 'open_rate', 'close_rate', 'stop_loss_abs', 'exit_reason', 'funding_fees', 'close_profit_abs')
    require(proof['export_matches'] is True and proof['orders_matched'] >= 2 and
            all(proof['trade'][k] == t[k] for k in fields), '导出和流水不属于同一笔')
    fills = proof['fills']
    a, b = fills[0]['time'], fills[-1]['time']
    require(t['is_open'] is False and type(t['is_short']) is bool and
            abs(a - t['open_timestamp']) <= 60000 and abs(b - t['close_timestamp']) <= 60000 and a <= b, '成交时段不符')
    sides = ('SELL', 'BUY') if t['is_short'] else ('BUY', 'SELL')
    entries = [r for r in fills if r['side'] == sides[0]]
    exits = [r for r in fills if r['side'] == sides[1]]
    require(entries and exits and entries + exits == sorted(fills, key=lambda r: r['time']) == fills, '成交方向或次序不符')
    charges = Counter()
    for r in fills:
        price, qty, quote, fee, gross = (D(r[k]) for k in ('price', 'qty', 'quoteQty', 'commission', 'realizedPnl'))
        require(r['commissionAsset'] == 'USDT' and price > 0 and qty > 0 and price * qty == quote
                and fee >= 0 and (r['side'] == sides[1] or not gross), '成交额、手续费或盈亏不符')
        for kind, value in (('COMMISSION', -fee), ('REALIZED_PNL', gross)):
            if value:
                charges[kind, r['time'], value] += 1
    rows = [(r['incomeType'], int(r['time']), D(r['income'])) for r in proof['bills']]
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
    funding = sum((v for _, v in events), D(0))
    gross = sum(D(r['realizedPnl']) for r in fills)
    fees = sum(D(r['commission']) for r in fills)
    net = gross - fees + funding
    require(net == sum(v for _, _, v in rows), '收支不平')
    stop = t['exit_reason'] == 'stoploss_on_exchange'
    costs, cash = [], D(0)
    for side, parts, key, ts in zip(sides, (entries, exits), ('open_rate', 'close_rate'), (a, b)):
        sign = 1 if side == 'BUY' else -1
        amount = sum(D(r['qty']) for r in parts)
        total = sum(D(r['quoteQty']) for r in parts)
        fee = sum(D(r['commission']) for r in parts)
        require(amount == D(str(t['amount'])) and abs(total / amount - D(str(t[key]))) <= D('1e-8'), '数量或均价不符')
        cash -= sign * total
        if key == 'close_rate' and t['exit_reason'] in ('force_exit', 'uncovered', 'sold_on_exchange'):
            continue
        base = D(str(t['stop_loss_abs'])) if key == 'close_rate' and stop else D(proof['bases'][str(ts // 3600000 * 3600000)])
        require(base > 0, '缺成交基准价')
        costs.append(float(round((sign * (total / amount / base - 1) + fee / total) * 10000, 4)))
    require(gross == cash, '成交与毛额不平')
    delta = D(str(t['close_profit_abs'])) - net
    # 62 秒只影响核差。即使原生漏记了交收，实际净额仍全计。
    window = sum((v for ms, v in events if b - ms <= 62000), D(0))
    if stop and window:
        # Freqtrade 对逐期浮点数求和。只认实付精确和或相同明细的原生求和结果，不放宽核差阈值。
        native = D(str(t['funding_fees']))
        def matches(values):
            return native in (sum(values, D(0)), D(str(sum(map(float, values)))))
        # 跨两期时原生也可能只收到末期，或两期都没收到。两种解释都成立时不猜，
        # 否则会漏报前一期的差额。实付净额始终用上面的全量流水。
        prior = [v for ms, v in events if b - ms > 62000]
        included = matches([v for _, v in events]) or (len(events) == 2 and native == window)
        missing = matches(prior) or (len(events) == 2 and native == 0)
        require(included != missing, '原生交收期次不明')
        if missing:
            delta += window
    return {'标签': t['enter_tag'] or t['strategy'], '合约': t['pair'], '入场JST': jst(a), '退出JST': jst(b),
            '净额': float(net), '毛额USDT': str(gross), '手续费USDT': str(fees), '资金费': str(funding),
            'cost_bp': costs}, delta if stop else None


def discrepancy(checked, rules):
    # 与生产策略相同，组合按主标签计，按编号看第一次触线。按实付计算时用成交额原值，
    # 包括止损前 62 秒内全部交收。只提示笔数和基点分歧，期限另看正式起算时间。
    paid, native, counts = Counter(), Counter(), Counter()
    paid_stop, native_stop = set(), set()
    for t, proof in sorted(checked, key=lambda item: item[0]['trade_id']):
        tag = (t['enter_tag'] or '').split('.')[0]
        if tag not in rules:
            continue
        rule = rules[tag]
        side = 'SELL' if t['is_short'] else 'BUY'
        quote = sum(Fraction(r['quoteQty']) for r in proof['fills'] if r['side'] == side)
        paid[tag] += 10000 * sum(Fraction(r['income']) for r in proof['bills']) / quote
        native[tag] += 10000 * D(str(t['close_profit_abs'])) / (D(str(t['open_rate'])) * D(str(t['amount'])))
        counts[tag] += 1
        for totals, stops in ((paid, paid_stop), (native, native_stop)):
            if totals[tag] <= rule['基点'] or counts[tag] >= rule.get('笔', counts[tag]+1):
                stops.add(tag)
    return [name + (' 实付应撤下' if name in paid_stop else ' 原生提前撤下')
            for name in sorted(paid_stop ^ native_stop)]


def post(text, trades, receipt, config=None):
    book, end = json.JSONDecoder().raw_decode(text, re.search('^  "真钱": *', text, re.M).end())
    require(len({t['trade_id'] for t in trades}) == len(trades) and all(
        type(t['trade_id']) is int and t['trade_id'] > 0 and type(t['is_open']) is bool for t in trades), '编号或平仓状态不明')
    seen, settled, extra, alerts = set(), set(), {}, []
    closed = sorted((r for r in trades if not r['is_open']), key=lambda r: r['close_timestamp'])
    checked = []
    for t in closed:
        proof = receipt(t['trade_id'])
        row, diff = settle(t, proof)
        checked.append((t, proof))
        key = f"{row['入场JST'][:10].replace('-', '')}-{row['标签']}-{t['trade_id']}"
        stamp = (row['合约'], row['入场JST'], row['退出JST'])
        require(stamp not in seen, '同一笔成交对应多个编号')
        seen.add(stamp)
        if diff is not None and abs(diff) > D('0.0001'):
            alerts.append(f"{row['标签']} 止损核差 {diff:.8f} USDT")
        # 旧账没有交易编号。按交易所实成交时刻精确比，不能把有重叠的两笔算成同一笔。
        matches = [k for k, old in book.items() if all(row[c] == old[c] for c in ('合约', '入场JST', '退出JST'))]
        if matches:
            oldkey, = matches
            old = book[oldkey]
            if '净额' in old:
                require(key == oldkey and row == old, '已记交易内容有变')
            else:
                require(D(old['实付净额USDT']) == D(str(row['净额'])) and old['规则基线'].split()[-1].split('-')[0] == t['strategy']
                        and D(old['入场费']) + D(old['出场费']) == D(row['手续费USDT'])
                        and all(D(old[k]) == D(row[k]) for k in ('资金费', '毛额USDT')),
                        '历史实付记录不符')
            require(oldkey not in settled, '两笔命中同一旧账')
            settled.add(oldkey)
        else:
            require(key not in book and key not in extra, '编号冲突')
            extra[key] = row
    require(settled == set(book) and len(book) + len(extra) == len(closed), '已平与登记对不上')
    lines = ''.join(f",\n    {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False, allow_nan=False)}" for k, v in extra.items())
    new = text[:end-1].rstrip() + lines[not book:] + "\n  " + text[end-1:] if extra else text
    require(json.loads(new) == {**json.loads(text), '真钱': {**book, **extra}}, '会改到台账别处')
    if config is not None:
        alerts.extend(discrepancy(checked, json.loads(config)['撤下']))
    return new, f'已平 {len(closed)} 笔，台账 {len(book)+len(extra)} 条，新增 {len(extra)} 条', alerts
