# Phase 23 数据中心 API

数据中心提供独立的任务记录和脱敏日志。继承驾驶舱的认证与写权限，
原有运维任务继续使用 [Phase 22 及历史契约](api_contract_phase22.md)。

| 方法 | 路径 | 用途 |
| --- | --- | --- |
| GET | /api/v1/data-center/overview | 环境就绪状态、A 股简报、研究湖水位和结果 |
| POST | /api/v1/data-center/runs | 提交白名单任务 |
| GET | /api/v1/data-center/runs | 最近任务，limit 为 1 至 100 |
| GET | /api/v1/data-center/runs/{run_id} | 查询单次运行及阶段进度 |
| GET | /api/v1/data-center/runs/{run_id}/logs | 日志尾部，max_bytes 为 256 至 262144 |
| POST | /api/v1/data-center/runs/{run_id}/cancel | 请求中止排队或执行中的工作进程 |

写请求要求同源、可写运行环境与 \`X-Shadow-Ops: 1\`。提交成功返回 HTTP 202。
A 股追平、美股入湖和期货入湖要求显式传入 \`allow_market_http: true\`。
纯离线重跑要求该值为 false。不同任务仅接收本身定义的参数，错误参数返回 HTTP 422。
A 股任务与既有运维任务使用同一执行锁，研究湖任务使用独立的研究湖锁。
同域冲突返回 HTTP 409。

任务状态包括排队、执行、成功、失败、中断和取消。工作进程按阶段原子保存进度，
通过应用生成的固定事件记录进度日志，同时过滤子进程的非结构化输出。
中止后可用原参数重启任务复用已提交的日包和分区回执。GET 请求只读取市场数据，
可以回收失去工作进程的运行记录，\`market_http_requests\` 恒为 0。
该字段描述读取接口的网络行为。用户确认的在线任务由独立进程访问数据源。

美股报告保存在研究湖内，历史报告保持原样。美股权益曲线最多返回 241 点，保留首尾。
期货收益率与仓单去库率以百分数表示。研究湖依赖或数据缺失时保留可用的 A 股简报。

[OpenAPI 3.1](../backend/openapi_phase23.json)
