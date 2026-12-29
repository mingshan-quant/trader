"""独立于备份核实区间平仓。异机凭据丢失时，大将军用 python3 -B -m ops.settle 交易编号 重取。
python3 -B -m ops.settle --review YYYY-MM-DD 只读本机同日回放和实付，日期用回放文件名里的那天。
"""
import json
import math
import re
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

from ops import board
from ops.research.整圈 import jst, settle
from ops.research.流水 import TRIAL_SHORT, TRIAL_TAGS, trial_side
from ops.risk.nav import replace_file


def verify(trade, proof):
    # 旧的日常入账凭据不证明已给丞相留过实付撤下依据。
    version = proof.get('trial_version')
    if type(version) is not int or version != 1 or not proof.get('order_digest') or not trade.get('orders'):
        raise ValueError
    if trade['enter_tag'] == 'DeepBid' and not proof.get('bid_fills'): raise ValueError
    if not trial_side(trade['enter_tag'], trade['is_short']): raise ValueError
    return settle(trade, proof)[0]


def check(state, folder, trade, refresh):
    number = trade['trade_id']
    path = folder/'核对'/f'receipt-{number}.json'
    if not refresh:
        try:
            verify(trade, json.loads(path.read_bytes()))
            return
        except board.READ_ERRORS:
            pass
    proof = board.fetch_receipt(state, number)
    verify(trade, proof)
    path.parent.mkdir(mode=0o700, exist_ok=True)
    replace_file(path, json.dumps(proof, allow_nan=False))


# 复盘只读本机备份。同一次交易可能跨多日报告，按回放文件的 UTC 日期单独查看。
def stamp(text, *, database=False):
    if text is None: return None
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        if not database: raise ValueError
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp()*1000)


def snapshot(folder):
    from ops.backup import copies
    try:
        uri = copies(folder/'交易库')[-1].resolve().as_uri() + '?mode=ro&immutable=1'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            starts = {}
            for tag in TRIAL_TAGS:
                rows = db.execute("SELECT int_value FROM KeyValueStore WHERE key=? AND value_type='int'", ('trial.'+tag,)).fetchall()
                if len(rows) == 1 and type(rows[0][0]) is int and rows[0][0] > 0:
                    starts[tag] = rows[0][0]*1000
            trades = db.execute("SELECT id,pair,enter_tag,is_short,open_date,close_date,is_open FROM trades "
                                "WHERE enter_tag IN ('ETHBreak',?,?,?)", TRIAL_TAGS)
            return starts, Counter((i,pair,tag,short,stamp(a,database=True),stamp(b,database=True),opened)
                                   for i,pair,tag,short,a,b,opened in trades)
    except (*board.READ_ERRORS, sqlite3.Error):
        return {}, Counter()


REASONS = {'range_target':'收线止盈', 'range_timeout':'满72小时', 'stoploss_on_exchange':'交易所止损',
           'stop_loss':'止损', 'force_exit':'强制退出', 'uncovered':'保护不足退出', 'delisted':'下架退出'}
SIGNALS = {'long':'多，小时触撑收回转强', 'short':'空，小时触阻收回转弱'}


def difference(row):
    if row.get('over') is True: return '超过应开数量'
    diff = row.get('diff')
    if diff == '': return ''
    if diff == '未知：实付未核': return '未判定，实付未核'
    if not diff or diff.startswith('未知'): return '未判定'
    known = {'不该开开了','该开没开','开平差超过 1 小时','平仓理由不符','数量差超过一个下单步长','重复入场','提前部分平仓','缺钱','仓满'}
    if diff == 'denied': return '拒单'
    return diff if set(diff.split('、')) <= known else '未判定'


def number(value):
    return value if type(value) in (float, int) and math.isfinite(value) else '未核'


def review(state, day):
    # 文件名标的是重放日，实际为前一天 23:00 至当天 23:00 UTC，和 replay.py 相同。
    end = int(datetime.strptime(day, '%Y-%m-%d').replace(hour=23, tzinfo=UTC).timestamp()*1000)
    folder = Path(json.loads((state/'host.json').read_bytes())['root'])/'策略库/真钱'
    trades = json.loads((folder/'trades.json').read_bytes())
    ids = Counter(t['trade_id'] for t in trades)
    keys = Counter((t['enter_tag'], t['pair'], t['is_short'], t['open_timestamp']) for t in trades)
    starts, saved = snapshot(folder)
    handover = starts.get('RangeRevert' if starts.keys() == {'RangeRevert'} else 'RangeLong')
    # 胜率算启用至本次回放结束的全部实付平仓。交易库多一笔、少一笔都不拿剩下的当全数。
    pending = Counter()
    for (_, _, tag, _, _, b, opened), count in saved.items():
        if not opened and (b is None or b < end): pending[tag] += count
    wins, closed, unknown = Counter(), Counter(), set()
    name = f'replay-{day}.json'
    try:
        rows = json.loads((folder/'risk'/name).read_bytes())
        if not isinstance(rows, list): raise ValueError
    except board.READ_ERRORS:
        rows = []
        print('回放未到或不可读，执行未判定')
    history = state/'halt-backup-v5/events'/name
    old = json.loads(history.read_bytes())['rows'] if history.exists() else []
    print(day, '日回放，时刻为日本时间，实际成交和实付取本机最新快照')
    for t in trades:
        tag, pair, short = t['enter_tag'], t['pair'], t['is_short']
        if (tag not in TRIAL_TAGS and tag != 'ETHBreak') or board.entered(t) is None: continue
        a, b, i = t['open_timestamp'], t['close_timestamp'], t['trade_id']
        if a >= end: continue
        if not re.fullmatch('[A-Z0-9]+/USDT:USDT', pair): raise ValueError
        side = 'short' if short else 'long'
        key = (i, pair, tag, short, a, b, t['is_open'])
        unique = type(i) is int and i > 0 and ids[i] == keys[tag, pair, short, a] == 1
        verified = unique and type(short) is bool and saved[key] == 1 and t['is_open'] is (b is None)
        launched = handover if tag == 'ETHBreak' else starts.get(tag)
        if tag == 'ETHBreak':
            verified = (verified and launched and pair == 'ETH/USDT:USDT' and not short and a < launched < end
                        and (b is None or launched <= b))
            signal = 'ETHBreak 多，接手旧仓，只核退出' if verified else 'ETHBreak 旧仓，交接未证'
        else:
            verified = (verified and launched and launched <= a and trial_side(tag, short)
                        and pair in ('BTC/USDT:USDT', 'ETH/USDT:USDT'))
            signal = tag + (' 区间规则' + SIGNALS[side] if verified else ' 标签、启用或成交未核')
        actual = t.get('exit_reason') if b else None
        paid = None
        if b and unique:
            try:
                proof = json.loads((folder/'核对'/f'receipt-{i}.json').read_bytes())
                paid = verify(t, proof) if tag in TRIAL_TAGS else settle(t, proof)[0]
            except board.READ_ERRORS:
                pass
        if tag in TRIAL_SHORT and b is not None and b < end:
            if verified and paid:
                closed[tag] += 1
                wins[tag] += paid['净额'] > 0
                pending[tag] -= 1
            else:
                unknown.add(tag)
        if b is not None and b < end-86400000: continue
        reasons = REASONS | {'elapsed': '满72小时'} if tag == 'ETHBreak' and verified else REASONS
        print(pair, signal, '实际退出', reasons.get(actual, '未核' if b else '未平'))
        if paid:
            print('  成交，开', paid['入场JST'], '平', paid['退出JST'])
            print('  实付 USDT，净额', paid['净额'], '手续费', paid['手续费USDT'], '资金费', paid['资金费'])
        else:
            print('  库内开', jst(a), '平 ' + jst(b) + '，实付未核' if b else '持仓中，不计净额')

        def matches(r):
            return (r.get('pair') == pair and r.get('tag') == tag and r.get('side') == side
                    and r.get('got', 0) > 0 and stamp(r['open']) == a)
        found = [r for r in rows if matches(r)]
        if (not verified or len(found) != 1 or stamp(found[0].get('close')) != b
                or found[0].get('exit') != actual):
            print('  未判定，起算、交易库或唯一回放未核')
            continue
        r, = found
        expected = r.get('want_exit')
        print('  预期', reasons.get(expected, '未见退出'), jst(stamp(r['want_close'])) if r.get('want_close') else '',
              '应开量', number(r.get('want')), '实开量', number(r.get('got')), '发单距整点秒', number(r.get('delay')))
        diff = difference(r)
        if any(matches(x) for x in old): print('  历史回放曾报偏差，以下只看本次')
        if diff:
            print(' ', diff)
        elif (r.get('over') is not False or number(r.get('want')) == '未核' or not r['want'] > 0
              or number(r['got']) == '未核' or 'want_exit' not in r
              or b and (not paid or not r.get('want_close') or expected not in reasons
                        or expected != ('stop_loss' if actual == 'stoploss_on_exchange' else actual))):
            print('  未判定，回放与实付证据不全或不一致')
        else:
            print('  本次回放相符' if b else '  持仓中，退出未判定')
    for r in rows:
        tag = r.get('tag')
        if tag not in TRIAL_TAGS or r.get('side') not in SIGNALS: continue
        if not re.fullmatch('[A-Z0-9]+/USDT:USDT', r['pair']): raise ValueError
        at = stamp(r['open'])
        if r.get('got') == 0:
            print('未成交', tag, r['pair'], jst(at), SIGNALS[r['side']], difference(r))
        elif not keys[tag, r['pair'], r['side'] == 'short', at]:
            print(tag, r['pair'], jst(at), '回放有成交，缺交易快照，未判定')
            unknown.add(tag)
    print('各方向自启用至回放日末，超时等退出也按扣费后实付计胜负。固定止盈 3%、止损 5%、成本 0.32% 时保本胜率 66.5%，仅供对照。')
    for tag in TRIAL_SHORT:
        if pending[tag] or tag in unknown:
            print(tag, '胜率未判定，起算、成交或实付未核')
        elif closed[tag]:
            rate = wins[tag]/closed[tag]
            print(tag, f'净盈利 {wins[tag]}/{closed[tag]} 笔，实际胜率 {rate:.1%}，与参考值相差 {(rate-.665)*100:+.1f} 个百分点')
        else:
            print(tag, '暂无已核平仓')


def main(args, state=board.STATE):
    if args[:1] == ['--review']:
        if len(args) != 2: return '用 --review YYYY-MM-DD 只读一份日回放'
        try: return review(state, args[1])
        except board.READ_ERRORS: return '未判定，日期或本机复盘证据不可读'
    error = '区间实付待核，核对备份和交收后重取' if args else '区间实付待核，下一分钟重试'
    try:
        wanted = int(args[0]) if args else None
        if args and (len(args) != 1 or wanted <= 0): raise ValueError
        folder = Path(json.loads((state/'host.json').read_bytes())['root'])/'策略库/真钱'
        trades = json.loads((folder/'trades.json').read_bytes())
        if not isinstance(trades, list): raise ValueError
        ids = Counter(t.get('trade_id') for t in trades)
    except board.READ_ERRORS:
        return error
    pending, found = False, False
    for trade in trades:
        number = trade.get('trade_id')
        if trade.get('enter_tag') not in (*TRIAL_TAGS, 'DeepBid') or trade.get('is_open') is not False: continue
        if wanted and wanted != number: continue
        found = True
        try:
            if type(number) is not int or number <= 0 or ids[number] != 1: raise ValueError
            check(state, folder, trade, wanted is not None)
        except Exception:
            pending = True  # 一笔还没核平，其他笔照核。异常可能含连接信息，不输出原文。
    if pending or (wanted and not found): return error


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
