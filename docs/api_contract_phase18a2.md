# Phase 18A.2 持仓过热锁利提示 API

`GET /api/v1/workbench/positions/{symbol}/analysis` 的 `PositionAnalysisDetail`
新增可空、可缺省的 `overheat_lock_hint`。客户端可从该字段读取状态、数据日期、
20 日乖离率、14 日 RSI、10 日收益率和 MA10 参考价。

乖离率分母为最近 20 个有效交易日的前复权收盘均价。RSI 使用 Wilder 14 日平滑。
10 日收益使用相隔 10 个有效交易日的收盘价，MA10 为最近 10 个有效交易日的前复权收盘均价。
历史截至持仓签发行情日期，并受已签发市场日期约束。

乖离率达到 8% 且 Wilder RSI 达到 70 为过热，单项达到为升温，两项均低于阈值为正常。
震荡市可依既定纪律分批锁利。强趋势中将 MA10 用作右侧保护参考，在收盘有效跌破后复核。
签发行情不足时提示数据不足。期货返回空值。提示为只读信息。

既有端点沿用 [Phase 18A 契约](api_contract_phase18a.md)。
运行 `python -m backend.export_openapi` 生成本版契约，追加 `--check` 核对字节一致性。

[OpenAPI 3.1](../backend/openapi_phase18a2.json)
