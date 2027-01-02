"""原生缺口：交易导出没有逐笔实付和交收。只在丞相按交易编号核对，订单号不出机。"""
import json
import logging
import os
import sys
from pathlib import Path
from time import time_ns

from ops.risk import cashbook
from ops.risk.cashbook import FIELDS, TRIAL, order_digest, paid, statement, verify
from ops.risk.cashbook import entry_fills as entry_fills, matched as matched, require as require


def write_trial(root, trade, proof):
    cashbook.write_trial(root, trade, proof, clock=time_ns)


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
