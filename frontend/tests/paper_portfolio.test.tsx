import {QueryClient, QueryClientProvider} from "@tanstack/react-query";
import {render, screen, waitFor, within} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import {expect, it, vi} from "vitest";
import PaperPortfolioPage from "../src/pages/PaperPortfolioPage";
import {WritableContext} from "../src/state";

vi.mock("../src/components/EChartBox", () => ({
  default: ({label, option}: {label: string; option: unknown}) =>
    <div role="img" aria-label={label} data-option={JSON.stringify(option)} />,
}));

const day = "2026-12-04";
const model = {key: "THREE_PILLAR_V3", name: "三柱 V3", available: true, history_start_day: "2026-11-27",
  history_end_day: day, latest_signal_day: day, target_positions: [], anchors: {}, recommended: true};
const one = {id: "p1", name: "三柱试跑", model_key: model.key, initial_cash_cents: 45000000, nav_cents: 45000000,
  total_return_pct: 0, max_drawdown_pct: 0, cash_cents: 45000000, status: "active", pending_rebalance: true};
const two = {...one, id: "p2", name: "主力试跑", model_key: "E4M"};
const suiteKeys = ["THREE_PILLAR_V3", "THREE_PILLAR_60_40", "E4M", "DEF50", "MACRO_GNB_SHARPE_INVVOL", "C3"];
const leg = {code: "600001.SH", name: "样本", asset_class: "stock", side: "BUY", shares: 100, price_ticks: 1001,
  reference_price_ticks: 1000, gross_cents: 100100, commission_cents: 500, stamp_cents: 0,
  transfer_fee_cents: 1, slippage_cents: 100};
const plan = {preview_token: "plan", trade_day: day, signal_day: "2026-12-03", diff_legs: [leg], blockers: [],
  estimated_cash_after_cents: 44899499, estimated_idle_cash_pct: 99, total_fee_cents: 501, total_slippage_cents: 100};

function mount(writable: boolean, suite?: "empty" | "ready" | "duplicate", previewPlan: typeof plan = plan,
               valuation?: "stale" | "unpriceable") {
  const writes: {method: string; path: string; body: unknown}[] = [];
  const defaults = suiteKeys.map((key, index) => ({...one, id: "default-" + index, name: "默认对比 · " + key,
    model_key: key, is_default_suite: true}));
  const portfolios = suite === "ready" ? [...defaults].reverse() : suite === "empty" ? [] :
    suite === "duplicate" ? [{...one, id: "same-id-" + one.id}, {...two, id: "same-id-" + two.id, name: one.name}]
      : [{...one}, {...two}];
  vi.stubGlobal("fetch", vi.fn(async (request: Request) => {
    const url = new URL(request.url);
    const path = url.pathname;
    if (request.method !== "GET") {
      expect(request.headers.get("X-Shadow-Ops")).toBe("1");
      const body = request.body ? await request.json() : null;
      writes.push({method: request.method, path, body});
      if (request.method === "PATCH") portfolios[0].status = body.status;
      if (request.method === "DELETE") portfolios.shift();
      if (path.endsWith("/bootstrap-default")) {
        portfolios.push(...[...defaults].reverse());
        return Response.json({created_count: 6, existing_count: 0, skipped_count: 0, start_day: "2026-12-01",
          items: defaults.map(p => ({model_key: p.model_key, portfolio_id: p.id, status: "created", reason: null}))});
      }
    }
    if (path.endsWith("/models")) return Response.json({
      default_comparison_models: suiteKeys,
      items: suite && suite !== "duplicate" ? suiteKeys.map(key => ({...model, key, name: key, in_default_comparison: true}))
        : [{...model, in_default_comparison: true}, {...model, key: "E4M", name: "E4M 主力", in_default_comparison: true}],
    });
    if (path.endsWith("/portfolios") && request.method === "GET") return Response.json(portfolios.map((p, i) =>
      i || !valuation ? p : {...p, valuation_status: valuation, ...(valuation === "unpriceable" && {
        nav_cents: null, total_return_pct: null, max_drawdown_pct: null,
      })}));
    if (path.endsWith("/analytics")) return Response.json({portfolio: one, positions: [], curve: [],
      metrics: {}, fifo: {}, tracking: {}, assets: {}, industries: {}, monthly: [], top: [], bottom: []});
    if (path.endsWith("/compare")) {
      const items = (url.searchParams.get("ids") ?? "").split(",")
        .map(id => portfolios.find(p => p.id === id)).filter(p => p !== undefined);
      return Response.json({align: url.searchParams.get("align"), common_start_day: day, common_end_day: day,
        items: items.map(portfolio => ({portfolio, metrics: {calmar: defaults.findIndex(p => p.id === portfolio.id)},
          curve: [{day, nav_norm: 1, drawdown_pct: 0, benchmark_nav_norm: 1},
            ...(suite === "duplicate" && portfolio.id.endsWith(two.id)
              ? [{day: "2026-12-07", nav_norm: 1.1, drawdown_pct: 0, benchmark_nav_norm: 1.05}] : [])],
          official_gap_bp: 0}))});
    }
    if (path.endsWith("/rebalance-preview") || path.endsWith("/rebalance")) return Response.json(previewPlan);
    if (path.endsWith("/sync")) return Response.json({nav_days_written: 1, fills_written: 0, skipped: {}});
    return Response.json({portfolio: one});
  }));
  const queryClient = new QueryClient({defaultOptions: {queries: {retry: false}}});
  render(<QueryClientProvider client={queryClient}><WritableContext.Provider value={writable}>
    <PaperPortfolioPage />
  </WritableContext.Provider></QueryClientProvider>);
  return writes;
}

it("creates a model portfolio, confirms an overridden trade, compares and manages portfolios", async () => {
  const writes = mount(true);
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", {name: "新建模拟仓位"}));
  const dialog = within(screen.getByRole("dialog"));
  await user.type(dialog.getByLabelText("仓位名称"), "回溯仓");
  await user.selectOptions(dialog.getByLabelText("绑定模型"), "E4M");
  await user.click(dialog.getByRole("button", {name: "30 万"}));
  await user.click(dialog.getByRole("button", {name: "创建仓位"}));
  await waitFor(() => expect(writes.some(w => w.path.endsWith("/portfolios") &&
    (w.body as {model_key: string}).model_key === "E4M")).toBe(true));

  await user.click(await screen.findByRole("button", {name: "生成调仓预览"}));
  await user.type(await screen.findByLabelText("600001.SH 成交价"), "10.05");
  expect(screen.getByRole("button", {name: "确认执行调仓"})).toBeDisabled();
  await user.click(screen.getByRole("button", {name: "按覆写价重算预览"}));
  await waitFor(() => expect(screen.getByRole("button", {name: "确认执行调仓"})).toBeEnabled());
  await user.click(screen.getByRole("button", {name: "确认执行调仓"}));
  await waitFor(() => expect(writes.find(w => w.path.endsWith("/rebalance"))?.body)
    .toMatchObject({price_overrides: {"600001.SH": 10.05}, preview_token: "plan"}));
  await user.click(screen.getByRole("checkbox", {name: "三柱试跑 参与 PK"}));
  await user.click(screen.getByRole("checkbox", {name: "主力试跑 参与 PK"}));
  expect(await screen.findByRole("img", {name: "多仓归一净值"})).toBeVisible();
  expect(screen.getByRole("img", {name: "多仓动态回撤"})).toBeVisible();
  expect(screen.getByRole("table", {name: "量化能力对比"})).toBeVisible();

  await user.click(screen.getByRole("button", {name: "三柱试跑 仓位操作"}));
  await user.click(screen.getByRole("button", {name: "归档"}));
  await waitFor(() => expect(writes.find(w => w.method === "PATCH")?.body).toEqual({status: "archived"}));
  await user.click(screen.getByRole("button", {name: "全部"}));
  await user.click(screen.getByRole("button", {name: "三柱试跑 仓位操作"}));
  await user.click(screen.getByRole("button", {name: "删除仓位"}));
  await user.click(within(screen.getByRole("dialog")).getByRole("button", {name: "确认删除"}));
  await waitFor(() => expect(writes.some(w => w.method === "DELETE")).toBe(true));
}, 15000);

it("confirms an unchanged target with no blockers", async () => {
  const writes = mount(true, undefined, {...plan, diff_legs: []});
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", {name: "生成调仓预览"}));
  await user.click(await screen.findByRole("button", {name: "确认无需调仓"}));
  await waitFor(() => expect(writes.find(w => w.path.endsWith("/rebalance"))?.body)
    .toMatchObject({preview_token: "plan"}));
});

it("clears the preview on date change and immediate sync", async () => {
  mount(true);
  const user = userEvent.setup();
  const button = await screen.findByRole("button", {name: "生成调仓预览"});
  await user.click(button);
  expect(await screen.findByRole("heading", {name: "调仓预览"})).toBeVisible();
  await user.type(screen.getByLabelText("指定成交日（可选）"), "2026-12-03");
  expect(screen.queryByRole("heading", {name: "调仓预览"})).toBeNull();
  await user.click(button);
  expect(await screen.findByRole("heading", {name: "调仓预览"})).toBeVisible();
  await user.click(screen.getByRole("button", {name: "立即同步盯市"}));
  expect(screen.queryByRole("heading", {name: "调仓预览"})).toBeNull();
});

it("gives same-name portfolios distinct legends and keeps the longest inception benchmark", async () => {
  mount(true, "duplicate");
  const user = userEvent.setup();
  const [first, second] = await screen.findAllByRole("checkbox", {name: "三柱试跑 参与 PK"});
  await user.click(first);
  await user.click(second);
  await user.click(await screen.findByRole("button", {name: "各自建仓日归一"}));
  await waitFor(() => {
    const chart = screen.getByRole("img", {name: "多仓归一净值"});
    const {series} = JSON.parse(chart.getAttribute("data-option") ?? "{}");
    expect(new Set(series.slice(0, 2).map((line: {name: string}) => line.name)).size).toBe(2);
    expect(series[2].data).toEqual([[1, 1], [2, 1.05]]);
  });
});

it("keeps portfolio writes disabled in read-only mode", async () => {
  mount(false);
  expect(await screen.findByRole("button", {name: "新建模拟仓位"})).toBeDisabled();
  expect(screen.getByRole("button", {name: "立即同步盯市"})).toBeDisabled();
  expect(await screen.findByRole("button", {name: "生成调仓预览"})).toBeDisabled();
});

it("initializes the default suite and selects all six portfolios for PK", async () => {
  const writes = mount(true, "empty");
  const user = userEvent.setup();
  const actions = await screen.findAllByRole("button", {name: /一键初始化 6 模型默认对比库/});
  expect(actions).toHaveLength(2);
  expect(screen.getByText("暂无活跃模拟仓位")).toBeVisible();
  expect(within(screen.getByRole("group", {name: "主模型"})).getAllByRole("button")).toHaveLength(6);
  expect(screen.queryByRole("alert")).toBeNull();
  await user.click(actions[0]);
  const dialog = within(screen.getByRole("dialog"));
  expect(dialog.getByLabelText("每仓初始资金（元）")).toHaveValue(450000);
  expect(dialog.getByLabelText("每日自动跟随信号调仓")).toBeChecked();
  await user.click(dialog.getByRole("button", {name: "确认初始化"}));
  await waitFor(() => expect(writes.find(w => w.path.endsWith("/bootstrap-default"))?.body)
    .toMatchObject({initial_cash_rmb: 450000, start_mode: "backfill", auto_rebalance: true, slippage_mode: "l3_2bp"}));
  expect(await screen.findByRole("img", {name: "多仓归一净值"})).toBeVisible();
  expect(screen.getByRole("img", {name: "多仓动态回撤"})).toBeVisible();
  const table = within(screen.getByRole("table", {name: "量化能力对比"}));
  expect(table.getAllByRole("columnheader").slice(1).map(header => header.textContent))
    .toEqual(suiteKeys.map(key => "默认对比 · " + key));
  expect(screen.getAllByRole("checkbox")).toHaveLength(6);
  for (const box of screen.getAllByRole("checkbox")) expect(box).toBeChecked();
  expect(screen.getByText(/创建 6 仓/)).toBeVisible();

  await user.selectOptions(screen.getByLabelText("对比表排序"), "calmar");
  expect(table.getAllByRole("columnheader")[1]).toHaveTextContent("默认对比 · C3");
  await user.click(screen.getByRole("button", {name: "清空选择"}));
  expect(screen.queryByRole("table", {name: "量化能力对比"})).toBeNull();
  await user.click(screen.getByRole("button", {name: "默认 6 模型 PK"}));
  expect(await screen.findByRole("table", {name: "量化能力对比"})).toBeVisible();
}, 15000);

it("automatically compares an existing default suite in read-only mode", async () => {
  const writes = mount(false, "ready");
  const button = await screen.findByRole("button", {name: /一键初始化 6 模型默认对比库/});
  expect(button).toBeDisabled();
  expect(await screen.findByRole("img", {name: "多仓归一净值"})).toBeVisible();
  expect(screen.getAllByRole("checkbox")).toHaveLength(6);
  for (const box of screen.getAllByRole("checkbox")) expect(box).toBeChecked();
  expect(writes).toEqual([]);
});

it.each([
  ["unpriceable", "持仓缺价，净值待补", "—"],
  ["stale", "沿用旧价暂估", "¥450,000.00"],
] as const)("distinguishes %s holdings from cash on the portfolio card", async (state, status, nav) => {
  mount(true, undefined, plan, state);
  const badge = await screen.findByText(status);
  const card = within(badge.closest("article")!);
  expect(card.getByText("最新净值").nextElementSibling).toHaveTextContent(nav);
  expect(card.getByText("最大回撤").nextElementSibling).toHaveTextContent(state === "unpriceable" ? "—" : "0.00%");
});
