"""Run the isolated, zero-network Phase 25 cost calibration experiment."""

import argparse
from collections import Counter
import csv
from datetime import date
import gzip
import hashlib
import json
from pathlib import Path
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard, verify_frozen_locks
from research.lake.build import CN300_MANIFEST, ETF5_MANIFEST, ETF9_MANIFEST
from research.lake.catalog import connect, literal
from research.lake.cn_native_factors import (CONSENSUS, HOLDERS, HOLDER_RECONCILIATIONS, NATIVE, SIGNAL_UNIVERSE,
                                            register_native, report_peak_current, signal_universe_current,
                                            verify_holder_reconciliation)
from research.lake.offline import digest, dump, load
from research.pit.pit_dataset import writer_lock
from research.v2.phase20_extremes_resonance import BLOCK, DRAWS, windows
from research.v2.phase20_satellite import CAPITALS, baseline_context, book_window, summary
from research.v2.phase25_arena import (EXISTING, MIN_TRAIN_MONTHS, VALIDATION_YEARS, arena_replay, feature_frames,
                                       feature_matrix, score_forecasts, tail_preserving_horizon_returns)
from research.v2.phase25_cost_calibration import CALIBRATED_ALPHAS, WARMUP_ALPHA, causal_forecasts, lock_ridge_alpha
from research.v2.phase25_native_factors import NATIVE_COLUMNS, NATIVE_MODELS, attach_native, tail_audit, training_samples
from research.v2.phase25a_zero_http_audit import SPANS, adjust_family
from research.v2.portfolio_blend import returns
from research.v2.signed_baselines import signed_inputs
from scripts.run_phase25_native_study import FIXED, LAKE, MONTHLY, NATIVE_OUT, RIDGE, ROOT, allocation_trace

OUT = NATIVE_OUT / "cost_calibration_v2"
LEGACY = NATIVE_OUT / "pr33_revalidation_20261206"
N5 = NATIVE_MODELS[-1]
MODELS = (MONTHLY, FIXED, RIDGE, N5)
GATE_CONTRASTS = dict(zip(MODELS, (f"{MONTHLY} gate", "Fixed gate", "Ridge gate", f"{N5} gate"), strict=True))
TRACKS = {"20D": 20, "60D": 60}
PERIODS = {name: SPANS[name] for name in ("IS", "OOS")}
SEED = 250206
METRICS = dict(net="net_return_pct", cagr="cagr_pct", max_dd="max_dd_pct", calmar="calmar")
PROTOCOL = dict(
    stock_label_universe="PIT300_ex688, confirmed member at signal and execution",
    spans=PERIODS, tracks=TRACKS, capital_rmb=CAPITALS, alpha_grid=CALIBRATED_ALPHAS,
    alpha_validation_years=VALIDATION_YEARS, warmup_alpha=WARMUP_ALPHA, minimum_train_months=MIN_TRAIN_MONTHS,
    ridge="X_centered.T @ X_centered / N + alpha I, unpenalized intercept; N5 shares the existing-feature alpha",
    validation="Equal weight by month; demean observed labels and Ridge predictions within each validation section",
    is_alpha="Expanding validation ranking as of each signal, warmup alpha before the first matured validation section",
    oos_alpha="Freeze each track's IS winner; preserve every IS historical forecast at its then-available alpha",
    purge="day + 1 + horizon < signal and 0 <= available_session < signal; no unresolved window-end marks in fit",
    fit_target="Demean within every signal month's known, ValueDiv-eligible outcomes at the current fit cutoff",
    calibration="Signal-day z-score on known candidates; pooled Cov/Var on purged stored causal scores and demeaned targets; floor gamma at zero",
    allocation="Three slots and Top-5 buffer; next-open execution with unchanged swap_cost and strict advantage > cost",
    match="Both tracks and all paths replay the intersection of months with fitted calibrators; books carry across IS/OOS",
    inference=dict(draws=DRAWS, block_sessions=BLOCK, seed=SEED, evaluated_window="OOS",
                   holm="Within capital, contrast family and metric (net/Calmar); legacy has its own family"),
)


def gated(model):
    return model if model == N5 else model + "_COST"


def ungated(model):
    return model + "_BUFFER" if model == N5 else model


def protected_hashes():
    frozen = verify_frozen_locks(ROOT, exact_lock_bytes=True)
    paths = [ROOT / "engine_integrity.json", ROOT / "scripts/run_phase25_native_study.py"]
    paths.extend(p for p in sorted(LEGACY.rglob("*")) if p.is_file())
    return frozen | {p.relative_to(ROOT).as_posix(): digest(p) for p in paths}


def identity(paths, lake, native, protected):
    files = ("research/v2/phase25_cost_calibration.py", "research/v2/phase25_arena.py", "research/v2/eligibility.py",
             "research/v2/phase25_native_factors.py", "research/v2/phase25a_zero_http_audit.py",
             "research/lake/cn_native_factors.py", "scripts/run_phase25_cost_calibration.py",
             "scripts/run_phase25_native_study.py")
    source = {key: digest(paths[key] / name) for key, name in zip(
        ("PIT300", "ETF5", "ETF9"), (CN300_MANIFEST, ETF5_MANIFEST, ETF9_MANIFEST), strict=True)}
    return dict(protocol=json.loads(json.dumps(PROTOCOL)), source_sha256=source, native_coverage=native,
                native_universe_sha256=digest(lake / SIGNAL_UNIVERSE), protected_sha256=protected,
                study_sha256={name: digest(ROOT / name) for name in files})


def monthly_designs(frames, models):
    designs = {model: {} for model in models}
    for day, (_, fields) in frames.items():
        value = fields["ValueDiv_v2"]
        existing = feature_matrix(fields, EXISTING)
        existing[~np.isfinite(value)] = np.nan
        for model in models:
            if model == MONTHLY:
                designs[model][day] = value[:, None]
            elif model == N5:
                native = feature_matrix(fields, NATIVE_COLUMNS)
                designs[model][day] = np.column_stack((existing, native))
            else:
                designs[model][day] = existing
    return designs


def model_samples(frames, designs, labels, horizon):
    result = {}
    for day, x in designs.items():
        label = labels.get((day, horizon))
        if label is None:
            continue
        names = frames[day][0]
        usable = np.isfinite(x).all(axis=1) & (label.reason[names] != "window_end_mark")
        result[day] = x, np.where(usable, label.returns[names], np.nan), label.available_session[names]
    return result


def create_is_lock(paths, days, binding):
    print("IS only: building 20D/60D label prefixes and locking Ridge alpha", flush=True)
    market, _, _, _, industries, _ = baseline_context(ROOT, paths, days, end=PERIODS["IS"][1])
    first, end = windows(days, PERIODS["IS"])
    frames, _ = feature_frames(market, industries, end)
    frames = {day: frames[day] for day in sorted(market.month_end & frames.keys())}
    design = monthly_designs(frames, (RIDGE,))[RIDGE]
    fitted = {}
    for track, horizon in TRACKS.items():
        labels = {(i, horizon): tail_preserving_horizon_returns(market.stock, i+1, horizon, end=end)
                  for i in frames if i + 1 + horizon < end}
        fitted[track] = lock_ridge_alpha(model_samples(frames, design, labels, horizon), days, end,
                                        horizon=horizon, signal_days=frames)
    return dict(binding=binding, ridge=fitted, first=days[first], last=days[end-1], sessions=end-first)


def verify_legacy(source):
    receipt = load(LEGACY / "phase25_publication_receipt.json")
    for name, expected in receipt["files_sha256"].items():
        if digest(LEGACY / name) != expected:
            raise ValueError(f"Legacy publication hash differs: {name}")
    lock = load(LEGACY / "phase25_is_lock.json")
    if lock["source_sha256"] != source or receipt["market_http_requests"] != 0:
        raise ValueError("Legacy comparison requires the same signed market manifests and zero-HTTP receipt")
    return lock, load(LEGACY / "phase25_verdict.json"), receipt


def verify_native(lake, source):
    """Verify the exact signed native receipts and all their referenced local partitions."""
    if not signal_universe_current(lake, source):
        raise ValueError("Signed local native signal universe is unavailable in the selected lake")
    certified = load(LEGACY / "phase25_is_lock.json")["native_coverage"]
    cases = load(HOLDER_RECONCILIATIONS)
    for name, sealed in certified.items():
        base = lake / NATIVE / name
        receipt = base / "coverage.json"
        if digest(receipt) != sealed["coverage_sha256"]:
            raise ValueError(f"Native coverage receipt differs from the signed release: {name}")
        parts = load(receipt)["partitions"]
        actual = {path.stem: path for path in (base / "slices").glob("*.parquet")}
        if len(actual) != len(parts) or set(actual) != {row["key"] for row in parts}:
            raise ValueError(f"Missing or unreceipted native partitions: {name}")
        for row in parts:
            if digest(actual[row["key"]]) != row["sha256"]:
                raise ValueError(f"Native partition fails signed coverage hash: {name}/{row['key']}")
            if name == CONSENSUS and row.get("peak_mode") and not report_peak_current(lake, row):
                raise ValueError(f"Report peak receipt refers to a different signal universe: {row['key']}")
            if name == HOLDERS:
                verify_holder_reconciliation(lake, row, cases)
    return certified


def legacy_n5_scores(lake, receipt, market):
    metadata = receipt["forecast_provenance"][N5]
    file = lake / "phase25_forecasts" / receipt["is_lock_sha256"] / metadata["file"]
    if digest(file) != metadata["sha256"]:
        raise ValueError("Archived N5 score file differs from the signed release")
    by_day = {day: i for i, day in enumerate(market.days)}
    by_code = {code: i for i, code in enumerate(market.stock.codes)}
    result = {}
    with file.open(encoding="utf-8") as stream:
        for line in stream:
            row = json.loads(line)
            day = by_day[row["data_cutoff_date"]]
            code = by_code[row["ts_code"]]
            if row["first_executable_date"] != market.days[day+1] or code in result.get(day, {}):
                raise ValueError("Archived N5 score dates or candidates are inconsistent")
            result.setdefault(day, {})[code] = row["prediction"]
    if sum(map(len, result.values())) != metadata["records"]:
        raise ValueError("Archived N5 score count differs from its receipt")
    return result


def legacy_scores(market, frames, labels, alpha, n5):
    args = market.stock, frames, market.month_end, len(market.days)
    base = training_samples(*args, labels=labels)
    value = training_samples(*args, keys=("ValueDiv_v2",), labels=labels)
    ranks, expected = score_forecasts(frames, base, alpha, market.month_end, value_samples=value)
    return ranks | {N5: n5}, expected | {N5: n5}


def forecast_tracks(frames, labels, days, lock):
    designs = monthly_designs(frames, MODELS)
    forecasts = {}
    for track, horizon in TRACKS.items():
        fitted = lock["ridge"][track]
        is_alphas = fitted["is_alpha_by_signal"]
        if any(days[day] <= lock["last"] and days[day] not in is_alphas for day in frames):
            raise ValueError("An IS signal is missing its point-in-time alpha schedule")
        by_day = {day: is_alphas[days[day]] for day in frames if days[day] in is_alphas}
        forecasts[track] = {}
        for model, design in designs.items():
            samples = model_samples(frames, design, labels, horizon)
            ridge = model in (RIDGE, N5)
            forecasts[track][model] = causal_forecasts(design, samples, fitted["alpha"] if ridge else None,
                                                       horizon=horizon, alpha_by_signal=by_day if ridge else None)
    return forecasts


def replay_maps(frames, forecasts, months):
    ranks, expected = {}, {}
    for model, series in forecasts.items():
        ranks[model], expected[model] = {}, {}
        for day in sorted(months):
            row = series[day]
            names = frames[day][0]
            keep = np.isfinite(row.raw)
            ranks[model][day] = dict(zip(names[keep], row.raw[keep], strict=True))
            expected[model][day] = dict(zip(names[keep], row.expected[keep], strict=True))
    return ranks, expected


def replay_paths(market, industries, capital, maps, *, legacy):
    ranks, expected = maps
    books = {}
    for model in MODELS:
        if not legacy or model != N5:
            books[ungated(model)] = arena_replay(market, SPANS["W1"], capital, ranks[model], industries=industries)
        books[gated(model)] = arena_replay(market, SPANS["W1"], capital, ranks[model], expected=expected[model],
                                          industries=industries)
    return books


def portfolio_stats(books, days):
    stats = {}
    for model, book in books.items():
        stats[model] = {period: summary(book_window(book, days, span), days) for period, span in PERIODS.items()}
        if model in map(gated, MODELS):
            for period, span in PERIODS.items():
                trace = allocation_trace(book, span)
                suggested, allowed = trace["proposed_replacements"], trace["replacements_allowed"]
                trace["pass_rate_pct"] = 100 * allowed / suggested if suggested else None
                stats[model][period]["gate"] = trace
    return stats


def reconcile_legacy(stats, archived):
    fields = (*METRICS.values(), "ann_oneway_turnover_pct_true", "nav_end_rmb", "sessions", "first", "last")
    gate_fields = ("proposed_replacements", "replacements_allowed", "median_predicted_advantage", "median_swap_cost")
    for name, windows_by_name in stats.items():
        for period, row in windows_by_name.items():
            published = archived[name][period]
            if any(row[k] != published[k] for k in fields):
                raise ValueError(f"Legacy replay differs from signed {name}/{period} NAV, dates or metrics")
            published_gate = archived[name].get("swap_diagnostics", {}).get(period)
            if name == N5 and period == "OOS":
                published_gate = archived[name]["execution"]
            if published_gate and any(not np.isclose(row["gate"][k], published_gate[k], rtol=1e-10, atol=1e-14)
                                      for k in gate_fields):
                raise ValueError(f"Legacy replay differs from signed {name}/{period} gate diagnostics")


def oos_contrast(pairs, days, *, two_sided=False):
    """Compare paired paths or subtract two paired gate effects under shared block switches."""
    first, end = windows(days, PERIODS["OOS"])
    n = end-first
    years = (date.fromisoformat(days[end-1]) - date.fromisoformat(days[first])).days / 365.25
    switches = np.random.default_rng(SEED).integers(0, 2, size=(DRAWS, (n+BLOCK-1)//BLOCK), dtype=bool)
    switches = np.repeat(switches, BLOCK, axis=1)[:, :n]

    def measure(values):
        path = np.concatenate((np.ones((*values.shape[:-1], 1)), np.cumprod(1.+values, axis=-1)), axis=-1)
        drawdown = (path / np.maximum.accumulate(path, axis=-1) - 1).min(axis=-1)
        cagr = path[..., -1] ** (1/years) - 1
        return np.stack((path[..., -1]-1, np.divide(cagr, -drawdown, out=np.full_like(cagr, np.nan),
                                                   where=drawdown < 0)), axis=-1)

    effect, null = np.zeros(2), np.zeros((DRAWS, 2))
    for candidate, benchmark, sign in pairs:
        a = returns(book_window(candidate, days, PERIODS["OOS"]))
        b = returns(book_window(benchmark, days, PERIODS["OOS"]))
        effect += sign * (measure(a) - measure(b))
        null += sign * (measure(np.where(switches, b, a)) - measure(np.where(switches, a, b)))
    compare, draws = (abs(effect), abs(null)) if two_sided else (effect, null)
    result = dict(draws=DRAWS, block_sessions=BLOCK, sessions=n, alternative="two-sided" if two_sided else "positive")
    for i, name in enumerate(("net", "calmar")):
        valid = np.isfinite(effect[i]) and np.isfinite(null[:, i]).all()
        p = (1 + int(np.count_nonzero(draws[:, i] >= compare[i] - 1e-12))) / (DRAWS+1) if valid else None
        result[name] = dict(delta=float(effect[i]) if np.isfinite(effect[i]) else None, p_upper=p)
    return result


def contrasts(all_books, stats, days):
    families = {name: [] for name in ("COST_2X2", "VALUEDIV_N5", "60D_vs_20D", "LEGACY_COST_2X2")}

    def add(family, track, capital, key, pairs, *, two_sided=False):
        result = oos_contrast([(all_books[t][capital][a], all_books[t][capital][b], sign) for t, a, b, sign in pairs],
                              days, two_sided=two_sided)
        effects = {period: {metric: sum(sign * (stats[t][capital][a][period][field] - stats[t][capital][b][period][field])
                                               for t, a, b, sign in pairs) for metric, field in METRICS.items()}
                   for period in PERIODS}
        families[family].append(dict(track=track, capital=capital, key=key, effects=effects, **result))

    for capital in map(str, CAPITALS):
        for track in all_books:
            family = "LEGACY_COST_2X2" if track == "旧版" else "COST_2X2"
            fixed, ridge = ((track, gated(model), ungated(model), 1) for model in (FIXED, RIDGE))
            add(family, track, capital, GATE_CONTRASTS[FIXED], [fixed])
            add(family, track, capital, GATE_CONTRASTS[RIDGE], [ridge])
            add(family, track, capital, "Ridge vs Fixed（均带门槛）", [(track, gated(RIDGE), gated(FIXED), 1)])
            add(family, track, capital, "交互差 Ridge gate − Fixed gate",
                [ridge, (track, gated(FIXED), FIXED, -1)], two_sided=True)
            if track != "旧版":
                for model in (MONTHLY, N5):
                    add("VALUEDIV_N5", track, capital, GATE_CONTRASTS[model], [(track, gated(model), ungated(model), 1)])
                add("VALUEDIV_N5", track, capital, "N5 vs Ridge（均带门槛）", [(track, N5, gated(RIDGE), 1)])
        for model in MODELS:
            name = gated(model)
            a, b = all_books["60D"][capital][name], all_books["20D"][capital][name]
            effects = {period: {metric: stats["60D"][capital][name][period][field] - stats["20D"][capital][name][period][field]
                                for metric, field in METRICS.items()} for period in PERIODS}
            families["60D_vs_20D"].append(dict(track="60D − 20D", capital=capital, key=name, effects=effects,
                                               **oos_contrast([(a, b, 1)], days, two_sided=True)))
    correction = {family: {capital: adjust_family([row for row in rows if row["capital"] == capital])
                           for capital in map(str, CAPITALS)} for family, rows in families.items()}
    return families, correction


def audit_forecasts(forecasts, market, frames, matched):
    result = {}
    for track, models in forecasts.items():
        result[track] = {}
        for model, series in models.items():
            rows = []
            for day, row in series.items():
                for last in (row.train_last_available, row.calibration_last_available):
                    if last is not None and last >= day:
                        raise ValueError("A forecast audit row crossed its availability cutoff")
                take = np.flatnonzero(np.isfinite(row.raw))
                names = frames[day][0]
                values = [(market.stock.codes[names[c]], float(row.score[c])) for c in take]
                signature = hashlib.sha256(json.dumps(values, separators=(",", ":"), allow_nan=False).encode()).hexdigest()
                rows.append(dict(signal=market.days[day], matched=day in matched, scores=len(values), score_sha256=signature,
                                 gamma=row.gamma, alpha=row.alpha, beta=row.beta.tolist() if row.beta is not None else None,
                                 beta_l2=float(np.linalg.norm(row.beta)) if row.beta is not None else None,
                                 train_months=row.train_months, train_rows=row.train_rows,
                                 train_last_available=market.days[row.train_last_available] if row.train_last_available is not None else None,
                                 calibration_months=row.calibration_months, calibration_rows=row.calibration_rows,
                                 calibration_last_available=market.days[row.calibration_last_available] if row.calibration_last_available is not None else None))
            result[track][model] = rows
    return result


def write_evidence(days, all_books, forecasts):
    dump(OUT / "forecast_audit.json", forecasts)
    with (OUT / "swap_decisions.csv").open("w", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("track", "capital_rmb", "period", "signal", "model", "old", "new", "allowed", "advantage_bp", "cost_bp"))
        for track, by_capital in all_books.items():
            for capital, books in by_capital.items():
                for model in MODELS:
                    for decision in books[gated(model)]["decisions"]:
                        day = decision["day"]
                        period = next((key for key, (lo, hi) in PERIODS.items() if lo <= day <= hi), "")
                        for row in decision["swaps"]:
                            writer.writerow((track, capital, period, day, gated(model), row["old"], row["new"], int(row["swap"]),
                                             bp(row["advantage"]), bp(row["cost"])))
    with gzip.open(OUT / "daily_books.csv.gz", "wt", newline="", encoding="utf-8") as stream:
        writer = csv.writer(stream)
        writer.writerow(("track", "capital_rmb", "model", "session", "prior_nav_cents", "nav_cents", "gross_cents"))
        for track, by_capital in all_books.items():
            for capital, books in by_capital.items():
                for model, book in books.items():
                    previous = book["initial"]
                    for day, nav, gross in zip(days[book["first"]:book["end"]], book["nav"], book["daily_gross"], strict=True):
                        writer.writerow((track, capital, model, day, previous, nav, gross))
                        previous = nav


def bp(value):
    return 10000 * value if value is not None else None


def conclusions(arena, tests):
    gates, tradeoff = [], []
    for capital in map(str, CAPITALS):
        for model in MODELS:
            name, baseline = gated(model), ungated(model)
            for track in TRACKS:
                books = arena[track][capital]
                delta = {period: books[name][period]["net_return_pct"] - books[baseline][period]["net_return_pct"]
                         for period in PERIODS}
                row = next(row for family in ("COST_2X2", "VALUEDIV_N5") for row in tests[family]
                           if row["track"] == track and row["capital"] == capital and row["key"] == GATE_CONTRASTS[model])
                gates.append(dict(track=track, capital=capital, model=name, delta_net_pp=delta,
                                  oos_net_holm_p=row["net"].get("holm_p"),
                                  positive_both=all(v > 0 for v in delta.values()),
                                  positive_oos_holm=delta["OOS"] > 0 and row["net"].get("holm_p", 1) <= .05))
            a, b = (arena[track][capital][name] for track in TRACKS)
            lower, higher = {}, {}
            for period in PERIODS:
                ta, tb = (row[period]["ann_oneway_turnover_pct_true"] for row in (a, b))
                ca, cb = (row[period]["calmar"] for row in (a, b))
                lower[period] = "20D" if ta < tb else "60D" if tb < ta else "相同"
                higher[period] = "20D" if ca > cb else "60D" if cb > ca else "相同"
            tradeoff.append(dict(capital=capital, model=name, lower_turnover=lower, higher_calmar=higher,
                                 jointly_better=lower["IS"] if len({*lower.values(), *higher.values()}) == 1 and
                                 lower["IS"] != "相同" else None))
    return dict(gate_effects=gates, horizon_tradeoff=tradeoff)


def report(result, lock):
    def fmt(value, digits=3):
        return f"{value:.{digits}f}" if value is not None else "—"

    def table(head, rows):
        header = "| " + " | ".join(head) + " |"
        rule = "| " + " | ".join("---" for _ in head) + " |"
        return [header, rule, *("| " + " | ".join(map(str, row)) + " |" for row in rows), ""]

    coverage = result["coverage"]
    stock = coverage["stock_coverage"]
    verdict = result["conclusions"]
    both = [row for row in verdict["gate_effects"] if row["positive_both"]]
    confirmed = [row for row in verdict["gate_effects"] if row["positive_oos_holm"]]
    jointly = [row for row in verdict["horizon_tradeoff"] if row["jointly_better"]]
    lines = ["# Phase 25 成本门槛尺度校准", "",
             f"新版 16 个轨道 × 资金 × 路径组合中，{len(both)} 个组合的成本门槛在 IS 和 OOS 均提高净收益，"
             f"{len(confirmed)} 个组合的 OOS 正向净收益差通过 Holm 0.05。"
             f"比较 20D 和 60D 时，8 个资金 × 路径组合中有 {len(jointly)} 个在两个窗口同时取得更低换手和更高 Calmar。", "",
             f"本次离线回放使用签发的 PIT300_ex688 交易面板。签发输入覆盖 {stock['stocks']} 只股票、"
             f"{stock['membership_rows']} 条成员记录和 {stock['sessions']} 个会话（{stock['first']} 至 {stock['last']}）。"
             f"`stock_issues={coverage['stock_issues']}`，`etf_issues={coverage['etf_issues']}`，"
             f"`market_http_requests={result['market_http_requests']}`。生产 v4.0 全池回放本次未运行。", "",
             f"IS 实际 {lock['first']} 至 {lock['last']}（{lock['sessions']} 会话）。OOS 实际 "
             f"{result['oos_first']} 至 {result['oos_last']}（{result['oos_sessions']} 会话）。"
             f"新版两轨从 {result['first_matched_signal']} 开始共用 {result['matched_signals']} 个可校准月信号。"
             f"旧版从 {result['first_legacy_signal']} 起按原签发口径复算，窗口内 NAV、换手和已签发门槛统计均对上。"
             "旧版 N5 使用签发预测分文件的原始逐股数值重放，补齐了旧档案中的 IS 门槛明细。各账本跨 IS/OOS 连续运行。", "",
             "## IS 锁参", "",
             "验证 MSE 按月等权，训练标签与验证残差均在各自当时可用的有效截面上去均值。"
             "IS 的每个历史模型使用当月已成熟的验证结果选择 α，首个验证月成熟前用预先固定的 1。"
             "OOS 每条轨道使用 IS 截止时锁定的 α，N5 沿用本轨道现有特征 Ridge 的 α。", ""]
    lines += table(("轨道", "α", "锁定", "验证月", "截面 MSE", "β 的 L2 中位数", "β 绝对值中位量级"),
                   [(track, f"{row['alpha']:g}", "是" if row["alpha"] == fit["alpha"] else "", row["validation_months"],
                     f"{row['mse']:.8f}", f"{row['median_beta_l2']:.3e}", f"{row['median_beta_abs']:.3e}")
                    for track, fit in lock["ridge"].items() for row in fit["trials"]])
    lines += [f"旧签发 α 为 {result['legacy_alpha']:g}，IS 现有特征 β 月度中位数的绝对值再取中位为 "
              f"{result['legacy_median_abs_weight']:.3e}。逐月拟合与校准样本数、最近可知日、γ 和标准分摘要见 `forecast_audit.json`。", "",
              "## 换仓健康度", "",
              "建议与放行只数进入成本门槛的成对替换。中位优势和成本取全部可计算建议，单位 bp。"
              "成交量口径的年化单边换手为累计买卖成交金额 ÷ 两倍日均权益 × 242 ÷ 窗口会话数。", ""]
    health, performance = [], []
    for track, capitals in result["arena"].items():
        for capital, models in capitals.items():
            for model, periods in models.items():
                for period, row in periods.items():
                    performance.append((track, capital, period, model, *(fmt(row[k]) for k in METRICS.values())))
                    gate = row.get("gate")
                    if gate:
                        health.append((track, capital, period, model, gate["proposed_replacements"], gate["replacements_allowed"],
                                       fmt(gate["pass_rate_pct"], 2), fmt(bp(gate["median_predicted_advantage"])),
                                       fmt(bp(gate["median_swap_cost"])), fmt(row["ann_oneway_turnover_pct_true"], 2)))
    lines += table(("版本", "资金元", "窗口", "路径", "建议", "放行", "放行率 %", "优势 bp", "成本 bp", "年化单边换手 %"), health)
    lines += ["## 两轨换手与 Calmar", ""]
    lines += table(("资金元", "路径", "IS 低换手", "OOS 低换手", "IS 高 Calmar", "OOS 高 Calmar", "两个窗口均占优"),
                   [(row["capital"], row["model"], *row["lower_turnover"].values(), *row["higher_calmar"].values(),
                     row["jointly_better"] or "—") for row in verdict["horizon_tradeoff"]])
    lines += ["## 核心绩效", ""]
    lines += table(("版本", "资金元", "窗口", "路径", "净收益 %", "年化 %", "最大回撤 %", "Calmar"), performance)
    lines += ["## COST_2X2 与配对检验", "",
              "交互差为 Ridge 加门槛的增量减去 Fixed 加门槛的增量。OOS 使用相同交易会话上的 200 次 20 会话配对块置换。"
              "交互差的两对门槛共同翻转，交互差及轨道比较用双侧检验，其余差值检验正向收益。"
              "每个资金档、检验族、指标独立 Holm 校正。IS 差值用于描述，收益、年化和回撤差为百分点。", ""]
    for family, rows in result["contrasts"].items():
        lines += [f"### {family}", ""]
        comparisons = []
        for row in rows:
            for period, effects in row["effects"].items():
                comparisons.append((row["track"], row["capital"], row["key"], period,
                                    *(fmt(effects[key]) for key in METRICS),
                                    *(fmt(row[key].get("holm_p") if period == "OOS" else None, 4) for key in ("net", "calmar"))))
        lines += table(("版本", "资金元", "对照", "窗口", "净收益差", "年化差", "回撤差", "Calmar 差", "Holm p 净收益", "Holm p Calmar"),
                       comparisons)
    lines += ["## 输入与标签覆盖", "",
              "ETF 项为签发 ETF5 价格面板的可用开市行，时点为当日收盘。股票账本未交易 ETF，本次未复验 ETF 日份额。", ""]
    lines += table(("ETF", "行情行", "起始", "末尾", "可用时点"),
                   [(code, row["rows"], row["first"], row["last"], row["availability"])
                    for code, row in coverage["etf_coverage"].items()])
    lines += table(("持有期", "按期开盘卖出", "延后开盘卖出", "退市结算", "窗口末标记"),
                   [(track, *(result["tail_labels"][str(horizon)]["reasons"].get(reason, 0) for reason in
                              ("scheduled_open", "delayed_open", "delisting_terminal_value", "window_end_mark")))
                    for track, horizon in TRACKS.items()])
    lines += ["送转解锁和延后卖出沿用 Phase 25 签发标签，窗口末未结算标记保留在覆盖统计中。"
              "训练与后置校准只用名义到期和实际可得日均严格早于信号的已结算标签。"
              "60D 校准使用 60D 收益直接比较同一笔换仓成本，两轨保持月频交易。", "",
              "逐笔门槛判定见 `swap_decisions.csv`，整数分日账本和成交额见 `daily_books.csv.gz`，"
              "锁与输出摘要见 `verdict.json`。", ""]
    return "\n".join(lines)


def evaluate(paths, days, lock, lake):
    market, _, _, _, industries, _ = baseline_context(ROOT, paths, days)
    frames, _ = feature_frames(market, industries, len(days))
    frames = {day: frames[day] for day in sorted(market.month_end & frames.keys())}
    print("OOS opened: loading signed PIT features and tail-preserving labels", flush=True)
    with connect() as db:
        db.execute("SET temp_directory=" + literal(str(OUT / "duckdb_work")))
        db.execute("SET threads=2")
        db.execute("SET preserve_insertion_order=false")
        register_native(db, lake, signal_days=[date.fromisoformat(days[day]) for day in frames])
        native_counts = attach_native(db, market, frames)
    labels, tails = tail_audit(market.stock, frames, market.month_end, len(days))
    old_lock, archived, old_receipt = verify_legacy(lock["binding"]["source_sha256"])
    forecast = forecast_tracks(frames, labels, days, lock)
    matched = set.intersection(*({day for day, row in series.items() if row.expected is not None}
                                 for models in forecast.values() for series in models.values()))
    if not matched:
        raise ValueError("No common two-stage forecast months across the two tracks")
    maps = {track: replay_maps(frames, models, matched) for track, models in forecast.items()}
    n5 = legacy_n5_scores(lake, old_receipt, market)
    maps = {"旧版": legacy_scores(market, frames, labels, old_lock["ridge"]["alpha"], n5)} | maps
    all_books, arena = {}, {}
    for track, track_maps in maps.items():
        print(f"Replaying {track} at both capital tiers", flush=True)
        all_books[track], arena[track] = {}, {}
        for capital in CAPITALS:
            key = str(capital)
            books = replay_paths(market, industries, capital, track_maps, legacy=track == "旧版")
            stats = portfolio_stats(books, days)
            if track == "旧版":
                reconcile_legacy(stats, archived["arena"][key])
            all_books[track][key], arena[track][key] = books, stats
    tests, correction = contrasts(all_books, arena, days)
    first, end = windows(days, PERIODS["OOS"])
    legacy_weights = archived["ridge_weight_stability"]["IS"]["factors"]
    result = dict(arena=arena, contrasts=tests, multiple_testing=correction, tail_labels=tails, coverage=market.coverage,
                  conclusions=conclusions(arena, tests),
                  native_sample_counts=native_counts, oos_first=days[first], oos_last=days[end-1], oos_sessions=end-first,
                  matched_signals=len(matched), first_matched_signal=days[min(matched)],
                  first_legacy_signal=archived["first_common_monthly_signal"], legacy_alpha=old_lock["ridge"]["alpha"],
                  legacy_n5_forecast_sha256=old_receipt["forecast_provenance"][N5]["sha256"],
                  legacy_median_abs_weight=float(np.median([abs(row["median"]) for row in legacy_weights.values()])),
                  legacy_reconciled=True)
    audits = audit_forecasts(forecast, market, frames, matched)
    return result, all_books, audits


def run(*, lake, is_only, network):
    require_runtime_guard()
    protected = protected_hashes()
    paths, days = signed_inputs(ROOT)
    binding = identity(paths, lake, verify_native(lake, paths["PIT300"]), protected)
    OUT.mkdir(parents=True, exist_ok=True)
    named, lock_path, marker = (OUT / name for name in ("phase25_cost_cal_is_lock.json", "is_lock.json", ".oos_started"))
    if not named.is_file():
        if marker.exists():
            raise ValueError("The original IS lock is required to continue an opened OOS run")
        dump(named, create_is_lock(paths, days, binding))
    lock = load(named)
    if lock["binding"] != binding:
        raise ValueError("IS lock does not match the verified study code or inputs")
    if not lock_path.is_file():
        dump(lock_path, lock)
    locked_sha = digest(named)
    if digest(lock_path) != locked_sha or network["market_http_requests"] or protected_hashes() != protected:
        raise ValueError("IS lock digests, frozen assets or offline audit disagree")
    print(json.dumps({"is_lock_sha256": locked_sha, "alpha": {k: fit["alpha"] for k, fit in lock["ridge"].items()}}), flush=True)
    if is_only:
        return
    if not marker.exists():
        with marker.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(locked_sha + "\n")
    if marker.read_text(encoding="utf-8").strip() != locked_sha:
        raise ValueError("OOS marker belongs to a different IS lock")
    result, books, forecast_audit = evaluate(paths, days, lock, lake)
    if network["market_http_requests"] or protected_hashes() != protected:
        raise RuntimeError("Unexpected network access or protected asset change")
    write_evidence(days, books, forecast_audit)
    result.update(is_lock_sha256=locked_sha, market_http_requests=network["market_http_requests"],
                  evidence_sha256={name: digest(OUT / name) for name in
                                   ("forecast_audit.json", "swap_decisions.csv", "daily_books.csv.gz", ".oos_started")},
                  frozen_sha256={name: protected[name] for name in ("engine.py", "offline/engine.js", "engine_integrity.json")})
    report_path = OUT / "report.md"
    report_path.write_text(report(result, lock), encoding="utf-8", newline="\n")
    result["evidence_sha256"][report_path.name] = digest(report_path)
    dump(OUT / "verdict.json", result)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--is-only", action="store_true")
    parser.add_argument("--lake", type=Path, default=LAKE, help="Local lake containing the signed native and N5 archives")
    args = parser.parse_args()
    with forbid_http() as audit, writer_lock(OUT):
        run(lake=args.lake, is_only=args.is_only, network=audit)
    print(json.dumps(dict(status="ok", **audit)))
