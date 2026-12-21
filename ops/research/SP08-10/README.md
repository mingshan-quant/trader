# 急跌后的承接与挤压

2024 年 4 至 7 月 UTC 开发，未开独验。沿用 SP05 至 SP07 的 common.csv 和币安 AAVEUSDT 永续小时线。SP08、09 均按 a 前 24 个已闭小时收开比最低的一根定位，平手取最早。各组对比其余交易。超额指固定 20 小时 AAVE 减 BTC、ETH、SOL 收益中位数。金额均为历史模拟 USDT。

- SP08 按基础币成交量与主动买量计算。挤压代理仅 2 笔，超额中位 +0.7530% 对 −0.0665%，止损 0/2 对 9/44，单笔下端 +0.378668 对 +0.040660，预期未获支持，停止。
- SP09 下影长于实体的阴线 3 笔，超额中位 +0.3455% 对 −0.1155%，止损 2/3 对 7/43，单笔下端 −0.144727 对 +0.069315。方向吻合，仅作线索。
- SP10 按登记另测承接失守。原生 10 笔 −0.124449，与全跌日 57 笔按入场、数量、原生退出及损益对齐后复用原逐笔成本，合计下端 −0.310402。逆行中位 1.3535% 低于基线 2.1512%，单笔下端 −0.031040 低于 +0.055818，停止。未反选任何组。

### 复核主动量

[逐小时主动买量](https://github.com/mingshan-quant/trader/blob/21acfefc4dbc631acba78e2905df02a579cf5905/ops/research/SP08-10/taker-buy.csv) 用 UTC 开始毫秒与仓内 tests/fb/futures/AAVE_USDT_USDT-1h-futures.feather 对齐。取 [common.csv](https://github.com/mingshan-quant/trader/blob/3586e5e9b4a65dfacb5bf6af276c3b5dbf6b179b/ops/research/SP05-07/common.csv) 每条 a 前 24 个完整小时。每小时的 60 根公开分钟线均在，总量与小时线一致。按 SP08 的原登记，命中 04-30、05-23。按 SP09 命中 05-15、06-08、06-19。原数值均复现。两项只作已有模拟交易的分组归因，不是可下单的两套独立策略。

币安 USDⓈ-M AAVEUSDT 月度 1m klines 的 SHA-256 已与各自 CHECKSUM 对上。按小时累加 taker_buy_volume，单位为基础币。

```text
AAVEUSDT-1m-2024-04.zip 8fed6fbd86cd26c1631a7eb7d830d4d692f630ea3e923fda1bed78323d8414a2
AAVEUSDT-1m-2024-05.zip ab89ae299113f950fce9cf7ea4ed052a7bf5dad095cf4d49a20096edd58af215
AAVEUSDT-1m-2024-06.zip 127ed2e5ba271134eddf62143e612caa2a652a5ce7a2fff46caf89043076a756
AAVEUSDT-1m-2024-07.zip 199180554f25a76a3b40e8b6ebc9c2b101fc0687ae2942f878dcaf6a8502388e
```
