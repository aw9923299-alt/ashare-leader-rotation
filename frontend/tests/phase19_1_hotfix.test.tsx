import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, expect, it, vi } from "vitest";
import App from "../src/App";
import type { Schema } from "../src/api/client";

vi.mock("../src/components/EChartBox", () => ({
  default: ({label}: {label: string}) => <div role="img" aria-label={label} />,
}));

const day = "2026-11-24";
const holding = (symbol: string, name: string): Schema["WorkbenchPosition"] => ({
  symbol, name, asset_class: "cn_equity", direction: "LONG", industry_or_sector: "测试行业",
  quantity: 100, multiplier: 1, avg_cost: 30, cost_recorded: true, quote_source: "signed_close",
  last_price: 32, price_as_of: day, market_value_rmb: 3200, weight_of_total_pct: 12,
  action_advice: "HOLD", action_label: "继续持有", model_status: "IN_MODEL_HOLDING",
});
const pigs = holding("002714.SZ", "牧原股份");
const aluminum = holding("000807.SZ", "云铝股份");

function hint(zone: Schema["ExtremesRadarHint"]["zone"], label: string): Schema["ExtremesRadarHint"] {
  const bottom = ["oversold", "oversold_strict", "cooling"].includes(zone);
  const side = zone === "normal" ? "neutral" : zone === "unavailable" ? "unavailable" : bottom ? "bottom" : "top";
  return {zone, label, side, as_of: day, bias_20d_pct: bottom ? -8.5 : 9.5,
    rsi_14: bottom ? 31.2 : 75.2, ret_10d_pct: bottom ? -12 : 12, ma10_trailing_price: bottom ? 7.6 : 36.25,
    top_bias_threshold_pct: 8, top_rsi_threshold: 70, bottom_bias_threshold_pct: -6, bottom_rsi_threshold: 35,
    strict_bottom_bias_pct: -8, strict_bottom_rsi: 32, headline: label, boundary_note: "按 MA10 管理趋势风险。"};
}
const hogHint = hint("overheated", "过热锁利窗口");
const aluminumHint = hint("oversold_strict", "深度超跌底");
const recommendationHints: [Schema["WorkbenchPosition"], Schema["ExtremesRadarHint"]][] = [
  [holding("600000.SH", "常态标的"), hint("normal", "短线常态")],
  [pigs, hogHint],
  [aluminum, aluminumHint],
  [holding("600001.SH", "升温样本"), hint("warming", "动能升温")],
  [holding("600002.SH", "偏冷样本"), hint("cooling", "短线偏冷")],
  [holding("600003.SH", "超跌样本"), hint("oversold", "超跌底部区")],
  [holding("600004.SH", "样本不足标的"), hint("unavailable", "样本不足")],
];
const recommendations: Schema["ModelRecommendation"][] = recommendationHints.map(([model, radar]) => ({
  ...model, extremes_radar: radar, group: "BUY_CORE",
  in_buffer: false, already_held: false, quant_score: 75, reasons: ["本地因子样本"], dimensions: [],
  sizing: {based_on_equity_rmb: 10000, using_real_wallet: true, target_weight_pct: 20, suggested_quantity: 100,
    estimated_amount_rmb: 3200, cash_sufficient: true},
  invalidation_rules: [], risk_notes: [],
}));
const universe: Schema["StockRow"][] = Array.from({length: 132}, (_, i) => ({
  code: `${600000 + i}.SH`, name: `分页标的 ${i + 1}`, industry: i < 115 ? "银行" : "农牧",
  close: i + 1, change_pct: null, pe_ttm: null, dv_ttm: null, valuediv_rank: null, valuediv_score: null,
  ivol_60d: null, neg_max_20d: null, ch4_rank: null, amount_20d_avg_rmb: null, status: "open", held_in: [], in_buffer: false,
}));
const hardData: Schema["HardDataCard"][] = [
  {feed_key: "AL_WSR", label: "沪铝仓单", linked_holdings_hint: "铝业"},
  {feed_key: "LH_WSR", label: "生猪仓单", linked_holdings_hint: "生猪"},
  {feed_key: "SGE_GOLD", label: "上金所现货金", linked_holdings_hint: "黄金"},
];

beforeEach(() => {localStorage.clear();});

function mount(path: string, holdings = [pigs, aluminum]) {
  const transport = vi.fn(async (request: Request) => {
    const url = new URL(request.url);
    const route = url.pathname;
    const params = url.searchParams;
    expect(url.origin).toBe(window.location.origin);
    expect(request.method).toBe("GET");
    if (route.endsWith("/health")) return Response.json({status: "ok", api_read_only: true, latest_session: day});
    if (route.endsWith("/workbench/overview")) return Response.json({as_of: day, sessions: []});
    if (route.endsWith("/workbench/positions")) return Response.json({
      as_of: day, snapshot_day: day, items: params.get("scope") === "cn_future" ? [] : holdings,
    });
    if (route.endsWith("/analysis")) {
      const pos = holdings.find(row => route.endsWith(`/${row.symbol}/analysis`));
      expect(pos).toBeTruthy();
      return Response.json({position: pos, verdict_headline: "复核仓位与趋势", verdict_level: "positive",
        dimensions: [], invalidation_rules: [], alternatives: [], overheat_lock_hint: {
          label: "旧版提示", headline: "旧版提示", boundary_note: "旧版边界", level: "normal",
        }, extremes_radar: pos?.symbol === pigs.symbol ? hogHint : aluminumHint});
    }
    if (route.endsWith("/market/universe")) {
      const presetRows = params.get("preset") === "valuediv50" ? universe.slice(0, 50) : universe;
      return Response.json({as_of: day, basic_as_of: day, pool_size: universe.length, industries: ["银行", "农牧"],
        items: presetRows.filter(row => (!params.get("industry") || row.industry === params.get("industry")) &&
          (!params.get("q") || row.name.includes(params.get("q")!)))});
    }
    if (route.endsWith("/recommendations")) return Response.json({items: recommendations});
    if (route.endsWith("/hard-data")) return Response.json({status: "unconfigured", items: hardData});
    if (route.endsWith("/observers/csi800-lvv")) return Response.json({status: "awaiting_first_snapshot", real_capital_rmb: 0});
    if (route.endsWith("/market/radar")) return Response.json({items: [], quarantined: [],
      timing: [{code: "000300.SH", as_of: day, state: "strong"}]});
    if (route.endsWith("/market/correlation")) return Response.json({codes: [], high_pairs: [], lookback: 120});
    if (route.endsWith("/market/kline/510300.SH")) return Response.json({as_of: day, price_as_of: day,
      instrument: {name: "沪深 300 ETF", held_in: []}, fills: [], events: [],
      bars: [{day, open: 4.1, close: 4.2, low: 4.0, high: 4.3, vol: 100}]});
    if (route.includes("/market/kline/")) return Response.json({message: "404 证券未覆盖"}, {status: 404});
    return Response.json({});
  });
  vi.stubGlobal("fetch", transport);
  const client = new QueryClient({defaultOptions: {queries: {retry: false, staleTime: 60_000}}});
  render(<QueryClientProvider client={client}><MemoryRouter initialEntries={[path]}><App /></MemoryRouter></QueryClientProvider>);
  return transport;
}

it("paginates 50 by default and resets the page for sort, size, industry, search and preset", async () => {
  const user = userEvent.setup();
  mount("/universe");
  const table = await screen.findByRole("table");
  const pagination = screen.getByRole("navigation", {name: "股票池分页"});
  const next = within(pagination).getByRole("button", {name: "下一页"});
  const previous = within(pagination).getByRole("button", {name: "上一页"});
  expect(within(table).getAllByRole("row")).toHaveLength(51);
  expect(within(pagination).getByText("第 1 / 3 页 · 共 132 只")).toBeVisible();
  expect(previous).toBeDisabled();
  await user.click(next);
  expect(within(table).getByText("分页标的 51")).toBeVisible();
  await user.click(within(table).getByRole("button", {name: "最新价"}));
  expect(within(pagination).getByText("第 1 / 3 页 · 共 132 只")).toBeVisible();
  await user.click(next);
  await user.selectOptions(screen.getByRole("combobox", {name: "每页显示"}), "30");
  expect(within(table).getAllByRole("row")).toHaveLength(31);
  expect(within(pagination).getByText("第 1 / 5 页 · 共 132 只")).toBeVisible();
  await user.click(next);
  await user.click(previous);
  expect(previous).toBeDisabled();
  await user.click(next);
  await user.selectOptions(screen.getByRole("combobox", {name: "行业"}), "银行");
  expect(await screen.findByText("第 1 / 4 页 · 共 115 只")).toBeVisible();
  await user.click(screen.getByRole("button", {name: "下一页"}));
  await user.type(screen.getByRole("searchbox"), "分页标的");
  expect(await screen.findByText("第 1 / 4 页 · 共 115 只")).toBeVisible();
  await user.click(screen.getByRole("button", {name: "下一页"}));
  await user.selectOptions(screen.getByRole("combobox", {name: "每页显示"}), "100");
  expect(screen.getByText("第 1 / 2 页 · 共 115 只")).toBeVisible();
  expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(101);
  await user.selectOptions(screen.getByRole("combobox", {name: "每页显示"}), "30");
  await user.click(screen.getByRole("button", {name: "下一页"}));
  await user.click(screen.getByRole("button", {name: "低估高息前 50"}));
  expect(await screen.findByText("第 1 / 2 页 · 共 50 只")).toBeVisible();
  await user.selectOptions(screen.getByRole("combobox", {name: "每页显示"}), "all");
  expect(screen.getByText("第 1 / 1 页 · 共 50 只")).toBeVisible();
  expect(within(screen.getByRole("table")).getAllByRole("row")).toHaveLength(51);
}, 15000);

it("filters all five actionable extremes without affecting the embedded matrix pagination", async () => {
  mount("/recommendations");
  const user = userEvent.setup();
  const queue = await screen.findByRole("navigation", {name: "推荐队列"});
  expect(within(queue).getByText("5/7")).toBeVisible();
  expect(within(queue).getByText("常态标的")).toBeVisible();
  await user.click(within(queue).getByRole("checkbox", {name: "只看顶底极值触发"}));
  expect(within(queue).queryByText("常态标的")).not.toBeInTheDocument();
  expect(within(queue).queryByText("样本不足标的")).not.toBeInTheDocument();
  for (const name of ["牧原股份", "云铝股份", "升温样本", "偏冷样本", "超跌样本"]) {
    expect(within(queue).getByText(name)).toBeVisible();
  }
  await user.click(screen.getByRole("button", {name: "全市场矩阵"}));
  expect(within(await screen.findByRole("table")).getAllByRole("row")).toHaveLength(51);
  expect(screen.getByText("第 1 / 3 页 · 共 132 只")).toBeVisible();
});

it("opens a held symbol from the URL and shows its two-sided radar and MA10", async () => {
  localStorage.setItem("workbench-asset-scope", "cn_future");
  mount("/positions?symbol=002714.SZ");
  const drawer = await screen.findByRole("dialog", {name: "持仓量化透视"});
  expect(within(drawer).getByRole("heading", {name: "牧原股份"})).toBeVisible();
  const radar = await within(drawer).findByRole("region", {name: "顶底极值双侧雷达"});
  expect(within(radar).getByText("过热锁利窗口", {selector: "strong"})).toHaveAttribute("data-zone", "overheated");
  expect(within(radar).getByText("右侧保护 MA10")).toBeVisible();
  expect(within(radar).getByText("¥36.25")).toBeVisible();
  expect(within(drawer).queryByText("旧版提示")).not.toBeInTheDocument();
  await userEvent.click(within(drawer).getByRole("button", {name: "关闭持仓透视"}));
  expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
});

it("links warehouse and gold cards to positions even before hard data has synchronized", async () => {
  mount("/radar");
  const link = await screen.findByRole("link", {name: /云铝股份.*000807.SZ/});
  expect(screen.getByRole("link", {name: /天山铝业.*002532.SZ/})).toHaveAttribute("href", "/positions?symbol=002532.SZ");
  expect(screen.getByRole("link", {name: /牧原股份.*002714.SZ/})).toHaveAttribute("href", "/positions?symbol=002714.SZ");
  expect(screen.getByRole("link", {name: /黄金 ETF.*518880.SH/})).toHaveAttribute("href", "/positions?symbol=518880.SH");
  expect(link).toHaveAttribute("href", "/positions?symbol=000807.SZ");
  await userEvent.click(screen.getByText("模型持仓/推荐前 12 极值速览"));
  await screen.findByRole("checkbox", {name: "只看顶底极值触发"});
  expect(screen.getByRole("checkbox", {name: "只看顶底极值触发"})).toBeChecked();
  expect(screen.queryByText("常态标的")).not.toBeInTheDocument();
  await userEvent.click(screen.getByRole("checkbox", {name: "只看顶底极值触发"}));
  expect(screen.getByText("常态标的")).toBeVisible();
  await userEvent.click(link);
  const drawer = await screen.findByRole("dialog", {name: "持仓量化透视"});
  const radar = await within(drawer).findByRole("region", {name: "顶底极值双侧雷达"});
  expect(within(radar).getByText("深度超跌底", {selector: "strong"})).toHaveAttribute("data-zone", "oversold_strict");
  expect(within(radar).getByText("¥7.60")).toBeVisible();
});

it("switches the unsupported index to the CSI 300 ETF within the K-line drawer", async () => {
  const transport = mount("/radar?tab=etf");
  await userEvent.click(await screen.findByRole("button", {name: /查看 000300.SH K 线/}));
  const drawer = await screen.findByRole("dialog", {name: "个股 K 线与诊断"});
  expect(within(drawer).getByText(/为市场指数基准，当前 K 线接口覆盖成分股与核销 ETF/)).toBeVisible();
  expect(within(drawer).queryByRole("alert")).not.toBeInTheDocument();
  await userEvent.click(within(drawer).getByRole("button", {name: "查看 510300.SH（沪深 300 ETF）日线"}));
  expect(await within(drawer).findByRole("img", {name: "510300.SH 前复权 K 线与成交量"})).toBeVisible();
  const chartRequests = transport.mock.calls.map(([req]) => new URL(req.url).pathname).filter(path => path.includes("/market/kline/"));
  expect(chartRequests).toEqual(["/api/v1/market/kline/510300.SH"]);
});

it("offers a K-line entry for an unheld symbol and renders a local empty state for a chart 404", async () => {
  mount("/positions?symbol=002714.SZ", []);
  expect(await screen.findByText("当前未持有", {exact: false})).toBeVisible();
  await userEvent.click(screen.getByRole("button", {name: "查看 002714.SZ K 线"}));
  const drawer = await screen.findByRole("dialog", {name: "个股 K 线与诊断"});
  expect(await within(drawer).findByText(/该标的暂无可用日线/)).toBeVisible();
  expect(within(drawer).queryByRole("alert")).not.toBeInTheDocument();
});
