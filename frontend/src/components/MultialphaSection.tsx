import { useQuery } from "@tanstack/react-query";
import { useState, type ReactNode } from "react";
import { api, type Schema } from "../api/client";
import { useCapital } from "../state";
import { decimal, integer, pct, pp, rmb } from "../utils/format";
import EChartBox, { type ChartOption } from "./EChartBox";
import { DataTable, Empty, Panel, QueryNotice, Segmented, Select, type Column } from "./ui";
import GlossaryTerm from "./GlossaryTerm";

const windows = [["W1", "全期"], ["IS", "样本内"], ["OOS", "样本外"], ["W_Bear", "熊市"]] as const;
const styles = [["R1_BlueChip_2016_2018", "蓝筹期"], ["R2_GrowthBull_2019_2021", "成长牛市"],
  ["R3_Bear_2021_2023", "熊市风格"], ["R4_DivBull_2023_2026", "红利期"]] as const;
const capLabels = {UNCAP: "无限制", INDCAP2: "单行业≤2", INDCAP1: "单行业≤1"};
const labels: Record<string,string> = {
  BLEND_E4M_XASSET_60_40: "E4M / XAsset 60/40",
  BLEND_E4M_CH4_70_30: "E4M / CH-4 70/30",
  BLEND_TRI_50_25_25: "E4M / CH-4 / XAsset 50/25/25",
  BLEND_WITH_VPB_10PCT: "三引擎 + VPB 10%",
  E4M_L3_REAL_FRICTION_NO_MMF_ANN: "E4M L3 ANN",
};
const columns: Column<Schema["ResearchResult"]>[] = [
  {title: "模型", render: (r) => labels[r.key] ?? r.key},
  {title: "层级", render: (r) => `L${r.level}`},
  {title: "年化收益", numeric: true, render: (r) => pct(r.cagr_pct,true)},
  {title: "最大回撤", numeric: true, render: (r) => pct(r.max_dd_pct)},
  {title: "Sharpe", heading: <GlossaryTerm term="sharpe" />, numeric: true, render: (r) => decimal(r.sharpe)},
  {title: "Calmar", heading: <GlossaryTerm term="calmar" />, numeric: true, render: (r) => decimal(r.calmar)},
];
const indcapColumns: Column<Schema["IndcapAblation"]>[] = [
  {title: "策略", render: (r) => ({DEF50: "稳健保底", E4M_ANN: "主力 · 年度再平衡", E4M_CONT: "主力 · 信号日再平衡"}[r.key] ?? r.key)},
  {title: "限仓", render: (r) => capLabels[r.cap_mode]},
  {title: "年化收益", numeric: true, render: (r) => pct(r.cagr_pct, true)},
  {title: "最大回撤", numeric: true, render: (r) => pct(r.max_dd_pct)},
  {title: "Sharpe", heading: <GlossaryTerm term="sharpe" />, numeric: true, render: (r) => decimal(r.sharpe)},
  {title: "Calmar", heading: <GlossaryTerm term="calmar" />, numeric: true, render: (r) => decimal(r.calmar)},
  {title: "单边年换手率", heading: <GlossaryTerm term="turnover" />, numeric: true, render: (r) => pct(r.ann_oneway_turnover_pct_true)},
  {title: "单行业最高净值占比", numeric: true, render: (r) => pct(r.top_industry_max_pct)},
];

type PlaceboMetric = {label: string; base: number; capped: number};
const placeboColumns: Column<PlaceboMetric>[] = [
  {title: "指标", render: (row) => row.label},
  {title: "原组合", numeric: true, render: (row) => decimal(row.base, 3)},
  {title: "INDCAP2", numeric: true, render: (row) => decimal(row.capped, 3)},
];

function BlendPlaceboSection({archive}: {archive?: Schema["BlendPlaceboArchive"] | null}) {
  return <Panel title="Phase 12 · 完整 60/40 组合安慰剂"
    description={archive && `${rmb(archive.capital_rmb, 0)} · L${archive.level} · 每窗 ${integer(archive.paired_paths_per_window)} 条配对置换 · INDCAP2 为单行业最多 2 只`}>
    {archive?.windows.length ? <>
      <div className="blend-placebo-grid">
        {archive.windows.map((result) => {
          const label = result.window === "IS" ? "样本内（IS）" : "样本外（OOS）";
          const rows = [
            {label: "实际 Calmar", base: result.base.actual_calmar, capped: result.indcap2.actual_calmar},
            {label: "置换中位数", base: result.base.permutation_median, capped: result.indcap2.permutation_median},
          ];
          return <section className="blend-placebo-window" key={result.window} aria-label={label}>
            <header><h3>{label}</h3><span>{result.first} 至 {result.last}</span></header>
            <DataTable label={`${label} Calmar 对照`} columns={placeboColumns} rows={rows} rowKey={(row) => row.label} />
            <dl className="blend-placebo-paired">
              <dt>配对单尾 p 值</dt><dd>{decimal(result.paired_p_upper, 3)}</dd>
            </dl>
          </section>;
        })}
      </div>
      <p className="panel-caption">配对 p 值衡量「INDCAP2 减原组合」的实际 Calmar 差在同批置换结果中的位置。</p>
    </> : <Empty label="当前环境尚未挂载完整 60/40 组合的置换归档" />}
  </Panel>;
}

function Phase13Section({archive}: {archive?: Schema["Phase13Archive"] | null}) {
  return <Panel title="Phase 13 胜率优化与 ABR 排雷验真"
    description={archive && `样本外 · ¥450,000 · L3 · 每个锁定项配对置换 ${archive.paired_draws} 次`}>
    {archive ? <>
      {archive.stage2_status === "blocked" &&
        <p className="panel-caption">ABR 回放未执行。{archive.stage1_reason}</p>}
      <DataTable label="Phase 13 样本外对照" rows={archive.rows}
        rowKey={(r) => `${r.track}-${r.key}`} columns={[
          {title: "方案 / 基线", render: (r) => <>{r.key}<br /><small>{r.baseline}</small></>},
          {title: "选股 20 日胜率", numeric: true, render: (r) => pct(r.stock_hit_rate_20d_pct)},
          {title: "ETF 月胜率", numeric: true, render: (r) => pct(r.etf_hit_rate_pct)},
          {title: "Calmar", numeric: true, render: (r) => decimal(r.calmar, 3)},
          {title: "单边年换手", numeric: true, render: (r) => pct(r.ann_oneway_turnover_pct_true)},
          {title: "配对 p 值（Calmar / 选股 / ETF）", numeric: true, render: (r) =>
            [r.p_upper_calmar, r.p_upper_stock_20d, r.p_upper_etf].map((p) => decimal(p, 3)).join(" / ")},
          {title: "裁决", render: (r) => r.status === "PASS_NEXT_GEN_CANDIDATE" ? "晋级观察盘" : "归档"},
        ]} />
    </> : <Empty label="当前环境尚未挂载 Phase 13 研究档案" />}
  </Panel>;
}

function Phase14Section({archive}: {archive?: Schema["Phase14Archive"] | null}) {
  const phase14Windows = [["STRESS_2018", "2018 股灾"], ["STRESS_2026", "2026 回调"], ["W1", "全期"], ["OOS", "样本外"]] as const;
  const [selected, setSelected] = useState<typeof phase14Windows[number][0]>("STRESS_2018");
  const strategy = (key: string) => key === "E4M" ? "E4M" : key === "BLEND_E4M_XASSET_60_40" ? "Phase 10 原 60/40" : key.split("__").at(-1)?.replace("_", "/") ?? key;
  return <Panel title="Phase 14 纯跨资产三柱、软分散与 6 折滚动验证"
    description={archive && (archive.nasdaq_status === "verified"
      ? `纳指 513100 已核销 · 1:5 拆分 · 因子差 ${decimal(archive.factor_difference_bp, 2)} bp · L3 ¥450,000`
      : "纳指 513100 仍处于隔离状态 · L3 ¥450,000")}>
    {archive ? <>
      <div className="filter-strip"><Segmented label="Phase 14 回放窗口" options={phase14Windows} value={selected} onChange={setSelected} /></div>
      <DataTable label="Phase 14 压舱组合" rows={archive.comparisons.filter((r) => r.window === selected)} rowKey={(r) => r.key} columns={[
        {title: "方案", render: (r) => strategy(r.key)},
        {title: "年化收益", numeric: true, render: (r) => pct(r.cagr_pct)},
        {title: "最大回撤", numeric: true, render: (r) => pct(r.max_dd_pct)},
        {title: "Calmar", numeric: true, render: (r) => decimal(r.calmar, 3)},
      ]} />
      <DataTable label="Phase 14 防御软分散" rows={archive.soft} rowKey={(r) => r.key} columns={[
        {title: "防御方案", render: (r) => r.key},
        {title: "单边年换手", numeric: true, render: (r) => pct(r.ann_oneway_turnover_pct_true)},
        {title: "换手增幅", numeric: true, render: (r) => pct(r.turnover_delta_vs_e4m_pct, true)},
        {title: "单行业峰值", numeric: true, render: (r) => pct(r.top_industry_max_pct)},
        {title: "裁决", render: (r) => r.status === "PASS_DEFENSE_UPGRADE" ? "晋级" : r.status ? "归档" : "基线"},
      ]} />
      <DataTable label="Phase 14 六折滚动样本外" rows={archive.folds.filter((r) => r.key === "WF_FULL_THREE_PILLAR")} rowKey={(r) => String(r.fold)} columns={[
        {title: "测试窗口", render: (r) => `${r.first} 至 ${r.last}`},
        {title: "锁定防御 / 压舱", render: (r) => <>{r.defense}<br /><small>{r.macro}</small></>},
        {title: "最大回撤", numeric: true, render: (r) => pct(r.max_dd_pct)},
        {title: "Calmar", numeric: true, render: (r) => decimal(r.calmar, 3)},
        {title: "优于 E4M", render: (r) => r.won_e4m ? "是" : "否"},
        {title: "优于原 60/40", render: (r) => r.won_phase10 ? "是" : "否"},
      ]} />
    </> : <Empty label="当前环境尚未挂载 Phase 14 研究档案" />}
  </Panel>;
}

function ResearchHistory({title, children}: {title: string; children: ReactNode}) {
  const [open, setOpen] = useState(false);
  return <details className="research-history" onToggle={(event) => setOpen(event.currentTarget.open)}>
    <summary>{title}</summary>
    {open && children}
  </details>;
}

export default function MultialphaSection() {
  const capital = useCapital();
  const [window, setWindow] = useState<typeof windows[number][0]>("OOS");
  const [style, setStyle] = useState<"" | typeof styles[number][0]>("");
  const [level, setLevel] = useState<"3" | "4">("3");
  const query = useQuery({queryKey: ["research","multialpha"], queryFn: ({signal}) => api.multialpha(signal)});
  const d = query.data;
  const sameWindow = (r: Schema["ResearchResult"]) => r.window === window && String(r.capital) === capital;
  const waterfall = d?.phase9a.filter((r) => sameWindow(r) && r.model === "E4M" && (r.level === 0 || r.clock === "ANN")) ?? [];
  const options: ChartOption = {
    animation: false, grid: {left: 52, right: 16, top: 10, bottom: 38}, tooltip: {trigger: "axis", renderMode: "richText"},
    xAxis: {type: "category", data: waterfall.map((r) => `L${r.level}`), axisLabel: {color: "#a7b7c5"}},
    yAxis: {axisLabel: {color: "#a7b7c5", formatter: "{value}%"}, splitLine: {lineStyle: {color: "#263644"}}},
    series: [
      {name: "基底", type: "bar", stack: "cagr", itemStyle: {color: "transparent"}, tooltip: {show: false},
        data: waterfall.map((r) => r.waterfall_base_pct ?? null)},
      {name: "年化提升", type: "bar", stack: "cagr", itemStyle: {color: "#5cc9aa"},
        data: waterfall.map((r) => r.waterfall_gain_pp ?? null)},
      {name: "年化下降", type: "bar", stack: "cagr", itemStyle: {color: "#e48786"},
        data: waterfall.map((r) => r.waterfall_loss_pp ?? null)},
      {name: "年化收益", type: "line", itemStyle: {color: "#86b6f6"}, data: waterfall.map((r) => r.cagr_pct ?? null)},
    ],
  };
  return <>
    <div className="filter-strip"><Segmented label="多引擎研究窗口" options={windows} value={window} onChange={setWindow} /></div>
    <QueryNotice query={query} />
    {d && <>
      <Phase14Section archive={d.phase14_three_pillar} />
      <ResearchHistory title="Phase 12 · 行业限仓与置换检验">
      <BlendPlaceboSection archive={d.phase12_blend_placebo} />
      <Panel title="Phase 12 · 防御股单行业限仓" description="11 年真实交易摩擦回放。行业分类使用签发目录的静态标签。"
        actions={<div className="filter-strip">
          <Select label="风格窗口" value={style} options={[["", "跟随研究窗口"], ...styles]} onChange={setStyle} />
          <Segmented label="现金计息口径" options={[["3", "现金不计息"], ["4", "现金计息 1.5%"]]} value={level} onChange={setLevel} />
        </div>}>
        <DataTable label="单行业限仓消融" rows={(d.phase12_indcap_ablation ?? []).filter((r) =>
          r.window === (style || window) && String(r.capital) === capital && String(r.level) === level)}
          columns={indcapColumns} rowKey={(r) => `${r.key}-${r.cap_mode}`} />
      </Panel>
      </ResearchHistory>
      <ResearchHistory title="Phase 9A / 9B · 摩擦消融与跨资产">
      <Panel title="Phase 9A · E4M 真实交易摩擦" description="年度再平衡，按 L0 到 L4 展示年化收益变化">
        {waterfall.length > 0 && <EChartBox label="E4M L0 到 L4 摩擦消融瀑布" option={options} />}
        <DataTable rows={waterfall} rowKey={(r) => r.key} columns={columns} label="真实交易摩擦消融" />
      </Panel>
      <Panel title="Phase 9B · 全收益择时与跨资产" description="L3 年度再平衡">
        <DataTable rows={d.phase9b.filter((r) => sameWindow(r) && r.level === 3 && r.clock === "ANN")}
          rowKey={(r) => r.key} columns={columns} label="跨资产组合比较" />
      </Panel>
      </ResearchHistory>
      <ResearchHistory title="Phase 10 · 组合、CH-4 与 VPB">
      <Panel title="Phase 10 · 组合与引擎相关性">
        <DataTable rows={d.blends.filter((r) => sameWindow(r) && r.level === 3 && r.key in labels)}
          rowKey={(r) => r.key} columns={columns} label="多引擎组合比较" />
        {capital === "450000" && <DataTable rows={d.correlations.filter((r) => r.window === window && r.level === 3 && r.engine < r.other_engine)}
          rowKey={(r) => `${r.engine}-${r.other_engine}-${r.period}`} label="四引擎收益相关性" columns={[
            {title: "组合", render: (r) => `${r.engine} / ${r.other_engine}`},
            {title: "样本", render: (r) => r.period === "all" ? "全窗" : "E4M 回撤期"},
            {title: "r", render: (r) => decimal(r.correlation,3), numeric: true},
          ]} />}
      </Panel>
      <Panel title="CH-4 主板市值加权因子法庭" description="月频、20 日持有期。W1 和熊市视图展示 OOS 法庭。">
        <DataTable label="Mainboard-VW 因子比较" rows={d.factor_court.filter(
          (r) => r.window === (window === "IS" ? "IS" : "OOS") && r.freq === "monthly" && r.horizon === 20)}
          rowKey={(r) => r.factor} columns={[
            {title: "因子", render: (r) => r.factor}, {title: "Rank IC", numeric: true, render: (r) => decimal(r.rank_ic,3)},
            {title: "Q5−Q1", numeric: true, render: (r) => pp(r.q5_q1_pp)},
            {title: "HAC t", numeric: true, render: (r) => decimal(r.spread_t_hac)},
          ]} />
      </Panel>
      <Panel title="VPB 量价形态证伪" actions={<span className="badge risk-observer">{d.vpb_verdict.status}</span>}>
        <DataTable rows={d.vpb_results.filter((r) => sameWindow(r) && r.level === 3)}
          rowKey={(r) => r.key} columns={columns} label="量价形态比较" />
        <p className="panel-caption">签发裁决权重 {pct(d.vpb_verdict.live_weight)}。</p>
      </Panel>
      </ResearchHistory>
      <ResearchHistory title="Phase 13 · 样本外对照与 ABR 排雷">
        <Phase13Section archive={d.phase13_winrate_and_abr} />
      </ResearchHistory>
    </>}
  </>;
}
