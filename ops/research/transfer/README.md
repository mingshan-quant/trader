# 下跌卖压跨币迁移

**不扩币，不加倍。** FailedBounce 和 SP02 沿用 32e5435 的策略、逐仓一倍、原生 min_stake 及 MARK 止损。复用已经揭示的 25 币开发数据，与空仓比较。已事先固定下列窗口、全部币和两种占槽，不选胜出子集。任一时段、任一占槽方式为负，就不声称稳定跨币优势。没有新独验，原 AAVE 独验与生产范围不变。

### 复现

在仓库根目录使用 Freqtrade 2026.11。数据目录 data/binance/futures 下按 [125 个文件摘要](data.sha256) 核实行情。原生市场规则会变，需对照[本次模拟明细](breadth.csv)核实入场量和时刻。用不同的新目录分别跑每一组。

```sh
D=ops/research/transfer
U=$(mktemp -d)
freqtrade backtesting --userdir "$U" -c user_data/config-production.public.json -c ops/research/R-FB01/research.json -c "$D/coins.json" --strategy-path "$PWD/user_data/strategies" --strategy-list FailedBounce SP02 --datadir "$PWD/data/binance" --timerange 20240401-20240812 --timeframe-detail 1m --fee 0.0005 --export trades --max-open-trades 1 --cache none
python user_data/adverse.py "$U"/backtest_results/*.zip "$PWD/data/binance" FailedBounce 1200 "$(cat "$D/months.json")" 5
```

将区间换为 20240813-20241101，占槽上限分别取 1、25。分别复算两策略。UTC 8 月 12 日缺 MARK，排除。首段从 4 月 5 日 06 时完成 102 根预热，次段从 8 月 13 日 00 时开始。两策略分别运行，各自按白名单顺序处理同钟冲突。账户费率回执中 25 币市价每边均为 5 bp。原生成交记录 606 行，去掉同币同钟重复后 453 组，共 124 个入场日，不能当 606 个独立样本。

### 执行成本

[历史步长](months.json) 用原生 get_tick_size_over_time 对各币 1h 合约线计算，仅用于 2024 年 4–10 月，其它窗口须重算，按入场 UTC 月取值。仅 APT 变档。当前价格步长与回测止损价不一致 116 行，历史月度步长不一致 0 行。原生净额是全组。其余列仅计有同期可证成交价的行，金额为模拟 USDT，bp 用复算净额除这些行入场名义总额。费为不利价两腿手续费，资金费取原生逐笔有符号值一次。

|窗口|策略|槽|有价/原生|原生净额|不利毛额|费|资金费|有价净额|bp|
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|
|前|FailedBounce|1|26/26|−0.971825|−1.607702|0.273405|0.019643|−1.861463|−68.29|
|后|FailedBounce|1|19/19|−1.604073|−1.693308|0.242616|0.013731|−1.922194|−79.51|
|前|FailedBounce|25|47/47|−0.831394|−1.783692|0.477466|0.033582|−2.227576|−46.74|
|后|FailedBounce|25|33/33|0.260705|0.052752|0.388175|0.023480|−0.311943|−8.04|
|前|SP02|1|67/67|5.204931|4.974935|0.594621|0.055888|4.436202|74.29|
|后|SP02|1|41/41|−1.404506|−1.979211|0.412017|0.005902|−2.385326|−58.03|
|前|SP02|25|263/263|−0.931631|−3.113972|2.553716|0.196292|−5.471397|−21.44|
|后|SP02|25|110/110|4.616959|3.687237|1.140013|0.051834|2.599058|22.76|

后段 SP02 两组各含同一笔 0.6 APT 空单。[原表](https://github.com/mingshan-quant/trader/blob/0fb2b4cb4c0159f83ac87a97931995139228d50e/ops/research/transfer/breadth.csv)因 2024-10-28 21:00 UTC 分钟线无量留空。币安 [逐笔](https://data.binance.vision/data/futures/um/daily/trades/APTUSDT/APTUSDT-trades-2024-10-28.zip)和同日 aggTrades 均有成交。核各自 .CHECKSUM，以 Freqtrade 2026.11 trades_to_ohlcv 分钟聚合，01:00 最低 9.1035，21:00 最高 9.1542（1265 笔、728 组）。原始分钟线会触发无量报错。回测后仅在复算副本替换该退出柱，开高低收量为 9.1196、9.1542、9.1196、9.1487、36608.8。持时 MARK 最高 9.2648024，未触止损。原生 +0.06854397 保留，不利净 −0.03481971 USDT。

保留原生占槽、资金费与交易。606 行中 85 行的 MARK 退出边界与原生时刻有差别，10 行跨 UTC 八小时区间。未重放另一条交收与占仓路径。

### 核对逐笔表

每行 net = gross − fee + funding。按入场日剔除最佳日，后段 SP02 的 25 槽净额为 −6.632897 USDT。

```sh
sqlite3 :memory: <<'SQL'
.mode csv
.import ops/research/transfer/breadth.csv trades
SELECT run,strategy,count(*),sum(native),sum(funding),sum(net),10000*sum(net)/sum(qty*entry)
FROM trades GROUP BY run,strategy;
SQL
```

### 首笔后共用一个交易进程的归属

仅验证归属，未启用组合。两题均在 UTC 01:00 做空，仓量、持时、止损相同。组合在 populate_entry_trend 写 enter_tag，由一个 Freqtrade 按冻结白名单顺序占槽。

同币同钟同向的机会将只发一笔最小量，标签列出双方，单列共享，不分别记作候选净增量。退出按事前指定的主规则 FailedBounce。反向冲突跳过。两类冲突在这批数据各 0 次，均待单独验证。退出不同的其他候选须先确定归属并以组合版本复验。

原生 2026.11 在 populate_entry_trend 之前会清空 enter_tag。先在指标阶段写标签的四组均丢失标签，改在入场回调写入后四组通过。下表以原试验 25 槽的逐笔表为输入，按同币同钟取并集，单槽再按白名单顺序取当时能开仓的一币。与隔离组合的原生导出比对，开平时间、数量、方向、价格、两端费率、资金费、退出原因、净额及归属均一致。无新增独验或真钱样本。

|时段|槽|FailedBounce|SP02|合计|
|---|---:|---:|---:|---:|
|前|25|47|263|310|
|后|25|33|110|143|
|前|1|15|60|75|
|后|1|12|37|49|

累计迁移比较单列双币 2 组和本次 8 组。标签修正前后各 4 组为工程核对。与历史列、参数搜索分别登记，均不按独立题相加。不能从这组占槽差异推断已有稳定净优势。
