"""使用实测资源峰值以及引用闭包生成预警和清理候选，不直接删除。"""

from dataclasses import dataclass
import math


@dataclass(frozen=True)
class Usage:
    disk: int
    ram: int

    def __post_init__(self):
        if any(type(n) is not int or n < 0 for n in (self.disk, self.ram)):
            raise ValueError("须登记有效字节数")


@dataclass(frozen=True)
class HistoryProbe:
    cumulative_bytes: int
    whole_file: Usage
    restart_seconds: float


def alerts(*, available, upgrade, backup, retrain, projected_history, probe, restart_window):
    """磁盘和内存按同时发生的增量峰值核算。超出累计历史实测范围时禁止外推。"""
    if any(type(n) is not int or n < 0 for n in (projected_history, probe.cumulative_bytes)):
        raise ValueError("累计历史大小无效")
    if not all(math.isfinite(t) and t > 0 for t in (restart_window, probe.restart_seconds)):
        raise ValueError("需实测重启时间")
    peak = [upgrade, backup, retrain, probe.whole_file]
    issues = []
    if projected_history > probe.cumulative_bytes:
        issues.append("按增长后的完整预测历史复测")
    if sum(p.disk for p in peak) >= available.disk:
        issues.append("磁盘余量不足")
    if sum(p.ram for p in peak) >= available.ram:
        issues.append("内存余量不足")
    if probe.restart_seconds >= restart_window:
        issues.append("重启时间无余量")
    return tuple(issues)


def unreferenced(graph, roots):
    """graph 中每个对象列出直接依赖。六类引用均须读全，未知引用阻止清理。"""
    required = {"manifest", "schedule", "ci", "positions", "rollback", "research"}
    if not required.issubset(roots) or any(
            not isinstance(v, (list, set, tuple, frozenset))
            for v in (*roots.values(), *graph.values())):
        raise ValueError("引用来源不全")
    if any(dep not in graph for deps in graph.values() for dep in deps):
        raise ValueError("存在未知依赖")
    todo = [item for objects in roots.values() for item in objects]
    live = set()
    while todo:
        item = todo.pop()
        if item not in graph:
            raise ValueError("缺少引用对象")
        if item not in live:
            live.add(item)
            todo.extend(graph[item])
    return frozenset(graph).difference(live)
