import type { Schema } from "../api/client";
import { decimal, pct, rmb } from "../utils/format";

type Hint = Schema["ExtremesRadarHint"];

export const extremesBadge = (hint: Hint | null | undefined) => {
  if (hint?.zone === "overheated") return "短线过热";
  if (hint?.zone === "warming") return "动能升温";
  if (hint?.zone === "cooling") return "短线偏冷";
  if (hint?.zone === "oversold_strict") return "深度超跌";
  if (hint?.zone === "oversold") return "超跌底部区";
  return null;
};

export function ExtremesFilter({checked, onChange, triggered, total}: {
  checked: boolean; onChange: (checked: boolean) => void; triggered: number; total: number;
}) {
  return <label className="extremes-filter">
    <input type="checkbox" aria-label="只看顶底极值触发" checked={checked}
      onChange={(event) => onChange(event.currentTarget.checked)} />
    <span>只看顶底极值触发</span>
    <span className="mono muted" aria-live="polite">{triggered}/{total}</span>
  </label>;
}

export default function ExtremesRadar({hint}: {hint: Hint}) {
  return <section className="analysis-section" aria-labelledby="extremes-radar-heading">
    <h3 id="extremes-radar-heading">顶底极值双侧雷达</h3>
    <div className="analysis-verdict">
      <strong className="extremes-tag" data-zone={hint.zone}>{hint.label}</strong>
      {hint.as_of && <time className="mono muted" dateTime={hint.as_of}>{hint.as_of}</time>}
    </div>
    <p>{hint.headline}</p>
    {hint.zone !== "unavailable" && <dl className="account-status">
      <div><dt>20 日乖离</dt><dd className="mono">{pct(hint.bias_20d_pct, true)} · ≥{pct(hint.top_bias_threshold_pct, true, 0)} / ≤{pct(hint.bottom_bias_threshold_pct, true, 0)}</dd></div>
      <div><dt>Wilder RSI14</dt><dd className="mono">{decimal(hint.rsi_14, 1)} · ≥{decimal(hint.top_rsi_threshold, 0)} / ≤{decimal(hint.bottom_rsi_threshold, 0)}</dd></div>
      <div><dt>10 日涨幅</dt><dd className="mono">{pct(hint.ret_10d_pct, true)}</dd></div>
      <div><dt>右侧保护 MA10</dt><dd className="mono">{rmb(hint.ma10_trailing_price)}</dd></div>
    </dl>}
    <p className="muted">{hint.boundary_note}</p>
  </section>;
}
