import {useMutation, useQuery} from "@tanstack/react-query";
import {Download} from "lucide-react";
import {useState, type FormEvent} from "react";
import {api, errorMessage, type PaperSchema} from "../api/client";
import {paperAnalyticsQuery, paperFillsQuery, useRefreshPaper} from "../api/queries";
import EChartBox, {type ChartOption} from "../components/EChartBox";
import SecurityCode from "../components/SecurityCode";
import {DataTable, Empty, Panel, QueryNotice} from "../components/ui";
import {useWritable} from "../state";

type Portfolio = PaperSchema["PaperPortfolio"];
type Model = PaperSchema["PaperModel"];
type Analytics = PaperSchema["PaperAnalytics"];
type Leg = PaperSchema["PaperLeg"];
type Fill = PaperSchema["PaperFill"];
type Rebalance = PaperSchema["PaperRebalanceRequest"];
const tabs = [["signal", "信号与调仓"], ["positions", "当前持仓与暴露"], ["analytics", "量化能力复盘"], ["fills", "成交流水"]] as const;
const reasons = {initial_build: "初始建仓", model_signal: "模型信号", auto_sync: "自动跟随",
  manual_override: "人工覆写", delist_settlement: "退市清算"};
const decimalFormat = new Intl.NumberFormat("zh-CN", {maximumFractionDigits: 2, minimumFractionDigits: 2});
export const decimal = (v?: number | null) => v == null || !Number.isFinite(v) ? "—" : decimalFormat.format(v);
export const pct = (v?: number | null) => v == null || !Number.isFinite(v) ? "—" : decimal(v) + "%";
export const money = (cents?: number | null) => cents == null || !Number.isFinite(cents) ? "—" : "¥" + decimal(cents / 100);
const side = (v: Leg["side"]) => v === "SELL" ? "卖出" : "买入";
const price = (leg: Leg, ticks: number) => (ticks / (leg.asset_class === "etf" ? 1000 : 100)).toFixed(leg.asset_class === "etf" ? 3 : 2);
const fees = [
  {title: "佣金", numeric: true, render: (leg: Leg) => money(leg.commission_cents)},
  {title: "印花税", numeric: true, render: (leg: Leg) => money(leg.stamp_cents)},
  {title: "过户费", numeric: true, render: (leg: Leg) => money(leg.transfer_fee_cents)},
  {title: "滑点", numeric: true, render: (leg: Leg) => money(leg.slippage_cents)},
];

function SignalTab({portfolio, model, positions, syncing}: {
  portfolio: Portfolio; model?: Model; positions: Analytics["positions"]; syncing: boolean;
}) {
  const writable = useWritable();
  const mayRebalance = writable && !syncing && portfolio.status === "active" && model?.available;
  const refresh = useRefreshPaper();
  const [overrides, setOverrides] = useState<Record<string, string>>({});
  const [tradeDay, setTradeDay] = useState("");
  const [plan, setPlan] = useState<PaperSchema["PaperPreview"]>();
  const [previewStale, setPreviewStale] = useState(false);
  const preview = useMutation({
    mutationFn: (body: Rebalance) => api.previewPaperRebalance(portfolio.id, body),
    onSuccess: next => {setPlan(next); setPreviewStale(false);},
  });
  const execution = useMutation({
    mutationFn: (body: Rebalance) => api.executePaperRebalance(portfolio.id, body),
    onSuccess: async () => {setPlan(undefined); setOverrides({}); await refresh();},
  });
  const waiting = preview.isPending || execution.isPending;
  const noChange = plan && !plan.diff_legs.length && !plan.blockers.length && !plan.waiting_reason;
  const canConfirm = mayRebalance && !waiting && !previewStale && plan?.preview_token
    && (noChange || plan.diff_legs.length > 0 && !plan.blockers.some(b => b.reason === "missing_quote"));
  const pByCode = new Map(positions.map(p => [p.code, p]));
  const tByCode = new Map(model?.target_positions.map(t => [t.code, t]) ?? []);
  const view = [...new Set([...tByCode.keys(), ...pByCode.keys()])].sort().map(code => {
    const target = tByCode.get(code);
    const current = pByCode.get(code);
    return {code, name: target?.name ?? current?.name, target: target?.target_weight_pct ?? 0,
      current: current ? current.weight_pct : 0, shares: current?.shares ?? 0};
  });
  const options = (): Rebalance => ({
    trade_day: tradeDay || undefined,
    price_overrides: Object.fromEntries(Object.entries(overrides).filter(([, amount]) => amount !== "")
      .map(([code, amount]) => [code, Number(amount)])),
  });
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (canConfirm && plan?.preview_token) {
      execution.mutate({...options(), preview_token: plan.preview_token});
    }
  }
  return <>
    <div className="paper-control-row">
      <span>最新模型信号 <strong className="mono">{model?.latest_signal_day ?? "—"}</strong></span>
      {model?.next_open_day && <span className="muted">信号后首个开盘 {model.next_open_day}</span>}
      {model?.weak_bond_active && <span className="badge paper-bond">弱市切债</span>}
    </div>
    {model?.unavailable_reason && <p className="notice">{model.unavailable_reason}</p>}
    {portfolio.qdii_premium_notice && <p className="notice paper-pending">{portfolio.qdii_premium_notice}</p>}
    <DataTable label="目标组合与模拟持仓" rows={view} rowKey={r => r.code} empty="暂无目标或当前持仓"
      columns={[
        {title: "证券", render: r => <SecurityCode code={r.code} name={r.name} />},
        {title: "目标权重", numeric: true, render: r => pct(r.target)},
        {title: "当前权重", numeric: true, render: r => pct(r.current)},
        {title: "权重差", numeric: true, render: r => pct(r.current == null ? null : r.target - r.current)},
        {title: "当前股数", numeric: true, render: r => r.shares.toLocaleString("zh-CN")},
      ]} />
    <div className="paper-control-row paper-rebalance-actions">
      <label className="field">指定成交日（可选）<input type="date" value={tradeDay} min={portfolio.start_day}
        disabled={!mayRebalance || waiting} onChange={e => {
          setTradeDay(e.currentTarget.value); setPlan(undefined); setOverrides({}); setPreviewStale(false);
        }} /></label>
      <button className="button workbench-primary" type="button" disabled={!mayRebalance || waiting}
        onClick={() => {execution.reset(); setPlan(undefined); setOverrides({}); preview.mutate({trade_day: tradeDay || undefined});}}>
        生成调仓预览
      </button>
    </div>
    {execution.data && <p className="notice" role="status">{execution.data.diff_legs.length
      ? `已落账 ${execution.data.diff_legs.length} 笔。成交后现金 ${money(execution.data.estimated_cash_after_cents)}。`
      : "已确认无需调仓。"}</p>}
    {(preview.error || execution.error) && <p className="notice error-notice" role="alert">{errorMessage((execution.error ?? preview.error)!)}</p>}
    {plan && <form onSubmit={submit} className="paper-preview">
      <h3>调仓预览</h3>
      <p className="muted">信号日 {plan.signal_day} · 成交日 {plan.trade_day ?? "待确认"} · 先卖后买</p>
      {plan.waiting_reason && <p className="notice" role="status">{plan.waiting_reason}</p>}
      {plan.qdii_premium_notice && <p className="notice paper-pending">{plan.qdii_premium_notice}</p>}
      {plan.blockers.length > 0 && <ul className="notice paper-blockers" aria-label="不可成交明细">
        {plan.blockers.map(b => <li key={[b.code, b.side, b.reason].join()}>{b.code} · {side(b.side)} · {b.detail}</li>)}</ul>}
      <DataTable label="差额调仓单" rows={plan.diff_legs} rowKey={l => l.code} empty="本次无可执行订单"
        columns={[
          {title: "证券", render: l => <SecurityCode code={l.code} name={l.name} />},
          {title: "方向", render: l => side(l.side)},
          {title: "股数", numeric: true, render: l => l.shares.toLocaleString("zh-CN")},
          {title: "开盘价", numeric: true, render: l => price(l, l.reference_price_ticks)},
          {title: "预估成交价", numeric: true, render: l => price(l, l.price_ticks)},
          {title: "成交金额", numeric: true, render: l => money(l.gross_cents)},
          ...fees,
          {title: "人工成交价", render: l => <input type="number" min={l.asset_class === "etf" ? .001 : .01}
            step={l.asset_class === "etf" ? .001 : .01} value={overrides[l.code] ?? ""} placeholder={price(l, l.price_ticks)}
            aria-label={l.code + " 成交价"} className="paper-price" disabled={!mayRebalance || waiting}
            onChange={e => {setOverrides({...overrides, [l.code]: e.currentTarget.value}); setPreviewStale(true);}} />},
        ]} />
      <dl className="paper-card-kpis paper-preview-kpis">
        <div><dt>余量现金</dt><dd>{money(plan.estimated_cash_after_cents)}</dd></div>
        <div><dt>现金占比</dt><dd>{pct(plan.estimated_idle_cash_pct)}</dd></div>
        <div><dt>总费用</dt><dd>{money(plan.total_fee_cents)}</dd></div>
        <div><dt>总滑点</dt><dd>{money(plan.total_slippage_cents)}</dd></div>
      </dl>
      <div className="paper-control-row">
        <button type="button" className="button" disabled={!mayRebalance || waiting || !previewStale}
          onClick={() => preview.mutate(options())}>按覆写价重算预览</button>
        <button type="submit" className="button workbench-primary" disabled={!canConfirm}>
          {noChange ? "确认无需调仓" : "确认执行调仓"}
        </button>
        {previewStale && <span role="status">成交价已修改，请先按覆写价重算预览。</span>}
      </div>
    </form>}
  </>;
}

function exposure(title: string, values: Record<string, number | null>): ChartOption {
  const items = Object.entries(values).filter((entry): entry is [string, number] => entry[1] !== null)
    .sort((a, b) => a[1] - b[1]);
  return {grid: {left: 6, right: 30, top: 8, bottom: 12, containLabel: true}, tooltip: {trigger: "axis", valueFormatter: value => pct(typeof value === "number" ? value : null)},
    yAxis: {type: "category", data: items.map(([name]) => name), axisLabel: {color: "#b4c2d3"}},
    xAxis: {type: "value", axisLabel: {formatter: "{value}%"}}, series: [{name: title, type: "bar",
      data: items.map(([, value]) => value), itemStyle: {color: "#67cbb5"}, barMaxWidth: 16}]};
}

function PositionsTab({data}: {data: Analytics}) {
  return <>
    <DataTable label="当前模拟持仓" rows={data.positions} rowKey={p => p.code} empty="当前仓位为全现金"
      columns={[
        {title: "证券", render: p => <SecurityCode code={p.code} name={p.name} />},
        {title: "持有股数", numeric: true, render: p => p.shares.toLocaleString("zh-CN")},
        {title: "FIFO 成本价", numeric: true, render: p => p.avg_cost_rmb.toFixed(p.asset_class === "etf" ? 3 : 2)},
        {title: "最新价", numeric: true, render: p => p.last_price_rmb?.toFixed(p.asset_class === "etf" ? 3 : 2) ?? "—"},
        {title: "估值日期", render: p => p.mark_day ?? "—"},
        {title: "浮动盈亏", numeric: true, render: p => money(p.unrealized_pnl_cents)},
        {title: "仓位占比", numeric: true, render: p => pct(p.weight_pct)},
        {title: "模型目标", render: p => p.in_model_target ? "在目标内" : "已移出"},
      ]} />
    {data.portfolio.valuation_status === "unpriceable" ? <Empty label="持仓缺价，暂无法计算暴露占比" /> : <div className="paper-charts">
      <div><h3>资产类别占比</h3><EChartBox option={exposure("资产", data.assets)} label="资产类别占比" /></div>
      <div><h3>行业占比</h3>{Object.keys(data.industries).length
        ? <EChartBox option={exposure("行业", data.industries)} label="行业占比" /> : <Empty label="暂无股票行业暴露" />}</div>
    </div>}
  </>;
}

function AnalyticsTab({data}: {data: Analytics}) {
  const {metrics: m, fifo: f, tracking: t} = data;
  const basis = (v?: number | null) => v == null ? "—" : decimal(v) + " bp";
  const contribution = (label: string, items: Analytics["top"]) => <div><h3>{label}</h3>
    <DataTable label={label} rows={items} rowKey={p => p.code} empty="暂无持仓盈亏"
      columns={[{title: "证券", render: p => <SecurityCode code={p.code} name={p.name} />},
        {title: "已实现", numeric: true, render: p => money(p.realized_pnl_cents)},
        {title: "浮动盈亏", numeric: true, render: p => money(p.unrealized_pnl_cents)},
        {title: "累计盈亏", numeric: true, render: p => money(p.total_pnl_cents)}]} /></div>;
  const summary = [
    ["累计净收益", pct(m.total_return_pct)], ["CAGR", pct(m.cagr_pct)], ["最大回撤", pct(m.max_drawdown_pct)],
    ["Calmar", decimal(m.calmar)], ["Sharpe", decimal(m.sharpe)], ["Sortino", decimal(m.sortino)],
    ["年化波动率", pct(m.annual_volatility_pct)], ["年化单边换手", pct(m.annual_oneway_turnover_pct)],
    ["累计超额", pct(m.cumulative_excess_pct)], ["年化超额", pct(m.annual_excess_pct)],
    ["信息比率 IR", decimal(m.information_ratio)], ["日胜率", pct(m.daily_win_rate_pct)], ["月胜率", pct(m.monthly_win_rate_pct)],
    ["费用 / 初始净值", pct(m.fee_initial_pct)], ["费用 / 日均净值", pct(m.fee_average_nav_pct)],
    ["滑点 / 初始净值", pct(m.slippage_initial_pct)], ["滑点 / 日均净值", pct(m.slippage_average_nav_pct)],
  ];
  const monthKeys = Array.from({length: 12}, (_, i) => String(i + 1).padStart(2, "0"));
  const years = [...new Set(data.monthly.map(m => m.month.slice(0, 4)))].reverse();
  const months = new Map(data.monthly.map(m => [m.month, m.return_pct]));
  return <>
    {m.sample_note && <p className="notice">{m.sessions} 日 · {m.sample_note}</p>}
    {m.valuation_reason && <p className="notice">{m.valuation_reason}</p>}
    {m.max_drawdown_start_day && <p className="muted">最大回撤区间 {m.max_drawdown_start_day} 至 {m.max_drawdown_end_day}</p>}
    <dl className="paper-metric-grid">{summary.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>
    <h3>实盘执行偏差拆解</h3>
    {data.portfolio.official_reference_note && <p className="muted">{data.portfolio.official_reference_note}</p>}
    <p className="muted">{t.sessions ? `官方净值重叠 ${t.sessions} 日 · ${t.first_day} 至 ${t.last_day}` : "暂无与官方模型重叠的净值"}</p>
    <dl className="paper-metric-grid">
      {[["跟踪误差", pct(t.tracking_error_pct)], ["累计收益差", basis(t.cumulative_gap_bp)],
        ["整手闲置现金差", basis(t.round_lot_idle_cash_bp)], ["额外滑点 / 覆写价差", basis(t.extra_slippage_override_bp)],
        ["延迟 / 漏执行差", basis(t.delay_missed_bp)], ["模型口径残差", basis(t.model_basis_residual_bp)]].map(([label, value]) =>
        <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}
    </dl>
    <h3>FIFO 闭环交易</h3>
    <dl className="paper-metric-grid">
      <div><dt>闭环交易数</dt><dd>{f.closed_trades ?? "—"}</dd></div>
      <div><dt>交易胜率</dt><dd>{pct(f.trade_win_rate_pct)}</dd></div>
      <div><dt>盈亏比</dt><dd>{decimal(f.profit_loss_ratio)}</dd></div>
      <div><dt>平均持有交易日</dt><dd>{decimal(f.avg_holding_days)}</dd></div>
    </dl>
    <div className="paper-charts">{contribution("单票盈亏前五", data.top)}{contribution("单票盈亏后五", data.bottom)}</div>
    <h3>月度收益</h3>
    {years.length > 0 ? <div className="table-scroll" tabIndex={0}>
      <table className="data-table" aria-label="月度收益矩阵"><thead><tr><th scope="col">年份</th>
        {monthKeys.map(m => <th scope="col" key={m}>{m} 月</th>)}</tr></thead>
        <tbody>{years.map(year => <tr key={year}><th scope="row">{year}</th>
          {monthKeys.map(m => <td className="numeric" key={m}>{pct(months.get(year + "-" + m))}</td>)}</tr>)}</tbody></table>
    </div> : <Empty label="暂无月度收益" />}
  </>;
}

function FillsTab({id}: {id: string}) {
  const limit = 30;
  const [offset, setOffset] = useState(0);
  const query = useQuery(paperFillsQuery(id, offset, limit));
  const data = query.data;
  return <>
    <div className="paper-control-row"><a className="button" href={api.paperFillsExport(id)}><Download size={16} aria-hidden="true" />导出 CSV</a>
      <span className="muted">{data?.total ?? 0} 笔成交</span></div>
    <QueryNotice query={query} />
    {data && <DataTable label="全部成交流水" rows={data.items} rowKey={f => f.id} empty="暂无成交记录"
      columns={[
        {title: "成交日", render: (f: Fill) => f.trade_day},
        {title: "信号日", render: f => f.signal_day},
        {title: "证券", render: f => <SecurityCode code={f.code} name={f.name} />},
        {title: "方向", render: f => side(f.side)},
        {title: "股数", numeric: true, render: f => f.shares.toLocaleString("zh-CN")},
        {title: "成交价", numeric: true, render: f => price(f, f.price_ticks)},
        {title: "成交金额", numeric: true, render: f => money(f.gross_cents)},
        ...fees,
        {title: "成交原因", render: f => reasons[f.reason]},
      ]} />}
    <div className="paper-control-row">
      <button type="button" className="button compact" disabled={!offset} onClick={() => setOffset(offset - limit)}>上一页</button>
      <button type="button" className="button compact" disabled={!data?.has_more} onClick={() => setOffset(offset + limit)}>下一页</button>
    </div>
  </>;
}

export default function PaperPortfolioDetails({portfolio, model, previewEpoch, syncing}: {
  portfolio: Portfolio; model?: Model; previewEpoch: number; syncing: boolean;
}) {
  const [tab, setTab] = useState<(typeof tabs)[number][0]>("signal");
  const query = useQuery(paperAnalyticsQuery(portfolio.id));
  const data = query.data;
  return <Panel title={portfolio.name} description={portfolio.last_synced_day ? "盯市至 " + portfolio.last_synced_day : "等待本地盯市"}>
    <nav className="paper-tabs" aria-label="仓位详情">
      {tabs.map(([key, label]) => <button key={key} type="button" className="button" aria-pressed={key === tab}
        onClick={() => setTab(key)}>{label}</button>)}
    </nav>
    {tab !== "fills" && <QueryNotice query={query} />}
    {data && tab === "signal" && <SignalTab key={previewEpoch} portfolio={portfolio} model={model}
      positions={data.positions} syncing={syncing} />}
    {data && tab === "positions" && <PositionsTab data={data} />}
    {data && tab === "analytics" && <AnalyticsTab data={data} />}
    {tab === "fills" && <FillsTab id={portfolio.id} />}
  </Panel>;
}
