import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import type { Schema } from "../src/api/client";
import PlansPage from "../src/pages/PlansPage";

const day = "2026-11-30";
const planned: Schema["TradePlanItem"] = {
  id: "8653d877-c888-4a96-acd0-fb18506c68df", symbol: "000001.SZ", name: "平安银行", asset_class: "cn_equity",
  side: "BUY", status: "checked", quantity: 100, rationale: "", estimated_cash_rmb: -682,
  reference_price: 6.82, created_at: day + "T09:30:00+08:00", updated_at: day + "T09:31:00+08:00", source: "manual",
};
const estimate: Schema["ExecutionGuardItem"] = {
  symbol: planned.symbol, side: "BUY", last_price: 6.82, prev_close: 6.8, open_gap_pct: 0, vwap_bias_pct: 0,
  intraday_vwap: 6.82, bid1: 6.81, ask1: 6.83, spread_bp: 29.33, tick_impact_bp: 14.66, limit_up_distance_pct: 9,
  guard_level: "LIMIT_OPTIMAL", advice_text: "参考 VWAP 与买卖一档挂限价单。",
  recommended_limit_low: 6.81, recommended_limit_high: 6.82,
};
const ticket: Schema["Ticket"] = {
  state: "PROXY_ORDER", code: planned.symbol, name: planned.name, asset: "stock", side: "sell",
  account: "E4M", role_tag: "is_locked_flagship", risk_label: "主力实盘策略", capital_rmb: 450000,
  as_of: day, opening_day: "2026-12-01", shares: 100, proxy_price_rmb: 6.82, provenance_mode: "post_hoc_catchup",
  signal_day: day, next_signal_day: null, m200_state: null, m200_deviation_pct: null,
  reason: null, target_weight_pct: null, estimated_cash_rmb: null,
};

afterEach(() => vi.unstubAllGlobals());

function mount(status: Schema["ExecutionGuardResponse"]["status"]) {
  const response: Schema["ExecutionGuardResponse"] = {
    status, is_intraday_estimate: true, market_http_requests: 0,
    items: status === "live" ? [estimate, {...estimate, side: "SELL",
      recommended_limit_low: 6.82, recommended_limit_high: 6.83}] : [],
  };
  vi.stubGlobal("fetch", vi.fn(async (request: Request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith("/plans")) return Response.json([planned]);
    if (path.endsWith("/execution-guard")) return Response.json(response);
    if (path.endsWith("/tickets/next-open")) return Response.json([ticket]);
    if (path.endsWith("/health")) return Response.json({api_read_only: false});
    return Response.json({}, {status: 404});
  }));
  const client = new QueryClient({defaultOptions: {queries: {retry: false}}});
  render(<QueryClientProvider client={client}><PlansPage /></QueryClientProvider>);
}

it("shows direction-specific guard badges and expands the estimated limit range", async () => {
  mount("live");
  const plan = within(await screen.findByRole("region", {name: "个人交易计划"}));
  const badge = await plan.findByText("贴价挂单");
  const disclosure = badge.closest("details");
  expect(disclosure).not.toHaveAttribute("open");
  await userEvent.click(badge);
  expect(disclosure).toHaveAttribute("open");
  expect(plan.getByText("当日 VWAP")).toBeVisible();
  expect(plan.getByText(/6\.81.*–.*6\.82/)).toBeVisible();
  const shadow = within(await screen.findByRole("region", {name: "E4M 代理指令"}));
  await userEvent.click(await shadow.findByText("贴价挂单"));
  expect(shadow.getByText(/6\.82.*–.*6\.83/)).toBeVisible();
});

it("renders a quiet market-closed badge without limit guidance", async () => {
  mount("market_closed");
  const plan = within(await screen.findByRole("region", {name: "个人交易计划"}));
  const shadow = within(await screen.findByRole("region", {name: "E4M 代理指令"}));
  expect(await plan.findByText("休市")).toBeVisible();
  expect(await shadow.findByText("休市")).toBeVisible();
  expect(screen.queryByText("建议限价")).toBeNull();
  expect(screen.queryByText("贴价挂单")).toBeNull();
});
