# Phase 24 严苛日线回放

旧版 PR #24 绩效裁决已作废。旧撮合用同日高低收推断封板，且周调仓可能按旧波动率低估持仓风险。历史产物保留用于追溯。

## 盘前板价与挂牌首日

按 [33 个主力合约日](../reports/phase24_futures_cta/phase24_followup_coverage_gaps.csv) 和 [37 个挂牌首日合约日](../data/verified/phase24_first_listings.json) 隔离缺失或存疑的板价。没有准入回执时，两侧板价在撮合输入中均视为缺失。实际尝试的订单拒绝并记入 `missing_limit_orders`。挂牌首日逐合约检查公告、日线、下一会话主力排名及已提供的板价证据，当日无信号、无订单。未核验板价单独记录，进入签发门槛。其他主力日的缺板价仍令覆盖预检失败，旧合约换月仍须通过撮合校验。

默认板价入口为本地湖的 `cn_futures/opening_limits/part.parquet`。本次实测使用已留存的 `followup_opening_limits/candidate.parquet`。也可显式指定带 `trade_date,contract_code,up_limit,down_limit` 的本地 Parquet。已有的逐键原件回执仍可使用，字段与历史准入一致。已提供回执若与行情冲突、超过首次撮合时点或原件哈希失配，预检失败。

## 实测归档

2026-12-06 的 IS、OOS 预检和严格日线回放均退出 0。IS 锁定 `C2_TSMOM_CARRY` 和年化目标波动率 12%，OOS 裁决为 `ARCHIVE_ONLY`。锁定策略两档资金的缺板价拒单均为 0，逐笔跟踪确认两个账本均未尝试对 70 个隔离键下单。200 万元分解对照 `LONG_FIXED`、`LONG_SCALED` 各真实拒单 1 笔，均计入审计并判为不合格。70 个隔离键使盘前证据签发门槛未通过。

17 品种应有交易会话均有日线，逐合约核对有 5 个非主力日线键缺失。SC2005.INE 为 2019-05-06 至 2019-05-09 四个交易日，SC2206.INE 为 2019-06-03。已配置日线源的存档区间响应缺这五行。上期能源公开历史入口本次返回人机验证页，尚无可入库原件。

[正式回放](../reports/phase24_futures_cta/strict_daily_20261206/phase24_report.md) · [覆盖审计](../reports/phase24_futures_cta/strict_daily_20261206/phase24_coverage_audit.json) · [真实拒单跟踪](../reports/phase24_futures_cta/strict_daily_20261206/phase24_order_attempt_audit.json)

## 本地预检与回放

```powershell
$env:PYTHONUTF8 = '1'
$py = '../ashare-leader-rotation/.venv/Scripts/python.exe'
$inputs = @('--calendar', 'data/lake/phase24_calendar_20261203.csv',
            '--opening-limits', 'data/lake/followup_opening_limits/candidate.parquet')
& $py scripts/run_phase24_futures_cta_study.py @inputs --coverage-only
if ($LASTEXITCODE -eq 0) {
    $runOut = 'data/lake/phase24_strict_daily_rerun_' + (Get-Date -Format 'yyyyMMdd_HHmmss_ffff')
    & $py scripts/run_phase24_futures_cta_study.py @inputs --out $runOut
}
```

## SC 日线复采

需要再次验证当前配置的日线接口时，将 SC 查询写入单独的本地湖。核对上面五个键的原始行情、成交量和持仓量后，按原有日线准入口径更新正式研究输入。缺源继续记录缺失。上期能源原始公开日报也可用于核对。[期货日线接口](https://tushare.pro/document/2?doc_id=138) · [上期能源数据下载](https://www.ine.cn/reports/tradedata/datadownload/)

```powershell
$env:PYTHONUTF8 = '1'
$py = '../ashare-leader-rotation/.venv/Scripts/python.exe'
$priorLake = $env:ASHARE_LAKE_DIR
$probeLake = Join-Path $PWD ('data/lake/phase24_sc_probe_' + (Get-Date -Format 'yyyyMMdd_HHmmss_ffff'))
try {
    $env:ASHARE_LAKE_DIR = $probeLake
    & $py scripts/sync_cn_futures_lake.py --products SC --mode range --start-date 2019-05-06 --end-date 2019-06-04 --resume
    if ($LASTEXITCODE -ne 0) { throw 'SC 日线复采失败' }
} finally {
    $env:ASHARE_LAKE_DIR = $priorLake
}
```
