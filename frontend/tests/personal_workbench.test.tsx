import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import App from "../src/App";
import type { Schema } from "../src/api/client";

vi.mock("../src/components/EChartBox", () => ({
  default: ({label}: {label: string}) => <div role="img" aria-label={label} />,
}));

type Position = Schema["WorkbenchPosition"];
type Plan = Schema["TradePlanItem"];
const date = "2026-11-24";
const stock: Position = {
  symbol: "601398.SH", name: "工商银行", asset_class: "cn_equity", direction: "LONG", industry_or_sector: "银行",
  quantity: 100, multiplier: 1, avg_cost: 0, cost_recorded: false, quote_source: "signed_close", market_value_rmb: 1000,
  last_price: 10, price_as_of: date, weight_of_total_pct: 10, unrealized_pnl_rmb: null, unrealized_pnl_pct: null,
  quant_score: 72.2, factor_tags: ["股息优势"], action_advice: "HOLD", action_label: "继续持有",
  model_status: "IN_MODEL_HOLDING",
};
const future: Position = {...stock, symbol: "IF2612.CFFEX", name: "沪深 300 期货", asset_class: "cn_future",
  exchange: "CFFEX", direction: "SHORT", quantity: 1, quote_source: "manual_reference", margin_rate_pct: 12,
  multiplier: 300, last_price: 4000, market_value_rmb: 1200000, model_status: "FUTURES_TRACKED",
};
const dimensions: Schema["FactorDimension"][] = ["低估分位", "股息优势", "独立低波", "均线趋势", "成交流动性"]
  .map((label, i) => ({key: String(i), label, status: "pass", score: 71 + i, raw_display: "已核验",
    universe_median_score: 50, portfolio_avg_score: 67, note: label}));
const initialPlan: Plan = {
  id: "5e4bc4c2-7366-4e60-bf93-00a03b552082", name: stock.name, symbol: stock.symbol, asset_class: stock.asset_class,
  created_at: date + "T12:00:00+08:00", updated_at: date + "T12:00:00+08:00", side: "BUY", quantity: 100,
  reference_price: 10, estimated_cash_rmb: -1000, rationale: "按模型计划", source: "manual", status: "pending",
};
const recommendation: Schema["ModelRecommendation"] = {
  ...stock, name: "招商银行", symbol: "600036.SH", asset_class: "cn_equity", group: "BUY_CORE", quant_score: 83,
  in_buffer: false, already_held: false,
  reasons: ["进入模型持仓。", "股息分位靠前。", "短期成交充足。"], dimensions,
  sizing: {based_on_equity_rmb: 10000, using_real_wallet: true, target_weight_pct: 20, suggested_quantity: 200,
    estimated_amount_rmb: 2000, cash_sufficient: true, post_trade_industry_weight_pct: 30},
  invalidation_rules: ["收盘跌破 MA60 时复核。"], risk_notes: [],
};
const mainModels = ["THREE_PILLAR_V3", "THREE_PILLAR_60_40", "E4M", "DEF50", "MACRO_GNB_SHARPE_INVVOL", "C3"];

beforeEach(() => {localStorage.clear();});

function mount(path: string, readOnly = false, overheat?: Schema["OverheatLockHint"] | null,
  extremes?: Schema["ExtremesRadarHint"] | null) {
  let position = {...stock};
  let plans = [{...initialPlan}];
  const seen: {path: string; method: string; guard: string | null; body: unknown}[] = [];
  const fetch = vi.fn(async (request: Request) => {
    const url = new URL(request.url);
    const p = url.pathname;
    const method = request.method;
    const body = method === "GET" ? undefined : await request.json();
    seen.push({path: p, method, guard: request.headers.get("x-shadow-ops"), body});
    const scope = url.searchParams.get("scope") ?? "all";
    const items = scope === "cn_future" ? [future] : scope === "cn_equity" ? [position] : [position, future];
    const kpi = {total_equity_rmb: scope === "cn_future" ? 50000 : 10000, stock_equity_rmb: 10000,
      stock_cash_rmb: 9000, futures_equity_rmb: 50000, futures_available_rmb: 35000, futures_margin_used_rmb: 15000,
      net_exposure_pct: 10, portfolio_quant_score: 72, risk_headline: "账户正常", risk_level: "healthy"};
    if (p === "/api/v1/health") return Response.json({status: "ok", api_read_only: readOnly, latest_session: date});
    if (p.endsWith("/workbench/overview")) return Response.json({scope, as_of: date, kpi, top_alerts: [],
      sessions: [], pending_plans_count: plans.length, equity_history: [],
      futures_adapter_mode: "manual_reference"});
    if (p.endsWith("/workbench/positions")) return Response.json({scope, kpi, items, snapshot_day: date,
      has_stock_snapshot: true, has_futures_snapshot: true});
    if (p.endsWith("/analysis")) return Response.json({position, verdict_headline: "银行股继续持有",
      verdict_level: "positive", dimensions, invalidation_rules: ["跌破 MA60 时复核"], alternatives: [
        {symbol: "600036.SH", name: "招商银行", key_reason: "股息优势", dimensions},
      ], overheat_lock_hint: overheat, extremes_radar: extremes});
    if (p.endsWith("/workbench/positions/what-if")) return Response.json({symbol: stock.symbol, current_quantity: 100,
      suggested_quantity: 200, suggested_plan_side: "BUY", suggested_plan_quantity: 100,
      before_position_weight_pct: 10, after_position_weight_pct: 20, estimated_cash_release_rmb: -1000});
    if (p.endsWith("/cost")) {
      position = {...position, avg_cost: body.avg_cost, cost_recorded: body.avg_cost > 0};
      return Response.json({status: "saved", day: date});
    }
    if (p.endsWith("/workbench/futures/snapshot") || p.endsWith("/wallet/snapshot")) return Response.json({status: "saved", day: date});
    if (p.endsWith("/recommendations")) return Response.json({scope, as_of: date, using_real_wallet: true,
      items: scope === "cn_future" ? [] : [recommendation]});
    if (p.endsWith("/paper/models")) return Response.json({default_comparison_models: mainModels,
      items: [...mainModels].reverse().map(key => ({key, name: key, available: true, latest_signal_day: date,
        target_positions: key === "THREE_PILLAR_V3"
          ? [{code: "511010.SH", name: "国债 ETF", asset_class: "etf", target_weight_pct: 18}] : []}))});
    if (p.endsWith("/market/universe")) return Response.json({as_of: date, pool_size: 1, industries: ["银行"], items: [
      {code: stock.symbol, name: stock.name, industry: "银行", status: "open", held_in: ["DEF50", "V5"], ch4_rank: 14},
    ]});
    if (p.endsWith("/tickets/next-open")) return Response.json([]);
    if (p.endsWith("/workbench/plans")) {
      if (method === "POST") {
        plans = [...plans, {...initialPlan, ...body}];
        return Response.json(plans.at(-1), {status: 201});
      }
      return Response.json(scope === "cn_future" ? [] : plans);
    }
    if (p.endsWith("/execute")) {
      const settled = {...plans[0], status: "executed" as const, executed_price: body.executed_price, executed_quantity: 100};
      plans = [settled];
      position = {...position, quantity: position.quantity + 100, avg_cost: body.executed_price, cost_recorded: true};
      return Response.json(settled);
    }
    return Response.json({code: "missing"}, {status: 404});
  });
  vi.stubGlobal("fetch", fetch);
  const client = new QueryClient({defaultOptions: {queries: {retry: false, staleTime: 60_000}}});
  const ui = render(<QueryClientProvider client={client}>
    <MemoryRouter initialEntries={[path]}><App /></MemoryRouter>
  </QueryClientProvider>);
  return {seen, ui};
}

it("keeps research capital out of the top bar and persists the selected asset scope", async () => {
  const {ui} = mount("/positions");
  expect(await screen.findByText("601398.SH")).toBeVisible();
  expect(screen.queryByRole("button", {name: "¥200 万"})).not.toBeInTheDocument();
  const switcher = screen.getByRole("group", {name: "资产域"});
  await userEvent.click(within(switcher).getByRole("button", {name: "国内期货"}));
  expect(await screen.findByText("IF2612.CFFEX")).toBeVisible();
  expect(screen.queryByText("601398.SH")).not.toBeInTheDocument();
  expect(localStorage.getItem("workbench-asset-scope")).toBe("cn_future");
  ui.unmount();
  mount("/positions");
  expect(await screen.findByRole("button", {name: "国内期货", pressed: true})).toBeVisible();
  expect(await screen.findByText("IF2612.CFFEX")).toBeVisible();
});

it("patches an unrecorded cost inline and refreshes the visible holding", async () => {
  localStorage.setItem("workbench-asset-scope", "cn_equity");
  const {seen} = mount("/positions");
  await userEvent.click(await screen.findByRole("button", {name: "未录成本"}));
  await userEvent.type(screen.getByRole("spinbutton", {name: "平均成本 601398.SH"}), "6.25");
  await userEvent.click(screen.getByRole("button", {name: "保存成本"}));
  expect(await screen.findByRole("button", {name: "修改成本 601398.SH"})).toHaveTextContent("6.25");
  expect(seen).toContainEqual({path: "/api/v1/workbench/positions/601398.SH/cost", method: "PATCH",
    guard: "1", body: {avg_cost: 6.25, direction: "LONG"}});
});

it("opens the analysis drawer, compares dimensions, simulates weight and saves the What-If plan", async () => {
  const {seen} = mount("/positions");
  const trigger = await screen.findByRole("button", {name: /查看持仓透视 601398/});
  await userEvent.click(trigger);
  const drawer = screen.getByRole("dialog", {name: "持仓量化透视"});
  expect(await within(drawer).findByText("银行股继续持有")).toBeVisible();
  expect(within(drawer).queryByRole("region", {name: "短期过热锁利提醒"})).not.toBeInTheDocument();
  expect(within(drawer).getByRole("region", {name: "替代标的五维对比"})).toBeVisible();
  fireEvent.change(within(drawer).getByRole("slider", {name: "目标仓位"}), {target: {value: "20"}});
  expect(await within(drawer).findByText("100 → 200")).toBeVisible();
  await userEvent.click(within(drawer).getByRole("button", {name: "加入交易计划"}));
  await within(drawer).findByRole("link", {name: "交易计划"});
  expect(seen).toContainEqual(expect.objectContaining({path: "/api/v1/workbench/positions/what-if",
    guard: null, body: {symbol: stock.symbol, direction: "LONG", target_weight_pct: 20}}));
  expect(seen).toContainEqual(expect.objectContaining({guard: "1", body: expect.objectContaining({source: "what_if", quantity: 100})}));
  await userEvent.keyboard("{Escape}");
  expect(drawer).not.toBeInTheDocument();
  expect(trigger).toHaveFocus();
});

it("shows the signed overheat hint and reference price without requesting a write", async () => {
  const {seen} = mount("/positions", true, {
    level: "overheated", label: "短期过热", as_of: date, bias_20d_pct: 8.48, rsi_14: 71.23,
    ret_10d_pct: 10.3, ma10_trailing_price: 9.52, bias_threshold_pct: 8, rsi_threshold: 70,
    headline: "复核既定锁利纪律。", boundary_note: "基于已签发日线收盘价。",
  });
  await userEvent.click(await screen.findByRole("button", {name: /查看持仓透视 601398/}));
  const hint = await screen.findByRole("region", {name: "短期过热锁利提醒"});
  expect(within(hint).getByText("短期过热")).toBeVisible();
  expect(within(hint).getByText("8.48% / 8.00% 阈值")).toBeVisible();
  expect(within(hint).getByText("71.2 / ≥70 阈值")).toBeVisible();
  expect(within(hint).getByText("¥9.52")).toBeVisible();
  expect(within(hint).getByText(date)).toHaveAttribute("datetime", date);
  expect(within(hint).queryByRole("button")).not.toBeInTheDocument();
  expect(seen.every(r => r.method === "GET")).toBe(true);
});

it("prefers the signed dual-sided radar when both contracts are present", async () => {
  mount("/positions", true, {level: "normal", label: "短线常态", headline: "旧提示", boundary_note: "旧边界",
    bias_threshold_pct: 8, rsi_threshold: 70}, {
    zone: "oversold_strict", side: "bottom", label: "深度超跌底", as_of: date, bias_20d_pct: -8.5, rsi_14: 31.2,
    ret_10d_pct: -12, ma10_trailing_price: 7.6, top_bias_threshold_pct: 8, top_rsi_threshold: 70,
    bottom_bias_threshold_pct: -6, bottom_rsi_threshold: 35, strict_bottom_bias_pct: -8, strict_bottom_rsi: 32,
    headline: "观察后续企稳。", boundary_note: "强趋势底仓以 MA10 作右侧保护。",
  });
  await userEvent.click(await screen.findByRole("button", {name: /查看持仓透视 601398/}));
  const hint = await screen.findByRole("region", {name: "顶底极值双侧雷达"});
  expect(within(hint).getByText("深度超跌底")).toHaveAttribute("data-zone", "oversold_strict");
  expect(within(hint).getByText("-8.50% · ≥+8% / ≤-6%")).toBeVisible();
  expect(within(hint).getByText("31.2 · ≥70 / ≤35")).toBeVisible();
  expect(within(hint).getByText("¥7.60")).toBeVisible();
  expect(screen.queryByText("旧提示")).not.toBeInTheDocument();
});

it("shows model reasons and three-way factors, adds a recommendation and toggles research columns", async () => {
  const {seen} = mount("/recommendations");
  const queue = await screen.findByRole("navigation", {name: "推荐队列"});
  expect(within(queue).getByText("按 E4M 低估高息模型入选 · 右侧为五维综合分")).toBeVisible();
  expect(screen.getByText("股息分位靠前。")).toBeVisible();
  expect(screen.getByText("池中位数")).toBeVisible();
  expect(screen.getByText("2 手 · 200 股")).toBeVisible();
  await userEvent.click(screen.getByRole("button", {name: "加入交易计划"}));
  await waitFor(() => expect(seen).toContainEqual(expect.objectContaining({guard: "1",
    body: expect.objectContaining({symbol: "600036.SH", quantity: 200, source: "model_signal"})})));
  await userEvent.click(screen.getByRole("button", {name: "全市场矩阵"}));
  const matrix = await screen.findByRole("region", {name: "个股因子矩阵"});
  expect(within(matrix).queryByText("CH-4 排名")).not.toBeInTheDocument();
  expect(within(matrix).queryByText("DEF50 / V5")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("checkbox", {name: "显示研究列"}));
  expect(within(matrix).getByText("CH-4 排名")).toBeVisible();
  expect(within(matrix).getByText("DEF50 / V5")).toBeVisible();
});

it("shows the six primary models and switches to each model's own targets", async () => {
  mount("/recommendations");
  const picker = within(await screen.findByRole("group", {name: "主模型"}));
  expect(picker.getAllByRole("button").map(button => button.textContent)).toEqual(mainModels);
  await userEvent.click(picker.getByRole("button", {name: "THREE_PILLAR_V3"}));
  expect(within(screen.getByRole("region", {name: "模型目标持仓"})).getByText(/国债 ETF/)).toBeVisible();
  expect(screen.queryByRole("navigation", {name: "推荐队列"})).toBeNull();
  await userEvent.click(picker.getByRole("button", {name: "E4M"}));
  expect(await screen.findByRole("navigation", {name: "推荐队列"})).toBeVisible();
});

it("records a fill and reloads the synchronized position quantity through normal navigation", async () => {
  const {seen} = mount("/plans");
  const table = await screen.findByRole("region", {name: "个人交易计划"});
  await userEvent.type(within(table).getByRole("spinbutton", {name: "成交价 601398.SH"}), "9.25");
  await userEvent.click(within(table).getByRole("button", {name: "标记已成交并同步持仓"}));
  expect(await within(table).findByText("已成交")).toBeVisible();
  expect(seen).toContainEqual({path: "/api/v1/workbench/plans/" + initialPlan.id + "/execute", method: "POST",
    guard: "1", body: {executed_price: 9.25, sync_to_wallet: true}});
  await userEvent.click(screen.getByRole("link", {name: "我的持仓"}));
  expect(await screen.findByText("200 股")).toBeVisible();
});

it("uses the snapshot tabs and submits the existing futures rows through the write guard", async () => {
  const {seen} = mount("/");
  await waitFor(() => expect(screen.getByRole("button", {name: "更新持仓"})).toBeEnabled());
  await userEvent.click(screen.getByRole("button", {name: "更新持仓"}));
  const modal = await screen.findByRole("dialog", {name: "更新持仓"});
  expect(await within(modal).findByLabelText("股票可用现金")).toHaveValue(9000);
  await userEvent.click(within(modal).getByRole("button", {name: "国内期货"}));
  expect(await within(modal).findByLabelText("期货可用资金")).toHaveValue(35000);
  await userEvent.click(within(modal).getByRole("button", {name: "保存持仓快照"}));
  await waitFor(() => expect(modal).not.toBeInTheDocument());
  expect(seen).toContainEqual(expect.objectContaining({path: "/api/v1/workbench/futures/snapshot", guard: "1",
    body: expect.objectContaining({positions: [expect.objectContaining({symbol: future.symbol, direction: "SHORT"})]})}));
});

it("disables write buttons in read-only mode while keeping the analysis available", async () => {
  mount("/positions", true);
  expect(await screen.findByRole("button", {name: "更新持仓"})).toBeDisabled();
  const positionTable = await screen.findByRole("region", {name: "个人持仓"});
  expect(within(positionTable).getAllByRole("button", {name: "未录成本"}).every((b) => b.hasAttribute("disabled"))).toBe(true);
  await userEvent.click(screen.getByRole("button", {name: /查看持仓透视 601398/}));
  expect(await screen.findByText("银行股继续持有")).toBeVisible();
  await userEvent.click(screen.getByRole("link", {name: "模型推荐"}));
  expect(await screen.findByRole("button", {name: "加入交易计划"})).toBeDisabled();
  await userEvent.click(screen.getByRole("link", {name: "交易计划"}));
  expect(await screen.findByRole("button", {name: "标记已成交并同步持仓"})).toBeDisabled();
  expect(screen.getByRole("button", {name: "核对"})).toBeDisabled();
});
