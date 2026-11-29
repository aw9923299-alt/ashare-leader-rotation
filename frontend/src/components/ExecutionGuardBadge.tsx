import type { Schema } from "../api/client";
import { decimal, pct, rmb } from "../utils/format";

const labels = {
  LIMIT_OPTIMAL: ["贴价挂单", "guard-optimal"],
  CHASE_WARN: ["防追高", "risk-observer"],
  LIMIT_LOCKED: ["涨跌停警示", "guard-locked"],
  UNAVAILABLE: ["行情待齐", "risk-benchmark"],
} as const;

export default function ExecutionGuardBadge({snapshot, symbol, side}: {
  snapshot?: Schema["ExecutionGuardResponse"]; symbol: string; side: string;
}) {
  if (!snapshot || snapshot.status === "disabled") return null;
  if (snapshot.status === "market_closed") return <span className="badge risk-benchmark execution-guard">休市</span>;
  const item = snapshot.items.find((row) => row.symbol === symbol && row.side === side);
  if (!item) return null;
  const [label, tone] = labels[item.guard_level];
  const {recommended_limit_low: low, recommended_limit_high: high} = item;
  const digits = symbol.startsWith("5") || /^1[56]/.test(symbol) ? 3 : 2;
  return <details className="execution-guard">
    <summary className={`badge ${tone}`}>{label}</summary>
    <p>{item.advice_text}</p>
    <dl className="detail-list">
      <div><dt>当日 VWAP</dt><dd className="mono">{rmb(item.intraday_vwap, 3)}</dd></div>
      <div><dt>VWAP 偏离</dt><dd className="mono">{pct(item.vwap_bias_pct, true)}</dd></div>
      <div><dt>买一 / 卖一</dt><dd className="mono">{rmb(item.bid1, digits)} / {rmb(item.ask1, digits)}</dd></div>
      <div><dt>买卖价差</dt><dd className="mono">{item.spread_bp == null ? "—" : decimal(item.spread_bp, 2) + " bp"}</dd></div>
      {low != null && high != null && <div><dt>建议限价</dt><dd className="mono">{rmb(low, digits)} – {rmb(high, digits)}</dd></div>}
    </dl>
  </details>;
}
