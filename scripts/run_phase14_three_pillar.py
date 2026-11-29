"""Run Phase 14 research, anchors, and publication under the offline socket guard."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.run_phase5a_multi_shadow import forbid_http


def run(guard):
    from research.v2.phase13_artifacts import write, write_csv
    from research.v2.phase14_artifacts import OUT, capture
    from research.v2.phase14_publish import publish
    from research.v2.phase14_study import PRIMARY, SPANS, Study
    from research.v2.phase14_walkforward import (WF_DEFENSE, WF_FULL, WF_MACRO, paired, static_lock, walkforward)

    capture()
    study = Study()
    anchor = study.anchors()
    write(OUT / "phase14_anchors.json", dict(rows=anchor, max_error_cents=0))
    print(f"Phase 14 {len(anchor)} 组签发锚点逐分通过", flush=True)
    lock = static_lock(study)
    print(f"Phase 14 静态 IS 锁定 {lock['defense']} / {lock['macro']}", flush=True)
    folds, stitched, fold_locks = walkforward(study)
    write_csv(OUT / "phase14_walkforward_folds.csv", folds)
    write_csv(OUT / "phase14_walkforward_equity.csv", walkforward_equity(study.days, stitched))
    pillars, soft = matrix(study, lock)
    write_csv(OUT / "phase14_pillar_summary.csv", pillars)
    write_csv(OUT / "phase14_soft_defense_summary.csv", soft)
    pairs = []
    from research.v2.phase14_books import BASE
    from research.v2.phase14_study import LEGACY
    for window in ("IS", "OOS"):
        span = SPANS[window]
        benchmarks = {key: study.book(key, span) for key in (BASE, LEGACY)}
        for key in (lock["macro"], lock["defense"]):
            pairs.append((key, window, study.book(key, span), benchmarks))
        pairs.append(("STATIC_THREE_PILLAR", window, study.combination(lock["defense"], lock["macro"], 60, span), benchmarks))
    for key in (WF_MACRO, WF_DEFENSE, WF_FULL):
        pairs.append((key, "WF_OOS", stitched[key], {b: stitched[b] for b in (BASE, LEGACY)}))
    selected = [*lock["selected"], WF_MACRO, WF_DEFENSE, WF_FULL]
    draws = paired(study, selected, pairs)
    write_csv(OUT / "phase14_placebo_mc.csv", draws)
    print(f"Phase 14 配对置换覆盖 {len(set(selected))} 个锁定项", flush=True)
    forward = forward_holdings(study)
    assert guard["attempts"] == 0
    write(OUT / "phase14_study_status.json", dict(
        stage2_http_requests=guard["attempts"], status="verified", level=3, capital=PRIMARY,
        pillar_rows=len(pillars), soft_rows=len(soft), walkforward_rows=len(folds), archive_anchor_rows=len(anchor),
        placebo_draw_rows=sum(r["kind"] == "draw" for r in draws), selected=selected,
        fold_count=len(fold_locks), coverage=study.coverage, forward=forward))
    publish()


def walkforward_equity(days, stitched):
    reference = next(iter(stitched.values()))
    first, end = reference["first"], reference["end"]
    assert all((book["first"], book["end"]) == (first, end) for book in stitched.values())
    return [dict(trade_date=day, **{key: int(book["nav"][i]) for key, book in stitched.items()})
            for i, day in enumerate(days[first:end])]


def matrix(study, lock):
    from itertools import product

    from research.v2.phase14_books import BASE, SOFT
    from research.v2.phase14_study import LEGACY, PRIMARY, SPANS, START, STRESS, slice_book
    from research.v2.phase14_walkforward import FOLDS, relative_turn
    from research.v2.study import CAPITALS
    from research.v2.unified_book import ANN, CONT

    pillars, soft = [], []
    variants = list(dict.fromkeys((BASE, lock["defense"])))
    combos = {f"{eq}__{asset}__{mix}_{100-mix}": (eq, asset, mix)
              for eq, asset, mix in product(variants, study.macros, (70, 60, 50))}
    combos["STATIC_THREE_PILLAR"] = lock["defense"], lock["macro"], 60
    guard_clocks = (lock["defense"], lock["macro"], "STATIC_THREE_PILLAR", BASE, LEGACY)
    clips = STRESS | {f"FOLD_{n}_TEST": (start, end) for n, (_, start, end) in enumerate(FOLDS, 1)}
    for window, span in SPANS.items():
        for capital, level in product(CAPITALS, (3, 4)):
            for clock in (ANN, CONT):
                for key in (BASE, LEGACY, *SOFT, *study.macros, *combos):
                    if clock == CONT and key not in guard_clocks:
                        continue
                    book = (study.combination(*combos[key], span, capital, level, clock) if key in combos
                            else study.book(key, span, capital, level, clock))
                    legs = combos.get(key)
                    row, _ = study.summary(book, key=key, window=window, level=level, capital=capital, clock=clock,
                                           equity=legs[0] if legs else None, macro=legs[1] if legs else None,
                                           equity_weight_pct=legs[2] if legs else None)
                    sink = soft if key in SOFT else pillars
                    sink.append(row)
                    if key == BASE:
                        soft.append(row.copy())
                    if window == "W1":
                        for clip, bounds in clips.items():
                            clipped = slice_book(book, study.days, bounds)
                            clipped_row, _ = study.summary(clipped, key=key, window=clip, level=level, capital=capital, clock=clock,
                                                           equity=row["equity"], macro=row["macro"],
                                                           equity_weight_pct=row["equity_weight_pct"])
                            sink.append(clipped_row)
                            if key == BASE:
                                soft.append(clipped_row.copy())
        print(f"Phase 14 {window} {len(pillars)} 压舱组合行 / {len(soft)} 防御行", flush=True)
        study.cached.clear()
    for rows in (pillars, soft):
        ref = {(row["window"], row["capital"], row["level"], row["clock"]): row for row in rows if row["key"] == BASE}
        for row in rows:
            base = ref[row["window"], row["capital"], row["level"], row["clock"]]
            row.update(turnover_delta_vs_e4m_pct=relative_turn(row, base),
                       cagr_delta_vs_e4m_pp=row["cagr_pct"] - base["cagr_pct"],
                       max_dd_improvement_vs_e4m_pp=row["max_dd_pct"] - base["max_dd_pct"],
                       calmar_delta_vs_e4m=(row["calmar"] - base["calmar"]
                                            if row["calmar"] is not None and base["calmar"] is not None else None))
    return pillars, soft


def forward_holdings(study):
    """Read post-freeze shadow inputs; leave an unverified ETF untradeable."""
    from itertools import product

    import numpy as np

    from research.pit import etf_ledger
    from research.v2.factors import OpenSessionMomentum, stock_order
    from research.v2.phase12_observer import forward_market, source_entries
    from research.v2.phase13_artifacts import write_csv
    from research.v2.phase13_study import make_settings
    from research.v2.phase14_books import BASE, DIV, HYBRID, SOFT, defense_replay, score_map
    from research.v2.phase14_artifacts import OUT, ROOT
    from research.v2.study import CAPITALS

    date = "2026-11-26"
    db = ROOT / ".docker_runtime/shadow/shadow_v7a.sqlite3"
    entries = [entry for entry in source_entries(db) if entry[0] <= date] if db.is_file() else []
    path = OUT / "phase14_holdings_2026-11-26.csv"
    cols = ("day", "key", "capital", "level", "asset", "code", "name", "industry", "shares", "market_value_cents",
            "weight_pct", "quote_status", "target_weight_pct")
    if not entries or entries[-1][0] != date:
        write_csv(path, [], cols)
        return dict(as_of=date, status="missing_shadow_session", rows=0)
    market = forward_market(entries)
    from research.v2.phase12_observer import xasset_tape
    from scripts.collect_xasset_sidecar import read_quotes
    quote_folder = db.parent / "observer_v12/xasset_quotes"
    quotes = read_quotes(quote_folder, entries)
    has_div = date in quotes
    codes = tuple(market.etf.codes) + (DIV,)
    ci = [study.codes.index(c) for c in codes]
    history = {k: v[:, ci] for k, v in study.panel.items() if v.ndim == 2} | {"codes": np.array(codes)}
    packets = {day: quotes.get(day, {"quotes": {DIV: {"status": "pending"}}, "events": []}) for day, _ in entries}
    if quotes:
        packets = {day: dict(p, quotes={DIV: p["quotes"][DIV]},
                              events=[event for event in p["events"] if event["code"] == DIV])
                   for day, p in packets.items()}
    hybrid = xasset_tape(market, history, study.actions, entries, packets)
    rank = {i: stock_order(market.stock, market.member, i, composite=False) for i in market.weeks if i}
    scores = score_map(market, rank, len(market.days))
    momentum = OpenSessionMomentum(market.etf.adjusted, market.etf.opened)
    attack = {i: momentum.rank(i, range(len(market.etf.codes)), etf_ledger.Signal(240, 20)) for i in market.month_end}
    rows = []
    for key, capital, level in product((BASE, *SOFT), CAPITALS, (3, 4)):
        tape = hybrid if key == HYBRID else market
        book = defense_replay(tape, (entries[0][0], date), capital, make_settings("E4M", "ANN", level),
                              key, rank, attack, study.industries, scores)
        tag = dict(day=date, key=key, capital=capital, level=level)
        for row in book["closing_positions"]:
            rows.append(dict(tag, **row, name=market.names.get(row["code"], "上证红利 ETF" if row["code"] == DIV else row["code"]),
                             quote_status="observed", weight_pct=100 * row["market_value_cents"] / book["nav"][-1]))
        if key == HYBRID and not has_div:
            rows.append(dict(tag, asset="etf", code=DIV, name="上证红利 ETF", target_weight_pct=25,
                             quote_status="missing_forward_quote"))
    write_csv(path, rows, cols)
    return dict(as_of=date, status="verified" if has_div else "verified_stock_and_etf5_dividend_quote_pending",
                rows=len(rows), source=db.relative_to(ROOT).as_posix())


if __name__ == "__main__":
    with forbid_http() as state:
        run(state)
        assert state["attempts"] == 0
