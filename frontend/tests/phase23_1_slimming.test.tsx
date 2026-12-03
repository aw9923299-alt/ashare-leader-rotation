import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { type ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import type { Schema } from "../src/api/client";
import DataCenterResults from "../src/pages/DataCenterResults";
import PositionsPage from "../src/pages/PositionsPage";
import RadarPage from "../src/pages/RadarPage";
import ResearchPage from "../src/pages/ResearchPage";
import { WritableContext } from "../src/state";

vi.mock("../src/components/EChartBox", () => ({default: ({label}: {label: string}) => <div role="img" aria-label={label} />}));

const day = "2026-12-02";
function mount(path: string, node: ReactNode, responses: Record<string, unknown> = {}) {
  const requests: string[] = [];
  vi.stubGlobal("fetch", vi.fn(async (request: Request) => {
    const url = new URL(request.url);
    expect(url.origin).toBe(window.location.origin);
    expect(request.method).toBe("GET");
    const endpoint = url.pathname.replace("/api/v1/", "");
    requests.push(endpoint);
    if (!(endpoint in responses)) throw new Error(`Unexpected offline request to ${endpoint}`);
    return Response.json(responses[endpoint]);
  }));
  const client = new QueryClient({defaultOptions: {queries: {retry: false, staleTime: 300_000}}});
  render(<MemoryRouter initialEntries={[path]}><QueryClientProvider client={client}>{node}</QueryClientProvider></MemoryRouter>);
  return requests;
}

const emptyScan = {
  as_of: day, scanned_count: 280, pool: "PIT300_ex688", sector_breadth: [], market_http_requests: 0,
  summary: {b4_double_click_count: 0, b2_b3_resonance_count: 0, high_risk_knife_count: 0, t1_t2_trim_count: 0, t3_trend_lock_count: 0},
  bottom_buckets: {double_click: [], resonance_watch: [], high_risk_isolated: []},
  top_buckets: {trim_alerts: [], trend_locks: []},
};

it("only fetches the active radar tab and keeps the recommendations folded", async () => {
  const requests = mount("/radar", <RadarPage />, {
    "workbench/extremes-scan": emptyScan,
    "workbench/hard-data": {status: "ok", items: [], market_http_requests: 0},
    "workbench/observers/csi800-lvv": {status: "awaiting_first_snapshot", real_capital_rmb: 0, market_http_requests: 0},
    "market/radar": {timing: [], items: [], quarantined: []},
    "market/correlation": {codes: [], high_pairs: [], as_of: day, lookback: 120}, "wallet/summary": {},
  });
  await waitFor(() => expect(requests).toEqual(["workbench/extremes-scan", "workbench/hard-data"]));
  expect(screen.getByText("模型持仓/推荐前 12 极值速览").closest("details")).not.toHaveAttribute("open");
  const tabs = within(screen.getByRole("group", {name: "雷达视图"}));
  fireEvent.click(tabs.getByRole("button", {name: "ETF 动量与相关性"}));
  await waitFor(() => expect(requests.slice(2).sort()).toEqual(["market/correlation", "market/radar", "wallet/summary"]));
  fireEvent.click(tabs.getByRole("button", {name: "中证 800 观察器"}));
  expect(await screen.findByText("等待首个前瞻快照。")).toBeVisible();
  expect(requests.at(-1)).toBe("workbench/observers/csi800-lvv");
});

it("opens the CSI 800 tab directly and avoids the other radar endpoints", async () => {
  const requests = mount("/radar?tab=csi800", <RadarPage />, {
    "workbench/observers/csi800-lvv": {status: "awaiting_first_snapshot", real_capital_rmb: 0, market_http_requests: 0},
  });
  expect(await screen.findByText("等待首个前瞻快照。")).toBeVisible();
  expect(requests).toEqual(["workbench/observers/csi800-lvv"]);
});

it("paginates the factor court at 25 rows and narrows it by frequency and factor", async () => {
  const rows = Array.from({length: 27}, (_, i) => ({factor: `factor-${i}`, freq: i < 26 ? "weekly" : "monthly", horizon: 20}));
  mount("/research", <ResearchPage />, {"research/portfolios": [], "research/factor-court": rows});
  fireEvent.click(screen.getByRole("button", {name: "因子法庭"}));
  const table = await screen.findByRole("region", {name: "因子法庭明细"});
  expect(within(table).getAllByRole("row")).toHaveLength(26);
  fireEvent.click(screen.getByRole("button", {name: "下一页"}));
  expect(within(table).getAllByRole("row")).toHaveLength(3);
  fireEvent.change(screen.getByLabelText("频率筛选"), {target: {value: "weekly"}});
  expect(within(table).getAllByRole("row")).toHaveLength(26);
  fireEvent.change(screen.getByLabelText("因子筛选"), {target: {value: "factor-25"}});
  expect(within(table).getByText("factor-25")).toBeVisible();
  expect(within(table).getAllByRole("row")).toHaveLength(2);
});

it("shows signed OOS percentage-point differences, Calmar and p values without using IS rows", () => {
  const row = (model: string, cagr: number, max_drawdown: number, calmar: number,
    window: Schema["DataCenterStudyMetric"]["window"] = "OOS"): Schema["DataCenterStudyMetric"] =>
    ({model, window, cagr, max_drawdown, calmar, first: day, last: day, sessions: 120});
  const overview: Schema["DataCenterOverview"] = {
    environment: {api_read_only: false, auto_refresh_enabled: false, lake_deps_ready: true,
      credentials: {tushare_ready: false, alpaca_ready: false, massive_rest_ready: false, massive_s3_ready: false},
      lake_dir: "/test/lake", runtime_dir: "/test/shadow"},
    ashare_status: {sidecar_state: "not_run", brief_summary: {e4m_ticket_count: 0}}, lake_watermarks: [],
    lake_status: "ready", cn_futures_snapshot: [], active_locks: {ashare_busy: false, lake_busy: false},
    market_http_requests: 0,
    us_etf_study: {status: "ready", verdict: "OOS_INCONCLUSIVE", metrics: [
      row("binance_dual_momentum", .06, -.20, .30), row("zero_cost_dual_momentum", .09, -.18, .50),
      row("spy_buy_hold", .04, -.24, .17), row("eight_etf_equal_weight", .08, -.16, .50),
      row("binance_dual_momentum", 1, -.02, 50, "IS"),
    ], comparisons: [{baseline: "spy_buy_hold", p_upper: .43}, {baseline: "eight_etf_equal_weight", p_upper: .55}]},
  };
  mount("/data-center", <DataCenterResults overview={overview} />);
  fireEvent.click(screen.getByRole("button", {name: "美股回测与湖仓"}));
  const attribution = within(screen.getByRole("region", {name: "样本外归因诊断"}));
  const fees = within(attribution.getByRole("row", {name: /币安通道摩擦/}));
  expect(fees.getByText("-3.00 pp")).toBeVisible();
  expect(fees.getByText("+2.00 pp")).toBeVisible();
  const spy = within(attribution.getByRole("row", {name: /SPY 买入持有/}));
  expect(spy.getByText("+2.00 pp")).toBeVisible();
  expect(spy.getByText("-4.00 pp")).toBeVisible();
  expect(spy.getByText("0.13")).toBeVisible();
  expect(spy.getByText("0.430")).toBeVisible();
  expect(attribution.getByRole("note")).toHaveTextContent("样本外未显著战胜基准");
});

it("offers real position entry and links when the portfolio is empty", async () => {
  const open = vi.fn();
  const requests = mount("/positions", <WritableContext.Provider value={true}><PositionsPage onUpdate={open} />
  </WritableContext.Provider>, {"workbench/positions": {items: []}});
  fireEvent.click(await screen.findByRole("button", {name: "录入真实持仓"}));
  expect(open).toHaveBeenCalledOnce();
  expect(screen.getByRole("link", {name: "查看模型推荐"})).toHaveAttribute("href", "/recommendations");
  expect(screen.getByRole("link", {name: "打开数据中心"})).toHaveAttribute("href", "/data-center");
  expect(requests).toEqual(["workbench/positions"]);
});
