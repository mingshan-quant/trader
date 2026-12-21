# 研究登记与冻结档案

此处只保留登记和证据。历史执行环境可在空目录解出 `git archive 6ae2526f3acc4618a1514a0fa548eb676ebfea6b ops user_data tests`，不再调用旧的研究、风控或发布入口。R112、R181 和周度两种换仓的[全成本结果](全成本复核/README.md)均已裁决。

R001 停止送审，R002 原版停止，R003 试计结束。原始登记、判定和复查日期见[成本复核](cost-review.md)。R002B 继续封存，R003 按原条件复查。未修改这些研究的任何样本或结果。

历史复现固定在提交 [7cb0b7d](https://github.com/mingshan-quant/trader/tree/7cb0b7d804fdd0747bb652fe33e7861af83744ea)。该版本同时保存[原始程序与说明](https://github.com/mingshan-quant/trader/tree/7cb0b7d804fdd0747bb652fe33e7861af83744ea/ops/research)、[策略](https://github.com/mingshan-quant/trader/tree/7cb0b7d804fdd0747bb652fe33e7861af83744ea/user_data/strategies/R001Research.py)和[对应测试](https://github.com/mingshan-quant/trader/tree/7cb0b7d804fdd0747bb652fe33e7861af83744ea/tests)。如需复核，在独立目录检出此提交并按该版说明读取已校验的私有输入。旧运行目录和预测文件保持原样。

复现时按用途选择冻结文件。每次使用空目录，保留原输入清单与软件版本。

- R001 初始运行标识为 `r001-d89a87619c3fe3012194541e`。从上面的提交仅提取 `ops/research/` 下的 `archive.py`、`audit.py`、`drill.py`、`market.py`、`model.py`、`replay.py`、`report.py`、`R001.md`，并保留 `user_data/strategies/R001Research.py` 原相对路径。用原快照核对 `replay.identity()`。该函数对同目录所有 Python 文件求摘要，包含后加的 `losses.py` 会改变标识。
- 其余复核使用同一提交的完整目录。R001 成本复核读取原始逐机会预测，并保留 `losses.py`。R002 和 R003 的试计分别使用各自的 `count.py`。R002B 合成测试同时调用 `r002/inference.py` 和 `r002/count.py` 的 `fresh()`，后者还依赖归档和回放模块。运行前核对登记摘要和实际导入位置，旧入口中的源码根也要指向冻结版。合成测试不读取留样。
- 在冻结版根目录复查历史测试时，依次运行 `python -m unittest discover -s tests -p 'test_research*.py'` 和 `python -m unittest discover -s tests -p 'test_r002_inference.py'`。两组共 36 项，第二组的 8 项不匹配第一个文件名模式。其中两项登记唤醒测试仍在主线，统计测试数量时只计一次。

新研究使用 Freqtrade 原生 backtesting 和 backtesting-analysis。需要模型时用 FreqAI。策略、时间窗和费用按题目登记。回测导出信号后，用同次结果文件作归因。按实际进出方式复核费率、资金费和适用成交成本，不能直接把统一费率汇总当作账户净结果。

## 证据范围

- `runs/<identifier>/<UTC>/inputs.json` 记录输入和源码摘要、依赖版本。`pool.json` 保存按训练前段选择的固定名单。每个合约每月的 JSON 记录样本量、训练起止时间、模拟可用时刻、预测值、有效性和门槛。`opportunities.csv` 记录三路动作和阻塞机会。`returns.npz` 保存每 15 分钟的损益增量，`result.json` 汇总风险和成本。资料变化会切换标识，重放不覆盖历史尝试。
- 使用 [FreqAI](https://www.freqtrade.io/en/stable/freqai-running/) 的 LightGBMRegressor、FreqaiDataKitchen 和原生训练、推理、存取实现。训练窗口由本地研究程序控制。单独的 Freqtrade 策略仅用于核验规则接线，构造时拒绝实盘和模拟交易进程。正式主循环、生产队列、自然信号覆盖率及成交效果须另验证。
- 训练、测试均按时间排列。历史模拟排程和实际本机时钟分别记载。历史公开文件没有当时的接收时间，特征按登记延迟对齐，不能代替当时真实可见的前向记录。成本假设未经成交校准，结算价用标记价格开盘近似。
- 固定初始名义敞口允许累计亏损超过初始本金。发生该情形时，`exhausted` 为真。数值只用于研究成本与信号，不能解读为账户可实现的收益或回撤。比较同时查看日波动、回撤、放行率和有效日数。模型缺失时不以零收益参与比较。
- 数据输入齐全、研究回放通过、生产接管和真钱增量是不同的验收项。任何一路扣费结果为负，遵从登记停止该路送审，不在同一窗口调整后重选。没有独立的真钱比较时，组合真钱增量保持未识别。

本轮结果及取证位置见 [R001 摘要](R001-evidence.md)。后续机制见 [R002 登记](r002/registration.md) 和 [事件供应估计](r002/pilot.md)，均按[分题复核](cost-review.md)区分原始证据、封存窗口和复查日。

[R136 独立细验](R136/README.md)收录 R112、QueueDiffusion 的登记、历史策略、模拟配置与结果。

[R162 与 R164](R162/README.md) 收录八路开发结论及配对样本缺口。[R166 至 R169](R166/README.md) 收录周度资金费、换仓反例及原生信号核对。两批均未进入独立验证。
