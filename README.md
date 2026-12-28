<div align="center">

# 明山量化

**一个 AI 写，一个审，一个专挑毛病，再用真钱小仓去验证**

币安 U 本位永续合约　·　底层是 [Freqtrade](https://www.freqtrade.io)　·　赚没赚，只看真钱账

[怎么转](#怎么转)　·　[谁在干活](#谁在干活)　·　[钱怎么保](#钱怎么保)　·　[去哪看](#去哪看)

</div>

---

## 怎么转

| 步 | 做什么 | 怎样算过 |
|:---:|---|---|
| **1 找** | 一份新数据只考一道事先写死的题，扣掉手续费、滑点和资金费 | 扣完成本是正的，还比瞎猜高出一大截 |
| **2 上** | 用交易所允许的最小数量，下真单 | 上线前检查全齐，当天就上 |
| **3 记** | 每笔成交入账，和回测逐笔对 | 对得上，差在哪说得清 |
| **4 考** | 想加仓时，换一段没看过的行情独立检验 | 赚得足够明显，不像是碰运气 |
| **5 改** | 把真实成本和输赢喂回第 1 步 | 新的赢过旧的，才换掉旧的 |

## 谁在干活

| 谁 | 在哪 | 管什么 |
|---|---|---|
| **明山** | 人 | 定目标和硬线，出入金，本人验证 |
| **大将军** | Mac mini 上的 Codex | 写策略和工具，派活、合并、运维，守真钱 |
| **军师** | Mac mini 上的 Claude Code | 审大将军写的，不审自己写的；大将军没额度，接着写不碰真钱的 |
| **御史** | Mac mini 上谷歌的 `agy` | 只挑毛病、找新数据，给出能重跑的反例；军师没额度、或是军师写的，由它审不碰真钱的 |
| **丞相** | 云服务器，没有 AI | 只跑实盘、全停、换版和对答案 |

哪家停了，别家照干。碰真钱的只认大将军写、军师审，缺谁等谁。三家全停，实盘、守护和考场照跑。

## 钱怎么保

- **跌 20% 全停**：净值从最高点跌 20%，马上停开仓、撤单、平仓，只有明山能解除。这是触发线，不是亏损上限。
- **先用最小仓**：没证明过的策略，每次只开最小数量，不加仓。只有以太坊看涨这一仗例外，最多投 1000 U。
- **一仓一算**：用逐仓，一个仓位出事，不拖垮整个账户。
- **一直有止损**：每个仓位在交易所都挂着止损单，补不上就平掉。
- **看不清就不加**：权益、持仓、订单对不上，只减不加。
- **钥匙不外放**：币安钥匙只在实盘服务器上，提现永远关着。

## 去哪看

| 想知道什么 | 看这里 |
|---|---|
| 真钱累计赚了多少，今天走到哪、卡在哪 | Mac mini 上的 `明山看板.md`，不在这里 |
| 每一笔真钱，哪些策略和新料考过、没考过 | [登记.json](ops/research/登记.json) |
| 在跑的策略和配置 | [user_data](user_data/)，标签都在 `BouncePair.py` 一个类里。实际跑哪一版，看 Mac mini 的 `策略库/真钱/risk/deploy.json` |
| 全停、守护、解锁、对答案 | [ops/risk](ops/risk/) |
| 丞相换版和定时任务 | [ops/deploy](ops/deploy/) |
| 派审查、待审名单、发审查结论；御史干的活和它的墙（`yushi.py`、`yushi.sb`） | [ops/dispatch](ops/dispatch/) |
| Mac mini 的定时任务、解锁网页 | [ops/launchd](ops/launchd/) |
| 取丞相的数、看停没停；看板、入账 | [backup.py](ops/backup.py)；[board.py](ops/board.py) |
| 出题、打分；真钱核账（`流水.py`、`整圈.py`） | [ops/research](ops/research/) |
| 每个 PR 查什么；测试 | [.github](.github/)；[tests](tests/) |
| 全部规矩 | [AGENTS.md](AGENTS.md)，只此一份 |

> 这里记录的是试验过程，不是投资建议。

---

<details>
<summary>给 AI 用的：整圈接线表（人不用看）</summary>

标「待接通」的是目标。实际运行以两机回执为准。考场是 `策略库/screen-官方宏观/`，写在 `ops/launchd/screen.sh`。Mac mini 的 `策略库/` 和 `明山看板.md` 不入库。

| 环 | 谁做 | 读 | 写 | 算做成 | 下一环怎么醒 | 卡住谁先知道 | 每天的数；反向数（从哪读） |
|---|---|---|---|---|---|---|---|
| 1 出题 | launchd 通过 `screen.sh` 反复跑 `跑满.py` | `策略库/料/<类>.py`、考场的 `panel.npz`、`登记.json`「开发」「独验登记」「真钱」 | 考场 `<类>/每边N-摘要/考过.txt`，`策略库/screen/挑.txt` | `挑.txt` 有这一类的一行 | 这类的结果是「能送」，没停也没登记独验，`ops.backup` 碰 `wake` | 已有成绩超过 2 小时没更新，`ops.backup` 碰 `wake`，大将军 | 成绩，比对照高几个标准差（`挑.txt`）；一天考了几类（`登记.json`「开发」） |
| 2 写新料 | 大将军，一类一个文件，几类同时写 | `策略库/新料/<类>/` 下好的数，写法见 `screen.py` 的 `wear`。选题先看 `登记.json`「开发」的「数据全图」，走死的那格不开，除非写明以前没有的是哪份数；开下以前拿网址、合约在 `登记.json`、`策略库/料/*.py`、`策略库/新料/*/*.py` 里 `grep -iF`，下过的不再下；新的先下 3 天，`取数` 返回的表小时对得上、有数、都大于零，再下整包 | `策略库/料/<类>.py`；能送的，这个文件先单独合进 `ops/research/料/`，再提登记和策略；停了的把 `考过.txt` 那一行贴进 `登记.json`「开发」，合入后跑 `策略库/清数.py` | 「源」「理」「题」写好，`screen.py check` 退出 0，再放进 `策略库/料/` | 第 1 环下一轮自己考 | `check` 退出 1，写手；考场空着，大将军 | 下好等着考的，类（`策略库/料/`） |
| 3 复核能送的题 | 大将军。`ops.backup` 在 `策略库/screen/挑.txt` 看到「能送」就唤醒大将军，当场跑 `策略库/screen/env/bin/python ops/research/screen.py 策略库/screen-官方宏观 native 料文件 段号 规格…`，段号 0、1、2 各一次，几个规格可以一起给 | `挑.txt` 列的规格 | 考场 `<类>/native-段号/`，过一天自动删，要留的抄进 `策略库/<规格>/`。`登记.json`「策略索引」 | `native` 三段打印的「对不上」为 0，第 0 段打印的前视无偏差，`check` 退出 0。不利价净额为正另算：带 `--timeframe-detail 1m` 跑原生回测，结果交给 `user_data/adverse.py` | 四样全过，派工派写手把它写进生产策略、记进「规则基线」，走第 5 环 | 复核超时提醒待接通 | 能送到核完，小时（`挑.txt`、`策略库/<规格>/`） |
| 4 独立检验 | GitHub 的 `recheck.yml` 用公开归档重算 | PR 新增或改动的「独验」和同题「独验登记」。策略和回测配置取自登记的提交 | 大将军在 PR 里写 `登记.json`「独验」。工作流只核对，不回写 | 笔数、不利价净额、单侧 p 值与登记对得上。判过的还要再过线 | `ci`、`junshi-shencha` 都绿就进合并队列，丞相不用换版的程序自动入队，其余大将军入队。独验只管加仓 | PR 红，写手 | **PR 开到合并，小时**；合入后退回，次（`git log`）。过检，个；真钱和回测同向的比例（`登记.json`） |
| 5 上最小仓 | 丞相自动换版，每小时第 7、22、37 分 | main 的策略、配置、`compose.yaml`、`ops/risk` | 丞相现场、`risk/deploy.json` | 四处摘要和 main 相同，守护状态核对通过 | 下一根小时线收线 | 坏版写 `risk/events/`。main 这四处改后满 3 小时仍不一致，`ops.backup` 提醒大将军 | 合并到读回，分钟（`risk/deploy.json`） |
| 6 到点开平仓 | 丞相 Freqtrade | K 线、主动买入额、盘口日包、资金费、`risk/.writer`、配置里的「撤下」和「分步」 | `tradesv3.sqlite` | 第 9 环差异为 0 | 守护每分钟导出一次 | 守护写 `risk/events/`，经第 8 环，大将军 | 收线到发单，秒；漏单，笔（`risk/replay-日期.json`） |
| 7 导出交易记录 | 丞相守护每分钟导出 | Freqtrade 的 `trades()` 和 `status()` | `risk/trades.json` | 已平仓记录和当前持仓都在同一份快照里 | `ops.backup` 每 60 秒取一次 | 超过 15 分钟没更新，`ops.backup` 在看板提醒大将军 | 开仓成交、当前持仓，笔（`trades.json`） |
| 8 取回和核账（自动入账待接通） | `ops.backup` 自动取回。大将军每笔跑 `ops.board book`，日本时间每天首轮汇总前一天已核平的交易，有新增才提，一天一个 PR | 交易快照、换版和回放记录、`risk/events/`。核账另查交易所流水 | 快照存到 `策略库/真钱/trades.json`，交易库副本存到 `策略库/真钱/交易库/`。`book` 把实付净额和 `cost_bp` 写进待提 PR 的 `登记.json`「真钱」 | 只记已平仓且核平的交易。没核平的单列，不挡其他笔 | 同一编号首次有成交（含部分成交）或首次收到平仓时间，`ops.backup` 碰 `wake` | 守护告警上看板。没核平的由大将军重跑 `book` | 已平待入账，笔（看板）。真钱净收益，USDT（台账「真钱」） |
| 9 对答案 | 丞相 `replay.py`，每天 00:20 UTC | 交易库、现场策略和配置、回放时段的行情 | `risk/replay-日期.json` | 没有不符或未知的记录 | 不符、超过最小仓或份数、收线后超过 30 秒才发单，写 `risk/events/`，经第 8 环。未知由看护数出笔数叫大将军，换版前的不算 | 大将军 | 不符，笔（`risk/replay-日期.json`） |
| 10 喂回成本 | 大将军改 `screen.py` 的 `SLIP` 一个数（新的每边成本减 `FEE`），提 PR | `登记.json`「真钱」的 `cost_bp` | 新建 `每边N-摘要/` | 至少 30 个成本值，均值加两倍标准误比当前每边成本高 2 基点以上才改 | 第 1 环按新成本换目录 | 出题停滞看第 1 环 | 每边成本，基点（目录名的 N） |
| 旁 挑毛病 | 御史，launchd 常驻 `ops.dispatch.yushi` | `online/待审.json`、`AGENTS.md`「硬线」、`登记.json`「开发」、`策略库/料/`、`策略库/新料/` | `策略库/御史/做过/`，一件一个；站得住的另存 `活/`，一条一个。找到的数和脚本在 `/Users/Shared/yushi/data/` | 「命令」在干净克隆、在墙里重跑退出 0；硬线的，再起一个会话也驳不倒 | 碰 `wake`。大将军在墙里重放，真的挪进 `成立/`，假的挪进 `不成立/`，都写上「为什么」；成立的料接第 2 环。碰真钱的 PR 入队前，先清完它名下的 | 额度读不出、没登录，看板写明。`活/` 里有没重放的，`ops.backup` 提醒大将军 | 剩几成（看板）；两周里成立几条（`成立/`） |

</details>

<details>
<summary>给 AI 用的：从 main 部署</summary>

1. **Mac mini：** 在仓库根目录运行下方命令，按 [launchd 定义](ops/launchd/) 生成六份 plist。从输出的临时目录中，只把已启用的任务装到 `~/Library/LaunchAgents/`。
2. **丞相：** 密钥只放本机。迁机沿用交易库、净值、峰值和锁。仅全新账户首次建账，先跑 `docker compose -f ops/compose.yaml run --rm guard --init` ，打印 initialized 且全停演练通过再 `up -d`。定时换版和对答案照 [mingshan-deploy.service](ops/deploy/mingshan-deploy.service) 开头装，以后自动换版。
3. **升级 Freqtrade：** 只改 `ops/compose.yaml` 镜像那行。合入当天，Mac mini 的 `策略库/screen/env` 和 `~/Library/Application Support/mingshan-quant/ft/` 装同一版。
4. **丞相坏了，换一台**。先停旧机，确认旧程序不能再下单，核实交易所的持仓和止损。新机沿用第 2 条的账户限制，出口 IP 和本人验证由明山处理。
   1. **挑副本**。Mac mini 每分钟核对新委托和成交量，有变化就抄库，平时每小时一次。库损坏、已成交的单子缺失或成交量回退、委托找不到所属交易，都保留旧库。`策略库/真钱/交易库/日期.sqlite` 按日本日期每天一份，留最近 30 份。复制最新一份，在明山量化目录把副本的绝对路径记为 `COPY`，用 `策略库/screen/env/bin/freqtrade show-trades --db-url "sqlite:///$COPY" --print-json` 核对未平仓的合约、方向、数量和止损单号。库为空却有仓，或两边对不上，先查清，防止老仓被当成库外仓。
   2. **先放库和账**。新机建 `~/runtime/state`、`~/risk/events`、`~/exchange`，把交易库副本放成 `~/runtime/state/tradesv3.sqlite`。从 Mac mini 的 `halt-backup-v5/` 取同一代的 `journal.ndjson`、`.tip` 和已有的 `halt`、`continuity`，连同 `策略库/真钱/risk/deploy.json` 放进 `~/risk/`。核对指纹、峰值和锁。若归档中断留下 `.tip.next`，只有它与当前账重算的摘要一致，才可用它补齐本代 `.tip`。锁只有一串指纹时，按原样保留。只有收到明山本人解除的对应回执、核对同代账和指纹并确认旧锁已撤下，备份程序才交接这份锁。归档未完成或无法证明连续时保持停开，断档和全停只由明山处理。不要运行 `guard --init`。
   3. **判线附档**。有 `.line` 时另核摘要和前指纹，确认属于这一代才原名带回 `~/risk/.line`，只供断档判线。不得用它替换主账、指纹或锁。执行 `chown -R 1000:1000 ~/runtime ~/risk`。
   4. **只起 Freqtrade**。运行 `docker compose -f ops/compose.yaml up -d freqtrade`。确认它报的仓和币安一致，止损足额且单号相符，再运行 `docker compose -f ops/compose.yaml up -d guard`。
   5. **读回**。核对净值、峰值和锁没有回退。正常时守护报 `ready`，全停时核对 `halt` 或 `flat` 和交易所读数，断档时保持停开。再照第 2 条安装定时换版和对答案。

```sh
# launchd
(
    set -e
    out=$(mktemp -d "${TMPDIR:-/tmp}/launchd.XXXXXXXX")
    render_plist() {
        sed "s/@NAME@/$1/g; s/@ARG@/$3/g; s|@HOME@|$HOME|g" "ops/launchd/$2.plist" > "$out/org.mingshan.quant.$1.plist"
    }
    for job in screen unlock; do render_plist "$job" "org.mingshan.quant.$job" ""; done
    render_plist backup dispatch.template ops.backup
    render_plist check dispatch.template ops.dispatch
    render_plist junshi dispatch.template ops.dispatch.roster
    render_plist yushi dispatch.template ops.dispatch.yushi
    echo "$out"
)
```

</details>
