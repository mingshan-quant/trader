"""原生缺口：Freqtrade 不核收益分组和跨批重复。"""
import numpy as np
from ops.research.SR01.report import report


def test_constant_returns(capsys):
    x = np.array([[1., -1, 0], [0, 0, 0], [2, 2, 2], [-1, 1, 0]])
    for current, previous, groups, matches in (
        (x, x[:2], 1, 2), (x[:1], x[1:3], 1, 0), (x[1:3], x, 0, 0)
    ):
        with np.errstate(invalid="raise", divide="raise"):
            report("test", np.ones((len(current), 3, 4)), current[:, None], previous)
        out = capsys.readouterr().out
        assert f"groups {groups} " in out
        assert f"matches with previous {matches}\n" in out
