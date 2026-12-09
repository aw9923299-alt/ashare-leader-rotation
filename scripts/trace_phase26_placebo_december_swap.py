"""Replay both requested ranking replacements and compare to December attribution subtraction."""

import argparse
import csv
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
from scripts import trace_phase26_placebo_march_swap as march
from scripts import trace_phase26_swap_holding_months as monthly

OUT = march.OUT / "december_2025_second_swap"
SECOND_SIGNAL = "2025-11-28"


def input_identity():
    files = (march.OUT / "paired_draws.csv", march.OUT / "summary.json", monthly.OUT / "draw_month_contributions.csv",
             monthly.OUT / "summary.json")
    return {path.relative_to(p0.OUT).as_posix(): digest(path) for path in files}


def read_rows(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


class PairedPaths:
    def __init__(self, march_archive, december_archive, *, observe_double=None):
        self.archive = march_archive
        self.december = december_archive
        self.observe_double = observe_double
        self.rows = []
        self.window = None

    def record(self, draw, days, first, end, matched, baseline, before, march_only, march_ranks, real_b):
        signal = days.index(SECOND_SIGNAL)
        opening = signal + 1
        stop = min((i + 1 for i in matched if i > signal), default=end)
        archive, dec = self.archive[draw], self.december[draw]
        a = p0.equity_path(march_only, first)
        if real_b.keys() != march_ranks[signal].keys():
            raise ValueError(f"Candidate universe differs on draw {draw}")
        if (days[opening], days[stop-1], stop-opening) != (dec["opening"], dec["last"], int(dec["sessions"])):
            raise ValueError("The second replacement does not align with the archived December holding month")

        pre, post = opening - first, stop - first
        if (int(a[pre]), int(a[post]), int(a[-1]), int(baseline[pre]), int(baseline[post])) != tuple(
                int(value) for value in (dec["swapped_prior_nav_cents"], dec["swapped_end_nav_cents"],
                                          archive["swapped_nav_oos_end_cents"], dec["a_prior_nav_cents"], dec["a_end_nav_cents"])):
            raise ValueError(f"Draw {draw} does not match archived March-only equity endpoints")
        previous = annual_log_difference(baseline, a)
        if not isclose(previous, float(archive["swapped_delta_g"]), rel_tol=0, abs_tol=1e-14):
            raise ValueError(f"Draw {draw} does not match the original March-only Δg")
        dec_g = float(dec["contribution_pp"]) / 100
        scale = 242 / (end - first)
        observed_dec_g = scale * (log(int(a[post]) / int(a[pre])) - log(int(baseline[post]) / int(baseline[pre])))
        if not isclose(dec_g, observed_dec_g, rel_tol=0, abs_tol=1e-14):
            raise ValueError(f"Draw {draw} December contribution differs from the attribution archive")

        both = march.branch(before, opening, end, march_ranks | {signal: real_b})
        b = p0.equity_path(both, first)
        if not np.array_equal(a[:pre+1], b[:pre+1]):
            raise ValueError(f"Draw {draw} changed the equity path before the December opening")
        after = annual_log_difference(baseline, b)
        new_dec_g = scale * (log(int(b[post]) / int(b[pre])) - log(int(baseline[post]) / int(baseline[pre])))
        later = after - previous - (new_dec_g - dec_g)
        self.window = dict(signal=SECOND_SIGNAL, opening=days[opening], last=days[stop-1], sessions=stop-opening,
                           oos_first=days[first], oos_last=days[end-1], oos_sessions=end-first)
        self.rows.append(dict(draw=draw, march_only_delta_g=previous, december_contribution_g=dec_g,
                              december_subtracted_delta_g=previous-dec_g, double_swap_delta_g=after,
                              change_vs_march_only_g=after-previous, change_vs_subtraction_g=after-(previous-dec_g),
                              december_after_swap_g=new_dec_g, after_december_change_g=later,
                              a_nav_before_december_cents=int(baseline[pre]), a_nav_december_end_cents=int(baseline[post]),
                              a_nav_oos_end_cents=int(baseline[-1]), shared_nav_before_december_cents=int(a[pre]),
                              march_nav_december_end_cents=int(a[post]), double_nav_december_end_cents=int(b[post]),
                              march_nav_oos_end_cents=int(a[-1]), double_nav_oos_end_cents=int(b[-1])))
        if self.observe_double is not None:
            self.observe_double(draw, days, first, end, matched, baseline, b)


def statistics(paths, source, archived_monthly):
    observed = source["observed_real_b_delta_g"]
    fields = {"march_only": "march_only_delta_g", "subtracted": "december_subtracted_delta_g", "double_swap": "double_swap_delta_g"}
    dists = {name: np.array([row[field] for row in paths.rows]) for name, field in fields.items()}
    result = {name: mc_summary(observed, values) | {"mean": float(np.mean(values))} for name, values in dists.items()}
    expected = archived_monthly["december"]["remaining"]
    if not isclose(100 * result["subtracted"]["null_median"], expected["median"], rel_tol=0, abs_tol=1e-11):
        raise ValueError("The arithmetic subtraction does not match the archived holding-month median")
    if result["march_only"]["null_median"] != source["swapped"]["null_median"] or len(paths.rows) != p0.MECH_DRAWS:
        raise ValueError("The March-only replay does not match the published distribution")
    replaced = dists["double_swap"]
    return result | dict(observed_real_b_delta_g=observed, draw_count=len(paths.rows), capital_rmb=p0.PRIMARY, gate=march.GATE,
         median_change_vs_march_only=result["double_swap"]["null_median"]-result["march_only"]["null_median"],
         median_change_vs_subtraction=result["double_swap"]["null_median"]-result["subtracted"]["null_median"],
         paired_median_vs_subtraction=float(np.median(replaced-dists["subtracted"])),
         paired_median_vs_march_only=float(np.median(replaced-dists["march_only"])),
         paired_median_after_december=float(np.median([row["after_december_change_g"] for row in paths.rows])),
         lower_than_march_only=int((replaced<dists["march_only"]).sum()),
         lower_than_subtraction=int((replaced<dists["subtracted"]).sum()),
         mean_december_after_swap=float(np.mean([row["december_after_swap_g"] for row in paths.rows])),
         mean_after_december_change=float(np.mean([row["after_december_change_g"] for row in paths.rows])),
         double_median_draw=paths.rows[int(np.argmin(abs(replaced-np.median(replaced))))]["draw"],
         first_replacement_signal=march.SIGNAL, oos=paths.window, p0_sha256=source["p0_sha256"],
         frozen_sha256=source["frozen_sha256"], market_coverage=source["market_coverage"], market_http_requests=0)


def report(result):
    double = result["double_swap"]
    window = result["oos"]
    lines = ["# P0 双月排序互换 · 与 12 月贡献扣除对照", "",
             f"45 万档 `NO_GATE` 的 199 条路径，在已替换 {result['first_replacement_signal']} 的基础上，"
             f"再换回 {window['signal']} 的真实 B 排序。实际重放的 Δg 中位数为 **{100*double['null_median']:+.4f} pp/年**，"
             f"经验 p 为 **{double['p_upper']:.5f}**。与逐条扣除 12 月贡献相比，中位数差为 "
             f"**{100*result['median_change_vs_subtraction']:+.4f} pp/年**。", "",
             f"第二次替换于 {window['opening']} 执行，对应持有期截止 {window['last']}，共 {window['sessions']} 个交易日。"
             "每条路径保留此次开盘前的全部账本状态。其他信号月沿用各自抽样的排序，后续仓位依照前五留仓缓冲与原撮合规则演进。"
             "逐条扣除 12 月的对照使用原路径的月贡献做算术归因。", "",
             "| 口径 | P05 | 中位数 | P95 | 均值 | 不低于真实 B | 经验 p | MCSE |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for label, key in (("只换回 2023-03-31", "march_only"), ("逐条扣除 12 月贡献", "subtracted"), ("双月换回并实际重放", "double_swap")):
        row = result[key]
        values = " | ".join(f"{100*row[k]:+.4f}" for k in ("null_p05", "null_median", "null_p95", "mean"))
        lines.append(f"| {label} | {values} | {row['exceedances']}/199 | {row['p_upper']:.5f} | {row['mc_se']:.5f} |")
    lines += ["", f"Δg 统一以全窗百分点/年计。经验 p 沿用 `(1+b)/200`，比较阈值是实际 B 的 "
              f"{100*result['observed_real_b_delta_g']:+.4f} pp/年。相对只换回 2023-03-31 的路径，"
              f"双月重放的逐抽样变化中位数为 {100*result['paired_median_vs_march_only']:+.4f} pp/年，"
              f"其中 12 月之后的路径差中位数为 {100*result['paired_median_after_december']:+.4f} pp/年。"
              f"双月重放相对算术扣除的逐抽样差值中位数为 {100*result['paired_median_vs_subtraction']:+.4f} pp/年。", "",
              f"实际重放低于算术扣除的有 {result['lower_than_subtraction']}/199 条。两者的均值差为 "
              f"{100*(double['mean']-result['subtracted']['mean']):+.4f} pp/年，"
              f"可加总为重放后 12 月实际贡献 {100*result['mean_december_after_swap']:+.4f} pp/年"
              f"和 12 月之后的路径变化 {100*result['mean_after_december_change']:+.4f} pp/年。", "",
              "该月份由既有历史归因选定。结果仅用于归因。", "",
              "[逐抽样对照和权益端点](paired_draws.csv) · [校验与覆盖](summary.json)", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    out = parser.parse_args().out.resolve()
    require_runtime_guard()
    if out.exists():
        parser.error("Choose a new attribution directory")
    protected = input_identity()
    old_march = {int(row["draw"]): row for row in read_rows(march.OUT / "paired_draws.csv")}
    old_dec = {int(row["draw"]): row for row in read_rows(monthly.OUT / "draw_month_contributions.csv") if row["month"] == monthly.DECEMBER}
    if set(old_march) != set(old_dec) or len(old_march) != p0.MECH_DRAWS:
        raise ValueError("A March-only or holding-month archive is incomplete")
    paths = PairedPaths(old_march, old_dec)
    with forbid_http() as audit:
        _, source = march.evaluate(checkpoint_signal=SECOND_SIGNAL, observe_checkpoint=paths.record)
        if audit["market_http_requests"] or protected != input_identity():
            raise ValueError("Market HTTP was attempted or protected inputs changed")
    result = statistics(paths, source, load(monthly.OUT / "summary.json"))
    out.mkdir(parents=True, exist_ok=False)
    p0.write_table(out / "paired_draws.csv", paths.rows)
    dump(out / "summary.json", result | {"prior_attribution_sha256": protected})
    (out / "report.md").write_text(report(result), encoding="utf-8", newline="\n")
    print(f"Verified and attributed all {len(paths.rows)} dual replacements in {out}", flush=True)


if __name__ == "__main__":
    main()
