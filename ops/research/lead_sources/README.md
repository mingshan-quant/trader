# 链上与消息按来源时刻归档

UTC 2027-01-02 启用新目录。每五分钟读取[行情仪表盘](https://aba415319ming.github.io/market-dashboard/latest.json)和 [Polymarket 公开搜索](https://docs.polymarket.com/api-reference/search/search-markets-events-and-profiles)。同一天同一题的相同报价只存变化，失败每次都记。已上传的旧目录、补档和说明保持原样。

- 共有列为 archive_ms、source_ms、received_ms、provider、mode、failed、stale、reason。时刻都是 UTC Unix 毫秒。archive_ms 取收到和来源时刻的较晚者。失败时原始时刻和数值留空，failed 和 stale 均为 1，reason 只写错误类别。
- 借贷 30 分钟、大户 15 分钟、赔率 90 分钟或到期、新闻和公布时间 24 小时以上记过期。仪表盘持仓量推算的强平标「估算」，只保留在本地，排除在训练和上传之外。三家真实强平逐笔只在本地留七天。
- 借贷和大户按 symbol 的 levels 记录方向、价格、美元金额，借贷另有无地址的 large 汇总。记录的是风险价位，无法据此认定真实成交。
- 赔率按伊朗、以色列、霍尔木兹查活跃二选一题，只按标题匹配主体。优先未过期，再取搜索返回中成交量最大的题。市场编号 market_id、题目原文 question、到期 expiry_ms、YES 最优买卖价 bid 和 ask（0 到 1）、累计成交量 volume（美元）、中间价 yes。yes_题号 是该题独立列，切换后不接续。旧题只有题名与当时的 YES 价，按题名分列，古巴单列。缺的字段留空。
- 新闻留标题 title 和发布时刻，公布安排留事项和 scheduled_ms。汇总按 UTC 日、种类、行数和完整性只追加。没有全日取数证据时记「未证齐」。日档上传后读回校验 MD5，保留七天以上再清理本地副本。
