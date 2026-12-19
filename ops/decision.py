"""隔离验证的单次入场检查。只留存拟发决定，不持有交易接口。"""

from dataclasses import dataclass, replace
from math import inf, isfinite, nextafter

from ops.risk.nav import number
from ops.risk.orders import Checks, Minimum, decimal_text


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


def limit_size(rule, rate, leverage, min_stake, precision):
    """固定限价的资金下限和拟发数量。时效及原登记由 Guard 在占位时另核。"""
    if (rule.kind != "limit" or not all(positive(v) for v in (rate, leverage, min_stake))
            or number(rule.limit_price) != number(str(rate))):
        raise ValueError("缺少当次固定限价资金依据")
    pair = rule.symbol[:-4] + "/USDT:USDT"
    raw = (min_stake / rate) * leverage
    if not positive(raw):
        raise ValueError("资金下限无法换算")
    step = number(rule.step)
    native = precision(pair, raw)
    if type(native) not in (float, int) or not isfinite(native):
        raise ValueError("数量精度无效")
    projected = number(str(native))
    if (step <= 0 or projected < 0 or projected % step
            or not projected <= number(str(raw)) < projected + step):
        raise ValueError("数量档位不一致")
    # 先按钱包的资金下限截断，再由交易所数量和名义下限确定首个合法档位。
    floor = replace(rule, freqtrade_min_qty=decimal_text(max(step, projected)))
    quantity = floor.quantity(rule.at, 0)
    stake = (min_stake if number(quantity) == projected
             else stake_for_quantity(pair, quantity, rate, leverage, precision))
    if stake < min_stake:
        raise ValueError("未达到最低资金")
    return quantity, stake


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
        self.record["floor"] = (values.get("current_rate"), values.get("leverage"), values.get("min_stake"))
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
            if not positive(rounded):
                return None
            if order_type == "limit":
                floor_rate, floor_leverage, minimum = self.record["floor"]
                if (floor_rate, floor_leverage) != (rate, leverage):
                    return None
                quantity, stake = limit_size(i.rule, rate, leverage, minimum, precision)
                if number(quantity) != number(str(rounded)):
                    return None
            else:
                stake = stake_for_quantity(pair, str(rounded), rate, leverage, precision)
            if self.record["custom_stake_amount"] != stake:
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
