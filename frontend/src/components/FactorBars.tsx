import type { Schema } from "../api/client";
import { decimal } from "../utils/format";

export default function FactorBars({dimensions}: {dimensions: Schema["FactorDimension"][]}) {
  return <div className="factor-bars">
    <div className="factor-key"><span>标的得分</span><span>池中位数</span><span>持仓均值</span></div>
    {dimensions.map((d) => <div key={d.key} className="factor-bar">
      <div className="factor-heading"><strong>{d.label}</strong><span className="mono muted">{d.raw_display}</span></div>
      <div className="factor-track" title={d.note}>
        {d.score != null && <span className={"factor-fill factor-" + d.status} style={{width: d.score + "%"}} />}
        {d.universe_median_score != null && <i className="factor-marker median" style={{left: d.universe_median_score + "%"}} />}
        {d.portfolio_avg_score != null && <i className="factor-marker portfolio" style={{left: d.portfolio_avg_score + "%"}} />}
      </div>
      <div className="factor-values mono"><span>{d.score == null ? "暂无得分" : decimal(d.score, 1)}</span>
        <span>{decimal(d.universe_median_score, 1)}</span><span>{decimal(d.portfolio_avg_score, 1)}</span></div>
    </div>)}
  </div>;
}
