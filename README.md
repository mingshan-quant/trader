# 明山量化

用 [Freqtrade](https://www.freqtrade.io) 在币安 U 本位永续合约上验证交易策略。扣掉手续费、资金费和滑点，每季末核算真钱净收益的 95% 置信区间。下限大于零才达标，笔数不足记「未判定」。

**真钱去哪看**　看本机的明山看板（Mac mini 上的 `明山看板.md`）。[台账](ops/research/登记.json)记已核平的交易和独立检验结果。

**谁在干活**　明山定目标和硬线，大将军管开发、合并和运维，军师审查，御史找反例和数据，丞相跑实盘。

**钱怎么保**　逐仓交易，止损挂在交易所，账对不上就不加风险，含浮盈亏的单位净值从峰值回撤 20% 触发全停。

远价限价买单 [DeepBid #497](https://github.com/mingshan-quant/trader/issues/497) 暂未启用。

**东西在哪**　[策略和配置](user_data/) · [研究](ops/research/) · [守护和全停](ops/risk/) · [换版](ops/deploy/) · [派工](ops/dispatch/) · [定时任务](ops/launchd/) · [备份](ops/backup.py) · [看板和入账](ops/board.py) · [测试](tests/)

**规矩在哪**　看 [AGENTS.md](AGENTS.md)。试最小仓先登记「规则基线」，走第 5 步。加大仓位须先通过独立检验，真钱净额为正且逐笔对得上，最后再过封存检验。

<details>
<summary>工作流程表</summary>

任何市场、任何打法都可以研究。大将军、军师和御史各自独立列出多个问题，再比较钱从谁来、为什么以后还有。先数独立日，再登记样本、对照、成本、进出规则和及格线，最后才看成绩。扣完成本不赚就写不赚。

旧数据可以提真正不同的问题。同一份数据上试过的题越多，及格线越严。看过成绩不改题，判停不改名重考。复核判停题只按 [AGENTS.md](AGENTS.md) 规定的原题、原参数和新日期执行。

开发检验目录为本机的 `策略库/screen-官方宏观/`。下面第 1、3 步写的是 `screen.py` 能表示的策略。限价单、事件、价差、波动率等需要另写程序时，成本、分段、对照和及格线同样严格。实际运行以两机回执为准。

`ci` 和 `junshi-shencha` 都绿、已交反例判完才入队。换版一次一份，读回版本、持仓、止损和守护都对，才能进下一份。

| 步 | 谁做 | 读 | 写 | 算做成 | 下一步 |
| --- | --- | --- | --- | --- | --- |
| 1 出题 | launchd 通过 `screen.sh` 运行 `跑满.py` | `策略库/料/<类>.py`、开发检验目录的 `panel.npz` 和台账 | 开发检验目录 `<类>/每边N-摘要/考过.txt`、`策略库/screen/挑.txt` | `挑.txt` 有这一类的结论 | 「能送」且未停、未登记独立检验，`ops.backup` 碰 `wake` |
| 2 准备研究数据 | 三家各自提题，大将军接续 | 核台账、在途任务和可用日期，确认当时能取得数据 | 先数独立日，再登记依据和规格。适用时按 `screen.py` 的 `wear` 写入 `策略库/料/<类>.py` | 写明样本、对照、能改哪个决定和什么算输。适用时 `screen.py check` 退出 0 | 已登记的题接第 1 步或专用程序。结论先入台账，合入后再清数 |
| 3 复核开发检验通过的题 | 大将军 | `挑.txt` 的原规格，按 `screen.py native` 分别跑第 0、1、2 段 | 开发检验目录 `<类>/native-段号/` 和台账「策略索引」 | 三段交易对得上，前视检查无偏差，`check` 退出 0。不利价核算用一分钟明细和 `user_data/adverse.py` | 复核通过，先登记再走第 4 步。看护一直在看板报，直到登记独立检验 |
| 4 独立检验 | GitHub 的 `recheck.yml` 用公开归档重算 | 「独验」「独验登记」及登记提交里的策略和回测配置 | 大将军在 PR 里写结果，工作流只核对 | 笔数、不利价净额、单侧 p 值与登记相符，通过者还须满足登记的门槛 | 独立检验只决定能不能加大仓位。封存检验和加大仓位待接通，有标签过了前两关再做 |
| 5 上最小仓 | 大将军核准入，丞相按 main 换版 | 台账「规则基线」、加大仓位条件与撤下条件，策略、配置、守护及部署文件 | 丞相现场、`risk/deploy.json` | 已核账户，策略能加载，拟发最小仓，全停演练通过 | 丞相每小时第 7、22、37 分检查换版，读回无误后按信号交易 |
| 6 到点开平仓 | 丞相 Freqtrade | 策略所需行情、`risk/.writer` 和配置里的「撤下」 | `tradesv3.sqlite` | 逐仓，按策略信号整笔进出，止损足额，退出始终可用 | 守护每分钟导出一次 |
| 7 导出交易记录 | 丞相守护每分钟导出 | Freqtrade 的 `trades()` 和 `status()` | `risk/trades.json` | 已平仓记录和当前持仓都在同一份快照里 | `ops.backup` 每 60 秒取一次 |
| 8 取回和核账 | `ops.backup` 取回，大将军用 `ops.board book` 核账 | 交易快照、交易所流水、换版和回放记录、`risk/events/` | `策略库/真钱/trades.json`、`策略库/真钱/交易库/`，台账「真钱」记实付净额和 `cost_bp` | 只记已平且核平的交易，未平账的单列 | 同一编号首次成交（含部分成交）或首次收到平仓时间，`ops.backup` 碰 `wake` |
| 9 实盘对账 | 丞相 `replay.py`，每天 00:20 UTC | 交易库、现场策略和配置、回放时段的行情 | `risk/replay-日期.json` | 逐笔核对，没有不符或未知的记录 | 异常写 `risk/events/`，经第 8 步取回，未知项由看护提醒 |
| 10 更新成本 | 大将军 | 台账「真钱」的 `cost_bp` 和筛选用的每边成本 | 成本有据可调时，提 PR 更新研究参数 | 新旧成本与实付逐项核过，费率和滑点不重复计 | 第 1 步按新成本换目录 |
| 旁 反例审查 | 御史，launchd 启动 `ops.dispatch.yushi` | `online/待审.json`、硬线、台账和候选数据源 | `策略库/御史/做过/`，能重放的另存 `活/` | 在隔离副本重跑，有可复核的结果 | 已交反例交独立审查人重放。核实的新数据接第 2 步 |

</details>

<details>
<summary>从 main 部署</summary>

1. **Mac mini**　在仓库根目录运行 `sh ops/launchd/install.sh` 生成六份 plist，从输出的临时目录中只把已启用的任务装到 `~/Library/LaunchAgents/`。
2. **丞相**　币安私钥只放丞相。迁机沿用交易库、净值、峰值和锁。仅全新账户首次建账，先跑 `docker compose -f ops/compose.yaml run --rm guard --init`，打印 initialized 且全停演练通过再 `up -d`。定时换版和实盘对账照 [mingshan-deploy.service](ops/deploy/mingshan-deploy.service) 开头装，以后自动换版。
3. **升级 Freqtrade**　更新 `ops/compose.yaml` 的镜像。合入当天，Mac mini 的 `策略库/screen/env`、`$HOME/Library/Application Support/mingshan-quant/ft` 和 `/Users/Shared/yushi/env` 都装同一版。逐个核 `BouncePair.py` 接管的原生方法，原生已经做到的删掉。
4. **丞相坏了，换一台**。先停旧机，确认旧程序不能再下单，核实交易所的持仓和止损。新机沿用第 2 条的账户限制，出口 IP 和本人验证由明山处理。
   1. **挑副本**。Mac mini 每分钟核对新委托和成交量，有变化就抄库，平时每小时一次。库损坏、已成交的单子缺失或成交量回退、委托找不到所属交易，都保留旧库。`策略库/真钱/交易库/日期.sqlite` 按日本日期每天一份，留最近 30 份。复制最新一份，在明山量化目录把副本的绝对路径记为 `COPY`，用 `策略库/screen/env/bin/freqtrade show-trades --db-url "sqlite:///$COPY" --print-json` 核对未平仓的合约、方向、数量和止损单号。库为空却有仓，或两边对不上，先查清，防止老仓被当成库外仓。
   2. **先放库和账**。新机建 `~/runtime/state`、`~/risk/events`、`~/exchange`，把交易库副本放成 `~/runtime/state/tradesv3.sqlite`。从 Mac mini 的 `halt-backup-v5/` 取同一代的 `journal.ndjson`、`.tip` 和已有的 `halt`、`continuity`，连同 `策略库/真钱/risk/deploy.json` 放进 `~/risk/`。核对指纹、峰值和锁。若归档中断留下 `.tip.next`，只有它与当前账重算的摘要一致，才可用它补齐本代 `.tip`。锁只有一串指纹时，按原样保留。只有收到明山本人解除的对应回执、核对同代账和指纹并确认旧锁已撤下，备份程序才交接这份锁。归档未完成或无法证明连续时保持停开，断档和全停只由明山处理。不要运行 `guard --init`。
   3. **回撤判定记录**。有 `.line` 时另核摘要和前指纹，确认属于这一代才原名带回 `~/risk/.line`，只供断档判线。不得用它替换主账、指纹或锁。执行 `chown -R 1000:1000 ~/runtime ~/risk`。
   4. **只起 Freqtrade**。运行 `docker compose -f ops/compose.yaml up -d freqtrade`。确认它报的仓和币安一致，止损足额且单号相符，再运行 `docker compose -f ops/compose.yaml up -d guard`。
   5. **读回**。核对净值、峰值和锁没有回退。正常时守护报 `ready`，全停时核对 `halt` 或 `flat` 和交易所读数，断档时保持停开。再照第 2 条安装定时换版和实盘对账。

</details>
