from hashlib import sha256
from pathlib import Path
import unittest

import numpy as np
import pandas as pd

from ops.research.r002 import count


class Pilot(unittest.TestCase):
    def test_prespecified_power(self):
        self.assertEqual(count.threshold(), 344)
        self.assertEqual(count.N_DAYS, 362)
        self.assertEqual(len(count.DECISIONS), 58)
        self.assertEqual(count.PILOT, ("2024-11", "2024-12"))
        plan = Path(count.__file__).with_name("registration.md")
        self.assertEqual(sha256(plan.read_bytes()).hexdigest(), count.REGISTERED)

    def test_no_tie_churn_and_only_new_members(self):
        # First day has tied scores. Membership is then fixed by column order.
        bars = pd.DataFrame(np.ones((5, 8)))
        bars.loc[3:, 7] = [2, 4]
        bars.loc[3:, 0] = [.5, .25]
        events = count.fresh(bars)
        self.assertFalse(events["long"].loc[2].any())
        self.assertEqual(events["long"].loc[3].to_list(), [False]*7 + [True])
        self.assertEqual(events["short"].loc[3].to_list(), [True] + [False]*7)
        self.assertFalse(events["long"].loc[4].any())
        self.assertFalse(events["short"].loc[4].any())

    def test_no_events_count_as_no_information(self):
        days = pd.date_range("2024-11-01", "2024-12-31", tz="UTC")
        dates = count.count(pd.DataFrame(np.ones((len(days), 30)), index=days))
        for metrics in dates.values():
            self.assertEqual(metrics["active"], 0)
            self.assertEqual(metrics["missing_before_dependence"], 344)
