# SV34 开发段回归样本

仅取 AAVE/USDT:USDT 的 2024-04-06 至 04-17 UTC 左闭右开开发段，含预热。冻结成交柱和 MARK 柱各有 264 根小时线、15,840 根分钟线，资金费 33 笔。五份 Feather 均从开发数据按 UTC 时间筛选，逐列比对一致。4 月[资金费月包](https://data.binance.vision/data/futures/um/monthly/fundingRate/AAVEUSDT/AAVEUSDT-fundingRate-2024-04.zip) 的 SHA-256 为 `8a56d6810465a0d34fce679b4ede6cdfcbc474aeb7e8c503f3d35c937209a210`。

[原生下载](https://www.freqtrade.io/en/2026.11/data-download/)可用 `freqtrade download-data --exchange binance --trading-mode futures -p AAVE/USDT:USDT -t 1h 1m --candle-types futures mark funding_rate --timerange 20240406-20240417` 核对。CI 直接读冻结文件。原生回测即使有行情仍会联网取市场规则，测试只替换 CCXT 的这次市场查询，按冻结规格每档 0.1、最小名义 5 USDT、价位 0.01。

2024-04-11 至 04-17 运行两种出口。11 日 01:00 多头，09:25 止损。16 日 01:00 空头，21:00 到期。两笔均 0.1。前视检查要求这两笔都受检。此处只检验生产文件的引擎行为，不推断样本外盈利或实际成交。
