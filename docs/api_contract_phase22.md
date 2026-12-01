# Phase 22 双侧极值与板块共振 API

持仓诊断和模型推荐沿用 [Phase 19 API](api_contract_phase19.md) 的极值区间和指标。
`overheat_lock_hint` 保持原契约，期货的 `extremes_radar` 为空。
股票的 `extremes_radar` 增加可空、可省略的分型、立场、20 日量比、60 日涨幅、
行业规模和顶底宽度、底侧分层。量比及滚动均线使用有效开市观测，包含观察日。
价格按观察日动态前复权，收益和全部宽度字段在接口中以百分数返回。

过热分流顺序为 T1a、T1b、T1、T3、T2。T3 提示使用 MA10 右侧移动保护。
B3 要求当日个股仍满足 B1、前五个市场会话曾出现个股 B0 与行业 B2，且行业当日等权上涨
至少 1.5%、上涨家数至少 70%。B4 在 B2 或 B3 中筛选全池正盈利标的 ValueDiv 前 30%，
人数向上取整。历史编译截面使用签发当日估值，前瞻收盘包使用该包已经披露的估值观测，
通常为前一交易日。缺失估值保留空值。

`GET /api/v1/workbench/extremes-scan`（`getWorkbenchExtremesScan`）在最新签发交易日扫描
`PIT300_ex688` 全部成员。`scanned_count` 为成员数，停牌股计入成员数，其停牌日不产生信号。
行业宽度使用至少 3 只有效股票的行业，仅显示当日顶侧或底侧触发比例达到 30% 的行业。
`reversal_triggered` 表示板块满足 B3 的历史聚集和当日宽度条件，个股仍须单独满足 B3。

底侧分为黄金双击、共振观察和高危隔离。黄金双击按行业内超跌深度秩与 ValueDiv 秩的
和排序。高危隔离包括亏损、估值过高、估值缺失或缺乏共振的深度超跌股。
顶侧分别展示 T1a/T1b/T1/T2 锁利观察与 T3 趋势保护。未分型过热仍保留个股原提示。
Phase 20 11 年 PIT 审计中，PIT300_ex688 的 B4 样本外 20 日上涨胜率为 67.4%（625 个事件）。

行情计算复用内存签发视图，钱包与 E4M 标记使用本地只读快照。
`market_http_requests` 恒为 0。运行 `python -m backend.export_openapi --check` 可核对本版字节一致性
及全部历史 OpenAPI SHA-256。

[OpenAPI 3.1](../backend/openapi_phase22.json)
