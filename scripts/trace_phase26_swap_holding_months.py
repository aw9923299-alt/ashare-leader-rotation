"""Attribute every locked March-swap placebo path to P0 holding months."""

import argparse
import csv
from math import isclose
from pathlib import Path
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.lake.offline import digest, dump, load
from scripts import run_phase26_std_turn_ablation as p0
from scripts import trace_phase26_placebo_march_swap as march

OUT = march.OUT / "holding_month_attribution"
DECEMBER = "2025-12"
SIZES = (1, 3, 5)
QUANTILES = (("p05", .05), ("p25", .25), ("median", .50), ("p75", .75), ("p95", .95))


def describe(values):
    return {name: float(np.quantile(values, q)) for name, q in QUANTILES} | {"mean": float(np.mean(values))}


class MonthPaths:
    def __init__(self):
        self.months = None
        self.draws, self.contributions, self.endpoints = [], [], []

    def record(self, draw, days, first, end, matched, a, b):
        boundaries = sorted({first, end, *(i + 1 for i in matched if first <= i + 1 < end)})
        months = [dict(month=days[i][:7], opening=days[i], last=days[j-1], sessions=j-i)
                  for i, j in zip(boundaries, boundaries[1:])]
        if len({m["month"] for m in months}) != len(months):
            raise ValueError("The P0 schedule has more than one holding interval in an execution month")
        if self.months is None:
            self.months = months
        if months != self.months or len(a) != len(b) or len(a) != end-first+1:
            raise ValueError("The P0 holding windows or daily paths do not align")
        edges = np.asarray(boundaries) - first
        left, right = a[edges], b[edges]
        scale = 100 * 242 / (end-first)
        values = scale * np.diff(np.log(right) - np.log(left))
        self.draws.append(draw)
        self.contributions.append(values)
        self.endpoints.append((left, right))

    def rows(self):
        for draw, contributions, (a, b) in zip(self.draws, self.contributions, self.endpoints, strict=True):
            for i, month in enumerate(self.months):
                yield dict(draw=draw, **month, a_prior_nav_cents=int(a[i]), a_end_nav_cents=int(a[i+1]),
                           swapped_prior_nav_cents=int(b[i]), swapped_end_nav_cents=int(b[i+1]),
                           contribution_pp=float(contributions[i]))


def stats(paths):
    values = np.array(paths.contributions)
    full = values.sum(axis=1)
    # Rank signed contributions within each draw. Stable sorting settles exact ties by month.
    path_order = np.argsort(-values, axis=1, kind="stable")
    ranks = np.argsort(path_order, axis=1) + 1
    means = values.mean(axis=0)
    common_order = np.argsort(-means, kind="stable")
    median_order = np.argsort(-np.median(values, axis=0), kind="stable")
    mean_ranks = np.argsort(common_order) + 1
    median_ranks = np.argsort(median_order) + 1
    aggregated = []
    for j, month in enumerate(paths.months):
        col = values[:, j]
        residual = full - col
        aggregated.append(dict(**month, **describe(col), positive_draws=int((col>0).sum()),
                               top1_draws=int((ranks[:, j]==1).sum()), top3_draws=int((ranks[:, j]<=3).sum()),
                               median_within_draw_rank=float(np.median(ranks[:, j])), mean_rank=int(mean_ranks[j]),
                               median_rank=int(median_ranks[j]), remaining_median=float(np.median(residual))))
    dec = next(j for j, month in enumerate(paths.months) if month["month"] == DECEMBER)
    dec_values = values[:, dec]
    dec_positive, dec_negative = dec_values[dec_values > 0], dec_values[dec_values < 0]
    residual = full - dec_values
    median_draw = int(np.argmin(abs(full - np.median(full))))
    december = aggregated[dec] | dict(remaining=describe(residual), remaining_positive_draws=int((residual > 0).sum()),
         positive_median=float(np.median(dec_positive)) if len(dec_positive) else None,
         negative_draws=len(dec_negative), negative_median=float(np.median(dec_negative)) if len(dec_negative) else None,
         median_full_draw=paths.draws[median_draw], median_full_draw_contribution=float(dec_values[median_draw]))

    positive = np.maximum(values, 0.)
    positive_by_rank = np.take_along_axis(positive, path_order, axis=1)
    positive_total = positive.sum(axis=1)
    gross_abs = np.abs(values)
    largest_abs = -np.sort(-gross_abs, axis=1)
    concentrations = []
    for k in SIZES:
        best = common_order[:k]
        common = values[:, best].sum(axis=1)
        own = positive_by_rank[:, :k].sum(axis=1)
        concentrations.append(dict(k=k, common_months=[paths.months[j]["month"] for j in best],
                                   common_contribution=describe(common), common_remaining=describe(full - common),
                                   common_fraction_of_mean=float(common.mean() / full.mean()),
                                   own_positive_share=describe((100 * own / positive_total)[positive_total > 0]),
                                   own_absolute_share=describe(100 * largest_abs[:, :k].sum(axis=1) / gross_abs.sum(axis=1)),
                                   own_remaining=describe(full - own)))
    return aggregated, dict(full=describe(full), december=december, concentration=concentrations)


def archive_identity():
    return {path.name: digest(path) for path in sorted(march.OUT.iterdir()) if path.is_file()}


def check_archive(paths, rows):
    with (march.OUT / "paired_draws.csv").open(encoding="utf-8", newline="") as stream:
        stored = list(csv.DictReader(stream))
    for draw, contributions, row, old in zip(paths.draws, paths.contributions, rows, stored, strict=True):
        if draw != row["draw"] or draw != int(old["draw"]):
            raise ValueError("Draw IDs differ from the March swap archive")
        if any(not isclose(row[k], float(old[k]), rel_tol=0, abs_tol=1e-14)
               for k in ("original_delta_g", "swapped_delta_g", "change_delta_g")):
            raise ValueError(f"Draw {draw} differs from the archived March swap")
        if any(row[k] != int(old[k]) for k in ("nav_before_open_cents", "swapped_nav_month_end_cents", "swapped_nav_oos_end_cents")):
            raise ValueError(f"Draw {draw} differs from the archived ledger in cents")
        if not isclose(float(contributions.sum()), 100 * row["swapped_delta_g"], rel_tol=0, abs_tol=1e-11):
            raise ValueError(f"Draw {draw} monthly contributions do not add to the full holdout Δg")


def report(result, monthly):
    dec = result["december"]
    fixed_three = next(row for row in result["concentration"] if row["k"] == 3)
    lines = ["# P0 换回 2023-03-31 排序后的持有月归因", "",
             f"45 万档 `NO_GATE` 的 199 条路径全窗 Δg 中位数为 **{result['full']['median']:+.4f} pp/年**。"
             f"2025 年 12 月的贡献中位数为 **{dec['median']:+.4f} pp/年**，"
             f"贡献为正的有 {dec['positive_draws']}/199 条。逐条扣除该月后，全窗中位数为 **{dec['remaining']['median']:+.4f} pp/年**。", "",
             "基准为签发的 A 臂。每个持有月从信号的下一开盘会话算到下次开盘前一交易日。"
             "保留 2023 年 1 月的带仓短段和 2026 年 11 月的区间末短段。贡献为该月相对对数收益乘 242/926，"
             "并以百分点/年表示。每条路径的各月贡献可加回其全窗 Δg。下文的扣除是在收益归因中移除对应项，持仓路径采用原回放。", "",
             "## 2025 年 12 月", "",
             f"覆盖 {dec['opening']} 至 {dec['last']} 的 {dec['sessions']} 个会话。按各月跨抽样均值排名第 {dec['mean_rank']}，"
             f"按中位数排名第 {dec['median_rank']}。有 {dec['top1_draws']} 条路径将该月排第一，"
             f"有 {dec['top3_draws']} 条排在前三。该月落在各路径中的贡献名次中位数为 {dec['median_within_draw_rank']:g}。",
             f"扣除 12 月后仍有 {dec['remaining_positive_draws']}/199 条路径全窗增量为正。"
             f"全窗中位抽样 #{dec['median_full_draw']} 的 12 月贡献为 {dec['median_full_draw_contribution']:+.4f} pp/年。", "",
             "| 口径 | P05 | P25 | 中位数 | P75 | P95 | 均值 |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
             dist_row("12 月贡献", dec), dist_row("全窗扣除 12 月", dec["remaining"]), ""]
    if dec["positive_median"] is not None and dec["negative_median"] is not None:
        lines += [f"12 月正贡献组中位数为 {dec['positive_median']:+.4f} pp/年，"
                  f"{dec['negative_draws']} 条负贡献路径的中位数为 {dec['negative_median']:+.4f} pp/年。", ""]
    lines += ["## 集中度", "",
             f"跨抽样的净增量集中在 { '、'.join(fixed_three['common_months']) }。这三个月贡献了全窗均值的 "
             f"{fixed_three['common_fraction_of_mean']:.1%}，逐条扣除后中位 Δg 剩 {fixed_three['common_remaining']['median']:+.4f} pp/年。"
             f"逐条最大的三个绝对月贡献合计占各自绝对贡献的 {fixed_three['own_absolute_share']['median']:.1f}%（中位数）。", "",
             "固定月份按跨抽样平均贡献由高至低选取。均值占比以固定月份贡献均值除以全窗 Δg 均值，负贡献月份会影响该比率。"
             "逐条前三或前五按各自路径排序，因此各抽样可对应不同日期。", "",
             "| K | 固定月份 | 固定月份占全窗均值 | 剔除固定月份后的中位 Δg | 逐条最高 K 个正贡献占正贡献合计（中位数） | "
             "逐条最大 K 个绝对贡献占绝对贡献合计（中位数） | 剔除逐条最高 K 个正贡献后的中位 Δg |",
             "| ---: | --- | ---: | ---: | ---: | ---: | ---: |"]
    for row in result["concentration"]:
        lines.append(f"| {row['k']} | {'、'.join(row['common_months'])} | {row['common_fraction_of_mean']:.1%} | "
                     f"{row['common_remaining']['median']:+.4f} | {row['own_positive_share']['median']:.1f}% | "
                     f"{row['own_absolute_share']['median']:.1f}% | {row['own_remaining']['median']:+.4f} |")
    lines += ["", "## 各持有月在 199 条路径间的贡献分布", "",
              "| 持有月 | P05 | P25 | 中位数 | P75 | P95 | 均值 | 正贡献条数 | 排进前三条数 |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in monthly:
        line = dist_row(row["month"], row)
        lines.append(f"{line} {row['positive_draws']} | {row['top3_draws']} |")
    lines += ["", "结果仅用于这批历史抽样的归因。", "",
              "[逐月分布](monthly_distribution.csv) · [逐抽样逐月贡献及权益端点](draw_month_contributions.csv) · [校验摘要](summary.json)", ""]
    return "\n".join(lines)


def dist_row(label, row):
    values = " | ".join(f"{row[k]:+.4f}" for k in ("p05", "p25", "median", "p75", "p95", "mean"))
    return f"| {label} | {values} |"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    out = parser.parse_args().out.resolve()
    require_runtime_guard()
    if out.exists():
        parser.error("Choose a new analysis directory")
    paths = MonthPaths()
    protected = archive_identity()
    with forbid_http() as audit:
        rows, source = march.evaluate(observe_swapped=paths.record)
        check_archive(paths, rows)
        if audit["market_http_requests"] or protected != archive_identity():
            raise ValueError("Market HTTP was attempted or the March swap artifacts changed")
    monthly, result = stats(paths)
    if not isclose(result["full"]["median"], 100 * source["swapped"]["null_median"], rel_tol=0, abs_tol=1e-11):
        raise ValueError("Holding-month attribution differs from the archived March swap median")
    out.mkdir(parents=True, exist_ok=False)
    p0.write_table(out / "monthly_distribution.csv", monthly)
    p0.write_table(out / "draw_month_contributions.csv", list(paths.rows()))
    dump(out / "summary.json", result | dict(draws=len(rows), holding_months=len(monthly),
         march_swap_sha256=protected, source_p0_sha256=source["p0_sha256"], frozen_sha256=source["frozen_sha256"],
         market_coverage=source["market_coverage"], market_http_requests=0))
    (out / "report.md").write_text(report(result, monthly), encoding="utf-8", newline="\n")
    print(f"Verified {len(rows)} paths and {len(monthly)} holding months. Attribution written to {out}", flush=True)


if __name__ == "__main__":
    main()
