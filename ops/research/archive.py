"""Freeze public UM archives locally. Never contact a private or trading endpoint."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from hashlib import sha256
import http.client
import io
import json
from pathlib import Path
import ssl
import threading
import time
import zipfile

ROOT = Path.home() / "Library/Application Support/mingshan-quant/research"
PLAN = Path(__file__).with_name("R001.md")
COINS = ("BTC ETH BNB SOL XRP DOGE ADA AVAX LINK DOT BCH LTC NEAR APT SUI "
         "FIL ETC TRX UNI ATOM WIF ARB OP INJ SEI AAVE RUNE TON 1000PEPE 1000SHIB").split()
SYMBOLS = tuple(c + "USDT" for c in COINS)
MONTHS = ["2024-11", "2024-12"] + [f"2025-{month:02d}" for month in range(1, 13)]
START = date(2024, 11, 1)
DAYS = [START + timedelta(days=i) for i in range((date(2026, 1, 1) - START).days)]
PUBLIC = "data.binance.vision"
_thread = threading.local()
_stop = threading.Event()


def key(kind: str, symbol: str, period: str) -> str:
    if kind == "metrics":
        return f"daily/{kind}/{symbol}/{symbol}-metrics-{period}.zip"
    if kind == "fundingRate":
        return f"monthly/{kind}/{symbol}/{symbol}-fundingRate-{period}.zip"
    if kind not in ("klines", "markPriceKlines"):
        raise ValueError(kind)
    return f"monthly/{kind}/{symbol}/15m/{symbol}-15m-{period}.zip"


def keys():
    for symbol in SYMBOLS:
        for period in MONTHS:
            for kind in ("klines", "fundingRate", "markPriceKlines"):
                yield key(kind, symbol, period)
    for day in DAYS:
        yield key("metrics", "BTCUSDT", day.isoformat())


def fetch(name: str) -> bytes:
    import certifi

    for attempt in range(3):
        if _stop.is_set():
            raise RuntimeError("archive reader stopped")
        if not hasattr(_thread, "conn"):
            context = ssl.create_default_context(cafile=certifi.where())
            _thread.conn = http.client.HTTPSConnection(PUBLIC, timeout=30, context=context)
        try:
            _thread.conn.request("GET", "/data/futures/um/" + name)
            response = _thread.conn.getresponse()
            content = response.read(4_000_001)
            if response.status == 200 and len(content) <= 4_000_000:
                return content
            if response.status not in (500, 502, 503, 504):
                _stop.set()
                raise RuntimeError(f"{name} response {response.status}, stop")
        except (http.client.HTTPException, TimeoutError, ConnectionError):
            _thread.conn.close()
        time.sleep(2**attempt)
    _stop.set()
    raise RuntimeError(f"No archive for {name}")


def checked(name: str, payload: bytes, digest: str) -> bytes:
    if sha256(payload).hexdigest() != digest:
        raise ValueError(f"checksum mismatch {name}")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        if archive.namelist() != [Path(name).stem + ".csv"]:
            raise ValueError("unexpected file list")
        info = archive.infolist()[0]
        if info.file_size > 16_000_000:
            raise ValueError("invalid archive size")
        return archive.read(info)


def save(name: str) -> tuple[str, str]:
    path = ROOT / "source" / name
    path.parent.mkdir(exist_ok=True, parents=True)
    sidecar = path.with_suffix(".zip.CHECKSUM")
    record = sidecar.read_bytes() if sidecar.exists() else fetch(name + ".CHECKSUM")
    digest, filename = record.decode("ascii").split()
    if filename != path.name:
        raise ValueError(f"wrong archive: {filename}")
    payload = path.read_bytes() if path.exists() else fetch(name)
    checked(name, payload, digest)
    for target, content in ((path, payload), (sidecar, record)):
        if not target.exists():
            tmp = target.with_suffix(target.suffix + ".tmp")
            tmp.write_bytes(content)
            tmp.replace(target)
    return name, digest


def inputs():
    manifest = json.loads((ROOT / "snapshot.json").read_bytes())
    if set(manifest) != set(keys()):
        raise ValueError("incomplete snapshot")
    return manifest


def csv(manifest, name: str):
    return io.BytesIO(checked(name, (ROOT / "source" / name).read_bytes(), manifest[name]))


def main():
    ROOT.mkdir(parents=True, exist_ok=True)
    pin = ROOT / PLAN.name
    if not pin.exists():
        pin.write_bytes(PLAN.read_bytes())
    if pin.read_bytes() != PLAN.read_bytes():
        raise ValueError("registered plan changed")
    records = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for i, (name, digest) in enumerate(pool.map(save, keys()), 1):
            records[name] = digest
            if i % 50 == 0:
                print(i, name, flush=True)
    dest = ROOT / "snapshot.json"
    raw = json.dumps(records, sort_keys=True, indent=1).encode()
    if dest.exists() and dest.read_bytes() != raw:
        raise ValueError("archive snapshot changed")
    if not dest.exists():
        dest.write_bytes(raw)
    print(len(records), sha256(raw).hexdigest())


if __name__ == "__main__":
    main()
