"""原生缺口：交易库的净额可能缺最后一期资金费，且不记录实际滑点。按成交和交收核账，凭据不全时不把估算值写成实付。"""
from collections import Counter
from fractions import Fraction
from decimal import Decimal as D
from datetime import datetime, timezone, timedelta
from hashlib import sha256
import json
import re
from ops.research.流水 import evidence, paid, require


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
    if stop and window:
        # Freqtrade 对逐期浮点数求和。只认实付精确和或相同明细的原生求和结果，不放宽核差阈值。
        native = D(str(t['funding_fees']))
        def matches(values):
            # 加减过的，原生按每张单先小计再相加，浮点尾数和一口气加完差在 1e-12 以内。
            return abs(native - sum(values, D(0))) <= D('1e-12') or native == D(str(sum(map(float, values))))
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


def closing(t):
    # 平仓先后，同一毫秒平的按编号。几个币交错拿，先开的可能后平，撤下照编号累加会和策略对不上。
    return t['close_timestamp'], t['trade_id']


def discrepancy(checked, rules):
    # 与生产策略相同，除以全部入场成交额，一笔里加减几次算一笔，组合按主标签计，按平仓先后看第一次触线，之后回升不恢复。按实付计算时用成交额原值，
    # 包括止损前 62 秒内全部交收。只提示笔数和基点分歧，期限另看正式起算时间。
    paid, native, counts = Counter(), Counter(), Counter()
    paid_stop, native_stop = set(), set()
    for t, proof in sorted(checked, key=lambda item: closing(item[0])):
        tag = (t['enter_tag'] or '').split('.')[0]
        if tag not in rules:
            continue
        rule = rules[tag]
        side = 'SELL' if t['is_short'] else 'BUY'
        quote = sum(Fraction(r['quoteQty']) for r in proof['fills'] if r['side'] == side)
        paid[tag] += 10000 * sum(Fraction(r['income']) for r in proof['bills']) / quote
        native[tag] += 10000 * Fraction(str(t['close_profit_abs'])) / quote
        counts[tag] += 1
        for totals, stops in ((paid, paid_stop), (native, native_stop)):
            if totals[tag] <= rule['基点'] or counts[tag] >= rule.get('笔', counts[tag]+1):
                stops.add(tag)
    return [name + (' 实付应撤下' if name in paid_stop else ' 原生提前撤下')
            for name in sorted(paid_stop ^ native_stop)]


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


def post(text, trades, receipt, config=None):
    book, end = json.JSONDecoder().raw_decode(text, re.search('^  "真钱": *', text, re.M).end())
    require(len({t['trade_id'] for t in trades}) == len(trades) and all(
        type(t['trade_id']) is int and t['trade_id'] > 0 and type(t['is_open']) is bool for t in trades), '编号或平仓状态不明')
    seen, settled, extra, alerts = set(), set(), {}, []
    closed = sorted((r for r in trades if not r['is_open']), key=closing)
    checked, skipped = [], []
    config = json.loads(config or '{}')
    for t in closed:
        # 一笔查不全或对不平，只停这一笔。台账旧账被改动、编号重复的，下面照旧整个不写。
        try:
            proof = receipt(t['trade_id'])
            row, diff = settle(t, proof)
        except Exception as e:
            skipped.append(t)
            alerts.append(f"第 {t['trade_id']} 笔 {t['pair']} 没核平，这笔不入账，别的照常：{e if type(e) is ValueError else type(e).__name__}。"
                          f"查清后重跑 book，凭据存错了先移走 核对/receipt-{t['trade_id']}.json")
            continue
        checked.append((t, proof))
        key = book_key(row, t)
        stamp = (row['合约'], row['入场JST'], row['退出JST'])
        require(stamp not in seen, '同一笔成交对应多个编号')
        seen.add(stamp)
        if row['标签'].split('.')[0] == '量成本':
            # #284：任何一笔都比，怎么平的都算，末期交收也不排除。策略按丞相上同一份实付自己停，这里只提醒。
            net = D(row['毛额USDT']) - D(row['手续费USDT']) + D(row['资金费'])
            gap = D(str(t['close_profit_abs'])) - net
            # 已核清的不再提醒。指纹和策略认的是同一份，核清以后原生又变了，照样提醒。
            mark = sha256(evidence(net, t['close_profit_abs'])).hexdigest()
            if abs(gap) > D('0.0001') and config.get('核清', {}).get(f"cost-{t['trade_id']}") != mark:
                alerts.append(f"量成本 第 {t['trade_id']} 笔核差 {gap:f} USDT，已停开新仓，大将军修好核清后在生产配置「核清」登记才续")
        elif diff is not None and abs(diff) > D('0.0001'):
            alerts.append(f"{row['标签']} 止损核差 {diff:.8f} USDT")
        # 旧账没有交易编号。按交易所实成交时刻精确比，不能把有重叠的两笔算成同一笔。
        matches = [k for k, old in book.items() if all(row[c] == old[c] for c in ('合约', '入场JST', '退出JST'))]
        if matches:
            oldkey, = matches
            old = book[oldkey]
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
            require(key not in book and key not in extra, '编号冲突')
            extra[key] = row
    # 台账里的旧账，要么这次核过，要么就是这次没核平的那几笔，多一条少一条都不写。
    require(covered({k: old for k, old in book.items() if k not in settled}, skipped), '已平与登记对不上')
    lines = ''.join(f",\n    {json.dumps(k, ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False, allow_nan=False)}" for k, v in extra.items())
    new = text[:end-1].rstrip() + lines[not book:] + "\n  " + text[end-1:] if extra else text
    require(json.loads(new) == {**json.loads(text), '真钱': {**book, **extra}}, '会改到台账别处')
    if config:
        # 同一标签有没核平的，累计只能算到它平仓以前。
        def known(t):
            return not any(closing(s) < closing(t) and (s['enter_tag'] or '').split('.')[0] == (t['enter_tag'] or '').split('.')[0] for s in skipped)
        alerts.extend(discrepancy([(t, proof) for t, proof in checked if known(t)], config['撤下']))
    note = f'已平 {len(closed)} 笔，台账 {len(book)+len(extra)} 条，新增 {len(extra)} 条'
    return new, note + (f'，没核平 {len(skipped)} 笔' if skipped else ''), alerts
