import { useMutation } from "@tanstack/react-query";
import { ArrowRight, Plus } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api, errorMessage, type Schema } from "../api/client";
import { useRefreshWallet } from "../api/queries";
import { useKline, useWritable } from "../state";
import { changeClass, decimal, integer, pct, rmb } from "../utils/format";
import FactorBars from "./FactorBars";
import { extremesBadge, ExtremesFilter } from "./ExtremesRadar";
import { Empty, Panel } from "./ui";

const groups = [
  ["BUY_CORE", "核心买入推荐"], ["HOLD_STRONG", "已持有·继续看好"],
  ["WATCHLIST", "观察池"], ["EXIT_ALERT", "持仓调出预警"],
] as const;

function RecommendationDetail({item}: {item: Schema["ModelRecommendation"]}) {
  const openKline = useKline();
  const writable = useWritable();
  const refresh = useRefreshWallet();
  const sizing = item.sizing;
  const sell = item.group === "EXIT_ALERT";
  const lots = item.asset_class === "cn_future" ? sizing.suggested_quantity : sizing.suggested_quantity / 100;
  const add = useMutation({mutationFn: () => {
    if (!item.last_price) throw new Error("missing price");
    return api.createTradePlan({asset_class: item.asset_class, symbol: item.symbol, name: item.name,
      source: "model_signal", side: sell ? "SELL" : "BUY", quantity: sizing.suggested_quantity,
      reference_price: item.last_price, rationale: item.reasons[0]});
  }, onSuccess: refresh});
  return <Panel title={item.name} className="recommendation-detail"
    description={<span className="mono">{item.symbol} · {item.industry_or_sector}</span>}
    actions={<button type="button" className="button compact" onClick={() => openKline(item.symbol)}>前复权 K 线</button>}>
    <div className="recommendation-quote mono"><strong>{rmb(item.last_price, item.asset_class === "cn_etf" ? 3 : 2)}</strong>
      <span className={changeClass(item.change_pct)}>{pct(item.change_pct, true)}</span>
      <span className="quant-pill">{decimal(item.quant_score, 1)} 分</span></div>
    <section className="analysis-section"><h3>推荐理由</h3><ol>{item.reasons.map((reason, index) => <li key={index}>{reason}</li>)}</ol></section>
    <section className="analysis-section"><h3>五维因子对照</h3><FactorBars dimensions={item.dimensions} /></section>
    <section className="analysis-section sizing-card">
      <h3>{sizing.using_real_wallet ? "按个人账户权益测算" : "按参考资金测算"}</h3>
      <dl className="account-status">
        <div><dt>资金基数</dt><dd className="mono">{rmb(sizing.based_on_equity_rmb)}</dd></div>
        <div><dt>目标权重</dt><dd className="mono">{pct(sizing.target_weight_pct)}</dd></div>
        <div><dt>建议{sell ? "卖出" : "买入"}</dt><dd className="mono">{integer(lots)} 手 · {integer(sizing.suggested_quantity)} 股</dd></div>
        <div><dt>预计成交金额</dt><dd className="mono">{rmb(sizing.estimated_amount_rmb)}</dd></div>
        <div><dt>交易后行业占比</dt><dd className="mono">{pct(sizing.post_trade_industry_weight_pct)}</dd></div>
      </dl>
      {!sizing.cash_sufficient && <p className="workbench-error">股票可用现金低于预计买入金额。</p>}
      {sizing.concentration_warning && <p className="workbench-error">{sizing.concentration_warning}</p>}
      <button type="button" className="button workbench-primary" disabled={!writable || !sizing.suggested_quantity
        || !item.last_price || add.isPending || add.isSuccess} onClick={() => add.mutate()}><Plus size={15} />加入交易计划</button>
      {add.isSuccess && <p role="status">已加入 <Link to="/plans">交易计划 <ArrowRight size={13} /></Link></p>}
      {add.error && <p role="alert" className="workbench-error">{errorMessage(add.error)}</p>}
    </section>
    <section className="analysis-section"><h3>失效条件</h3>
      <ul>{item.invalidation_rules.map((rule) => <li key={rule}>{rule}</li>)}</ul></section>
  </Panel>;
}

export default function RecommendationWorkbench({data}: {data: Schema["RecommendationsResponse"]}) {
  const [symbol, select] = useState<string>();
  const [onlyExtremes, setOnlyExtremes] = useState(false);
  const all = groups.flatMap(([key]) => data.items.filter((r) => r.group === key));
  const triggered = all.filter((row) => extremesBadge(row.extremes_radar));
  const ordered = onlyExtremes ? triggered : all;
  const picked = ordered.find((item) => item.symbol === symbol) ?? ordered[0];
  if (!all.length) return <Panel title="精选推荐"><Empty label={data.scope === "cn_future"
    ? "期货行情因子尚未接入，暂无期货模型推荐。" : "当前截面暂无可用推荐。"} /></Panel>;
  return <div className="recommendation-grid">
    <nav className="panel recommendation-queue" aria-label="推荐队列">
      <ExtremesFilter checked={onlyExtremes} onChange={setOnlyExtremes} triggered={triggered.length} total={all.length} />
      {!picked && <Empty label="当前截面暂无顶底极值触发。" />}
      {picked && groups.map(([key, label]) => {
        const group = ordered.filter((r) => r.group === key);
        return <section key={key}><h2>{label}<span className="mono">{group.length}</span></h2>
          {key === "BUY_CORE" && <small className="muted">按 E4M 低估高息模型入选 · 右侧为五维综合分</small>}
          {group.length === 0 && <small className="muted">暂无标的</small>}
          {group.map((item) => {
            const badge = extremesBadge(item.extremes_radar);
            return <button type="button" aria-pressed={item === picked} key={item.symbol} onClick={() => select(item.symbol)}>
              <span><strong>{item.name}</strong><small className="mono">{item.symbol}</small></span>
              {badge && <span className="extremes-tag" data-zone={item.extremes_radar?.zone}
                data-regime={item.extremes_radar?.top_regime ?? undefined}>{badge}</span>}
              <span className="mono">{decimal(item.quant_score, 1)}</span>
            </button>;
          })}
        </section>;
      })}
    </nav>
    {picked && <RecommendationDetail key={picked.symbol} item={picked} />}
  </div>;
}
