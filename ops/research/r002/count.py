"""Count pilot dates only. This module cannot evaluate a strategy or open the 2026 holdout."""

from __future__ import annotations

from hashlib import sha256
from math import ceil
from pathlib import Path
from statistics import NormalDist

import numpy as np
import pandas as pd

from ops.research import archive
from ops.research.replay import encode, persist


PILOT = ("2024-11", "2024-12")
REGISTERED = "c64d2bb2e91d564080502f8a99c114a9aa9c98a0cfa085a1572aa92752606cd1"
CALENDAR = pd.date_range("2024-11-01", "2025-01-01", freq="15min", inclusive="left", tz="UTC")
DECISIONS = pd.date_range("2024-11-03", "2024-12-30", tz="UTC")
N_DAYS = len(pd.date_range("2026-01-03", "2026-12-30"))


def threshold():
    normal = NormalDist()
    quantile = normal.inv_cdf(1 - .05 / (2 * 3 * 4))
    return ceil(((quantile + normal.inv_cdf(.8)) / .2) ** 2)


def closes(manifest, symbol):
    raw = pd.concat([
        pd.read_csv(archive.csv(manifest, archive.key("klines", symbol, month)),
                    usecols=["open_time", "close_time", "close"])
        for month in PILOT
    ])
    index = pd.DatetimeIndex(pd.to_datetime(raw.open_time, unit="ms", utc=True))
    if (not index.equals(CALENDAR) or not (raw.close_time - raw.open_time == 899999).all()
            or not np.isfinite(raw.close).all() or not (raw.close > 0).all()):
        raise ValueError(f"invalid pilot data for {symbol}")
    # Midnight open labels the candle closing at 00:15 UTC.
    return raw.set_index(index).close.loc[lambda s: s.index == s.index.normalize()]


def fresh(daily):
    score = daily.pct_change(fill_method=None)
    rank = score.rank(axis=1, ascending=False, method="first")
    masks = {"long": rank <= 3, "short": rank > daily.shape[1] - 3}
    return {k: (mask & ~mask.shift(1, fill_value=False)).iloc[2:] for k, mask in masks.items()}


def count(daily):
    result = {}
    for side, events in fresh(daily).items():
        pilot = events.loc[DECISIONS]
        active = int(pilot.any(axis=1).sum())
        projected = N_DAYS * active // len(pilot)
        result[side] = {
            "active": active, "projected_before_dependence": projected,
            "missing_before_dependence": max(0, threshold() - projected),
        }
    return result


def main():
    folder = archive.ROOT / "r002"
    folder.mkdir(exist_ok=True)
    plan = Path(__file__).with_name("registration.md").read_bytes()
    if sha256(plan).hexdigest() != REGISTERED:
        raise ValueError("R002 registration hash changed")
    copy = folder / "registration.md"
    if not copy.exists():
        persist(copy, plan)
    if copy.read_bytes() != plan:
        raise ValueError("local R002 registration differs")
    manifest = archive.inputs()
    used = {archive.key("klines", s, m) for s in archive.SYMBOLS for m in PILOT}
    subset = {k: manifest[k] for k in sorted(used)}
    daily = pd.DataFrame({s: closes(subset, s) for s in archive.SYMBOLS})
    data = {
        "status": "pilot event counts only, pending independent review",
        "registration": REGISTERED,
        "source": sha256(Path(__file__).read_bytes()).hexdigest(),
        "pilot_snapshot": sha256(encode(subset)).hexdigest(),
        "pilot_days": len(DECISIONS), "maximum_days": N_DAYS,
        "needed_per_contrast": threshold(), "counts": count(daily),
    }
    result = encode(data)
    target = folder / ("pilot-" + sha256(result).hexdigest()[:16] + ".json")
    if not target.exists():
        persist(target, result)
    if target.read_bytes() != result:
        raise ValueError("pilot receipt changed")
    print(target)
    print(result.decode())


if __name__ == "__main__":
    main()
