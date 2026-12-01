import { useMutation, useQuery } from "@tanstack/react-query";
import { ChartCandlestick, Plus, X } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { api, errorMessage, type Schema } from "../api/client";
import { positionAnalysisQuery, useRefreshWallet } from "../api/queries";
import { useKline, useWritable } from "../state";
import { decimal, integer, pct, rmb } from "../utils/format";
import ExtremesRadar from "./ExtremesRadar";
import FactorBars from "./FactorBars";
import { DataTable, QueryNotice } from "./ui";

type Holding = Schema["WorkbenchPosition"];

function OverheatHint({hint}: {hint: Schema["OverheatLockHint"]}) {
  return <section className="analysis-section" aria-labelledby="overheat-lock-heading">
    <h3 id="overheat-lock-heading">短期过热锁利提醒</h3>
    <div className={`analysis-verdict ${hint.level === "overheated" || hint.level === "warming" ? "warning" : ""}`}>
      <strong>{hint.label}</strong>
      {hint.as_of && <time className="mono muted" dateTime={hint.as_of}>{hint.as_of}</time>}
    </div>
    <p>{hint.headline}</p>
    {hint.level !== "unavailable" && <dl className="account-status">
      <div><dt>20 日乖离率</dt><dd className="mono">{pct(hint.bias_20d_pct)} / {pct(hint.bias_threshold_pct)} 阈值</dd></div>
      <div><dt>RSI 14</dt><dd className="mono">{decimal(hint.rsi_14, 1)} / ≥{decimal(hint.rsi_threshold, 0)} 阈值</dd></div>
      <div><dt>10 日收益率</dt><dd className="mono">{pct(hint.ret_10d_pct, true)}</dd></div>
      <div><dt>MA10 参考价</dt><dd className="mono">{rmb(hint.ma10_trailing_price)}</dd></div>
    </dl>}
    <p className="muted">{hint.boundary_note}</p>
  </section>;
}

function WhatIf({holding}: {holding: Holding}) {
  const future = holding.asset_class === "cn_future";
  const byQuantity = future || holding.weight_of_total_pct == null;
  const initial = byQuantity ? holding.quantity : Math.min(100, Math.round(holding.weight_of_total_pct ?? 0));
  const [target, setTarget] = useState(initial);
  const [debounced, setDebounced] = useState(initial);
  const direction = holding.direction ?? "LONG";
  const writable = useWritable();
  const refresh = useRefreshWallet();
  useEffect(() => {
    const timer = window.setTimeout(() => setDebounced(target), 200);
    return () => window.clearTimeout(timer);
  }, [target]);
  const scenario = useQuery({
    queryKey: ["workbench", "what-if", holding.symbol, direction, byQuantity, debounced],
    queryFn: ({signal}) => api.whatIf({symbol: holding.symbol, direction,
      ...(byQuantity ? {target_quantity: debounced} : {target_weight_pct: debounced})}, signal),
    enabled: holding.last_price != null && (debounced !== initial && target === debounced),
    retry: false,
  });
  const result = scenario.data;
  const add = useMutation({mutationFn: (body: Schema["TradePlanCreate"]) => api.createTradePlan(body), onSuccess: refresh});
  const side = result?.suggested_plan_side;
  const price = holding.last_price;
  const isCurrent = debounced !== initial && target === debounced && !scenario.isFetching;
  return <section className="analysis-section">
    <h3>What-If 调仓试算</h3>
    {price == null ? <p className="muted">需要可用估值价格才能试算。</p> : <>
      <label className="allocation-slider">
        <span>{byQuantity ? "目标数量" : "目标仓位"} <strong className="mono">{byQuantity ? integer(target) : pct(target, false, 0)}</strong></span>
        <input aria-label={byQuantity ? "目标数量" : "目标仓位"} type="range" min={0}
          max={byQuantity ? Math.min(future ? 100_000 : 100_000_000, holding.quantity * 2 + (future ? 5 : 100)) : 100}
          step={byQuantity && !future ? 100 : 1} value={target} onChange={(e) => {add.reset(); setTarget(e.currentTarget.valueAsNumber);}} />
      </label>
      {target !== debounced ? <small className="muted" role="status">等待试算…</small> : <QueryNotice query={scenario} />}
      {isCurrent && result && <div className="scenario-result">
        <dl className="account-status">
          <div><dt>股数 / 手数</dt><dd className="mono">{integer(result.current_quantity)} → {integer(result.suggested_quantity)}</dd></div>
          <div><dt>单票占比</dt><dd className="mono">{pct(result.before_position_weight_pct)} → {pct(result.after_position_weight_pct)}</dd></div>
          <div><dt>行业占比</dt><dd className="mono">{pct(result.before_position_industry_weight_pct)} → {pct(result.after_position_industry_weight_pct)}</dd></div>
          {!future && <div><dt>组合 IVOL</dt><dd className="mono">{pct(result.before_avg_ivol_pct)} → {pct(result.after_avg_ivol_pct)}</dd></div>}
          <div><dt>{result.estimated_cash_release_rmb < 0 ? "预计占用资金" : "预计释放资金"}</dt>
            <dd className="mono">{rmb(Math.abs(result.estimated_cash_release_rmb))}</dd></div>
        </dl>
        <button type="button" className="button workbench-primary" disabled={!writable || !side || add.isPending || add.isSuccess}
          onClick={() => side && add.mutate({symbol: holding.symbol, name: holding.name, asset_class: holding.asset_class,
            side, quantity: result.suggested_plan_quantity ?? 0, reference_price: price, source: "what_if", rationale: "持仓 What-If 试算"})}>
          <Plus size={15} />加入交易计划</button>
        {Boolean(result.delta_quantity) && !side && <p className="muted">
          数量差额超出整手或计划数量约束，请调整目标再试。</p>}
        {add.isSuccess && <p role="status">已加入 <Link to="/plans">交易计划</Link></p>}
        {add.error && <p role="alert" className="workbench-error">{errorMessage(add.error)}</p>}
      </div>}
    </>}
  </section>;
}

export default function PositionAnalysisDrawer({holding, close}: {holding: Holding; close: () => void}) {
  const openKline = useKline();
  const button = useRef<HTMLButtonElement>(null);
  const query = useQuery(positionAnalysisQuery(holding.symbol, holding.direction ?? "LONG"));
  const data = query.data;
  useEffect(() => {
    const trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    button.current?.focus();
    return () => trigger?.focus();
  }, []);
  useEffect(() => {
    function dismiss(event: KeyboardEvent) {
      if (event.key === "Escape" && !document.querySelector("dialog[open], .kline-drawer:not(.position-drawer)")) close();
    }
    window.addEventListener("keydown", dismiss);
    return () => window.removeEventListener("keydown", dismiss);
  }, [close]);
  return <aside className="kline-drawer position-drawer" role="dialog" aria-label="持仓量化透视"
    onKeyDown={(e) => {if (e.key === "Escape") {e.stopPropagation(); close();}}}>
    <header className="drawer-heading"><div><h2>{holding.name}</h2>
      <p><span className="mono">{holding.symbol}</span> · 持仓量化透视</p></div>
      <button type="button" className="icon-button" ref={button} aria-label="关闭持仓透视" onClick={close}><X size={18} /></button>
    </header>
    <div className="drawer-content">
      <QueryNotice query={query} />
      {data && <>
        <div className={"analysis-verdict " + data.verdict_level}>
          <strong>{data.verdict_headline}</strong>
          {data.position.asset_class !== "cn_future" && data.position.last_price != null && <button type="button"
            className="button compact" onClick={() => openKline(holding.symbol)}><ChartCandlestick size={15} />前复权 K 线</button>}
        </div>
        {data.extremes_radar ? <ExtremesRadar hint={data.extremes_radar} />
          : data.overheat_lock_hint && <OverheatHint hint={data.overheat_lock_hint} />}
        <section className="analysis-section"><h3>五维体检</h3><FactorBars dimensions={data.dimensions} /></section>
        <WhatIf holding={data.position} />
        <section className="analysis-section">
          <h3>失效条件</h3><ul>{data.invalidation_rules.map((rule) => <li key={rule}>{rule}</li>)}</ul>
        </section>
        {data.alternatives.length > 0 && <section className="analysis-section">
          <h3>替代标的 · 五维对比</h3>
          <DataTable label="替代标的五维对比" rows={data.dimensions} rowKey={(row) => row.key} columns={[
            {title: "维度", render: (r) => r.label}, {title: "当前", numeric: true, render: (r) => decimal(r.score, 1)},
            ...data.alternatives.map((a) => ({title: a.symbol, heading: <button type="button" title={a.key_reason}
              className="link-button" onClick={() => openKline(a.symbol)}>{a.name}</button>, numeric: true,
              render: (r: Schema["FactorDimension"]) => decimal(a.dimensions.find((d) => d.key === r.key)?.score, 1)})),
          ]} />
        </section>}
      </>}
    </div>
  </aside>;
}
