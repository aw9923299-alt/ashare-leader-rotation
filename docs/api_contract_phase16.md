# Phase 16 个人持仓量化诊断 API v1 增量契约

服务默认监听 `http://127.0.0.1:8000`，前缀为 `/api/v1`。Swagger UI 位于 `/docs`，同一份规范在线地址为 `/openapi.json`。运行 `python -m backend.export_openapi` 生成本文件和 `backend/openapi_phase16.json`。使用 `--check` 校验产物。

## 运行与 TypeScript 接入

```powershell
$Py = 'data/fetch_cache/runtimes/batch1-py311/Scripts/python.exe'
& $Py -m pip install -r backend/requirements-api.txt
powershell.exe -NoProfile -File scripts/run_daily_shadow.ps1 -Action ServeApi
```

在前端目录运行 `npm run gen:types` 同步 TypeScript 类型。以 `paths` 的响应及参数类型绑定请求，以 `components.schemas` 复用实体类型。默认 CORS 允许 `http://localhost:5173` 和 `http://127.0.0.1:5173`。

## 接口

| 方法 | 路径 | operationId | 用途 |
| --- | --- | --- | --- |
| `GET` | `/api/v1/health` | `getHealth` | 服务、运行时和冻结引擎 |
| `GET` | `/api/v1/health/integrity` | `getIntegrity` | 实时核对 Phase 7A 受保护文件 |
| `GET` | `/api/v1/shadow/daily-brief` | `getDailyBrief` | 今日待办行动卡 |
| `GET` | `/api/v1/shadow/overview` | `getShadowOverview` | 六条路径的最新影子账本 |
| `GET` | `/api/v1/shadow/nav` | `getShadowNav` | 逐日净值、现金、回撤和超额 |
| `GET` | `/api/v1/shadow/holdings` | `getShadowHoldings` | 持仓和收盘权重 |
| `GET` | `/api/v1/shadow/fills` | `getShadowFills` | 成交、费用和滑点 |
| `GET` | `/api/v1/shadow/corporate-actions` | `getShadowCorporateActions` | 公司行动和应收、到账记录 |
| `GET` | `/api/v1/shadow/risk` | `getShadowRisk` | M200、V5 波动率和下一信号日 |
| `GET` | `/api/v1/tickets/next-open` | `getNextOpenTickets` | 次日开盘影子指令试算 |
| `GET` | `/api/v1/tickets/next-open.csv` | `downloadNextOpenCsv` | 下载指令单 CSV |
| `GET` | `/api/v1/tickets/next-open.md` | `downloadNextOpenMarkdown` | 下载指令单 Markdown |
| `GET` | `/api/v1/research/multialpha` | `getMultialpha` | Phase 9–10 多引擎与跨资产 |
| `GET` | `/api/v1/research/portfolios` | `getResearchPortfolios` | 11 年签发组合与窗口比较 |
| `GET` | `/api/v1/research/yearly-returns` | `getResearchYearlyReturns` | 签发逐年收益 |
| `GET` | `/api/v1/research/drawdowns` | `getResearchDrawdowns` | 回撤事件和恢复期 |
| `GET` | `/api/v1/research/factor-court` | `getResearchFactorCourt` | Phase 4A 因子法庭 |
| `GET` | `/api/v1/research/placebos` | `getResearchPlacebos` | M200 与目标波动率置换检验 |
| `GET` | `/api/v1/research/coverage` | `getResearchCoverage` | 签发 PIT 行情覆盖与验收范围 |
| `GET` | `/api/v1/ops/collection-status` | `getCollectionStatus` | 采集状态及原始更新时间 |
| `GET` | `/api/v1/ops/jobs` | `listJobs` | 最近运维任务 |
| `POST` | `/api/v1/ops/jobs` | `submitJob` | 启动一个受控运维任务 |
| `GET` | `/api/v1/ops/jobs/{job_id}` | `getJob` | 轮询运维任务 |
| `GET` | `/api/v1/ops/jobs/{job_id}/logs` | `getJobLog` | 读取任务日志尾部 |
| `GET` | `/api/v1/market/universe` | `getMarketUniverse` | PIT 股票池与因子截面 |
| `GET` | `/api/v1/market/kline/{code}` | `getMarketKline` | 前复权 K 线和影子成交 |
| `GET` | `/api/v1/market/radar` | `getMarketRadar` | ETF 动量雷达与指数择时 |
| `GET` | `/api/v1/market/correlation` | `getMarketCorrelation` | 股票收益相关性 |
| `GET` | `/api/v1/wallet/summary` | `getWalletSummary` | 实盘钱包与影子账户对账 |
| `GET` | `/api/v1/wallet/diagnosis` | `getWalletDiagnosis` | 个人持仓量化诊断 |
| `POST` | `/api/v1/wallet/snapshot` | `saveWalletSnapshot` | 录入实盘账户快照 |
| `DELETE` | `/api/v1/wallet/snapshot/{day}` | `deleteWalletSnapshot` | 删除指定实盘快照 |
| `GET` | `/api/v1/observer/summary` | `getObserverSummary` | 下一代减震器观察盘与行业限仓对比 |
| `GET` | `/api/v1/observer/nav` | `getObserverNav` | 已入账观察盘的逐日净值 |
| `GET` | `/api/v1/audit/accuracy` | `getForecastAccuracy` | 预测准确度复盘 |
| `GET` | `/api/v1/live/snapshot` | `getLiveSnapshot` | 盘中报价与估算浮盈 |

## Phase 16 个人持仓量化诊断

- `GET /wallet/diagnosis` 读取最近录入的快照，默认以 E4M、¥450,000 和最多 120 个共同有效交易日为基准。没有快照时 `has_snapshot=false`，持仓、矩阵和高相关组合均为空。
- 现金来自快照，持仓按最新已入账行情估值。估值日同时作为股票和 ETF 历史行情的截止日。`equity_mv_rmb` 含已定价股票和 ETF。出现待定价证券时，完整净值、净值权重和模型重合度为空，权益权重、行业权重及 HHI 按已定价持仓计算。
- 模型使用估值日或此前最近的基准日账。重合度为共同持仓中双方净值权重的较小值之和。ValueDiv 缓冲为有效截面前五名。PE 和股息率使用上一交易日观察值。IVOL 沿用 PIT 因子百分数口径，组合 IVOL 按有因子的持仓市值重新加权，并返回该部分市值的覆盖比例。
- 收益和均线使用截至估值日的前复权有效收盘。相关性按全部已定价持仓在相邻市场交易日都有有效价格的最近共同收益估算。样本不足或收益无变化时对应格为空。

## Phase 15 三柱观察盘

- `/observer/summary` 和 `/observer/nav` 新增 `three_pillar`。三柱组合使用独立 WAL 数据库 `PHASE7A_DIR/observer_v15/observer_v15.sqlite3`。当前目标以最近一个已核验的完整月末信号为准，并在次月首个交易日开盘撮合。
- `pending_sidecar_sync` 表示盘后报价尚未同步至所需会话。各 ETF 最新核验日在 `etf_coverage`，前瞻净值、收益、回撤及天数为空。净值端点仍可返回先前已完成核验的日账。
- 试算单使用最近已核验收盘代理下一开盘价，并沿用最近已计算的 ADV 上限。E4M 和压舱腿均通过签发的撮合内核试算，实际前瞻日账待开盘行情核验后生成。若压舱目标含纳指，响应包含 IOPV 溢价提示。
- 雷达的 `vol_60d_pct` 为使用 ETF 自身开市序列的年化波动率。 `sharpe_mom` 为 240–20 动量除以该波动率。纳指 K 线返回核销后的前复权价格及 1:5 拆分事件。
- `/audit/accuracy` 的 `macro_accuracy` 包含签发 W1/OOS 胜率及前瞻月度成绩。评分比较信号日到下个完整月末的目标篮子收益与同期旧五只宽基 ETF 等权收益。

## Phase 12 交易助手与观察盘

- 今日待办按北京时间、交易日历和最新入账生成。持仓、现金与调仓判断由后端提供，默认资金档 ¥450,000。
- 观察盘只读访问 `PHASE7A_DIR/observer_v12/observer_v12.sqlite3`。增量跨资产报价待齐时，响应标明最后可用报价日。无可用前瞻净值时 `points` 为空。
- `phase12_indcap_ablation` 提供静态行业标签口径的防御限仓消融。旧字段及签发快照保留。
- `phase12_blend_placebo` 提供签发的完整 60/40 组合 IS/OOS 安慰剂摘要。每窗的 `base` 和 `indcap2` 包含实际 Calmar 与置换中位数，`paired_p_upper` 为同一批置换路径下两组合 Calmar 差的单尾 p 值。未签发该归档时此字段为空。
- `phase13_winrate_and_abr` 提供年度再平衡、L3、¥450,000 的样本外胜率、换手、配对 p 值及晋级裁决。缺少签发归档时字段为空。
- `phase14_three_pillar` 提供纳指公告核销状态、两个压力窗口的回撤、防御软分散及六折样本外逐年对照。缺少签发归档时字段为空。
- `/audit/accuracy` 支持历史、前瞻和合并范围。未达到评分交易日的信号保留 `pending_maturity`，到期缺少可核验价格的记录标为 `data_unavailable`。复盘账本独立保存于 `PHASE7A_DIR/audit/forecast_audit.sqlite3`。
- `/live/snapshot` 提供只读盘中估值。报价以北京时间标记，估值有 `is_intraday_estimate` 字段。热轨默认停用，仅本地 Interactive 显式启用，`PHASE12_LIVE_QUOTES_INTERVAL` 设定 10–120 秒的服务端缓存刷新间隔。

## Phase 11 工作台

- 股票池使用最近入账日的 PIT 成分和先前交易日的可见估值，涨跌幅及诊断因子均由后端返回。
- K 线以请求日为复权基准，`as_of` 可回看历史截面。ETF 和指数各自显示行情可用日期。相关性按共同有效交易日估算，缺少观测或方差为零时返回空值。
- 钱包单独保存于运行目录下的 `wallet/wallet_user.sqlite3`。写入及删除均要求 `X-Shadow-Ops: 1`。跟踪误差以相邻交易日配对主动收益的样本标准差年化，样本不足时返回空值。
- `health.api_read_only` 标记钱包及运维操作可用性。本机默认只读，交互模式由启动脚本显式开启。

## 字段与取值

- `_cents` 是人民币整数分，`_rmb` 是人民币元。`_pct` 是以 100 为满值的百分数，`_pp` 是百分点。净值、收益、最大回撤、超额和整手股数由服务端提供。置换摘要的 `actual`、`inverse` 和 `permutation_median` 由 `metric_unit` 区分比例与百分数。
- `account`、`role_tag` 和 `risk_label` 由各条路径返回。用 `account` 与 `capital_rmb` 联合标识账户。基准的股数可为小数，股票及 ETF 代理指令的数量为整数。
- 影子明细可用 `account`、`capital_rmb`、`start`、`end` 筛选。日期为 ISO 交易日，首尾均包含。持仓默认取最后入账日。成交、持仓与公司行动返回 `items`、`offset`、`limit`、`has_more`。净值日期筛选保留账户起始基准与历史高点。
- `live_timely_verified` 是严格时点会话。历史补采日保持 `post_hoc_catchup` 与原收包时间。指令单按主档 ¥450,000 生成，`as_of` 标记生成所依据的账簿交易日，`opening_day` 为试算开盘日。
- `m200.state` 是最后一个周信号采用的状态，`m200.daily_state` 为当日迟滞状态。`vol_monitor.applied_attack_cap_pct` 为已入账的 V5 目标，`effective_attack_cap_pct` 包括最新收盘已确定的下一开盘目标。首次月末选出目标前，`target_etf_code` 与死区距离为空。`reference_etf_code` 可提供上一签发月末选中的 ETF 作为波动率参考。
- 签发归档接口使用原归档的 `source`、`pool`、`key` 和窗口。组合摘要默认 W1／2bp／¥450,000，逐年收益与回撤按现有档案返回。Phase 4B 的 C3 逐年筛选返回空数组。未恢复回撤使用 `recovered=false` 与 `recovery_date=null`。Phase 6A 置换归档含 E4M、V4、V6，可用 `include_draws=true` 读取抽样行。
- JSON 错误格式为 `{"code":"...","message":"..."}`。422 表示参数校验失败，409 表示运维冲突，503 表示本地输入或完整性校验不可用。

## 本地运维

`POST /api/v1/ops/jobs` 接收 `X-Shadow-Ops: 1` 和 JSON 请求。任务返回 202，使用 `id` 轮询状态及日志。一次执行一个任务，状态和日志跨 API 进程重启保存在运维目录。

| Action | 数据边界 |
| --- | --- |
| `Ingest` | 离线验证日包、更新 Phase 7A 账簿和导出 |
| `VerifyOffline` | 在临时库重放 73 日并更新 Phase 7A 验收文件 |
| `Collect` | 需要 `allow_market_http=true`，可指定 `day` |
| `DailyAll` | 需要 `allow_market_http=true`，先采集，再按顺序入账 |

采集任务结束后读取 `/ops/collection-status` 判断上游是否完整发布。该接口展示原记录的请求数、更新时间及来源版本。Phase 5A 签发档案通过只读接口保留。脚本 `-Profile v5a` 兼容五线流程，续跑写入 Phase 7A 的 `legacy_v5a/`。

## 环境变量

| 变量 | 默认值或作用 |
| --- | --- |
| `PHASE7A_DIR` | `reports/phase7a_service_shadow` |
| `PHASE7A_DB` | Phase 7A 目录下的 `shadow_v7a.sqlite3` |
| `PHASE7A_REPORTS` | 仓库 `reports`，用于签发研究及历史采集状态 |
| `PHASE7A_ENGINE_LOCK` | 仓库 `engine_integrity.json` |
| `PHASE7A_MANIFEST` | Phase 7A 目录下的 `phase7a_manifest.json` |
| `PHASE7A_OPS_LOCK` | Phase 7A 目录下的 `ops/execution.lock` |
| `PHASE7A_FRONTEND_DIST` | 仓库 `frontend/dist`，存在 `index.html` 时托管 |
| `PHASE7A_CORS_ORIGINS` | 逗号分隔的前端来源 |
