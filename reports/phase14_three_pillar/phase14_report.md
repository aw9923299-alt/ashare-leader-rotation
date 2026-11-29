# Phase 14 纯跨资产三柱、软分散与 6 折滚动验证

## 纳指公告核销

公告请求累计 2 次，最近一次重跑新增 0 次，Tushare HTTP 0 次。 纳指状态为 verified。

沪市 2015-01-05 至 2026-11-20 共 2887 个会话。纳指有 2886 条开市日线，2022-01-13 全日停牌。2022-01-14 开盘前过夜持仓按 5 倍折算，供应商因子 5.0019 较官方比例偏高 3.8000 bp。复牌供应商前收 1.038 元，按前一收盘价除以 5 得 1.0384 元。 信号用官方折算因子和 ETF 自身开市序列。

[上海证券交易所公告](https://www.sse.com.cn/disclosure/fund/announcement/c/new/2022-01-04/513100_20220104_1_0U96WMU8.pdf) · [国泰基金拆分结果](https://static.cninfo.com.cn/finalpage/2022-01-14/1212179309.PDF)

2021-07-26 供应商前收与前一收盘价存在独立差异，复权比例当日保持 1，差异已逐日登记。

## 纯跨资产压舱柱

先通过 48 组 E4M、DEF50 和 Phase 10 60/40 锚点。 静态 IS 锁定 DEF_HYBRID_50_50 与 MACRO_GNB_SHARPE_INVVOL。 2018 与 2026 回撤窗截取 W1 已有持仓，窗口初值取前一交易日净值。

组合各腿按分配资金分别回放，年度净值划转每边 10 bp。 划转沿用分腿收益路径。整手与 ADV 拦截以各腿初始资金核算。组合 ETF 胜率对应压舱腿。

| 方案 | 窗口 | CAGR % | MaxDD % | Calmar | 纳指 / 黄金 / 国债拦截 |
| --- | --- | ---: | ---: | ---: | --- |
| E4M | W1 | 11.84 | -26.57 | 0.446 | 0 / 0 / 0 |
| E4M | OOS | 11.93 | -17.11 | 0.697 | 0 / 0 / 0 |
| E4M | STRESS_2018 | -33.74 | -26.57 | -1.270 | 0 / 0 / 0 |
| E4M | STRESS_2026 | -37.36 | -17.08 | -2.188 | 0 / 0 / 0 |
| BLEND_E4M_XASSET_60_40 | W1 | 11.43 | -23.95 | 0.477 | 0 / 0 / 0 |
| BLEND_E4M_XASSET_60_40 | OOS | 13.87 | -10.93 | 1.269 | 0 / 0 / 0 |
| BLEND_E4M_XASSET_60_40 | STRESS_2018 | -30.31 | -23.95 | -1.265 | 0 / 0 / 0 |
| BLEND_E4M_XASSET_60_40 | STRESS_2026 | -23.15 | -10.91 | -2.121 | 0 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__70_30 | W1 | 11.95 | -15.25 | 0.784 | 4 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__70_30 | OOS | 13.94 | -12.64 | 1.103 | 0 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__70_30 | STRESS_2018 | -19.46 | -14.78 | -1.317 | 0 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__70_30 | STRESS_2026 | -28.24 | -11.99 | -2.356 | 0 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__60_40 | W1 | 12.60 | -13.99 | 0.901 | 5 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__60_40 | OOS | 15.52 | -12.19 | 1.273 | 0 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__60_40 | STRESS_2018 | -15.28 | -11.59 | -1.318 | 0 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__60_40 | STRESS_2026 | -25.96 | -10.71 | -2.424 | 0 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__50_50 | W1 | 13.24 | -13.82 | 0.958 | 9 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__50_50 | OOS | 17.10 | -11.99 | 1.427 | 0 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__50_50 | STRESS_2018 | -10.94 | -8.86 | -1.234 | 0 / 0 / 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__50_50 | STRESS_2026 | -23.66 | -9.43 | -2.508 | 0 / 0 / 0 |

| W1 方案 | 资金元 | 513100 拦截 | 518880 拦截 | 511010 拦截 |
| --- | ---: | ---: | ---: | ---: |
| MACRO_GNB_SHARPE_INVVOL | 450000 | 22 | 0 | 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__70_30 | 450000 | 4 | 0 | 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__60_40 | 450000 | 5 | 0 | 0 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__50_50 | 450000 | 9 | 0 | 0 |
| MACRO_GNB_SHARPE_INVVOL | 2000000 | 117 | 0 | 13 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__70_30 | 2000000 | 28 | 0 | 1 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__60_40 | 2000000 | 42 | 0 | 3 |
| DEF_HYBRID_50_50__MACRO_GNB_SHARPE_INVVOL__50_50 | 2000000 | 56 | 0 | 4 |

## 防御软分散

| 方案 | W1 CAGR % | W1 MaxDD % | 年换手 % | 换手增幅 % | 单行业峰值 % |
| --- | ---: | ---: | ---: | ---: | ---: |
| E4M | 11.84 | -26.57 | 269.88 | 0.00 | 58.71 |
| DEF_HYBRID_50_50 | 10.01 | -24.31 | 185.59 | -31.23 | 30.95 |
| DEF_SOFT_DECAY_015 | 6.55 | -31.12 | 395.51 | 46.55 | 24.59 |
| DEF_K4_CLEAN | 10.80 | -24.94 | 254.48 | -5.71 | 58.54 |
| DEF_K5_CLEAN | 9.75 | -26.74 | 230.63 | -14.54 | 57.72 |

2026-11-26 截面状态为 verified_stock_and_etf5_dividend_quote_pending。个股持仓来自已入账行情，缺少已核销前瞻报价的红利 ETF 行单列目标权重和缺证状态。

## 扩展样本外验证

每折只以训练截止日可见净值排名。测试使用从 2016 年起预热的锁定候选，精确截取连续测试日收益。切换当天对变动的资金份额收取每边 10 bp，末折覆盖 2025 至 2026 年冻结日。
三条赛道及两条基线的连续日净值以分计。 [滚动样本外净值](phase14_walkforward_equity.csv)

| 折 | 训练末日 | 测试窗 | 锁定防御 | 锁定压舱 | 三柱 MaxDD % | 三柱 Calmar | 胜 E4M | 胜原 60/40 |
| --- | --- | --- | --- | --- | ---: | ---: | --- | --- |
| 1 | 2019-12-31 | 2020-01-02—2020-12-31 | DEF_K4_CLEAN | MACRO_GNB_SHARPE_INVVOL | -14.26 | 1.394 | 是 | 是 |
| 2 | 2020-12-31 | 2021-01-04—2021-12-31 | DEF_K4_CLEAN | MACRO_GNB_SHARPE_INVVOL | -12.03 | 0.239 | 否 | 是 |
| 3 | 2021-12-31 | 2022-01-04—2022-12-30 | DEF_HYBRID_50_50 | MACRO_GNB_SHARPE_INVVOL | -7.13 | -0.128 | 是 | 是 |
| 4 | 2022-12-30 | 2023-01-03—2023-12-29 | DEF_HYBRID_50_50 | MACRO_GNB_SHARPE_INVVOL | -3.72 | 2.328 | 是 | 是 |
| 5 | 2023-12-29 | 2024-01-02—2024-12-31 | DEF_HYBRID_50_50 | MACRO_GNB_SHARPE_INVVOL | -5.75 | 4.039 | 是 | 是 |
| 6 | 2024-12-31 | 2025-01-02—2026-11-20 | DEF_K4_CLEAN | MACRO_GNB_SHARPE_INVVOL | -12.08 | 1.340 | 是 | 是 |

| 7 年拼接 | CAGR % | MaxDD % | Sharpe | Calmar | 胜 E4M / 6 |
| --- | ---: | ---: | ---: | ---: | ---: |
| WF_MACRO_SELECTOR | 17.300 | -17.920 | 1.209 | 0.965 | 5 |
| WF_DEFENSE_SELECTOR | 8.182 | -17.366 | 0.584 | 0.471 | 3 |
| WF_FULL_THREE_PILLAR | 11.869 | -14.262 | 0.966 | 0.832 | 5 |
| E4M | 10.946 | -17.075 | 0.738 | 0.641 | 0 |
| BLEND_E4M_XASSET_60_40 | 10.817 | -13.813 | 0.838 | 0.783 | 6 |

## 配对置换与裁决

所有锁定项对 E4M 和原 60/40 分别进行每窗 200 次配对置换，块长 20 个交易日。 CSV 共包含 9600 条指标置换记录，含 Calmar、回撤收窄和适用项的选股胜率检验。

| 赛道 | 裁决 | 未满足门槛 |
| --- | --- | --- |
| WF_FULL_THREE_PILLAR | ARCHIVE_ONLY | wf_and_w1_drawdown |
| DEF_HYBRID_50_50 | ARCHIVE_ONLY | cagr、oos_and_wf_calmar |
| DEF_SOFT_DECAY_015 | ARCHIVE_ONLY | locked_in_is、turnover、cagr、oos_and_wf_calmar、stock_hit_rate |
| DEF_K4_CLEAN | ARCHIVE_ONLY | locked_in_is、industry_reduction、cagr、oos_and_wf_calmar、stock_hit_rate |
| DEF_K5_CLEAN | ARCHIVE_ONLY | locked_in_is、industry_reduction、cagr、oos_and_wf_calmar、stock_hit_rate |

## 工程验收

起止哈希覆盖 404 个受保护路径及 5 个 Phase 9B 编译文件。 Stage 2 HTTP 0。stock_issues = 0，etf_issues = 0，production_replay = not_executed_v2_research_only。

| ETF | 行数 | 首日 | 末日 | 可用时点 |
| --- | ---: | --- | --- | --- |
| 159915.SZ | 2886 | 2015-01-05 | 2026-11-20 | trade_date_close |
| 510050.SH | 2887 | 2015-01-05 | 2026-11-20 | trade_date_close |
| 510300.SH | 2887 | 2015-01-05 | 2026-11-20 | trade_date_close |
| 510500.SH | 2885 | 2015-01-05 | 2026-11-20 | trade_date_close |
| 510880.SH | 2887 | 2015-01-05 | 2026-11-20 | trade_date_close |
| 511010.SH | 2887 | 2015-01-05 | 2026-11-20 | trade_date_close |
| 513100.SH | 2886 | 2015-01-05 | 2026-11-20 | trade_date_close |
| 518880.SH | 2887 | 2015-01-05 | 2026-11-20 | trade_date_close |
| 588000.SH | 1459 | 2020-11-16 | 2026-11-20 | trade_date_close |

- engine.py SHA-256 090dc7f92ca6f90f4e76ad07a5606dfbbac7a044e87ab572215dce54d38bda80
- offline/engine.js SHA-256 26094e36ba5c79a243cce72fa5604e723fd485f851da237360b6228bc05ef945

| 验证 | 退出码 | 结果 |
| --- | ---: | --- |
| backend_api | 0 | 4 项通过，0 失败，0 跳过 |
| check_types | 0 | 前端类型一致性通过 |
| diff_check | 0 | git diff --check 通过 |
| docker_build | 0 | 基于本地依赖镜像增量构建通过 |
| docker_preflight | 0 | 禁网下主页面及研究接口通过 |
| docker_smoke | 0 | 本机 HTTP 200，容器 healthy，行情外联禁用 |
| docker_up | 0 | Interactive 容器重启通过 |
| final_integrity | 0 | 容器重启后再校验通过 |
| final_openapi | 0 | 容器重启后再校验通过 |
| frontend_build | 0 | 前端生产构建通过，Vite 提示压缩后有分块超过 500 kB |
| gen_types | 0 | 前端类型生成通过 |
| integrity | 0 | 冻结引擎及输入检查通过 |
| openapi | 0 | 签发版与增量契约检查通过 |
| phase14_tests | 0 | 8 项通过，0 失败，0 跳过 |
| python_repository | 0 | 223 项通过，0 失败，0 跳过，含 Phase 14 |
| stage1 | 0 | 公告核销通过 |
| stage1_cache | 0 | 缓存复查通过，新增公网 HTTP 0 |
| stage2 | 0 | 原始全量回放通过 |
| stage2_equity | 0 | 重跑通过，含完整逐日滚动净值 |
| typecheck | 0 | TypeScript 编译检查通过 |
| vitest | 0 | 24 项通过，0 失败，0 跳过 |
