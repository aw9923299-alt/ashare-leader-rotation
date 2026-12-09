"""Attribute the four P0 rank replacements to the original holding windows."""

import argparse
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
from scripts import trace_phase26_double_swap_holding_months as double_months
from scripts import trace_phase26_placebo_december_swap as december
from scripts import trace_phase26_placebo_march_swap as march
from scripts import trace_phase26_placebo_may_swaps as may
from scripts import trace_phase26_swap_holding_months as months

OUT = may.OUT / "holding_month_attribution"
FOCUS = "2026-11"


def protected_inputs():
    return may.protected_inputs() | {
        path.relative_to(p0.OUT).as_posix(): digest(path)
        for path in (may.OUT / "paired_draws.csv", may.OUT / "summary.json", may.OUT / "report.md")
    }


def validate(paths, replays, archived):
    if paths.draws != sorted(archived):
        raise ValueError("The four-replacement draw IDs do not match the archive")
    for draw, contributions, (a, b), replay in zip(
            paths.draws, paths.contributions, paths.endpoints, replays, strict=True):
        prior = archived[draw]
        if draw != replay["draw"] or not isclose(replay["four_swap_delta_g"], float(prior["four_swap_delta_g"]),
                                                rel_tol=0, abs_tol=1e-14):
            raise ValueError(f"Draw {draw} differs from the archived four-replacement portfolio")
        if (int(a[-1]), int(b[-1])) != (int(prior["a_nav_oos_end_cents"]), int(prior["four_nav_oos_end_cents"])):
            raise ValueError(f"Draw {draw} differs from the archived final equity endpoints")
        if not isclose(sum(contributions), 100 * float(prior["four_swap_delta_g"]), rel_tol=0, abs_tol=1e-11):
            raise ValueError(f"Draw {draw} holding-month contributions do not add to the archived Δg")


def november_stats(paths, distributions):
    index = next(i for i, row in enumerate(distributions) if row["month"] == FOCUS)
    values = np.asarray(paths.contributions)
    full = values.sum(axis=1)
    november = values[:, index]
    remaining = full - november
    rows = [dict(draw=draw, full_delta_g_pp=float(x), november_2026_pp=float(y), without_november_pp=float(z))
            for draw, x, y, z in zip(paths.draws, full, november, remaining, strict=True)]
    focus = distributions[index] | dict(remaining=months.describe(remaining),
        remaining_positive_draws=int((remaining > 0).sum()), full_positive_draws=int((full > 0).sum()),
        median_change=float(np.median(remaining) - np.median(full)))
    return rows, focus


def report(summary, distributions):
    full, focus = summary["full"], summary["november"]
    fixed = next(row for row in summary["concentration"] if row["k"] == 3)
    draws = summary["draws"]
    lines = ["# P0 四次换回后的持有月归因", "",
             f"45 万档 `NO_GATE` 的 {draws} 条四次换回路径，全窗 Δg 中位数为 **{full['median']:+.4f} pp/年**。"
             f"逐条扣除 2026 年 11 月的贡献后，中位数为 **{focus['remaining']['median']:+.4f} pp/年**，"
             f"变化 **{focus['median_change']:+.4f} pp/年**。全窗为正的路径从 "
             f"{focus['full_positive_draws']}/{draws} 条变为 {focus['remaining_positive_draws']}/{draws} 条。", "",
             f"沿用 P0 的 A 臂、种子 {summary['seed']} 的原始抽样和四次真实 B 排序换回 "
             f"{'、'.join(summary['replacement_signals'])}。持有月从信号后的第一个交易日开始，以起点前和终点的收盘权益计量。"
             f"持有月按原换仓日程划分，并在 {summary['oos']['first']} 至 {summary['oos']['last']} 的留出窗边界截断。"
             f"每月相对对数收益按 242/{summary['oos']['sessions']} 折算为百分点/年，各月可逐条加总至全窗 Δg。"
             "扣除 11 月时保留原持仓、成交及年化分母，在同一条路径相减后再取中位数。", "",
             "## 2026 年 11 月", "",
             f"持有窗口为 {focus['opening']} 至 {focus['last']}，共 {focus['sessions']} 个会话。"
             f"正贡献有 {focus['positive_draws']}/{draws} 条，在各自路径内排进前三有 {focus['top3_draws']} 条。"
             f"该月跨抽样均值排第 {focus['mean_rank']}，中位数排第 {focus['median_rank']}。", "",
             "| 口径 | P05 | P25 | 中位数 | P75 | P95 | 均值 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
             months.dist_row("四次换回全窗 Δg", full),
             months.dist_row("2026-11 贡献", focus),
             months.dist_row("全窗逐条扣除 2026-11", focus["remaining"]), "",
             "## 集中度", "",
             f"跨抽样平均贡献最高的三个月为 {'、'.join(fixed['common_months'])}，"
             f"合计平均贡献 {fixed['common_contribution']['mean']:+.4f} pp/年。"
             f"其他月的平均贡献合计 {fixed['common_remaining']['mean']:+.4f} pp/年，"
             f"相加后的全窗均值为 {full['mean']:+.4f} pp/年。"
             f"各路径最大的三个绝对月贡献占各自绝对贡献合计的中位数为 {fixed['own_absolute_share']['median']:.1f}%。", "",
             "| K | 固定均值最高月份 | 合计平均贡献 | 逐条扣除后的中位 Δg | 逐条最大 K 月占绝对贡献（中位数） |",
             "| ---: | --- | ---: | ---: | ---: |"]
    for row in summary["concentration"]:
        lines.append(f"| {row['k']} | {'、'.join(row['common_months'])} | {row['common_contribution']['mean']:+.4f} | "
                     f"{row['common_remaining']['median']:+.4f} | {row['own_absolute_share']['median']:.1f}% |")
    lines += ["", "## 各持有月在 199 条路径间的贡献分布", "",
              "| 持有月 | P05 | P25 | 中位数 | P75 | P95 | 均值 | 正贡献条数 | 排进前三条数 |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in distributions:
        lines.append(f"{months.dist_row(row['month'], row)} {row['positive_draws']} | {row['top3_draws']} |")
    lines += ["", "结果仅用于历史归因。", "",
              "[各月贡献分布](monthly_distribution.csv) · [逐路径逐月贡献](draw_month_contributions.csv) · "
              "[逐条扣除 11 月](without_november.csv) · [核验摘要](summary.json)", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    out = parser.parse_args().out.resolve()
    require_runtime_guard()
    if out.exists():
        parser.error("Choose a new attribution directory")

    protected = protected_inputs()
    archived = double_months.draw_archive(may.OUT / "paired_draws.csv")
    archive_summary = load(may.OUT / "summary.json")
    previous = double_months.draw_archive(december.OUT / "paired_draws.csv")
    attribution = double_months.draw_archive(double_months.OUT / "without_both_mays.csv")
    month_archive = {
        (int(row["draw"]), row["month"]): row
        for row in december.read_rows(double_months.OUT / "draw_month_contributions.csv")
        if row["month"] in double_months.FOCUS
    }
    paths = months.MonthPaths()
    paired = may.PairedPaths(previous, attribution, month_archive, observe_four=paths.record)
    with forbid_http() as audit:
        _, source = march.evaluate(observe_ranked=paired.record)
        validate(paths, paired.rows, archived)
        if audit["market_http_requests"] or protected != protected_inputs():
            raise ValueError("Market HTTP was attempted or protected source artifacts changed")

    distributions, result = months.stats(paths)
    removals, focus = november_stats(paths, distributions)
    if not isclose(result["full"]["median"], 100 * archive_summary["four_swap"]["null_median"],
                   rel_tol=0, abs_tol=1e-11):
        raise ValueError("The full-window median differs from the archived four replacement")
    summary = dict(full=result["full"], concentration=result["concentration"], november=focus,
                   draws=len(paths.draws), holding_months=len(distributions), seed=source["seed"],
                   capital_rmb=source["capital_rmb"], gate=march.GATE,
                   replacement_signals=archive_summary["replacement_signals"],
                   oos=dict(first=source["oos_first"], last=source["oos_last"], sessions=source["oos_sessions"]),
                   protected_input_sha256=protected, source_p0_sha256=source["p0_sha256"],
                   frozen_sha256=source["frozen_sha256"], market_coverage=source["market_coverage"],
                   market_http_requests=audit["market_http_requests"])
    out.mkdir(parents=True, exist_ok=False)
    p0.write_table(out / "monthly_distribution.csv", distributions)
    p0.write_table(out / "draw_month_contributions.csv", list(paths.rows()))
    p0.write_table(out / "without_november.csv", removals)
    dump(out / "summary.json", summary)
    (out / "report.md").write_text(report(summary, distributions), encoding="utf-8", newline="\n")
    print(f"Verified {len(paths.draws)} paths across {len(distributions)} holding months. Wrote {out}", flush=True)


if __name__ == "__main__":
    main()
