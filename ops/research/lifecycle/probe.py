"""Offline lifecycle of the two frozen R001 model batches, in distinct processes."""

from __future__ import annotations

from datetime import UTC, datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
import tempfile
from time import monotonic_ns

from ops.research.archive import ROOT, SYMBOLS


IDENTIFIER = "r001-d89a87619c3fe3012194541e"
SOURCE = ROOT / "runs" / IDENTIFIER / "20261219T101309.302376Z"
PIN = "89d99fb579e28c342a4e2b61896caa7e281debd79d6c43641b0ceee3808d28ad"
BATCHES = {"2025-01": (1735689600, 2407), "2025-02": (1738368000, 2067)}
STAGES = (("initial", "2025-01"), ("next", "2025-02"), ("rollback", "2025-01"))


def _manifest(base, copy_to=None):
    names = ["pool.json", "inputs.json", "opportunities.csv"]
    for month, (timestamp, _) in BATCHES.items():
        for symbol in SYMBOLS:
            names.append(f"{symbol}-{month}.json")
            tag = symbol.removesuffix("USDT")
            prefix = f"models/{IDENTIFIER}/sub-train-{tag}_{timestamp}/cb_{tag.lower()}_{timestamp}"
            names.extend(prefix + suffix for suffix in
                         ("_feature_pipeline.pkl", "_label_pipeline.pkl", "_metadata.json", "_model.joblib"))
    records = {}
    for name in names:
        source = base / name
        if source.is_symlink() or not source.resolve().is_relative_to(base.resolve()):
            raise ValueError("invalid model path")
        raw = source.read_bytes()
        records[name] = sha256(raw).hexdigest()
        if copy_to is not None:
            dest = copy_to / name
            dest.parent.mkdir(exist_ok=True, parents=True)
            with dest.open("xb") as stream:
                stream.write(raw)
    if sha256(json.dumps(records, sort_keys=True).encode()).hexdigest() != PIN:
        raise ValueError("unrecognized R001 batch, refusing deserialization")
    return records


def _offline(event, args):
    if event in ("socket.connect", "socket.bind", "socket.sendto", "socket.getaddrinfo"):
        raise PermissionError("network disabled in offline drill")


def _worker(stage, month):
    sys.addaudithook(_offline)
    if stage.parent.parent != ROOT.resolve() or not stage.parent.name.startswith("lifecycle-"):
        raise ValueError("not an isolated drill")
    _manifest(stage)
    import freqtrade
    import lightgbm
    import numpy as np
    import pandas as pd
    from freqtrade.freqai.data_kitchen import FreqaiDataKitchen
    from ops.research import market, model

    expected = json.loads((stage / "inputs.json").read_bytes())["runtime"]
    if (freqtrade.__version__, lightgbm.__version__) != (expected["freqtrade"], expected["lightgbm"]):
        raise RuntimeError("model runtime changed")
    pool = json.loads((stage / "pool.json").read_bytes())["universe"]
    if tuple(pool) != SYMBOLS:
        raise ValueError("unexpected pool")
    engine = model.make_engine(stage, IDENTIFIER, pool)
    timestamp, expected_rows = BATCHES[month]
    digest, total, errors = sha256(), 0, []
    fields = ["symbol", "date", "score", "threshold", "model_status", "model", *market.FEATURES]
    reference = pd.read_csv(stage / "opportunities.csv", usecols=fields, float_precision="round_trip")
    reference = reference[reference.date.str.startswith(month) &
                          reference.model_status.isin(["pass", "reject"])]
    for symbol in pool:
        name = model.pair(symbol)
        dk = FreqaiDataKitchen(engine.config, live=False, pair=name)
        dk.set_new_model_names(name, timestamp)
        engine.dd.set_pair_dict_info({"pair": name})
        engine.dd.pair_dict[name].update(model_filename=dk.model_filename,
                                         trained_timestamp=timestamp, data_path=str(dk.data_path))
        record = json.loads((stage / f"{symbol}-{month}.json").read_bytes())
        if record["receipt"]["model"] != dk.model_filename:
            raise ValueError("unexpected model")
        engine.model = engine.dd.load_data(name, dk)
        frame = reference[reference.symbol == symbol].copy().reset_index(drop=True)
        frame["date"] = pd.to_datetime(frame.date, utc=True)
        scores, flags = engine.predict(frame[["date", *market.FEATURES]], dk)
        predicted = scores[market.LABEL].to_numpy()
        residual = np.abs(predicted - frame.score.to_numpy())
        passed = predicted > frame.threshold.to_numpy()
        if (not len(frame) or not (flags == 1).all() or not (residual <= 1e-12).all()
                or not np.array_equal(passed, frame.model.to_numpy())):
            raise ValueError(f"prediction or decision mismatch: {symbol} max={residual.max()}")
        total += len(frame)
        errors.append(float(residual.max()))
        digest.update(dk.model_filename.encode())
        digest.update(predicted.astype("<f8").tobytes())
        digest.update(passed.tobytes())
    if total != expected_rows or len(engine.dd.model_dictionary) != len(SYMBOLS):
        raise ValueError("incomplete predictive verification")
    print(json.dumps(dict(state="ready", pid=os.getpid(), month=month, rows=total,
                          models=len(pool), digest=digest.hexdigest(), max_abs_error=max(errors),
                          freqtrade=freqtrade.__version__, lightgbm=lightgbm.__version__)), flush=True)
    if sys.stdin.readline() != "stop\n":
        raise ValueError("invalid shutdown command")
    engine.shutdown()
    print(json.dumps(dict(state="stopped", pid=os.getpid())), flush=True)


def _measure(stage, month):
    command = [sys.executable, "-B", "-m", "ops.research.lifecycle.probe", str(stage), month]
    with (stage / "engine.log").open("xb") as log:
        start = monotonic_ns()
        with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log,
                              text=True, cwd=Path(__file__).resolve().parents[3]) as process:
            line = process.stdout.readline()
            if not line:
                raise RuntimeError(f"worker failed, see {stage}/engine.log")
            ready = json.loads(line)
            ready_ns = monotonic_ns()
            stop = monotonic_ns()
            out, _ = process.communicate("stop\n")
            end = monotonic_ns()
            if (process.returncode != 0 or ready["pid"] != process.pid
                    or ready["state"] != "ready" or ready["month"] != month
                    or json.loads(out) != {"state": "stopped", "pid": process.pid}):
                raise ValueError("invalid child receipt")
    return dict(**ready, start_ns=start, ready_ns=ready_ns, stop_ns=stop, end_ns=end,
                start_s=(ready_ns-start)/1e9, stop_s=(end-stop)/1e9, exit_code=process.returncode)


def verify_cycle(records):
    if [item["month"] for item in records] != [month for _, month in STAGES]:
        raise ValueError("unexpected model sequence")
    if len({item["pid"] for item in records}) != len(STAGES):
        raise ValueError("independent processes required")
    for item in records:
        if (item["exit_code"] != 0 or item["rows"] != BATCHES[item["month"]][1]
                or item["models"] != len(SYMBOLS) or not 0 <= item["max_abs_error"] <= 1e-12
                or not item["start_ns"] < item["ready_ns"] <= item["stop_ns"] < item["end_ns"]):
            raise ValueError("invalid measurement")
    if any(a["end_ns"] > b["start_ns"] for a, b in zip(records, records[1:])):
        raise ValueError("process overlap")
    if records[0]["digest"] != records[2]["digest"] or records[0]["digest"] == records[1]["digest"]:
        raise ValueError("failed rollback verification")
    return (records[2]["ready_ns"] - records[1]["stop_ns"]) / 1e9


def main():
    sys.addaudithook(_offline)
    folder = Path(tempfile.mkdtemp(prefix="lifecycle-", dir=ROOT))
    print(folder, flush=True)
    original = _manifest(SOURCE)
    (folder / "files.json").write_text(json.dumps(original, sort_keys=True, indent=2))
    cycles = []
    for index in range(3):
        stages = [folder / f"{index+1}-{name}" for name, _ in STAGES]
        for stage in stages:
            stage.mkdir()
            _manifest(SOURCE, stage)
        rows = [_measure(stage, month) for stage, (_, month) in zip(stages, STAGES, strict=True)]
        cycle = {"rollback_s": verify_cycle(rows), "workers": rows}
        (folder / f"cycle-{index+1}.json").write_text(json.dumps(cycle, indent=2))
        cycles.append(cycle)
    if _manifest(SOURCE) != original:
        raise RuntimeError("original evidence changed")
    timings = {
        "start_s": [row["start_s"] for cycle in cycles for row in cycle["workers"]],
        "stop_s": [row["stop_s"] for cycle in cycles for row in cycle["workers"]],
        "rollback_s": [cycle["rollback_s"] for cycle in cycles],
    }
    report = {
        "scope": "Offline FreqAI model processes only. No trading service, exchange or retraining.",
        "utc": datetime.now(UTC).isoformat(), "manifest": PIN, "source_unchanged": True,
        "probe_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "seconds": {key: dict(count=len(times), minimum=min(times), median=median(times),
                              maximum=max(times)) for key, times in timings.items()},
    }
    (folder / "report.json").write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    elif len(sys.argv) == 3 and sys.argv[2] in BATCHES:
        _worker(Path(sys.argv[1]).resolve(strict=True), sys.argv[2])
    else:
        raise SystemExit("python -m ops.research.lifecycle.probe")
