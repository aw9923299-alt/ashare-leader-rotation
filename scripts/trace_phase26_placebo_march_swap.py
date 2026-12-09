"""Replace the March 2023 ranking in every locked 450k P0 placebo replay."""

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
from research.v2.phase10_factors import StockBook
from research.v2.phase20_satellite import baseline_context
from research.v2.phase25_cost_calibration import causal_forecasts
from research.v2.phase26_std_turn import annual_log_difference, mc_summary, shuffle_groups, shuffled_designs
from research.v2.signed_baselines import signed_inputs
from scripts import run_phase26_std_turn_ablation as p0
from scripts.run_phase25_ridge_carry_gate import ReplayState, advance
from scripts.trace_phase26_median_placebos import GATE, publication_identity, rank_maps, replay, verify_original

OUT = p0.OUT / "march_2023_placebo_swap"
CAPITAL = p0.PRIMARY
SIGNAL = "2023-03-31"


def archived_draws():
    with (p0.OUT / "mechanism_draws.csv").open(encoding="utf-8", newline="") as stream:
        return {int(row["draw"]): float(row[str(CAPITAL)]) for row in csv.DictReader(stream)}


def branch(before, opening, end, ranks):
    state = before.fork()
    if state.fingerprint() != before.fingerprint():
        raise ValueError("The single-month branch did not preserve the complete prior ledger")
    advance(state, opening, end, GATE, ranks, {})
    return state


def evaluate(*, observe_swapped=None, checkpoint_signal=None, observe_checkpoint=None, observe_ranked=None):
    if (checkpoint_signal is None) != (observe_checkpoint is None):
        raise ValueError("A checkpoint signal and observer are required together")
    protected = publication_identity()
    lock_path = p0.OUT / "is_lock.json"
    locked = load(lock_path)["binding"]
    verdict = load(p0.OUT / "verdict.json")
    paths, days = signed_inputs(p0.ROOT)
    if (p0.binding(paths) != locked or verdict["is_lock_sha256"] != digest(lock_path)
            or (p0.OUT / ".oos_started").read_text(encoding="utf-8").strip() != digest(lock_path)):
        raise ValueError("The P0 experiment differs from its sealed identity")
    raw_draws = archived_draws()
    if sorted(raw_draws) != list(range(1, p0.MECH_DRAWS + 1)):
        raise ValueError("The archived mechanism draws are incomplete")

    market, _, _, _, industries, _ = baseline_context(p0.ROOT, paths, days)
    first, end = p0.windows(days, p0.OOS)
    signal = days.index(SIGNAL)
    opening = signal + 1
    if not first <= opening < end:
        raise ValueError("The replacement must occur inside the registered holdout")
    frames, _ = p0.frame_inputs(market, industries)
    labels = p0.labels_for(frames, market.stock, end)
    designs, samples = p0.model_inputs(frames, labels)
    fitted, schedule = p0.fitted_arms(designs, samples, locked, days)
    archive = load(p0.sealed.OUT / "forecast_audit.json")["20D"][p0.sealed.RIDGE]
    archived_months = {row["signal"] for row in archive if row["matched"]}
    matched = {i for i in frames if days[i] in archived_months}
    if len(matched) != len(archived_months) or signal not in matched:
        raise ValueError("The original decision calendar does not contain the replacement")
    checkpoint = days.index(checkpoint_signal) if checkpoint_signal is not None else None
    if checkpoint is not None and (checkpoint not in matched or not signal < checkpoint < end - 1):
        raise ValueError("The later checkpoint must be a registered decision inside the holdout")
    actual = rank_maps(frames, fitted, matched)
    carry = ReplayState(StockBook(market, p0.W1, CAPITAL, 3, detail=True, industries=industries))
    advance(carry, carry.book.first, first, GATE, actual["A"], {})
    if carry.fingerprint() != load(p0.OUT / "checkpoints.json")[str(CAPITAL)]["full_state_sha256"]:
        raise ValueError("The common P0 carry differs from the archived ledger")
    reference = {arm: replay(carry, first, end, ranks) for arm, ranks in actual.items()}
    verify_original(reference, verdict)
    baseline = p0.equity_path(reference["A"]["state"], first)
    observed = annual_log_difference(baseline, p0.equity_path(reference["B"]["state"], first))
    if observed != verdict["arms"][str(CAPITAL)][GATE]["delta_g"]:
        raise ValueError("The real B comparison differs from the registered threshold")

    stop = min(i for i in sorted(matched) if i > signal) + 1
    strata = {i: shuffle_groups(fields) for i, (_, fields) in frames.items()}
    rng = np.random.default_rng(p0.MECH_SEED)
    rows = []
    print(f"Verified A/B and carry. Replaying {p0.MECH_DRAWS} paired paths at {days[opening]}.", flush=True)
    for draw in range(1, p0.MECH_DRAWS + 1):
        x = shuffled_designs(designs["B"], strata, rng)
        shuffled_samples = {i: (x[i], y, available) for i, (_, y, available) in samples["B"].items()}
        estimates = causal_forecasts(x, shuffled_samples, locked["ridge_alpha"], horizon=p0.HORIZON, alpha_by_signal=schedule)
        ranks = rank_maps(frames, {"shuffle": estimates}, matched)["shuffle"]
        if ranks[signal].keys() != actual["B"][signal].keys():
            raise ValueError(f"The candidate universe differs on draw {draw}")
        before = carry.fork()
        advance(before, first, opening, GATE, ranks, {})
        orig = branch(before, opening, end, ranks)
        swapped_ranks = ranks | {signal: actual["B"][signal]}
        if checkpoint is None:
            swap = branch(before, opening, end, swapped_ranks)
        else:
            through = branch(before, opening, checkpoint + 1, swapped_ranks)
            swap = branch(through, checkpoint + 1, end, swapped_ranks)
            observe_checkpoint(draw, days, first, end, matched, baseline, through, swap, swapped_ranks,
                               actual["B"][checkpoint])
        a, b = (p0.equity_path(run, first) for run in (orig, swap))
        original = annual_log_difference(baseline, a)
        replacement = annual_log_difference(baseline, b)
        if not isclose(original, raw_draws[draw], rel_tol=0, abs_tol=1e-14):
            raise ValueError(f"Draw {draw} no longer matches the P0 publication")
        prefix = opening - first + 1
        if not np.array_equal(a[:prefix], b[:prefix]):
            raise ValueError(f"Draw {draw} changed a session before execution")
        full = replacement - original
        during = 242 / (end - first) * log(int(b[stop-first]) / int(a[stop-first]))
        rows.append(dict(draw=draw, original_delta_g=original, swapped_delta_g=replacement,
                         change_delta_g=full, affected_holding_month_g=during,
                         later_path_g=full-during, nav_before_open_cents=int(a[prefix-1]),
                         orig_nav_month_end_cents=int(a[stop-first]), swapped_nav_month_end_cents=int(b[stop-first]),
                         orig_nav_oos_end_cents=int(a[-1]), swapped_nav_oos_end_cents=int(b[-1])))
        if observe_swapped is not None:
            observe_swapped(draw, days, first, end, matched, baseline, b)
        if observe_ranked is not None:
            observe_ranked(draw, days, first, end, matched, baseline, before, swapped_ranks, actual["B"])
        if draw % 25 == 0 or draw == p0.MECH_DRAWS:
            print(f"Reconciled original and replaced paths for {draw}/{p0.MECH_DRAWS} draws", flush=True)

    orig_values = np.array([row["original_delta_g"] for row in rows])
    swap_values = np.array([row["swapped_delta_g"] for row in rows])
    orig_summary, swap_summary = (mc_summary(observed, values) | {"mean": float(np.mean(values))}
                                  for values in (orig_values, swap_values))
    expected = verdict["mechanism"][str(CAPITAL)]
    if any(orig_summary[key] != value for key, value in expected.items()) or publication_identity() != protected:
        raise ValueError("The original P0 distribution or artifacts changed")
    median_change = swap_summary["null_median"] - orig_summary["null_median"]
    old_middle = min(rows, key=lambda row: abs(row["original_delta_g"] - orig_summary["null_median"]))
    new_middle = min(rows, key=lambda row: abs(row["swapped_delta_g"] - swap_summary["null_median"]))
    return rows, dict(observed_real_b_delta_g=observed, original=orig_summary, swapped=swap_summary,
                      change_in_medians=median_change, median_paired_change=float(np.median(swap_values-orig_values)),
                      fraction_of_original_median=swap_summary["null_median"] / orig_summary["null_median"],
                      original_median_draw=old_middle["draw"], original_median_draw_after=old_middle["swapped_delta_g"],
                      swapped_median_draw=new_middle["draw"], draws_with_lower_growth=int((swap_values<orig_values).sum()),
                      capital_rmb=CAPITAL, signal=SIGNAL, opening=days[opening], holding_period_last=days[stop-1],
                      oos_first=days[first], oos_last=days[end-1], oos_sessions=end-first, seed=p0.MECH_SEED,
                      p0_sha256=protected, frozen_sha256=locked["frozen_sha256"], market_coverage=market.coverage,
                      market_http_requests=0)


def report(result):
    orig, swap = result["original"], result["swapped"]
    lines = ["# P0 单月排序互换 · 199 次抽样归因", "",
             f"45 万档 `NO_GATE` 的 Δg 中位数从 **{100*orig['null_median']:+.4f}** 变为 **{100*swap['null_median']:+.4f} pp/年**。"
             f"变化为 {100*result['change_in_medians']:+.4f} pp/年，保留原中位增量的 {result['fraction_of_original_median']:.1%}。", "",
             f"沿用 P0 的 199 次抽样、种子 {result['seed']}、既有训练规则及 {result['oos_sessions']} 个留出交易日。"
             f"每次抽样只在 {result['signal']} 用真实 B 的排序，{result['opening']} 按当时持仓、前五缓冲和 L3 规则重新计算目标和模拟成交。"
             "其余月份沿用该次抽样的原排序，后续持仓和净值继续按原账本规则演进。", "",
             "| 45 万档 | P05 pp/年 | 中位数 pp/年 | P95 pp/年 | 均值 pp/年 | 不低于真实 B | 经验 p | MCSE |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"]
    for name, row in (("原抽样", orig), ("单月换回真实 B", swap)):
        values = " | ".join(f"{100*row[k]:+.4f}" for k in ("null_p05", "null_median", "null_p95", "mean"))
        lines.append(f"| {name} | {values} | {row['exceedances']}/{row['draws']} | {row['p_upper']:.5f} | {row['mc_se']:.5f} |")
    lines += ["", f"经验 p 沿用 P0 的 `(1+b)/(199+1)`，比较阈值为真实 B 的 Δg **{100*result['observed_real_b_delta_g']:+.4f} pp/年**。"
              f"199 次中有 {result['draws_with_lower_growth']} 次 Δg 降低，逐抽样 Δg 变动的中位数为 "
              f"{100*result['median_paired_change']:+.4f} pp/年。原中位抽样 #{result['original_median_draw']} 改后为 "
              f"{100*result['original_median_draw_after']:+.4f} pp/年，改后分布的中位抽样为 #{result['swapped_median_draw']}。", "",
              "互换月份依据既有历史归因选定。这里的分布和经验 p 用于归因。", "",
              "[逐抽样差值](paired_draws.csv) · [校验与覆盖](summary.json)", ""]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=OUT)
    out = parser.parse_args().out.resolve()
    require_runtime_guard()
    if out.exists():
        parser.error("Choose a new output directory")
    with forbid_http() as audit:
        rows, result = evaluate()
        if audit["market_http_requests"]:
            raise ValueError("The diagnostic attempted a market HTTP request")
    out.mkdir(parents=True, exist_ok=False)
    p0.write_table(out / "paired_draws.csv", rows)
    dump(out / "summary.json", result)
    (out / "report.md").write_text(report(result), encoding="utf-8", newline="\n")
    print(f"Diagnostic written to {out}", flush=True)


if __name__ == "__main__":
    main()
