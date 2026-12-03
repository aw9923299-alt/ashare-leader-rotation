"""Catch up completed trading days from an isolated workbench runtime."""

from bisect import bisect_right
from contextlib import ExitStack, closing
import csv
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import monotonic

from backend.app.config import ROOT, Settings
from backend.app.services import ops_service
from backend.app.services.auto_refresh import INTERVAL_SECONDS
from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from deploy.local_docker import SIGNED_LEDGER, local_runtime_path, no_link, runtime_path
from research.pit import forward_session as fs
from scripts.run_phase7a_shadow import DB_NAME, ingest, open_readonly
from tushare_client import TushareClient

VOLUME = Path("/data/shadow")
ANALYSIS = "docker_refresh_analysis.json"
EXPORTS = ("bridge_acceptance.json", "corporate_actions.csv", "daily_comparison.csv", "fills.csv",
           "holdings_latest.csv", "next_open_order_ticket.csv", "next_open_order_ticket.md", "shadow_status.json")
COLLECTOR = """
from functools import partial
from scripts import collect_forward_session as mod
mod.Collector = partial(mod.Collector, interval=1.15)
raise SystemExit(mod.main())
"""


def latest(db_path, *, recover=False):
    no_link(db_path)
    connection = (sqlite3.connect(db_path.as_uri() + "?mode=rw", uri=True, timeout=5)
                  if recover else open_readonly(db_path))
    with closing(connection) as db:
        row = db.execute("SELECT day,parts FROM sessions ORDER BY day DESC LIMIT 1").fetchone()
        fs.require(row is not None, "运行账本缺少已核验的起始交易日")
        return row[0], json.loads(row[1])["calendar"]["sessions"]


def next_session(sessions, previous, stamp):
    index = bisect_right(sessions, previous)
    today = stamp.date()
    cutoff = today if stamp.hour >= 15 else today - timedelta(days=1)
    if index == len(sessions):
        if cutoff.isoformat() > previous:
            raise RuntimeError("已入账日包的交易日历需要补充")
        return None
    day = sessions[index]
    return day if day <= cutoff.isoformat() else None


def backup(source, destination, *, existing=False):
    no_link(source)
    no_link(destination)
    deadline = monotonic() + 30

    def progress(status, remaining, total):
        if status != sqlite3.SQLITE_DONE and monotonic() >= deadline:
            raise TimeoutError("SQLite 提交等待超时")

    mode = "rw" if existing else "rwc"
    with closing(open_readonly(source)) as src, closing(sqlite3.connect(
            f"{destination.as_uri()}?mode={mode}", uri=True, timeout=5)) as dst:
        fs.require(dst.execute("PRAGMA journal_mode").fetchone() == ("delete",),
                   "自动入账需要已完成检查点的独立运行库")
        # SQLite writes the running copy as one transaction while API readers stay in mode=ro.
        src.backup(dst, pages=256, progress=progress, sleep=.1)
        if not existing:
            fs.require(dst.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                       "临时副本无法切换到回滚日志模式")


def immutable_copy(source, target):
    no_link(source)
    no_link(target)
    data = source.read_bytes()
    if target.exists():
        fs.require(target.read_bytes() == data, f"日包证据与待写文件不一致 {target.name}")
    else:
        fs.atomic(target, data)


def collect(out, previous, day, work):
    for date in (previous, day):
        relative = Path("factor_staging") / f"{date}.json"
        evidence = out / relative
        if evidence.is_file():
            for receipt in fs.load(evidence)["receipts"]:
                fs.proof(out, receipt)
                name = Path(receipt["file"])
                raw = name.with_name(name.name.removesuffix(".receipt.json") + ".json.gz")
                for path in (name, raw):
                    immutable_copy(out / path, work / path)
            immutable_copy(evidence, work / relative)
    run = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", COLLECTOR, "--profile", "v7a", "--date", day],
                         cwd=ROOT, env=os.environ | {"PHASE7A_DIR": str(work)}, capture_output=True, timeout=360)
    status_file = Path("collection_status") / f"{day}.json"
    status = fs.load(work / status_file)
    complete = run.returncode == 0 and status["state"] == "collected"
    parts = Path("daypacks") / day
    if complete:
        fs.read_packet(work / parts / "session.json", work)
    for name in ("raw", "factor_staging"):
        for path in sorted((work / name).rglob("*")):
            if path.is_file():
                immutable_copy(path, out / path.relative_to(work))
    if complete:
        for path in sorted((work / parts).glob("*.json"), key=lambda p: p.name == "session.json"):
            immutable_copy(path, out / parts / path.name)
        status["packet"] = str(out / parts / "session.json")
    for path in (out / status_file, out / "last_collection_status.json"):
        no_link(path)
        fs.write(path, status)
    if not complete and status["state"] != "pending_upstream_publication":
        raise RuntimeError(status.get("reason") or f"采集退出码 {run.returncode}")
    return status


def analysis(out, previous, day):
    with (out / "daily_comparison.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = {(r["day"], r["account"]): r for r in csv.DictReader(stream) if r["capital"] == "450000"}
    observations = []
    for key in ("E4M", "DEF50", "V5", "C3", "CSI300_Index", "PIT300_ex688_EW_PROP"):
        new, old = rows[day, key], rows[previous, key]
        observations.append(dict(account=key, equity_rmb=int(new["nav_cents"]) / 100,
                                 daily_return_pct=100 * (int(new["nav_cents"]) / int(old["nav_cents"]) - 1),
                                 drawdown_pct=float(new["drawdown_pct"]), cash_pct=float(new["cash_pct"])))
    for row in observations:
        row["excess_vs_csi300_pp"] = row["daily_return_pct"] - observations[-2]["daily_return_pct"]
        row["excess_vs_equal_weight_pp"] = row["daily_return_pct"] - observations[-1]["daily_return_pct"]
    state = fs.load(out / "shadow_status.json")
    return dict(provenance=state["latest_provenance_mode"], m200=state["m200"],
                next_signals=state["next_signals"], capital_rmb=450000, accounts=observations)


def stage(work, pending, previous, day):
    result = ingest(work)
    fs.require(result["latest_session"] == day and len(result["accounts"]) == 12, "离线入账账号或日期不符")
    bridge = fs.load(work / "bridge_acceptance.json")
    fs.require(bridge["market_http_requests"] == 0, "离线入账出现行情请求")
    with closing(sqlite3.connect(work / DB_NAME)) as db:
        fs.require(db.execute("PRAGMA journal_mode").fetchone() == ("delete",)
                   and db.execute("PRAGMA integrity_check").fetchone() == ("ok",), "临时 SQLite 完整性校验失败")
        packet_hash = db.execute("SELECT packet_sha256 FROM sessions WHERE day=?", (day,)).fetchone()[0]
    result = dict(state="updated", latest_session=day, ingest_market_http_requests=0,
                  analysis=analysis(work, previous, day))
    fs.write(work / ANALYSIS, result)
    with TemporaryDirectory(dir=pending.parent) as temp:
        candidate = Path(temp) / "publication"
        candidate.mkdir()
        hashes = {}
        for name in (*EXPORTS, DB_NAME, ANALYSIS):
            data = (work / name).read_bytes()
            fs.atomic(candidate / name, data)
            hashes[name] = fs.digest(data)
        fs.write(candidate / "publication.json", dict(previous=previous, day=day, packet_hash=packet_hash, hashes=hashes))
        candidate.rename(pending)


def publish(out, pending):
    no_link(pending)
    spec = fs.load(pending / "publication.json")
    for name in (*EXPORTS, DB_NAME, ANALYSIS):
        no_link(pending / name)
        fs.require(fs.digest((pending / name).read_bytes()) == spec["hashes"][name], f"待发布文件哈希不符 {name}")
    live = out / DB_NAME
    # A writable scheduler connection lets SQLite roll back a hot journal after a restart.
    current, _ = latest(live, recover=True)
    fs.require(current in (spec["previous"], spec["day"]), "待发布批次与运行账本日期不符")
    if current == spec["previous"]:
        backup(pending / DB_NAME, live, existing=True)
    with closing(open_readonly(live)) as db:
        entry = db.execute("SELECT day,packet_sha256 FROM sessions ORDER BY day DESC LIMIT 1").fetchone()
        fs.require(entry == (spec["day"], spec["packet_hash"]), "运行账本日包身份未确认")
    for name in EXPORTS:
        no_link(out / name)
        fs.atomic(out / name, (pending / name).read_bytes())
    result = fs.load(pending / ANALYSIS)
    no_link(pending.parent / ANALYSIS)
    fs.write(pending.parent / ANALYSIS, result)
    with TemporaryDirectory(dir=pending.parent) as trash:
        pending.rename(Path(trash) / "published")
    return result


def refresh(out, stamp):
    pending = out / "ops" / "docker_refresh_pending"
    no_link(pending)
    if pending.exists():
        return publish(out, pending)

    previous, sessions = latest(out / DB_NAME)
    day = next_session(sessions, previous, stamp)
    if day is None:
        return dict(state="up_to_date", latest_session=previous)

    packet = out / "daypacks" / day / "session.json"
    try:
        with TemporaryDirectory(prefix="shadow-refresh-") as temp:
            work = Path(temp)
            backup(out / DB_NAME, work / DB_NAME)
            collected = None
            if not packet.is_file():
                collected = collect(out, previous, day, work)
                if collected["state"] != "collected":
                    return dict(state=collected["state"], latest_session=previous, candidate_session=day,
                                reason=collected.get("reason"), http_requests=collected["http_requests"])
            fs.read_packet(packet, out)
            shutil.copytree(out / "raw", work / "raw", dirs_exist_ok=True)
            for path in (out / "daypacks").iterdir():
                if path.is_dir() and path.name <= day:
                    no_link(path)
                    shutil.copytree(path, work / "daypacks" / path.name, dirs_exist_ok=True)
            stage(work, pending, previous, day)
        result = publish(out, pending)
        if collected is not None:
            result["http_requests"] = collected["http_requests"]
        return result
    except (OSError, sqlite3.Error, ValueError, RuntimeError, KeyError, AssertionError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"{day} 更新失败，{str(exc) or type(exc).__name__}") from exc


def catchup(out, stamp, *, max_sessions=15, on_progress=None):
    """Keep the same close cutoff for the entire run and commit one session at a time."""
    if type(max_sessions) is not int or max_sessions < 1:
        raise ValueError("max_sessions 必须为正整数")
    stage = "追平 A 股主账本"
    total = max_sessions
    if on_progress:
        try:
            previous, sessions = latest(out / DB_NAME)
            cutoff = stamp.date() - timedelta(days=stamp.hour < 15)
            total = min(max_sessions, max(0, bisect_right(sessions, cutoff.isoformat())
                                           - bisect_right(sessions, previous)))
        except (OSError, sqlite3.Error, ValueError, RuntimeError, KeyError):
            pass
        on_progress(stage, 0, total, f"待追 {total} 日")
    updated = []
    requests = 0
    result = {}
    for _ in range(max_sessions):
        try:
            step = refresh(out, stamp)
        except (OSError, sqlite3.Error, ValueError, RuntimeError, KeyError, AssertionError) as exc:
            result = {**result, "state": "failed", "error_type": type(exc).__name__}
            break
        result = result | step
        requests += step.get("http_requests", 0)
        if step["state"] != "updated":
            if step["state"] == "up_to_date" and updated:
                result.update(state="updated", stop_reason="up_to_date")
            break
        updated.append(step["latest_session"])
        if on_progress:
            total = max(total, len(updated))
            on_progress(stage, len(updated), total, f"已完成 {len(updated)} / 待追 {total} 日",
                        {"current_item": updated[-1]})
    else:
        result.update(state="limit_reached", stop_reason="max_sessions")
    return result | {"updated_sessions": updated, "http_requests": requests}


def refresh_observer(out, *, allow_market_http):
    try:
        from research.v2.phase12_observer import refresh as refresh_sidecar
        refresh_sidecar(out, allow_market_http=allow_market_http)
    except Exception as exc:
        # A missing or invalid observation input must never delay or change the six live lines.
        try:
            folder = out / "observer_v12"
            no_link(folder)
            folder.mkdir(exist_ok=True)
            status = folder / "status.json"
            no_link(status)
            fs.write(status, dict(state="failed", error_type=type(exc).__name__))
        except Exception:
            pass


def refresh_accuracy(settings):
    try:
        from research.v2.phase12_accuracy import live_refresh
        result = live_refresh(settings)
    except Exception as exc:
        result = dict(state="failed", error_type=type(exc).__name__, market_http_requests=0)
    try:
        folder = settings.shadow_dir / "audit"
        no_link(folder)
        folder.mkdir(exist_ok=True)
        status = folder / "status.json"
        no_link(status)
        fs.write(status, result)
    except Exception:
        pass


def refresh_phase15(settings, *, allow_market_http):
    if allow_market_http:
        try:
            from scripts.collect_xasset_sidecar import sync_admitted
            return sync_admitted(settings)
        except Exception as exc:
            return dict(state="failed", error_type=type(exc).__name__)
    try:
        from research.v2.phase15_three_pillar_observer import refresh as write_observer
        write_observer(settings, allow_market_http=allow_market_http)
    except Exception as exc:
        print(json.dumps(dict(sidecar="observer_v15", state="failed", error_type=type(exc).__name__)), flush=True)
    try:
        from research.v2.phase15_forecast import refresh as write_forecast
        write_forecast(settings)
    except Exception as exc:
        print(json.dumps(dict(sidecar="macro_forecast", state="failed", error_type=type(exc).__name__)), flush=True)


def write_ops_status(settings, name, result):
    folder = settings.ops_lock.parent
    no_link(folder)
    status = folder / name
    no_link(status)
    fs.write(status, result)


def refresh_phase19(settings, latest_day, *, allow_market_http, on_progress=None):
    """Materialize the two independent Phase 19 stores through an admitted session."""
    from backend.app.services import csi800_observer_service as observer
    from scripts import sync_phase19_csi800_observer as csi800, sync_phase19_hard_data as hard_data
    from scripts.phase19_market import MarketDispatch

    stop = date.fromisoformat(str(latest_day))
    summary = dict(latest_session=stop.isoformat(), market_http_requests=0)
    previous = settings.ops_lock.parent / "phase19_refresh_status.json"
    for name in ("hard_data", "csi800"):
        summary[name] = dict(status="skipped", reason="market_http_disabled", market_http_requests=0)
    stages = {"hard_data": "同步 Phase 19 硬数据（仓单/汇率/黄金）",
              "csi800": "同步中证 800 零资金观察器"}
    if allow_market_http:
        prior = {}
        try:
            no_link(previous)
            prior = fs.load(previous)
            if not isinstance(prior, dict) or prior.get("latest_session") != stop.isoformat():
                prior = {}
        except (OSError, ValueError):
            pass
        for name, stage in stages.items():
            extra = {"current_item": stop.isoformat()}
            if on_progress:
                on_progress(stage, 0, 1, "开始同步", extra)
            saved = prior.get(name)
            saved = saved if isinstance(saved, dict) else {}
            market = None
            try:
                if name == "hard_data":
                    _, calendar = latest(settings.database)
                    day = stop.isoformat()
                    fs.require(day in calendar, "硬数据目标日缺少签发交易日历")
                    begin = (stop - timedelta(days=59)).isoformat()
                    recent_begin = (stop - timedelta(days=4)).isoformat()
                    sessions = [session for session in calendar if begin <= session <= day]
                    recent = {session for session in sessions if session >= recent_begin}
                    missing = hard_data.missing_observations(settings, sessions)
                    if saved.get("status") == "ok" and not missing:
                        summary[name] = dict(saved, reused=True, market_http_requests=0)
                        if on_progress:
                            on_progress(stage, 1, 1, "已复用核验后的同日记录", extra)
                        continue
                    # Repair older gaps before shrinking to the normal correction window.
                    days = 60 if missing and (saved.get("lookback_days") == 60 or
                                               any(session not in recent for _, session in missing)) else 5
                    market = MarketDispatch(ROOT)
                    refresh_sessions = recent if not saved or not missing else ()
                    summary[name] = dict(hard_data.synchronize(settings, stop, days, market, missing=missing,
                                                              refresh_sessions=refresh_sessions), lookback_days=days)
                else:
                    if saved.get("status") == "ok":
                        materialized = observer.snapshot(settings)
                        if materialized.status == "ok" and materialized.as_of == stop:
                            summary[name] = dict(saved, reused=True, market_http_requests=0)
                            if on_progress:
                                on_progress(stage, 1, 1, "已复用核验后的同日记录", extra)
                            continue
                    market = MarketDispatch(ROOT)
                    _, _, first = observer.cache_keys(settings)
                    seed_dir = ROOT / "data/pit_phase18b/compiled"
                    seeded = False
                    if first is None and seed_dir.is_dir():
                        with forbid_http():
                            csi800.seed(settings, seed_dir)
                        seeded = True
                    snapshot = csi800.synchronize(settings, stop.isoformat(), market)
                    if isinstance(snapshot.get("as_of"), date):
                        snapshot["as_of"] = snapshot["as_of"].isoformat()
                    summary[name] = dict(snapshot, seeded=seeded)
            except Exception as exc:
                summary[name] = dict(status="failed", error_type=type(exc).__name__,
                                     market_http_requests=market.requests if market else 0)
            summary["market_http_requests"] += summary[name].get("market_http_requests", 0)
            if on_progress:
                message = "同步完成" if summary[name].get("status") == "ok" else "请查看单项同步状态"
                on_progress(stage, 1, 1, message, extra)
    elif on_progress:
        for stage in stages.values():
            on_progress(stage, 1, 1, "行情访问未启用，已跳过")
    try:
        write_ops_status(settings, "phase19_refresh_status.json", summary)
    except (OSError, ValueError, RuntimeError) as exc:
        summary["status_write_error"] = type(exc).__name__
    return summary


def refresh_destination(settings):
    out = settings.shadow_dir
    if out != VOLUME:
        declared = os.environ.get("PHASE11_LOCAL_RUNTIME")
        expected = local_runtime_path(ROOT, declared) if declared else runtime_path(ROOT)
        fs.require(out == expected, "自动更新需要当前工作树的独立运行目录")
    fs.require(settings.database == out / DB_NAME, "自动更新需要独立运行库")
    fs.require(settings.ops_lock.parent == out / "ops", "自动更新锁必须位于独立运行目录")
    no_link(out)
    for suffix in ("", "-wal", "-shm", "-journal"):
        no_link(settings.database.with_name(DB_NAME + suffix))
    original = ROOT / SIGNED_LEDGER
    if original.is_file() and settings.database.is_file():
        fs.require(not original.samefile(settings.database), "运行库与签发库身份必须独立")
    return out


def refresh_cycle(settings, stamp, *, max_sessions=15, skip_phase19=False, on_progress=None):
    out = refresh_destination(settings)
    ops = settings.ops_lock.parent
    no_link(ops)
    queue = ops_service.queue_lock(settings)
    for path in (queue, settings.ops_lock):
        no_link(path)
    try:
        with ExitStack() as execution:
            with ops_service.lock(queue):
                if any(job.state in ("queued", "running") for job in ops_service.reconcile(settings)):
                    raise ops_service.Busy("manual job is queued or running")
                execution.enter_context(ops_service.lock(settings.ops_lock))
            progress = {"on_progress": on_progress} if on_progress else {}
            result = catchup(out, stamp, max_sessions=max_sessions, **progress)
            if result["state"] == "failed":
                # A later collection or export failure can follow an already committed session.
                try:
                    result["latest_session"], _ = latest(settings.database)
                except (OSError, sqlite3.Error, ValueError, RuntimeError, KeyError, AssertionError):
                    pass
            checked = dict(result, checked_at=stamp.isoformat(timespec="seconds"), interval_seconds=INTERVAL_SECONDS)
            write_ops_status(settings, "docker_refresh_status.json", checked)
            if result.get("latest_session"):
                try:
                    configured = TushareClient(ROOT).configured
                except (OSError, ValueError, ConnectionError):
                    configured = False
                stage = "同步三柱 60/40 跨资产侧车"
                if on_progress:
                    on_progress(stage, 0, 1, "开始更新侧车")
                sidecar = refresh_phase15(settings, allow_market_http=configured)
                if on_progress:
                    message = "侧车更新失败" if (sidecar or {}).get("state") == "failed" else "侧车步骤完成"
                    on_progress(stage, 1, 1, message)
                refresh_observer(out, allow_market_http=False)
                refresh_accuracy(settings)
                if not skip_phase19:
                    try:
                        checked["phase19"] = refresh_phase19(settings, result["latest_session"],
                                                             allow_market_http=configured, **progress)
                    except Exception as exc:
                        checked["phase19"] = dict(status="failed", error_type=type(exc).__name__)
            return checked
    except ops_service.Busy:
        return dict(state="already_running", updated_sessions=[])
    except (OSError, sqlite3.Error, ValueError, RuntimeError, KeyError, AssertionError) as exc:
        return dict(state="failed", error_type=type(exc).__name__, updated_sessions=[])


def main():
    require_runtime_guard()
    settings = Settings.from_env()
    if settings.api_read_only or os.environ.get("PHASE11_AUTO_REFRESH") != "1":
        return 0
    result = refresh_cycle(settings, datetime.now(fs.CN))
    print(json.dumps({k: v for k, v in result.items() if k != "analysis"}, ensure_ascii=False, default=str), flush=True)
    return int(result["state"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
