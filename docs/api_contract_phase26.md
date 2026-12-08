# Phase 26 模拟持仓 API

模拟仓独立写入 `{PHASE7A_DIR}/paper/paper_portfolios.sqlite3`。历史信号、开收盘行情与官方净值来自本地已入账数据，`market_http_requests` 恒为 0。写请求要求可写环境、同源校验及 `X-Shadow-Ops: 1`。

| 方法 | 路径（相对 `/api/v1/paper`） | 用途 |
| --- | --- | --- |
| GET | /models | 模型可用性、信号日期、目标、签发参考锚点 |
| GET / POST | /portfolios | 筛选或新建模拟仓 |
| POST | /portfolios/bootstrap-default | 幂等创建缺失的活跃默认对比仓，逐模型返回结果 |
| PATCH / DELETE | /portfolios/{portfolio_id} | 编辑、归档或恢复、物理删除 |
| POST | /portfolios/{portfolio_id}/rebalance-preview | 按已入账开盘生成差额订单和费用 |
| POST | /portfolios/{portfolio_id}/rebalance | 核对预览并原子执行，可传覆写价 |
| POST | /sync | 补算收盘净值并按期开盘自动执行 |
| GET | /portfolios/{portfolio_id}/analytics | 绩效、FIFO、暴露和官方模型偏差 |
| GET | /portfolios/{portfolio_id}/fills | 分页查询或全量 CSV 下载 |
| GET | /compare | 按公共交易日或各自起跑资金归一化并对比 |

`GET /models` 返回 `items` 和按比较顺序排列的 `default_comparison_models`。模型项的 `in_default_comparison` 表示成员资格，仓位的 `is_default_suite` 标记由一键初始化创建的仓位。旧版模拟库的仓位读取时标记为 false，首次写入时补齐字段。

一键初始化默认每仓 450,000 元、标准 L3、启用自动调仓并回溯。回溯未传 `start_day` 时，取当前可用默认模型最早信号日中的最晚日期作为共同起点，并按各模型的本地覆盖验证。前瞻模式取最新入账交易日。已存在的活跃默认仓保留原设置。若某模型资料不足，返回 `skipped_unavailable` 和原因，其余模型继续处理。

后端按整数分记账。股票报价单位为分，ETF 报价单位为厘。权重取自各模型的本地信号与签发袖子配置。前瞻仓默认全现金，历史仓仅在信号后的已入账开盘日执行。市场休市、停牌和限价按本地证据判断。人工执行可以选择已入账成交日并覆写价，价格必须符合最小报价单位及当日价格限制。预览令牌可校验期间变动，成交后重复请求返回冲突。

CAGR 使用自然日，日频风险比率与单边换手使用每年 242 个交易日。样本不足 20 个交易日时保留可计算值并标注样本短。FIFO 以买卖配对片段计数，盈亏纳入双边费用，滑点已经体现在成交金额。官方偏差按双方重叠区间计算。分解依次比较标准开盘整手、同信号同开盘的碎股估计、实际执行及官方曲线，公式余项单列为模型口径残差。没有足够重叠日时缺失的指标返回 null。

[OpenAPI 3.1](../backend/openapi_phase26.json)
