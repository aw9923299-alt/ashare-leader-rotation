import { useQuery } from "@tanstack/react-query";
import { Activity, ArrowLeftRight, Crosshair, Target } from "lucide-react";
import { useState } from "react";
import { api, type Schema } from "../api/client";
import EChartBox, { type ChartOption } from "../components/EChartBox";
import GlossaryTerm from "../components/GlossaryTerm";
import KpiCard from "../components/KpiCard";
import SecurityCode from "../components/SecurityCode";
import { DataTable, Empty, PageHeading, Panel, QueryNotice, Segmented, type Column } from "../components/ui";
import { useCapital } from "../state";
import { categoryAxis, chartFrame, valueAxis } from "../utils/charts";
import { decimal, pct, pp, text } from "../utils/format";

const scopes = [["live", "实盘前瞻复盘"], ["historical", "历史 11 年基线复盘"]] as const;
const kindLabel = {stock: "防御选股", rank: "选股排序", swap: "换仓", etf5: "宽基 ETF 轮动", x3: "跨资产轮动", m200: "大盘强弱"};
const actionLabel: Record<string, string> = {buy: "新买入", hold: "继续持有", swap: "换出并买入", select: "月末选入"};

const columns: Column<Schema["ForecastResult"]>[] = [
  {title: "信号或换仓日", render: (row) => row.day},
  {title: "来源", render: (row) => kindLabel[row.kind]},
  {title: "证券", render: (row) => <>{row.old_code && <><SecurityCode code={row.old_code} /> → </>}
    {row.code ? <SecurityCode code={row.code} /> : row.kind === "m200" ? "沪深 300" : "—"}</>},
  {title: "操作", render: (row) => row.action ? actionLabel[row.action] : row.weak === null ? "—" : row.weak ? "弱市减仓" : "强市观察"},
  {title: "T+5 收益", numeric: true, render: (row) => pct(row.return_5d_pct, true)},
  {title: "T+20 收益", numeric: true, render: (row) => pct(row.return_20d_pct, true)},
  {title: "到期比较", numeric: true, render: (row) => pp(row.swap_alpha_20d_pp ?? row.month_excess_pp ?? row.excess_20d_pp, true)},
  {title: "评分状态", render: (row) => <span className={row.status === "pending_maturity" ? "muted" : ""}>{row.assessment}</span>},
];

export default function AccuracyPage() {
  const capital = useCapital();
  const [scope, setScope] = useState<typeof scopes[number][0]>("live");
  const query = useQuery({queryKey: ["audit", "accuracy", scope, capital],
    queryFn: ({signal}) => api.accuracy({scope, capital_rmb: capital}, signal)});
  const data = query.data;
  const points = data?.rolling_ic_series ?? [];
  const chart: ChartOption = {
    ...chartFrame, legend: {textStyle: {color: "#b2c0d0"}},
    xAxis: {...categoryAxis, data: points.map((p) => p.day), axisLabel: {...categoryAxis.axisLabel, hideOverlap: true}},
    yAxis: {...valueAxis, axisLabel: {formatter: (value: number) => decimal(value, 2)}},
    series: [
      {name: "12 周滚动 IC", type: "line", showSymbol: points.length < 20, data: points.map((p) => p.rolling_ic_12w),
        color: "#72d4bd", lineStyle: {width: 2}},
      {name: "零轴", type: "line", showSymbol: false, data: points.map(() => 0), lineStyle: {type: "dashed", color: "#e8af68"}},
    ],
  };
  return <div className="page">
    <PageHeading title="预测准确度复盘" description="按信号发出时已知的信息登记，到期后再核对收益与基准。"
      actions={<Segmented label="复盘范围" options={scopes} value={scope} onChange={setScope} />} />
    <QueryNotice query={query} />
    {data && <>
      <div className="focus-line"><span>复盘截至 {text(data.as_of)}</span>
        {data.factor_decay_warning && <strong className="amber-text">排序衰减预警 · 最近 12 周均值低于零</strong>}
      </div>
      <div className="kpi-grid">
        <KpiCard label={<GlossaryTerm term="hit">选股 20 日跑赢比例</GlossaryTerm>} icon={Target}
          value={pct(data.stock_hit_rate_20d_pct)} note={`5 日命中 ${pct(data.stock_hit_rate_5d_pct)} · 20 日平均超额 ${pp(data.avg_excess_20d_pp, true)}`} />
        <KpiCard label={<GlossaryTerm term="rankIc" />} icon={Activity} value={decimal(data.rolling_ic_12w, 3)}
          note={`已到期周信号 ${data.counts.rank_ic ?? 0} 条`} tone={data.factor_decay_warning ? "amber-text" : ""} />
        <KpiCard label="换仓净胜率" icon={ArrowLeftRight} value={pct(data.swap_win_rate_pct)}
          note={`20 日平均换仓差 ${pp(data.swap_avg_alpha_20d_pp, true)}`} />
        <KpiCard label="ETF 轮动 / 大盘择时命中率" icon={Crosshair}
          value={`${pct(data.etf_top1_hit_rate_pct)} / ${pct(data.m200_timing_hit_rate_pct)}`}
          note={data.live_slippage_avg_bp == null ? "暂无可匹配的实盘成交成本" : `实盘滑点偏差 ${decimal(data.live_slippage_avg_bp)} bp`} />
      </div>
      {data.macro_accuracy && <Panel title="全球压舱柱月度胜率" ariaLabel="全球压舱柱月度胜率"
        description={`11年 ${pct(data.macro_accuracy.w1_hit_rate_pct)} / OOS ${pct(data.macro_accuracy.oos_hit_rate_pct)} · 前瞻 ${pct(data.macro_accuracy.live_hit_rate_pct)}（已评分 ${data.macro_accuracy.matured_count} 月）`}>
        <DataTable label="全球压舱柱前瞻月度评分" rows={data.macro_accuracy.records} rowKey={(r) => r.day}
          empty="尚无已登记的前瞻月末信号" columns={[
            {title: "信号月末", render: (r) => r.day},
            {title: "到期月末", render: (r) => text(r.due_day)},
            {title: "目标篮子", render: (r) => Object.entries(r.target_weights_pct).map(([code, weight]) =>
              <div key={code}><SecurityCode code={code} /> {pct(weight)}</div>)},
            {title: "月度收益", numeric: true, render: (r) => pct(r.month_return_pct, true)},
            {title: "相对宽基等权", numeric: true, render: (r) => pp(r.month_excess_pp, true)},
            {title: "评分", render: (r) => r.status === "pending_maturity" ? "待月末到期" :
              r.status === "data_unavailable" ? "待可核验报价" : r.won ? "跑赢" : "未跑赢"},
          ]} />
      </Panel>}
      <Panel title="12 周滚动排序准度" description={<GlossaryTerm term="rankIc" />}>
        {points.length ? <EChartBox className="accuracy-chart" label="12 周滚动排序准度折线图" option={chart} />
          : <Empty label="尚无已到期的周信号" />}
      </Panel>
      <Panel title="信号与换仓明细" description="每类最多显示最近 30 条。股票对比同期等权基准，换仓对比新旧股，ETF 对比月末同池等权。">
        <DataTable label="预测准确度明细" rows={[...data.recent_signals, ...data.recent_swaps]
          .sort((a, b) => b.day.localeCompare(a.day))} columns={columns}
          rowKey={(row) => `${row.day}/${row.kind}/${row.code}/${row.old_code}`}
          empty="尚无该时段的信号或换仓记录" />
      </Panel>
      {scope === "live" && <Panel title="实盘执行滑点" description="相邻实盘快照的增量成本与当日同数量影子买单配对。">
        <DataTable label="实盘滑点明细" rows={data.recent_slippage} rowKey={(row) => `${row.day}/${row.code}`}
          empty="暂无可匹配的实盘成交成本" columns={[
            {title: "交易日", render: (row) => row.day},
            {title: "证券", render: (row) => <SecurityCode code={row.code} />},
            {title: "偏差（bp）", numeric: true, render: (row) => decimal(row.slippage_bp)},
            {title: "一档价格内", render: (row) => row.within_one_tick ? "是" : "否"},
          ]} />
      </Panel>}
    </>}
  </div>;
}
