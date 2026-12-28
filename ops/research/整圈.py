"""原生缺口：交易库的净额可能缺最后一期资金费，且不记录实际滑点。按成交和交收核账，凭据不全时不把估算值写成实付。"""
from collections import Counter
from fractions import Fraction
from decimal import Decimal as D
from datetime import datetime, timezone, timedelta
import json
import re
from ops.research.流水 import order_digest, paid, require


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
    # 只有旧的精简记录只含核账字段。原生导出必须带委托，不靠某一两个可缺的字段辨认。
    if t.keys() - set(fields) or proof['orders_matched'] > 2:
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
    for side, parts, key, ts in zip(sides, ([r for r in entries if r['time'] - a <= 60000], last), ('open_rate', 'close_rate'), (a, b)):
        sign = 1 if side == 'BUY' else -1
        amount = sum(D(r['qty']) for r in parts)
        total = sum(D(r['quoteQty']) for r in parts)
        fee = sum(D(r['commission']) for r in parts)
        require(key == 'open_rate' or abs(total / amount - D(str(t[key]))) <= D('1e-8'), '数量或均价不符')
        if key == 'close_rate' and t['exit_reason'] in ('force_exit', 'uncovered', 'sold_on_exchange'):
            continue
        base = D(str(t['stop_loss_abs'])) if key == 'close_rate' and stop else D(proof['bases'][str(ts // 3600000 * 3600000)])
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
    return {'标签': t['enter_tag'] or t['strategy'], '合约': t['pair'], '入场JST': jst(a), '退出JST': jst(b),
            '净额': float(net), '毛额USDT': str(gross), '手续费USDT': str(fees), '资金费': str(funding),
            'cost_bp': costs}, delta if stop else None


def book_key(row, t):
    return f"{row['入场JST'][:10].replace('-', '')}-{row['标签']}-{t['trade_id']}"


def legacy_strategy(old):
    return old['规则基线'].split()[-1].split('-')[0]


def same_trade(key, old, t):
    # 缺流水时，不能让别的编号顶替已记交易。旧格式没有编号，只能核对策略、合约和开平时刻。
    if '净额' in old:
        same = key == book_key(old, t) and old['标签'] == (t['enter_tag'] or t['strategy'])
    else:
        same = legacy_strategy(old) == t['strategy']
    return same and old['合约'] == t['pair'] and all(
        abs(datetime.fromisoformat(old[c] + '+09:00').timestamp() * 1000 - t[k]) <= 60000
        for c, k in (('入场JST', 'open_timestamp'), ('退出JST', 'close_timestamp')))


def covered(remaining, skipped):
    # 只看总数和并集会让两笔共用一行。遇到已占的行，先试着给占用它的那笔换一行。
    claimed = {}
    def match(choices, tried):
        for key in choices:
            if key in tried:
                continue
            tried.add(key)
            if key not in claimed or match(claimed[key], tried):
                claimed[key] = choices
                return True
        return False

    for t in skipped:
        choices = [k for k, old in remaining.items() if same_trade(k, old, t)]
        if choices and not match(choices, set()):
            return False
    return len(claimed) == len(remaining)


def post(text, trades, receipt, config=None, *, require_all=False, through=None):
    start = re.search('^  "真钱": *', text, re.M).end()
    book, end = json.JSONDecoder().raw_decode(text, start)
    # 净额要和每笔交收的原数相等，不能让浮点取整抹掉季末下限正负的差别。
    exact, _ = json.JSONDecoder(parse_float=D).raw_decode(text, start)
    require(len({t['trade_id'] for t in trades}) == len(trades) and all(
        type(t['trade_id']) is int and t['trade_id'] > 0 and type(t['is_open']) is bool for t in trades), '编号或平仓状态不明')
    seen, settled, extra, alerts = set(), set(), {}, []
    closed = sorted((r for r in trades if not r['is_open']), key=lambda t: (t['close_timestamp'], t['trade_id']))
    rules, skipped, counts = json.loads(config)['撤下'] if config else {}, [], Counter()
    paid_sum, native_sum, paid_stop, native_stop = Counter(), Counter(), set(), set()
    for t in closed:
        tag = (t.get('enter_tag') or '').split('.')[0]
        # 一笔查不全或对不平，只停这一笔。台账旧账被改动、编号重复的，下面照旧整个不写。
        try:
            proof = receipt(t['trade_id'])
            if require_all and 'order_digest' in proof: require('orders' in t, '缺成交委托清单')
            row, diff = settle(t, proof)
        except Exception as e:
            skipped.append(t)
            rules.pop(tag, None)  # 同一标签累计到第一笔未核清的平仓为止
            alerts.append(f"第 {t['trade_id']} 笔 {t['pair']} 没核平，这笔不入账，别的照常：{e if type(e) is ValueError else type(e).__name__}。"
                          f"查清后重跑 book，凭据存错了先移走 核对/receipt-{t['trade_id']}.json")
            continue
        if through and row['退出JST'][:10] > through: continue
        actual = sum(Fraction(r['income']) for r in proof['bills'])
        if tag in rules:  # 同一遍核账，撤下按完整实付，不能排除末期资金费。
            side = 'SELL' if t['is_short'] else 'BUY'
            scale = 10000 / sum(Fraction(r['quoteQty']) for r in proof['fills'] if r['side'] == side)
            paid_sum[tag] += scale * actual
            native_sum[tag] += scale * Fraction(str(t['close_profit_abs']))
            counts[tag] += 1
            for totals, stops in ((paid_sum, paid_stop), (native_sum, native_stop)):
                if totals[tag] <= rules[tag]['基点'] or counts[tag] >= rules[tag].get('笔', counts[tag]+1): stops.add(tag)
        key = book_key(row, t)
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
            require(Fraction(exact[oldkey]['净额' if '净额' in old else '实付净额USDT']) == actual, '已记交易净额与实付不符')
            if '净额' in old:
                require(key == oldkey and row == old, '已记交易内容有变')
            else:
                # 总费不变也可能把进出场费记反。按方向累加全部成交，同价分笔也逐笔算。
                entry = 'SELL' if t['is_short'] else 'BUY'
                entry_fee = sum(D(r['commission']) for r in proof['fills'] if r['side'] == entry)
                require(D(old['实付净额USDT']) == D(str(row['净额'])) and legacy_strategy(old) == t['strategy']
                        and D(old['入场费']) == entry_fee and D(old['出场费']) == D(row['手续费USDT']) - entry_fee
                        and all(D(old[k]) == D(row[k]) for k in ('资金费', '毛额USDT')),
                        '历史实付记录不符')
            require(oldkey not in settled, '两笔命中同一旧账')
            settled.add(oldkey)
        else:
            require(not through, '季末有未入账的成交')
            require(Fraction(str(row['净额'])) == actual, '实付净额不能无损记录')
            require(key not in book and key not in extra, '编号冲突')
            extra[key] = row
    # 台账里的旧账，要么这次核过，要么就是这次没核平的那几笔，多一条少一条都不写。
    require(not require_all or not skipped, "季末有未核平的成交")
    require(covered({k: old for k, old in book.items() if k not in settled and (not through or old['退出JST'][:10] <= through)}, skipped), '已平与登记对不上')
    lines = ''.join(f",\n    {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False, allow_nan=False)}" for k, v in extra.items())
    new = text[:end-1].rstrip() + lines[not book:] + "\n  " + text[end-1:] if extra else text
    require(json.loads(new) == {**json.loads(text), '真钱': {**book, **extra}}, '会改到台账别处')
    alerts.extend(tag + (' 实付应撤下' if tag in paid_stop else ' 原生提前撤下') for tag in sorted(paid_stop ^ native_stop))
    note = f'已平 {len(closed)} 笔，台账 {len(book)+len(extra)} 条，新增 {len(extra)} 条'
    return new, note + (f'，没核平 {len(skipped)} 笔' if skipped else ''), alerts
