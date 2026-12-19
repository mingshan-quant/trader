"""只监护本轮亲自启动的 AI 子进程，不接受外部 PID。"""

import math
import os
from pathlib import Path
import re
import subprocess
import time


class Stalled(RuntimeError):
    """已确认本轮 AI 卡死并退出，原事件仍需续办。"""


def observe_state(child):
    """只观察当前解释器直接启动的 Popen。T 表示系统已明确停止其执行。"""
    if not isinstance(child, subprocess.Popen):
        return "unknown"
    try:
        if child.poll() is not None or getattr(child, "dispatch_waiting", False):
            return "unknown"
        row = subprocess.check_output(
            ["/bin/ps", "-p", str(child.pid), "-o", "ppid=,state="],
            stderr=subprocess.DEVNULL, text=True, timeout=5,
            env={"LC_ALL": "C", "TZ": "UTC"},
        )
        ppid, state = row.split()
        if (ppid == str(os.getpid()) and re.fullmatch(r"T[+s<NLlEWCVXU]*", state)
                and child.poll() is None and not getattr(child, "dispatch_waiting", False)):
            return "stalled"
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return "unknown"


def supervise(lock_fd, argv, *, observe, measured_gap, poll, **options):
    """observe(child) 必须有肯定的停滞证据，单纯无输出只能报 unknown。"""
    if not all(math.isfinite(t) and t > 0 for t in (measured_gap, poll)):
        raise ValueError("需登记实测间隔和轮询间隔")
    if not Path(argv[0]).is_absolute() or Path(argv[0]).name not in ("codex", "claude"):
        raise ValueError("仅监护指定绝对路径的 AI CLI")
    if options.keys() - {"stdin", "stdout", "stderr", "cwd", "env"}:
        raise ValueError("不支持的启动选项")
    if subprocess.PIPE in [options.get(k) for k in ("stdin", "stdout", "stderr")]:
        raise ValueError("请使用文件或 DEVNULL，防止管道阻塞")
    options.setdefault("stdin", subprocess.DEVNULL)
    options.setdefault("stdout", subprocess.DEVNULL)
    options.setdefault("stderr", subprocess.DEVNULL)
    stalled_at = last_sample = None
    with subprocess.Popen(argv, pass_fds=(lock_fd,), **options) as child:
        while child.poll() is None:
            observed = observe(child)
            now = time.time()
            # 睡眠、调度中断和时钟回拨导致的采样缺口不算持续停滞。
            if last_sample is not None and not 0 <= now - last_sample <= poll + measured_gap:
                stalled_at = None
            last_sample = now
            if observed != "stalled" or getattr(child, "dispatch_waiting", False):
                stalled_at = None
            elif stalled_at is None:
                stalled_at = time.monotonic()
            elif time.monotonic() - stalled_at > measured_gap and child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=measured_gap)
                except subprocess.TimeoutExpired:
                    if child.poll() is None:
                        if observe(child) != "stalled" or getattr(child, "dispatch_waiting", False):
                            # 证据中断时恢复监护，不在无期限 wait 中失去后续采样。
                            stalled_at = None
                            continue
                        child.kill()
                    child.wait()
                raise Stalled("已回收本轮卡死的 AI 子进程")
            try:
                child.wait(timeout=poll)
            except subprocess.TimeoutExpired:
                pass
        return child.returncode
