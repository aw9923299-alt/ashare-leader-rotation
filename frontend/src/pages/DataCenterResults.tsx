import { useState } from "react";
import { Link } from "react-router-dom";
import type { Schema } from "../api/client";
import EChartBox from "../components/EChartBox";
import type { ChartOption } from "../components/EChartBox";
import { DataTable, Empty, Panel, Segmented } from "../components/ui";
import { changeClass, decimal, integer, pct, pp, text } from "../utils/format";

type Overview = Schema["DataCenterOverview"];
const tabs = [["ashare", "A 股最新简报"], ["us", "美股回测与湖仓"], ["futures", "国内期货湖仓与景气信号"]] as const;
const models = {
  binance_dual_momentum: "Binance 双动量", zero_cost_dual_momentum: "零成本双动量",
  spy_buy_hold: "SPY 买入持有", eight_etf_equal_weight: "8 ETF 月度等权",
} as const;
const colors = ["#63e1bd", "#7db4ef", "#efbe7b", "#d58cef"];
const radar = [
  ["b4_double_click_count", "B4 黄金双击"], ["b2_b3_resonance_count", "B2/B3 共振观察"],
  ["t1_t2_trim_count", "T1/T2 锁利顶"], ["t3_trend_lock_count", "T3 缩量主升保护"],
] as const;

export function sidecarLabel(state: string) {
  return ({synced: "已同步", pending: "待核验", not_run: "尚未运行", failed: "失败"} as Record<string, string>)[state] ?? state;
}

function signedPct(value: number | null | undefined) {
  return <span className={changeClass(value)}>{pct(value, true)}</span>;
}

function Watermarks({rows}: {rows: Overview["lake_watermarks"]}) {
  return <DataTable label="湖仓水位" rows={rows} rowKey={(row) => row.dataset} empty="尚无数据集水位"
    columns={[
      {title: "数据集", render: (row) => <span className="mono">{row.dataset}</span>},
      {title: "最新日期", render: (row) => text(row.last_date)},
      {title: "行数", numeric: true, render: (row) => integer(row.rows)},
      {title: "状态", render: (row) => ({ok: "正常", empty: "无数据", failed: "失败", audit_findings: "待核查"}
        [row.status as "ok" | "empty" | "failed" | "audit_findings"] ?? "—")},
    ]} />;
}

function AshareBrief({status}: {status: Overview["ashare_status"]}) {
  const brief = status.brief_summary;
  return <section className="data-center-result" aria-label="A 股最新简报">
    <div className="data-center-result-meta">
      <span>交易日 <strong className="mono">{text(status.latest_session)}</strong></span>
      <span>三柱侧车 <strong>{sidecarLabel(status.sidecar_state)}</strong> <span className="mono">{text(status.sidecar_as_of)}</span></span>
    </div>
    <h3>E4M 次日参考指令 <span className="mono muted">{integer(brief.e4m_ticket_count)}</span></h3>
    <DataTable label="E4M 次日参考指令" rows={brief.e4m_orders_preview ?? []} empty="暂无次日参考指令"
      rowKey={(row, i) => (row.code ?? "") + i} columns={[
        {title: "日期", render: (row) => text(row.opening_day)},
        {title: "代码", render: (row) => <span className="mono">{text(row.code)}</span>},
        {title: "方向", render: (row) => row.side === "BUY" ? "买入" : row.side === "SELL" ? "卖出" : text(row.side ?? row.state)},
        {title: "股数", numeric: true, render: (row) => integer(row.shares)},
      ]} />
    <h3>三柱 60/40 目标权重</h3>
    {brief.macro_allocations?.length ? <ul className="data-center-values">
      {brief.macro_allocations.map((row) => <li key={row.name}><span>{row.name}</span>
        <strong className="mono">{pct(row.weight_pct)}</strong></li>)}
    </ul> : <p className="muted">暂无侧车配置</p>}
    <div className="data-center-result-heading"><h3>沪深 300 全池极值</h3><Link to="/radar">查看雷达</Link></div>
    <ul className="data-center-values">
      {radar.map(([key, label]) => <li key={key}><span>{label}</span>
        <strong className="mono">{integer(brief.extremes_summary?.[key])}</strong></li>)}
    </ul>
    <h3>产业链与跨境硬数据</h3>
    <ul className="data-center-values">
      {brief.hard_data_items?.map((item) => <li key={item.feed_key}>
        <span>{item.label} <small className="mono muted">{text(item.latest_date)}</small></span>
        <strong className="mono">{decimal(item.latest_value)} {item.unit}</strong>
        <span className="muted">{text(item.trend_tag)} · 5 日 {signedPct(item.chg_5d_pct)} · 20 日 {signedPct(item.chg_20d_pct)}</span>
      </li>)}
    </ul>
  </section>;
}

function modelLabel(key: string) {
  return models[key as keyof typeof models] ?? key;
}

function difference(value?: number | null, baseline?: number | null) {
  return value == null || baseline == null ? null : value - baseline;
}

function UsAttribution({study}: {study: Overview["us_etf_study"]}) {
  const oos = new Map(study.metrics?.filter((row) => row.window === "OOS").map((row) => [row.model, row]));
  const binance = oos.get("binance_dual_momentum");
  const tests = new Map(study.comparisons?.map((row) => [row.baseline, row.p_upper]));
  const rows = ["zero_cost_dual_momentum", "spy_buy_hold", "eight_etf_equal_weight"].map((key) => {
    const baseline = oos.get(key);
    const depth = difference(binance?.max_drawdown == null ? null : Math.abs(binance.max_drawdown),
      baseline?.max_drawdown == null ? null : Math.abs(baseline.max_drawdown));
    return {key, cagr: difference(binance?.cagr, baseline?.cagr), depth,
      calmar: difference(binance?.calmar, baseline?.calmar), p: tests.get(key)};
  });
  return <section className="data-center-attribution" aria-label="样本外归因诊断">
    <h3>样本外归因诊断</h3>
    <p className="muted">差值按币安策略减对照计算。通道摩擦合计平台费、滑点与本次回测的股息预扣税。回撤深度差为正表示币安回撤更深。</p>
    <DataTable label="样本外归因对照" rows={rows} rowKey={(row) => row.key} columns={[
      {title: "对照", render: (row) => row.key === "zero_cost_dual_momentum" ? "币安通道摩擦 · 零成本双动量" : modelLabel(row.key)},
      {title: "年化差", numeric: true, render: (row) => pp(row.cagr == null ? null : 100 * row.cagr, true)},
      {title: "最大回撤深度差", numeric: true, render: (row) => pp(row.depth == null ? null : 100 * row.depth, true)},
      {title: "Calmar 差", numeric: true, render: (row) => decimal(row.calmar)},
      {title: "置换 p 值", numeric: true, render: (row) => decimal(row.p, 3)},
    ]} />
    {study.verdict === "OOS_INCONCLUSIVE" && <div className="notice readonly-notice" role="note">
      样本外未显著战胜基准，当前仅作观察归因，暂不建议实盘投入 1 万 USDT。
    </div>}
  </section>;
}

function EquityCurves({rows}: {rows: NonNullable<Schema["DataCenterStudy"]["equity"]>}) {
  const keys = Object.keys(models) as (keyof typeof models)[];
  const option: ChartOption = {
    animation: false, color: colors,
    grid: {left: 68, right: 20, top: 56, bottom: 40},
    legend: {textStyle: {color: "#a5b3c5"}},
    tooltip: {trigger: "axis", valueFormatter: (value) => typeof value === "number" ? decimal(value) : "—"},
    xAxis: {type: "category", data: rows.map((point) => point.date), axisLabel: {color: "#a5b3c5"}},
    yAxis: {type: "value", scale: true, axisLabel: {color: "#a5b3c5"}, splitLine: {lineStyle: {color: "#273545"}}},
    series: keys.map((key) => ({type: "line", name: models[key], showSymbol: false, data: rows.map((point) => point[key])})),
  };
  return <EChartBox label="四组 ETF 策略的 USDT 净值曲线" option={option} className="data-center-equity" />;
}

function UsResult({study, watermarks}: {study: Overview["us_etf_study"]; watermarks: Overview["lake_watermarks"]}) {
  const verdict = ({
    OOS_OUTPERFORMED_SPY: "样本外优于 SPY", OOS_BELOW_SPY: "样本外未优于 SPY", OOS_INCONCLUSIVE: "样本外证据不足",
  } as Record<string, string>)[study.verdict ?? ""];
  const pByModel = new Map(study.comparisons?.map((row) => [row.baseline, row.p_upper]));
  return <section className="data-center-result" aria-label="美股 1 万 USDT 回测结果">
    {study.status === "ready" ? <>
      <div className="data-center-result-meta">
        <span className="badge risk-volcap" title={study.verdict ?? undefined}>{verdict ?? study.verdict}</span>
        <span>执行粒度 <strong className="mono">{text(study.execution_granularity)}</strong></span>
        <span>观察会话 <strong className="mono">{integer(study.observations)}</strong></span>
      </div>
      {study.report_summary && <p className="muted">{study.report_summary}</p>}
      <UsAttribution study={study} />
      <h3>IS / OOS 绩效与置换检验</h3>
      <DataTable label="美股回测绩效" rows={study.metrics ?? []} rowKey={(row) => row.model + row.window} columns={[
        {title: "模型", render: (row) => modelLabel(row.model)},
        {title: "窗口", render: (row) => row.window},
        {title: "会话", numeric: true, render: (row) => integer(row.sessions)},
        {title: "CAGR", numeric: true, render: (row) => signedPct(row.cagr == null ? null : 100 * row.cagr)},
        {title: "最大回撤", numeric: true, render: (row) => pct(row.max_drawdown == null ? null : 100 * row.max_drawdown)},
        {title: "Sharpe", numeric: true, render: (row) => decimal(row.sharpe)},
        {title: "Calmar", numeric: true, render: (row) => decimal(row.calmar)},
        {title: "OOS 置换 p 值", numeric: true, render: (row) => row.window === "OOS" ? decimal(pByModel.get(row.model), 3) : "—"},
      ]} />
      {!!study.equity?.length && <EquityCurves rows={study.equity} />}
    </> : <Empty label="暂无 ETF 回测结果。可先同步美股数据，或用已有湖仓离线重跑。" />}
    <h3>美股湖仓水位</h3>
    <Watermarks rows={watermarks.filter((row) => row.dataset.startsWith("us_equity/"))} />
  </section>;
}

function FuturesResult({overview}: {overview: Overview}) {
  return <section className="data-center-result" aria-label="国内期货景气信号">
    <h3>主力合约与仓单去库</h3>
    <DataTable label="国内期货景气信号" rows={overview.cn_futures_snapshot} rowKey={(row) => row.underlying}
      empty="暂无期货快照，可在上方发起断点续采。" columns={[
        {title: "品种", render: (row) => <strong>{row.underlying}</strong>},
        {title: "交易日", render: (row) => row.trade_date},
        {title: "主力合约", render: (row) => <span className="mono">{row.dominant_contract}</span>},
        {title: "连续收盘价", numeric: true, render: (row) => decimal(row.cont_close)},
        {title: "20 日动量", numeric: true, render: (row) => signedPct(row.momentum_20d_pct)},
        {title: "60 日动量", numeric: true, render: (row) => signedPct(row.momentum_60d_pct)},
        {title: "仓单总量", numeric: true, render: (row) => <>{integer(row.total_vol)} {row.unit}</>},
        {title: "5 日去库", numeric: true, render: (row) => signedPct(row.destock_5d_pct)},
        {title: "20 日去库", numeric: true, render: (row) => signedPct(row.destock_20d_pct)},
      ]} />
    <h3>期货湖仓水位</h3>
    <Watermarks rows={overview.lake_watermarks.filter((row) => row.dataset.startsWith("cn_futures/"))} />
  </section>;
}

export default function DataCenterResults({overview}: {overview: Overview}) {
  const [tab, setTab] = useState<(typeof tabs)[number][0]>("ashare");
  return <Panel title="最新运行结果">
    <Segmented label="结果市场" options={tabs} value={tab} onChange={setTab} />
    {tab === "ashare" && <>
      <AshareBrief status={overview.ashare_status} />
      <section className="data-center-result" aria-label="A 股本土因子湖仓">
        <h3>本土因子湖仓水位</h3>
        <Watermarks rows={overview.lake_watermarks.filter((row) => row.dataset.startsWith("cn_equity/"))} />
      </section>
    </>}
    {tab === "us" && <UsResult study={overview.us_etf_study} watermarks={overview.lake_watermarks} />}
    {tab === "futures" && <FuturesResult overview={overview} />}
  </Panel>;
}
