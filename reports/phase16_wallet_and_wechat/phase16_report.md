# Phase 16 个人持仓诊断与微信调仓推送

## 持仓诊断

`GET /api/v1/wallet/diagnosis` 读取最新实盘快照、签发行情和估值日之前最近的 E4M 或 DEF50 日账，默认资金档 ¥450,000。接口返回集中度、现金、行业分布、模型重合度、独立波动、逐股因子与趋势，以及相关性矩阵。无快照返回 HTTP 200 和空列表。池外未知代码保留原始持仓，缺失价格和因子返回空值。未定价持仓存在时，完整净值、净值权重和模型重合度为空，行业占比与 HHI 以已定价持仓为分母。

股票与 ETF 均以现役账本最近入账日为估值截止。趋势使用该日及此前的前复权有效收盘。相关性使用所有已定价证券在相邻市场会话中都有有效价格的共同收益，默认至多 120 个，查询范围沿用市场相关性接口的 20–252 日。组合 IVOL 按已有 IVOL 的持仓市值加权，响应同时给出市值覆盖率。签发截面中牧原股份 PE 缺失，ValueDiv 未入有效排名。专项测试核对这两个空值，以及三股的股息率、IVOL、均线和模型状态。

`/wallet` 展示集中度告警、四张风险指标卡、逐股表、行业图和相关性热力矩阵。E4M 和 DEF50 切换同时更新诊断及对账。点击证券代码打开 K 线抽屉，保存或删除快照后两个钱包查询都会刷新。Phase 16 契约和 TypeScript 类型已同步。 [增量契约](../../docs/api_contract_phase16.md)

## 微信与部署

| 通道 | 环境变量 |
| --- | --- |
| 企业微信自建应用 | `SHADOW_WECOM_CORP_ID`、`SHADOW_WECOM_CORP_SECRET`、`SHADOW_WECOM_AGENT_ID`。可选 `SHADOW_WECOM_TO_USER`，默认 `@all`。 |
| 企业微信群机器人 | `SHADOW_NOTIFY_WEBHOOK_URL` |
| Server酱 Turbo | `SHADOW_SERVERCHAN_SENDKEY` |
| PushPlus | `SHADOW_PUSHPLUS_TOKEN`。可选 `SHADOW_PUSHPLUS_TOPIC`。 |

保留飞书、通用 Webhook 和 SMTP。通知明确区分开盘试算、单独 M200 翻转和采集异常。当天调仓与 M200 翻转合并为一条消息。观察盘有同日月末压舱试算股数变化时附上参考。微信通道的 HTTP 请求禁止重定向，超时为 10 秒，服务商错误体和凭据不进入输出。

阿里云手册提供 Tailscale IP 和 MagicDNS 配置、Caddy 内网反代、手机验收命令，以及现役账本和钱包 SQLite 的 WAL 热备示例。阿里云配置与手机真机送达未执行。 [部署手册](../../deploy/README.md)

## 数据与回放

本次诊断读取已签发行情。临时钱包覆盖三股 3×3 矩阵、九只已核销 ETF、未知代码及无快照，未启动新采集或生产回放。原有 `results/data_audit.json` 记载 `stock_issues=0`、`etf_issues=0`、`production_replay=true`。这是历史 v4 ETF 份额审计口径，行数和可用时点如下。

| ETF | 观测行数 | 可用行数 | 观测区间 | 最后可用观测 |
| --- | ---: | ---: | --- | --- |
| 159915 | 1,667 | 1,666 | 2020-01-02 至 2026-11-20 | 2026-11-19 |
| 159919、510050、510300、510330、510500 | 各 1,668 | 各 1,667 | 2020-01-02 至 2026-11-20 | 2026-11-19 |
| 588000 | 1,459 | 1,458 | 2020-11-16 至 2026-11-20 | 2026-11-19 |

本地容器独立读取 9 只已核销 ETF 报价。5 只宽基的最新报价为 2026-11-26，4 只跨资产 ETF 为 2026-11-20。逐只日期记入 `phase16_manifest.json` 的 `docker_smoke.etf_coverage`。生产回放和实际交易未在本阶段执行。

## 本地验收

Interactive 镜像以本地 Phase 15 镜像为依赖底座，关闭构建网络，使用既有运行副本。首页、钱包页、E4M 和 DEF50 诊断均返回 HTTP 200。容器 `healthy`，自动采集与盘中报价均关闭，出站防火墙默认拒绝，`market_http_requests=0`。容器内通知 dry-run 退出 0，运行副本 SQLite 的 SHA-256 前后一致。

测试环境为 Python 3.11.18 与 Node.js 24.22.3。Python 回归使用拒绝外网的进程级保护，微信专项使用 mock transport。前端测试使用本地 API mock。Vite 构建通过，ECharts 公共包仍有超过 500 kB 的体积提示。

| 检查 | 退出码 | 结果 |
| --- | ---: | --- |
| `scripts/check_integrity.py` | 0 | 冻结引擎与三份输入协议锁通过 |
| OpenAPI 导出与 `--check` | 0 / 0 | Phase 16 契约仅新增诊断路由，Phase 15 路径和 schema 逐项兼容 |
| 全仓 Python 回归 | 0 | 240 项通过，含 Phase 16 专项 10 项 |
| `backend/tests/test_api.py` | 0 | 4 项通过 |
| `npm run gen:types`、`check:types`、`typecheck` | 0 / 0 / 0 | 类型已生成并通过静态校验 |
| `npm test`、`npm run build` | 0 / 0 | Vitest 28 项通过，前端构建成功 |
| Bash 语法、PowerShell 解析、云端 Compose 静态配置 | 0 / 0 / 0 | Linux、Windows 和云端配置入口通过检查 |
| Docker 离线增量构建、启动和 Smoke | 0 / 0 / 0 | [本地钱包](http://127.0.0.1:8000/wallet) 可用 |

共 272 项自动化测试通过，零失败、零跳过。重复确认的既有测试仅计一次。

## 受保护资产

Phase 15 签发清单列示的 414 个路径已逐一复核。改动前、改动后和签发 SHA-256 一致，包含正式 SQLite、旧 OpenAPI、旧契约文档、PIT 快照、Phase 9A 源文件与前端锁文件。 [保护清单](phase16_manifest.json)

| 冻结文件 | 实测 SHA-256 |
| --- | --- |
| `engine.py` | `090dc7f92ca6f90f4e76ad07a5606dfbbac7a044e87ab572215dce54d38bda80` |
| `offline/engine.js` | `26094e36ba5c79a243cce72fa5604e723fd485f851da237360b6228bc05ef945` |
