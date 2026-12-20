"""核对 R136 原始资金档和已保存的模拟区间，不重跑任何收益。"""
from pathlib import Path
import csv
import sys

sys.path.insert(0, ".")
from sources import TICKERS, SCORE_START, END, funding_ranges

gap = 1782273600000
for symbol in TICKERS:
    hours = 4 if symbol == "WIFUSDT" else 8
    expected = list(range(SCORE_START, END, hours * 3600000))
    if symbol == "WIFUSDT":
        expected.remove(gap)
    rows = funding_ranges(symbol)
    assert len(rows) == len(expected)
    for row, start in zip(rows, expected, strict=True):
        assert row[3] == hours and 0 <= row[0] - start < 60000
for name in ("SizeVoteA", "SizeVoteI", "QueueDiffusion"):
    with Path(name + ".csv").open() as f:
        for row in csv.DictReader(f):
            if row["s"] == "WIFUSDT":
                assert not int(row["t"]) <= gap < int(row["h"]) + 900000
print(len(TICKERS), "funding calendars verified with one explicit gap outside positions")
