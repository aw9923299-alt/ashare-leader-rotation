"""Attribute the two-signal replacement to each locked P0 holding month."""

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
from scripts import trace_phase26_placebo_december_swap as december
from scripts import trace_phase26_placebo_march_swap as march
from scripts import trace_phase26_swap_holding_months as monthly

OUT = december.OUT / "holding_month_attribution"
FOCUS = ("2023-05", "2026-05")


def protected_inputs():
    return december.input_identity() | {
        path.relative_to(p0.OUT).as_posix(): digest(path)
        for path in sorted(december.OUT.iterdir()) if path.is_file()
    }


def draw_archive(path):
    rows = december.read_rows(path)
    result = {int(row["draw"]): row for row in rows}
    if len(rows) != p0.MECH_DRAWS or sorted(result) != list(range(1, p0.MECH_DRAWS + 1)):
        raise ValueError(f"Incomplete or duplicated draw archive: {path}")
    return result


def validate(paths, replays, old, prior_months):
    before_dec = {(int(r["draw"]), r["month"]): r for r in prior_months if r["month"] < monthly.DECEMBER}
    expected = {r["draw"]: r for r in replays}
    for draw, contributions in zip(paths.draws, paths.contributions, strict=True):
        new, archived = expected[draw], old[draw]
        if any(not isclose(new[k], float(archived[k]), rel_tol=0, abs_tol=1e-14)
               for k in ("march_only_delta_g", "double_swap_delta_g", "december_after_swap_g")):
            raise ValueError(f"The replay of draw {draw} differs from the archived double replacement")
        if any(new[k] != int(archived[k]) for k in ("shared_nav_before_december_cents", "double_nav_december_end_cents",
                                                     "double_nav_oos_end_cents")):
            raise ValueError(f"The equity endpoints of draw {draw} differ from the double replacement")
        if not isclose(sum(contributions), 100 * new["double_swap_delta_g"], rel_tol=0, abs_tol=1e-11):
            raise ValueError(f"Holding-month contributions do not add to the full Δg for draw {draw}")
    for row in paths.rows():
        draw, month = row["draw"], row["month"]
        if month < monthly.DECEMBER:
            archived = before_dec[draw, month]
            if not isclose(row["contribution_pp"], float(archived["contribution_pp"]), rel_tol=0, abs_tol=1e-11):
                raise ValueError(f"A pre-December contribution changed on draw {draw} in {month}")
            if any(row[k] != int(archived[k]) for k in ("a_prior_nav_cents", "a_end_nav_cents",
                                                       "swapped_prior_nav_cents", "swapped_end_nav_cents")):
                raise ValueError(f"A pre-December equity endpoint changed on draw {draw} in {month}")
        elif month == monthly.DECEMBER:
            if not isclose(row["contribution_pp"], 100 * expected[draw]["december_after_swap_g"], rel_tol=0, abs_tol=1e-11):
                raise ValueError(f"The December holding-month contribution differs on draw {draw}")


def focus_stats(paths, distributions, prior_months):
    values = np.array(paths.contributions)
    full = values.sum(axis=1)
    indexes = [next(j for j, row in enumerate(paths.months) if row["month"] == key) for key in FOCUS]
    joint = values[:, indexes].sum(axis=1)
    leftover = full - joint
    prior = {(int(r["draw"]), r["month"]): float(r["contribution_pp"]) for r in prior_months if r["month"] in FOCUS}
    focus = {}
    for key, j in zip(FOCUS, indexes, strict=True):
        col = values[:, j]
        paired_change = col - np.array([prior[draw, key] for draw in paths.draws])
        focus[key] = distributions[j] | dict(march_only=monthly.describe([prior[draw, key] for draw in paths.draws]),
            paired_change=monthly.describe(paired_change), changed_draws=int((abs(paired_change) > 1e-11).sum()))
    rows = [dict(draw=draw, full_delta_g_pp=float(x), may_2023_pp=float(a), may_2026_pp=float(b),
                 combined_mays_pp=float(c), without_both_mays_pp=float(y))
            for draw, x, a, b, c, y in zip(paths.draws, full, values[:, indexes[0]], values[:, indexes[1]], joint, leftover, strict=True)]
    return rows, dict(months=focus, joint=monthly.describe(joint), without_both=monthly.describe(leftover),
                      joint_fraction_of_mean=float(joint.mean() / full.mean()),
                      remaining_positive_draws=int((leftover > 0).sum()),
                      median_difference=float(np.median(leftover) - np.median(full)))


def report(result, distributions):
    full, focus = result["full"], result["focus"]
    fixed = next(row for row in result["concentration"] if row["k"] == 3)
    lines = ["# P0 双月换回后的持有月归因", "",
             f"45 万档 `NO_GATE` 的 199 条双月换回路径，全窗 Δg 中位数为 **{full['median']:+.4f} pp/年**。"
             f"逐条扣除 2023 年 5 月和 2026 年 5 月后，中位数为 **{focus['without_both']['median']:+.4f} pp/年**，"
             f"变化 **{focus['median_difference']:+.4f} pp/年**。扣除后有 {focus['remaining_positive_draws']}/199 条仍为正。", "",
             "沿用 P0 的 A 臂、199 个原抽样及完整 926 会话。持有月从信号后的首个开盘至下一个持有月开盘前。"
             "每月相对对数收益以 242/926 折算为百分点/年，可逐条加总至全窗 Δg。"
             "扣除月份指移除对应的收益贡献，保留实际重放的持仓与交易路径。", "",
             "## 两个五月", "",
             "| 口径 | P05 | P25 | 中位数 | P75 | P95 | 均值 |", "| --- | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for label, item in (*focus["months"].items(), ("两个五月合计", focus["joint"]), ("全窗扣除两个五月", focus["without_both"])):
        lines.append(monthly.dist_row(label, item))
    lines.append("")
    for key, row in focus["months"].items():
        lines.append(f"- {key} 覆盖 {row['opening']} 至 {row['last']}，共 {row['sessions']} 会话。"
                     f"正贡献 {row['positive_draws']}/199 条，排进各自路径前三 {row['top3_draws']} 条，"
                     f"跨抽样均值排名第 {row['mean_rank']}。相对只换回 2023-03-31 的归档，"
                     f"{row['changed_draws']} 条路径的当月贡献发生变化，配对变化中位数为 {row['paired_change']['median']:+.4f} pp/年。")
    lines += ["", "## 集中度", "",
              f"两个五月合计贡献占全窗平均净增量的 {focus['joint_fraction_of_mean']:.1%}。"
              f"均值最高的三个月为 {'、'.join(fixed['common_months'])}，占全窗平均净增量的 "
              f"{fixed['common_fraction_of_mean']:.1%}，逐条扣除后的中位 Δg 为 {fixed['common_remaining']['median']:+.4f} pp/年。"
              f"逐条最大的三个绝对月贡献占各自绝对贡献合计的中位数为 {fixed['own_absolute_share']['median']:.1f}%。", "",
              "固定月份按跨抽样平均贡献排序，均值占比的分母为全窗平均净增量。逐条前 K 月则由各路径分别排序。", "",
              "| K | 固定均值最高月份 | 占全窗平均净增量 | 去掉固定月份后的中位 Δg | "
              "逐条最大 K 月占绝对贡献（中位数） | 去掉逐条最高 K 个正贡献后的中位 Δg |",
              "| ---: | --- | ---: | ---: | ---: | ---: |"]
    for row in result["concentration"]:
        lines.append(f"| {row['k']} | {'、'.join(row['common_months'])} | {row['common_fraction_of_mean']:.1%} | "
                     f"{row['common_remaining']['median']:+.4f} | {row['own_absolute_share']['median']:.1f}% | "
                     f"{row['own_remaining']['median']:+.4f} |")
    lines += ["", "## 各持有月在 199 条路径间的贡献分布", "",
              "| 持有月 | P05 | P25 | 中位数 | P75 | P95 | 均值 | 正贡献条数 | 排进前三条数 |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for row in distributions:
        lines.append(f"{monthly.dist_row(row['month'], row)} {row['positive_draws']} | {row['top3_draws']} |")
    lines += ["", "结果仅用于历史归因。", "",
              "[各月贡献分布](monthly_distribution.csv) · [逐路径逐月贡献](draw_month_contributions.csv) · "
              "[逐条扣除两个五月](without_both_mays.csv) · [核验摘要](summary.json)", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    out = parser.parse_args().out.resolve()
    require_runtime_guard()
    if out.exists():
        parser.error("Choose a new attribution directory")
    protected = protected_inputs()
    old_march = draw_archive(march.OUT / "paired_draws.csv")
    old_double = draw_archive(december.OUT / "paired_draws.csv")
    old_months = december.read_rows(monthly.OUT / "draw_month_contributions.csv")
    dec_archive = {int(r["draw"]): r for r in old_months if r["month"] == monthly.DECEMBER}
    paths = monthly.MonthPaths()
    paired = december.PairedPaths(old_march, dec_archive, observe_double=paths.record)
    with forbid_http() as audit:
        _, source = march.evaluate(checkpoint_signal=december.SECOND_SIGNAL, observe_checkpoint=paired.record)
        validate(paths, paired.rows, old_double, old_months)
        if audit["market_http_requests"] or protected != protected_inputs():
            raise ValueError("Market HTTP was attempted or protected source artifacts changed")
    distributions, result = monthly.stats(paths)
    removals, focus = focus_stats(paths, distributions, old_months)
    archive = load(december.OUT / "summary.json")
    if not isclose(result["full"]["median"], 100*archive["double_swap"]["null_median"], rel_tol=0, abs_tol=1e-11):
        raise ValueError("The full-window median differs from the archived double replacement")
    summary = {k: result[k] for k in ("full", "concentration")} | dict(focus=focus, draws=len(paths.draws),
              holding_months=len(distributions), oos=paired.window, protected_input_sha256=protected,
              source_p0_sha256=source["p0_sha256"], frozen_sha256=source["frozen_sha256"],
              market_coverage=source["market_coverage"], market_http_requests=0)
    out.mkdir(parents=True, exist_ok=False)
    p0.write_table(out / "monthly_distribution.csv", distributions)
    p0.write_table(out / "draw_month_contributions.csv", list(paths.rows()))
    p0.write_table(out / "without_both_mays.csv", removals)
    dump(out / "summary.json", summary)
    (out / "report.md").write_text(report(summary, distributions), encoding="utf-8", newline="\n")
    print(f"Verified {len(paths.draws)} paths across {len(distributions)} holding months. Wrote {out}", flush=True)


if __name__ == "__main__":
    main()
