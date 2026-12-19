"""R003 仅统计两个月已归档的结算事件。没有价格、收益或交易入口。"""

import csv
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
import io
import json
from math import ceil
from pathlib import Path
from statistics import NormalDist

from ops.research import archive


REGISTERED = "ef5090772f0b6e25aea2e1d1be5f40ff654547b1e55073e2ebe7fecdd6d47a9f"
MONTHS = ("2024-11", "2024-12")
EPOCH = date(1970, 1, 1)
START = date(2024, 11, 1)
END = date(2024, 12, 31)
PILOT_DAYS = (END - START).days - 1
MAX_DAYS = (date(2028, 12, 30) - date(2027, 1, 2)).days + 1
HOUR_MS = 3_600_000
COST = Decimal("0.0032")
FIELDS = ["calc_time", "funding_interval_hours", "last_funding_rate"]


def threshold():
    normal = NormalDist()
    z = normal.inv_cdf(1 - .05 / (3 * 4 * 2))
    return ceil(((z + normal.inv_cdf(.8)) / .2) ** 2)


def event_days(rows):
    """单合约按时间读取两月全部结算，保留有首次跨越的决策日。"""
    first = (START - EPOCH).days * 24
    stop = (END - EPOCH).days * 24 + 24
    previous = None
    days = set()
    for timestamp, interval, value in rows:
        hour, delay = divmod(int(timestamp), HOUR_MS)
        hours, rate = int(interval), Decimal(value)
        if (not first <= hour < stop or delay >= HOUR_MS // 4
                or hours <= 0 or not rate.is_finite()):
            raise ValueError("资金费记录时间、间隔或费率异常")
        if previous is None:
            if hour != first:
                raise ValueError("缺首个结算")
        else:
            last_hour, last_hours, last_rate = previous
            if hour - last_hour != hours:
                raise ValueError("结算缺失、重复或间隔不符")
            day = EPOCH + timedelta(days=hour // 24)
            if (START < day < END and hour % 8 == 0 and hours == last_hours == 8
                    and last_rate < COST <= rate):
                days.add(day)
        previous = hour, hours, rate
    if previous is None or previous[0] + previous[1] < stop:
        raise ValueError("缺末段结算")
    return days


def summary(by_symbol):
    active = len(set().union(*by_symbol))
    projected = MAX_DAYS * active // PILOT_DAYS
    missing = max(0, threshold() - projected)
    return {
        "pilot_days": PILOT_DAYS, "active_days": active, "maximum_days": MAX_DAYS,
        "required_per_contrast": threshold(), "projected_before_dependence": projected,
        "missing_before_dependence": missing,
        "status": "供给不足，搁置" if missing else "仅供给达到规划，待独立复核",
    }


def _rows(symbol, digests):
    for month in MONTHS:
        name = archive.key("fundingRate", symbol, month)
        path = archive.ROOT / "source" / name
        digest, filename = path.with_suffix(".zip.CHECKSUM").read_text("ascii").split()
        if filename != path.name:
            raise ValueError("归档文件名不符")
        data = archive.checked(name, path.read_bytes(), digest)
        digests[name] = digest
        reader = csv.reader(io.StringIO(data.decode("ascii")))
        if next(reader, None) != FIELDS:
            raise ValueError("归档列不符")
        for row in reader:
            day = EPOCH + timedelta(days=int(row[0]) // (24 * HOUR_MS))
            if day.isoformat()[:7] != month:
                raise ValueError("归档月份不符")
            yield row


def _encode(data):
    return json.dumps(data, sort_keys=True, ensure_ascii=False, indent=2).encode()


def _pin(path, data):
    if not path.exists():
        with path.open("xb") as stream:
            stream.write(data)
    if path.read_bytes() != data:
        raise ValueError("冻结文件与预期不一致")


def main():
    folder = archive.ROOT / "r003"
    folder.mkdir(mode=0o700, exist_ok=True)
    plan = Path(__file__).with_name("registration.md").read_bytes()
    if sha256(plan).hexdigest() != REGISTERED:
        raise ValueError("R003 预登记发生变化")
    _pin(folder / "registration.md", plan)
    digests = {}
    counts = summary(event_days(_rows(symbol, digests)) for symbol in archive.SYMBOLS)
    if len(digests) != 60 or len(archive.SYMBOLS) != 30:
        raise ValueError("样本清单不完整")
    inputs = _encode(digests)
    snapshot = sha256(inputs).hexdigest()
    _pin(folder / ("inputs-" + snapshot[:16] + ".json"), inputs)
    receipt = _encode({
        **counts, "registration": REGISTERED, "archives": len(digests),
        "source": sha256(Path(__file__).read_bytes()).hexdigest(),
        "archive_reader": sha256(Path(archive.__file__).read_bytes()).hexdigest(),
        "pilot_snapshot": snapshot,
    })
    target = folder / ("pilot-" + sha256(receipt).hexdigest()[:16] + ".json")
    _pin(target, receipt)
    print(target.name)
    print(receipt.decode())


if __name__ == "__main__":
    main()
