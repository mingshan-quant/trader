"""旧支的守护重启与接管用例。只在临时目录和模拟账户运行。"""
import errno
import os
from unittest.mock import patch

import pytest
import test_guard_history
import test_halt

from ops.risk import halt
from ops.risk.halt import Guard

fixture = test_halt.fixture
two_positions = test_guard_history.two_positions


def refuse_replace(path):
    def refuse(src, dst, replace=os.replace):
        if dst == path: raise OSError(errno.ENOSPC, "满了")
        replace(src, dst)
    return patch("os.replace", refuse)


def test_peak_with_lagging_tip(two_positions):
    # 原账已经落盘，指纹一直换不上。重启后仍认刚才的新高。
    root, ex, ft, now = two_positions
    with Guard(root, ex, ft) as g:
        ex.fapiPrivateV2GetAccount.return_value["totalMarginBalance"] = "125"
        with refuse_replace(g.tip):
            assert g.step() == "hold" and not (root / ".writer").read_bytes()
        _, state, _, prev = halt.snapshot(g.journal)
        assert state["nav"]["peak"] == "5/4" and g.tip.read_text() == prev
    now[0] += 6
    with Guard(root, ex, ft) as g:
        assert g.step() == "ready" and not (root / "continuity").exists()
        assert halt.snapshot(g.journal)[2] == g.tip.read_text()


@pytest.mark.parametrize("live", ["1", "0"])
def test_zero_row_before_takeover(fixture, monkeypatch, live):
    # 交易所先回一条没有币名的零仓，后两仓的接管、超时与复核仍按原例逐笔检查。
    _, ex, _, _ = fixture
    read = ex.fapiPrivateV3GetPositionRisk
    read.side_effect = lambda: [dict(positionAmt="0"), *read.return_value]
    test_halt.test_halt_takes_over_and_rechecks_each_position(fixture, monkeypatch, live)
    assert read.called
