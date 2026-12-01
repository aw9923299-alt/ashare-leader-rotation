# Phase 19 工作台 API

`PositionAnalysisDetail` 和 `ModelRecommendation` 新增可空、可缺省的 `extremes_radar`。
判定基于签发历史的前复权收盘序列，有效交易日不足 20 天时返回 `unavailable`。
乖离达到 +8% 且 Wilder RSI14 达到 70 为过热。乖离不高于 −8% 且 RSI 不高于 32
为深度超跌。常规超跌阈值为 −6% 和 35。单项达到普通阈值为升温或偏冷。
期货返回空值，`overheat_lock_hint` 继续可用。

`GET /api/v1/workbench/hard-data` 读取铜、铝和生猪仓单、USD/CNH 及上金所现货金。
1D、5D、20D 按各序列的有效观测比较，缺失数据与有效零值分别表示。
独立库尚未同步时返回 `unconfigured`。

`GET /api/v1/workbench/observers/csi800-lvv` 读取零资金虚拟净值、持仓及月度调仓流水。
状态包括 `awaiting_first_snapshot`、`awaiting_evidence`、`ok` 和 `stale`。
观察器按月使用锁定规则 VD_LV_LT_VETO，实盘资金恒为 0。

新增接口均为本地只读，`market_http_requests` 恒为 0。既有端点继续沿用
[Phase 18A.2 契约](api_contract_phase18a2.md)。
运行 `python -m backend.export_openapi` 生成本版契约，用 `--check` 核对字节一致性。

[OpenAPI 3.1](../backend/openapi_phase19.json)
