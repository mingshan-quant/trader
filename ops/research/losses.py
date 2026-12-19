"""仅复核 R001 冻结回放。无行情输入、训练、推理、参数搜索或交易入口。"""

from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import shlex
import sys

import numpy as np
import pandas as pd


ROOT = Path.home() / "Library/Application Support/mingshan-quant/research"
RUN = "runs/r001-d89a87619c3fe3012194541e/20261219T101339.860889Z"
DIGESTS = {
    "inputs.json": "d89a87619c3fe3012194541ea8478d869ae1d0c8d893d8f97f1748bb6c330300",
    "opportunities.csv": "9d1079f70bcd720bb0a884791d4fd59def6cefad6b325a8ea771260209d25448",
    "returns.npz": "a2f22eb56f8a817a08c903df4fd8470126676d81496c33b900e4b527bf167584",
    "result.json": "99f942cd0a38ebd1f259172d69e94335e8d0792a5ef8317b5acd17f066d4d38f",
}
ROUTES = ("rule", "simple", "model")
DAYS = pd.date_range("2025-01-01", periods=365, tz="UTC")
AMOUNTS = ["gross", "entry_fee", "exit_fee", "entry_slip", "exit_slip", "funding_cost", "net"]


def frozen(name):
    expected = DIGESTS[name]
    data = (ROOT / RUN / name).read_bytes()
    if sha256(data).hexdigest() != expected:
        raise ValueError("冻结输入摘要不符")
    return data


def reconcile(actual, expected):
    if not np.allclose(actual, expected, atol=1e-11, rtol=0):
        raise ValueError("冻结成本、路径或汇总不一致")


def ledger(rows):
    """以入场名义金额计。退出名义比为 1 + 方向 × 带方向毛收益。"""
    result = rows.copy()
    at = pd.to_datetime(rows.date, utc=True)
    if (not at.dt.normalize().isin(DAYS).all() or not at.eq(at.dt.floor("15min")).all()
            or not (at + pd.Timedelta(hours=4)).dt.normalize().isin(DAYS).all()
            or rows.duplicated(["symbol", "event_id"]).any()
            or rows.duplicated(["symbol", "date"]).any() or not rows["%-side"].isin([1, -1]).all()):
        raise ValueError("时间、方向或机会标识不符")
    result["day"] = at.dt.normalize()
    ratio = 1 + rows["%-side"] * rows.gross
    if not (ratio > 0).all():
        raise ValueError("退出名义金额无效")
    for name, saved, rate in (("fee", "fee", .0006), ("slip", "slippage", .001)):
        result["entry_" + name] = rate
        result["exit_" + name] = rate * ratio
        reconcile(rows[saved], rate * (1 + ratio))
    result["net"] = rows.gross - rows.fee - rows.slippage - rows.funding_cost
    if not np.isfinite(result[AMOUNTS]).all().all():
        raise ValueError("成本字段不完整")
    reconcile(result.net, rows.counterfactual_net)
    for route in ROUTES:
        action = rows[route + "_action"]
        simulated = action.eq("simulated")
        occupied = action.str.fullmatch(r"occupied:[0-9]+", na=False)
        if (not rows[route].eq(simulated | occupied).all()
                or not (simulated | occupied | action.eq("filtered")).all()):
            raise ValueError("放行与占用记录不一致")
        result[route + "_filled"] = simulated
    if not rows.model.eq(rows.model_status.eq("pass")).all():
        raise ValueError("模型放行与原记录不一致")
    return result


def contribution(rows):
    """只对至少一路模拟入场的相同机会计一次。成本支出记正，资金费保留正负。"""
    return {
        "trades": len(rows),
        "gross_positive_net_nonpositive": int(((rows.gross > 0) & (rows.net <= 0)).sum()),
        "gross_nonpositive": int((rows.gross <= 0).sum()),
        "mean_bp": (rows[AMOUNTS].mean() * 10000).to_dict() if len(rows) else None,
        "initial_capital": (rows[AMOUNTS].sum() / 30).to_dict(),
    }


def overlap(rows):
    """按同一行拆分共同、独有与均未执行，不能将未执行的反事实加回账户。"""
    simple, model = rows.simple_filled, rows.model_filled
    both = int((simple & model).sum())
    union = int((simple | model).sum())
    groups = rows.groupby([r + "_filled" for r in ROUTES])
    model_reason = rows.model_status.where(rows.model_action.eq("filtered"), "occupied")
    simple_reason = rows.simple_action.str.split(":").str[0]
    return {
        "simple_by_model_status": {
            str(flag): group.model_status.value_counts().to_dict()
            for flag, group in rows.groupby("simple")
        },
        "model_simple_common": both,
        "model_simple_union": union,
        "model_simple_jaccard": both / union if union else None,
        "executed_by": {
            "+".join(r for r, active in zip(ROUTES, flags) if active) or "none":
                contribution(group) if any(flags) else {"untraded_opportunities": len(group)}
            for flags, group in groups
        },
        "model_simple_exclusive": {
            own: {
                reason: contribution(group)
                for reason, group in rows.loc[mask].groupby(reasons)
            }
            for own, reasons, mask in (("model", simple_reason, model & ~simple),
                                       ("simple", model_reason, simple & ~model))
        },
    }


def calendar(rows, route, changes):
    """UTC 决策日归集最终盈亏，与按 15 分钟实际发生的组合增量分列。保留空日。"""
    if changes.shape != (365 * 96,) or not np.isfinite(changes).all():
        raise ValueError("组合损益序列不完整")
    trades = rows[rows[route + "_filled"]].groupby("day")
    day = trades[AMOUNTS].sum().reindex(DAYS, fill_value=0) / 30
    day["trades"] = trades.size().reindex(DAYS, fill_value=0)
    day["opportunities"] = rows.groupby("day").size().reindex(DAYS, fill_value=0)
    day["passed"] = rows.groupby("day")[route].sum().reindex(DAYS, fill_value=0)
    intraday = changes.reshape(365, 96).cumsum(axis=1)
    day["marked_net"] = intraday[:, -1]
    day["marked_peak"] = np.maximum(0, intraday.max(axis=1))
    day["marked_giveback"] = day.marked_peak - day.marked_net
    reconcile(day.net.sum(), day.marked_net.sum())
    return day


def breadth(day):
    peaked = day.marked_peak > 0
    reversal = peaked & (day.marked_net < 0)
    return {
        "decision_days_with_trades": int((day.trades > 0).sum()),
        "decision_days_net_negative": int((day.net < 0).sum()),
        "decision_months_net_negative": int((day.net.groupby(day.index.month).sum() < 0).sum()),
        "marked_days_net_negative": int((day.marked_net < 0).sum()),
        "marked_days_peak_positive": int(peaked.sum()),
        "marked_days_positive_to_loss": int(reversal.sum()),
        "median_reversal_giveback_bp": (
            float(day.marked_giveback[reversal].median() * 10000) if reversal.any() else None),
    }


def analyse(rows, paths, reference):
    summary, days = {}, []
    for side, sign in (("long", 1), ("short", -1), ("all", 0)):
        part = rows[rows["%-side"] == sign] if sign else rows
        summary[side] = {"opportunities": len(part), **overlap(part)}
        for route in ROUTES:
            delta = paths[f"{route}_{sign}"] if sign else paths[route + "_1"] + paths[route + "_-1"]
            day = calendar(part, route, delta)
            days.append(day.assign(route=route, side=side))
            trades = part[part[route + "_filled"]]
            passed = int(part[route].sum())
            stats = contribution(trades)
            saved = reference[side][route]
            reconcile([len(part), passed, len(trades), day.net.sum()],
                      [reference[side]["opportunities"], saved["passed"], saved["simulated"], saved["net"]])
            for component, total in saved["components"].items():
                reconcile(trades[component].sum() / 30, total)
            summary[side][route] = {
                "passed": passed, "occupied": passed - len(trades),
                "filtered": len(part) - passed, **stats, **breadth(day),
            }
    return summary, pd.concat(days).rename_axis("utc_day")


def main():
    inputs = json.loads(frozen("inputs.json"))
    reference = json.loads(frozen("result.json"))
    rows = ledger(pd.read_csv(BytesIO(frozen("opportunities.csv")), float_precision="round_trip"))
    with np.load(BytesIO(frozen("returns.npz")), allow_pickle=False) as paths:
        summary, daily = analyse(rows, dict(paths), reference["summary"])
    report = {
        "scope": "R001 2025 UTC 历史模拟，仅解释已冻结的结果，不支持实盘增量推断。",
        "run": RUN, "sha256": DIGESTS, "plan_sha256": inputs["evidence"]["R001.md"],
        "source_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "versions": {"python": sys.version, "numpy": np.__version__, "pandas": pd.__version__},
        "command": shlex.join([sys.executable, "-B", "-m", "ops.research.losses"]),
        "units": "mean_bp 按每笔入场名义，initial_capital 和日表损益按初始本金比例。成本正数为支出。",
        "calendar": "非 marked 列按决策日归集。marked 列为组合逐 15 分钟增量，日初归零，含跨日持仓。"
                    "回吐为当日组合最高累计损益减收盘值，无法识别逐单盘中利润或可成交退出价。",
        "summary": summary,
    }
    payloads = {
        "losses.json": json.dumps(report, sort_keys=True, ensure_ascii=False, indent=2, allow_nan=False),
        "calendar.csv": daily.to_csv(date_format="%Y-%m-%d"),
    }
    os.umask(0o077)
    directory = ROOT / "losses-07"
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise ValueError("输出目录必须为私有目录")
    for name, data in payloads.items():
        path = directory / name
        if path.is_symlink() or (path.exists() and path.read_text(encoding="utf-8") != data):
            raise ValueError("不覆盖已有输出")
        if not path.exists():
            with path.open("x", encoding="utf-8") as target:
                target.write(data)
        print(name, sha256(data.encode()).hexdigest())


if __name__ == "__main__":
    main()
