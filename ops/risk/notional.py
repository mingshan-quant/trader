"""十倍逐仓，每单预算按发单时权益和同时挂币上限计算，不随在簿期间的行情重算。"""
from fractions import Fraction as F

# 维持率 r 非负。多空强平距离 (1/10 - r) / (1 ∓ r) 都不超过 1/10。
# 策略在强平距离内预留 5%，还会取波动止损和价格精度中更近的一侧。
MAX_STOP = F(1, 10) * F(95, 100)
COST = F(32, 10000)


def notional(equity, n=20):
    """名义金额已含杠杆，保证金另除以十。全组止损和 32 基点成本共用权益的 10%。"""
    equity = F(str(equity))
    if equity <= 0 or type(n) is not int or n <= 0:
        raise ValueError("权益或同时挂币上限无效")
    return equity / (10 * n * (MAX_STOP + COST))


def quantity(equity, price, step, n=20, *, min_qty=0, min_notional=0, max_qty=None, max_notional=None):
    """限价按 USDT，数量步长按标的币。先截断交易所和带单限额，再向下取整，达不到下限就不挂。"""
    price, step, min_qty, min_notional = (F(str(v)) for v in (price, step, min_qty, min_notional))
    if min(price, step) <= 0 or min(min_qty, min_notional) < 0:
        raise ValueError("委托价或交易规则无效")
    cap = notional(equity, n)
    if max_notional is not None:
        cap = min(cap, F(str(max_notional)))
    if max_qty is not None:
        cap = min(cap, F(str(max_qty)) * price)
    qty = (cap // (price * step)) * step
    return qty if qty >= min_qty and qty * price >= min_notional else F(0)
