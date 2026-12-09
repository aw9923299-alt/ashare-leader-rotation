# 研究与交付路线

本路线以仓库的真实代码、配置和审计记录为依据。工程初始化、真实数据回放、策略研究结论与实盘执行分别验收；阶段完成不自动证明稳定盈利。工程和量化约束统一见 [AGENTS.md](../AGENTS.md)。

## Phase 20–25 研究裁决与权威报告索引

| 阶段 | 研究或验收裁决 | 权威归档 |
| --- | --- | --- |
| Phase 20 · 研究湖与极值择时 | 卫星策略通过影子候选门禁 | [报告](../reports/phase20_lake_and_extremes/phase20_report.md) |
| Phase 21 · 多市场研究湖 | 工程离线验收通过。后续美股 ETF 复核为 `OOS_INCONCLUSIVE`，见 Phase 23 签发清单 | [签发状态](../reports/phase21_multimarket_lake/phase21_status.json) |
| Phase 22 · 雷达与池内极值扫描 | PIT300 签发扫描通过，供看板诊断 | [签发清单](../reports/phase22_radar_upgrade/phase22_manifest.json) |
| Phase 23 · 数据中心 | 离线验收通过，美股 ETF 分钟线复核为 `OOS_INCONCLUSIVE` | [签发清单](../reports/phase23_data_center/phase23_manifest.json) |
| Phase 24 · 期货 CTA | `ARCHIVE_ONLY` | [严格日线报告](../reports/phase24_futures_cta/strict_daily_20261206/phase24_report.md) |
| Phase 25A · 零 HTTP 审计 | `THREE_PILLAR_V3` 进入并行前瞻观察，温和趋势与 B4 淘汰。阶段根目录是 `(3,5)` 历史快照 | [retain=6 重签报告](../reports/phase25a_zero_http_audit/corrected_retain6/phase25a_report.md) |
| Phase 25 · 本土因子与月频擂台 | 全族 Holm 不显著，暂不上线 | [PR #33 复核报告](../reports/phase25_native_factors/pr33_revalidation_20261206/phase25_report.md) |
| Phase 25 · 成本校准与低换手归因 | 预测量纲已修正，暂不上线。`FIXED + MAX_1_SWAP` 留作储备 | [尺度校准](../reports/phase25_native_factors/cost_calibration_v2/report.md) · [换手归因](../reports/phase25_native_factors/cost_calibration_v2/turnover_attribution/report.md) · [Ridge 带仓对照](../reports/phase25_native_factors/cost_calibration_v2/turnover_attribution/ridge_450k_carry_gate/report.md) |
| `THREE_PILLAR_V3` · 执行压测 | 滑点压力下稳健，T+2 轻度衰减，OOS ADV 零命中。放行并行前瞻观察 | [压测报告](../reports/three_pillar_v3_stress/report.md) |
| Phase 25 · N1 股东减持否决 | 49,999 次置换复核通过历史 0.05 门槛。前瞻平行观察候选（暂不直接推实盘） | [PR #33 高分辨率复核](../reports/phase25_native_factors/pr33_high_res_recheck/report.md) |
| Phase 26 · `TURNOVER_STD_20D` | 单列消融裁决 `INSUFFICIENT`，已归档结案 | [消融报告与诊断](../reports/phase26_std_turn_ablation/report.md) |
| Phase 26 · 200 万档 Ridge `ORIGINAL_COST` | 暂不单列前瞻验证，保留为带仓与个股集中度对照 | [911 日专项报告](../reports/phase26_style_and_sector_attribution/ch3_controlled/original_cost_carry_200w/report.md) |

## 导入基线

以下内容来自 2026-11-23 初始化时导入的 v4.0 源程序与原交付报告，**不是本次初始化重新拉数、重跑全池所得的结果**。后续状态以明确对应版本和数据快照的运行证据为准。

| 项目 | 导入内容或历史报告记载 | 依据 |
| --- | --- | --- |
| 股票池 | 16 只种子股，7 个现有桶 | [universe.csv](../universe.csv) |
| ETF 配置 | 7 只；蓝筹 4 只、成长 3 只 | [funds.csv](../funds.csv) |
| 研究配置 | `approved`；起始资金 ¥450,000 | [policy.json](../policy.json) |
| 开发期与前缀 | 配置边界 2015-01-01 至 2026-11-20；前缀截断 2023-01-20 | [policy.json](../policy.json) |
| 交易日历 | 首个交易日 2015-01-05；冻结期共 2,887 日 | [data/calendar.csv](../data/calendar.csv)、[历史日历核对](../historical_calendar_crosscheck.json) |
| 原包数据覆盖 | 牧原日线 2,887 行、沪深 300 缺口 0 日；其余 15 只股票共缺 40,693 个交易日记录 | [原交付报告](https://github.com/yuan2go/ashare-leader-rotation/blob/92c1af0f605fa012702dab3097bbee708ade0963/results/rotation_v4_0_validation.md) |
| 原包 ETF 覆盖 | 仅 510300 有 1 条份额记录；报告记载冻结日已知份额数为 0，未形成有效连续诊断 | [原交付报告](https://github.com/yuan2go/ashare-leader-rotation/blob/92c1af0f605fa012702dab3097bbee708ade0963/results/rotation_v4_0_validation.md) |
| 原报告验证范围 | 合成工程数据验证、50 只配置扩容测试，以及牧原 T1 / 沪深 300 独立对照；正式全池前缀与逐笔对账待完整底稿 | [原交付报告](https://github.com/yuan2go/ashare-leader-rotation/blob/92c1af0f605fa012702dab3097bbee708ade0963/results/rotation_v4_0_validation.md) |

配置起始日与首个市场交易日含义不同，不为统一文字而改动 `policy.json`。原报告中的独立对照不能替代 16 只股票的正式轮动结果。

### 股票桶与 ETF 分组

导入配置中的股票桶如下。这是种子池的版本快照，新增标的时仍须从 `universe.csv` 动态读取。

| 桶 | 数量 | 种子标的 |
| --- | --- | --- |
| 红利 | 4 | 工商银行、长江电力、中国神华、招商银行 |
| 资源 | 3 | 中国海油、北方稀土、紫金矿业 |
| 农业 | 1 | 牧原股份 |
| 航运 | 2 | 中远海控、中远海特 |
| 制造 | 2 | 宇通客车、中航沈飞 |
| 科技成长 | 3 | 北方华创、中际旭创、宁德时代 |
| 医药 | 1 | 恒瑞医药 |

阶段 3 使用独立的[八桶候选配置](../research/universe_50_final_config.json)，其中记录两批扩容的保留与目标分布。`policy.json` 的“红利、科技成长”用于 ETF 雷达对照。ETF 的“蓝筹、成长”沿用基金池配置。

## 阶段 0：仓库初始化

本次范围是导入原包、维护既有证据、建立本地开发入口与 CI，不包含新选股、扩池、调参或承诺完成联网补数。

- 导入真实 v4.0 程序、配置、必要基础数据与历史报告，校验两份冻结引擎 SHA-256。
- 建立 `AGENTS.md`、Claude / Cursor 入口、README、路线和扩容模板；不复制互相冲突的策略规则。
- 隔离可重拉的大体积行情、环境、凭据与构建产物，说明新克隆后如何恢复数据。
- 在干净检出条件下运行 Python / JS 工程验收；保存实际退出状态，并核验 GitHub CI。

完成证据是对应 Git 提交、冻结哈希和测试结果。CI 中的表头空文件及合成测试只验证工程行为，不构成真实全池数据通过。

## 阶段 1：补齐 16 只种子池真实数据

目标是使固定种子池能够开展可信的回放。优先处理原包已确认的 15 只股票缺口，保留已核验的牧原、指数、日历及公司行为底稿。

- 按 `universe.csv` 采集上市信息、未复权日线、真实停牌状态、开盘参考价、官方价格限制与权益事件。
- 对缺日、参考价冲突和权益到账异常逐项查原始证据；通过既有核验覆盖入口补充，不插值价格、不猜测停牌、不放宽输入校验。
- 保存数据来源、取得时间、覆盖范围、未解决项与采集回执；受支持的公司行为格式不足时明确阻断原因。

验收要求是新运行的股票和指数输入审计通过、上市后应有交易日零缺口，并明确 `stock_issues` 的本次值。ETF 可以独立保留缺口。网络或权限受阻时交付已取得的真实数据和缺口，不把失败写成“无需补齐”。

## 阶段 2：正式全池回放与诊断

固定 `policy.json`、种子池、引擎和执行规则，在数据验收通过后运行：

```bash
python fetch_v4_data.py
python run.py --confirm-seeds
```

先保留导入的原始报告和审计快照，再形成新的运行结果。正式交付应包含：

- `W1`、`W_Bear`、`W5`、`2026` 四个既定窗口的 R1 / R2 / R2_Bucket 结果、既有基准和执行压力情景，标明区间、费用与样本覆盖。
- 2026 月度换仓、实际持仓与桶暴露、单票体检、相关性矩阵；整手余量与买入前现金不足分别归因。
- 全池 Python / JS 逐笔成交与日净值按分对账，以及 2023-01-20 独立前缀核验。
- 报告与代码版本、数据快照、实际命令和退出状态对应；ETF 不足部分明确留空并解释分母。

当前种子池来自事后选择的现存龙头，历史回放仍有选择和幸存者偏差。合成 50 只配置测试、牧原单票结果、不同压力情景及重叠窗口均不能当作全池的独立盈利证据。阶段验收允许可信的阴性结果，不以盈利作为清零数据错误的条件。

## 阶段 3：16 → 50 只候选扩容研究

在固定种子池结果可解释后，按 [逐桶扩容模板](ai-prompts/bucket-expansion.md)开展研究。保留八桶规划意图，并先完成桶定义确认。50 是目标容量，不要求为了凑数降低证据质量。

扩容前记录候选依据、信息截止时点、选股方法和本轮比较目标；保留 16 只基线及每轮配置，不因看过结果而静默替换旧股票池。只通过配置和符合契约的数据扩容，冻结引擎与策略参数保持不变。

重点判断新增标的是否增加可解释的机会、降低集中度或改善实际资金利用，而非只比较最好一段收益。将当期行业地位、财务和相关性筛选用于旧历史时，明确标为回顾性研究；有充分的历史可得成员依据时，才另行定义对应的时点股票池实验。

## 阶段 4：宽基 ETF 日份额与独立雷达

ETF 采集可与股票补数并行，股票回放不以七只 ETF 全部齐备为前置条件。

按 `funds.csv` 补充实际日份额、价格或 NAV、成交额、份额折算和披露时点。历史官方日规模报表采用已批准的下一交易日可见假设，单列实际下载时点与带时间戳的实时样本。报告每只基金的上市边界、可用区间、覆盖率与窗口分母。

在足够的实际可得日覆盖下形成 2020 年以来的 5D / 20D 与条件前瞻诊断，说明有效样本及限制。ETF 雷达保持独立观测，份额变化不能识别具体投资者身份，也不自动变成轮动撮合条件。

## 后续自然前瞻

2026-11-20 之后的数据与冻结开发期分开维护。只有在规则、候选池与发布时点事先记录且结果未被用于反复选择时，才可称为相应的自然前瞻证据；晚于冻结日不等于自动未见样本。

前瞻记录应连接当时可得输入、信号、建议仓位与模拟可执行结果。是否进入实盘、资金规模和执行方式需要独立决定，本仓库初始化与研究命令不构成交易授权。
- [路线 A（行业中性 ROE）与路线 C（ERP 解锁阀／严格确认分型止损）数学设计规范](design_spec_roe_erp_fractal.md)

## Phase 17 个人多资产量化工作台

- 新增个人总览、持仓、模型推荐与交易计划页面。研究页继续提供两档资金对照、签发组合与 60/40 观察盘。
- 持仓支持成本补录、五维因子对照和整手调仓试算。推荐按个人权益测算数量。执行计划时，在同一 WAL 事务中记录成交与更新钱包。
- 国内期货快照按合约和多空方向保存，提供保证金、净名义敞口与换月提醒。真实期货行情和券商自动下单留待后续接入。
- Phase 17 使用独立 [OpenAPI 3.1 增量契约](api_contract_phase17.md)，历史签发契约与冻结引擎继续保留。
