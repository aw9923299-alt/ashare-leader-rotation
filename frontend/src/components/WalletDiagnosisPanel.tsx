import type { Schema } from "../api/client";
import CorrelationHeatmap from "./CorrelationHeatmap";
import EChartBox, { type ChartOption } from "./EChartBox";
import GlossaryTerm from "./GlossaryTerm";
import SecurityCode from "./SecurityCode";
import { DataTable, Empty, Panel } from "./ui";
import { changeClass, decimal, pct, rmb, text } from "../utils/format";

const modelLabels: Record<Schema["WalletPositionDiagnosis"]["model_status"], string> = {
  IN_MODEL_HOLDING: "模型持有中",
  IN_MODEL_BUFFER: "候选前 5 观察",
  IN_POOL_NOT_SELECTED: "池内未入选",
  OUTSIDE_POOL: "池外标的",
};

export default function WalletDiagnosisPanel({data}: {data: Schema["WalletDiagnosis"]}) {
  const risk = data.risk_summary;
  const corr = data.correlation;
  const industries = risk?.industry_breakdown ?? [];
  const industryChart: ChartOption = {
    animation: false, grid: {left: 86, right: 46, bottom: 26, top: 6},
    tooltip: {trigger: "axis", renderMode: "richText", valueFormatter: (value) =>
      typeof value === "number" ? pct(value) : "—"},
    xAxis: {type: "value", min: 0, max: 100,
      axisLabel: {color: "#a7b7c5", formatter: "{value}%"}, splitLine: {lineStyle: {color: "#263644"}}},
    yAxis: {type: "category", inverse: true, data: industries.map((row) => row.industry),
      axisLabel: {color: "#a7b7c5", width: 72, overflow: "truncate"}},
    series: [{type: "bar", data: industries.map((row) => row.weight_pct), itemStyle: {color: "#75aafa"},
      barMaxWidth: 22, label: {show: true, position: "right", color: "#a7b7c5",
        formatter: ({value}) => typeof value === "number" ? pct(value, false, 1) : ""}}],
  };
  return <Panel title="我的持仓量化诊断" description={risk ?
    `快照 ${data.snapshot_day} · 估值 ${data.as_of} · 基准 ${data.benchmark_account}（${text(data.benchmark_as_of)}）` : undefined}>
    {risk ? <>
      {risk.alerts.map((alert) => <div key={alert.code} className={`notice wallet-risk wallet-risk--${alert.level}`}
        role={alert.level === "danger" ? "alert" : undefined}>
        <strong>{alert.title}</strong><span>{alert.detail}</span>
      </div>)}
      <div className="wallet-kpis">
        <div className="panel wallet-kpi"><span>最大单票占比</span>
          <strong className="mono">{pct(risk.max_single_position_weight_pct)}</strong>
          <small>{text(risk.max_single_position_name)} · 占净值</small></div>
        <div className="panel wallet-kpi"><span>最大行业占比</span>
          <strong className="mono">{pct(risk.max_industry_weight_pct)}</strong>
          <small>{text(risk.max_industry)} · 占已定价持仓</small></div>
        <div className="panel wallet-kpi"><span>{data.benchmark_account === "E4M" ? "与主力模型重合度" : "与防御模型重合度"}</span>
          <strong className="mono">{pct(risk.model_overlap_pct)}</strong><small>{data.benchmark_account}</small></div>
        <div className="panel wallet-kpi"><span><GlossaryTerm term="ivol">组合加权波动 (IVOL)</GlossaryTerm></span>
          <strong className="mono">{pct(risk.avg_ivol_60d_pct)}</strong>
          <small>市值覆盖 {pct(risk.ivol_coverage_pct)}</small></div>
      </div>
      <DataTable label="逐股量化诊断" rows={data.items} rowKey={(row) => row.code} columns={[
        {title: "代码 / 简称", render: (row) => <SecurityCode code={row.code} name={row.name} />},
        {title: "仓位占比", numeric: true, render: (row) => pct(row.weight_of_nav_pct)},
        {title: "浮盈亏", numeric: true, render: (row) => <span className={changeClass(row.unrealized_pnl_rmb)}>
          {rmb(row.unrealized_pnl_rmb)}<br />{pct(row.unrealized_pnl_pct, true)}</span>},
        {title: "PE / 股息率", numeric: true, render: (row) => `${decimal(row.pe_ttm)} / ${pct(row.dv_ttm)}`},
        {title: "ValueDiv 排名", heading: <GlossaryTerm term="valuediv">ValueDiv 排名</GlossaryTerm>, numeric: true,
          render: (row) => row.valuediv_rank == null ? "—" : `#${row.valuediv_rank} / ${row.valuediv_total}`},
        {title: "60日波动", numeric: true, render: (row) => pct(row.ivol_60d_pct)},
        {title: "均线趋势", render: (row) => <span title={`MA20 ${pct(row.ma20_bias_pct, true)} · MA60 ${pct(row.ma60_bias_pct, true)} · MA200 ${pct(row.ma200_bias_pct, true)}`}>
          {row.trend_label}</span>},
        {title: "模型对照", render: (row) => <span className="wallet-model-badge" data-status={row.model_status}>
          {modelLabels[row.model_status]}</span>},
        {title: "大白话评语", render: (row) => <span className="wallet-comment">{row.plain_comment}</span>},
      ]} />
      <div className="wallet-diagnosis-charts">
        <Panel title="我的持仓行业占比" description="按已定价持仓市值">
          {industries.length ? <EChartBox label="我的持仓行业占比" option={industryChart} className="wallet-industry-chart" />
            : <Empty label="暂无已定价持仓" />}
        </Panel>
        <Panel title="持仓相关性热力矩阵" description={corr.codes.length >= 2 ?
          `共同有效交易日 ${corr.common_days} / ${corr.lookback}` : undefined}>
          {corr.codes.length >= 2 ? <CorrelationHeatmap label="持仓相关性热力矩阵" data={corr}
            className="wallet-correlation-chart" /> : <Empty label="至少需要两只已定价证券" />}
        </Panel>
      </div>
    </> : <Empty label="录入实盘快照后即可查看持仓诊断" />}
  </Panel>;
}
