"""原生缺口：交易库的净额可能缺最后一期资金费，且不记录实际滑点。按成交和交收核账，凭据不全时不把估算值写成实付。"""
from collections import Counter
from fractions import Fraction
from decimal import Decimal as D
from datetime import datetime, timezone, timedelta
import json
import re
from ops.research.流水 import TRIAL, matched, require


def jst(ms):
    return datetime.fromtimestamp(ms // 1000, timezone(timedelta(hours=9))).strftime('%F %T') + f'.{ms % 1000:03d}'


def settle(t, proof):
    net, gross, fees, funding, costs, delta = matched(t, proof)
    a, b = proof['fills'][0]['time'], proof['fills'][-1]['time']
    return {'标签': t['enter_tag'] or t['strategy'], '合约': t['pair'], '入场JST': jst(a), '退出JST': jst(b),
            '净额': float(net), '毛额USDT': str(gross), '手续费USDT': str(fees), '资金费': str(funding),
            'cost_bp': costs}, delta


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
    if not same or old['合约'] != t['pair']: return False
    a, b = (round(datetime.fromisoformat(old[c] + '+09:00').timestamp()*1000) for c in ('入场JST', '退出JST'))
    if abs(b - t['close_timestamp']) > 60000: return False
    if t.get('enter_tag') != TRIAL: return abs(a - t['open_timestamp']) <= 60000
    # 这里只核对已登记但本轮缺回执的编号，限价委托可能等待超过一分钟才成交。
    return '净额' in old and t['open_timestamp'] - 60000 <= a <= b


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
            if 'order_digest' in proof: require('orders' in t, '缺成交委托清单')
            row, diff = settle(t, proof)
        except Exception as e:
            skipped.append(t)
            rules.pop(tag, None)  # 同一标签累计到第一笔未核清的平仓为止
            alerts.append(f"第 {t['trade_id']} 笔 {t['pair']} 没核平，这笔不入账，别的照常：{e if type(e) is ValueError else type(e).__name__}。"
                          f"查清后重跑 book，凭据存错了先移走 核对/receipt-{t['trade_id']}.json")
            continue
        if through and row['退出JST'][:10] > through: continue
        actual = sum(Fraction(r['income']) for r in proof['bills'])
        # 仅配置天数为零时已经停开，没有实付撤下线，平仓仍正常入账。
        if tag in rules and rules[tag] != {'天': 0}:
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
