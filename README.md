# 明山量化

用 Freqtrade 研究和运行币安 U 本位永续合约策略。规则在 [AGENTS.md](AGENTS.md)。

## 整圈

下表列的是接通后的目标和验收方式。当前进度看各环的标注，实际运行以两机回执为准。Mac mini 的 `策略库/` 和 `明山看板.md` 不入库。丞相保管正式交易库和风险账，Mac mini 备份净值、峰值和锁。

| 环 | 谁做 | 读 | 写 | 算做成 | 下一环怎么醒 | 卡住谁先知道 | 每天的数；反向数（从哪读） |
|---|---|---|---|---|---|---|---|
| 1 出题（待接通） | `跑满.py`、`screen.py loop`，launchd 常驻 | `策略库/screen/panel.npz`、`登记.json`「真钱」 | `每边N/成绩表.csv`、`批次.csv`、`好题.csv`，`挑.txt` | `每边N/`（连子目录）1 小时内有新文件 | `ops.backup` 见 `挑.txt` 最后一行「能送」打头、列的规格还没有文件夹，碰 `wake` | 1 小时没新文件，`ops.backup` 碰 `wake`，大将军 | 过检机会，%（`挑.txt`）；不同的题少了，道（`批次.csv`） |
| 2 加信号（待接通） | 军师，每天一次 | `成绩表.csv`、`好题.csv`、`登记.json`「真钱」「独验」 | `screen.py` 的 `SIG` | `screen.py check` 退出 0，`批次.csv` 新行的「脚本」等于新文件摘要 | 第 1 环发现脚本换了，自己退出重起 | CI 红，提的军师 | 没测满的信号，个（`成绩表.csv`）；和原生对不上，笔（`native` 的输出） |
| 3 复核能送的题（待接通） | 军师 | `挑.txt` 列的规格 | `策略库/<规格>/`、`登记.json`「策略索引」 | `native` 三段「对不上」为 0，不利价净额为正，前视无偏差，`check` 退出 0 | 四样全过，派工派第 4 环 | 24 小时没产出，`ops.backup` 碰 `wake`，大将军 | 能送到核完，小时（`挑.txt`、`策略库/<规格>/`） |
| 4 独立检验（待自动重算） | GitHub 重算 workflow | PR 的策略文件、`登记.json`「独验登记」 | `登记.json`「独验」 | 重算的笔数、净额和登记一致，`ci`、`junshi-shencha` 绿 | 大将军合并，派工派军师把它抄进生产策略 | PR 红，提的军师 | **PR 开到合并，小时**；合入后退回，次（`git log`）。过检，个；真钱和回测同向的比例（`登记.json`） |
| 5 上最小仓（待自动换版） | 丞相自动换版，每小时第 7、22、37 分 | main 的策略、配置、`compose.yaml`、`ops/risk` | 丞相现场 | 四处摘要和 main 相同，守护 `ready` | 下一根小时线收线 | 换回或一天没换上，写 `risk/events/`，经第 8 环，大将军 | 合并到读回，分钟（`risk/deploy.json`） |
| 6 到点开平仓（已运行，待接撤下配置） | 丞相 Freqtrade | K 线、资金费、`risk/.writer`、配置里的「撤下」 | `tradesv3.sqlite` | 第 9 环差异为 0 | 守护每分钟导出一次 | 守护写 `risk/events/`，经第 8 环，大将军 | 收线到发单，秒；漏单，笔（`risk/replay-日期.json`） |
| 7 结账（待接导出） | Freqtrade 按实付手续费和资金费结，丞相守护每分钟导出 | `tradesv3.sqlite` | `risk/trades.json` | 平仓 2 分钟内有净额 | `ops.backup` 60 秒取一次 | `ops.backup` 见 15 分钟没更新，看板，大将军 | 平仓到取回，分钟；和交易所流水的差，USDT（`trades.json`） |
| 8 取回记账（待接自动入账） | `ops.backup`、`ops.board book` | `risk/trades.json`、`risk/replay-*.json`、`risk/events/` | `策略库/真钱/`、`登记.json`「真钱」（净额、`cost_bp`）、看板 | 已平笔数等于台账条数 | 新的交易编号碰 `wake` | 取不到，看板记异常，大将军 | 平仓到入账，小时；真钱净收益，USDT（「真钱」） |
| 9 对答案（待接通） | 丞相 `replay.py`，每天 00:20 UTC | 交易库、现场策略和配置、当天行情 | `risk/replay-日期.json` | 差异为 0 | 有差异写 `risk/events/`，经第 8 环 | 大将军 | 不符，笔（`risk/replay-日期.json`） |
| 10 喂回成本（待接通） | `screen.py` 的 `toll()` | `登记.json`「真钱」的 `cost_bp` | 新目录 `每边N/` | 满 30 个 `cost_bp` 后，N 等于实测成本 | 第 1 环下一轮自己换目录 | 第 1 环的 1 小时 | 每边成本，基点（目录名的 N） |

目前由大将军登记独验结果、合并和部署。第 1 至 3 环的超时唤醒、第 4 环的重算 workflow、第 6 至 9 环的逐笔回放、交易导出和 `ops.board book` 尚未接通。现有备份和看板继续运行。

## 从 main 部署

1. 两机确认 main 提交和文件摘要。Mac mini 按 [launchd 定义](ops/launchd/) 安装已启用的任务，把 `@HOME@` 换成用户目录。盘口任务等挂单研究重开再启用。
2. 丞相用 [Compose](ops/compose.yaml) 钉住的镜像和本机凭据，核对 `show-config` 和 `list-strategies`。按 [AGENTS.md](AGENTS.md) 验收后使用基础配置运行。
3. **演练：** 守护代码变了，先照 [ops/compose.drill.yaml](ops/compose.drill.yaml) 开头的命令跑一遍，不碰正式的库和账。
4. 换版前备份 SQLite，核对持仓、委托、止损和锁，沿用现有交易库与风险状态。换完读回镜像、策略、配置、进程和交易所状态，记入看板。
