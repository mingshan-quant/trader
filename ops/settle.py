"""独立于备份核实区间平仓。异机凭据丢失时，大将军用 python3 -B -m ops.settle 交易编号 重取。"""
import json
import sys
from collections import Counter
from pathlib import Path

from ops import board
from ops.research.整圈 import settle
from ops.risk.nav import replace_file


def verify(trade, proof):
    # 旧的日常入账凭据不证明已给丞相留过实付撤下依据。
    version = proof.get('trial_version')
    if type(version) is not int or version != 1 or not proof.get('order_digest') or not trade.get('orders'):
        raise ValueError
    settle(trade, proof)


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


def main(args, state=board.STATE):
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
        if trade.get('enter_tag') != 'RangeRevert' or trade.get('is_open') is not False: continue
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
