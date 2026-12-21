# 明山量化

用 Freqtrade 研究和运行币安 U 本位永续合约策略。Mac mini 负责研究与工程，丞相负责交易和全停。候选的历史模拟、上线资格和实际成交分别记录。

## 目录

- [施工令](Dajiangjun.md) 与 [协作手册](AGENTS.md) 定义职责和验收依据。
- [user_data](user_data/) 放公开配置、[自包含策略文件](user_data/strategies/FailedBounce.py) 和 [不利价复算](user_data/adverse.py)。配置选用 FailedBounce，[SP02](user_data/strategies/SP02.py) 用于研究复现。
- [ops/research](ops/research/) 放登记、结论和在用证据。退役明细按链接从冻结提交取回。
- [ops/risk](ops/risk/) 算账户净值、保存全停锁并协调撤平。[backup.py](ops/backup.py) 异机留存，[board.py](ops/board.py) 更新本机看板，[dispatch](ops/dispatch/) 接续后台工作。
- [tests](tests/) 放回归测试和 FailedBounce 离线行情。[.github](.github/) 放检查流程、代码行数预算和 PR 模板。

## 从 main 部署

1. 两机只取已审合入 main 的同一提交，核对提交号与文件摘要。Mac mini 按 [launchd 定义](ops/launchd/) 安装派工和独立备份，将 `@HOME@` 换成实际用户目录。
2. 丞相使用 [Compose 定义](ops/compose.yaml) 固定的官方镜像。私有配置仅在丞相提供凭据与 REST 认证。守护通过同一 Compose 网络内的服务名访问 8080，两个容器均不发布端口。交易库、份额、峰值和锁使用持久卷。换版前用 SQLite 备份交易库，核对持仓、挂单、止损与锁，重启不重建份额。
3. 用 `show-config` 和 `list-strategies` 核对实际配置与策略。按施工令完成隔离演练和适用验收，再启动同机守护及唯一交易进程。对照 main 读回镜像摘要、策略、配置、进程和交易所状态，写入明山看板。
