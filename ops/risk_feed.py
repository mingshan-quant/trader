"""原定时入口用固定 SSH 目标取回风控事件。只读，不启动交易服务。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from uuid import uuid4

from ops.board import add, ingest, replace_file


# 仅发送来源程序生成的固定原因。无法核准的记录留在原机，不转发其正文。
REASONS = {
    "halt": ["单位净值回撤达到触发线，已全停", "留存显示全停已锁定"],
    "continuity": [
        "运行中持久状态发生外部变化，停止新增风险", "撤平记录无法核准，停止新增风险",
        "持久状态连续性未证实，停止新增风险", "划转流水或划转前权益无法核准，停止新增风险",
    ],
    "first_fill": ["首笔成交已读回，逐项核对证据", "方向、逐仓、费用、止损和有仓权益均已核对"],
    "unresolved": [
        "撤平未核准，保留待办并继续核查", "委托或持仓未确认，数量按最后读回，继续核查",
        "交易进程无法接管，保留撤平待办", "缺少报价，持仓仍未平", "持仓仍未平，继续核查",
        "仓单读空，原单与退出成交待对账，未确认结清",
        "增险余单未撤，继续核查", "增险余单未核准撤销，继续核查",
    ],
}


def _valid(event, uid, reasons):
    return (isinstance(event, dict)
            and set(event) == {"id", "ts", "kind", "symbol", "side", "quantity", "reason"}
            and event["id"] == uid and re.fullmatch("[0-9a-f]{32}", uid)
            and type(event["ts"]) is int and 0 <= event["ts"] < 253402300800
            and event["reason"] in reasons.get(event["kind"], ())
            and event["side"] in ("long", "short", "")
            and re.fullmatch(r"(?:[A-Z0-9_]{1,22}USDT)?", event["symbol"])
            and re.fullmatch(r"(?:[0-9]+(?:\.[0-9]+)?)?", event["quantity"]))


def _export(directory, run_id, reasons, known):
    if directory.resolve() != directory or directory.stat().st_uid != os.getuid():
        raise ValueError("来源路径不符")
    records, invalid = {}, 0
    for path in sorted(directory.iterdir()):
        if not path.name.endswith(".json"):
            continue
        try:
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_size > 4096
                    or info.st_uid != os.getuid() or info.st_nlink != 1):
                raise ValueError
            with os.fdopen(os.open(path, os.O_NOFOLLOW | os.O_RDONLY | os.O_NONBLOCK), "rb") as f:
                if not os.path.samestat(info, os.fstat(f.fileno())):
                    raise ValueError
                event = json.loads(f.read(4097))
            if not _valid(event, path.stem, reasons):
                raise ValueError
            encoded = json.dumps(event, sort_keys=True, ensure_ascii=False)
            if known.get(path.stem) != sha256(encoded.encode()).hexdigest():
                records[path.stem] = event
        except (OSError, ValueError, TypeError, RecursionError):
            invalid += 1
    return dict(run=run_id, invalid=invalid, records=records)


def _request(state, source, run_id, known):
    """远端执行固定的标准库只读程序。目录只取自已验证的本地标识。"""
    import inspect
    if source == "runtime-check":
        from ops.dispatch.runtime_check import program
        code = program(run_id, known)
    else:
        folder = ("Path.home() / 'risk' / 'events'" if source == "production"
                  else f"Path('/var/tmp/quant-{source}/events')")
        code = "\n".join([
            "from pathlib import Path", "import stat, os, re, json", "from hashlib import sha256",
            inspect.getsource(_valid), inspect.getsource(_export),
            f"print(json.dumps(_export({folder}, {run_id!r}, {REASONS!r}, {known!r})))",
        ])
    proc = subprocess.run(
        ["/usr/bin/ssh", "-T", "-F", str(state/"private/ssh/config"),
         "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oClearAllForwardings=yes",
         "-oForwardAgent=no", "chengxiang", "/usr/bin/python3", "-I", "-B", "-S", "-"],
        input=code.encode(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        timeout=20, check=True,
    )
    if source == "runtime-check":
        from ops.dispatch.receipts import _unique
        if len(proc.stdout) > 1024:
            raise ValueError("运行观测未核准")
        return json.loads(proc.stdout, object_pairs_hook=_unique)
    return json.loads(proc.stdout)


def collect(state, root, run):
    """断线保留本机已收的文件。演练只写入独立目录，过期后自动停读。"""
    plan = state / "board-source.json"
    if not plan.exists():
        return
    trial = False
    failure_kind = "source"
    info = run["risk_read"] = {"id": uuid4().hex, "status": "unconfirmed"}
    try:
        if (not plan.is_file() or plan.is_symlink() or plan.stat().st_uid != os.getuid()
                or plan.stat().st_mode & 0o077):
            raise ValueError
        cfg = json.loads(plan.read_text())
        source = cfg["source"]
        if source != "production":
            if not re.fullmatch(r"bootstrap-[0-9]+-drill", source):
                raise ValueError
            trial = True
            if run["at"] >= cfg["until"]:
                info["status"] = "expired"
                return
            root = state / source
            root.mkdir(mode=0o700, exist_ok=True)
        folder = (root if trial else state) / "inbox"
        if root.is_symlink() or folder.is_symlink():
            raise ValueError
        folder.mkdir(mode=0o700, exist_ok=True)
        info["source"] = source
        failure_kind = "read"
        known, unreadable = {}, set()
        for p in folder.glob("*.json"):
            try:
                if not re.fullmatch(r"[0-9a-f]{32}", p.stem):
                    continue
                if p.is_symlink() or not p.is_file() or p.stat().st_size > 4096:
                    raise ValueError
                known[p.stem] = sha256(p.read_bytes()).hexdigest()
            except (OSError, ValueError):
                unreadable.add(p.stem)
        response = _request(state, source, info["id"], known)
        if (response["run"] != info["id"] or type(response["invalid"]) is not int
                or response["invalid"] < 0 or not isinstance(response["records"], dict)):
            raise ValueError
        invalid = response["invalid"] + len(unreadable)
        copied = 0
        for uid, event in response["records"].items():
            try:
                if uid in unreadable:
                    continue
                if not _valid(event, uid, REASONS):
                    raise ValueError
                target = folder / (uid + ".json")
                encoded = json.dumps(event, sort_keys=True, ensure_ascii=False)
                if target.exists() or target.is_symlink():
                    raise ValueError
                replace_file(target, encoded)
                copied += 1
            except (OSError, ValueError, TypeError):
                invalid += 1
        info.update(copied=copied, rejected=invalid, status="partial" if invalid else "verified")
        failure_kind = "record" if invalid else None
        if trial:
            info["replayed"] = ingest(folder, root=root)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, RecursionError):
        info["status"] = "unconfirmed"
    if trial:
        return
    # 只用已核准的结果结束对应异常。断线期间不能推断旧记录已修复。
    notices = {
        "source": "丞相风控事件来源配置无法核准，已暂停取回，保留本机记录。",
        "read": "丞相风控事件未完整取回，连接或响应未确认，保留本机记录。",
        "record": "丞相风控事件有记录未通过核验或保存失败，其他事件照常补记。",
    }
    for kind in notices:
        if kind == failure_kind:
            break
        (state/f"board-{kind}-failure").unlink(missing_ok=True)
    if failure_kind:
        failure = state/f"board-{failure_kind}-failure"
        if not failure.exists():
            replace_file(failure, info["id"])
        add("异常", notices[failure_kind], f"feed-{failure_kind}-" + failure.read_text(), root=root)
