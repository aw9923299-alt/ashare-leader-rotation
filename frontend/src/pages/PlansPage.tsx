import { useMutation, useQuery } from "@tanstack/react-query";
import { useState, type FormEvent } from "react";
import { api, errorMessage, type Schema } from "../api/client";
import { executionGuardQuery, plansQuery, useRefreshWallet } from "../api/queries";
import { DataTable, PageHeading, Panel, QueryNotice, Select } from "../components/ui";
import { assetLabels, useAssetScope, useWritable } from "../state";
import { decimal, integer, rmb, text } from "../utils/format";
import ExecutionGuardBadge from "../components/ExecutionGuardBadge";
import TicketsPage from "./TicketsPage";

type Plan = Schema["TradePlanItem"];
type PlanBody = Schema["TradePlanCreate"];
const statusLabels = {pending: "待核对", checked: "已核对", executed: "已成交", cancelled: "已取消"};
const sideLabels = {BUY: "买入", SELL: "卖出", OPEN_LONG: "开多", CLOSE_LONG: "平多", OPEN_SHORT: "开空", CLOSE_SHORT: "平空"};

function PlanActions({plan}: {plan: Plan}) {
  const [price, setPrice] = useState("");
  const writable = useWritable();
  const refresh = useRefreshWallet();
  const update = useMutation({
    mutationFn: (status: "checked" | "cancelled") => api.updateTradePlan(plan.id, {status}), onSuccess: refresh,
  });
  const execute = useMutation({
    mutationFn: (executed_price: number) => api.executeTradePlan(plan.id, {executed_price, sync_to_wallet: true}), onSuccess: refresh,
  });
  const error = execute.error ?? update.error;
  if (plan.status === "cancelled") return null;
  if (plan.status === "executed") return <span className="mono">{decimal(plan.executed_price, 4)} × {integer(plan.executed_quantity)}</span>;
  const disabled = !writable || update.isPending || execute.isPending;
  return <div className="plan-actions">
    <div>
      <button type="button" className="button compact" disabled={disabled || plan.status === "checked"}
        onClick={() => update.mutate("checked")}>核对</button>
      <button type="button" className="link-button" disabled={disabled} onClick={() => update.mutate("cancelled")}>取消计划</button>
    </div>
    <form onSubmit={(event) => {
      event.preventDefault();
      if (!disabled && Number(price) > 0) execute.mutate(Number(price));
    }}>
      <input aria-label={"成交价 " + plan.symbol} type="number" min="0.0001" max="10000000" step="any"
        placeholder="成交价" value={price} required onChange={(event) => setPrice(event.currentTarget.value)} disabled={!writable} />
      <button type="submit" className="button compact workbench-primary" disabled={disabled || !(Number(price) > 0)}>
        标记已成交并同步持仓</button>
    </form>
    {error && <small className="workbench-error" role="alert">{errorMessage(error)}</small>}
  </div>;
}

function NewPlan({initialAsset}: {initialAsset: PlanBody["asset_class"]}) {
  const writable = useWritable();
  const refresh = useRefreshWallet();
  const [asset, setAsset] = useState(initialAsset);
  const [side, setSide] = useState<PlanBody["side"]>(initialAsset === "cn_future" ? "OPEN_LONG" : "BUY");
  const add = useMutation({mutationFn: (body: PlanBody) => api.createTradePlan(body), onSuccess: refresh});
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!writable || add.isPending) return;
    const form = event.currentTarget;
    const data = new FormData(form);
    add.mutate({asset_class: asset, side, symbol: String(data.get("symbol")).trim().toUpperCase(),
      name: String(data.get("name")).trim(), quantity: Number(data.get("quantity")),
      reference_price: Number(data.get("reference_price")), target_day: String(data.get("day") || "") || null,
      rationale: String(data.get("rationale") || ""), source: "manual"}, {onSuccess: () => form.reset()});
  }
  const future = asset === "cn_future";
  return <details className="new-plan">
    <summary>手工新增计划</summary>
    <form onSubmit={submit} className="snapshot-form">
      <fieldset disabled={!writable || add.isPending} className="snapshot-fields">
        <Select label="资产类型" value={asset} options={Object.entries(assetLabels) as [PlanBody["asset_class"], string][]}
          onChange={(next) => {setAsset(next); setSide(next === "cn_future" ? "OPEN_LONG" : "BUY");}} />
        <Select label="交易方向" value={side} options={Object.entries(sideLabels).filter(([key]) =>
          future === (key !== "BUY" && key !== "SELL")) as [PlanBody["side"], string][]} onChange={setSide} />
        <label className="field"><span>代码</span><input name="symbol" required maxLength={16} /></label>
        <label className="field"><span>名称</span><input name="name" required maxLength={64} /></label>
        <label className="field"><span>{future ? "手数" : "股数"}</span>
          <input name="quantity" type="number" min={future ? 1 : 100} step={future ? 1 : 100} required /></label>
        <label className="field"><span>参考价</span><input name="reference_price" type="number" min="0.0001" step="any" required /></label>
        <label className="field"><span>目标日期</span><input name="day" type="date" /></label>
        <label className="field"><span>计划说明</span><input name="rationale" maxLength={300} /></label>
      </fieldset>
      <button className="button workbench-primary" type="submit" disabled={!writable || add.isPending}>保存计划</button>
      {add.error && <p className="workbench-error" role="alert">{errorMessage(add.error)}</p>}
      {add.isSuccess && <p role="status">已添加计划。</p>}
    </form>
  </details>;
}

export default function PlansPage() {
  const {scope} = useAssetScope();
  const [status, setStatus] = useState<Plan["status"] | "">("");
  const query = useQuery(plansQuery(scope, status || undefined));
  const {data: guard} = useQuery({...executionGuardQuery, enabled: scope !== "cn_future"});
  return <div className="page personal-page">
    <PageHeading title="交易计划" description="核对计划，按实际成交价同步个人持仓与现金。" />
    <Panel title="个人交易计划单" actions={<Select label="状态筛选" value={status} onChange={setStatus}
      options={[["", "全部状态"], ...(Object.entries(statusLabels) as [Plan["status"], string][])]} />}>
      <NewPlan key={scope} initialAsset={scope === "cn_future" ? "cn_future" : "cn_equity"} />
      <QueryNotice query={query} />
      {query.data && <DataTable label="个人交易计划" rows={query.data} rowKey={(row) => row.id} empty="暂无交易计划"
        columns={[
          {title: "标的", render: (r) => <div className="cell-stack"><strong>{r.name}</strong><span className="mono muted">{r.symbol}</span></div>},
          {title: "方向", render: (r) => <div className="cell-stack">
            <span>{sideLabels[r.side]}</span>
            {r.asset_class !== "cn_future" && (r.status === "pending" || r.status === "checked") &&
              <ExecutionGuardBadge snapshot={guard} symbol={r.symbol} side={r.side} />}
          </div>},
          {title: "数量与参考价", numeric: true, render: (r) => integer(r.quantity) + " × " + decimal(r.reference_price, 3)},
          {title: "预计现金变动", numeric: true, render: (r) => rmb(r.estimated_cash_rmb)},
          {title: "目标日 / 状态", render: (r) => <div className="cell-stack"><span>{statusLabels[r.status]}</span>
            <span className="mono muted">{text(r.target_day)}</span></div>},
          {title: "计划说明", render: (r) => text(r.rationale)},
          {title: "操作", render: (r) => <PlanActions plan={r} />},
        ]} />}
    </Panel>
    {scope !== "cn_future" && <TicketsPage embedded guard={guard} />}
  </div>;
}
