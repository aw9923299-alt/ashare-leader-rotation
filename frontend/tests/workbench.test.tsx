import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import App from "../src/App";
import type { Schema } from "../src/api/client";

vi.mock("../src/components/EChartBox", () => ({
  default: ({label}: {label: string}) => <div role="img" aria-label={label} />,
}));

const first = {code: "600015.SH", name: "华夏银行", industry: "银行", close: 6.42, change_pct: 1.26,
  pe_ttm: 4.8, dv_ttm: 5.18, valuediv_rank: 1, valuediv_score: .9, ivol_60d: 14.5,
  neg_max_20d: -2.5, ch4_rank: 2, amount_20d_avg_rmb: 123, status: "open", held_in: ["DEF50"], in_buffer: true};

const placebo: Schema["BlendPlaceboArchive"] = {
  capital_rmb: 450000, level: 3, paired_paths_per_window: 200,
  windows: [{
    window: "IS", first: "2016-01-04", last: "2023-01-20", sessions: 1717,
    base: {actual_calmar: .4267, permutation_median: .3927},
    indcap2: {actual_calmar: .3232, permutation_median: .2929}, paired_p_upper: .5821,
  }, {
    window: "OOS", first: "2023-01-30", last: "2026-11-20", sessions: 926,
    base: {actual_calmar: 1.2691, permutation_median: 1.2174},
    indcap2: {actual_calmar: 1.2800, permutation_median: 1.2292}, paired_p_upper: .2886,
  }],
};

const phase14Metric = {key: "E4M", cagr_pct: 10, max_dd_pct: -19.4, calmar: .515,
  ann_oneway_turnover_pct_true: 220, top_industry_max_pct: 48, turnover_delta_vs_e4m_pct: 0, stock_hit_rate_20d_pct: 50};
const phase14: Schema["Phase14Archive"] = {
  nasdaq_status: "verified", factor_difference_bp: 3.8, macro: "MACRO_GNB_ABSMOM_EW", defense: "E4M", promoted: [],
  comparisons: [{...phase14Metric, window: "STRESS_2018"}, {...phase14Metric, window: "STRESS_2026", max_dd_pct: -11.4}],
  soft: [{...phase14Metric, status: null}],
  folds: [{...phase14Metric, key: "WF_FULL_THREE_PILLAR", fold: 1, train_end: "2019-12-31",
    first: "2020-01-02", last: "2020-12-31", won_e4m: true, won_phase10: false,
    macro: "MACRO_GNB_ABSMOM_EW", defense: "E4M"}],
};
const funds = ["510050.SH", "510300.SH", "510500.SH", "159915.SZ", "588000.SH",
  "518880.SH", "511010.SH", "513100.SH", "510880.SH"];
const names: Record<string, string> = {"518880.SH": "黄金 ETF", "513100.SH": "纳指100", "511010.SH": "5年国债"};
const primary = "THREE_PILLAR_60_40";
const lowVol = "THREE_PILLAR_50_50";
const macro = "MACRO_GNB_SHARPE_INVVOL";
const pending = "pending_sidecar_sync";

const emptyDiagnosis: Schema["WalletDiagnosis"] = {
  has_snapshot: false, snapshot_day: null, as_of: null, benchmark_as_of: null,
  benchmark_account: "E4M", capital_rmb: "450000", risk_summary: null, items: [],
  correlation: {codes: [], names: [], matrix: [], high_pairs: [], common_days: 0, lookback: 120},
};
const diagnosisPosition: Schema["WalletPositionDiagnosis"] = {
  code: first.code, name: first.name, industry: "银行", asset: "stock", shares: 100,
  avg_cost: 6, close: 6.42, price_as_of: "2026-11-26", market_value_rmb: 642,
  weight_of_nav_pct: 96, weight_of_equity_pct: 99, unrealized_pnl_rmb: 42, unrealized_pnl_pct: 7,
  in_pit_pool: true, pe_ttm: 4.8, dv_ttm: 5.18, valuediv_rank: 1, valuediv_total: 280,
  in_valuediv_buffer: true, ivol_60d_pct: 1.45, ch4_rank: 2, ret_20d_pct: 4, ret_60d_pct: 12,
  ma20_bias_pct: 2, ma60_bias_pct: 4, ma200_bias_pct: 5, trend_label: "多头排列",
  model_status: "IN_MODEL_HOLDING", model_target_shares: 200, plain_comment: "低估高息排名第 1，单票占比偏高",
};
const populatedDiagnosis: Schema["WalletDiagnosis"] = {
  ...emptyDiagnosis, has_snapshot: true, snapshot_day: "2026-11-26", as_of: "2026-11-26", benchmark_as_of: "2026-11-26",
  items: [diagnosisPosition, {...diagnosisPosition, code: "510300.SH", name: "沪深300ETF", asset: "etf",
    industry: "A 股宽基", in_pit_pool: false, model_status: "IN_POOL_NOT_SELECTED", market_value_rmb: 8,
    weight_of_nav_pct: 1.2, weight_of_equity_pct: 1, pe_ttm: null, dv_ttm: null, ivol_60d_pct: null,
    valuediv_rank: null, valuediv_total: null, in_valuediv_buffer: false, ch4_rank: null,
    plain_comment: "暂无该标的 PIT 因子数据"}],
  risk_summary: {total_nav_rmb: 668.75, equity_mv_rmb: 650, cash_rmb: 18.75, cash_pct: 2.8,
    unpriced_codes: [], max_single_position_code: first.code, max_single_position_name: first.name,
    max_single_position_weight_pct: 96, max_single_position_weight_of_equity_pct: 99, max_industry: "银行",
    max_industry_weight_pct: 99, hhi_index: 9802, model_overlap_pct: 15, avg_ivol_60d_pct: 1.45,
    ivol_coverage_pct: 99, industry_breakdown: [{industry: "银行", count: 1, codes: [first.code],
      market_value_rmb: 642, weight_pct: 99}],
    alerts: [{level: "danger", code: "SINGLE_POSITION_CONCENTRATION", title: "严重单票集中",
      detail: "华夏银行占账户净值 96.0%。个股黑天鹅冲击较大。"}]},
  correlation: {lookback: 120, common_days: 119, codes: [first.code, "510300.SH"],
    names: [first.name, "沪深300ETF"], matrix: [[1, .7], [.7, 1]], high_pairs: []},
};

function mount(path: string, client = new QueryClient({defaultOptions:{queries:{retry:false}}}),
  archive: Schema["BlendPlaceboArchive"] | null = placebo, diagnosis = emptyDiagnosis) {
  const transport = vi.fn(async (r: Request) => {
    const url = new URL(r.url);
    const pos = url.pathname;
    if (pos.endsWith("/health")) return Response.json({status: "ok", sqlite_readonly: true,
      api_read_only: true, api_version: "1.0.0", latest_session: "2026-11-26"});
    if (pos.endsWith("/overview")) return Response.json({latest_session: "2026-11-26", accounts: []});
    if (pos.endsWith("/collection-status") || pos.endsWith("/ops/jobs")) return Response.json([]);
    if (pos.endsWith("/research/portfolios")) return Response.json([]);
    if (pos.endsWith("/research/multialpha")) return Response.json({
      phase9a: [], phase9b: [], factor_court: [], blends: [], correlations: [], vpb_results: [],
      vpb_verdict: {status: "REJECT_ARCHIVE_ONLY", live_weight: 0, cases: {}},
      phase12_blend_placebo: archive,
      phase14_three_pillar: phase14,
      phase13_winrate_and_abr: {
        track_a_status: "verified", stage1_status: "blocked", stage2_status: "blocked",
        stage1_reason: "PIT 实际披露日覆盖低于 80%", paired_draws: 200,
        rows: [{
          track: "A", key: "IVOL_VETO_NEW_10", baseline: "E4M_ANN", status: "ARCHIVE_ONLY",
          stock_hit_rate_20d_pct: 51.72, etf_hit_rate_pct: 49.0, calmar: .432,
          ann_oneway_turnover_pct_true: 211, w1_turnover_delta_pct: 7,
          p_upper_calmar: .118, p_upper_stock_20d: .23, p_upper_etf: null,
        }],
      },
    } satisfies Schema["Multialpha"]);
    if (pos.endsWith("/wallet/summary")) return Response.json({snapshot_day: null, points: [], differences: [], positions: []});
    if (pos.endsWith("/wallet/diagnosis")) return Response.json({
      ...diagnosis, benchmark_account: url.searchParams.get("benchmark_account"),
    });
    if (pos.endsWith("/observer/summary")) return Response.json({lines: [], three_pillar: {
      primary_key: primary, low_vol_key: lowVol, macro_key: macro, xasset_quotes_status: pending,
      xasset_quotes_as_of: "2026-11-20",
      lines: [{route: primary, status: pending, anchors: {W1: {cagr_pct: 13.75, max_dd_pct: -14.15,
        top_industry_max_pct: 36.57}, STRESS_2018: {max_dd_pct: -13.33}}},
      {route: lowVol, status: pending, anchors: {W1: {cagr_pct: 14.21}, STRESS_2018: {max_dd_pct: -9.86}}}],
      macro_allocations: Object.keys(names).map((code, i) => ({code, name: names[code], as_of: "2026-10-30",
        weight_pct: i === 0 ? 0 : 50, mom_240_ex20_pct: i === 0 ? -.1 : 17, vol_60d_pct: 20.01})),
      next_monthly_rebalance_day: "2026-11-30", qdii_premium_notice: "买入前请核对券商 IOPV 溢价率",
      reference_tickets: [{route: primary, label: "观察盘试算参考 · 非现役主账本指令", items: []}],
    }});
    if (pos.endsWith("/audit/accuracy")) {
      const historic = url.searchParams.get("scope") === "historical";
      return Response.json({as_of: "2026-11-26", stock_hit_rate_20d_pct: historic ? 54.29 : null,
        counts: {rank_ic: historic ? 12 : 0}, rolling_ic_12w: historic ? -.1 : null, factor_decay_warning: historic,
        rolling_ic_series: historic ? [{day: "2026-10-23", rank_ic: -.15, rolling_ic_12w: -.1}] : [],
        recent_signals: [], recent_swaps: [], recent_slippage: [],
        macro_accuracy: {route: macro, w1_hit_rate_pct: 64.79, oos_hit_rate_pct: 68.89, live_hit_rate_pct: 100,
          matured_count: 1, records: [{day: "2026-11-30", due_day: "2026-12-31", status: "matured",
            target_weights_pct: {"513100.SH": 50, "511010.SH": 50}, month_return_pct: 3, month_excess_pp: 1, won: true}]}});
    }
    if (pos.endsWith("/market/universe")) {
      const matches = !url.searchParams.get("q") || url.searchParams.get("q") === "600015";
      return Response.json({pool_size: 280, as_of: "2026-11-26", basic_as_of: "2026-11-25", industries: ["银行"], items: matches ? [first] : []});
    }
    if (pos.endsWith("/market/kline/600015.SH")) return Response.json({as_of: "2026-11-26", price_as_of: "2026-11-26",
      bars: [{day: "2026-11-26", open: 6.2, high: 6.5, low: 6.1, close: 6.42, vol: 2, amount: 25, ma20: 6.1, ma60: 5.5}],
      instrument: {code: first.code, name: first.name, industry: first.industry, pool: "PIT300_ex688", held_in: ["DEF50"]}, fills: [], events: []});
    if (pos.endsWith("/market/kline/513100.SH")) return Response.json({as_of: "2026-11-26", price_as_of: "2026-11-20",
      bars: [{day: "2026-11-20", open: 2.08, high: 2.10, low: 2.05, close: 2.08, vol: 2, amount: 25}],
      instrument: {code: "513100.SH", name: names["513100.SH"], asset: "etf", pool: "XASSET_POOL", held_in: []},
      fills: [], events: [{day: "2022-01-14", kind: "split", ratio_numerator: 5, ratio_denominator: 1}]});
    if (pos.endsWith("/market/radar")) return Response.json({
      as_of: "2026-11-26", x3_state: "BOND_HEDGE", x3_as_of: "2026-10-30",
      items: funds.map((code, i) => ({code, name: names[code] ?? "宽基ETF", asset_class: "ETF",
        as_of: "2026-11-20", close: 8.1, mom_rank: i + 1, status: "verified", sharpe_mom: .8, vol_60d_pct: 21.28})),
      timing: [], quarantined: [],
    });
    if (pos.endsWith("/market/correlation")) return Response.json({as_of: "2026-11-26", lookback: 120,
      codes: ["600015.SH"], names: ["华夏银行"], matrix: [[1]], high_pairs: []});
    if (pos.endsWith("/health/integrity")) return Response.json({ok: true, checked_files: 354, missing_files: [], changed_files: [], frozen_sha256: {}});
    return Response.json({code: "not_found"}, {status:404});
  });
  vi.stubGlobal("fetch", transport);
  render(<QueryClientProvider client={client}>
    <MemoryRouter initialEntries={[path]}><App /></MemoryRouter>
  </QueryClientProvider>);
  return transport;
}

const slowHost = {timeout: 4500};

it("renders wallet concentration, signed diagnostics and charts, and opens the security drawer", async () => {
  const transport = mount("/wallet", undefined, null, populatedDiagnosis);
  expect(await screen.findByRole("heading", {name: "我的持仓量化诊断"}, slowHost)).toBeVisible();
  const warning = screen.getByRole("alert");
  expect(warning).toHaveClass("wallet-risk--danger");
  expect(within(warning).getByText(/个股黑天鹅/)).toBeVisible();
  const table = screen.getByRole("region", {name: "逐股量化诊断"});
  expect(within(table).getByText("96.00%")).toBeVisible();
  expect(within(table).getByText("#1 / 280")).toBeVisible();
  expect(within(table).getByText("模型持有中")).toBeVisible();
  expect(screen.getByRole("img", {name: "我的持仓行业占比"})).toBeVisible();
  expect(screen.getByRole("img", {name: "持仓相关性热力矩阵"})).toBeVisible();
  fireEvent.change(screen.getByLabelText("影子基准"), {target: {value: "DEF50"}});
  await waitFor(() => expect(transport.mock.calls.some(([req]) =>
    req.url.includes("/wallet/diagnosis?") && req.url.includes("benchmark_account=DEF50"))).toBe(true));
  const updated = await screen.findByRole("region", {name: "逐股量化诊断"}, slowHost);
  fireEvent.click(within(updated).getByRole("button", {name: "查看 600015.SH 华夏银行 K 线"}));
  const drawer = await screen.findByRole("dialog", {}, slowHost);
  expect(drawer).toBeVisible();
  expect(await within(drawer).findByText(/PIT300_ex688/)).toBeVisible();
});

it("shows the wallet diagnosis empty state without a risk alert or chart", async () => {
  mount("/wallet");
  expect(await screen.findByText("录入实盘快照后即可查看持仓诊断", {}, slowHost)).toBeVisible();
  expect(screen.getByText(/填入可用现金与成本价/)).toBeVisible();
  expect(screen.queryByRole("region", {name: "逐股量化诊断"})).toBeNull();
  expect(screen.queryByRole("img", {name: "持仓相关性热力矩阵"})).toBeNull();
});

it("shows custody evidence, changing stress windows and the rolling test period", async () => {
  mount("/research");
  fireEvent.click(await screen.findByRole("button", {name: "Phase 9–14 多引擎与三柱"}, slowHost));
  expect(await screen.findByText(/纳指 513100 已核销/)).toBeVisible();
  const comparison = screen.getByRole("region", {name: "Phase 14 压舱组合"});
  expect(within(comparison).getByText("-19.40%")).toBeVisible();
  fireEvent.click(screen.getByRole("button", {name: "2026 回调"}));
  expect(within(comparison).getByText("-11.40%")).toBeVisible();
  const folds = screen.getByRole("region", {name: "Phase 14 六折滚动样本外"});
  expect(within(folds).getByText("2020-01-02 至 2020-12-31")).toBeVisible();
});

it("shows the signed Phase 13 comparison and Stage 2 blocker", async () => {
  mount("/research");
  fireEvent.click(await screen.findByRole("button", {name: "Phase 9–14 多引擎与三柱"}, slowHost));
  fireEvent.click(await screen.findByText("Phase 13 · 样本外对照与 ABR 排雷", {}, slowHost));
  const table = await screen.findByRole("region", {name: "Phase 13 样本外对照"}, slowHost);
  expect(within(table).getByText("51.72%")).toBeVisible();
  expect(within(table).getByText(/0\.118 \/ 0\.230/)).toBeVisible();
  expect(within(table).getByText("归档")).toBeVisible();
  expect(screen.getByText(/ABR 回放未执行/)).toBeVisible();
});

it("shows the forward accuracy empty state and the signed historic curve", async () => {
  mount("/accuracy");
  expect(await screen.findByRole("heading", {name: "预测准确度复盘"}, slowHost)).toBeVisible();
  expect(await screen.findByText("尚无已到期的周信号", {}, slowHost)).toBeVisible();
  fireEvent.click(screen.getByRole("button", {name: "历史 11 年基线复盘"}));
  expect(await screen.findByText("54.29%", {}, slowHost)).toBeVisible();
  expect(screen.getByText(/排序衰减预警/)).toBeVisible();
  expect(screen.getByRole("img", {name: "12 周滚动排序准度折线图"})).toBeVisible();
});

it("shows both archived windows and the paired p values even under the other capital filter", async () => {
  const transport = mount("/research");
  fireEvent.click(await screen.findByRole("button", {name: "Phase 9–14 多引擎与三柱"}, slowHost));
  fireEvent.click(await screen.findByText("Phase 12 · 行业限仓与置换检验", {}, slowHost));
  const is = await screen.findByRole("region", {name: "样本内（IS）"}, slowHost);
  const oos = screen.getByRole("region", {name: "样本外（OOS）"});
  for (const [section, actual, median, pValue] of [
    [is, ["0.427", "0.323"], ["0.393", "0.293"], "0.582"],
    [oos, ["1.269", "1.280"], ["1.217", "1.229"], "0.289"],
  ] as const) {
    expect(within(section).getByRole("columnheader", {name: "原组合"})).toBeVisible();
    expect(within(section).getByRole("columnheader", {name: "INDCAP2"})).toBeVisible();
    for (const [label, values] of [["实际 Calmar", actual], ["置换中位数", median]] as const) {
      expect(within(within(section).getByRole("row", {name: new RegExp(label)})).getAllByRole("cell")
        .map((cell) => cell.textContent)).toEqual([label, ...values]);
    }
    expect(within(section).getByText(pValue)).toBeVisible();
  }
  fireEvent.click(screen.getByRole("button", {name: "¥200 万"}));
  expect(within(oos).getByText("0.289")).toBeVisible();
  expect(transport.mock.calls.filter(([req]) => req.url.endsWith("/api/v1/research/multialpha"))).toHaveLength(1);
});

it("shows a readable message when the local blend placebo archive is absent", async () => {
  mount("/research", undefined, null);
  fireEvent.click(await screen.findByRole("button", {name: "Phase 9–14 多引擎与三柱"}, slowHost));
  fireEvent.click(await screen.findByText("Phase 12 · 行业限仓与置换检验", {}, slowHost));
  expect(await screen.findByText("当前环境尚未挂载完整 60/40 组合的置换归档", {}, slowHost)).toBeVisible();
});

it("revalidates the visible market data when health reports a newly booked session", async () => {
  const client = new QueryClient({defaultOptions:{queries:{retry:false}}});
  const transport = mount("/universe", client);
  await screen.findByRole("button", {name:/查看 600015.SH.*K 线/}, slowHost);
  await waitFor(() => expect(client.getQueryData(["health"])).toMatchObject({latest_session:"2026-11-26"}), slowHost);
  client.setQueryData(["health"], {...client.getQueryData<object>(["health"]), latest_session:"2026-11-27"});
  await waitFor(() => expect(transport.mock.calls.filter(([r]) => r.url.includes("/market/universe"))).toHaveLength(2), slowHost);
});

it("passes universe filters to the API and opens and closes the global candle drawer", async () => {
  const transport = mount("/universe");
  expect(await screen.findByRole("heading", {name:"股票池与因子矩阵"}, slowHost)).toBeVisible();
  fireEvent.click(await screen.findByRole("button",{name:"CH-4 前 50"}, slowHost));
  fireEvent.change(screen.getByRole("searchbox"), {target: {value:"600015"}});
  await waitFor(() => expect(transport.mock.calls.some(([r]) => {
    const p = new URL(r.url).searchParams; return p.get("q")==="600015" && p.get("preset")==="ch4_50";
  })).toBe(true), slowHost);
  fireEvent.click(await screen.findByRole("button", {name:/查看 600015.SH.*K 线/}, slowHost));
  const drawer = await screen.findByRole("dialog", {name:"个股 K 线与诊断"}, slowHost);
  expect(await within(drawer).findByRole("img",{name:/前复权 K 线/}, slowHost)).toBeVisible();
  fireEvent.click(within(drawer).getByRole("button",{name:"关闭 K 线抽屉"}));
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("renders nine verified ETFs and opens the adjusted Nasdaq chart with its split", async () => {
  const transport = mount("/radar?tab=etf");
  const radar = await screen.findByRole("region", {name: "已核销 ETF 雷达"}, slowHost);
  expect(within(radar).getAllByRole("row")).toHaveLength(10);
  expect(within(radar).getByRole("columnheader", {name: /夏普动量/})).toBeVisible();
  expect(within(radar).getByRole("button", {name: "60日波动率"})).toBeVisible();
  expect(screen.queryByText(/隔离 · 513100.SH/)).toBeNull();
  expect(await screen.findByRole("img",{name:"股票收益相关性热力矩阵"},slowHost)).toBeVisible();
  fireEvent.click(within(radar).getByRole("button", {name: /查看 513100.SH/}));
  const drawer = await screen.findByRole("dialog", {name: "个股 K 线与诊断"}, slowHost);
  expect(await within(drawer).findByText("份额拆分 1:5")).toBeVisible();
  expect(transport.mock.calls.some(([r]) => r.url.includes("/market/kline/513100.SH"))).toBe(true);
});

it("renders the three-pillar observation, QDII notice and collapsed archive", async () => {
  mount("/research");
  fireEvent.click(await screen.findByRole("button", {name:"影子策略总览"}, slowHost));
  const panel = await screen.findByRole("region", {name: /下一代全天候三柱并行观察/}, slowHost);
  expect(await within(panel).findByText("侧车报价待同步")).toBeVisible();
  expect(within(panel).getByText(/13.75%.*-14.15%/)).toBeVisible();
  expect(within(panel).getByText(/买入前请核对券商 IOPV/)).toBeVisible();
  expect(within(panel).getByText("2026-11-30")).toBeVisible();
  expect(within(panel).getByText("Phase 12 归档观察线").closest("details")).not.toHaveAttribute("open");
  fireEvent.click(within(panel).getByRole("button", {name: /查看 513100.SH/}));
  expect(await screen.findByText("份额拆分 1:5")).toBeVisible();
});

it("shows signed macro forecast baselines and matured monthly scores", async () => {
  mount("/accuracy");
  const macroAccuracy = await screen.findByRole("region", {name: "全球压舱柱月度胜率"}, slowHost);
  expect(within(macroAccuracy).getByText(/11年 64.79% \/ OOS 68.89%/)).toBeVisible();
  expect(within(macroAccuracy).getByText("跑赢")).toBeVisible();
});

it.each([["/wallet","保存快照"],["/ops","提交任务"]])("shows the read-only hint and disables writes at %s", async (path, submit) => {
  mount(path);
  expect(await screen.findByText("当前容器为只读保护模式",{},slowHost)).toBeVisible();
  expect(screen.getByRole("button",{name:submit})).toBeDisabled();
});
