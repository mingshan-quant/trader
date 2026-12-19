"""R002 冻结判据的纯计算部分，仅用于已核准的整窗每日净损益。

调用方负责核准日期所属窗口、归集、空日和反向影子的同机会配对。
此处只检验连续性与长度，不读取归档，不判定准入或执行交易。
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from fractions import Fraction
from math import isfinite, sqrt
from numbers import Real


DAYS = 362
REQUIRED = 344
LAGS = 7
CRITICAL = Fraction("2.86526024")


@dataclass(frozen=True)
class Contrast:
    nonzero_days: int
    effective_days: int | None
    missing_days: int | None
    mean: float
    variance: float
    bartlett_variance: float
    standard_error: float | None
    lower_bound: float | None

    @property
    def passes(self):
        return (self.missing_days == 0 and self.lower_bound is not None
                and self.lower_bound > 0)


@dataclass(frozen=True)
class Direction:
    total_net: float
    against_zero: Contrast
    against_shadow: Contrast
    status: str


def _vector(values):
    data = tuple(values)
    if len(data) != DAYS:
        raise ValueError("每日损益须与完整决策日序列等长，空日显式填零")
    if any(isinstance(v, bool) or not isinstance(v, (Real, Decimal))
           or not isfinite(v) for v in data):
        raise ValueError("每日净损益必须是有限实数")
    # 在配对、计零和有效日向下取整之前不做舍入。
    return tuple(Fraction(v) for v in data)


def _contrast(values):
    nonzero = sum(x != 0 for x in values)
    mean = sum(values) / DAYS
    centered = [x - mean for x in values]

    def covariance(lag):
        return sum(a * b for a, b in zip(centered, centered[lag:])) / DAYS

    variance = covariance(0)
    if not variance:
        # 全零必无有效日。非零常数的折减比未定义，不伪造缺口或显著性。
        effective, missing = (None, None) if nonzero else (0, REQUIRED)
        return Contrast(nonzero, effective, missing, float(mean), 0, 0, None, None)

    # Bartlett 取滞后 1 至 7，权重 1-k/8。所有自协方差共用整窗分母。
    bartlett = variance + 2 * sum(
        Fraction(LAGS + 1 - k, LAGS + 1) * covariance(k)
        for k in range(1, LAGS + 1)
    )
    # 负相关不增加有效日，也不缩小标准误。空日仍计入日均差分母。
    conservative = max(variance, bartlett)
    effective = nonzero * variance // conservative
    squared_error = conservative / DAYS
    se = sqrt(squared_error)
    if se == 0:
        raise ValueError("标准误下溢，无法可靠计算")
    lower = float(mean) - float(CRITICAL) * se
    # 严格大于零的边界用未舍入的平方比较复核，避免浮点舍入误放行。
    if lower > 0 and mean**2 <= CRITICAL**2 * squared_error:
        lower = 0.0
    return Contrast(nonzero, effective, max(0, REQUIRED - effective), float(mean),
                    float(variance), float(bartlett), se, lower)


def _direction(original, shadow):
    original, shadow = _vector(original), _vector(shadow)
    total = sum(original)
    zero = _contrast(original)
    paired = _contrast([a - b for a, b in zip(original, shadow)])
    if total <= 0:
        status = "停止送审"
    elif zero.passes and paired.passes:
        status = "进入独立前向验证"
    else:
        status = "未分辨"
    return Direction(float(total), zero, paired, status)


def evaluate(days, *, long, long_shadow, short, short_shadow):
    """四个向量共用连续、按升序排列的 UTC 决策日，缺日不得推定为空日。"""
    days = tuple(days)
    if (len(days) != DAYS or any(type(d) is not date for d in days)
            or any(b - a != timedelta(days=1) for a, b in zip(days, days[1:]))):
        raise ValueError("须提供连续的 362 个 UTC 决策日")
    return {"long": _direction(long, long_shadow),
            "short": _direction(short, short_shadow)}
