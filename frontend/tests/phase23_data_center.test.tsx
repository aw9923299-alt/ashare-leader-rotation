import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import type { Schema } from "../src/api/client";
import DataCenterPage from "../src/pages/DataCenterPage";

vi.mock("../src/components/EChartBox", () => ({
  default: ({label}: {label: string}) => <div role="img" aria-label={label} />,
}));

const day = "2026-11-24";
const runId = "37c1eb45-5239-4aff-9cab-90b136eaaf2b";
const stamp = day + "T10:00:00Z";
const summary: Schema["DataCenterOverview"] = {
  environment: {api_read_only: false, auto_refresh_enabled: true, lake_deps_ready: true,
    credentials: {tushare_ready: true, alpaca_ready: true, massive_rest_ready: false, massive_s3_ready: false},
    lake_dir: "/local/lake", runtime_dir: "/local/shadow"},
  ashare_status: {latest_session: day, sidecar_state: "synced", sidecar_as_of: day,
    brief_summary: {e4m_ticket_count: 1, e4m_orders_preview: [{code: "600000.SH", side: "BUY", shares: 100}],
      macro_allocations: [{name: "黄金", weight_pct: 40}],
      extremes_summary: {b4_double_click_count: 2, b2_b3_resonance_count: 3, t1_t2_trim_count: 4, t3_trend_lock_count: 1},
      hard_data_items: [{feed_key: "CU_WSR", label: "沪铜仓单", latest_date: day, latest_value: 10000, trend_tag: "去库"}]}},
  lake_status: "ready",
  lake_watermarks: [{dataset: "us_equity/alpaca/raw_bars_1m", last_date: day, updated_at: stamp, status: "ok", rows: 1000},
    {dataset: "cn_futures/daily_bars", last_date: day, updated_at: stamp, status: "ok", rows: 100}],
  us_etf_study: {status: "ready", verdict: "OOS_OUTPERFORMED_SPY", execution_granularity: "daily_proxy", observations: 200,
    metrics: [{model: "spy_buy_hold", window: "OOS", first: day, last: day, sessions: 200, cagr: 0.11}],
    comparisons: [{baseline: "spy_buy_hold", p_upper: 0.09}],
    equity: [{date: day, binance_dual_momentum: 10300, zero_cost_dual_momentum: 10500, spy_buy_hold: 10100,
      eight_etf_equal_weight: 10200}]},
  cn_futures_snapshot: [{underlying: "CU", trade_date: day, dominant_contract: "CU2612.SHF",
    cont_close: 81500, momentum_20d_pct: 3.2, momentum_60d_pct: -1.1, total_vol: 8500, unit: "吨",
    destock_5d_pct: 2, destock_20d_pct: 6.1}],
  active_locks: {ashare_busy: false, lake_busy: false},
  market_http_requests: 0,
};
const running: Schema["DataCenterRun"] = {
  id: runId, task_type: "ashare_sync", request: {task_type: "ashare_sync", allow_market_http: true, skip_phase19: false,
    max_sessions: 15}, state: "running", created_at: stamp, started_at: stamp, stage: "追平 A 股主账本",
  message: "会话已提交", progress_pct: 25, completed_units: 1, total_units: 4, current_item: day, elapsed_seconds: 3,
  market_http_requests: 0,
};

function mount(transport: (request: Request) => Promise<Response>) {
  vi.stubGlobal("fetch", vi.fn(async (request: Request) => {
    const url = new URL(request.url);
    expect(url.origin).toBe(window.location.origin);
    return transport(request);
  }));
  const client = new QueryClient({defaultOptions: {queries: {retry: false, gcTime: 60_000}}});
  render(<MemoryRouter><QueryClientProvider client={client}><DataCenterPage /></QueryClientProvider></MemoryRouter>);
  return client;
}

it.each([
  ["busy", "目录被占用", "目录连接 · 读取失败"],
  ["degraded", "目录读取异常", "期货信号视图 · 读取失败"],
] as const)("shows catalog %s, coverage and last success, and blocks an offline study", async (state, label, coverage) => {
  mount(async request => Response.json(new URL(request.url).pathname.endsWith("/overview") ? {
    ...summary, lake_status: state, lake_coverage: state === "busy"
      ? {catalog: "failed", sync_watermarks: "not_read", v_cn_futures_inventory_signals: "not_read"}
      : {catalog: "ok", sync_watermarks: "ok", v_cn_futures_inventory_signals: "failed"},
    lake_last_success_at: stamp, lake_diagnostic: "目录检查未完成",
  } : []));
  expect(await screen.findByText("DuckDB 研究湖 " + label)).toBeVisible();
  expect(screen.getByText(coverage)).toBeVisible();
  expect(screen.getByText(/上次成功读取.*2026-11-24 10:00:00/)).toBeVisible();
  expect(screen.getByRole("button", {name: "仅离线重跑回测"})).toBeDisabled();
});

it("shows all trigger cards, credentials and a read-only guard", async () => {
  mount(async (request) => {
    if (new URL(request.url).pathname.endsWith("/overview")) {
      return Response.json({...summary, environment: {...summary.environment, api_read_only: true}});
    }
    return Response.json([]);
  });
  expect(await screen.findByRole("heading", {name: "A 股日更追平"})).toBeVisible();
  expect(screen.getByRole("heading", {name: "美股同步与 1 万 USDT 回测"})).toBeVisible();
  expect(screen.getByRole("heading", {name: "国内期货同步"})).toBeVisible();
  expect(screen.getByText("当前容器为只读保护模式")).toBeVisible();
  const user = userEvent.setup();
  for (const box of screen.getAllByRole("checkbox")) await user.click(box);
  for (const name of ["追平至最新收盘", "同步并跑 1 万 USDT 回测", "仅离线重跑回测", "断点续采期货"]) {
    expect(screen.getByRole("button", {name})).toBeDisabled();
  }
});

it("polls structured progress and the log tail, then refreshes the shared caches", async () => {
  let submitted = false;
  let logReads = 0;
  let overviewReads = 0;
  const succeeded = {...running, state: "succeeded", stage: "已完成", finished_at: stamp, exit_code: 0, progress_pct: 100};
  const cache = mount(async (request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith("/overview")) {
      overviewReads++;
      return Response.json(summary);
    }
    if (path.endsWith("/logs")) {
      logReads++;
      return Response.json({id: runId, text: logReads === 1 ? "开始更新" : "最新：会话已提交", truncated: false});
    }
    if (path.endsWith(runId)) return Response.json(logReads >= 2 ? succeeded : running);
    if (path.endsWith("/runs")) {
      if (request.method === "POST") {
        expect(request.headers.get("X-Shadow-Ops")).toBe("1");
        expect(await request.json()).toEqual(running.request);
        submitted = true;
        return Response.json(running, {status: 202});
      }
      return Response.json(submitted ? [logReads >= 2 ? succeeded : running] : []);
    }
    throw new Error("Unexpected local request " + path);
  });
  for (const key of ["health", "shadow", "tickets", "observer", "workbench", "ops"]) cache.setQueryData([key], {key});
  const user = userEvent.setup();
  const start = await screen.findByRole("button", {name: "追平至最新收盘"});
  expect(start).toBeDisabled();
  await user.click(screen.getByRole("checkbox", {name: "允许 A 股 行情网络请求"}));
  await user.click(start);
  const bar = await screen.findByRole("progressbar", {name: "任务进度"});
  expect(bar).toHaveAttribute("value", "25");
  expect(screen.getByText("1 / 4 步")).toBeVisible();
  expect(screen.getByRole("button", {name: "中止任务（支持续传）"})).toBeEnabled();
  expect(await screen.findByText("最新：会话已提交", {}, {timeout: 4000})).toBeVisible();
  await waitFor(() => expect(bar).toHaveAttribute("value", "100"), {timeout: 4000});
  await waitFor(() => expect(overviewReads).toBeGreaterThan(1));
  for (const key of ["health", "shadow", "tickets", "observer", "workbench", "ops"]) {
    expect(cache.getQueryState([key])?.isInvalidated).toBe(true);
  }
  expect(logReads).toBeGreaterThanOrEqual(2);
}, 10000);

it("fills and submits the macro futures preset through the Phase 24 endpoint", async () => {
  const submitted = vi.fn();
  mount(async (request) => {
    const path = new URL(request.url).pathname;
    if (path.endsWith("/overview")) return Response.json(summary);
    if (request.method === "POST") {
      expect(path).toBe("/api/v1/data-center/phase24/runs");
      expect(request.headers.get("X-Shadow-Ops")).toBe("1");
      const body = await request.json();
      submitted(body);
      return Response.json({...running, request: body, task_type: body.task_type}, {status: 202});
    }
    if (path.endsWith("/logs")) return Response.json({id: runId, text: "", truncated: false});
    return Response.json(path.endsWith(runId) ? running : []);
  });
  const user = userEvent.setup();
  await user.click(await screen.findByRole("button", {name: "宏观 17 商品"}));
  expect(screen.getByRole("textbox", {name: "期货品种（逗号分隔）"})).toHaveValue("CU,AL,SN,NI,RB,I,FG,LC,PS,SC,MA,EC,AU,AG,LH,M,P");
  await user.click(screen.getByRole("checkbox", {name: "允许 期货 行情网络请求"}));
  await user.click(screen.getByRole("button", {name: "断点续采期货"}));
  await waitFor(() => expect(submitted).toHaveBeenCalledWith(expect.objectContaining({
    task_type: "lake_futures_sync_phase24", allow_market_http: true,
    products: ["CU", "AL", "SN", "NI", "RB", "I", "FG", "LC", "PS", "SC", "MA", "EC", "AU", "AG", "LH", "M", "P"],
  })));
});

it("displays A-share, US study and futures results in their tabs", async () => {
  mount(async (request) => Response.json(new URL(request.url).pathname.endsWith("/overview") ? summary : []));
  const user = userEvent.setup();
  const ashare = await screen.findByRole("region", {name: "A 股最新简报"});
  expect(within(ashare).getByText("600000.SH")).toBeVisible();
  expect(within(ashare).getByText("B4 黄金双击")).toBeVisible();
  expect(within(ashare).getByText("沪铜仓单", {exact: false})).toBeVisible();
  expect(within(ashare).getByRole("link", {name: "查看雷达"})).toHaveAttribute("href", "/radar");

  await user.click(screen.getByRole("button", {name: "美股回测与湖仓"}));
  expect(screen.getByText("样本外优于 SPY")).toBeVisible();
  expect(screen.getByText("daily_proxy")).toBeVisible();
  const metrics = screen.getByRole("region", {name: "美股回测绩效"});
  expect(metrics).toBeVisible();
  expect(within(metrics).getByText("0.090")).toBeVisible();
  expect(screen.getByRole("img", {name: "四组 ETF 策略的 USDT 净值曲线"})).toBeVisible();

  await user.click(screen.getByRole("button", {name: "国内期货湖仓与景气信号"}));
  expect(screen.getByText("CU2612.SHF")).toBeVisible();
  expect(screen.getByText("cn_futures/daily_bars")).toBeVisible();
  expect(screen.getByText("+6.10%")).toHaveClass("market-up");
});
