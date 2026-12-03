import { useMutation, useQuery } from "@tanstack/react-query";
import { Activity, ArrowDown, Layers3, ShieldCheck, Wallet } from "lucide-react";
import { useState, type FormEvent } from "react";
import { Link, useSearchParams } from "react-router-dom";
import { api, errorMessage, type Schema } from "../api/client";
import { useRefreshWallet, workbenchPositionsQuery, type PositionSort } from "../api/queries";
import KpiCard from "../components/KpiCard";
import PositionAnalysisDrawer from "../components/PositionAnalysisDrawer";
import { DataTable, PageHeading, Panel, QueryNotice, type Column } from "../components/ui";
import { assetLabels, useAssetScope, useKline, useWritable } from "../state";
import { changeClass, decimal, integer, pct, rmb, text } from "../utils/format";

type Holding = Schema["WorkbenchPosition"];

function CostCell({row}: {row: Holding}) {
  const [editing, setEditing] = useState(false);
  const [cost, setCost] = useState("");
  const writable = useWritable();
  const refresh = useRefreshWallet();
  const mutation = useMutation({
    mutationFn: (avg_cost: number) => api.updatePositionCost(row.symbol, {avg_cost, direction: row.direction}),
    onSuccess: async () => {await refresh(); setEditing(false);},
  });
  function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (writable && cost !== "") mutation.mutate(Number(cost));
  }
  if (!editing) return <button type="button" className="link-button mono" disabled={!writable}
    aria-label={row.cost_recorded ? "修改成本 " + row.symbol : undefined}
    onClick={() => {mutation.reset(); setCost(row.cost_recorded ? String(row.avg_cost) : ""); setEditing(true);}}>
    {row.cost_recorded ? decimal(row.avg_cost, row.asset_class === "cn_etf" ? 3 : 2) : "未录成本"}</button>;
  return <form className="cost-edit" onSubmit={save}>
    <input autoFocus aria-label={"平均成本 " + row.symbol} type="number" min="0" max="10000000" required step="any"
      value={cost} onChange={(event) => setCost(event.currentTarget.value)} onKeyDown={(event) => {
        if (event.key === "Escape") setEditing(false);
      }} />
    <button type="submit" className="button compact" disabled={!writable || mutation.isPending}>保存成本</button>
    <button type="button" className="link-button" disabled={mutation.isPending} onClick={() => setEditing(false)}>取消</button>
    {mutation.error && <small className="workbench-error" role="alert">{errorMessage(mutation.error)}</small>}
  </form>;
}

export default function PositionsPage({onUpdate}: {onUpdate?: () => void} = {}) {
  const {scope} = useAssetScope();
  const writable = useWritable();
  const openKline = useKline();
  const [params, setParams] = useSearchParams();
  const [sort, setSort] = useState<PositionSort>("market_value_rmb");
  const symbol = params.get("symbol")?.trim().toUpperCase();
  const requestedDirection = params.get("direction");
  const direction = requestedDirection === "SHORT" || requestedDirection === "LONG" ? requestedDirection : undefined;
  const query = useQuery(workbenchPositionsQuery(scope, sort));
  const allPositions = useQuery({...workbenchPositionsQuery("all"), enabled: Boolean(symbol) && scope !== "all"});
  const lookup = scope === "all" ? query : allPositions;
  const selected = symbol ? lookup.data?.items.find((item) => item.symbol.toUpperCase() === symbol &&
    (!direction || (item.direction ?? "LONG") === direction)) : undefined;
  const canShowKline = symbol && /^[0-9]{6}\.(SH|SZ)$/.test(symbol);
  const k = query.data?.kpi;
  const selectPosition = (row?: Holding) => setParams((previous) => {
    const next = new URLSearchParams(previous);
    if (row) {
      next.set("symbol", row.symbol);
      next.set("direction", row.direction ?? "LONG");
    } else {
      next.delete("symbol");
      next.delete("direction");
    }
    return next;
  }, {replace: true});
  const sortHeading = (label: string, key: PositionSort) => <button className="sort-head" type="button"
    onClick={() => setSort(key)} aria-pressed={sort === key}>{label}{sort === key && key !== "symbol" && <ArrowDown size={13} />}</button>;
  const columns: Column<Holding>[] = [
    {title: "标的", heading: sortHeading("标的", "symbol"), render: (r) => <button type="button"
      className="security-title" onClick={() => selectPosition(r)} aria-label={"查看持仓透视 " + r.symbol + " " + (r.direction ?? "LONG")}>
      <strong>{r.name}</strong><span className="mono muted">{r.symbol}</span></button>},
    {title: "资产 / 行业", render: (r) => <div className="cell-stack"><span>{assetLabels[r.asset_class]} · {r.industry_or_sector}</span>
      {r.asset_class === "cn_future" && <span className="muted">{r.direction === "SHORT" ? "空头" : "多头"}</span>}</div>},
    {title: "数量", numeric: true, render: (r) => integer(r.quantity) + (r.asset_class === "cn_future" ? " 手" : " 股")},
    {title: "成本", numeric: true, render: (r) => <CostCell row={r} />},
    {title: "最近价", numeric: true, render: (r) => <div className="cell-stack"><span>{decimal(r.last_price, r.asset_class === "cn_etf" ? 3 : 2)}</span>
      <small className="muted">{r.quote_source === "manual_reference" ? "手工参考 " : ""}{text(r.price_as_of)}</small></div>},
    {title: "市值 / 名义价值", heading: sortHeading("市值 / 名义价值", "market_value_rmb"), numeric: true, render: (r) => <div className="cell-stack">
      <span>{rmb(r.market_value_rmb)}</span>{r.asset_class === "cn_future" && <small className="muted">保证金 {rmb(r.margin_used_rmb)}
        {r.leverage != null && " · " + decimal(r.leverage, 1) + " 倍"}</small>}</div>},
    {title: "权益占比", heading: sortHeading("权益占比", "weight_of_total_pct"), numeric: true, render: (r) => pct(r.weight_of_total_pct)},
    {title: "浮盈亏", heading: sortHeading("浮盈亏", "unrealized_pnl_rmb"), numeric: true, render: (r) =>
      <div className={"cell-stack " + changeClass(r.unrealized_pnl_rmb)}><span>{rmb(r.unrealized_pnl_rmb)}</span><small>{pct(r.unrealized_pnl_pct, true)}</small></div>},
    {title: "综合分", heading: sortHeading("综合分", "quant_score"), numeric: true, render: (r) => decimal(r.quant_score, 1)},
    {title: "建议", render: (r) => <div className="cell-stack"><strong>{r.action_label}</strong>
      <span className="muted">{(r.factor_tags ?? []).join(" · ")}</span></div>},
  ];
  return <div className="page personal-page">
    <PageHeading title="我的持仓" description="核对估值和风险，点击标的打开五维透视。" />
    <QueryNotice query={query} />
    {symbol && scope !== "all" && <QueryNotice query={lookup} />}
    {symbol && lookup.isSuccess && !selected && <div className="notice position-jump">
      <span>当前未持有 <strong className="mono">{symbol}</strong></span>
      {canShowKline && <button type="button" className="button compact" onClick={() => openKline(symbol)}>查看 {symbol} K 线</button>}
    </div>}
    <div className="kpi-grid">
      <KpiCard label="最大单票占比" value={pct(k?.max_single_weight_pct)} note={text(k?.max_single_name)} icon={Wallet} />
      <KpiCard label="最大行业占比" value={pct(k?.max_industry_weight_pct)} note={text(k?.max_industry_name)} icon={Layers3} />
      <KpiCard label={scope === "cn_future" ? "保证金 / 期货权益" : "组合 IVOL"} value={pct(scope === "cn_future"
        ? k?.futures_risk_ratio_pct : k?.avg_ivol_60d_pct)} note={scope === "cn_future" ? "手工参考价口径" : "已覆盖持仓的市值加权均值"} icon={Activity} />
      <KpiCard label="净风险敞口" value={pct(k?.net_exposure_pct, true)} note={k?.risk_headline ?? "等待读取"} icon={ShieldCheck} />
    </div>
    <Panel title="个人资产明细" description={query.data?.snapshot_day ? "最近快照 " + query.data.snapshot_day : undefined}>
      {query.data && (query.data.items.length ? <DataTable label="个人持仓" rows={query.data.items} columns={columns}
        rowKey={(r) => r.symbol + r.direction} /> : <div className="position-empty">
        <strong>当前资产域暂无实盘持仓</strong>
        <p className="muted">录入真实持仓后即可查看集中度与个股诊断。也可以先查看模型候选或同步行情。</p>
        <div className="filter-strip">
          <button type="button" className="button workbench-primary" disabled={!writable || !onUpdate}
            onClick={onUpdate}>录入真实持仓</button>
          <Link to="/recommendations" className="button">查看模型推荐</Link>
          <Link to="/data-center" className="button">打开数据中心</Link>
        </div>
      </div>)}
    </Panel>
    {selected && <PositionAnalysisDrawer key={selected.symbol + selected.direction} holding={selected} close={() => selectPosition()} />}
  </div>;
}
