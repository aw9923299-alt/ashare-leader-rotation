"""Compare default paper accounts using local journal copies and temporary SQLite books."""

import argparse
from dataclasses import replace
from datetime import date
from hashlib import file_digest
import json
import logging
from math import sqrt
from pathlib import Path
from shutil import copyfile, copytree, ignore_patterns
import sqlite3
import sys
from tempfile import TemporaryDirectory

from fastapi import HTTPException

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.config import Settings
from backend.app.phase26_schemas import PaperCreate
from backend.app.services import paper_portfolio_service as paper
from backend.app.services.paper_analytics import SESSIONS_PER_YEAR, changes, fee_total, volatility
from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.v2 import phase15_three_pillar_observer as observer

CAPITAL_CENTS = 45_000_000


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def copy_journals(source, destination, *, refresh_observer):
    files = [Path("shadow_v7a.sqlite3")]
    if not refresh_observer:
        files.append(Path(observer.FOLDER, observer.DB_NAME))
    inputs = {}
    for file in files:
        primary = source / file
        if not primary.is_file():
            raise ValueError(f"Local journal missing: {file}")
        wal = file.with_name(file.name + "-wal")
        for item in (file, wal):
            if item == file or (source / item).is_file():
                inputs[item] = digest(source / item)
    for item, expected in inputs.items():
        target = destination / item
        target.parent.mkdir(parents=True, exist_ok=True)
        copyfile(source / item, target)
        if digest(target) != expected:
            raise ValueError(f"Local journal changed during copy: {item}")
    for file in files:
        wal = file.with_name(file.name + "-wal")
        if (source / wal).is_file() != (wal in inputs):
            raise ValueError(f"Local journal WAL appeared or disappeared during copy: {file}")
    if any(digest(source / item) != expected for item, expected in inputs.items()):
        raise ValueError("Local journals changed during copy")
    quotes = Path(observer.FOLDER, "xasset_quotes")
    if not (source / quotes).is_dir():
        raise ValueError("Local xasset quote evidence is missing")
    copytree(source / quotes, destination / quotes, ignore=ignore_patterns(".pit.lock"))
    return {item.as_posix(): value for item, value in inputs.items()}


def tracking_error(curve):
    aligned = [row for row in curve if row["official_model_nav_norm"] and row["nav_cents"] > 0]
    own = changes([r["nav_cents"] for r in aligned])
    official = changes([r["official_model_nav_norm"] for r in aligned])
    residual = volatility([a - b for a, b in zip(own, official, strict=True)])
    return residual * sqrt(SESSIONS_PER_YEAR) * 100 if residual is not None else None


def replay(settings, market, begin):
    outcomes = {}
    settings.shadow_dir.mkdir()
    with paper.connection(settings, write=True) as db:
        for key in paper.DEFAULT_COMPARISON_MODELS:
            model = paper.check_model(market, key)
            openings = {market.opening_day(signal) for signal in model.signals}
            first_opening = next((day for day in market.days if day in openings), None)
            if first_opening is None:
                raise ValueError(f"{key}: no executable opening in the local window")
            payload = PaperCreate(name=key, model_key=key, initial_cash_cents=CAPITAL_CENTS, start_mode="backfill",
                                  start_day=date.fromisoformat(first_opening), auto_rebalance=True)
            start = paper.portfolio_start(market, payload)
            account, _ = paper.insert_portfolio(db, market, payload, start, settings=settings, is_default_suite=True)
            curve = [r for r in paper.curve_rows(db, account["id"]) if r["day"] >= begin]
            trades = [r for r in paper.fill_rows(db, account["id"]) if r["trade_day"] >= begin]
            if not curve:
                raise ValueError(f"{key}: no ledger rows overlap the comparison window")
            fees = sum(map(fee_total, trades))
            slippage = sum(r["slippage_cents"] for r in trades)
            outcomes[key] = dict(
                replay_start=start, first_measured=curve[0]["day"], last=curve[-1]["day"], sessions=len(curve),
                fills=len(trades), fees_cents=fees, slippage_cents=slippage,
                friction_cents=fees + slippage, final_nav_cents=curve[-1]["nav_cents"],
                annualized_tracking_error_pct=tracking_error(curve),
                provisional_sessions=sum(r["is_provisional"] for r in curve))
    return outcomes


def compare(source, start, end, *, refresh_observer=False):
    with forbid_http() as audit, TemporaryDirectory(prefix="paper-rebalance-deadband-") as folder:
        scratch = Path(folder)
        snapshot = scratch / "source"
        input_sha256 = copy_journals(source, snapshot, refresh_observer=refresh_observer)
        settings = replace(Settings.from_env(), shadow_dir=snapshot, database=snapshot / "shadow_v7a.sqlite3",
                           paper_rebalance_min_trade_rmb=0, paper_rebalance_min_drift_pct=0)
        if refresh_observer:
            status = observer.refresh(settings, allow_market_http=False)
            if status["xasset_quotes_status"] != "synced":
                raise ValueError("The rebuilt observer could not cover the committed shadow sessions")
        market = paper.load_market(settings)
        available = [day for day in market.days if day <= end]
        measured = [day for day in available if day >= start]
        if not measured:
            raise ValueError("No committed sessions overlap the requested dates")
        market = replace(market, days=available)
        baseline = replay(replace(settings, shadow_dir=scratch / "disabled"), market, start)
        enabled = replay(replace(settings, shadow_dir=scratch / "enabled",
                                 paper_rebalance_min_trade_rmb=5000, paper_rebalance_min_drift_pct=1.5), market, start)
        rows = []
        for key, before in baseline.items():
            after = enabled[key]
            saving = before["friction_cents"] - after["friction_cents"]
            rows.append(dict(model=key, disabled=before, enabled=after, savings_rmb=saving / 100,
                             savings_bps_of_initial_capital=saving * 10_000 / CAPITAL_CENTS,
                             final_nav_delta_cents=after["final_nav_cents"] - before["final_nav_cents"]))
        if audit["market_http_requests"]:
            raise RuntimeError("Offline paper comparison attempted network access")
        return dict(status="ok", initial_capital_cents=CAPITAL_CENTS,
                    requested_window=[start, end], available_window=[measured[0], measured[-1]],
                    missing_requested_boundaries=[d for d in (start, end) if d not in available],
                    measured_sessions=measured, rebuilt_observer=refresh_observer, input_sha256=input_sha256,
                    models=rows, **audit)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--shadow-dir", type=Path, required=True, help="Local shadow runtime used as a read-only source")
    parser.add_argument("--start", type=date.fromisoformat, default=date(2026, 12, 1))
    parser.add_argument("--end", type=date.fromisoformat, default=date(2026, 12, 8))
    parser.add_argument("--refresh-observer", action="store_true",
                        help="Rebuild the observer only in the copy from local committed packets")
    args = parser.parse_args()
    if args.start > args.end:
        parser.error("--start must precede or equal --end")
    require_runtime_guard()
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, format="%(message)s")
    with forbid_http() as audit:
        try:
            result = compare(args.shadow_dir.resolve(), args.start.isoformat(), args.end.isoformat(),
                             refresh_observer=args.refresh_observer)
        except (ValueError, OSError, RuntimeError, sqlite3.Error, HTTPException) as exc:
            reason = exc.detail if isinstance(exc, HTTPException) else str(exc)
            print(json.dumps(dict(status="failed", reason=reason, **audit), ensure_ascii=False))
            return 1
    print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
