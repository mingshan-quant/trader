"""Offline process-death drill on two BTC training windows, without any exchange client."""

from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
from time import perf_counter


def _work(folder, phase):
    import numpy as np
    import pandas as pd
    from freqtrade.enums import RunMode
    from freqtrade.exceptions import OperationalException
    from freqtrade.freqai.data_kitchen import FreqaiDataKitchen

    from user_data.strategies.R001Research import R001Research
    from . import archive, market, model, replay

    identifier, inputs = replay.identity()
    symbol = "BTCUSDT"
    name = model.pair(symbol)
    if phase == "train":
        replay.persist(folder / "inputs.json", replay.encode(inputs))
    engine = model.make_engine(folder, identifier + "-btc-drill", [symbol])
    if phase == "train":
        snapshot = archive.inputs()
        bars = market.candles(snapshot, symbol)
        config = dict(engine.config, runmode=RunMode.BACKTEST)
        strategy = R001Research(config)
        try:
            R001Research(dict(config, runmode=RunMode.LIVE, dry_run=False))
        except OperationalException:
            pass
        else:
            raise AssertionError("non-backtest accepted")
        frame = strategy.populate_indicators(bars.copy(), {})
        signaled = strategy.populate_entry_trend(frame, {})
        sample = market.prepare(snapshot, symbol, bars, bars.close, market.market_interest(snapshot))
        actual = signaled.index[(signaled.enter_short | signaled.enter_long) == 1] + market.STEP
        qualifying = actual[actual + market.HOLD * market.STEP <= market.WINDOW[-1]]
        if not qualifying.equals(pd.DatetimeIndex(sample.events.date)):
            raise AssertionError("adapter changed opportunities")
        records = []
        for cutoff in pd.date_range(market.EVALUATE, periods=2, freq="MS"):
            scored, receipt = model.score_month(engine, sample, cutoff, 0, folder)
            valid = scored[scored.model_status.isin(["pass", "reject"])]
            if "model" not in receipt or valid.empty:
                raise RuntimeError(f"no model: {receipt}")
            records.append({
                "receipt": receipt,
                "decisions": json.loads(valid.to_json(orient="records", date_format="iso",
                                                       double_precision=15)),
            })
        replay.persist(folder / "checkpoint.json", replay.encode(records))
        print(perf_counter(), flush=True)
        # Only this dedicated child process, after its entire offline workload has ended.
        os.kill(os.getpid(), signal.SIGKILL)
    records = json.loads((folder / "checkpoint.json").read_text())
    reloaded = []
    for record in reversed(records):
        start = perf_counter()
        cutoff = pd.Timestamp(record["receipt"]["cutoff_utc"])
        dk = FreqaiDataKitchen(engine.config, live=False, pair=name)
        dk.set_new_model_names(name, int(cutoff.timestamp()))
        engine.model = engine.dd.load_data(name, dk)
        rows = pd.DataFrame(record["decisions"])
        rows["date"] = pd.to_datetime(rows.date, utc=True)
        cases = rows[["date", *market.FEATURES]]
        predictions, flags = engine.predict(cases, dk)
        single, single_flag = engine.predict(cases.iloc[:1], dk)
        if (not np.allclose(predictions[market.LABEL], rows.score, atol=1e-12, rtol=0)
                or not np.isclose(single.iloc[0, 0], rows.score.iloc[0], atol=1e-12, rtol=0)
                or not (flags == 1).all() or single_flag[0] != 1):
            raise AssertionError(f"failed prediction replay at {cutoff}")
        reloaded.append({"model": dk.model_filename, "rows": len(rows),
                         "reload_and_predict_s": perf_counter() - start})
    replay.persist(folder / "restored.json", replay.encode(reloaded))


def main():
    from .archive import ROOT
    from .replay import encode, persist

    folder = Path(tempfile.mkdtemp(prefix="drill-", dir=ROOT))
    print(folder, flush=True)
    command = [sys.executable, "-m", "ops.research.drill"]
    terminated = subprocess.run([*command, "train", str(folder)], text=True, stdout=subprocess.PIPE)
    if terminated.returncode != -signal.SIGKILL:
        raise RuntimeError("offline drill did not reach its SIGKILL checkpoint")
    stop = perf_counter() - float(terminated.stdout.strip().splitlines()[-1])
    start = perf_counter()
    subprocess.run([*command, "recover", str(folder)], check=True)
    report = {
        "forced_stop_s": stop,
        "new_interpreter_recover_verify_rollback_exit_s": perf_counter() - start,
        "restored": json.loads((folder / "restored.json").read_text()),
    }
    persist(folder / "report.json", encode(report))
    print(encode(report).decode())


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    elif len(sys.argv) == 3 and sys.argv[1] in ("train", "recover"):
        from .archive import ROOT

        directory = Path(sys.argv[2]).resolve(strict=True)
        if directory.parent != ROOT.resolve() or not directory.name.startswith("drill-"):
            raise ValueError("unexpected drill directory")
        _work(directory, sys.argv[1])
    else:
        raise SystemExit("Run python -m ops.research.drill")
