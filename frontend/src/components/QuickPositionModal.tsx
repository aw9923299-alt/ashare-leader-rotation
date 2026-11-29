import { useMutation, useQuery } from "@tanstack/react-query";
import { Plus, X } from "lucide-react";
import { useEffect, useRef, useState, type FormEvent } from "react";
import { api, errorMessage, type Schema } from "../api/client";
import { useRefreshWallet, workbenchPositionsQuery } from "../api/queries";
import { chinaToday, useAssetScope, useWritable } from "../state";
import { QueryNotice, Segmented, Select } from "./ui";

type Kind = "cn_equity" | "cn_future";
type Position = Schema["WorkbenchPosition"];
type FuturesRow = Schema["FuturesPositionInput"] & {id: number};
type StockRow = Schema["WalletPositionInput"] & {id: number};
const exchanges = ["SHFE", "DCE", "CZCE", "CFFEX", "INE", "GFEX"] as const;

function SnapshotForm({kind, initial, close}: {
  kind: Kind; initial: Schema["WorkbenchPositionsResponse"]; close: () => void;
}) {
  const future = kind === "cn_future";
  const [day, setDay] = useState(chinaToday);
  const [cash, setCash] = useState(initial.kpi.stock_cash_rmb ?? 0);
  const [equity, setEquity] = useState(initial.kpi.futures_equity_rmb);
  const [available, setAvailable] = useState(initial.kpi.futures_available_rmb);
  const [stocks, setStocks] = useState<StockRow[]>(() => future ? [] : initial.items.map((p, id) =>
    ({id, code: p.symbol, shares: p.quantity, avg_cost: p.avg_cost})));
  const [futures, setFutures] = useState<FuturesRow[]>(() => future ? initial.items.map((p: Position, id) =>
    ({id, symbol: p.symbol, name: p.name, lots: p.quantity, direction: p.direction ?? "LONG", exchange: p.exchange ?? "SHFE",
      multiplier: p.multiplier ?? 1, avg_cost: p.avg_cost, margin_rate_pct: p.margin_rate_pct ?? 1,
      reference_price: p.last_price, expiry_date: p.expiry_date})) : []);
  const next = useRef(initial.items.length);
  const refresh = useRefreshWallet();
  const writable = useWritable();
  const mutation = useMutation({
    mutationFn: () => future
      ? api.saveFuturesSnapshot({day, equity_rmb: equity, available_rmb: available,
        positions: futures.map(({id: _id, ...row}) => ({...row, symbol: row.symbol.trim().toUpperCase()}))})
      : api.saveWallet({day, cash_rmb: cash,
        positions: stocks.map(({id: _id, ...row}) => ({...row, code: row.code.trim().toUpperCase()}))}),
    onSuccess: async () => {await refresh(); close();},
  });
  const updateStock = (id: number, data: Partial<StockRow>) =>
    setStocks((rows) => rows.map((row) => row.id === id ? {...row, ...data} : row));
  const updateFuture = (id: number, data: Partial<FuturesRow>) =>
    setFutures((rows) => rows.map((row) => row.id === id ? {...row, ...data} : row));
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (writable && !mutation.isPending) mutation.mutate();
  }
  return <form className="snapshot-form" onSubmit={submit}>
    <p className="muted">保存将覆盖所选日期的完整快照。表单以最近一次快照为底稿。</p>
    <fieldset disabled={!writable || mutation.isPending}>
      <div className="snapshot-fields">
        <label className="field"><span>快照日期</span><input required type="date" max={chinaToday()} value={day}
          onChange={(e) => setDay(e.currentTarget.value)} /></label>
        {future ? <>
          <NumberField label="期货权益" value={equity} update={setEquity} />
          <NumberField label="期货可用资金" value={available} update={setAvailable} />
        </> : <NumberField label="股票可用现金" value={cash} update={setCash} />}
      </div>
      {future ? futures.map((row, index) => <fieldset key={row.id} className="snapshot-row">
        <legend>期货持仓 {index + 1}</legend>
        <div className="snapshot-fields">
          <label className="field"><span>合约代码</span><input required value={row.symbol} placeholder="IF2612.CFFEX"
            onChange={(e) => updateFuture(row.id, {symbol: e.currentTarget.value})} /></label>
          <label className="field"><span>合约名称</span><input required maxLength={64} value={row.name}
            onChange={(e) => updateFuture(row.id, {name: e.currentTarget.value})} /></label>
          <Select label="交易所" value={row.exchange} options={exchanges.map((x) => [x, x])}
            onChange={(exchange) => updateFuture(row.id, {exchange})} />
          <Select label="方向" value={row.direction} options={[["LONG", "多头"], ["SHORT", "空头"]]}
            onChange={(direction) => updateFuture(row.id, {direction})} />
          <NumberField label="手数" value={row.lots} min={1} step={1} update={(lots) => updateFuture(row.id, {lots})} />
          <NumberField label="合约乘数" value={row.multiplier} min={0.0001} update={(multiplier) => updateFuture(row.id, {multiplier})} />
          <NumberField label="保证金率 %" value={row.margin_rate_pct} min={0.0001} max={100}
            update={(margin_rate_pct) => updateFuture(row.id, {margin_rate_pct})} />
          <NumberField label="开仓均价" value={row.avg_cost} update={(avg_cost) => updateFuture(row.id, {avg_cost})} />
          <label className="field"><span>参考结算价</span><input type="number" min="0.0001" step="any" value={row.reference_price ?? ""}
            onChange={(e) => updateFuture(row.id, {reference_price: e.currentTarget.valueAsNumber || null})} /></label>
          <label className="field"><span>到期日</span><input type="date" value={row.expiry_date ?? ""}
            onChange={(e) => updateFuture(row.id, {expiry_date: e.currentTarget.value || null})} /></label>
        </div>
        <button type="button" className="button compact" onClick={() => setFutures((rows) => rows.filter(({id}) => id !== row.id))}>移除此行</button>
      </fieldset>) : stocks.map((row, index) => <fieldset key={row.id} className="snapshot-row">
        <legend>股票或 ETF 持仓 {index + 1}</legend>
        <div className="snapshot-fields">
          <label className="field"><span>证券代码</span><input required maxLength={9} value={row.code} placeholder="601398.SH"
            onChange={(e) => updateStock(row.id, {code: e.currentTarget.value})} /></label>
          <NumberField label="股数" value={row.shares} min={1} step={1} update={(shares) => updateStock(row.id, {shares})} />
          <NumberField label="平均成本（0 为未录）" value={row.avg_cost} update={(avg_cost) => updateStock(row.id, {avg_cost})} />
        </div>
        <button type="button" className="button compact" onClick={() => setStocks((rows) => rows.filter(({id}) => id !== row.id))}>移除此行</button>
      </fieldset>)}
      <div className="snapshot-actions">
        <button type="button" className="button" onClick={() => {
          const id = next.current++;
          if (future) setFutures((rows) => [...rows, {id, symbol: "", name: "", exchange: "SHFE", direction: "LONG",
            lots: 1, multiplier: 1, margin_rate_pct: 10, avg_cost: 0}]);
          else setStocks((rows) => [...rows, {id, code: "", shares: 100, avg_cost: 0}]);
        }}><Plus size={15} />新增一行</button>
        <button className="button workbench-primary" type="submit">{mutation.isPending ? "保存中…" : "保存持仓快照"}</button>
      </div>
    </fieldset>
    {mutation.error && <p className="workbench-error" role="alert">{errorMessage(mutation.error)}</p>}
  </form>;
}

function NumberField({label, value, update, min = 0, max, step = "any"}: {
  label: string; value: number; update: (value: number) => void; min?: number; max?: number; step?: number | "any";
}) {
  return <label className="field"><span>{label}</span><input required type="number" min={min} max={max} step={step}
    value={Number.isNaN(value) ? "" : value} onChange={(event) => update(event.currentTarget.valueAsNumber)} /></label>;
}

export default function QuickPositionModal({close}: {close: () => void}) {
  const {scope} = useAssetScope();
  const [kind, setKind] = useState<Kind>(scope === "cn_future" ? "cn_future" : "cn_equity");
  const modal = useRef<HTMLDialogElement>(null);
  const button = useRef<HTMLButtonElement>(null);
  const query = useQuery(workbenchPositionsQuery(kind));
  useEffect(() => {
    const element = modal.current;
    const trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (typeof element?.showModal === "function") element.showModal();
    else element?.setAttribute("open", "");
    button.current?.focus();
    return () => {element?.close?.(); trigger?.focus();};
  }, []);
  return <dialog className="panel snapshot-modal" ref={modal} aria-labelledby="snapshot-title"
    onCancel={(e) => {e.preventDefault(); close();}} onKeyDown={(e) => {if (e.key === "Escape") {e.stopPropagation(); close();}}}>
    <header className="drawer-heading"><h2 id="snapshot-title">更新持仓</h2>
      <button type="button" className="icon-button" ref={button} aria-label="关闭持仓录入" onClick={close}><X size={18} /></button>
    </header>
    <Segmented label="快照资产" options={[["cn_equity", "A 股·ETF"], ["cn_future", "国内期货"]]} value={kind} onChange={setKind} />
    <QueryNotice query={query} />
    {query.data && <SnapshotForm key={kind} kind={kind} initial={query.data} close={close} />}
  </dialog>;
}
