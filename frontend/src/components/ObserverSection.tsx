import { useQuery } from "@tanstack/react-query";
import { api, type Schema } from "../api/client";
import { useCapital } from "../state";
import { cents, pct, text } from "../utils/format";
import EChartBox from "./EChartBox";
import SecurityCode from "./SecurityCode";
import { Panel, QueryNotice } from "./ui";

const status = {
  pending_sidecar_sync: "待同步",
  awaiting_local_replay: "待入账",
  observing: "前瞻观察中",
};
const archivedNames = {E4M_INDCAP1: "单行业限仓", X3_XASSET: "旧跨资产轮动", BLEND_60_40: "旧 60/40 组合"};

function MacroAllocation({target}: {target: Schema["MacroAllocation"]}) {
  return <li className="pillar-allocation">
    <div><SecurityCode code={target.code} name={target.name} /><strong>{pct(target.weight_pct, false, 1)}</strong></div>
    <progress value={target.weight_pct} max={100} aria-label={`${target.name}目标权重`} />
    <small>240–20 动量 {pct(target.mom_240_ex20_pct, true)} · 60 日波动 {pct(target.vol_60d_pct)}</small>
  </li>;
}

function V3Observation({line, reference, capital}: {
  line: Schema["V3PillarLine"];
  reference?: Schema["V3ReferenceTicket"];
  capital: ReturnType<typeof useCapital>;
}) {
  const nav = useQuery({queryKey: ["observer", "nav", capital], enabled: line.status === "observing",
    queryFn: ({signal}) => api.observerNav({capital_rmb: capital}, signal)});
  const points = nav.data?.three_pillar?.points?.filter((point) => point.route === line.route) ?? [];
  const next = reference?.next_open_attack_target_comparison;
  const target = next ?? line.attack_target_comparison;
  return <article aria-label="V3 并行前瞻观察" className="observer-card pillar-v3">
    <h3>V3 并行前瞻观察</h3>
    <p>{line.risk_label}</p>
    {line.weak_bond_active && <span className="badge risk-observer">弱市切债 · 持有 511010.SH</span>}
    <dl className="pillar-values">
      <div><dt>前瞻净值</dt><dd>{cents(line.nav_cents)}</dd></div>
      <div><dt>累计收益</dt><dd>{pct(line.cumulative_return_pct, true)}</dd></div>
      <div><dt>前瞻状态</dt><dd>{status[line.status]}</dd></div>
    </dl>
    {target && <div>
      <p>{next ? "下次开盘参考目标" : "最近确认的进攻目标"} · 信号 {target.signal_day} · 开盘 {target.intended_opening_day}</p>
      <ul>
        <li>60/40 {target.primary_codes.length ? target.primary_codes.map((code) => <SecurityCode key={code} code={code} />) : "—"}</li>
        <li>V3 {target.v3_codes.length ? target.v3_codes.map((code) => <SecurityCode key={code} code={code} />) : "—"}</li>
      </ul>
    </div>}
    {line.status === "observing" && <QueryNotice query={nav} />}
    {points.length > 0 && <EChartBox label="V3 前瞻净值曲线" option={{
      grid: {left: 12, right: 16, top: 18, bottom: 12, containLabel: true},
      tooltip: {trigger: "axis"},
      xAxis: {type: "category", data: points.map((point) => point.day)},
      yAxis: {type: "value", name: "元", scale: true},
      series: [{name: "V3 前瞻净值", type: "line", data: points.map((point) => point.nav_cents / 100),
        showSymbol: points.length === 1}],
    }} />}
  </article>;
}

export default function ObserverSection() {
  const capital = useCapital();
  const query = useQuery({queryKey: ["observer", "summary", capital],
    queryFn: ({signal}) => api.observerSummary({capital_rmb: capital}, signal)});
  const data = query.data;
  const pillar = data?.three_pillar;
  const primary = pillar?.lines.find((line) => line.route === pillar.primary_key);
  const lowVol = pillar?.lines.find((line) => line.route === pillar.low_vol_key);
  const mainTicket = pillar?.reference_tickets.find((ticket) => ticket.route === pillar.primary_key);
  const v3 = pillar?.lines.find((line) => line.route === pillar.v3_key);
  const v3Ticket = pillar?.reference_tickets.find((ticket) => ticket.route === pillar.v3_key);
  const pending = pillar?.xasset_quotes_status === "pending_sidecar_sync";

  return <section id="phase12-observer" className="observer-section" aria-label="下一代全天候三柱并行观察">
    <Panel title="下一代全天候三柱并行观察（60% E4M + 40% 黄金/纳指/国债）"
      description="前瞻观察盘 · 不影响现役主力 E4M 账本">
      <QueryNotice query={query} />
      {pillar && primary && lowVol && <div className="observer-grid pillar-grid">
        <article className="observer-card">
          <h3>60/40 主观察盘</h3>
          {pending && <div className="notice readonly-notice pillar-sync">
            <strong>侧车报价待同步</strong>
            <span>四只 ETF 最近核验至 {pillar.xasset_quotes_as_of}。同步后显示前瞻净值。</span>
            <code>python -B -X utf8 scripts/collect_xasset_sidecar.py</code>
          </div>}
          <dl className="pillar-values">
            <div><dt>前瞻净值</dt><dd>{cents(primary.nav_cents)}</dd></div>
            <div><dt>累计收益</dt><dd>{pct(primary.cumulative_return_pct, true)}</dd></div>
            <div><dt>前瞻状态</dt><dd>{status[primary.status]}</dd></div>
          </dl>
          <p className="pillar-anchor"><strong>Phase 14 签发基线</strong><br />
            11年年化 {pct(primary.anchors.W1?.cagr_pct)} · 最大回撤 {pct(primary.anchors.W1?.max_dd_pct)}<br />
            2018 股灾 {pct(primary.anchors.STRESS_2018?.max_dd_pct)} · 单行业峰值 {pct(primary.anchors.W1?.top_industry_max_pct, false, 1)}</p>
          {mainTicket && <details className="pillar-details">
            <summary>{mainTicket.label}</summary>
            <p>参考开盘日 {text(mainTicket.opening_day)}</p>
            {mainTicket.items.length ? <ul>{mainTicket.items.map((order, index) => <li key={`${order.leg}/${order.code}/${index}`}>
              <SecurityCode code={order.code} name={order.name} /> · 参考数量变化 {order.shares_delta} {order.asset === "stock" ? "股" : "份"}
            </li>)}</ul> : <p>{pending ? "侧车报价齐备后生成试算。" : "下一开盘暂无参考委托。"} </p>}
          </details>}
        </article>
        <article className="observer-card">
          <h3>40% 全球压舱柱目标</h3>
          <p>最近完整月末 {text(pillar.macro_allocations[0]?.as_of)}</p>
          <ul className="pillar-allocations">{pillar.macro_allocations.map((target) =>
            <MacroAllocation key={target.code} target={target} />)}</ul>
          {pillar.qdii_premium_notice && <div className="notice readonly-notice pillar-sync">
            <strong>{pillar.qdii_premium_notice}</strong>
          </div>}
        </article>
        <article className="observer-card">
          <h3>50/50 低波对照</h3>
          <p>{status[lowVol.status]} · 前瞻净值 {cents(lowVol.nav_cents)}</p>
          <p className="pillar-anchor"><strong>11年年化 {pct(lowVol.anchors.W1?.cagr_pct)}</strong><br />
            2018 回撤 {pct(lowVol.anchors.STRESS_2018?.max_dd_pct)}</p>
          <h4>下次月末调仓日</h4>
          <p className="mono">{text(pillar.next_monthly_rebalance_day)}</p>
          <p>月末收盘确认压舱权重，次月首个交易日开盘撮合。各组合线在每年首个交易日调回各自比例。</p>
          <details className="pillar-details">
            <summary>Phase 12 归档观察线</summary>
            {data?.lines.map((line) => <div key={line.route} className="pillar-archive">
              <strong>{archivedNames[line.route]}</strong>
              <p>{status[line.status]} · {text(line.as_of)} · 净值 {cents(line.nav_cents)}</p>
              <ul>{[...line.holdings, ...line.targets].map((item) => <li key={`${item.code}/${"weight_pct" in item}`}>
                <SecurityCode code={item.code} name={item.name} /> {"weight_pct" in item && pct(item.weight_pct)}
              </li>)}</ul>
            </div>)}
          </details>
        </article>
        {v3 && <V3Observation line={v3} reference={v3Ticket} capital={capital} />}
      </div>}
    </Panel>
  </section>;
}
