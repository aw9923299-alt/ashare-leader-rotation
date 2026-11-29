import { useQuery } from "@tanstack/react-query";
import { Activity, ArrowRight, Gauge, ShieldCheck, Wallet } from "lucide-react";
import { Link } from "react-router-dom";
import type { Schema } from "../api/client";
import { workbenchOverviewQuery, workbenchPositionsQuery } from "../api/queries";
import EChartBox, { type ChartOption } from "../components/EChartBox";
import KpiCard from "../components/KpiCard";
import { DataTable, Empty, PageHeading, Panel, QueryNotice } from "../components/ui";
import { assetLabels, useAssetScope } from "../state";
import { categoryAxis, chartFrame, valueAxis } from "../utils/charts";
import { changeClass, decimal, integer, pct, rmb, text } from "../utils/format";

type EquityPoint = Schema["WorkbenchEquityPoint"];
type PlotPoint = EquityPoint & {snapshotDay: string};

function alignEquityPoints(points: EquityPoint[], compare: boolean): PlotPoint[] {
  const aligned: PlotPoint[] = [];
  let lastBenchmark: PlotPoint | undefined;
  for (const row of [...points].sort((a, b) => a.day.localeCompare(b.day))) {
    if (compare && row.shadow_equity_rmb == null && lastBenchmark) {
      lastBenchmark.personal_equity_rmb = row.personal_equity_rmb;
      lastBenchmark.snapshotDay = row.day;
      continue;
    }
    const point = {...row, snapshotDay: row.day};
    aligned.push(point);
    if (row.shadow_equity_rmb != null) lastBenchmark = point;
  }
  return aligned;
}

function equityCurve(history: EquityPoint[], compare: boolean): ChartOption {
  const points = alignEquityPoints(history, compare);
  const names = compare ? ["个人账户权益", "E4M 影子净值"] : ["期货账户权益"];
  const data = [points.map((row) => row.personal_equity_rmb), points.map((row) => row.shadow_equity_rmb)];
  return {
    ...chartFrame,
    tooltip: {...chartFrame.tooltip, formatter: (params) => {
      const series = Array.isArray(params) ? params : [params];
      const point = points[series[0]?.dataIndex ?? -1];
      if (!point) return "";
      const values = series.map(({seriesName, value}) => (seriesName ?? "") + "  " +
        rmb(typeof value === "number" ? value : null));
      const snapshot = point.snapshotDay !== point.day ? ["快照 " + point.snapshotDay] : [];
      return [point.day, ...values, ...snapshot].join("\n");
    }},
    grid: {top: 37, left: 77, right: 22, bottom: 36},
    legend: {textStyle: {color: "#a7b7c5"}, data: names},
    xAxis: {...categoryAxis, data: points.map(({day}) => day)},
    yAxis: {...valueAxis, scale: true, axisLabel: {formatter: (amount: number) => rmb(amount, 0)}},
    series: names.map((name, i) => ({name, type: "line", data: data[i], connectNulls: true,
      showSymbol: i === 0, symbolSize: 5, itemStyle: {color: i === 0 ? "#63e1bd" : "#85a8da"}})),
  };
}

const riskLabels = {healthy: "正常", caution: "关注", danger: "高风险"};

export default function DashboardPage() {
  const {scope} = useAssetScope();
  const overview = useQuery(workbenchOverviewQuery(scope));
  const positions = useQuery(workbenchPositionsQuery(scope));
  const data = overview.data;
  const k = data?.kpi;
  const alert = data?.top_alerts[0];
  const compare = scope !== "cn_future";
  return <div className="page personal-page">
    <PageHeading title="总览驾驶舱" description="查看个人账户权益、风险敞口和今日待办。"
      actions={<span className="workbench-asof">估值截面 <b className="mono">{text(data?.as_of)}</b></span>} />
    <QueryNotice query={overview} />
    {alert && <div className={"workbench-alert " + alert.level}>
      <ShieldCheck size={17} aria-hidden="true" /><strong>{alert.title}</strong>
      <span>{alert.detail}</span>{alert.action_route && <Link to={alert.action_route}>查看 <ArrowRight size={14} /></Link>}
    </div>}
    <div className="kpi-grid">
      <KpiCard label="真实总权益" value={rmb(k?.total_equity_rmb)} note={scope === "cn_future"
        ? "来自期货快照" : scope === "cn_equity" ? "股票与 ETF 市值加现金" : "股票权益与期货账户权益"} icon={Wallet} />
      <KpiCard label="净风险敞口" value={pct(k?.net_exposure_pct, true)}
        note={scope === "cn_equity" ? "股票与 ETF 市值 / 权益" : "含期货方向调整后名义价值"} icon={Gauge} />
      <KpiCard label="组合体检" value={decimal(k?.portfolio_quant_score, 1)}
        note={"市值加权 · IVOL " + pct(k?.avg_ivol_60d_pct, false, 1)} icon={Activity} />
      <KpiCard label="风控状态" value={k ? riskLabels[k.risk_level] : "—"}
        note={k?.risk_headline ?? "等待读取"} icon={ShieldCheck} tone={k && "risk-" + k.risk_level} />
    </div>
    <div className="personal-dashboard-grid">
      <Panel title="净值对比曲线" description={compare ? "以元显示实录权益与 E4M 影子净值，入金与出金计入权益变化。" : "期货账户快照权益。"}>
        {data && ((data.equity_history ?? []).length
          ? <EChartBox label="个人账户净值对比曲线" className="personal-nav-chart" option={equityCurve(data.equity_history, compare)} />
          : <Empty label="录入账户快照后查看历史权益" />)}
      </Panel>
      <Panel title="账户状态" actions={<Link to="/plans" className="workbench-link">交易计划 <ArrowRight size={14} /></Link>}>
        <dl className="account-status">
          <div><dt>待执行计划</dt><dd className="mono">{integer(data?.pending_plans_count)}</dd></div>
          {scope !== "cn_future" && <div><dt>股票可用现金</dt><dd className="mono">{rmb(k?.stock_cash_rmb)}</dd></div>}
          {scope !== "cn_equity" && <div><dt>期货保证金</dt><dd className="mono">{data?.futures_adapter_mode === "manual_reference" ? rmb(k?.futures_margin_used_rmb) : "—"}</dd></div>}
          {data?.sessions.map((s) => <div key={s.asset_class}><dt>{s.label}</dt><dd>{s.state === "open" ? "交易中" :
            s.state === "night_session" ? "夜盘" : s.state === "closed" ? "休市" : s.provenance_summary}</dd></div>)}
        </dl>
      </Panel>
    </div>
    <Panel title="持仓摘要" actions={<Link to="/positions" className="workbench-link">全部持仓 <ArrowRight size={14} /></Link>}>
      <QueryNotice query={positions} />
      {positions.data && <DataTable label="持仓摘要" empty="录入账户快照后查看持仓" rows={positions.data.items.slice(0, 5)}
        rowKey={(row) => row.symbol + row.direction} columns={[
          {title: "标的", render: (row) => <>{row.name} <span className="mono muted">{row.symbol}</span></>},
          {title: "资产", render: (row) => assetLabels[row.asset_class]},
          {title: "市值 / 名义价值", numeric: true, render: (row) => rmb(row.market_value_rmb)},
          {title: "权益占比", numeric: true, render: (row) => pct(row.weight_of_total_pct)},
          {title: "浮盈亏", numeric: true, render: (row) => <span className={changeClass(row.unrealized_pnl_rmb)}>{rmb(row.unrealized_pnl_rmb)}</span>},
          {title: "模型建议", render: (row) => row.action_label},
        ]} />}
    </Panel>
  </div>;
}
