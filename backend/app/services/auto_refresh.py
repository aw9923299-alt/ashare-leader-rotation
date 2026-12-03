"""Schedule one isolated refresh subprocess at a time for the local workbench."""

import asyncio
from contextlib import asynccontextmanager, suppress
import logging
import os
import sys
from threading import Thread

from ..config import ROOT

INTERVAL_SECONDS = 600
WARMUP_TIMEOUT_SECONDS = 20
log = logging.getLogger(__name__)


async def run_refresh_loop():
    loop = asyncio.get_running_loop()
    while True:
        next_check = loop.time() + INTERVAL_SECONDS
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-B", "-X", "utf8", "-m", "scripts.poll_local_shadow", cwd=ROOT,
                stdin=asyncio.subprocess.DEVNULL,
            )
        except OSError as exc:
            log.warning("Failed to start local market refresh (%s)", type(exc).__name__)
        else:
            try:
                code = await process.wait()
            except asyncio.CancelledError:
                with suppress(ProcessLookupError):
                    process.terminate()
                await process.wait()
                raise
            if code:
                log.warning("Local market refresh exited with code %s", code)
        await asyncio.sleep(max(0, next_check - loop.time()))


def warm_market(settings):
    from .market_service import market_view
    from .phase22_extremes_service import pool_extremes_scan

    view = market_view(settings)
    view.ranks(len(view.dates) - 1)
    pool_extremes_scan(view, (), ())


def start_warmup(settings):
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()

    def warm():
        try:
            warm_market(settings)
        except Exception as exc:
            log.warning("Market warmup failed (%s)", type(exc).__name__)
        finally:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(ready.set)

    Thread(target=warm, name="market-warmup", daemon=True).start()
    return ready


async def refresh_after_warmup(ready):
    if ready is not None:
        with suppress(TimeoutError):
            await asyncio.wait_for(ready.wait(), timeout=WARMUP_TIMEOUT_SECONDS)
    await run_refresh_loop()


@asynccontextmanager
async def lifespan(app):
    settings = app.state.settings
    task = None
    if not settings.api_read_only:
        enabled = os.environ.get("PHASE11_AUTO_REFRESH") == "1"
        database = getattr(settings, "database", None)
        local = os.environ.get("PHASE11_LOCAL_RUNTIME") or getattr(settings, "shadow_dir", None) == ROOT / ".docker_runtime/shadow"
        ready = start_warmup(settings) if (enabled or local) and database and database.is_file() else None
        if enabled:
            task = asyncio.create_task(refresh_after_warmup(ready))
    try:
        yield
    finally:
        if task:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task
