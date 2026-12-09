"""Compare four actual P0 rank replacements with subtracting the two May contributions."""

import argparse
from math import isclose, log
from pathlib import Path
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.lake.offline import digest, dump, load
from research.v2.phase26_std_turn import annual_log_difference, mc_summary
from scripts import run_phase26_std_turn_ablation as p0
from scripts import trace_phase26_double_swap_holding_months as monthly
from scripts import trace_phase26_placebo_december_swap as december
from scripts import trace_phase26_placebo_march_swap as march

OUT = december.OUT / "may_2023_2026_rank_swaps"
MAY_SIGNALS = ("2023-04-28", "2026-04-30")


def protected_inputs():
    return monthly.protected_inputs() | {path.relative_to(p0.OUT).as_posix(): digest(path) for path in (
        monthly.OUT / "without_both_mays.csv", monthly.OUT / "draw_month_contributions.csv", monthly.OUT / "summary.json")}


class PairedPaths:
    def __init__(self, previous, attribution, month_archive, *, observe_four=None):
        self.previous = previous
        self.attribution = attribution
        self.month_archive = month_archive
        self.observe_four = observe_four
        self.rows = []
        self.windows = []

    def record(self, draw, days, first, end, matched, baseline, before_march, march_ranks, real_b):
        may_signals = [days.index(day) for day in MAY_SIGNALS]
        double_signal = days.index(december.SECOND_SIGNAL)
        if any(i not in matched or not first <= i + 1 < end for i in (*may_signals, double_signal)):
            raise ValueError("A requested replacement is outside the registered decision calendar")
        if any(march_ranks[i].keys() != real_b[i].keys() for i in (*may_signals, double_signal)):
            raise ValueError(f"Candidate universe differs on draw {draw}")
        openings = [i + 1 for i in may_signals]
        stops = [min((i + 1 for i in matched if i + 1 > start), default=end) for start in openings]
        windows = [dict(signal=days[signal], opening=days[start], last=days[stop - 1], sessions=stop - start)
                   for signal, start, stop in zip(may_signals, openings, stops, strict=True)]
        if not self.windows:
            self.windows = windows
        if self.windows != windows:
            raise ValueError("May holding windows differ across draws")

        double_ranks = march_ranks | {double_signal: real_b[double_signal]}
        four_ranks = double_ranks | {i: real_b[i] for i in may_signals}
        # Both replay branches inherit the entire ledger through the first May signal date.
        before_may = march.branch(before_march, days.index(march.SIGNAL) + 1, openings[0], double_ranks)
        double = march.branch(before_may, openings[0], end, double_ranks)
        four = march.branch(before_may, openings[0], end, four_ranks)
        a, b = (p0.equity_path(run, first) for run in (double, four))
        prefix = openings[0] - first + 1
        if not np.array_equal(a[:prefix], b[:prefix]):
            raise ValueError(f"Draw {draw} diverges before the first May replacement")

        archived = self.previous[draw]
        focus = self.attribution[draw]
        old = annual_log_difference(baseline, a)
        new = annual_log_difference(baseline, b)
        if int(a[-1]) != int(archived["double_nav_oos_end_cents"]) or not isclose(
                old, float(archived["double_swap_delta_g"]), rel_tol=0, abs_tol=1e-14):
            raise ValueError(f"Draw {draw} differs from the published two-replacement portfolio")
        scale = 242 / (end - first)
        row = dict(draw=draw, double_swap_delta_g=old, four_swap_delta_g=new,
                   a_nav_oos_end_cents=int(baseline[-1]), double_nav_oos_end_cents=int(a[-1]), four_nav_oos_end_cents=int(b[-1]))
        before_mays, after_mays = [], []
        for j, (start, stop, month) in enumerate(zip(openings, stops, monthly.FOCUS, strict=True)):
            prior = self.month_archive[draw, month]
            i, k = start - first, stop - first
            a0, a1, b0, b1 = int(a[i]), int(a[k]), int(b[i]), int(b[k])
            ref0, ref1 = int(baseline[i]), int(baseline[k])
            expected = (prior["swapped_prior_nav_cents"], prior["swapped_end_nav_cents"],
                        prior["a_prior_nav_cents"], prior["a_end_nav_cents"])
            if (a0, a1, ref0, ref1) != tuple(map(int, expected)) or (days[start], days[stop-1]) != (prior["opening"], prior["last"]):
                raise ValueError(f"Draw {draw}, {month} differs from the archived equity endpoints")
            reference = log(ref1 / ref0)
            before_g = scale * (log(a1 / a0) - reference)
            after_g = scale * (log(b1 / b0) - reference)
            if not isclose(before_g, float(prior["contribution_pp"]) / 100, rel_tol=0, abs_tol=1e-14):
                raise ValueError(f"Draw {draw}, {month} differs from the archived monthly contribution")
            before_mays.append(before_g)
            after_mays.append(after_g)
            key = "may_2023" if j == 0 else "may_2026"
            row.update({f"double_{key}_g": before_g, f"four_{key}_g": after_g,
                        f"a_{key}_prior_cents": ref0, f"a_{key}_end_cents": ref1,
                        f"double_{key}_prior_cents": a0, f"double_{key}_end_cents": a1,
                        f"four_{key}_prior_cents": b0, f"four_{key}_end_cents": b1})
        subtracted = old - sum(before_mays)
        if not isclose(subtracted, float(focus["without_both_mays_pp"]) / 100, rel_tol=0, abs_tol=1e-14):
            raise ValueError(f"Draw {draw} differs from archived two-May subtraction")
        row.update(mays_subtracted_delta_g=subtracted, change_vs_double_g=new-old,
                   change_vs_subtraction_g=new-subtracted,
                   four_mays_contribution_g=sum(after_mays), outside_mays_change_g=new-subtracted-sum(after_mays))
        self.rows.append(row)
        if self.observe_four is not None:
            self.observe_four(draw, days, first, end, matched, baseline, b)


def summarize(paths, source, double, mays):
    observed = source["observed_real_b_delta_g"]
    fields = {"double_swap": "double_swap_delta_g", "subtracted": "mays_subtracted_delta_g", "four_swap": "four_swap_delta_g"}
    values = {name: np.array([row[field] for row in paths.rows]) for name, field in fields.items()}
    result = {name: mc_summary(observed, draws) | {"mean": float(np.mean(draws))} for name, draws in values.items()}
    if (len(paths.rows) != p0.MECH_DRAWS or any(result["double_swap"][k] != v for k, v in double["double_swap"].items())
            or not isclose(100 * result["subtracted"]["null_median"], mays["focus"]["without_both"]["median"], rel_tol=0, abs_tol=1e-11)):
        raise ValueError("The two published comparison distributions did not reconcile")
    return result | dict(observed_real_b_delta_g=observed, seed=source["seed"], capital_rmb=p0.PRIMARY, gate=march.GATE,
                         oos_first=source["oos_first"], oos_last=source["oos_last"], oos_sessions=source["oos_sessions"],
                         replacement_signals=[march.SIGNAL, MAY_SIGNALS[0], december.SECOND_SIGNAL, MAY_SIGNALS[1]],
                         may_windows=paths.windows, median_change_vs_double=result["four_swap"]["null_median"]-result["double_swap"]["null_median"],
                         median_change_vs_subtraction=result["four_swap"]["null_median"]-result["subtracted"]["null_median"],
                         paired_median_vs_subtraction=float(np.median(values["four_swap"]-values["subtracted"])),
                         lower_than_subtraction=int((values["four_swap"]<values["subtracted"]).sum()),
                         mean_replayed_mays_g=float(np.mean([row["four_mays_contribution_g"] for row in paths.rows])),
                         mean_outside_mays_change_g=float(np.mean([row["outside_mays_change_g"] for row in paths.rows])),
                         p0_sha256=source["p0_sha256"], frozen_sha256=source["frozen_sha256"],
                         market_coverage=source["market_coverage"], market_http_requests=0)


def report(result):
    four, subtracted = result["four_swap"], result["subtracted"]
    lines = ["# P0 四次排序换回 · 与两个五月的贡献扣除对照", "",
             f"45 万档 `NO_GATE` 的 199 条路径，再换回两个五月前的真实 B 排序后，"
             f"实际重放 Δg 中位数为 **{100*four['null_median']:+.4f} pp/年**，经验 p 为 **{four['p_upper']:.5f}**。"
             f"逐条扣除两个五月贡献的对照中位数为 **{100*subtracted['null_median']:+.4f} pp/年**，"
             f"实际重放相对该对照的中位数差为 **{100*result['median_change_vs_subtraction']:+.4f} pp/年**。", "",
             "保留 2023-03-31 和 2025-11-28 已换回的真实 B 排序，再加入以下两处替换。"
             "其他排序按各自抽样保留。按原 NO_GATE 规则跟踪后续持仓和交易。", ""]
    for w in result["may_windows"]:
        lines.append(f"- {w['signal']} 的排序于 {w['opening']} 执行，持有期至 {w['last']}，共 {w['sessions']} 个会话。")
    lines += ["", "| 口径 | P05 | 中位数 | P95 | 均值 | 不低于真实 B | 经验 p | MCSE |",
              "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for label, key in (("双月换回", "double_swap"), ("逐条扣除两个五月", "subtracted"), ("四次换回并实际重放", "four_swap")):
        row = result[key]
        values = " | ".join(f"{100*row[k]:+.4f}" for k in ("null_p05", "null_median", "null_p95", "mean"))
        lines.append(f"| {label} | {values} | {row['exceedances']}/199 | {row['p_upper']:.5f} | {row['mc_se']:.5f} |")
    lines += ["", f"Δg 按 {result['oos_sessions']} 个留出会话统一折算为百分点/年。经验 p 沿用 `(1+b)/200`，"
              f"比较阈值为真实 B 的 {100*result['observed_real_b_delta_g']:+.4f} pp/年。", "",
              f"实际重放与算术扣除的逐抽样差值中位数为 {100*result['paired_median_vs_subtraction']:+.4f} pp/年。"
              f"两者均值差为 {100*(four['mean']-subtracted['mean']):+.4f} pp/年，"
              f"由重放后两个五月的平均贡献 {100*result['mean_replayed_mays_g']:+.4f} 和其他月份的路径变化 "
              f"{100*result['mean_outside_mays_change_g']:+.4f} pp/年组成。", "",
              "两个月均从历史归因中选出。结果仅用于归因。", "",
              "[逐抽样对照及权益端点](paired_draws.csv) · [校验与覆盖](summary.json)", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    out = parser.parse_args().out.resolve()
    require_runtime_guard()
    if out.exists():
        parser.error("Choose a new attribution directory")
    protected = protected_inputs()
    previous = monthly.draw_archive(december.OUT / "paired_draws.csv")
    attribution = monthly.draw_archive(monthly.OUT / "without_both_mays.csv")
    month_archive = {(int(row["draw"]), row["month"]): row for row in december.read_rows(monthly.OUT / "draw_month_contributions.csv")
                     if row["month"] in monthly.FOCUS}
    if set(month_archive) != {(draw, month) for draw in previous for month in monthly.FOCUS}:
        raise ValueError("The archived May attributions are incomplete")
    paths = PairedPaths(previous, attribution, month_archive)
    with forbid_http() as audit:
        _, source = march.evaluate(observe_ranked=paths.record)
        if audit["market_http_requests"] or protected != protected_inputs():
            raise ValueError("Market HTTP was attempted or the original artifacts changed")
    result = summarize(paths, source, load(december.OUT / "summary.json"), load(monthly.OUT / "summary.json"))
    out.mkdir(parents=True, exist_ok=False)
    p0.write_table(out / "paired_draws.csv", paths.rows)
    dump(out / "summary.json", result | {"prior_attribution_sha256": protected})
    (out / "report.md").write_text(report(result), encoding="utf-8", newline="\n")
    print(f"Verified {len(paths.rows)} quadruple replacements and wrote {out}", flush=True)


if __name__ == "__main__":
    main()
