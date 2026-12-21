# R162 价格路径与成交分布

八个 2025 开发方向均停止送验。参见 [登记](登记.md)、[核算](结论.md) 与 [集中度和执行反证](反证.md)。后续 [R164 偏离归因](R164/登记.md) 只核供给，[样本不足](R164/结论.md)，没有运行收益回测。

## 复现范围

只用于封闭历史研究。回测数据与原始导出在本机私有环境。策略从已生成的历史排程读入意图，不提供实时信号。源码按冻结时的相对位置装入私有工作目录，不能在干净仓库直接启动。所有时间均用 UTC。

1. 已停的两份准备脚本仅供历史复现。在空目录解出 `git archive fcea5abdf3f02df35a142848e203f116ec7926b8 ops/research/R162 ops/research/R136 user_data/strategies/R162 user_data/config-r162.public.json` 的快照，核对 evidence.sha256。R164 使用快照内 R162/R164/supply.py。在私有研究根目录使用空的 r162/prep，副本 prep.py 以该目录为工作目录和 HOME，用隔离的 Python 3.12 执行并禁写字节码。其上两级的 funnel-funding/batch2 复用 冻结快照的 `ops/research/R136/batch2_sources.py` 及既有冻结行情和摘要。输出 signals.json、supply.json。后续 R164 在另一个空的 r164/prep 执行 supply.py，目录约定相同。不要覆盖已有回执。
2. 实测版本为 Freqtrade 2026.11，CCXT 4.5.98。每路一份独立目录，策略目录装入 [Cross.py](../../../user_data/strategies/R162/Cross.py)。沿用原私有回测入口加载上述 sources 和 [common.py](../../../user_data/strategies/R136/QueueDiffusion/common.py)。工作目录提供 signals.json 和 signal.sha256，后者首项为该排程文件的 SHA-256。运行前校验输入、策略和数据摘要。
3. [公共配置](../../../user_data/config-r162.public.json) 对应 1h 组。4h 组只把 timeframe 改为 4h。分别运行原生 backtesting，使用 --strategy-list 指定该路，--timeframe-detail 15m --timerange 20250101-20260101 --cache none --export trades。使用相同的离线市场快照、最小量规则与预热资料。模拟钱包只供应单槽历史比较，收益列是模拟金额。
4. 从每份 ZIP 用 load_file_from_zip 取原生 JSON，保留十进制金额。逐笔核入场拟价、数量、下一低档、退出和未成记录。按两侧实际拟用费率替换默认计费，结算时点有歧义时报告两端。盯市回撤取 15 分钟末。普通离场换费率只作敏感性分析。原始输出、账户读回、本题原始逐笔表与历史市场资料沿用本机归档。

## 开发后复核

登记的下界只指资金费记账端点。ModalReturn 按此规则进入排序。停止送验是揭示开发结果后依据费用敏感性、集中度及止损时序作出的决定。八进程回测的 native.json 记录用时 6.681462 秒。overlap.csv 的 28 对周相关系数范围为 −0.345957 至 +0.204861，故最大绝对值约 0.3460。见[本机复核摘要](evidence.sha256)，原始记录留在私有环境。
