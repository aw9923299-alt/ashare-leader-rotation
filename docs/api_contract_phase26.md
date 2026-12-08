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

历史回溯将重放区间内模型信号，后续是否自动跟单由自动调仓开关决定。起跑日采用该日开盘时已生效的最近信号。前瞻仓默认全现金。中途启用自动调仓时，`auto_rebalance_since` 为启用时最近盯市日与起跑日中的较晚者。此后的同步只在新增账本交易日自动成交。

后端按整数分记账。股票报价单位为分，ETF 报价单位为厘。现金分红按除息前持股入账，股票按 FIFO 持有期在除息日扣取模拟税费，ETF 免税。送转、拆并调整数量并保留 FIFO 持仓成本。股票当日买入和未上市的送转股受限。退市按最后有效收盘价清算，成交原因为 `delist_settlement`。

权重取自本地模型目标。三柱普通周信号只调股票防御袖，进攻与宏观 ETF 按对应节拍调整。受限价、停牌、成交额、可用资金或交收锁影响的未成交差额顺延至后续交易日，直到完成或被更新信号取代。开盘行情迟到时，待补单按后续交易日开盘处理。收盘行情迟到时，`is_provisional` 标记使用旧价的净值，补齐后同步会重估相关持仓及日收益。仓位的 `weak_bond_active` 反映实际持债，模型项和预览中的字段反映信号。

人工执行可选择已入账成交日，日期不得早于上次成交、调仓确认或已入账的公司行为。人工覆写价须符合报价单位及当日限价，并提交相同覆写价重算后的 `preview_token`。全阻断返回 HTTP 409，`detail.blockers` 列出明细。无差额且无阻断的信号可确认完成。

CAGR 使用自然日，日频风险比率与单边换手使用每年 242 个交易日。样本不足 20 个交易日时保留可计算值并标注样本短。FIFO 以买卖配对片段计数，盈亏纳入净分红和双边费用，滑点体现在成交金额。初始资金低于 100 万元绑定 45 万元官方净值，其余绑定 200 万元档。200 万元档缺失时回退到 45 万元档，仓位字段 `official_reference_note` 标注回退。

官方偏差按双方重叠区间计算。分解比较标准开盘整手、同信号同开盘的碎股估计、实际执行及官方曲线，公式余项单列为模型口径残差。碎股估计计入标准滑点、费用和前五日均成交额 1% 上限。重叠首日收盘净值已经包含当日成交，额外滑点只加回其后的交易日。没有足够重叠日时缺失的指标返回 null。

[OpenAPI 3.1](../backend/openapi_phase26.json)
