"""Explicitly collect holder announcements or broker reports into the local native lake."""

import argparse
from datetime import date
import json
from pathlib import Path
import sys
from time import perf_counter

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.lake.cn_native_factors import (NATIVE, SOURCES, NativeAdmissionError, PaginationUnsupported, materialize_signal_universe,
                                            synchronize_native)
from research.lake.offline import dump
from research.v2.signed_baselines import signed_inputs
from scripts.phase19_market import MarketDispatch, MarketRequestError

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", choices=SOURCES, required=True)
    parser.add_argument("--start-date", type=date.fromisoformat, required=True)
    parser.add_argument("--end-date", type=date.fromisoformat, required=True)
    parser.add_argument("--resume", action="store_true")
    args = parser.parse_args()
    if args.start_date > args.end_date:
        parser.error("start-date must be on or before end-date")
    require_runtime_guard()
    root = ROOT / "data/lake"
    started = perf_counter()
    dispatch = None
    audit = {}
    try:
        with forbid_http() as source_audit:
            paths, _ = signed_inputs(ROOT)
            materialize_signal_universe(root, paths["PIT300"])
            if source_audit["market_http_requests"]:
                raise RuntimeError("Unexpected market access while reading the signed price tape")
        dispatch = MarketDispatch(ROOT)

        def fetch(dataset, params, fields):
            try:
                return dispatch.fetch(dataset, params, fields)
            except MarketRequestError as exc:
                status = exc.diagnostic.get("http_status")
                code = exc.diagnostic.get("provider_code")
                if "offset" in params and (status in (400, 422) or code in (-1, 400, 422)):
                    raise PaginationUnsupported from None
                raise

        result = synchronize_native(root, args.dataset, args.start_date, args.end_date,
                                    fetch, resume=args.resume, audit=audit)
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        diagnostic = exc.diagnostic if isinstance(exc, (MarketRequestError, NativeAdmissionError)) else {}
        result = dict(status="failed", dataset=args.dataset, error_type=type(exc).__name__,
                      market_http_requests=dispatch.requests if dispatch else 0,
                      elapsed_seconds=round(perf_counter()-started, 2), audit=audit, evidence=diagnostic)
        path = root / NATIVE / args.dataset / "last_blocker.json"
        dump(path, result)
        print(json.dumps(result, ensure_ascii=False))
        return 1
    aggregate = {key: value for key, value in result.items() if key != "partitions"}
    receipt = dict(status="ok", dataset=args.dataset, market_http_requests=dispatch.requests,
                   elapsed_seconds=round(perf_counter()-started, 2), **aggregate)
    dump(root / NATIVE / args.dataset / "last_sync.json", receipt)
    print(json.dumps(receipt, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
