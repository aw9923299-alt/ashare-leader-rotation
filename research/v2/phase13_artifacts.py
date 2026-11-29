"""Phase 13 evidence and protection shared by the offline runners."""

import csv
import io
import json
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from research.v2.audit import digest

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "reports/phase13_winrate_and_abr"
DATA = ROOT / "data/pit_phase13"
MANIFEST = OUT / "phase13_manifest.json"
PRIOR = "reports/phase12_assistant_and_observer/phase12_manifest.json"
FREEZE = "2026-11-20"
WIN_FIELDS = ("stock_hit_rate_5d_pct", "stock_hit_rate_20d_pct", "avg_excess_20d_pp",
              "swap_win_rate_pct", "swap_avg_alpha_20d_pp", "etf_hit_rate_pct",
              "etf_avg_excess_pp", "ann_oneway_turnover_pct_true")
PCOLS = ("track", "key", "baseline", "window", "metric", "kind", "draw", "delta",
         "p_upper", "p_lower", "block_sessions", "seed")
SCOLS = ("key", "baseline", "clock", "window", "level", "capital", "first", "last", "sessions",
         "cagr_pct", "max_dd_pct", "sharpe", "calmar", *WIN_FIELDS)
COURT_COLS = ("window", "freq", "horizon", "factor", "weighting", "signals", "labels",
              "rank_ic", "icir", "ic_t_hac", "q5_q1_pp", "spread_t_hac", "hac_lags")


def read(path):
    return json.loads(path.read_bytes())


def write_bytes(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        staged = Path(stream.name)
        stream.write(content)
    try:
        staged.replace(path)
    finally:
        staged.unlink(missing_ok=True)


def write(path, payload):
    write_bytes(path, (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True,
                                 allow_nan=False, default=lambda v: v.item()) + "\n").encode("utf-8"))


def write_csv(path, rows, columns=()):
    fields = dict.fromkeys([*columns, *(key for row in rows for key in row)])
    buf = io.StringIO(newline="")
    writer = csv.DictWriter(buf, fields)
    writer.writeheader()
    writer.writerows(rows)
    write_bytes(path, buf.getvalue().encode("utf-8"))


def protection(root=ROOT):
    prior = read(root / PRIOR)
    signed = prior["after"]
    protected = {name: sha for name, sha in signed["protected"].items() if sha}
    assert len(protected) == prior["protected_count"] == 391
    assert len(signed["phase9a_source"]) == prior["phase9a_source_count"] == 11
    assert signed["phase9a_source"] == read(
        root / "reports/phase9a_v2_engine/phase9a_manifest.json")["source_sha256"]
    expected = protected | signed["phase9a_source"] | signed["frontend_lock"]
    assert {"backend/openapi.json", "frontend/package-lock.json", "engine.py", "offline/engine.js"} <= expected.keys()
    current = {name: digest(root / name) if (root / name).is_file() else None for name in expected}
    errors = sorted(name for name, sha in expected.items() if current[name] != sha)
    current[PRIOR] = digest(root / PRIOR)
    return current, errors


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def capture():
    current, errors = protection()
    result = read(MANIFEST) if MANIFEST.is_file() else dict(
        phase=13, before=current, captured_before_utc=utc_now(), protected_count=391,
        phase9a_source_count=11, unique_protected_count=len(current))
    errors = sorted(set(errors) | {k for k in current.keys() | result["before"].keys()
                                   if result["before"].get(k) != current.get(k)})
    result.update(after=current, captured_after_utc=utc_now(), protection_errors=errors,
                  before_after_sha256_equal=not errors,
                  frozen_engine_sha256={k: current[k] for k in ("engine.py", "offline/engine.js")})
    write(MANIFEST, result)
    assert not errors, f"Phase 13 signed protection mismatch: {errors}"
    return result
