"""只读本次启动核准的公开月榜。取不到资料时仅使新报价不可用。"""
import json
import re
from hashlib import sha256
from time import time_ns
from uuid import uuid4

import pandas as pd
from ops.risk.nav import encode, replace_file


def begin_months(parent):
    try:
        root = parent / "public-months"
        root.mkdir(exist_ok=True)
        token = uuid4().hex
        replace_file(root / "request.json", encode([token, time_ns() // 1000000]))
        return token
    except Exception:
        return None


def published_months(hour, parent, token):
    try:
        if not token or not re.fullmatch("[a-f0-9]{32}", token) or type(hour) is not int or hour % 3600000:
            return {}
        root = parent / "public-months"
        request, status = root / "request.json", root / (token + ".json")
        initial = request.read_bytes()
        key, start = json.loads(initial)
        head = status.read_bytes()
        run, issued, seal = json.loads(head)
        if key != token or not re.fullmatch("[a-f0-9]{32}", run):
            return {}
        path = root / token / run
        proof = (path / "proof.json").read_bytes()
        if sha256(proof).hexdigest() != seal:
            return {}
        info = json.loads(proof)
        ready = pd.Timestamp(info["ready"])
        at = pd.Timestamp(hour, unit="ms", tz="UTC")
        end = at.normalize().replace(day=1)
        now = time_ns() // 1000000
        if not (start <= issued <= ready.value // 1000000 <= now and hour <= now < hour+3600000
                and end <= ready and info["request"] == [key, start] and info["run"] == run):
            return {}
        result = {}
        for _ in info["sources"]:
            end -= pd.offsets.MonthBegin()
            month = end.strftime("%Y-%m")
            digest, seen, check = info["sources"][month]
            raw = (path / (month+".json")).read_bytes()
            if not (pd.Timestamp(seen) <= ready and re.fullmatch("[0-9a-f]{64}", digest)
                    and sha256(raw).hexdigest() == check):
                return {}
            result[month] = json.loads(raw)
        if initial == request.read_bytes() and head == status.read_bytes() and now <= time_ns() // 1000000 < hour+3600000:
            return result
    except Exception:
        pass
    return {}


def receive(parent, request, message):
    """独立进程只认受信通道的本轮回复，核完再原子交给策略。"""
    from pathlib import Path
    from tempfile import TemporaryDirectory
    root = parent / "public-months"
    key, start = json.loads(request)
    status, proof, months = json.loads(message)
    run, issued, seal = status
    if not (re.fullmatch("[0-9a-f]{32}", key) and re.fullmatch("[0-9a-f]{32}", run)
            and type(issued) is int and type(start) is int and proof["request"] == [key, start]
            and months and months.keys() == proof["sources"].keys()
            and all(re.fullmatch("[0-9]{4}-[0-9]{2}", k) for k in months)
            and (root / "request.json").read_bytes() == request):
        return False
    with TemporaryDirectory(dir=root) as tmp:
        stage = Path(tmp)
        test = stage / "public-months"
        path = test / key / run
        path.mkdir(parents=True)
        replace_file(test / "request.json", request)
        replace_file(test / (key + ".json"), encode(status))
        replace_file(path / "proof.json", encode(proof))
        for month, data in months.items():
            replace_file(path / (month + ".json"), encode(data))
        hour = time_ns() // 3600000000000 * 3600000
        if not published_months(hour, stage, key):
            return False
        (root / key).mkdir(exist_ok=True)
        path.rename(root / key / run)
        if (root / "request.json").read_bytes() != request:
            return False
        replace_file(root / (key + ".json"), encode(status))
        return True


def listen(parent):
    import sys
    from time import sleep
    root = parent / "public-months"
    previous = None
    while True:
        try:
            request = (root / "request.json").read_bytes()
            key, start = json.loads(request)
            if request == previous or not re.fullmatch("[0-9a-f]{32}", key) or type(start) is not int:
                sleep(.25)
                continue
            replace_file(root / (key + ".json"), b"null")
        except (OSError, ValueError, TypeError):
            sleep(.25)
            continue
        previous = request
        sys.stdout.buffer.write(encode([key, start]) + b"\n")
        sys.stdout.buffer.flush()
        message = sys.stdin.buffer.readline()
        if not message:
            return
        try:
            receive(parent, request, message)
        except (OSError, ValueError, TypeError, LookupError):
            pass


if __name__ == "__main__":
    from pathlib import Path
    listen(Path("user_data"))
