"""Hand off paper sync from DailyAll to an independent, offline worker."""

import argparse
from datetime import date, datetime, timezone
import json
import time
from uuid import uuid4

from backend.app.config import Settings
from backend.app.services.phase19_offline import forbid_http
from core.integrity import IntegrityError, require_runtime_guard
from research.v2.audit import now, write_json
from scripts.phase26_storage import checked_path


REQUEST = "sync_request.json"
STATUS = "sync_status.json"
LOCK = "sync_worker.lock"
POLL_SECONDS = 2
RETRY_SECONDS = 30
MAX_RETRY_SECONDS = 300


def queue_dir(settings):
    base = settings.shadow_dir.resolve()
    directory = base / "paper"
    if directory.is_symlink() or not directory.resolve().is_relative_to(base):
        raise IntegrityError("Paper sync directory refuses linked paths")
    protected = (settings.database, base / "shadow_v7a.sqlite3", base / "observer_v15/observer_v15.sqlite3",
                 base / "wallet/wallet_user.sqlite3", directory / "paper_portfolios.sqlite3")
    for name in (REQUEST, STATUS, LOCK):
        path = directory / name
        if (path.is_symlink() or not path.resolve().is_relative_to(base)
                or (path.exists() and (not path.is_file() or path.stat().st_nlink != 1
                    or any(other.is_file() and path.samefile(other) for other in protected)))):
            raise IntegrityError("Paper sync queue refuses linked paths")
    return directory


def enqueue(settings, day):
    if settings.api_read_only:
        return {"state": "read_only", "market_http_requests": 0}
    row = {"request_id": uuid4().hex, "day": date.fromisoformat(day).isoformat(), "requested_at": now()}
    directory = queue_dir(settings)
    directory.mkdir(exist_ok=True)
    # Sync walks missing sessions, so the latest request also covers earlier ones.
    write_json(directory / REQUEST, row)
    return row | {"state": "queued", "market_http_requests": 0}


def sync_once(settings):
    from backend.app.services.paper_portfolio_service import sync

    return sync(settings)


def process_pending(settings):
    if settings.api_read_only:
        return None
    directory = queue_dir(settings)
    request, status = directory / REQUEST, directory / STATUS
    if not request.is_file():
        return None
    from backend.app.services.ops_service import Busy, lock

    try:
        with lock(directory / LOCK):
            started = {"started_at": now()}
            with forbid_http() as audit:
                try:
                    row = json.loads(request.read_bytes())
                    if not isinstance(row, dict) or not isinstance(row.get("request_id"), str):
                        raise ValueError("Missing queue request_id")
                    started.update({key: row[key] for key in ("request_id", "day", "requested_at")})
                    try:
                        previous = json.loads(status.read_bytes()) if status.is_file() else {}
                    except (ValueError, UnicodeError):
                        previous = {}
                    if (isinstance(previous, dict) and previous.get("request_id") == row["request_id"]
                            and previous.get("state") == "succeeded"):
                        return None
                    write_json(status, started | {"state": "running"})
                    outcome = sync_once(settings)
                    if audit["market_http_requests"]:
                        raise RuntimeError("Paper sync attempted network access")
                except Exception as exc:
                    outcome = {"state": "failed", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
                else:
                    outcome = outcome | {"state": "succeeded"}
            result = started | outcome | audit | {"finished_at": now()}
            # Record the generation we consumed, even if DailyAll queued another while we ran.
            write_json(status, result)
            return result
    except Busy:
        return None


def serve(settings):
    retry = RETRY_SECONDS
    while True:
        try:
            result = process_pending(settings)
        except (OSError, IntegrityError) as exc:
            result = {"state": "failed", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        if result:
            print(json.dumps(result, ensure_ascii=False), flush=True)
        if result and result["state"] == "failed":
            time.sleep(retry)
            retry = min(retry * 2, MAX_RETRY_SECONDS)
        else:
            retry = RETRY_SECONDS
            time.sleep(POLL_SECONDS)


def bootstrap_with_receipt(settings, args, parser, audit):
    from pydantic import ValidationError

    from backend.app.phase26_schemas import Phase26BootstrapDefaultRequest
    from backend.app.services import paper_portfolio_service as paper

    run_id = uuid4().hex
    started = datetime.now(timezone.utc)
    base = settings.shadow_dir.resolve(strict=True)
    directory = "paper/bootstrap_receipts"
    checked_path(base, directory, directory=True).mkdir(parents=True, exist_ok=True)
    relative = f"{directory}/{started:%Y%m%dT%H%M%S%fZ}-{run_id}.json"
    receipt = dict(run_id=run_id, started_at=started.isoformat(), finished_at=None, exit_code=None,
                   parameters={"capital": args.capital, "start_mode": args.start_mode},
                   bootstrap={"state": "running"}, sync={"state": "not_started"})

    def record():
        write_json(checked_path(base, relative), receipt | audit)

    record()
    stage = "bootstrap"
    try:
        options = {key: value for key, value in {"initial_cash_rmb": args.capital,
                                                "start_mode": args.start_mode}.items() if value is not None}
        try:
            request = Phase26BootstrapDefaultRequest(**options)
        except ValidationError as exc:
            parser.error(str(exc))
        receipt["effective_parameters"] = request.model_dump(mode="json")
        bootstrap = paper.bootstrap_default(settings, request)
        receipt["bootstrap"] = {"state": "succeeded", "result": bootstrap}
        stage = "sync"
        receipt[stage] = {"state": "running"}
        record()
        synced = paper.sync(settings, default_suite_only=True)
        if audit["market_http_requests"]:
            raise RuntimeError("Paper sync attempted network access")
    except BaseException as exc:
        receipt[stage] = {"state": "failed", "error": f"{type(exc).__name__}: {str(exc)[:300]}"}
        code = exc.code if isinstance(exc, SystemExit) else 130 if isinstance(exc, KeyboardInterrupt) else 1
        receipt.update(exit_code=code, finished_at=now())
        try:
            record()
        except (OSError, ValueError, RuntimeError) as receipt_error:
            exc.add_note(f"Could not finalize bootstrap receipt: {receipt_error}")
        raise
    receipt[stage] = {"state": "succeeded", "result": synced}
    receipt.update(exit_code=0, finished_at=now())
    record()
    return bootstrap | {"sync": synced}


def main():
    require_runtime_guard()
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--enqueue", metavar="DAY", help="Queue an offline sync and return immediately")
    mode.add_argument("--worker", action="store_true", help="Consume queued work independently of the daily worker")
    mode.add_argument("--bootstrap-default", action="store_true", help="Initialize and mark the default comparison suite")
    parser.add_argument("--capital", type=int, metavar="RMB", help="Initial cash per default portfolio")
    parser.add_argument("--start-mode", choices=("latest", "backfill"), help="Starting session for default portfolios")
    args = parser.parse_args()
    if (args.capital is not None or args.start_mode) and not args.bootstrap_default:
        parser.error("--capital and --start-mode require --bootstrap-default")
    settings = Settings.from_env()
    if args.worker:
        serve(settings)
        return
    if args.enqueue:
        result = enqueue(settings, args.enqueue)
    elif settings.api_read_only:
        result = {"status": "read_only", "market_http_requests": 0}
    else:
        with forbid_http() as audit:
            if args.bootstrap_default:
                result = bootstrap_with_receipt(settings, args, parser, audit)
            else:
                result = sync_once(settings)
            result.update(audit)
        if result["market_http_requests"]:
            raise RuntimeError("Paper sync attempted network access")
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
