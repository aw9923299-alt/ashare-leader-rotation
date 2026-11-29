# Phase 18A 侧车同步与盘中执行护栏 API v1

服务默认监听本机 8000 端口，接口文档位于 `/docs`，实时规范位于 `/openapi.json`。
运行 `python -m backend.export_openapi` 生成本文件与 `backend/openapi_phase18a.json`。使用 `--check` 校验字节一致性。
Phase 1–17 接口见 [Phase 17 契约](api_contract_phase17.md)。

## 新增接口

| 方法 | 路径 | operationId | 用途 |
| --- | --- | --- | --- |
| `GET` | `/api/v1/ops/sidecar-status` | `getSidecarSyncStatus` | 三柱 60/40 侧车同步及最近核验日 |

## 数据口径

- 侧车同步返回最新入账日、最近核验日和同步状态。侧车异常独立于现役日更任务结果。
