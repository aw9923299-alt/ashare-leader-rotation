import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import GlossaryTerm from "../components/GlossaryTerm";
import { Link, useSearchParams } from "react-router-dom";
import { api } from "../api/client";
import { walletQuery } from "../api/queries";
import CorrelationHeatmap from "../components/CorrelationHeatmap";
import { Csi800ObserverPanel, HardDataPanel, PoolExtremesPanel, RecommendationExtremes } from "../components/RadarDataPanels";
import SecurityCode from "../components/SecurityCode";
import { DataTable, Empty, PageHeading, Panel, QueryNotice, Segmented } from "../components/ui";
import { useCapital } from "../state";
import { decimal, pct, pp, text } from "../utils/format";

const tabs = [["extremes", "双侧极值与硬数据"], ["etf", "ETF 动量与相关性"], ["csi800", "中证 800 观察器"]] as const;

export default function RadarPage() {
  const [params, setParams] = useSearchParams();
  const [showRecommendations, setShowRecommendations] = useState(false);
  const requested = params.get("tab");
  const tab = requested === "etf" || requested === "csi800" ? requested : "extremes";
  return <>
    <PageHeading title="ETF 雷达与相关性" description="查看全池双侧极值、跨资产动量与影子组合观察。" />
    <div className="filter-strip"><Segmented label="雷达视图" options={tabs} value={tab} onChange={(value) => {
      setParams((previous) => {
        const next = new URLSearchParams(previous);
        if (value === "extremes") next.delete("tab");
        else next.set("tab", value);
        return next;
      });
    }} /></div>
    {tab === "extremes" && <>
      <PoolExtremesPanel />
      <HardDataPanel />
      <details className="inline-details" open={showRecommendations}
        onToggle={(event) => setShowRecommendations(event.currentTarget.open)}>
        <summary>模型持仓/推荐前 12 极值速览</summary>
        {showRecommendations && <RecommendationExtremes />}
      </details>
    </>}
    {tab === "etf" && <EtfRadar />}
    {tab === "csi800" && <Csi800ObserverPanel initiallyOpen />}
  </>;
}

function EtfRadar() {
  const capital = useCapital();
  const radar = useQuery({queryKey: ["market", "radar"], queryFn: ({signal}) => api.radar(signal)});
  const corr = useQuery({queryKey: ["market", "correlation", capital],
    queryFn: ({signal}) => api.correlation({capital_rmb: capital, lookback: 120, scope: "held_and_top20"}, signal)});
  const wallet = useQuery(walletQuery("E4M", capital));
  return <>
    <Panel title={`跨大类资产 ETF 动量雷达${radar.data ? `（${radar.data.items.length} 只核销标的）` : ""}`}>
      <QueryNotice query={radar} />
      {radar.data && <>
        <div className="radar-states">
          {radar.data.timing.map((item) => <div key={item.code}>
            <span><SecurityCode code={item.code} /> · <GlossaryTerm term="m200" /></span><strong className={item.state === "strong" ? "health-ok" : "amber-text"}>
              {item.state === "strong" ? "强势" : "弱势"}</strong><small>{item.as_of}</small>
          </div>)}
          <div><span>X3 绝对动量</span><strong>{radar.data.x3_state === "BOND_HEDGE" ? "国债避险" :
            radar.data.x3_state === "RISK_ON" ? "风险资产" : "—"}</strong><small>{text(radar.data.x3_as_of)}</small></div>
        </div>
        <DataTable label="已核销 ETF 雷达" rows={radar.data.items} rowKey={(r) => r.code}
          columns={[{title: "标的", render: (r) => <SecurityCode code={r.code} name={r.name} />},
            {title: "类别", render: (r) => r.asset_class}, {title: "行情日", render: (r) => text(r.as_of)},
            {title: "收盘", numeric: true, render: (r) => decimal(r.close,3)},
            {title: "240–20 动量", numeric: true, render: (r) => pct(r.mom_240_ex20_pct,true)},
            {title: "动量排名", numeric: true, render: (r) => r.mom_rank ?? "—"},
            {title: "风险调整动量 (夏普动量)", heading: <GlossaryTerm term="sharpeMomentum" />, numeric: true,
              render: (r) => decimal(r.sharpe_mom)},
            {title: "60日波动率", heading: <GlossaryTerm term="vol60d" />, numeric: true, render: (r) => pct(r.vol_60d_pct)},
            {title: "20 日年化波动率", numeric: true, render: (r) => pct(r.vol_20d_ann_pct)}]} />
        {radar.data.quarantined.map((item) => <div className="notice readonly-notice" key={item.code}>
          <strong>隔离 · {item.code} {item.name}</strong><span>{item.reason}</span>
        </div>)}
      </>}
    </Panel>
    <div className="radar-detail">
      <Panel title="持仓与候选前 20 相关性" description={corr.data ? `最近 ${corr.data.lookback} 个交易日 · 截至 ${corr.data.as_of}` : undefined}>
        <QueryNotice query={corr} />
        {corr.data && (corr.data.codes.length ? <CorrelationHeatmap label="股票收益相关性热力矩阵" data={corr.data}
          className="correlation-chart" /> : <Empty />)}
      </Panel>
      <div className="radar-side">
        <Panel title="高相关冗余" description="阈值 r ≥ 0.65">
          <QueryNotice query={corr} />
          {corr.data && <DataTable label="高相关冗余" rows={corr.data.high_pairs.slice(0,20)}
            rowKey={(r) => `${r.code_a}/${r.code_b}`}
            columns={[{title: "证券对", render: (r) => <><SecurityCode code={r.code_a} name={r.name_a} />
              <SecurityCode code={r.code_b} name={r.name_b} /></>},
              {title: "r / 共同日", numeric: true, render: (r) => `${decimal(r.corr,3)} / ${r.common_days}`}]} />}
          {corr.data && corr.data.high_pairs.length > 20 && <p className="muted">显示最高的 20 对，共 {corr.data.high_pairs.length} 对。</p>}
        </Panel>
        <Panel title="实盘钱包偏离度" description={<GlossaryTerm term="tracking" />} actions={<Link to="/wallet" className="button compact">查看对账</Link>}>
          <QueryNotice query={wallet} />
          <strong className="mono">{pp(wallet.data?.tracking_error_pp)}</strong>
          <p className="muted">{wallet.data?.snapshot_day ? `相对 E4M · 快照 ${wallet.data.snapshot_day}` : "暂无实盘快照"}</p>
        </Panel>
      </div>
    </div>
  </>;
}
