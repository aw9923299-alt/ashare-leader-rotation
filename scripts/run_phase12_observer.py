"""Run the Phase 12 research and shadow acceptance using only local evidence."""
import argparse
from bisect import bisect_right
from itertools import product
import json
from pathlib import Path
from random import Random
from statistics import fmean, median
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import numpy as np

from core.integrity import require_runtime_guard
from research.pit.pit_backtest_engine import read_rows, statistics
from research.v2 import phase12_indcap as indcap, portfolio_blend as multi
from research.v2.audit import Offline, digest, now, write_json
from research.v2.frictions import SLIP_TICK
from research.v2.inputs import Market
from research.v2.placebo import BASE_SEED, DRAWS
from research.v2.study import CAPITALS, SPANS, WINDOWS, Study, case_id, phase6
from research.v2.unified_book import ANN, CONT, Settings
from scripts.run_phase3_pit_verdict import permute_blocks
from scripts.run_phase5a_multi_shadow import forbid_http
from scripts.run_phase7c_v5_placebo_addendum import quantile_inverse, stable_seed
from scripts.run_phase10_multialpha import phase9b_choice
from scripts.run_phase9b_xasset_tr import Experiment

OUT = ROOT / "reports/phase12_assistant_and_observer"
MANIFEST = OUT / "phase12_manifest.json"
LOCK = OUT / "phase12_is_selection_lock.json"
MODELS = {"DEF50": ("DEF50", CONT), "E4M_ANN": ("E4M", ANN), "E4M_CONT": ("E4M", CONT)}
METRICS = ("cagr_pct", "max_dd_pct", "sharpe", "calmar")
CAPITAL = CAPITALS[0]
BLEND_WEIGHTS = multi.WEIGHTS["BLEND_E4M_XASSET_60_40"]
BLEND_PLACEBO_CSV = "phase12_blend_placebo_mc.csv"
BLEND_PLACEBO_STATUS = "phase12_blend_placebo_status.json"
SINGLE_LEG_PLACEBO_CSV = "phase12_indcap_placebo_mc.csv"


def verify_protection():
    manifest = json.loads(MANIFEST.read_bytes())
    actual = {group: {path: digest(ROOT / path) if (ROOT / path).is_file() else None
                      for path in paths} for group, paths in manifest["before"].items()}
    assert actual == manifest["before"] == manifest["expected"], [
        path for group, paths in actual.items() for path, sha in paths.items()
        if sha != manifest["expected"][group][path]]
    return actual


def settings(key, level):
    model, clock = MODELS[key]
    return Settings(model, clock, SLIP_TICK, real=True, cash_yield=1.5 if level == 4 else 0.)


def lock_selection(candidates, xasset_key):
    selected = min(candidates, key=lambda row: (-row["calmar"], -row["sharpe"], row["cap_mode"]))
    payload = dict(window="IS", dates=list(WINDOWS["IS"]), level=3, capital_rmb=CAPITAL,
                   model="BLEND_60_40", rank_by=["calmar_desc", "sharpe_desc", "cap_mode_asc"],
                   candidates=candidates, LOCKED_INDCAP=selected["cap_mode"], xasset=xasset_key)
    if LOCK.is_file():
        assert {k: v for k, v in json.loads(LOCK.read_bytes()).items() if k != "locked_at_utc"} == payload
    else:
        write_json(LOCK, dict(payload, locked_at_utc=now()))
    return selected["cap_mode"]


def summary(book, days):
    return statistics(book, days) | dict(nav_cents=int(book["nav"][-1]),
                                        max_same_industry_count=book.get("max_same_industry_count"),
                                        top_industry_max_pct=book.get("top_industry_max_pct")) | book["costs"]


def placebo_schedule(market, window):
    first, last = WINDOWS[window]
    dates = [i for i in market.weeks if i + 1 < len(market.days) and first <= market.days[i + 1] <= last]
    flags = list(map(bool, market.weak[dates]))
    return dates, flags, fmean(25 if flag else 50 for flag in flags)


def placebo_paths(market, window, dates, flags, mean):
    key = case_id("E4M", 3, ANN)
    yield "actual", None, None, None
    for draw in range(DRAWS + 1):
        seed = stable_seed(BASE_SEED, f"phase9a_{key}_m200", window, draw) if draw else None
        changed = permute_blocks(flags, Random(seed)) if draw else quantile_inverse(flags)
        assert fmean(25 if flag else 50 for flag in changed) == mean
        path = market.weak.copy()
        path[dates] = changed
        yield ("draw", draw, seed, path) if draw else ("inverse_mean_matched", None, None, path)


def distributions(tag, runs):
    for metric in METRICS:
        actual = runs[0][metric]
        values = [row[metric] for row in runs[2:]]
        assert len(values) == DRAWS
        yield dict(tag, kind="distribution", metric=metric, actual=actual,
                   inverse_mean_matched=runs[1][metric], permutation_median=median(values),
                   p_upper=(1 + sum(value >= actual for value in values)) / (DRAWS + 1))


def placebo(run_book, market, locked):
    rows = []
    for window, mode in product(("IS", "OOS"), ("UNCAP", locked)):
        dates, flags, mean = placebo_schedule(market, window)
        tag = dict(window=window, cap_mode=mode, method="m200_same_state_run_lengths",
                   mean_attack_target_pct=mean, capital=CAPITAL, level=3)
        runs = []
        for kind, draw, seed, path in placebo_paths(market, window, dates, flags, mean):
            book = run_book("E4M_ANN", window, CAPITAL, 3, mode, weak=path)
            scores = statistics(book, market.days)
            runs.append(dict(tag, kind=kind, draw=draw, seed=seed,
                             **{metric: scores[metric] for metric in METRICS}))
        rows.extend(runs)
        rows.extend(distributions(tag, runs))
        print(f"Placebo {window} {mode}: {DRAWS}", flush=True)
    return rows


def replay_inputs():
    phase6.runtime()
    market = Market(ROOT)
    study = Study(market, ROOT)
    industries = indcap.industries_for(ROOT, market.stock.codes)
    xcase, xdata, *_ = phase9b_choice()
    assert xcase.key == "X3_TOP2_ABSMOM_BOND_ANN"
    xstudy = Experiment(market, study, xdata)

    def run_book(key, window, capital, level, mode, *, weak=None):
        span = SPANS[window]
        study.prepare(bisect_right(market.days, span[1]))
        return indcap.replay(market, span, capital, settings(key, level), study.defense[True],
                             study.attack[True] if key.startswith("E4M") else {}, industries,
                             max_per_industry=indcap.CAPS[mode], weak=weak)

    return market, study, xcase, xstudy, run_book


def blend(market, e4m, xbook):
    return multi.blend({"E4M": e4m, "XAsset": xbook}, BLEND_WEIGHTS, market.days)


def assert_metrics(metrics, reference):
    assert all(abs(metrics[field] - float(reference[field])) < 1e-9 for field in METRICS), (metrics, reference)


def blend_placebo():
    manifest = json.loads(MANIFEST.read_bytes())
    sources = {name: digest(OUT / name) for name in (LOCK.name, SINGLE_LEG_PLACEBO_CSV, "phase12_blend_summary.csv")}
    assert all(manifest["report_sha256"][name] == sha for name, sha in sources.items())
    lock = json.loads(LOCK.read_bytes())
    locked = lock["LOCKED_INDCAP"]
    market, _, xcase, xstudy, run_book = replay_inputs()
    assert (locked, lock["model"], lock["window"], lock["dates"], lock["capital_rmb"], lock["level"], lock["xasset"]) == (
        "INDCAP2", "BLEND_60_40", "IS", list(WINDOWS["IS"]), CAPITAL, 3, xcase.key)
    routes = {"UNCAP": "BLEND_60_40_BASE", locked: "BLEND_60_40_INDCAP"}
    single = {(r["window"], r["cap_mode"], r["kind"], r["draw"]): r
              for r in read_rows(OUT / SINGLE_LEG_PLACEBO_CSV) if r["kind"] != "distribution"}
    anchors = {(r["window"], r["key"]): r for r in read_rows(OUT / "phase12_blend_summary.csv")
               if int(r["level"]) == 3 and r["key"] in routes.values()}
    rows = []
    for window in ("IS", "OOS"):
        xbook = xstudy.run(xcase, window, CAPITAL, 3)
        dates, flags, mean = placebo_schedule(market, window)
        first, end = xbook["first"], xbook["end"]
        tag = dict(window=window, first=market.days[first], last=market.days[end - 1], sessions=end - first,
                   method="m200_same_state_run_lengths", e4m_mean_attack_target_pct=mean,
                   capital=CAPITAL, level=3, xasset=xcase.key)
        cases = {mode: dict(tag, key=key, cap_mode=mode) for mode, key in routes.items()}
        paired = "INDCAP_MINUS_BASE"
        cases[paired] = dict(tag, key="BLEND_60_40_INDCAP_MINUS_BASE", cap_mode=paired)
        runs = {key: [] for key in cases}
        for kind, draw, seed, path in placebo_paths(market, window, dates, flags, mean):
            sample = dict(kind=kind, draw=draw, seed=seed)
            for mode, key in routes.items():
                e4m = run_book("E4M_ANN", window, CAPITAL, 3, mode, weak=path)
                reference = single[window, mode, kind, str(draw) if draw else ""]
                assert reference["seed"] == (str(seed) if seed is not None else "")
                assert_metrics(statistics(e4m, market.days), reference)
                book = blend(market, e4m, xbook)
                scores = statistics(book, market.days)
                nav = int(book["nav"][-1])
                if kind == "actual":
                    anchor = anchors[window, key]
                    assert (scores["first"], scores["last"], scores["sessions"], nav) == (
                        anchor["first"], anchor["last"], int(anchor["sessions"]), int(anchor["nav_cents"]))
                    assert_metrics(scores, anchor)
                runs[mode].append(dict(cases[mode], **sample, nav_cents=nav, **book["costs"],
                                       **{metric: scores[metric] for metric in METRICS}))
            base, limited = runs["UNCAP"][-1], runs[locked][-1]
            runs[paired].append(dict(cases[paired], **sample,
                                     **{metric: limited[metric] - base[metric] for metric in METRICS}))
        for mode, trials in runs.items():
            rows.extend(trials)
            rows.extend(distributions(cases[mode], trials))
        print(f"Blend placebo {window}: {DRAWS} paired paths, actual NAV anchors matched", flush=True)
    assert all(digest(OUT / name) == sha for name, sha in sources.items())
    status = dict(locked_indcap=locked, level=3, capital_rmb=CAPITAL, xasset=xcase.key,
                  weights=dict(e4m=BLEND_WEIGHTS[0], xasset=BLEND_WEIGHTS[2]),
                  windows=["IS", "OOS"], paired_paths_per_window=DRAWS, portfolio_draws=4 * DRAWS,
                  paired_delta_draws=2 * DRAWS, rows=len(rows), sources_sha256=sources,
                  actual_nav_anchors_matched=True, single_leg_metrics_and_seeds_matched=True,
                  repartition="signed_phase10_annual_rebalance", xasset_paths_per_window=1,
                  stock_issues=market.coverage["stock_issues"], etf_issues=market.coverage["etf_issues"],
                  etf_coverage_source="phase12_backtest_status.json",
                  production_replay=market.coverage["production_replay"])
    return status, rows


def backtest():
    market, study, xcase, xstudy, run_book = replay_inputs()

    x_is = xstudy.run(xcase, "IS", CAPITAL, 3)
    candidates = []
    for mode in ("INDCAP1", "INDCAP2"):
        scores = summary(blend(market, run_book("E4M_ANN", "IS", CAPITAL, 3, mode), x_is), market.days)
        candidates.append(dict(cap_mode=mode, **{m: scores[m] for m in METRICS}))
    selected = lock_selection(candidates, xcase.key)
    print(f"IS lock: {selected}", flush=True)

    anchor = {(r["window"], int(r["level"])): r for r in read_rows(
        ROOT / "reports/phase10_multialpha/phase10_blend_summary.csv") if r["key"] == "BLEND_E4M_XASSET_60_40"}
    ablation, blends = [], []
    for window, capital, level in product(SPANS, CAPITALS, (3, 4)):
        cell = {}
        for key, mode in product(MODELS, indcap.CAPS):
            book = run_book(key, window, capital, level, mode)
            if mode == "UNCAP":
                model, clock = MODELS[key]
                signed = study.run(model, level, clock if model == "E4M" else None, window, capital)
                assert all(np.array_equal(book[f], signed[f]) for f in ("nav", "cash"))
            cell[key, mode] = book
            ablation.append(dict(key=key, window=window, capital=capital, level=level, cap_mode=mode,
                                 industry_labels="static_industry_clean", **summary(book, market.days)))
        if capital == CAPITAL and window in WINDOWS:
            xbook = xstudy.run(xcase, window, capital, level)
            for mode in indcap.CAPS:
                scores = summary(blend(market, cell["E4M_ANN", mode], xbook), market.days)
                name = ("BLEND_60_40_BASE" if mode == "UNCAP" else
                        "BLEND_60_40_INDCAP" if mode == selected else f"BLEND_60_40_{mode}")
                if mode == "UNCAP":
                    assert_metrics(scores, anchor[window, level])
                blends.append(dict(key=name, window=window, capital=capital, level=level, cap_mode=mode, **scores))
        print(f"{window} {capital} L{level} replay complete", flush=True)
    phase6.write_csv(OUT / "phase12_indcap_ablation.csv", ablation)
    phase6.write_csv(OUT / "phase12_blend_summary.csv", blends)
    phase6.write_csv(OUT / SINGLE_LEG_PLACEBO_CSV, placebo(run_book, market, selected))
    coverage = market.coverage.copy()
    coverage["etf_coverage"] = dict(coverage["etf_coverage"])
    for col, code in enumerate(xstudy.market.etf.codes):
        rows = np.flatnonzero(xstudy.market.etf.opened[:, col])
        coverage["etf_coverage"][code] = dict(rows=len(rows), first=market.days[rows[0]],
                                             last=market.days[rows[-1]], availability="trade_date_close")
    return dict(locked_indcap=selected, ablation_rows=len(ablation), blend_rows=len(blends),
                placebo_draws_per_case_window=DRAWS, **coverage)


def forward_comparison(database):
    from research.pit import etf_ledger
    from research.v2.factors import OpenSessionMomentum, stock_order
    from research.v2.phase12_observer import forward_market, source_entries

    day = "2026-11-26"
    entries = [entry for entry in source_entries(database) if entry[0] <= day]
    assert entries and entries[-1][0] == day, f"{database} 缺当日已入账行情"
    market = forward_market(entries)
    industries = indcap.industries_for(ROOT, market.stock.codes)
    groups = dict(zip(market.stock.codes, industries, strict=True))
    defense = {i: stock_order(market.stock, market.member, i, composite=False) for i in market.weeks}
    momentum = OpenSessionMomentum(market.etf.adjusted, market.etf.opened)
    attack = {i: momentum.rank(i, range(len(market.etf.codes)), etf_ledger.Signal(240, 20))
              for i in market.month_end}
    rows = []
    for key, capital, level, mode in product(MODELS, CAPITALS, (3, 4), indcap.CAPS):
        book = indcap.replay(market, (entries[0][0], day), capital, settings(key, level), defense,
                             attack if key.startswith("E4M") else {}, industries,
                             max_per_industry=indcap.CAPS[mode], trace=True)
        for row in book["positions"][-1]:
            code = row["code"]
            rows.append(dict(day=day, key=key, capital=capital, level=level, cap_mode=mode,
                             name=market.names[code], industry=groups.get(code), **row))
    phase6.write_csv(OUT / "phase12_holdings_2026-11-26.csv", rows)
    source = database.relative_to(ROOT).as_posix() if database.is_relative_to(ROOT) else database.as_posix()
    return dict(as_of_session=day, source_db=source, snapshot_rows=len(rows))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--backtest", action="store_true")
    action.add_argument("--blend-placebo", action="store_true")
    action.add_argument("--build-accuracy-baseline", action="store_true")
    action.add_argument("--refresh-accuracy", action="store_true")
    action.add_argument("--verify-offline", action="store_true")
    action.add_argument("--refresh-local", action="store_true")
    action.add_argument("--snapshot", action="store_true")
    parser.add_argument("--source-db", type=Path,
                        default=ROOT / ".docker_runtime/shadow/shadow_v7a.sqlite3")
    args = parser.parse_args()
    require_runtime_guard()
    verify_protection()
    offline = Offline()
    sys.addaudithook(offline)
    with forbid_http() as network:
        if args.backtest:
            result, filename = backtest(), "phase12_backtest_status.json"
        elif args.blend_placebo:
            result, blend_trials = blend_placebo()
            filename = BLEND_PLACEBO_STATUS
        elif args.build_accuracy_baseline or args.refresh_accuracy:
            from research.v2 import phase12_accuracy as accuracy
            if args.build_accuracy_baseline:
                result, filename = accuracy.historical(ROOT), accuracy.HISTORY
            else:
                from backend.app.config import Settings as AppSettings
                result = accuracy.live_refresh(AppSettings.from_env())
                filename = None
        elif args.snapshot:
            result, filename = forward_comparison(args.source_db.resolve()), "phase12_holdings_status.json"
        else:
            from research.v2 import phase12_observer as observer
            if args.verify_offline:
                result, filename = observer.verify_offline(ROOT), "phase12_offline_verification.json"
            else:
                from backend.app.config import Settings as AppSettings
                config = AppSettings.from_env()
                result = observer.refresh(config.shadow_dir, database=config.database)
                filename = "phase12_local_observer_status.json"
        assert offline.attempts == network["attempts"] == 0
    verify_protection()
    if args.blend_placebo:
        phase6.write_csv(OUT / BLEND_PLACEBO_CSV, blend_trials)
    result["market_http_requests"] = network["attempts"]
    if filename:
        write_json(OUT / filename, result)
    print(json.dumps({key: value for key, value in result.items() if key not in ("capitals", "results_by_capital")},
                     ensure_ascii=False, default=str), flush=True)


if __name__ == "__main__":
    main()
