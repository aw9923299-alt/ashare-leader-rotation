import { useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link } from "react-router-dom";
import { api, type Schema } from "../api/client";
import { recommendationsQuery } from "../api/queries";
import { useKline } from "../state";
import { changeClass, decimal, integer, pct, text } from "../utils/format";
import EChartBox, { type ChartOption } from "./EChartBox";
import { extremesBadge, ExtremesFilter } from "./ExtremesRadar";
import SecurityCode from "./SecurityCode";
import { DataTable, Empty, Panel, QueryNotice } from "./ui";

const linkedHoldings: Partial<Record<Schema["HardDataCard"]["feed_key"], readonly [string, string][]>> = {
  AL_WSR: [["000807.SZ", "云铝股份"], ["002532.SZ", "天山铝业"]],
  LH_WSR: [["002714.SZ", "牧原股份"]],
  SGE_GOLD: [["518880.SH", "黄金 ETF"]],
};

export function RecommendationExtremes() {
  const query = useQuery(recommendationsQuery("cn_equity"));
  const [onlyExtremes, setOnlyExtremes] = useState(true);
  const all = query.data?.items.map(item => ({item, label: extremesBadge(item.extremes_radar)})) ?? [];
  const flagged = all.filter(row => row.label);
  const shown = onlyExtremes ? flagged : all;
  if (!all.length) return null;
  return <Panel title="推荐标的顶底极值"
    actions={<ExtremesFilter checked={onlyExtremes} onChange={setOnlyExtremes} triggered={flagged.length} total={all.length} />}>
    {shown.length ? <ul className="radar-flagged">{shown.map(({item, label}) => <li key={item.symbol}>
      <SecurityCode code={item.symbol} name={item.name} />
      {label && <span className="extremes-tag" data-zone={item.extremes_radar?.zone}
        data-regime={item.extremes_radar?.top_regime ?? undefined}>{label}</span>}
    </li>)}</ul> : <Empty label="当前截面暂无顶底极值触发。" />}
  </Panel>;
}


type ScanItem = Schema["ExtremesScanItem"];

function ScanRows({items}: {items: ScanItem[]}) {
  const openKline = useKline();
  if (!items.length) return <Empty label="当前签发截面无触发标的。" />;
  return <ul className="pool-extremes-list">
    {items.map((item) => {
      const hint = item.extremes_radar;
      const label = <><strong>{item.name}</strong><small className="mono">{item.symbol} · {item.industry}</small></>;
      return <li key={item.symbol}>
        {item.held_in_wallet
          ? <Link className="pool-extremes-security" to={`/positions?symbol=${encodeURIComponent(item.symbol)}`}>{label}</Link>
          : <button className="pool-extremes-security" type="button" onClick={() => openKline(item.symbol)}>{label}</button>}
        {hint.top_regime && hint.top_regime !== "none" &&
          <span className="extremes-tag" data-zone={hint.zone} data-regime={hint.top_regime}>{extremesBadge(hint)}</span>}
        <span className={`mono ${changeClass(item.change_pct)}`}>{decimal(item.close, 2)} · {pct(item.change_pct, true)}</span>
        <small className="mono muted">乖离 {pct(hint.bias_20d_pct, true)} · PE {decimal(item.pe_ttm)} · ValueDiv {integer(item.valuediv_rank)}</small>
        {(item.held_in_wallet || item.in_e4m_core) &&
          <small className="muted">{[item.held_in_wallet && "实盘持有", item.in_e4m_core && "E4M 核心"].filter(Boolean).join(" · ")}</small>}
      </li>;
    })}
  </ul>;
}

export function PoolExtremesPanel() {
  const query = useQuery({queryKey: ["workbench", "extremes-scan"], queryFn: ({signal}) => api.extremesScan(signal)});
  const [side, setSide] = useState<"bottom" | "top">("bottom");
  const scan = query.data;
  return <Panel title="沪深 300 全池双侧极值与板块共振雷达" className="pool-extremes-panel"
    description={scan?.as_of ? `签发交易日 ${scan.as_of} · 扫描 ${scan.scanned_count} 只沪深 300 剔除科创成分股` : undefined}>
    <QueryNotice query={query} />
    {query.isSuccess && !scan?.as_of && <Empty label="暂无签发截面可供扫描。" />}
    {scan?.as_of && <>
      {scan.sector_breadth.length > 0 && <ul className="pool-breadth" aria-label="当日行业共振">
        {scan.sector_breadth.map((sector) => <li key={sector.industry}>
          <strong>{sector.industry}</strong>
          {sector.oversold_pct >= 30 && <span className="mono">超跌 {sector.oversold_count}/{sector.sector_n} ({pct(sector.oversold_pct)})</span>}
          {sector.overheat_pct >= 30 && <span className="mono">过热 {sector.overheat_count}/{sector.sector_n} ({pct(sector.overheat_pct)})</span>}
          {sector.reversal_triggered && <span>右侧反转</span>}
        </li>)}
      </ul>}
      <div className="segmented" role="group" aria-label="切换顶底雷达">
        <button type="button" aria-pressed={side === "bottom"} onClick={() => setSide("bottom")}>底侧机会</button>
        <button type="button" aria-pressed={side === "top"} onClick={() => setSide("top")}>顶侧分流</button>
      </div>
      {side === "bottom" ? <div className="pool-buckets">
        <section>
          <h3>黄金双击 <span className="mono muted">({scan.summary.b4_double_click_count})</span></h3>
          <p className="muted">Phase 20 11 年 PIT 验证通过 · OOS 20D 上涨胜率 67.4%</p>
          <ScanRows items={scan.bottom_buckets.double_click} />
        </section>
        <section>
          <h3>板块共振弹性观察 <span className="mono muted">({scan.summary.b2_b3_resonance_count})</span></h3>
          <ScanRows items={scan.bottom_buckets.resonance_watch} />
        </section>
        <details className="pool-high-risk">
          <summary>高危飞刀隔离区 <span className="mono">({scan.summary.high_risk_knife_count})</span> · 风险提示</summary>
          <p className="muted">涉及盈利或估值风险，或缺乏板块共振。仅作风险观察。</p>
          <ScanRows items={scan.bottom_buckets.high_risk_isolated} />
        </details>
      </div> : <div className="pool-buckets">
        <section>
          <h3>高潮与箱体派发 <span className="mono muted">({scan.summary.t1_t2_trim_count})</span></h3>
          <ScanRows items={scan.top_buckets.trim_alerts} />
        </section>
        <section>
          <h3>缩量主升保护 <span className="mono muted">({scan.summary.t3_trend_lock_count})</span></h3>
          <ScanRows items={scan.top_buckets.trend_locks} />
        </section>
      </div>}
    </>}
  </Panel>;
}

export function HardDataPanel() {
  const query = useQuery({queryKey: ["workbench", "hard-data"], queryFn: ({signal}) => api.hardData(signal)});
  const data = query.data;
  return <Panel title="实体产业链与跨境硬数据">
    <QueryNotice query={query} />
    {data?.status === "unconfigured" && <p className="muted">硬数据待同步。</p>}
    {data?.status === "stale" && <p className="muted">部分数据待更新。</p>}
    {!!data?.items.length && <div className="hard-data-grid">
      {data.items.map((card) => <article key={card.feed_key} className="hard-data-card">
        <header><h3>{card.feed_key === "USDCNH" ? "USD/CNH" : card.label}</h3>
          {card.trend_tag && <span>{card.trend_tag}</span>}</header>
        {card.latest_value != null && <>
          <div className="mono"><strong>{decimal(card.latest_value, card.feed_key === "USDCNH" ? 4 : 2)}</strong>
            {card.unit && <span> {card.unit}</span>}</div>
          <dl className="radar-changes">{([["1D", card.chg_1d_pct], ["5D", card.chg_5d_pct], ["20D", card.chg_20d_pct]] as const)
            .map(([label, value]) => <div key={label}><dt>{label}</dt><dd className={`mono ${changeClass(value)}`}>{pct(value, true)}</dd></div>)}</dl>
        </>}
        <small className="muted">{card.latest_date ?? "待同步"}
          {!linkedHoldings[card.feed_key] && ` · ${card.linked_holdings_hint}`}</small>
        {linkedHoldings[card.feed_key]?.map(([code, name]) =>
          <Link key={code} className="hard-data-link" to={`/positions?symbol=${code}`}>
            {name} <span className="mono">({code})</span>
          </Link>)}
      </article>)}
    </div>}
  </Panel>;
}

function ObserverNav({points}: {points: Schema["Csi800NavPoint"][]}) {
  const series = [
    ["CSI 800 虚拟净值", "nav", "#63e1bd"],
    ["E4M", "e4m_nav", "#8caef3"],
    ["510500.SH", "csi500_etf_nav", "#efbe7b"],
  ] as const;
  const option: ChartOption = {
    color: series.map(([, , color]) => color),
    grid: {left: 12, right: 16, top: 40, bottom: 16, containLabel: true},
    legend: {textStyle: {color: "#a5b3c5"}},
    tooltip: {trigger: "axis"},
    xAxis: {type: "category", data: points.map((point) => point.trade_date)},
    yAxis: {type: "value", scale: true},
    series: series.map(([name, field]) => ({
      type: "line", name, showSymbol: points.length === 1, data: points.map((point) => point[field] ?? "-"),
    })),
  };
  return <EChartBox label="CSI 800 虚拟净值与基准对比" className="observer-chart" option={option} />;
}

export function Csi800ObserverPanel({initiallyOpen = false}: {initiallyOpen?: boolean} = {}) {
  const query = useQuery({queryKey: ["workbench", "csi800-lvv"], queryFn: ({signal}) => api.csi800Observer(signal)});
  const [expanded, setExpanded] = useState(initiallyOpen);
  const data = query.data;
  const hasNav = data?.nav != null;
  return <details className="panel csi-observer" open={expanded} onToggle={(event) => setExpanded(event.currentTarget.open)}>
    <summary><span>中证 800 低波价值前瞻观察</span>
      <strong className="extremes-tag" data-zone="oversold">零实盘资金 · 只读观察</strong>
      {hasNav && <span className="mono">{decimal(data.nav, 4)}</span>}</summary>
    <QueryNotice query={query} />
    {data?.status === "awaiting_first_snapshot" && <p className="muted">等待首个前瞻快照。</p>}
    {data?.status === "awaiting_evidence" && <p className="muted">等待行情或权益凭证，保留最近已核验净值。</p>}
    {data?.status === "stale" && <p className="muted">观察快照待更新。</p>}
    {data && hasNav && <>
      <dl className="account-status observer-metrics">
        <div><dt>截至</dt><dd className="mono">{text(data.as_of)}</dd></div>
        <div><dt>最近调仓</dt><dd className="mono">{text(data.last_rebalance_date)}</dd></div>
        <div><dt>虚拟净值</dt><dd className="mono">{decimal(data.nav, 4)}</dd></div>
        <div><dt>累计收益</dt><dd className="mono">{pct(data.cum_return_pct, true)}</dd></div>
        <div><dt>最大回撤</dt><dd className="mono">{pct(data.max_dd_pct)}</dd></div>
        <div><dt>E4M 累计</dt><dd className="mono">{pct(data.e4m_cum_return_pct, true)}</dd></div>
        <div><dt>510500.SH 累计</dt><dd className="mono">{pct(data.csi500_etf_cum_return_pct, true)}</dd></div>
      </dl>
      {expanded && data.nav_series?.length ? <ObserverNav points={data.nav_series} /> : null}
      <h3>虚拟持仓</h3>
      <DataTable label="虚拟持仓" rows={data.holdings ?? []} rowKey={(row) => row.symbol} empty="等待月末信号建仓。"
        columns={[
          {title: "标的", render: (row) => <span className="mono">{row.symbol}</span>},
          {title: "股数", numeric: true, render: (row) => integer(row.shares)},
          {title: "综合分", numeric: true, render: (row) => decimal(row.composite_score)},
          {title: "估值股息", numeric: true, render: (row) => decimal(row.value_div)},
          {title: "低特质波动", numeric: true, render: (row) => decimal(row.ivol)},
          {title: "低换手", numeric: true, render: (row) => decimal(row.low_turn)},
          {title: "20D 大单净流", numeric: true, render: (row) => pct(row.mf_big_net_20d == null ? null : 100 * row.mf_big_net_20d, true)},
          {title: "入选日", render: (row) => <span className="mono">{row.selected_on}</span>},
          {title: "浮盈", numeric: true, render: (row) => pct(row.virtual_pnl_pct, true)},
        ]} />
      <h3>最近月度调仓</h3>
      <DataTable label="最近月度调仓" rows={data.recent_rebalances ?? []} rowKey={(row) => row.trade_date}
        columns={[
          {title: "信号日", render: (row) => <span className="mono">{row.signal_date}</span>},
          {title: "调仓日", render: (row) => <span className="mono">{row.trade_date}</span>},
          {title: "虚拟买入", render: (row) => <span className="mono">{row.buys.join(" / ") || "—"}</span>},
          {title: "虚拟卖出", render: (row) => <span className="mono">{row.sells.join(" / ") || "—"}</span>},
        ]} />
    </>}
  </details>;
}
