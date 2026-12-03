import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import App from "../src/App";
import type { Schema } from "../src/api/client";

vi.mock("../src/components/EChartBox", () => ({
  default: ({label}: {label: string}) => <div role="img" aria-label={label} />,
}));

const day = "2026-12-01";
const hardItems = ([
  {feed_key: "CU_WSR", label: "沪铜仓单", latest_value: 1200, unit: "吨", linked_holdings_hint: "铜加工与铜矿链"},
  {feed_key: "AL_WSR", label: "沪铝仓单", latest_value: 900, unit: "吨", linked_holdings_hint: "云铝 / 天山铝业"},
  {feed_key: "LH_WSR", label: "生猪仓单", latest_value: 0, unit: "张", linked_holdings_hint: "牧原股份"},
  {feed_key: "USDCNH", label: "离岸汇率", latest_value: 7.2345, linked_holdings_hint: "外资与出口链风向"},
  {feed_key: "SGE_GOLD", label: "上金所现货金", latest_value: 780, unit: "元/克", linked_holdings_hint: "黄金压舱柱"},
] satisfies Schema["HardDataCard"][]).map(item => ({...item, latest_date: day, chg_1d_pct: 1, chg_5d_pct: 2, chg_20d_pct: 3}));

function mount(ready: boolean) {
  const transport = vi.fn(async (request: Request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith("/health")) return Response.json({status: "ok", api_read_only: true, latest_session: day});
    if (path.endsWith("/hard-data")) return Response.json({status: ready ? "ok" : "unconfigured", items: ready ? hardItems : []});
    if (path.endsWith("/observers/csi800-lvv")) return Response.json(ready ? {
      status: "ok", real_capital_rmb: 0, as_of: day, last_rebalance_date: day, nav: 1.0234, cum_return_pct: 2.34,
      max_dd_pct: -1.20, e4m_cum_return_pct: 1.1, csi500_etf_cum_return_pct: .8,
      holdings: [{symbol: "600002.SH", selected_on: day, shares: 100, composite_score: .9, mf_big_net_20d: -.01}],
      nav_series: [{trade_date: day, nav: 1.0234, e4m_nav: 1.011, csi500_etf_nav: 1.008}],
      recent_rebalances: [{signal_date: "2026-11-30", trade_date: day, buys: ["600002.SH"], sells: []}],
    } : {status: "awaiting_first_snapshot", real_capital_rmb: 0});
    if (path.endsWith("/recommendations")) return Response.json({items: ready ? [
      {symbol: "002714.SZ", name: "牧原股份", extremes_radar: {zone: "oversold"}},
      {symbol: "600036.SH", name: "招商银行", extremes_radar: {zone: "overheated"}},
      {symbol: "600001.SH", name: "无极值", extremes_radar: {zone: "normal"}},
    ] : []});
    if (path.endsWith("/radar")) return Response.json({items: [], timing: [], quarantined: []});
    if (path.endsWith("/correlation")) return Response.json({codes: [], high_pairs: [], lookback: 120});
    return Response.json({});
  });
  vi.stubGlobal("fetch", transport);
  const client = new QueryClient({defaultOptions: {queries: {retry: false, staleTime: 60_000}}});
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={["/radar"]}><App /></MemoryRouter></QueryClientProvider>);
  return transport;
}

it("renders recommendations, five cards and the zero-capital comparison in their radar tabs", async () => {
  const transport = mount(true);
  await userEvent.click(await screen.findByText("模型持仓/推荐前 12 极值速览"));
  expect(await screen.findByText("超跌底部区")).toHaveAttribute("data-zone", "oversold");
  expect(screen.getByText("短线过热")).toHaveAttribute("data-zone", "overheated");
  expect(screen.queryByText("无极值")).not.toBeInTheDocument();
  expect(await screen.findByText("7.2345")).toBeVisible();
  expect(screen.getByText("0.00")).toBeVisible();
  expect(screen.getAllByRole("article")).toHaveLength(5);
  expect(screen.getAllByText("+3.00%")).toHaveLength(5);
  expect(screen.queryByText("中证 800 低波价值前瞻观察")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("button", {name: "中证 800 观察器"}));
  const title = await screen.findByText("中证 800 低波价值前瞻观察");
  expect(title.closest("details")).toHaveAttribute("open");
  expect(await screen.findByRole("img", {name: "CSI 800 虚拟净值与基准对比"})).toBeVisible();
  expect(screen.getByText("零实盘资金 · 只读观察")).toBeVisible();
  expect(within(screen.getByRole("region", {name: "虚拟持仓"})).getByText("600002.SH")).toBeVisible();
  expect(within(screen.getByRole("region", {name: "最近月度调仓"})).getByText("2026-11-30")).toBeVisible();
  expect(transport.mock.calls.every(([request]) => request.method === "GET")).toBe(true);
});

it("shows concise empty states without inventing quotes or a NAV", async () => {
  mount(false);
  expect(await screen.findByText("硬数据待同步。")).toBeVisible();
  await userEvent.click(screen.getByRole("button", {name: "中证 800 观察器"}));
  expect(await screen.findByText("等待首个前瞻快照。")).toBeVisible();
  expect(screen.queryByRole("img", {name: "CSI 800 虚拟净值与基准对比"})).not.toBeInTheDocument();
  expect(screen.queryByRole("region", {name: "虚拟持仓"})).not.toBeInTheDocument();
});
