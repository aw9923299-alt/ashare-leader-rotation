"""Run the ABR study entirely offline, conditional on verified Stage 1 evidence."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.run_phase5a_multi_shadow import forbid_http


def main():
    with forbid_http() as guard:
        run(guard)
        assert guard["attempts"] == 0


def run(guard):
    from bisect import bisect_left
    from datetime import date

    from research.pit.pit_backtest_engine import read_rows
    from research.v2.audit import digest
    from research.v2.phase13_abr import RULES, abr_vetoes, announcement_returns, factor_court, visible_panel
    from research.v2.phase13_artifacts import COURT_COLS, DATA, FREEZE, OUT, SCOLS, capture, read, write, write_csv
    from research.v2.phase13_publish import publish, write_draws
    from research.v2.phase13_study import (
        ANN, BASE, BLEND_BASE, CONT, HITS, PRIMARY, SPANS, Phase13Study, choose, paired_draws,
    )
    from scripts.fetch_phase13_earnings_dates import BUDGET, DATES, INTERVAL, RAW, parse_day

    capture()
    audit_path = DATA / "compiled/pit_earnings_audit.json"
    stage = read(audit_path) if audit_path.is_file() else {}
    lock_path = OUT / "phase13_track_a_is_lock.json"
    lock = OUT / "phase13_is_selection_lock.json"
    report = OUT / "phase13_track_b_evidence.json"
    summary = OUT / "phase13_track_b_summary.csv"
    court_path = OUT / "phase13_abr_factor_court.csv"
    corr = OUT / "phase13_abr_factor_corr.csv"
    corr_cols = ("window", "freq", "factor", "other_factor", "rank_corr", "signals")
    a_lock_sha = digest(lock_path) if lock_path.is_file() else None
    common = dict(window="IS", dates=SPANS["IS"], clock=ANN, level=3, capital=PRIMARY,
                  track_a_lock_sha256=a_lock_sha)
    if stage.get("stage1_status") != "verified":
        reason = stage.get("reason") or "缺少 verified Stage 1 签发明细"
        write(lock, dict(common, status="blocked", reason=reason, selected={}))
        write_csv(summary, [], SCOLS)
        write_csv(court_path, [], COURT_COLS)
        write_csv(corr, [], corr_cols)
        write_draws("B", [])
        write(report, dict(status="blocked", reason=reason, stage2_http_requests=guard["attempts"]))
        publish()
        print(f"Phase 13 Stage 2 blocked | HTTP {guard['attempts']} | {reason}", flush=True)
        return

    assert stage["completed_periods"] == list(DATES) and stage["freeze_date"] == FREEZE
    assert stage["coverage"]["coverage_pct"] >= 80 and stage["coverage_full_signed_667"]["pit_stock_count"] == 667
    assert 0 <= stage["stage1_total_http_requests"] <= stage["stage1_http_budget"] <= BUDGET
    assert stage["stage1_min_dispatch_interval_seconds"] >= INTERVAL
    first_pages = set()
    for receipt, sha in stage["receipt_sha256"].items():
        assert Path(receipt).name == receipt and digest(RAW / receipt) == sha
        record = read(RAW / receipt)
        response = record["response"]
        assert Path(response).name == response and digest(RAW / response) == record["compressed_sha256"]
        if record["params"]["offset"] == 0:
            first_pages.add(record["params"]["end_date"])
    assert first_pages == set(DATES)
    table = DATA / "compiled/pit_earnings_dates.csv"
    assert digest(table) == stage["compiled_sha256"]
    source = read_rows(table)
    assert len(source) == stage["compiled_rows"] == len({(r["ts_code"], r["end_date"]) for r in source})
    a = read(lock_path)
    assert tuple(a["dates"]) == SPANS["IS"] and (a["clock"], a["level"], a["capital"]) == (ANN, 3, PRIMARY)
    ivol, x3 = a["blend_components"]
    study = Phase13Study()
    stock = study.base.stock
    columns = {code: i for i, code in enumerate(stock.codes) if study.base.member[:, i].any()}
    assert stage["coverage"]["pit_stock_count"] == len(columns)
    freeze = parse_day(FREEZE)
    assert all(r["ts_code"] in columns and parse_day(r["end_date"]) <= parse_day(r["actual_date"]) <= freeze for r in source)
    terminal = {columns[code]: bisect_left(study.base.days, date.fromisoformat(pack["delisting"]["delist_date"]).isoformat())
                for code, pack in stock.panel["corporate_actions"].items() if code in columns and pack["delisting"]}
    suspended = stock.panel["is_full_suspended"] | stock.panel["is_inferred_suspended"]
    stop = bisect_left(study.base.days, SPANS["OOS"][0])
    is_events, _ = announcement_returns(study.base.days[:stop], columns, study.features.adjusted[:stop],
                                         stock.index_close[:stop], stock.opened[:stop], suspended[:stop], terminal,
                                         (r for r in source if r["actual_date"] <= SPANS["IS"][1]))
    is_panel = visible_panel(stock.opened[:stop].shape, is_events)
    study.prepare("IS")
    sessions = study.study.defense[True]
    study.vetoes.update(abr_vetoes(study.base, is_panel, sessions))
    winner, selection = choose(study, RULES, BASE, HITS[0])
    combined = "DEFENSE_ABR_IVOL"
    combo = "COMBO_FINAL"
    selected = {winner: BASE, combo: BLEND_BASE}
    write(lock, dict(common, status="locked", abr=selection, selected=selected, components=[winner, ivol, x3],
                     stage1_audit_sha256=digest(audit_path)))
    print(f"Phase 13 ABR IS 锁定 {winner}，组合分腿 {ivol}、{x3}", flush=True)
    events, audit = announcement_returns(study.base.days, columns, study.features.adjusted, stock.index_close,
                                         stock.opened, suspended, terminal, source)
    panel = visible_panel(stock.opened.shape, events)
    study.prepare("W1")
    study.vetoes.update(abr_vetoes(study.base, panel, sessions))
    rules = tuple(study.vetoes[k] for k in (winner, ivol) if k in study.vetoes)
    if rules:
        study.vetoes[combined] = rules
    study.blends[combo] = (combined if rules else BASE, x3)
    comparisons = {"DEF50": None, BASE: None, "E4M_CONT": None, BLEND_BASE: None,
                   **dict.fromkeys(RULES, BASE), combo: BLEND_BASE}
    clocks = {"E4M_CONT": (CONT,), BLEND_BASE: (ANN, CONT), combo: (ANN, CONT)}
    if winner in RULES:
        clocks[winner] = ANN, CONT
    courts, correlations = [], []
    for window in ("IS", "OOS"):
        rows, matrix = factor_court(study.base, study.features, panel, SPANS[window], window)
        courts.extend(rows)
        correlations.extend(matrix)
    rows = study.matrix(comparisons, clocks)
    draws = paired_draws(study, "B", selected)
    assert guard["attempts"] == 0
    write_csv(summary, rows, SCOLS)
    write_csv(court_path, courts, COURT_COLS)
    write_csv(corr, correlations, corr_cols)
    write_draws("B", draws)
    write(report, dict(status="verified", stage2_http_requests=guard["attempts"], selected=selected,
                       events=audit, court_rows=len(courts), summary_rows=len(rows), coverage=study.coverage,
                       placebo_distributions=[r for r in draws if r["kind"] == "distribution"]))
    publish()


if __name__ == "__main__":
    main()
