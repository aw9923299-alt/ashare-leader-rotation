# Phase 24 挂牌首日准入与回放

现有行情预检退出 1。33 个主力合约日均缺可核验的盘前绝对板价原件。五个挂牌首日的 37 条候选板价通过数值初检，盘前可用时点仍待原件核实。

[33 条主力缺口和五个挂牌日](../reports/phase24_futures_cta/phase24_followup_coverage_gaps.csv) · [历史证据复核](../reports/phase24_futures_cta/phase24_opening_evidence_recheck.md)

## 准入后重跑

经核验的全量板价 Parquet 应包含 `trade_date`、`contract_code`、`up_limit`、`down_limit`。已核准的五个挂牌首日仍计入覆盖会话，逐合约证据通过后可登记无信号、无订单。下一交易会话沿用上一会话主力排序。盘前快照仍待收件，须按下列口径先核验原件。

- 对缺口表的 33 个主力键逐条核对交付许可、原件里的交易所、真实合约、交易日、绝对上下限和可用时点。另分别核对五个挂牌首日的 37 条候选板价的盘前可用时点。候选文件里的绝对价可与来源对照。
- 对照交易所当日交易时段确认首次撮合时点。夜盘按自然日时戳与所属交易日分别记录。盘口统计时间、后续日盘第一条 Tick 或盘后整理时间均不能证明板价盘前可用。
- 留存原件与核验回执。CSV 回执使用 `trade_date,contract_code,up_limit,down_limit,available_at,first_match_at,source,artifact,sha256`。两处时间使用带 `+08:00` 的 ISO 8601 时间戳。 `source` 标明来源及原件中已核对的记录位置。 `artifact` 是相对回执目录的原件路径，`sha256` 是原件摘要。程序检查原件摘要、回执时点、主键及其与回放板价的对应关系。逐条核对供应商原件后再填回执。
- 合并已核验的板价到新的全量 Parquet，保留既有候选与原件。挂牌公告原件由 [挂牌准入配置](../data/verified/phase24_first_listings.json) 固定 SHA-256，本地目录为 `data/lake/evidence/phase24_gate_followup/`。换月缺口继续纳入撮合拒单审计。

下面的 PowerShell 命令在两个分段的覆盖预检通过后启动正式回放。

```powershell
$env:PYTHONUTF8 = '1'
$py = '../ashare-leader-rotation/.venv/Scripts/python.exe'
$calendar = 'data/lake/phase24_calendar_20261203.csv'
$limits = 'data/lake/cn_futures/opening_limits/part.parquet'
$evidence = 'data/lake/evidence/phase24_gate_followup/opening_limit_receipt.csv'
$inputs = @('--calendar', $calendar, '--opening-limits', $limits, '--opening-limit-evidence', $evidence)
& $py scripts/run_phase24_futures_cta_study.py @inputs --coverage-only
if ($LASTEXITCODE -eq 0) {
    & $py scripts/run_phase24_futures_cta_study.py @inputs --out reports/phase24_futures_cta/quant_audit_followup
}
```
