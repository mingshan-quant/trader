"""隔离验证的单次入场检查。只留存拟发决定，不持有交易接口。"""

from dataclasses import dataclass
from math import inf, isfinite, nextafter

from ops.risk.nav import number
from ops.risk.orders import Checks, Minimum


@dataclass(frozen=True)
class Intent:
    request_id: str
    pair: str
    side: str
    rule: Minimum
    checks: Checks


def positive(value):
    return type(value) in (int, float) and isfinite(value) and value > 0


def stake_for_quantity(pair, quantity, rate, leverage, precision):
    """把目标数量换算成原生回调金额。只接受能精确还原该数量的表示。"""
    target = number(quantity)
    if target <= 0 or not positive(rate) or not positive(leverage):
        raise ValueError("目标数量、报价和杠杆须有效")
    stake = float(target * number(str(rate)) / number(str(leverage)))
    # 金额到数量的除法可能向下舍入。只检查相邻浮点表示，不增加数量档。
    for candidate in (stake, nextafter(stake, inf)):
        if not positive(candidate):
            break
        raw = (candidate / rate) * leverage
        if not positive(raw):
            break
        if number(str(raw)) < target:
            continue
        converted = precision(pair, raw)
        if positive(converted) and number(str(converted)) == target:
            return candidate
        break
    raise ValueError("原生精度未还原目标数量")


class EntryChecks:
    """单个决策使用一个对象。回调、钱包校正与原生精度处理后再独立核验。"""

    def __init__(self, intent, callbacks):
        self.intent = intent
        self.callbacks = callbacks
        self.record = {}
        self.closed = False

    def _match(self, pair, side):
        intent = self.intent
        return (pair == intent.pair and side == intent.side and side in ("long", "short")
                and pair.endswith("/USDT:USDT") and pair.split("/")[0]+"USDT" == intent.rule.symbol)

    def _check(self, name, default, **values):
        try:
            if self.closed or name in self.record or not self._match(values["pair"], values["side"]):
                raise ValueError
            result = getattr(self.callbacks, name)(**values)
            if name == "confirm_trade_entry":
                if result is not True or not positive(values["amount"]) or not positive(values["rate"]):
                    raise ValueError
                result = (values["order_type"], values["amount"], values["rate"])
                self.record[name] = result
                return True
            if not positive(result):
                raise ValueError
            self.record[name] = result
            return result
        except Exception:
            self.closed = True
            return default

    def custom_entry_price(self, **values):
        return self._check("custom_entry_price", 0.0, **values)

    def leverage(self, **values):
        return self._check("leverage", 1.0, **values)

    def custom_stake_amount(self, **values):
        return self._check("custom_stake_amount", 0.0, **values)

    def confirm_trade_entry(self, **values):
        return self._check("confirm_trade_entry", False, **values)

    def reserve(self, guard, *, pair, side, amount, rate, leverage, order_type, now,
                initial, reduce_only, precision):
        """与本次回调逐项核对。没有完整的肯定证据就不能占位，重复使用也不通过。"""
        if self.closed:
            return None
        self.closed = True
        i = self.intent
        try:
            if (not self._match(pair, side) or initial is not True or reduce_only is not False
                    or not all(positive(v) for v in (rate, leverage, amount))
                    or order_type != i.rule.kind or self.record["custom_entry_price"] != rate
                    or self.record["leverage"] != leverage
                    or (self.record["custom_stake_amount"]/rate)*leverage != amount
                    or self.record["confirm_trade_entry"] != (order_type, amount, rate)
                    or (order_type == "limit" and number(i.rule.limit_price) != number(str(rate)))):
                return None
            rounded = precision(pair, amount)
            if (not positive(rounded)
                    or self.record["custom_stake_amount"] != stake_for_quantity(
                        pair, str(rounded), rate, leverage, precision)):
                return None
            return guard.reserve(request_id=i.request_id, side=side, rules=i.rule, checks=i.checks,
                                 confirm=lambda: True, size=lambda: str(rounded), now=now, action="open")
        except Exception:
            return None


def protect_exit(callback, **values):
    """保护和强制退出不听从策略否决。独立核实方向和减仓量由退出层负责。"""
    if values.get("exit_reason") in (
        "stop_loss", "stoploss_on_exchange", "trailing_stop_loss", "emergency_exit",
        "force_exit", "liquidation", "account_halt",
    ):
        return True
    try:
        return callback(**values) is True
    except Exception:
        return False
