# R001 按冻结规则复现

本目录只做离线研究。假设、参数、证伪标准与样本缺口算法见 [R001 登记](R001.md)。全部程序从仓库根目录调用，数据、运行回执和模型写入本机 `~/Library/Application Support/mingshan-quant/research/`。首次注册的副本和输入摘要不得覆盖。禁止把回放输出写入实盘清单。

| 入口 | 检验内容 |
|---|---|
| `python -m ops.research.archive` | 从[币安公开归档](https://github.com/binance/binance-public-data)取数，逐一核对官方 SHA-256 和 ZIP 成员。保留校验单，已有文件只读复核。 |
| `python -m ops.research.audit` | 从连续 98 根线独立重算本根和前根的原始判定、成交量比、波动率。逐位比对向量实现。这里只能证明这些列。 |
| `python -m ops.research.replay` | 用前两个月已兑现标签按月训练。先按月、按标的持久保存预测与门槛，再在三条独立路径中分别占用容量，按多空归因。 |
| `python -m ops.research.drill` | 在一次性目录内训练 BTC 两个窗口，以强制终止本地隔离子进程验证预测留存。新进程用原生 FreqAI 读回两个版本并复核逐行分数，只读本机本次产生的模型。 |
| `python -m unittest discover -s tests -p 'test_research*.py'` | 运行合成样本的因果、风控边界、核算、容量、失效和样本计数测试。 |

## 证据范围

- `runs/<identifier>/<UTC>/inputs.json` 记录输入和源码摘要、依赖版本。`pool.json` 保存按训练前段选择的固定名单。每个合约每月的 JSON 记录样本量、训练起止时间、模拟可用时刻、预测值、有效性和门槛。`opportunities.csv` 记录三路动作和阻塞机会。`returns.npz` 保存每 15 分钟的损益增量，`result.json` 汇总风险和成本。资料变化会切换标识，重放不覆盖历史尝试。
- 使用 [FreqAI](https://www.freqtrade.io/en/stable/freqai-running/) 的 LightGBMRegressor、FreqaiDataKitchen 和原生训练、推理、存取实现。训练窗口由本地研究程序控制。单独的 Freqtrade 策略仅用于核验规则接线，构造时拒绝实盘和模拟交易进程。正式主循环、生产队列、自然信号覆盖率及成交效果须另验证。
- 训练、测试均按时间排列。历史模拟排程和实际本机时钟分别记载。历史公开文件没有当时的接收时间，特征按登记延迟对齐，不能代替当时真实可见的前向记录。成本假设未经成交校准，结算价用标记价格开盘近似。
- 固定初始名义敞口允许累计亏损超过初始本金。发生该情形时，`exhausted` 为真。数值只用于研究成本与信号，不能解读为账户可实现的收益或回撤。比较同时查看日波动、回撤、放行率和有效日数。模型缺失时不以零收益参与比较。
- 数据输入齐全、研究回放通过、生产接管和真钱增量是不同的验收项。任何一路扣费结果为负，遵从登记停止该路送审，不在同一窗口调整后重选。没有独立的真钱比较时，组合真钱增量保持未识别。

本轮结果及取证位置见 [R001 摘要](R001-evidence.md)。后续机制见 [R002 登记](r002/registration.md) 和 [事件供应估计](r002/pilot.md)，均按[分题复核](cost-review.md)区分原始证据、封存窗口和复查日。

[R136 独立细验](R136/README.md)收录 R112、QueueDiffusion 的登记、历史策略、模拟配置与结果。

[R162 与 R164](R162/README.md) 收录八路开发结论及配对样本缺口。[R166 至 R169](R166/README.md) 收录周度资金费、换仓反例及原生信号核对。两批均未进入独立验证。
