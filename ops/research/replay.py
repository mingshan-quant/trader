"""One frozen, non-trading, chronological comparison of three independent portfolios."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import sys
import time
import traceback

import numpy as np
import pandas as pd

from . import archive
from .market import EVALUATE, HOLD, LABEL, STEP, WINDOW, candles, market_interest, prepare
from .model import make_engine, score_month
from .report import render

ROUTES = ("rule", "simple", "model")
SIDES = (1, -1)
OOS = WINDOW[WINDOW >= EVALUATE]
MINIMUM_DAYS = 293
COMPONENTS = ["gross", "fee", "slippage", "funding_cost"]


def persist(file, data):
    """Commit a complete checkpoint before processing the next training slice."""
    tmp = file.with_suffix(file.suffix + ".tmp")
    with tmp.open("xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(file)


def encode(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode()


def identity():
    pins = {"python": sys.version}
    for name in ("freqtrade", "numpy", "pandas", "lightgbm", "scikit-learn", "datasieve", "scipy"):
        try:
            pins[name] = version(name)
        except PackageNotFoundError:
            pins[name] = None
    adapter = Path(__file__).resolve().parents[2] / "user_data/strategies/R001Research.py"
    sources = [*Path(__file__).parent.glob("*.py"), adapter, archive.PLAN, archive.ROOT / "snapshot.json"]
    evidence = {p.name: sha256(p.read_bytes()).hexdigest() for p in sources}
    payload = {"evidence": evidence, "runtime": pins}
    return "r001-" + sha256(encode(payload)).hexdigest()[:24], payload


def portfolio(sample, rows, totals):
    """Reserve one independent 4h slot per symbol and route, including across month ends."""
    dates = pd.DatetimeIndex(rows.date)
    entries = OOS.get_indexer(dates)
    if not dates.is_monotonic_increasing or not dates.is_unique or (entries < 0).any():
        raise ValueError("invalid decision sequence")
    if not rows.index.is_unique or not rows.date.equals(sample.events.loc[rows.index, "date"]):
        raise ValueError("mismatched observations")
    side = rows["%-side"].to_numpy()
    for route in ROUTES:
        occupied, prior = -1, None
        actions = []
        for ix, bar, direction, allowed in zip(rows.index, entries, side, rows[route], strict=True):
            if not allowed:
                actions.append("filtered")
            elif bar < occupied:
                actions.append("occupied:" + str(prior))
            else:
                totals[route, direction][bar:bar + HOLD + 1] += sample.paths[ix] / 30
                occupied, prior = bar + HOLD, ix
                actions.append("simulated")
        rows[route + "_action"] = actions
    rows["counterfactual_net"] = sample.events.loc[rows.index, LABEL]
    rows[COMPONENTS] = sample.events.loc[rows.index, COMPONENTS]
    rows["symbol"] = sample.symbol
    rows["event_id"] = rows.index
    return rows


def effective_days(daily):
    daily = np.asarray(daily, dtype=float)
    active = int(np.count_nonzero(daily))
    x = daily - daily.mean()
    variance = float(x @ x)
    inflation = 1.0
    if variance > 0:
        for lag in range(1, 8):
            inflation += 2 * (1 - lag / 8) * float(x[lag:] @ x[:-lag]) / variance
    inflation = max(1.0, inflation)
    effective = int(active / inflation) if variance else 0
    se = np.sqrt(inflation * variance) / len(daily)
    return {
        "nonzero_days": active,
        "effective_days": effective,
        "missing_days": max(MINIMUM_DAYS - effective, 0),
        "daily_lower_bound": float(daily.mean() - 2.576 * se) if effective >= MINIMUM_DAYS else None,
    }


def describe(delta):
    equity = 1 + np.r_[0.0, np.cumsum(delta)]
    daily = delta.reshape((-1, 96)).sum(axis=1)
    return {
        "net": float(equity[-1] - 1),
        "drawdown": float(np.max(1 - equity / np.maximum.accumulate(equity))),
        "exhausted": bool(equity.min() <= 0),
        "daily_std": float(daily.std(ddof=1)) if len(daily) > 1 else None,
        **effective_days(daily),
    }


def summary(totals, ledger):
    result = {}
    for name, side in (("long", 1), ("short", -1), ("all", 0)):
        rows = ledger[ledger["%-side"] == side] if side else ledger
        delta = {route: totals[route, side] if side else totals[route, 1] + totals[route, -1]
                 for route in ROUTES}
        valid = rows.model_status.isin(["pass", "reject"])
        group = {
            "opportunities": len(rows),
            "valid_predictions": int(valid.sum()),
            "model_rejections": int((rows.model_status == "reject").sum()),
            "coverage": float(valid.mean()) if len(rows) else None,
        }
        for route in ROUTES:
            if route == "model" and not valid.any():
                group[route] = None
                continue
            filled = rows[rows[route + "_action"] == "simulated"]
            components = filled[COMPONENTS].sum() / 30
            if len(filled):
                if not np.isfinite(filled[COMPONENTS]).all().all():
                    raise ValueError("incomplete simulated cost record")
                attributed = components.gross - components.fee - components.slippage - components.funding_cost
                if not np.isclose(attributed, delta[route].sum(), atol=1e-11, rtol=0):
                    raise ValueError("simulated return did not reconcile")
            group[route] = {
                **describe(delta[route]),
                "passed": int(rows[route].sum()),
                "pass_rate": float(rows[route].mean()) if len(rows) else None,
                "simulated": len(filled),
                "components": components.to_dict(),
            }
        for route in ("simple", "rule"):
            if not valid.any():
                group["model_minus_" + route] = None
                continue
            diff = delta["model"] - delta[route]
            group["model_minus_" + route] = {
                "net": float(diff.sum()), **effective_days(diff.reshape((-1, 96)).sum(axis=1)),
            }
        group["pass_rates_close"] = bool(valid.any() and abs(rows.simple.mean() - rows.model.mean()) <= .10)
        result[name] = group
    return result


def run():
    begin = time.perf_counter()
    snapshot = archive.inputs()
    if archive.PLAN.read_bytes() != (archive.ROOT / archive.PLAN.name).read_bytes():
        raise ValueError("registration mismatch")
    identifier, inputs = identity()
    folder = archive.ROOT / "runs" / identifier / datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
    folder.mkdir(parents=True)
    print(folder, flush=True)
    persist(folder / "inputs.json", encode(inputs))
    oi = market_interest(snapshot)
    ref = candles(snapshot, "BTCUSDT").close
    all_samples = {}
    for symbol in archive.SYMBOLS:
        bars = candles(snapshot, symbol)
        all_samples[symbol] = prepare(snapshot, symbol, bars, ref, oi)
    volumes = {s: sample.daily_volume for s, sample in all_samples.items()}
    universe = [s for s, volume in volumes.items() if volume >= 20_000_000]
    persist(folder / "pool.json", encode({"pre_period_volumes": volumes, "universe": universe}))
    engine, error = None, None
    try:
        engine = make_engine(folder, identifier, universe)
    except Exception as exc:
        error = type(exc).__name__
        (folder / "model_errors.log").write_text(traceback.format_exc())
    receipts = []
    by_symbol = {s: [] for s in universe}
    for cutoff in pd.date_range(EVALUATE, periods=12, freq="MS"):
        for rank, symbol in enumerate(universe):
            scored, receipt = score_month(engine, all_samples[symbol], cutoff, rank, folder, error)
            by_symbol[symbol].append(scored)
            receipts.append(receipt)
            evidence = {
                "receipt": receipt, "simulation": True,
                "scores": json.loads(scored.to_json(orient="records", date_format="iso", double_precision=15)),
            }
            persist(folder / f"{symbol}-{cutoff:%Y-%m}.json", encode(evidence))
        print(cutoff, "models", sum("model" in r for r in receipts),
              "errors", sum("error" in r for r in receipts), flush=True)
    totals = {(route, side): np.zeros(len(OOS)) for route in ROUTES for side in SIDES}
    ledger = pd.concat([
        portfolio(all_samples[s], pd.concat(chunks), totals) for s, chunks in by_symbol.items()
    ], ignore_index=True)
    persist(folder / "opportunities.csv", ledger.to_csv(index=False).encode())
    np.savez_compressed(folder / "returns.npz", **{f"{r}_{d}": v for (r, d), v in totals.items()})
    report = {
        "scope": "historical replay only", "identifier": identifier,
        "model_count": sum("model" in r for r in receipts),
        "model_errors": sum("error" in r for r in receipts),
        "model_skips": sum("insufficient" in r for r in receipts),
        "universe_size": len(universe), "oi_coverage": float(oi.notna().mean()),
        "summary": summary(totals, ledger), "elapsed_s": time.perf_counter() - begin,
    }
    persist(folder / "result.json", encode(report))
    persist(folder / "研究回放.md", render(report).encode())
    print(encode(report).decode())


if __name__ == "__main__":
    run()
