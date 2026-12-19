"""离线测量 FreqAI 历史预测整份读写。仅加载本次在临时目录中创建的合成历史。"""

from argparse import ArgumentParser
from hashlib import file_digest
import json
from multiprocessing import get_context
from pathlib import Path
import resource
import sys
import tempfile
from time import perf_counter


def _peak_bytes():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return int(rss) * (1 if sys.platform == "darwin" else 1024)


def _frame(pair, start, end):
    import numpy as np
    import pandas as pd

    indices = np.arange(start, end)
    value = (indices % 37 - 18 + pair) / 10000
    return pd.DataFrame({
        "date_pred": pd.to_datetime(indices * 900, unit="s", utc=True),
        "do_predict": np.ones(len(indices), dtype=np.int8),
        "&-return": value,
        "&-return_mean": value * 0.1,
        "&-return_std": np.full(len(indices), 0.002),
        "high": 10.2 + value, "low": 9.8 + value, "close": 10 + value,
    })


def _read(folder, pairs, rows, connection):
    from freqtrade.freqai.data_drawer import FreqaiDataDrawer

    started = perf_counter()
    archive = FreqaiDataDrawer(folder, {"freqai": {}})
    loaded = perf_counter() - started
    peak = _peak_bytes()
    if len(archive.historic_predictions) != pairs or not all(
            archive.historic_predictions[f"SIM{n}/USDT:USDT"].equals(_frame(n, 0, rows))
            for n in range(pairs)):
        raise ValueError("读回历史与已追加行不一致")
    connection.send({"load_seconds": loaded, "read_peak_bytes": peak})
    connection.close()


def _digest(path):
    with path.open("rb") as f:
        return file_digest(f, "sha256").digest()


def measure(pairs, sizes):
    """sizes 为每合约累计 15 分钟记录数。计时针对历史存取器，未启动交易进程。"""
    import pandas as pd
    from freqtrade import __version__
    from freqtrade.freqai.data_drawer import FreqaiDataDrawer

    if pairs < 1 or not sizes or min(sizes) < 1 or sorted(set(sizes)) != list(sizes):
        raise ValueError("需要合约数量与严格递增的累计样本数")
    ctx = get_context("spawn")
    reports = []
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        drawer = FreqaiDataDrawer(folder, {"freqai": {}})
        start = 0
        for end in sizes:
            for n in range(pairs):
                pair = f"SIM{n}/USDT:USDT"
                part = _frame(n, start, end)
                if start:
                    part = pd.concat([drawer.historic_predictions[pair], part], ignore_index=True)
                drawer.historic_predictions[pair] = part
            started = perf_counter()
            drawer.save_historic_predictions_to_disk()
            saved = perf_counter() - started
            primary = drawer.historic_predictions_path
            backup = drawer.historic_predictions_bkp_path
            if _digest(primary) != _digest(backup):
                raise ValueError("预测备份不一致")
            reader, writer = ctx.Pipe(duplex=False)
            child = ctx.Process(target=_read, args=(folder, pairs, end, writer))
            started = perf_counter()
            child.start()
            writer.close()
            with reader:
                child.join()
                if child.exitcode or not reader.poll():
                    raise RuntimeError("新进程未能还原历史")
                elapsed = perf_counter() - started
                report = reader.recv()
            child.close()
            reports.append({
                "pairs": pairs, "rows_per_pair": end,
                "primary_bytes": primary.stat().st_size, "backup_bytes": backup.stat().st_size,
                "save_seconds": saved, "write_peak_bytes": _peak_bytes(),
                "spawn_load_compare_exit_seconds": elapsed, **report,
            })
            start = end
    return {"source": "synthetic", "freqtrade": __version__, "runs": reports}


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("--pairs", type=int, required=True)
    parser.add_argument("--rows", nargs="+", type=int, required=True)
    options = parser.parse_args()
    print(json.dumps(measure(options.pairs, options.rows), sort_keys=True))
