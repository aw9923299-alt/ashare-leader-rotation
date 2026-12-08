# PR #28 · IS 离线审计

研究 ID alr.pr28.roe-erp-fractal。
IS 2016-01-04 至 2023-01-20。合成测试 21 项，行情请求 0。
历史 OOS 保持封存。

## 逐源数据准入

| 来源 | 状态 | 本地覆盖 |
| --- | --- | --- |
| CSI300_close | IS_prefix_inspected | sessions=1717 |
| ETF5 | IS_prefix_inspected | sessions=1717，securities=5，complete_open_rows=7400，open_price_or_factor_gaps=0 |
| ETF9 | IS_prefix_inspected | sessions=1717，securities=9，complete_open_rows=14267，open_price_or_factor_gaps=0 |
| PIT300_ex688 | IS_prefix_inspected | sessions=1717，securities=573，complete_open_rows=500010，open_price_or_factor_gaps=0 |
| equity | missing | 无已接纳记录 |
| frozen_entries | missing | 无已接纳记录 |
| income | missing | 无已接纳记录 |
| industry | missing | 无已接纳记录 |
| industry_static_catalog | static_only | 无已接纳记录 |
| pe | missing | 无已接纳记录 |
| report_rc | unadmitted | IS_dated_slices=473，first_slice=20151001，last_slice=20220813 |
| signed_baselines | missing | 无已接纳记录 |
| stk_holdertrade | unadmitted | IS_dated_slices=28，first_slice=20151001，last_slice=20180102 |
| trend_ma60 | missing | 无已接纳记录 |
| trend_signals | missing | 无已接纳记录 |
| yield | missing | 无已接纳记录 |

## 状态与消融

M200 在 IS 的强态 934 日，弱态 783 日，未就绪 0 日。
有效 ERP 日 0，有效 ECDF 日 0。

- A 缺可核对的两表首发、历史行业及同资格 ValueDiv 回放接线。
- C1 缺全沪深 300 PE 和可核历史发布时钟的中债 10Y。国债 ETF 行情仅用于执行层。
- C2 已检查 PIT 复权开市行情前缀，仍缺母腿逐日 MA60 退出、冻结入场批次及同窗口逐分参考。
- 各路线暂缺可裁决的真实费后消融。

## 旧基线与研究锁

- A_ValueDiv · awaiting_signed_reference_or_input
- C1_M200 · awaiting_signed_reference_or_input
- C2_signed_MA60 · awaiting_signed_reference_or_input

研究锁 SHA-256 为 811382d3fb9638fd076e8fc5b737835cb6bffdce436fece2d1e9fb40a4ff55f9。正式裁决准入 待补证。
冻结文件实测哈希见 is_lock.json。本次未生成现役回放或实盘记录。
