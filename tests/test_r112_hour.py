"""已揭示的 R112 研究回调。只用合成时钟和内存数据。"""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from freqtrade.enums import TradingMode
from freqtrade.strategy import IStrategy


class HourlyDecision(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1]
        paths = [str(root / "user_data/strategies/R136/R112/r138"),
                 str(root / "ops/research/R136/R112/r081")]
        with patch.object(sys, "path", paths + sys.path), patch.dict(sys.modules):
            for name in ("live_input", "capture", "dynamic"):
                sys.modules.pop(name, None)
            from live_input import Decision, ORIGIN, B
        self.t, self.step = ORIGIN, B
        self.meta = {"pair": "TEST/USDT:USDT"}
        self.hour = pd.DataFrame({"date": [pd.Timestamp(self.t - 4*B, unit="ms", tz="UTC")]})
        self.now = self.t + 5000
        self.d = Decision({"trading_mode": TradingMode.FUTURES, "timeframe": "1h"})
        self.d.clock = lambda: datetime.fromtimestamp(self.now / 1000, timezone.utc)
        self.d.intent = self.d.last = None
        self.d.pending = (self.t, self.meta["pair"], -1, 1.0)

    def test_late_hour(self):
        old = self.hour - pd.Timedelta(hours=1)
        for frame, meta in [(old, self.meta), (self.hour.iloc[:0], self.meta),
                            (self.hour, {"pair": "OTHER/USDT:USDT"})]:
            self.d.populate_entry_trend(frame.copy(), meta)
            self.assertIsNone(self.d.last)
        first = self.d.populate_entry_trend(self.hour.copy(), self.meta)
        self.assertEqual(first.enter_short.iloc[-1], 1)
        self.assertEqual(self.d.last, self.t)
        repeat = self.d.populate_entry_trend(self.hour.copy(), self.meta)
        self.assertEqual(repeat.enter_short.iloc[-1], 0)

    def test_no_direction_requires_closed_hour(self):
        self.d.pending = (self.t, self.meta["pair"], 0, 1.0)
        self.d.populate_entry_trend(self.hour.iloc[:0].copy(), self.meta)
        self.assertIsNone(self.d.last)
        result = self.d.populate_entry_trend(self.hour.copy(), self.meta)
        self.assertEqual(self.d.last, self.t)
        self.assertIsNone(self.d.intent)
        self.assertEqual(result.enter_short.iloc[-1] + result.enter_long.iloc[-1], 0)

    def test_deadline(self):
        self.now = self.t + self.step
        result = self.d.populate_entry_trend(self.hour.copy(), self.meta)
        self.assertEqual(result.enter_short.iloc[-1], 0)
        self.assertIsNone(self.d.last)

    def test_stale_analyzed_frame(self):
        frame = self.d.populate_entry_trend(self.hour.copy(), self.meta)
        def read():
            return self.d.get_entry_signal(self.meta["pair"], "1h", frame)
        with patch.object(IStrategy, "get_entry_signal", return_value=("short", None)) as native:
            self.assertEqual(read(), ("short", None))
            self.d.fields = None
            self.d.bot_loop_start(self.d.clock())
            self.assertEqual(read(), (None, None))
            native.assert_called_once()
