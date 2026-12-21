# 明山量化

用 Freqtrade 研究和运行币安 U 本位永续合约策略。

## 目录

- [施工令](Dajiangjun.md) 是现行版本。[AGENTS.md](AGENTS.md) 提供入口和摘要。
- [user_data](user_data/) 放配置、正式策略 FailedBounce、研究策略 SP02 和不利价复算。[研究目录](ops/research/) 放登记、结果与证据索引。Mac mini 项目根目录的 `策略库/<策略编号>/` 存本机复现包，`明山看板.md` 显示进展。
- [全停](ops/risk/) 负责净值、锁和撤平。[ops](ops/) 还包含异机备份、看板和后台派工。
- [tests](tests/) 放测试与离线切片，[.github](.github/) 放 CI、预算和 PR 模板。

## 从 main 部署

1. 两机核对已审提交与文件摘要。Mac mini 按 [launchd 定义](ops/launchd/) 安装派工和备份，将 `@HOME@` 换成用户目录。
2. 丞相用 [Compose](ops/compose.yaml) 的固定镜像和本机凭据，核对 `show-config` 和 `list-strategies`。仅首次上线前空仓空单且未建账时可叠加[演练配置](ops/compose.drill.yaml)，同项目暂停入场，另挂演练交易库与风险卷。演练账不得转为实盘账。
3. 按施工令验收后使用基础配置运行。换版前备份 SQLite 并核持仓、委托、止损和锁，沿用当前交易库和风险状态。读回镜像、策略、配置、进程及交易所状态，记入看板。
