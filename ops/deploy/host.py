"""只观察主程序原生心跳。三分钟没心跳仅重启当前主程序，不碰守护、交易库或交易所。"""
import calendar
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


def call(*args):
    # 只在内存里读日志时间，不转发任何容器输出。
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                          timeout=30, check=True).stdout.strip()


def save(path, data, owner):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as tmp:
        json.dump(data, tmp)
        if os.geteuid() == 0: os.fchown(tmp.fileno(), owner.st_uid, owner.st_gid)
    os.replace(tmp.name, path)


def completed(risk, days, now):
    # 只清本机已核完的日期。旧单未平、实付缺件或回放未对平，都还需要当时的逐笔委托。
    from ops.risk.trial import _settled
    try:
        path = risk/"trades.json"
        if now - path.stat().st_mtime >= 180: return set()
        trades = json.loads(path.read_bytes())
        if not isinstance(trades, list): return set()
        checked = {}
        for path in sorted(risk.glob("replay-????-??-??.json")):
            for item in json.loads(path.read_bytes()):
                if "trade_id" in item: checked[item["trade_id"]] = item.get("close") and item["diff"] == ""
        for t in trades:
            start = t["open_timestamp"] // 86400000
            end = (t.get("close_timestamp") or now * 1000) // 86400000
            # 换日后第一拍以前，前一天的文件可能还会追加一笔。
            overlap = {day for day in days if start - 1 <= day <= end}
            if overlap and (t["is_open"] is not False or t.get("has_open_orders")
                            or not checked.get(t["trade_id"]) or not _settled(risk, t, now * 1000)):
                days -= overlap
        return days
    except (OSError, KeyError, ValueError, TypeError, ArithmeticError):
        return set()


def rotate(state, now, last):
    # 策略每写一行就重新打开，不用 copytruncate。跨日仍在写的原文件连同整行一起留在昨天。
    expired = {}
    for path in state.glob("lead_*.jsonl"):
        if path.is_symlink() or not path.is_file(): continue
        stamp = path.stat().st_mtime
        if re.fullmatch(r"lead_\w+\.jsonl", path.name):
            day = min(stamp, last)
            if day // 86400 < now // 86400:
                target = path.with_suffix(time.strftime(".%Y-%m-%d.jsonl", time.gmtime(day)))
                if not target.exists(): path.rename(target)
        elif re.fullmatch(r"lead_\w+\.\d{4}-\d{2}-\d{2}\.jsonl", path.name) and stamp + 7 * 86400 < now:
            if now // 3600 == last // 3600 and now != last: continue
            try: day = calendar.timegm(time.strptime(path.name.split(".")[-2], "%Y-%m-%d")) // 86400
            except ValueError: continue
            if day + 7 < now // 86400: expired.setdefault(day, []).append(path)
    if expired:
        for day in completed(state.parent.parent/"risk", set(expired), now):
            for path in expired[day]: path.unlink(missing_ok=True)


def stamp(text):
    return calendar.timegm(time.strptime(text[:19], "%Y-%m-%dT%H:%M:%S"))


def watch(now, previous, info, alerts):
    bot = call("docker", "ps", "-q", "--filter", "label=com.docker.compose.project=mingshan",
               "--filter", "label=com.docker.compose.oneoff=False", "--filter", "label=com.docker.compose.service=freqtrade")
    if not bot or len(bot.split()) != 1:
        if previous.get("restarting"): alerts.add("restart_failed")
        return
    started = stamp(call("docker", "inspect", "-f", "{{.State.StartedAt}}", bot))
    # 指标的写出时刻可能晚于最后一条读到的心跳，特别是 Docker 暂时读不出时。
    since = min(now - 1, previous.get("heartbeat") or 0)
    logs = call("docker", "logs", "--timestamps", "--since", str(max(now - 180, started, since)), bot)
    beats = [stamp(line) for line in logs.splitlines() if "Bot heartbeat. PID=" in line]
    # 原生心跳约一分钟一次。保留上轮时间，不能把重启前的心跳当成新进程的。
    beat = max(beats + [previous.get("heartbeat") or 0])
    info["heartbeat"] = beat if beat >= started else None
    if info["heartbeat"] and now - beat < 180: return
    info["restarting"] = previous.get("restarting", False)
    if now - started < 180: return
    if call("systemctl", "show", "-p", "ActiveState", "--value", "mingshan-deploy.service") not in ("inactive", "failed"):
        return
    if info["restarting"]: alerts.add("restart_failed")
    info["restarting"] = True
    try: call("docker", "restart", bot)
    except (subprocess.SubprocessError, OSError): alerts.add("restart_failed")


def run(home, now, mem=Path("/proc/meminfo")):
    state, risk = home/"runtime/state", home/"risk"
    metrics = risk/"host-metrics.json"
    try: previous = json.loads(metrics.read_bytes())
    except (FileNotFoundError, ValueError): previous = {}
    info = dict(ts=now, heartbeat=None)
    alerts = set()
    try: watch(now, previous, info, alerts)
    except (OSError, ValueError, subprocess.SubprocessError):
        # 看不见容器时不重启，留住最后一次已知心跳，仍报磁盘和内存。
        info.update(heartbeat=previous.get("heartbeat"), restarting=previous.get("restarting", False))
        if "restart_failed" in previous.get("alerts", []): alerts.add("restart_failed")
    disk = shutil.disk_usage(state)
    ram = {s[0]: int(s[1]) * 1024 for s in map(str.split, mem.read_text().splitlines()) if s[0] in ("MemTotal:", "MemAvailable:")}
    info.update(disk_free=disk.free, disk_total=disk.total, memory_total=ram["MemTotal:"], memory_available=ram["MemAvailable:"])
    try: last = int((state/"lead_quotes.jsonl").stat().st_mtime)
    except FileNotFoundError: last = previous.get("quotes", now)
    info["quotes"] = last
    if now - last >= 180: alerts.add("feed_gap")
    info["alerts"] = sorted(alerts)
    owner = risk.stat()
    for kind in alerts.difference(previous.get("alerts", [])):
        event = dict(id=f"{kind}-{now}", kind=kind, ts=now)
        events = risk/"events"
        try: events.mkdir(mode=0o700)
        except FileExistsError: pass
        else:
            fd = os.open(events, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                if os.geteuid() == 0: os.fchown(fd, owner.st_uid, owner.st_gid)
            finally: os.close(fd)
        save(events/(event["id"]+".json"), event, owner)
    rotate(state, now, previous.get("ts", now))
    save(metrics, info, owner)


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))  # python -I 只补受审的部署目录
    run(Path.home(), int(time.time()))
