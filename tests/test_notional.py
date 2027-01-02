from fractions import Fraction as F

import pytest

from ops.risk.notional import notional, quantity


def test_notional_uses_widest_stop_before_fees():
    assert notional("10000") == F(50, 1) / (F(".095") + F(".0032"))
    assert notional(10000, 40) * 2 == notional(F(10000)) == notional(5000, 10)
    for maintenance in map(F, ("0", ".004", ".025")):
        for side in (1, -1):
            stop = F(".95") * (F(".1") - maintenance) / (1 - side * maintenance)
            assert 20 * notional(10000) * (stop + F(".0032")) <= 1000


def test_quantity_never_rounds_up_for_minimums_or_caps():
    assert quantity(10000, 100000, .001) == F(".005")
    assert quantity(10000, 100000, .001, min_notional=501) == 0
    assert quantity(10000, 100000, .001, min_qty=.006) == 0
    assert quantity(10000, 100000, .001, max_qty=.0049, max_notional=399) == F(".003")
    assert quantity(10000, 100000, .001, max_qty=.0029, max_notional=399) == F(".002")
    assert quantity(10000, 100000, .001, max_qty=0) == 0
    assert quantity(10000, 100000, .001, max_notional=0) == 0
    assert quantity(10000, ".1", ".01", max_notional=".029") == F(".29")


@pytest.mark.parametrize("args", [(0, 1, 1), (1, 0, 1), (1, 1, 0), (1, 1, 1, 0), (1, 1, 1, True), ("NaN", 1, 1)])
def test_unknown_budget(args):
    with pytest.raises(ValueError):
        quantity(*args)
