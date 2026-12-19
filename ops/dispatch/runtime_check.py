"""仅观察登记运行身份的标准交易入口及版本。观测不证明服务健康或交易许可。"""

from dataclasses import replace
import hashlib
import inspect
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid

from . import Outcome, Receipt
from ops.risk_feed import _request

_PREFIX = "runtime.v1."
_STATES = {"none": "未见标准交易入口", "one": "见到一个标准交易入口", "many": "见到多个标准交易入口"}


def _check(value):
    if not value:
        raise ValueError("运行状态未核准")


def key_for(plan):
    """授权在受保护的本机登记，每次独立观测使用不同的随机标识。"""
    _check(type(plan) is dict and set(plan) == {
        "id", "enabled", "host_verified", "valid_until", "revision", "python", "versions"})
    _check(plan["enabled"] is True and plan["host_verified"] is True
           and type(plan["revision"]) is int and 0 < plan["revision"] < 10**12
           and type(plan["valid_until"]) is int and plan["valid_until"] > time.time()
           and re.fullmatch("[0-9a-f]{32}", plan["id"]))
    path = plan["python"]
    _check(re.fullmatch(r"(?:/[a-zA-Z0-9_.-]+)+/bin/python(?:3(?:\.[0-9]+)?)?", path)
           and str(Path(path)) == path and ".." not in Path(path).parts)
    versions = plan["versions"]
    _check(type(versions) is dict and set(versions) == {"python", "freqtrade", "ccxt", "lightgbm"}
           and all(re.fullmatch(r"[0-9]{1,4}(?:\.[0-9]{1,4}){1,3}", v) for v in versions.values()))
    scope = [plan["id"], path, versions]
    return _PREFIX + hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def _versions():
    """只查解释器和包元数据，不执行包或站点初始化脚本。"""
    import importlib.metadata as metadata
    import sys
    from pathlib import Path
    version = sys.version_info
    base = Path(sys.executable).parent.parent
    library = base / "lib" / f"python{version[0]}.{version[1]}" / "site-packages"
    found = {"python": ".".join(map(str, version[:3]))}
    for dist in metadata.distributions(path=[str(library)]):
        name = dist.metadata["Name"].lower()
        if name in ("freqtrade", "ccxt", "lightgbm"):
            if name in found:
                raise ValueError
            found[name] = dist.version
    return found


def _visible(proc):
    """仅在远端匹配本身份的标准入口，停在子命令，参数和进程号不出机。"""
    found = set()
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            if entry.stat().st_uid != os.getuid():
                continue
            comm = (entry / "comm").read_text().strip()
            if not re.fullmatch(r"freqtrade|python(?:3(?:\.[0-9]+)?)?", comm):
                continue
            with (entry / "cmdline").open("rb", buffering=0) as file:
                def arg():
                    word = bytearray()
                    while len(word) < 4096:
                        b = file.read(1)
                        if not b or b == b"\0":
                            return bytes(word)
                        word.extend(b)
                    raise ValueError

                first = arg()
                if re.fullmatch(rb"python(?:3(?:\.[0-9]+)?)?", os.path.basename(first)):
                    first = arg()
                    if first == b"-m":
                        first = arg()
                if os.path.basename(first) == b"freqtrade" and arg() == b"trade":
                    born = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()[19]
                    found.add((entry.name, int(born)))
        except FileNotFoundError:
            raise ValueError
    return found


def _observe(root, executable, expected, version_code):
    path = Path(executable)
    if not (path.parent.parent / "pyvenv.cfg").is_file():
        raise ValueError
    before = _visible(root)
    version = subprocess.run([executable, "-I", "-B", "-S", "-"], input=version_code.encode(),
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=8)
    if before != _visible(root):
        raise ValueError
    count = ("none", "one", "many")[min(len(before), 2)]
    return count, json.loads(version.stdout) == expected


def program(origin, request):
    """固定远端程序及参数。唯一路径取自核准清单，不接受通用命令或脚本。"""
    plan, key, nonce = request
    _check(key_for(plan) == key and re.fullmatch("[0-9a-f]{32}", origin)
           and re.fullmatch("[0-9a-f]{32}", nonce))
    code = inspect.getsource(_versions) + "\nimport json\nprint(json.dumps(_versions()))"
    return "\n".join((
        "import json, os, re, subprocess", "from pathlib import Path",
        inspect.getsource(_visible), inspect.getsource(_observe),
        f"count, matches = _observe(Path('/proc'), {plan['python']!r}, {plan['versions']!r}, {code!r})",
        f"print(json.dumps(dict(origin={origin!r}, key={key!r}, nonce={nonce!r}, "
        "count=count, matches=matches)))",
    ))


def _read(state, plan, origin, key):
    try:
        _check(key_for(plan) == key and re.fullmatch("[0-9a-f]{32}", origin))
        nonce = uuid.uuid4().hex
        result = _request(state, "runtime-check", origin, (plan, key, nonce))
        _check(type(result) is dict and set(result) == {"origin", "key", "nonce", "count", "matches"}
               and (result["origin"], result["key"], result["nonce"]) == (origin, key, nonce)
               and result["count"] in _STATES and type(result["matches"]) is bool
               and key_for(plan) == key)
        versions = "match" if result["matches"] else "drift"
        proof = f"runtime.{result['count']}.{versions}.{int(time.time())}.{nonce}"
        return Receipt("applied", proof)
    except subprocess.CalledProcessError:
        return Receipt("pending", f"denied.{plan['revision']}")
    except (OSError, KeyError, TypeError, ValueError, RecursionError, subprocess.SubprocessError):
        return Receipt("pending", "unconfirmed")


def _record(ctx, state, plan, event):
    """这里只存无持久副作用的观测。不会写 actions 或替其他动作确认终态。"""
    ctx._check()
    _check(not ctx.pending)
    db = ctx._db
    prior = db.execute("SELECT origin,state,proof FROM runtime_observations WHERE key=?",
                       (event.key,)).fetchone()
    if prior is not None and prior["state"] != "reading":
        return prior["state"], prior["proof"]
    if prior is None:
        with db:
            db.execute("INSERT INTO runtime_observations(key,origin,event,state,proof) "
                       "VALUES(?,?,?,'reading','')", (event.key, ctx.round_id, event.id))
    # 只有异常中断且尚无终态时才能重新观测。未登记、已过期和平台拒绝均不自动重试。
    try:
        allowed = key_for(plan) == event.key
    except (TypeError, KeyError, ValueError):
        allowed = False
    if allowed:
        result = _read(state, plan, ctx.round_id, event.key)
        status = "observed" if result.state == "applied" else "unavailable"
        proof = result.proof
    else:
        status, proof = "unavailable", "not-authorized"
    ctx._check()
    with db:
        changed = db.execute("UPDATE runtime_observations SET state=?,proof=?,finished_by=? "
                             "WHERE key=? AND state='reading'",
                             (status, proof, ctx.round_id, event.key))
        _check(changed.rowcount == 1)
    return status, proof


def wrap(state, plan, worker):
    """仅核销观测事件。任何常规动作仍由原远端回执机制核对。"""
    def handle(ctx):
        reserved = [e for e in ctx.events if e.kind in ("nudge", "resume") and e.key.startswith(_PREFIX)]
        if not reserved:
            return worker(ctx)
        notes = []
        for event in reserved:
            status, proof = _record(ctx, state, plan, event)
            match = re.fullmatch(r"runtime\.(none|one|many)\.(match|drift)\.[0-9]+\.[0-9a-f]{32}", proof)
            if status == "observed" and match:
                version = "登记版本相符" if match[2] == "match" else "登记版本不符"
                note = f"丞相本次观测在登记身份下{_STATES[match[1]]}，{version}。"
                alert = match[1] == "many" or match[2] == "drift"
            else:
                reason = ("登记未核准" if proof == "not-authorized" else
                          "访问或执行未获核准" if proof.startswith("denied.") else "未获有效结果")
                note, alert = f"丞相只读观测{reason}，状态未知，未自动重试。", True
            if alert:
                with ctx._db:
                    ctx._db.execute("INSERT OR IGNORE INTO reports(id,category,body) VALUES(?,'异常',?)",
                                    ("observation-" + str(event.id), note))
            if note not in notes:
                notes.append(note)
        summary = "".join(notes)
        if len(ctx.events) == len(reserved):
            return Outcome(summary)
        other = worker(ctx)
        return replace(other, summary=summary + other.summary)
    return handle
