# Phase 18A 侧车同步与盘中执行护栏 API v1

服务默认监听本机 8000 端口，接口文档位于 `/docs`，实时规范位于 `/openapi.json`。
运行 `python -m backend.export_openapi` 生成本文件与 `backend/openapi_phase18a.json`。使用 `--check` 校验字节一致性。
Phase 1–17 接口见 [Phase 17 契约](api_contract_phase17.md)。

## 新增接口

| 方法 | 路径 | operationId | 用途 |
| --- | --- | --- | --- |
| `GET` | `/api/v1/ops/sidecar-status` | `getSidecarSyncStatus` | 三柱 60/40 侧车同步及最近核验日 |
| `GET` | `/api/v1/workbench/execution-guard` | `getExecutionGuard` | 个人计划与影子试算的盘中执行护栏 |

## 数据口径

- 侧车同步返回最新入账日、最近核验日和同步状态。侧车异常独立于现役日更任务结果。
- 盘中护栏聚合最多 30 只活跃股票与 ETF，按标的和方向返回。休市、只读或未启用行情时不访问行情源。
- VWAP 由已完成的当日 5 分钟柱成交额和成交量计算。盘口、VWAP 或涨跌停参考缺失时以 `null` 表示。挂单区间是盘中估算，买卖提示不触发下单。
- 行情缓存只在内存保留 30 秒。`market_http_requests` 记录本次响应实际触发的行情请求数。
