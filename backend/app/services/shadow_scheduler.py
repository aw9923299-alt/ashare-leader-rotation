"""Run the cloud shadow update from a long-lived application process."""

import json
import os
import signal
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime, time, timedelta
from threading import Event

from core.integrity import require_runtime_guard
from research.pit import forward_session as fs

from ..config import ROOT, Settings
from ..schemas import Action, JobRequest
from . import ops_service

SLOTS = (time(19), time(20, 30), time(22))
POLL_SECONDS = 10
STATUS = "shadow_scheduler_status.json"
LOCK = "shadow_scheduler.lock"


def latest_slot(stamp):
    stamp = stamp.astimezone(fs.CN)
    # At most three days separate Monday morning from the prior Friday.
    for offset in range(4):
        day = stamp.date() - timedelta(days=offset)
        if day.weekday() < 5:
            for clock in reversed(SLOTS):
                slot = datetime.combine(day, clock, fs.CN)
                if slot <= stamp:
                    return slot
    raise RuntimeError("could not determine the latest shadow update slot")


def read_status(path):
    try:
        return fs.load(path)
    except FileNotFoundError:
        return {}


def emit(value):
    print(json.dumps(value, ensure_ascii=False), flush=True)


def run_module(module, args):
    try:
        result = subprocess.run([sys.executable, "-B", "-X", "utf8", "-m", module, *args],
                                cwd=ROOT, stdin=subprocess.DEVNULL, check=False)
    except OSError as exc:
        emit(dict(state="auxiliary_warning", module=module, error_type=type(exc).__name__))
    else:
        if result.returncode:
            emit(dict(state="auxiliary_warning", module=module, exit_code=result.returncode))


def run_daily(settings, day, *, notify_pending):
    from scripts.notify_shadow_event import CHANNELS

    request = JobRequest(action=Action.DAILY, day=day, allow_market_http=True)
    code = ops_service.execute(request, scheduled_catchup=True)
    day_text = day.isoformat()
    if any(os.environ.get(key) for keys in CHANNELS.values() for key in keys):
        args = ["--status-dir", str(settings.shadow_dir), "--exit-code", str(code),
                "--action", str(Action.DAILY), "--date", day_text]
        if notify_pending:
            args.append("--notify-on-pending")
        if os.environ.get("SHADOW_NOTIFY_DRY_RUN") == "1":
            args.append("--dry-run")
        run_module("scripts.notify_shadow_event", args)
    if code == 0:
        run_module("scripts.sync_phase19_hard_data", ["--date", day_text])
        run_module("scripts.sync_phase19_csi800_observer", ["--date", day_text])
        run_module("scripts.sync_paper_portfolios", ["--enqueue", day_text])
    return code


def poll(settings, stamp, *, run=run_daily):
    slot = latest_slot(stamp)
    slot_text, day = slot.isoformat(), slot.date().isoformat()
    directory = settings.ops_lock.parent
    target = directory / STATUS
    try:
        with ops_service.lock(directory / LOCK), ExitStack() as execution:
            prior = read_status(target)
            if prior and (prior["slot"] > slot_text or
                          (prior["slot"] == slot_text and prior["state"] != "running") or
                          (prior.get("day") == day and prior["state"] in ("succeeded", "already_current"))):
                return None

            started = dict(slot=slot_text, day=day, started_at=stamp.astimezone(fs.CN).isoformat())
            if not prior:
                published = read_status(settings.shadow_dir / "shadow_status.json").get("latest_session")
                if published and published >= day:
                    receipt = started | dict(state="already_current", latest_session=published)
                    fs.write(target, receipt)
                    return receipt

            with ops_service.lock(ops_service.queue_lock(settings)):
                if any(job.state in ("queued", "running") for job in ops_service.reconcile(settings)):
                    return None
                execution.enter_context(ops_service.lock(settings.ops_lock))

            fs.write(target, started | {"state": "running"})
            emit(started | {"state": "running"})
            try:
                code = run(settings, slot.date(), notify_pending=slot.time() == SLOTS[-1])
            except Exception as exc:
                code = 1
                started["error_type"] = type(exc).__name__
            state = {0: "succeeded", 10: "pending_upstream_publication"}.get(code, "failed")
            latest = read_status(settings.shadow_dir / "shadow_status.json").get("latest_session")
            receipt = started | dict(state=state, exit_code=code, latest_session=latest,
                                     finished_at=datetime.now(fs.CN).isoformat())
            fs.write(target, receipt)
            return receipt
    except ops_service.Busy:
        return None


def main():
    require_runtime_guard()
    settings = Settings.from_env()
    stop = Event()

    def shutdown(*_):
        stop.set()

    signal.signal(signal.SIGINT, shutdown)
    signal.signal(signal.SIGTERM, shutdown)
    emit(dict(state="scheduler_ready", timezone=str(fs.CN), slots=[slot.isoformat() for slot in SLOTS]))
    while not stop.is_set():
        receipt = poll(settings, datetime.now(fs.CN))
        if receipt:
            emit(receipt)
        stop.wait(POLL_SECONDS)


if __name__ == "__main__":
    main()
