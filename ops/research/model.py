"""R001 offline, per-pair FreqAI trainer. Labels never enter predict()."""

from __future__ import annotations

from datetime import UTC, datetime
from math import isfinite
from pathlib import Path
import time
import traceback

import numpy as np
import pandas as pd

from .market import FEATURES, LABEL, STEP


def pair(symbol):
    return symbol.removesuffix("USDT") + "/USDT:USDT"


def make_engine(folder: Path, identifier: str, universe: list[str]):
    from freqtrade.freqai.prediction_models.LightGBMRegressor import LightGBMRegressor

    config = {
        "user_data_dir": folder,
        "config_files": [folder / "inputs.json"],
        "timerange": "20250101-20260101",
        "timeframe": "15m",
        "trading_mode": "futures",
        "margin_mode": "isolated",
        "dry_run": True,
        "exchange": {"name": "binance", "pair_whitelist": [pair(s) for s in universe]},
        "freqai": {
            "identifier": identifier,
            "train_period_days": 60,  # FreqAI's default splitting is unused. See split().
            "backtest_period_days": 30,
            "expiration_hours": 744,
            "activate_tensorboard": False,
            "data_kitchen_thread_count": 1,
            "feature_parameters": {"shuffle_after_split": False},
            "data_split_parameters": {"test_size": 0, "shuffle": False},
            "model_training_parameters": {
                "n_estimators": 40, "learning_rate": 0.05,
                "num_leaves": 7, "min_child_samples": 10,
                "random_state": 17, "n_jobs": 1, "verbosity": -1,
                "deterministic": True, "force_col_wise": True,
            },
        },
    }
    engine = LightGBMRegressor(config)
    engine.live = False
    return engine


def split(events, cutoff):
    previous = cutoff - pd.DateOffset(months=2)
    until = cutoff + pd.DateOffset(months=1)
    train = events.loc[(events.date >= previous) & (events.exit < cutoff)]
    test = events.loc[(events.date >= cutoff) & (events.date < until)]
    return train[["date", *FEATURES, LABEL]], test[["date", *FEATURES]]


def decision(score, threshold, do_predict, predicted_for, now, ready, expires):
    """Used only to assign historic model-path observations."""
    try:
        if not (predicted_for == now and ready <= now < expires):
            return "unavailable"
        if do_predict != 1 or not (isfinite(score) and isfinite(threshold)):
            return "invalid"
        return "pass" if score > threshold else "reject"
    except (TypeError, ValueError, ArithmeticError):
        return "invalid"


def _fit(engine, symbol, cutoff, complete, test):
    from freqtrade.freqai.data_kitchen import FreqaiDataKitchen

    name = pair(symbol)
    timestamp = int(cutoff.timestamp())
    engine.dd.set_pair_dict_info({"pair": name})
    dk = FreqaiDataKitchen(engine.config, live=False, pair=name)
    dk.set_new_model_names(name, timestamp)
    dk.find_features(complete)
    dk.find_labels(complete)
    start = time.perf_counter()
    engine.model = engine.train(complete, name, dk)
    trained = time.perf_counter() - start
    engine.dd.pair_dict[name]["trained_timestamp"] = timestamp
    engine.dd.save_data(engine.model, name, dk)
    start = time.perf_counter()
    scores, train_flags = engine.predict(complete[["date", *FEATURES]], dk)
    calibration = scores[LABEL].where(train_flags == 1)
    thresholds = calibration.groupby(complete["%-side"]).median()
    counts = calibration.groupby(complete["%-side"]).count()
    predicted, flags = engine.predict(test.reset_index(drop=True), dk)
    if not (len(predicted) == len(flags) == len(test)):
        raise ValueError("unaligned predictions")
    timing = {
        "model": dk.model_filename,
        "train_s": trained,
        "predict_and_calibrate_s": time.perf_counter() - start,
    }
    return predicted[LABEL].to_numpy(), flags, thresholds.where(counts >= 10), timing


def score_month(engine, sample, cutoff, rank, folder, error=None):
    train, test = split(sample.events, cutoff)
    ready = cutoff + (rank + 1) * STEP
    expires = cutoff + pd.DateOffset(months=1)
    scored = test.copy()
    scored["cutoff_utc"] = cutoff
    scored["sim_ready_utc"] = ready
    scored["expires_utc"] = expires
    scored["simple_threshold"] = test["%-side"].map(
        train.groupby("%-side")["%-relative"].median()
    )
    scored["simple"] = test["%-relative"] > scored["simple_threshold"]
    scored["score"], scored["threshold"], scored["do_predict"] = np.nan, np.nan, 0
    complete = train.replace([np.inf, -np.inf], np.nan).dropna().reset_index(drop=True)
    receipt = {
        "symbol": sample.symbol, "cutoff_utc": cutoff.isoformat(), "n_train": len(complete),
        "n_test": len(test), "started_utc": datetime.now(UTC).isoformat(),
    }
    if engine is None:
        receipt["error"] = error or "no model"
    elif len(complete) < 40 or test.empty:
        receipt["insufficient"] = True
    else:
        try:
            pred, flags, threshold, timing = _fit(engine, sample.symbol, cutoff, complete, test)
            scored["score"] = pred
            scored["threshold"] = test["%-side"].map(threshold)
            # Do not admit zero-filled FreqAI predictions on missing features.
            scored["do_predict"] = np.where(np.isfinite(test[FEATURES]).all(axis=1), flags, 0)
            receipt.update(timing)
        except Exception as exc:
            receipt["error"] = type(exc).__name__
            with (folder / "model_errors.log").open("a") as stream:
                traceback.print_exc(file=stream)
    if "error" in receipt:
        scored["do_predict"] = 0
    receipt["finished_utc"] = datetime.now(UTC).isoformat()
    scored["predicted_for"] = test["date"].where(scored["score"].notna())
    scored["model_status"] = [
        decision(score, threshold, flag, predicted_for, now, ready, expires)
        for score, threshold, flag, predicted_for, now in
        scored[["score", "threshold", "do_predict", "predicted_for", "date"]].itertuples(
            index=False, name=None)
    ]
    scored["model"] = scored["model_status"] == "pass"
    scored["rule"] = True
    return scored, receipt
