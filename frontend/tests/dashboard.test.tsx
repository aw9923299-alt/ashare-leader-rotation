import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import App from "../src/App";
import type { Schema } from "../src/api/client";
import "../src/pages/DashboardPage";
import ObserverSection from "../src/components/ObserverSection";

const { chart } = vi.hoisted(() => ({chart: vi.fn()}));
vi.mock("../src/components/EChartBox", () => ({
  default: ({label, option}: {label: string; option: unknown}) => {
    chart(option);
    return <div role="img" aria-label={label} />;
  },
}));

const point: Schema["NavPoint"] = {
  account: "E4M", capital_rmb: 450000, role_tag: "is_locked_flagship", risk_label: "LIVE CANDIDATE · 主力",
  day: "2026-11-24", provenance_mode: "post_hoc_catchup", nav_cents: 65432123,
  cash_cents: 21171396, receivable_cents: 0, cash_pct: 83.12, lot_idle_mean_pct: null,
  stock_pnl_cents: 100, etf_pnl_cents: 200, stock_daily_pnl_cents: 3, etf_daily_pnl_cents: 4,
  return_pct: -7.12, drawdown_pct: -0.01, max_drawdown_pct: -11.04, excess_ew_pp: 0.87, excess_csi300_pp: -4.32,
};
const large: Schema["NavPoint"] = {...point, capital_rmb: 2000000, nav_cents: 209999999, return_pct: 3.45};
const v5: Schema["NavPoint"] = {...point, account: "V5", role_tag: "is_locked_volcap",
  risk_label: "OBSERVATION · 波动率待验"};
const risk: Schema["RiskSnapshot"] = {
  latest_session: "2026-11-24", latest_provenance_mode: "post_hoc_catchup",
  m200: {state: "weak", daily_state: "weak", weekly_as_of: "2026-11-20", flip: false,
    close: 3963.82, ma200: 4593.2, deviation_pct: -9.01, attack_cap_pct: 25},
  vol_monitor: {target_etf_code: null, reference_etf_code: "588000.SH", etf_vol20_ann_pct: 57.295,
    raw_attack_cap_pct: null, applied_attack_cap_pct: 0, effective_attack_cap_pct: 13.43,
    distance_from_active_target_pp: null, remaining_to_band_pp: null, rebalance_band_pp: 5,
    resize_due: false, scaling_trigger_count: 0, last_trigger_signal_day: null},
  next_signals: {weekly_defense: "2026-11-27", month_end_etf: "2026-11-30"},
};
const overview: Schema["Overview"] = {...risk, strict_live_sessions: 0, catchup_sessions: 2, total_fills: 578, accounts: [point,large,v5]};
const brief: Schema["DailyBrief"] = {
  as_of_session: "2026-11-26", today_cn: "2026-11-27", action_level: "SIGNAL_TONIGHT",
  headline: "今天收盘后生成周度信号，预计 18:30 更新。",
  bullets: [
    {tag: "信号节奏", tone: "neutral", text: "周度信号 11-27，月末 ETF 信号 11-30。"},
    {tag: "主力持仓", tone: "warning", text: "铝占 2 只，持仓偏集中。"},
    {tag: "大盘强弱", tone: "neutral", text: "大盘弱市，ETF 进攻仓位上限为 25%。"},
    {tag: "闲置现金", tone: "neutral", text: "闲置现金 ¥227,577。"},
  ],
  e4m_summary: null, pending_orders_count: 0, observer_tip: "下一代三柱 60/40 观察盘，纳指 50% / 国债 50%。",
};
const observer: Schema["ObserverSummary"] = {
  as_of_session: "2026-11-26", capital_rmb: 450000, xasset_quotes_status: "pending_sidecar_sync",
  xasset_quotes_as_of: "2026-11-20", lines: [], flagship_stock_industry_count: 2, flagship_holdings: [],
  phase10_oos_anchor: {cagr_pct: 13.87, max_dd_pct: -10.93, calmar: 1.27},
};

function mount(path: string) {
  return render(<QueryClientProvider client={new QueryClient({defaultOptions: {queries: {retry: false, staleTime: 60_000}}})}>
    <MemoryRouter initialEntries={[path]}><App /></MemoryRouter>
  </QueryClientProvider>);
}

function appFetch(override?: (request: Request) => Response | undefined) {
  const transport = vi.fn(async (request: Request) => {
    const replacement = override?.(request);
    if (replacement) return replacement;
    const url = new URL(request.url);
    switch (url.pathname) {
      case "/api/v1/health": return Response.json({status: "ok", api_version: "1.0.0"});
      case "/api/v1/workbench/overview": return Response.json({
        sessions: [], top_alerts: [], kpi: {risk_level: "caution"}, equity_history: [],
      });
      case "/api/v1/workbench/positions": return Response.json({items: []});
      case "/api/v1/research/portfolios": return Response.json([]);
      case "/api/v1/shadow/overview": return Response.json(overview);
      case "/api/v1/shadow/daily-brief": return Response.json(brief);
      case "/api/v1/observer/summary": return Response.json(observer);
      case "/api/v1/shadow/risk": return Response.json(risk);
      case "/api/v1/shadow/nav": return Response.json([url.searchParams.get("capital_rmb") === "450000" ? point : large]);
      case "/api/v1/ops/collection-status": return Response.json([{day: "2026-11-25", state: "pending_upstream_publication"}]);
      default: return Response.json({code: "unknown", message: "测试未配置此路径"}, {status: 404});
    }
  });
  vi.stubGlobal("fetch",transport);
  return transport;
}

it("plots weekend snapshots on the previous E4M session and shows the latest snapshot date", async () => {
  appFetch((request) => {
    if (new URL(request.url).pathname !== "/api/v1/workbench/overview") return undefined;
    return Response.json({sessions: [], top_alerts: [], kpi: {risk_level: "healthy"}, equity_history: [
      {day: "2026-11-26", shadow_equity_rmb: 451000, personal_equity_rmb: null},
      {day: "2026-11-27", shadow_equity_rmb: 452000, personal_equity_rmb: 400000},
      {day: "2026-11-29", shadow_equity_rmb: null, personal_equity_rmb: 420000},
      {day: "2026-11-28", shadow_equity_rmb: null, personal_equity_rmb: 410000},
    ]});
  });
  mount("/");
  expect(await screen.findByRole("img", {name: "个人账户净值对比曲线"})).toBeVisible();
  const option = chart.mock.lastCall?.[0];
  expect(option.xAxis.data).toEqual(["2026-11-26", "2026-11-27"]);
  expect(option.series.map(({data}: {data: (number | null)[]}) => data)).toEqual([[null, 420000], [451000, 452000]]);
  const tooltip = option.tooltip.formatter([
    {dataIndex: 1, seriesName: "个人账户权益", value: 420000},
    {dataIndex: 1, seriesName: "E4M 影子净值", value: 452000},
  ]);
  expect(tooltip).toContain("2026-11-27");
  expect(tooltip).toContain("快照 2026-11-29");
  expect(tooltip).not.toContain("2026-11-28");
});

it("shows the account code and a single Chinese role in the holdings table", async () => {
  appFetch((request) => {
    if (new URL(request.url).pathname !== "/api/v1/shadow/holdings") return undefined;
    return Response.json({limit: 25, offset: 0, has_more: false, items: [
      {day: "2026-11-24", account: "DEF50", role_tag: "is_locked_conservative", risk_label: "保守",
        code: "601398.SH", name: "工商银行", asset: "stock", industry: "银行",
        shares: 100, market_value_cents: 100_000, market_weight_pct: 1},
    ]});
  });
  mount("/portfolio");
  const table = await screen.findByRole("region", {name: "持仓明细"});
  expect(within(table).getByText("DEF50", {exact: true})).toHaveClass("mono");
  expect(within(table).getAllByText("稳健保底策略", {exact: true})).toHaveLength(1);
});

async function openShadowResearch() {
  mount("/research");
  await userEvent.click(await screen.findByRole("button", {name: "影子策略总览"}));
}

it("shows the disabled heat strip and does not request prices", async () => {
  const transport = appFetch();
  await openShadowResearch();
  expect(await screen.findByText("盘中行情已停用 · 显示正式收盘账本")).toBeVisible();
  expect(transport.mock.calls.some(([request]) => request.url.includes("/live/snapshot"))).toBe(false);
});

it("shows the market-closed snapshot and allows users to pause refresh", async () => {
  appFetch((request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith("/health")) return Response.json({status: "ok", live_quotes_enabled: true});
    if (path.endsWith("/live/snapshot")) return Response.json({status: "market_closed", quotes: []});
  });
  await openShadowResearch();
  expect(await screen.findByText("休市 · 已停在最新收盘价")).toBeVisible();
  await userEvent.click(screen.getByRole("button", {name: "暂停自动刷新"}));
  expect(screen.getByRole("button", {name: "开启自动刷新"})).toBeVisible();
  expect(screen.getByRole("button", {name: "立即刷新行情"})).toBeEnabled();
});

it("shows unchanged financial fields and moves the capital-specific request with the toggle", async () => {
  const fetch = appFetch();
  await openShadowResearch();
  await screen.findByRole("heading",{name: "实盘影子驾驶舱"});
  expect(screen.getByRole("button",{name: /^主力实盘策略$/ , pressed: true})).toHaveAttribute("aria-pressed","true");
  const summary = screen.getByRole("main");
  const kpi = within(summary).getByText("累计收益",{selector: ".kpi-label span"}).closest(".kpi-card");
  if (!(kpi instanceof HTMLElement)) throw new Error("KPI card missing");
  expect(await within(kpi).findByText("-7.12%")).toBeVisible();
  expect(await screen.findByText("13.43%")).toBeVisible();
  expect(await screen.findByText("-9.01%")).toBeVisible();
  await userEvent.click(screen.getByRole("button", {name: /A 股 · 待入账/}));
  expect(await screen.findByText("行情尚未发布完")).toBeVisible();
  expect(await screen.findByRole("img",{name: "六线净值曲线"})).toBeVisible();
  const cards = within(screen.getByRole("list",{name:"六线账户对照"}));
  expect(cards.getAllByText("波动率观察盘（暂勿重仓）").some((element) => element.closest(".risk-observer"))).toBe(true);
  expect(cards.getAllByText("主力实盘策略").some((element) => element.closest(".risk-candidate"))).toBe(true);
  for (const label of ["最新净值","累计收益","最大回撤","超额 · 等权"]) {
    expect(cards.getAllByText(label)).toHaveLength(2);
  }
  await userEvent.click(screen.getByRole("button",{name:"¥200 万"}));
  expect(await within(kpi).findByText("+3.45%")).toBeVisible();
  expect(fetch.mock.calls.some(([request]) => request.url.includes("capital_rmb=2000000"))).toBe(true);
  await userEvent.click(screen.getByRole("button",{name:/^超额$/}));
  expect(await screen.findByRole("img",{name:"六线超额曲线"})).toBeVisible();
  const option = chart.mock.lastCall?.[0];
  expect(option.series).toContainEqual(expect.objectContaining({name:"主力实盘策略", data:[large.excess_ew_pp]}));
  expect(option.yAxis.axisLabel.formatter(large.excess_ew_pp)).toBe("0.87 pp");
  expect(option.tooltip.valueFormatter(large.excess_ew_pp)).toBe("+0.87 pp");
  await userEvent.click(screen.getByRole("button",{name:"回撤"}));
  expect(await screen.findByRole("img",{name:"六线回撤曲线"})).toBeVisible();
});

it("surfaces an API error and offers a retry instead of presenting an empty curve", async () => {
  let attempts = 0;
  appFetch((request) => {
    if (new URL(request.url).pathname !== "/api/v1/shadow/nav" || ++attempts > 1) return undefined;
    return Response.json({code: "local_input_unavailable", message: "本地账簿暂不可用"}, {status: 503});
  });
  await openShadowResearch();
  expect(await screen.findByRole("alert")).toHaveTextContent("本地账簿暂不可用");
  await userEvent.click(screen.getByRole("button",{name: "重试"}));
  expect(await screen.findByRole("img",{name: "六线净值曲线"})).toBeVisible();
});

it("preserves the main-fund ticket and the C3 warning with the research capital set to ¥200 万", async () => {
  const ticket: Schema["Ticket"] = {
    account: "C3", capital_rmb: 450000, role_tag: "exploratory_observer_only",
    risk_label: "OBSERVATION ONLY · 探索盘勿实盘重仓", state: "NO_ACTION_DUE",
    as_of: "2026-11-24", opening_day: "2026-11-25", next_signal_day: "2026-12-01", signal_day: null,
    provenance_mode: "post_hoc_catchup", m200_state: "weak", m200_deviation_pct: -13.7,
    code: null, name: null, asset: null, side: null, reason: null, proxy_price_rmb: null,
    shares: null, target_weight_pct: null, estimated_cash_rmb: null,
  };
  const fetch = appFetch((request) => new URL(request.url).pathname === "/api/v1/tickets/next-open"
    ? Response.json([ticket]) : undefined);
  await openShadowResearch();
  await userEvent.click(screen.getByRole("button",{name:"¥200 万"}));
  await userEvent.click(await screen.findByRole("link", {name: "去核对开盘指令单"}));
  await screen.findByRole("heading", {name: "次日开盘指令单"});
  expect((await screen.findByRole("button",{name:"实验观察盘（严禁重仓）"})).closest(".badge")).toHaveClass("risk-observer");
  expect(screen.getByText(/统一使用 ¥45 万主档/)).toBeVisible();
  expect(fetch.mock.calls.some(([request]) => request.url.includes("/next-open?capital_rmb"))).toBe(false);
});

it("uses the backend action card and renders the next generation observation", async () => {
  appFetch();
  await openShadowResearch();
  const card = await screen.findByRole("region", {name: "今日待办"});
  expect(within(card).getByText("今晚出信号")).toBeVisible();
  expect(within(card).getByText(/铝占 2 只/).closest("li")).toHaveClass("brief-warning");
  expect(within(card).getByRole("link", {name: "去核对开盘指令单"})).toHaveAttribute("href", "/tickets");
  expect(within(card).getByRole("link", {name: "去记一笔实盘账"})).toHaveAttribute("href", "/wallet");
  expect(await screen.findByRole("heading", {name: /下一代全天候三柱并行观察/})).toBeVisible();
  expect(within(card).getByText(/下一代三柱 60\/40 观察盘/)).toBeVisible();
  const glossary = screen.getByRole("button", {name: "大盘 200 日线强弱 (M200)"});
  await userEvent.hover(glossary);
  expect(screen.getByRole("tooltip", {name: /比较沪深 300/})).toBeVisible();
  glossary.focus();
  await userEvent.keyboard("{Escape}");
  expect(glossary.closest(".glossary-term")).toHaveAttribute("data-dismissed", "true");
});

it("keeps daily links visible, remembers the research disclosure, and expands it on a deep link", async () => {
  localStorage.removeItem("navigation-research-open");
  appFetch();
  const initial = mount("/");
  const nav = screen.getByRole("navigation", {name: "主要导航"});
  expect(within(nav).getByRole("group", {name: "个人工作台"})).toBeVisible();
  expect(within(nav).getByRole("link", {name: "模拟持仓"})).toHaveAttribute("href", "/paper");
  expect(within(nav).getAllByRole("link")).toHaveLength(5);
  const toggle = within(nav).getByRole("button", {name: /研究与后台/});
  expect(toggle).toHaveAttribute("aria-expanded", "false");
  await userEvent.click(toggle);
  expect(within(nav).getByRole("link", {name: "研究档案"})).toBeVisible();
  initial.unmount();
  const remembered = mount("/");
  expect(screen.getByRole("button", {name: /研究与后台/})).toHaveAttribute("aria-expanded", "true");
  await userEvent.click(screen.getByRole("button", {name: /研究与后台/}));
  remembered.unmount();
  mount("/research");
  expect(screen.getByRole("button", {name: /研究与后台/})).toHaveAttribute("aria-expanded", "true");
  expect(screen.getByRole("link", {name: "研究档案"})).toHaveAttribute("aria-current", "page");
});

it("requires an explicit online opt-in and submits an offline request with the protected path untouched", async () => {
  const task: Schema["Job"] = {id: "5105a690-1d5b-4159-94cf-3eac40c69ef2", request: {
    action: "Ingest", allow_market_http: false,
  }, state: "succeeded", created_at: "2026-11-25T14:00:00Z", exit_code: 0};
  const fetch = appFetch((request) => {
    const path = new URL(request.url).pathname;
    if (path === "/api/v1/health/integrity") return Response.json({ok:true, checked_files: 354, missing_files: [], changed_files: [], frozen_sha256: {}});
    if (path === "/api/v1/ops/jobs") return request.method === "POST" ? Response.json(task,{status:202}) : Response.json([]);
    if (path.endsWith("/logs")) return Response.json({id: task.id, text: "offline job done", truncated:false});
    if (path.endsWith(task.id)) return Response.json(task);
  });
  mount("/ops");
  const actions = await screen.findByLabelText("任务类型");
  await userEvent.selectOptions(actions,"DailyAll");
  expect(screen.getByRole("button",{name:"提交任务"})).toBeDisabled();
  await userEvent.selectOptions(actions,"Ingest");
  await userEvent.click(screen.getByRole("button",{name:"提交任务"}));
  expect(await screen.findByText("offline job done")).toBeVisible();
  const posts = fetch.mock.calls.flatMap(([request]) => request.method === "POST" ? [request] : []);
  expect(posts).toHaveLength(1);
  await expect(posts[0].json()).resolves.toEqual({action:"Ingest",allow_market_http:false});
});


it("shows the V3 bond status, reference target and independent NAV curve", async () => {
  const signal = {signal_day: "2026-11-27", intended_opening_day: "2026-11-30",
    primary_codes: ["510500.SH"], v3_codes: ["511010.SH"]};
  const v3Key = "THREE_PILLAR_V3";
  const v3Label = "V3 并行前瞻观察 · 非现役主账本指令";
  const line = {status: "observing", nav_cents: 45100000, cumulative_return_pct: 0.22, anchors: {}};
  appFetch((request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith("/observer/summary")) return Response.json({...observer, three_pillar: {
      primary_key: "THREE_PILLAR_60_40", low_vol_key: "THREE_PILLAR_50_50", v3_key: v3Key,
      xasset_quotes_status: "synced", macro_allocations: [],
      lines: [
        {...line, route: "THREE_PILLAR_60_40"},
        {...line, route: "THREE_PILLAR_50_50"},
        {...line, route: v3Key, risk_label: v3Label, weak_bond_active: true, attack_target_comparison: signal},
      ],
      reference_tickets: [{route: v3Key, label: v3Label, weak_bond_active: true, items: []}],
    }});
    if (path.endsWith("/observer/nav")) return Response.json({three_pillar: {points: [
      {route: "THREE_PILLAR_60_40", day: "2026-11-30", nav_cents: 45200000},
      {route: v3Key, day: "2026-11-30", nav_cents: 45100000},
    ]}});
    return undefined;
  });
  render(<QueryClientProvider client={new QueryClient({defaultOptions: {queries: {retry: false}}})}>
    <ObserverSection />
  </QueryClientProvider>);
  const card = await screen.findByRole("article", {name: "V3 并行前瞻观察"});
  expect(within(card).getByText("弱市切债 · 持有 511010.SH")).toBeVisible();
  expect(within(card).getByText(v3Label)).toBeVisible();
  expect(within(card).getByRole("button", {name: "查看 510500.SH K 线"})).toBeVisible();
  expect(await within(card).findByRole("img", {name: "V3 前瞻净值曲线"})).toBeVisible();
  expect(chart.mock.lastCall?.[0].series[0].data).toEqual([451000]);
});
