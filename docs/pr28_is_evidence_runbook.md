# PR #28 IS 证据导入与离线封签

研究 ID 为 `alr.pr28.roe-erp-fractal`。允许落盘的行情窗口截止 `2023-01-20`，含 244 个预热会话和 1,717 个 IS 会话。封签包适用于 IS。签发 OOS 仍须另行注册和授权。

## 签名参考输入

`export` 总会先导出本地 CSI300 收盘价、交易所会话和 PIT300_ex688 成员轴。PIT300、ETF5、ETF9 前缀只生成审计摘要。原档案的编译面板有 2,887 个会话。摘要哈希只覆盖 IS 与预热相关的数组内容，没有为原档案整体重新签名。

需要从签发归档人取得独立保管的 SHA-256 和与其匹配的 IS 专用 `signed_source.json`。其字段如下。

| 字段 | 内容 |
| --- | --- |
| `research_id`、`through`、`OOS_opened` | `alr.pr28.roe-erp-fractal`、`2023-01-20`、`false` |
| `source_kind` | `signed_pr28_is_reference` |
| `is_sessions_sha256` | 精确 1,717 个 IS ISO 日期数组的 UTF-8 紧凑 JSON SHA-256 |
| `artifacts` | `A_ValueDiv`、`C1_M200`、`C2_signed_MA60`、`trend_signals`、`trend_ma60`、`frozen_entries`。各项提供相对 `path`、字节 `sha256`、可追溯 `provenance` |
| `market_files` | 以相对路径为键、SHA-256 为值。根目录内的 `data/index.csv` 和 `data/{pit_csi300,pit_etf,pit_phase14}/compiled/` 下每份实际加载的签发文件均须登记。日期轴严格为 1,961 个交易所会话 |

三份参考账本为 JSON 对象，包含 `days`、`nav`、`cash`、`daily_gross`、`fills`。三项金额序列均使用整数分。成交保留原账本字段及顺序。三条账本条目还须在 `ledger_identity` 中登记 `sessions` 和 `nav`、`cash`、`daily_gross`、`fills` 的逻辑 SHA-256，采用 `research/v2/pr28_experiment.py` 现有 `ledger_identity()` 口径。

`trend_signals` 为周末信号日到有序候选代码的映射。明确列出完整 IS 周时钟与适用的开场前一交易日信号，空决策用 `[]`。`trend_ma60` 为完整 1,717 个会话到实际 MA60 退出代码数组的映射。`frozen_entries` 按成交日列出每轮初始成交的 `day`、证券 `code`、`shares`、`price`，价格单位为原始成交分。封签会把初始成交逐条与独立 C2 参考账核对。

Phase 14 的总量锚点缺少逐日 NAV、现金、成交额及交易明细，不能充当 `C1_M200` 的独立逐分参考。冻结 Trend 的周线联动门禁也不能证明逐日 MA60 退出。若签发参考需要离线重建，由签发方独立登记既定算法、同一时钟和输入，并保管产生的摘要。不得用本次消融的计算结果反填参考账本。

## 外部 IS PIT 原始表

在工作区之外的原始文件目录放入以下同名 CSV 或 Parquet，每类只能放一种格式。代码为带沪深后缀的字符串。日期接受 ISO 或 8 位年月日。`evidence` 为可追溯到供应商发布页、公告或归档回执的证据引用。

| 文件名主干 | 所需字段 |
| --- | --- |
| `a_income_first_pub` | `ts_code,end_date,f_ann_date,ann_date,report_type,update_flag,n_income_attr_p,evidence`。可提供 `available_date`。财政期间自 2014 年起，合并报告首版标记为 `1/0`。同日冲突隔离并登记 |
| `a_equity_first_pub` | 同上，金额列为 `total_hldr_eqy_exc_min_int` |
| `a_industry_versioned` | `ts_code,industry,in_date,out_date,visible_date,out_visible_date,evidence`。历史调出的独立可见日期须不晚于生效日。截止日后的调出日期会清空，未来调入或可见日期报错 |
| `c1_csi300_pe_ttm` | `day,value,unit,source,published_at,available_at,evidence`。全沪深 300 使用 `CSI300.FULL.PE_TTM` 和 `multiple`，IS 1,717 天全覆盖，建议同时提供完整预热 |
| `c1_cgb10y` | 同上，使用 `CHINABOND.CGB.10Y` 和 `percent`，覆盖全部 1,961 个交易所会话。供应商发布和历史可得时间须显式带时区且最迟北京时间 18:00。缺日逐日列出 |

财报公告日期冲突和延迟披露会保留审计记录。`report_rc` 切片、静态行业目录、指数成分股估算 PE 及前值补齐均无法通过这套准入。Tushare 模式接入逐证券两张财报和全指数 `000300.SH` 日估值。用 `c1_csi300_pe_ttm_clocks.csv` 或 Parquet 为后者提供 `day,published_at,available_at,evidence` 独立历史时钟。行业版本和中债曲线仍从上述本地权威归档导入。查询仅在独立采集脚本中发生，且请求截止于 IS，不写项目现役缓存。

## PowerShell 复跑

在 PR #28 工作树根目录运行。先设置外部导出目录、签发包清单和独立可信清单哈希三个环境变量。本地仅有部分证据时，`export` 或导入退出 1，具体缺口仍写入 staging。

~~~powershell
$Python = '.\.venv\Scripts\python.exe'
$Checkout = 'D:\projects\ashare-leader-rotation'
$Stage = 'data\pr28_roe_erp_fractal\staging'
$Bundle = 'data\pr28_roe_erp_fractal\is'
& $Python -B -X utf8 scripts/export_pr28_local_baselines.py --local-root $Checkout export --signed-source $env:PR28_SIGNED_MANIFEST --signed-source-sha256 $env:PR28_SIGNED_SHA256
if ($LASTEXITCODE -ne 0) { throw '本地签名证据尚未齐备' }
& $Python -B -X utf8 scripts/fetch_pr28_is_pit_data.py --provider local_staging --raw-dir $env:PR28_RAW_DIR --calendar "$Stage\local\exchange_sessions.json"
if ($LASTEXITCODE -ne 0) { throw '外部 PIT 数据尚未齐备' }
& $Python -B -X utf8 scripts/export_pr28_local_baselines.py --local-root $Checkout seal
if ($LASTEXITCODE -ne 0) { throw 'IS 封签失败' }
$ManifestSha = (Get-FileHash "$Bundle\manifest.json" -Algorithm SHA256).Hash
& $Python -B -X utf8 scripts/run_pr28_offline_study.py --local-root $Checkout --is-input $Bundle --manifest-sha256 $ManifestSha --require-sealed-is --output reports/pr28_roe_erp_fractal/sealed_is
if ($LASTEXITCODE -ne 0) { throw 'IS 回放与独立参考尚未逐分一致' }
~~~

使用 Tushare 时，将数据导入行替换为下面这条。时钟文件、历史行业和中债曲线仍放在 `PR28_RAW_DIR`。

~~~powershell
& $Python -B -X utf8 scripts/fetch_pr28_is_pit_data.py --provider tushare --allow-network --local-root $Checkout --raw-dir $env:PR28_RAW_DIR --calendar "$Stage\local\exchange_sessions.json" --codes "$Stage\local\pit300_members.json"
~~~

封签完成后保管 `manifest.json` 的 SHA-256。研究入口重验清单、文件集合、PIT 内容和源日历，计算真实费后 IS 差异并核对三个参考账本。报告和新锁写入 `sealed_is`，保留原待补证审计。
