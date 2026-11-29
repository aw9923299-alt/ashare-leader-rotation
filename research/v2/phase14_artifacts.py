"""Phase 14 file identities and isolated output locations."""

from research.v2.audit import digest
from research.v2.phase13_artifacts import ROOT, read, utc_now, write

OUT = ROOT / "reports/phase14_three_pillar"
DATA = ROOT / "data/pit_phase14"
COMPILED = DATA / "compiled"
MANIFEST = OUT / "phase14_manifest.json"
PANEL = "pit_phase14_etf_panel.npz"
ACTIONS = "pit_phase14_actions.json"
DATA_MANIFEST = "pit_phase14_manifest.json"
AUDIT = "pit_phase14_reconciliation_audit.csv"


def capture():
    prior_path = ROOT / "reports/phase13_winrate_and_abr/phase13_manifest.json"
    prior = read(prior_path)
    assert len(prior["before"]) == 403 and prior["before"] == prior["after"]
    expected = prior["before"] | {prior_path.relative_to(ROOT).as_posix(): digest(prior_path)}
    assert len(expected) == 404
    after = {name: digest(ROOT / name) for name in expected}
    compiled = {path.relative_to(ROOT).as_posix(): digest(path)
                for path in (ROOT / "data/pit_phase9b/compiled").rglob("*") if path.is_file()}
    if MANIFEST.is_file():
        initial = read(MANIFEST)
        assert expected == initial["before"]
    else:
        assert after == expected and compiled, "Phase 14 input verification failed before the run"
        initial = dict(phase=14, before=after, captured_before_utc=utc_now(), protected_count=len(expected),
                       phase9b_compiled_before=compiled)
    equal = after == expected and compiled == initial["phase9b_compiled_before"]
    initial.update(after=after, phase9b_compiled_after=compiled, before_after_sha256_equal=equal,
                   captured_after_utc=utc_now(), frozen_engine_sha256={name: after[name]
                   for name in ("engine.py", "offline/engine.js")})
    write(MANIFEST, initial)
    assert equal, "Phase 14 protected input differs from the start capture"
    return initial
