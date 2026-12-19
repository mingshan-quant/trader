"""Cross-check the historical signal against fixed-size, closed-candle windows."""

from __future__ import annotations

import json

import numpy as np

from . import archive, market
from .replay import encode, identity, persist


def verify(bars):
    actual = market.breakout(bars)
    # One 98-bar frame per evaluation. The first 97 bars are the entire warmup.
    columns = ["high", "low", "close", "volume"]
    values = bars[columns].to_numpy()
    windows = np.lib.stride_tricks.sliding_window_view(values, 98, axis=0)
    high, low, close, volume = (windows[:, i, :] for i in range(4))

    def signal(start):
        stop = start + 96
        ratio = volume[:, stop] / np.median(volume[:, start:stop], axis=1)
        up = close[:, stop] > high[:, start:stop].max(axis=1)
        down = close[:, stop] < low[:, start:stop].min(axis=1)
        return np.where(ratio >= 1.5, up.astype(int) - down.astype(int), 0), ratio

    past, _ = signal(0)
    current, intensity = signal(1)
    sigma = (close[:, 2:] / close[:, 1:-1] - 1).std(axis=1, ddof=1)
    expected = np.column_stack((np.where(past != current, current, 0), intensity, sigma))
    observed = actual.iloc[97:].to_numpy()
    if not np.array_equal(expected, observed, equal_nan=True):
        raise ValueError("fixed-window signal or feature differs")
    return len(observed)


def main():
    manifest = archive.inputs()
    checked = {symbol: verify(market.candles(manifest, symbol)) for symbol in archive.SYMBOLS}
    identifier, _ = identity()
    evidence = {"identifier": identifier, "rows": checked, "total": sum(checked.values())}
    dest = archive.ROOT / f"{identifier}-windows.json"
    if dest.exists() and json.loads(dest.read_text()) != evidence:
        raise ValueError("audit record changed")
    if not dest.exists():
        persist(dest, encode(evidence))
    print(evidence)


if __name__ == "__main__":
    main()
