# Phase 24 期货原始证据与覆盖复核

审计日为 2026-12-04。同步窗口为 2015-12-15 至 2026-12-03，回放协议的 IS 为 2016-01-04 至 2023-01-20，OOS 起点为 2023-01-21。

| 检查 | 实测 |
| --- | --- |
| 期货数据湖同步 | 退出 0。17 品种，2,665 个有行情的会话，432,603 条日线，37,586 条主力映射，34,378 条仓单。1,933 个合约区间全部完成，仓单终端切片饱和数为 0。 |
| 仓单单位对账 | SC 964 日、AG 18 日、AU 18 日。逐笔仓库名称和数量匹配，官方已发布的分区小计与总量一致。独立重读原始文件，1,000 条证据摘要全部匹配 Parquet 收据。 |
| 盘前板价候选 | 17 品种共 432,244 条绝对板价通过日期、合约、数值与唯一性初检。供应商另有 364 条空值或无效记录，涉及 9 个日期。候选分区留在本地隔离数据湖。 |
| IS 覆盖 | 退出 1。SC、LH 的挂牌首日缺前一会话主力映射，原始日线分别为 15、3 条。 |
| OOS 覆盖 | 退出 1。LC、EC、PS 的挂牌首日缺前一会话主力映射，原始日线分别为 7、5、7 条。另有 33 个主力合约日缺可验证的绝对板价，其中 17 条集中于 2026-01-30。 |
| 签发 | 正式 IS 锁和 OOS 裁决均未生成。覆盖验证出站请求为 0。 |

[完整门禁缺口表](phase24_followup_coverage_gaps.csv) 可用于向行情源索取合约日证据。完整回放还须满足旧合约换月成交与缺板价拒单审计。

## 官方原件

- 2024-03-21 起仓单原件使用整数数量和双语地区名。该日 SC 官方总量 5,609,000 桶，辽宁小计 3,839,000 桶。原件 SHA-256 为 `f3d89d7737044edf085ae0a7b82598995a8bc9750966818862e8968631075d79`。[上期所仓单原件](https://www.shfe.com.cn/data/tradedata/future/dailydata/20240321dailystock.dat)
- 2019-02-22 的同份原件核实 SC 2,774,000 桶、AG 1,261,011 千克及 AU 2,760 千克。原件 SHA-256 为 `63dcbdaab6c901ac6ca1c26e3a5098d4ec057d150b032b3103b4c1028f0034af`。[上期所仓单原件](https://www.shfe.com.cn/data/tradedata/future/dailydata/20190222dailystock.dat)
- 2026-01-29 的参数原件于 16:15:14 更新，`cu2602` 与 `cu2603` 的 `UPPER_VALUE`、`LOWER_VALUE` 均为 0.09，`PRICE_LIMITS` 为空。2026-01-30 的 16:35:14 原件同样只给幅度。上期所 2026 年 1 月报表和上期能源年度报表的 14 个字段也未包含绝对板价。盘前行情快照的 `UpperLimitPrice`、`LowerLimitPrice` 可提供所需字段，当前未取得缺口日期的快照档案。[1 月 29 日交易参数原件](https://www.shfe.com.cn/data/busiparamdata/future/ContractDailyTradeArgument20260129.dat) · [1 月 30 日交易参数原件](https://www.shfe.com.cn/data/busiparamdata/future/ContractDailyTradeArgument20260130.dat) · [上期所数据下载](https://www.shfe.com.cn/reports/tradedata/datadownload/) · [交易与行情接口规范](https://www.shfe.com.cn/services/technology/technical_download/202509/P020250912633421697476.pdf#page=190)

## 准入后重跑

经核验的全量板价 Parquet 应包含 `trade_date`、`contract_code`、`up_limit`、`down_limit`。挂牌首日的信号缺口还需单独解决，保持前一会话主力规则与现有覆盖门禁。下面的 PowerShell 命令以覆盖验证的退出码控制正式回放。

```powershell
$env:PYTHONUTF8 = '1'
$py = '../ashare-leader-rotation/.venv/Scripts/python.exe'
$calendar = 'data/lake/phase24_calendar_20261203.csv'
$limits = 'data/lake/cn_futures/opening_limits/part.parquet'
& $py scripts/run_phase24_futures_cta_study.py --calendar $calendar --opening-limits $limits --coverage-only
if ($LASTEXITCODE -eq 0) {
    & $py scripts/run_phase24_futures_cta_study.py --calendar $calendar --opening-limits $limits --out reports/phase24_futures_cta/quant_audit_followup
}
```
