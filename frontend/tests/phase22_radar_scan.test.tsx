import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { type Schema } from "../src/api/client";
import ExtremesRadar from "../src/components/ExtremesRadar";
import { PoolExtremesPanel } from "../src/components/RadarDataPanels";
import { KlineContext } from "../src/state";

type Hint = Schema["ExtremesRadarHint"];
const bottom: Hint = {
  zone: "oversold_strict", side: "bottom", label: "深度超跌底", headline: "板块共振", boundary_note: "短线复核",
  as_of: "2026-11-24", bias_20d_pct: -12, rsi_14: 31, vol_ratio_20d: 1.4, ret_60d_pct: -10,
  sector_name: "铝", sector_size: 4, sector_oversold_pct: 50, sector_overheat_pct: 0,
  top_bias_threshold_pct: 8, top_rsi_threshold: 70, bottom_bias_threshold_pct: -6, bottom_rsi_threshold: 35,
  strict_bottom_bias_pct: -8, strict_bottom_rsi: 32,
};
const top: Hint = {...bottom, zone: "overheated", side: "top", label: "过热锁利窗口", bias_20d_pct: 10, rsi_14: 76};
const climax: Hint = {...top, top_regime: "t1_climax", top_regime_label: "高潮天量派发", action_stance: "trim_profit"};
const range: Hint = {...top, top_regime: "t2_range_top", top_regime_label: "箱体震荡顶", action_stance: "trim_profit"};
const lock: Hint = {
  ...top, top_regime: "t3_lowvol_trend_lock", top_regime_label: "缩量主升锁筹", action_stance: "hold_trailing_ma10",
  headline: "缩量主升锁筹特征，切勿左侧盲目猜顶，切换 MA10 右侧移动保护",
};
const item = (symbol: string, name: string, hint: Hint, held = false): Schema["ExtremesScanItem"] => ({
  symbol, name, industry: "有色", close: 10, change_pct: 1.1, pe_ttm: 10, dv_ttm: 2, valuediv_rank: 10,
  held_in_wallet: held, in_e4m_core: held, extremes_radar: hint,
});

it("distinguishes distribution, range and MA10 protection in the shared drawer", () => {
  const {rerender} = render(<ExtremesRadar hint={climax} />);
  expect(screen.getByText("高潮天量派发 · 分批锁利")).toHaveAttribute("data-regime", "t1_climax");
  rerender(<ExtremesRadar hint={range} />);
  expect(screen.getByText("箱体震荡顶 · 逢高减仓")).toHaveAttribute("data-regime", "t2_range_top");
  rerender(<ExtremesRadar hint={lock} />);
  expect(screen.getByText("缩量主升锁筹 · 守 MA10 勿乱卖")).toHaveAttribute("data-regime", "t3_lowvol_trend_lock");
  expect(screen.getByText(/切换 MA10 右侧移动保护/)).toBeVisible();
  expect(screen.getByText("1.40×")).toBeVisible();
  expect(screen.getByText("-10.00%")).toBeVisible();
  expect(screen.getByText(/超跌 50.00% · 过热 0.00%/)).toBeVisible();
});

it("shows breadth, keeps high-risk names collapsed and routes each stock by wallet status", async () => {
  const data: Schema["PoolExtremesScanResponse"] = {
    as_of: "2026-11-24", pool: "PIT300_ex688", scanned_count: 280, market_http_requests: 0,
    summary: {b4_double_click_count: 1, b2_b3_resonance_count: 1, high_risk_knife_count: 1,
      t1_t2_trim_count: 2, t3_trend_lock_count: 1},
    sector_breadth: [{industry: "铜", sector_n: 3, oversold_count: 3, oversold_pct: 100, overheat_count: 0,
      overheat_pct: 0, sector_ret_1d_pct: 1.6, rising_pct: 100, reversal_triggered: true}],
    bottom_buckets: {
      double_click: [item("000807.SZ", "云铝股份", {...bottom, bottom_tier: "b4_double_click"}, true)],
      resonance_watch: [item("600111.SH", "北方稀土", {...bottom, bottom_tier: "b2_sector_cluster"})],
      high_risk_isolated: [item("000002.SZ", "风险标的", {...bottom, bottom_tier: "b0_raw_oversold"})],
    },
    top_buckets: {
      trim_alerts: [item("600003.SH", "派发标的", climax), item("600004.SH", "箱体标的", range)],
      trend_locks: [item("600005.SH", "趋势标的", lock)],
    },
  };
  const transport = vi.fn(async (request: Request) => {
    expect(new URL(request.url).pathname).toBe("/api/v1/workbench/extremes-scan");
    expect(request.method).toBe("GET");
    return Response.json(data);
  });
  vi.stubGlobal("fetch", transport);
  const open = vi.fn();
  const query = new QueryClient({defaultOptions: {queries: {retry: false}}});
  render(<MemoryRouter><QueryClientProvider client={query}><KlineContext.Provider value={open}>
    <PoolExtremesPanel />
  </KlineContext.Provider></QueryClientProvider></MemoryRouter>);

  const user = userEvent.setup();
  expect(await screen.findByText(/OOS 20D 上涨胜率 67.4%/)).toBeVisible();
  const breadth = within(screen.getByRole("list", {name: "当日行业共振"}));
  expect(breadth.getByText("超跌 3/3 (100.00%)")).toBeVisible();
  expect(breadth.getByText("右侧反转")).toBeVisible();
  expect(screen.getByRole("link", {name: /云铝股份/})).toHaveAttribute("href", "/positions?symbol=000807.SZ");
  await user.click(screen.getByRole("button", {name: /北方稀土/}));
  expect(open).toHaveBeenCalledWith("600111.SH");

  const isolation = screen.getByText(/高危飞刀隔离区/);
  expect(isolation.closest("details")).not.toHaveAttribute("open");
  expect(screen.getByText("风险标的")).not.toBeVisible();
  await user.click(isolation);
  expect(screen.getByText("风险标的")).toBeVisible();

  await user.click(screen.getByRole("button", {name: "顶侧分流"}));
  expect(screen.getByText("高潮天量派发 · 分批锁利")).toBeVisible();
  expect(screen.getByText("箱体震荡顶 · 逢高减仓")).toBeVisible();
  expect(screen.getByText("缩量主升锁筹 · 守 MA10 勿乱卖")).toBeVisible();
  expect(screen.queryByText("风险标的")).not.toBeInTheDocument();
  expect(transport).toHaveBeenCalledTimes(1);
});
