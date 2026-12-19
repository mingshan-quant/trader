"""R001: align strictly historical inputs and keep labels out of the scoring frame."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from io import TextIOWrapper

import numpy as np
import pandas as pd

from . import archive

STEP = pd.Timedelta(minutes=15)
HOLD = 16
FEE, SLIPPAGE = 0.0006, 0.001
WINDOW = pd.date_range("2024-11-01", "2026-01-01", inclusive="left", freq=STEP, tz="UTC")
EVALUATE = pd.Timestamp("2025-01-01", tz="UTC")
FEATURES = ["%-side", "%-relative", "%-volume", "%-sigma", "%-funding", "%-oi"]
LABEL = "&-net"


def breakout(candles: pd.DataFrame) -> pd.DataFrame:
    """Frame indexed by candle open. Every decision waits for that candle to close."""
    prior = candles.shift(1).rolling(96)
    relative_volume = candles.volume / prior.volume.median().replace(0, np.nan)
    side = (candles.close > prior.high.max()).astype(int)
    side -= (candles.close < prior.low.min()).astype(int)
    side = side.where(relative_volume >= 1.5, 0)
    # Compute each window independently so a restart with 97 warmup bars yields
    # exactly the same feature, including at a tree's split threshold.
    returns = candles.close.pct_change(fill_method=None).to_numpy()
    sigma = np.full(len(candles), np.nan)
    if len(returns) >= 97:
        windows = np.lib.stride_tricks.sliding_window_view(returns[1:], 96)
        sigma[96:] = windows.std(axis=1, ddof=1)
    return pd.DataFrame({
        "%-side": side.where(side != side.shift(1), 0),
        "%-volume": relative_volume,
        "%-sigma": sigma,
    })


def monthly(snapshot, kind, symbol):
    return pd.concat(
        [pd.read_csv(archive.csv(snapshot, archive.key(kind, symbol, m))) for m in archive.MONTHS],
        ignore_index=True,
    )


def candles(snapshot, symbol, kind="klines"):
    frame = monthly(snapshot, kind, symbol)
    index = pd.to_datetime(frame.open_time, unit="ms", utc=True)
    if not pd.DatetimeIndex(index).equals(WINDOW):
        raise ValueError(f"{symbol}: discontinuous {kind}")
    if not (frame.close_time == frame.open_time + 899999).all():
        raise ValueError(f"{symbol}: invalid close times")
    values = frame[["open", "high", "low", "close", "volume", "quote_volume"]]
    if (not np.isfinite(values).all().all() or (values.low <= 0).any()
            or (values.high < values[["open", "close"]].max(axis=1)).any()
            or (values.low > values[["open", "close"]].min(axis=1)).any()
            or (values[["volume", "quote_volume"]] < 0).any().any()):
        raise ValueError(f"{symbol}: invalid {kind}")
    return values.set_axis(WINDOW)


def market_interest(snapshot):
    observations = {}
    for date in archive.DAYS:
        stream = archive.csv(snapshot, archive.key("metrics", "BTCUSDT", date.isoformat()))
        for row in csv.DictReader(TextIOWrapper(stream, encoding="ascii")):
            when = row["create_time"]
            if row["symbol"] != "BTCUSDT":
                raise ValueError("unexpected open interest series")
            value = float(row["sum_open_interest"] or "nan")
            if when in observations and observations[when] != value:
                raise ValueError(f"conflicting open interest at {when}")
            observations[when] = value
    raw = pd.Series(observations)
    raw.index = pd.to_datetime(raw.index, utc=True)
    aligned = raw.where((raw > 0) & np.isfinite(raw)).reindex(WINDOW)
    return aligned.pct_change(HOLD, fill_method=None).shift(4)


def funding(snapshot, symbol, mark):
    history = monthly(snapshot, "fundingRate", symbol).sort_values("calc_time")
    timestamps = pd.DatetimeIndex(pd.to_datetime(history.calc_time, unit="ms", utc=True))
    slots = timestamps.floor(STEP)
    interval = pd.to_timedelta(history.funding_interval_hours.to_numpy(), unit="h")
    if (not slots.is_unique or not slots.isin(mark.index).all()
            or not np.isfinite(history.last_funding_rate).all()
            or slots[0] != WINDOW[0] or WINDOW[-1] - slots[-1] >= interval[-1]
            or not ((slots[1:] - slots[:-1]) == interval[1:]).all()):
        raise ValueError(f"{symbol}: missing or duplicate funding events")
    rates = pd.Series(history.last_funding_rate.to_numpy(), index=timestamps)
    # Use the actual publication timestamp for features, never its floor.
    known = rates.reindex(mark.index - STEP, method="ffill", tolerance=pd.Timedelta(hours=9))
    paid = pd.Series(rates.to_numpy(), index=slots).reindex(mark.index, fill_value=0) * mark
    return known.set_axis(mark.index), paid


def pnl_path(prices, marks, settlements, side):
    """Per-bar changes for one unit of entry notional. Index 0 = entry, -1 = exit."""
    entry, exit_price = prices[0], prices[-1]
    value = side * (np.asarray(marks) / entry - 1)
    value[-1] = side * (exit_price / entry - 1)
    delta = np.diff(value, prepend=0)
    delta[0] -= FEE + SLIPPAGE
    delta[-1] -= (FEE + SLIPPAGE) * exit_price / entry
    cost = side * np.asarray(settlements) / entry
    # A fill in the settlement quarter-hour at its open may incur but may not earn funding.
    cost[[0, -1]] = np.maximum(0, cost[[0, -1]])
    return delta - cost


@dataclass
class Sample:
    symbol: str
    events: pd.DataFrame
    paths: np.ndarray
    daily_volume: float


def prepare(snapshot, symbol, bars, reference, oi):
    mark = candles(snapshot, symbol, "markPriceKlines").open
    known, paid = funding(snapshot, symbol, mark)
    daily = bars.loc["2024-11", "quote_volume"].resample("D").sum().median()
    raw = breakout(bars)
    relative = bars.close.pct_change(HOLD, fill_method=None)
    if symbol != "BTCUSDT":
        relative = relative - reference.pct_change(HOLD, fill_method=None)
    raw["%-relative"] = raw["%-side"] * relative
    raw.index += STEP
    raw["%-funding"] = known
    raw["%-oi"] = oi
    events = raw.loc[(raw["%-side"] != 0) & (raw.index + HOLD * STEP <= WINDOW[-1])].copy()
    entries = bars.index.get_indexer(events.index)
    prices, marks, settlements = bars.open.to_numpy(), mark.to_numpy(), paid.to_numpy()
    paths = []
    for i, side in zip(entries, events["%-side"], strict=True):
        span = slice(i, i + HOLD + 1)
        paths.append(pnl_path(prices[span], marks[span], settlements[span], side))
    paths = np.array(paths).reshape((-1, HOLD + 1))
    events["date"] = events.index
    events["exit"] = events.index + HOLD * STEP
    events[LABEL] = paths.sum(axis=1)
    ratio = prices[entries + HOLD] / prices[entries]
    events["gross"] = events["%-side"] * (ratio - 1)
    events["fee"] = FEE * (1 + ratio)
    events["slippage"] = SLIPPAGE * (1 + ratio)
    settlement_window = settlements[entries[:, None] + np.arange(HOLD + 1)]
    signed = settlement_window * events["%-side"].to_numpy()[:, None]
    events["funding_cost"] = (signed[:, 1:-1].sum(axis=1)
                              + signed[:, [0, -1]].clip(min=0).sum(axis=1)) / prices[entries]
    return Sample(symbol, events.reset_index(drop=True), paths, float(daily))
