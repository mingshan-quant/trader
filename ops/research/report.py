"""Render local-only R001 evidence. No trade or account data is read."""

from __future__ import annotations


def render(result):
    report = result["summary"]
    lines = [
        "# R001　放量突破后四小时的历史回放",
        "",
        f"2025 年 UTC，{result['universe_size']} 个合约，{report['all']['opportunities']:,} 个机会。"
        "只用 Mac 本机历史行情。实盘收益、成交成本与组合增量均未实测。",
        "",
        "名义敞口按初始本金固定，每个标的占 1/30，未模拟强平、账户全停、止损与撮合。"
        "累计损益和回撤用于压力测试。若亏损超出初始本金，后续结果不能由该本金实际维持。",
        "手续费与滑点每边分别假设为 6 与 10 个基点。资金费按历史费率和近似结算价核算。"
        "平均毛收益和净收益的单位是入场名义金额的万分之一（bp）。",
        "",
        "| 方向 | 路径 | 放行率 | 模拟笔数 | 平均毛收益 bp | 平均净收益 bp | 累计损益 / 初始本金 | 最大回撤 | 日波动 | 有效日 | 缺口 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    directions = {"long": "多", "short": "空", "all": "合计"}
    routes = {"rule": "规则", "simple": "简单过滤", "model": "FreqAI"}
    for direction, label in directions.items():
        for route, name in routes.items():
            r = report[direction][route]
            if not r or not r["simulated"]:
                lines.append(f"| {label} | {name} | 无有效样本 | 0 | — | — | — | — | — | — | — |")
                continue
            scale = 300000 / r["simulated"]
            lines.append(
                f"| {label} | {name} | {r['pass_rate']:.2%} | {r['simulated']:,} | "
                f"{r['components']['gross'] * scale:.2f} | {r['net'] * scale:.2f} | "
                f"{r['net']:.2%} | {r['drawdown']:.2%} | {r['daily_std']:.2%} | "
                f"{r['effective_days']} | {r['missing_days']} |"
            )
    lines.extend([
        "",
        "## 过滤与样本辨别力",
        "",
        f"本轮完成 {result['model_count']} 个合约月的模型训练与预测，"
        f"{result['model_errors']} 个合约月模型不可用，{result['model_skips']} 个合约月样本不足。"
        "训练时点按历史月份模拟排队，实盘时延待实测。",
        "",
    ])
    for direction in ("long", "short"):
        group = report[direction]
        prefix = f"- {directions[direction]}向共有 {group['opportunities']:,} 个机会。"
        if group["model"] is None:
            lines.append(prefix + "无有效模型预测，两项增量均未测。")
            continue
        closeness = "符合" if group["pass_rates_close"] else "不符合"
        lines.append(
            prefix + f"有效预测占 {group['coverage']:.2%}，有效预测中否决 "
            f"{group['model_rejections']:,} 次，放行率差{closeness}登记条件。"
            f"相对纯规则、简单过滤的配对差分别缺 "
            f"{group['model_minus_rule']['missing_days']}、"
            f"{group['model_minus_simple']['missing_days']} 个有效日。"
        )
    lines.extend([
        "",
        "每个方向将同日多标的合并，按 7 日自相关调整有效日，预登记要求 293 个独立日。"
        "合计行只作描述。风险差异、样本不足或模拟排队均会限制可比性。"
        "历史模拟不能证明真钱增量。方向扣费结果非正就停止该路送审，不在同一窗口重选。",
        "",
        f"复现标识 `{result['identifier']}`。运行目录内的 `inputs.json`、`pool.json`、"
        "`opportunities.csv` 和逐月回执可核对输入、机会、模型时点及动作原因。",
        "",
    ])
    return "\n".join(lines)
