"""Offline IVOL and cross-asset momentum ablation."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts.run_phase5a_multi_shadow import forbid_http


def main():
    with forbid_http() as guard:
        from research.v2.phase13_artifacts import OUT, SCOLS, capture, write, write_csv
        from research.v2.phase13_study import (
            ANN, BASE, BLEND_A, BLEND_BASE, CONT, HITS, IVOL_RULES, PRIMARY, RAW, SPANS,
            X3_BLENDS, X3_RULES, Phase13Study, choose, paired_draws,
        )
        capture()
        study = Phase13Study()
        standard = ("IS", "W1", "OOS", "W_Bear")
        anchors = study.anchors(("IS",))
        ivol, a1 = choose(study, IVOL_RULES, BASE, HITS[0])
        x3, a2 = choose(study, X3_RULES, RAW, HITS[1])
        study.blends[BLEND_A] = ivol, x3
        selected = {ivol: BASE, x3: RAW, BLEND_A: BLEND_BASE}
        write(OUT / "phase13_track_a_is_lock.json", dict(
            track="A", window="IS", dates=SPANS["IS"], clock=ANN, level=3, capital=PRIMARY,
            a1=a1, a2=a2, selected=selected,
            ordering="hit_rate_desc_calmar_desc_key_desc", blend_components=[ivol, x3]))
        print(f"Phase 13 IS 锁定 {ivol}、{x3}", flush=True)
        anchors += study.anchors(standard[1:])
        comparisons = {"DEF50": None, BASE: None, "E4M_CONT": None, RAW: None, BLEND_BASE: None,
                       **dict.fromkeys(IVOL_RULES, BASE), **dict.fromkeys(X3_RULES[1:], RAW),
                       **dict.fromkeys((*X3_BLENDS, BLEND_A), BLEND_BASE)}
        clocks = {k: (ANN, CONT) for k in (*X3_RULES, *X3_BLENDS, BLEND_BASE, BLEND_A, ivol)}
        clocks[BASE] = (ANN,)
        clocks["E4M_CONT"] = (CONT,)
        rows = study.matrix(comparisons, clocks)
        draws = paired_draws(study, "A", selected)
        assert guard["attempts"] == 0
        write_csv(OUT / "phase13_track_a_summary.csv", rows, SCOLS)
        write(OUT / "phase13_track_a_evidence.json", dict(
            track_a_http_requests=guard["attempts"], status="verified",
            anchors=anchors, selected=selected, summary_rows=len(rows),
            x3_signed_scope="Phase 9B sidecar-risk E4M/X3 weighted book",
            x3_experiment_scope="ETF5 + gold + dividend; pure ETF leg, standalone and 60/40 blend",
            coverage=study.coverage, placebo_distributions=[r for r in draws if r["kind"] == "distribution"]))
        from research.v2.phase13_publish import publish, write_draws
        write_draws("A", draws)
        publish()
        assert guard["attempts"] == 0


if __name__ == "__main__":
    main()
