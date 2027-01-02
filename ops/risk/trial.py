"""在丞相的交易导出线程核对已平仓。只写与 Mac 同格式的实付回执。"""
from collections import Counter
from decimal import Decimal
from functools import partial
import json
import os
import re
from time import time_ns

from .cashbook import FIELDS, TRIAL, order_digest, statement, write_trial


def _settled(root, trade, now):
    number = trade["trade_id"]
    try:
        row = json.loads((root / f"trial-{number}.json").read_bytes())
        return (type(row["version"]) is int and row["version"] == 1
                and type(row["trade_id"]) is int and row["trade_id"] == number
                and row["enter_tag"] == TRIAL and row["pair"] == trade["pair"]
                and row["is_short"] is trade["is_short"] and row["orders"] == order_digest(trade)
                and type(row["checked_ms"]) is int and trade["close_timestamp"] <= row["checked_ms"] <= now
                and all(re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", row[k]) for k in ("net", "quote"))
                and Decimal(row["quote"]) > 0)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _busy(guard):
    if getattr(guard, "halted", False) or time_ns() < guard.read_after * 10**9: return True
    if any(start is not None for _, start in (getattr(guard, "naked", None) or {}).values()): return True
    # 一笔常用 38 权重。让出下一拍守护的 122，旧分钟的回执不占新分钟。
    stamp, counts = guard.beat.get("meter", (0, {}))
    return (stamp // 60000 == time_ns() // (60 * 10**9)
            and int(counts.get("x-mbx-used-weight-1m", 0)) > 2400 - 122 - 38)


def _request(guard, original, *args, **kwargs):
    if _busy(guard): raise TimeoutError
    return guard.request_with_backoff(*args, _request=original, **kwargs)


class _Reader:
    def __init__(self, guard, close):
        self.api, self.close, self.guard = guard.trial_api, close, guard
        self.income = guard.beat.get("income")
        # 核账线程有自己的 CCXT 会话，只与守护共用交易所给定的退避时刻。
        session = vars(self.api).get("session")
        if session is not None and not isinstance(session.request, partial):
            session.request = partial(_request, guard, session.request)

    def __getattr__(self, name):
        return getattr(self.api, name)

    def fapiPrivateGetIncome(self, query):
        # 流水核对在平仓后另留一分钟，尚未过去的部分没有流水，已读过平仓即可用。
        if self.income:
            first, last, rows = self.income
            if first <= query["startTime"] and last >= min(query["endTime"], self.close) and len(rows) < 1000:
                return [r for r in rows if r.get("symbol") == query["symbol"]
                        and query["startTime"] <= int(r["time"]) <= query["endTime"]]
        # 补一份历史流水要 30 权重，整分钟内只补一次。
        self.guard.trial_after = time_ns() + 60 * 10**9
        return self.api.fapiPrivateGetIncome(query)


def settle(root, client, guard, trades):
    if os.getenv("LIVE_GUARD") != "1" or guard.real is not True: return
    if _busy(guard) or time_ns() < getattr(guard, 'trial_after', 0): return
    retry = vars(guard).setdefault("trial_retry", {})
    ids = Counter(t["trade_id"] for t in trades)
    for trade in trades:
        number = trade["trade_id"]
        if (trade.get("enter_tag") != TRIAL or trade.get("is_open") is not False or
                type(number) is not int or number < 1 or ids[number] != 1): continue
        due, delay = retry.get(number, (0, 30))
        if time_ns() < due: continue
        try:
            if _settled(root, trade, time_ns() // 1_000_000):
                retry.pop(number, None)
                continue
            native = client.trade(number)
            if (not all(trade[k] == native[k] for k in FIELDS)
                    or order_digest(trade) != order_digest(native)): raise ValueError
            api = _Reader(guard, trade["close_timestamp"])
            proof = dict(export_matches=True, trade={k:trade[k] for k in FIELDS}, **statement(native, api))
            write_trial(root, trade, proof, clock=time_ns)
        except Exception:
            retry[number] = time_ns() + delay * 10**9, min(delay * 2, 900)
        else:
            retry.pop(number, None)
        return  # 每轮只核一笔，成败都算。下一轮先处理已到时的记录。
