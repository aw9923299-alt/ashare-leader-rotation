"""Read dashboard summaries from local signed views and research artifacts."""
import csv
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
import errno
from importlib import import_module
from math import isfinite
import json
import os
import re
import sqlite3
import stat
from threading import Lock

from starlette.exceptions import HTTPException

from core.integrity import IntegrityError
from research.cn_futures.products import ALL_PRODUCTS
from research.lake.credentials import local_credentials
from tushare_client import TushareClient

from ..config import ROOT
from ..phase23_schemas import DataCenterOverview
from . import data_center_service as runner, hard_data_service, ops_service

MODELS = ("binance_dual_momentum", "zero_cost_dual_momentum", "spy_buy_hold", "eight_etf_equal_weight")
VERDICTS = ("OOS_OUTPERFORMED_SPY", "OOS_BELOW_SPY", "OOS_INCONCLUSIVE")
WATERMARK = re.compile(r"(?:cn_futures/(?:contracts|daily_bars|dominant_map|warehouse_receipts)|"
                       r"cn_equity/(?:stk_holdertrade|report_rc)|"
                       r"us_equity/(?:alpaca|massive)/(?:raw_bars_1[dm]|splits|dividends|daily_pit_factors))")
UNITS = re.compile(r"[A-Za-z0-9. /吨手克千公斤人民币美元盎司张元币-]{1,18}")
REFRESH_STATES = ("updated", "up_to_date", "limit_reached", "pending_upstream_publication", "failed",
                  "already_running", "calendar_exhausted")
SUMMARY_KEYS = ("b4_double_click_count", "b2_b3_resonance_count", "high_risk_knife_count",
                "t1_t2_trim_count", "t3_trend_lock_count")
LOCAL_ERRORS = (OSError, ValueError, KeyError, sqlite3.Error, IntegrityError, RuntimeError, HTTPException, StopIteration, MemoryError)


def credentials():
    try:
        tushare = TushareClient(runner.credential_root()).configured
    except (OSError, ValueError, ConnectionError):
        tushare = False
    groups = {"alpaca_ready": ("ALPACA_API_KEY", "ALPACA_API_SECRET"),
              "massive_rest_ready": ("MASSIVE_API_KEY",),
              "massive_s3_ready": ("MASSIVE_S3_KEY", "MASSIVE_S3_SECRET")}
    try:
        keys = tuple(key for group in groups.values() for key in group)
        values = local_credentials(ROOT, keys)
    except (OSError, ValueError):
        values = {}
    return {"tushare_ready": tushare, **{name: all(values.get(k, "").strip() for k in group)
                                        for name, group in groups.items()}}


def json_file(path):
    try:
        runner.checked_path(path)
        if path.stat().st_size <= 1_000_000:
            value = json.loads(path.read_bytes())
            if isinstance(value, dict):
                return value
    except (OSError, ValueError, RuntimeError):
        pass
    return {}


def date_value(value):
    try:
        return date.fromisoformat(value).isoformat() if isinstance(value, str) else value if type(value) is date else None
    except ValueError:
        return None


def timestamp(value):
    try:
        return datetime.fromisoformat(value).isoformat() if isinstance(value, str) else None
    except ValueError:
        return None


def one_of(value, options):
    return value if value in options else None


def number(value):
    if type(value) is Decimal:
        value = float(value)
    return value if type(value) in (float, int) and isfinite(value) else None


def phase19_status(path):
    status = json_file(path)
    if not status:
        return None
    result = {"latest_session": date_value(status.get("latest_session"))}
    for key in ("hard_data", "csi800"):
        item = status.get(key, {})
        if isinstance(item, dict):
            result[key] = {k: v for k, v in {
                "status": one_of(item.get("status"), ("ok", "pending", "unconfigured", "not_seeded", "stale",
                                                       "skipped", "failed", "incomplete")),
                "as_of": date_value(item.get("as_of")), "lookback_days": number(item.get("lookback_days")),
                "seeded": item.get("seeded") if type(item.get("seeded")) is bool else None,
                "reused": item.get("reused") if type(item.get("reused")) is bool else None,
            }.items() if v is not None}
    return result


def ashare_status(settings):
    from scripts.poll_local_shadow import latest
    from .observer_service import three_pillar
    from .shadow_service import ticket_rows
    from .workbench_service import extremes_scan

    brief = {}
    latest_day = None
    try:
        latest_day, _ = latest(settings.database)
    except LOCAL_ERRORS:
        pass
    if latest_day:
        try:
            orders = [row for row in ticket_rows(settings) if row["account"] == "E4M"]
            brief.update(e4m_ticket_count=sum(bool(r.get("code")) for r in orders), e4m_orders_preview=orders[:12])
        except LOCAL_ERRORS:
            pass
        try:
            brief["macro_allocations"] = three_pillar(settings, 450000, latest_day)["macro_allocations"]
        except LOCAL_ERRORS:
            pass
        try:
            summary = extremes_scan(settings)["summary"]
            brief["extremes_summary"] = {key: summary[key] for key in SUMMARY_KEYS}
        except LOCAL_ERRORS:
            pass
    try:
        items = hard_data_service.snapshot(settings).items
        cards = []
        for item in items:
            row = item.model_dump(exclude={"sparkline", "linked_holdings_hint"})
            if not UNITS.fullmatch(row.get("unit") or ""):
                row["unit"] = None
            for key in ("latest_value", "chg_1d_pct", "chg_5d_pct", "chg_20d_pct"):
                row[key] = number(row.get(key))
            cards.append(row)
        brief["hard_data_items"] = cards
    except LOCAL_ERRORS:
        pass
    sidecar = ops_service.sidecar_status(settings)
    refresh = json_file(settings.ops_lock.parent / "docker_refresh_status.json")
    return dict(latest_session=latest_day, sidecar_state=sidecar.state,
                sidecar_as_of=date_value(sidecar.last_verified_day),
                auto_refresh_last_checked=timestamp(refresh.get("checked_at")),
                auto_refresh_state=one_of(refresh.get("state"), REFRESH_STATES),
                phase19_last_status=phase19_status(settings.ops_lock.parent / "phase19_refresh_status.json"),
                brief_summary=brief)


@dataclass
class LakeSnapshot:
    status: str = "ready"
    watermarks: list = field(default_factory=list)
    futures: list = field(default_factory=list)
    coverage: dict = field(default_factory=lambda: dict.fromkeys(
        ("catalog", "sync_watermarks", "v_cn_futures_inventory_signals"), "not_read"))
    last_success_at: datetime | None = None
    diagnostic: str | None = None

    def __iter__(self):
        # Other offline study callers unpack the original three values.
        return iter((self.status, self.watermarks, self.futures))


_last_success_by_catalog = {}
_last_success_lock = Lock()


def read_watermarks(conn):
    rows = conn.execute("SELECT dataset,last_date,updated_at::VARCHAR,details_json FROM sync_watermarks "
                        "ORDER BY dataset").fetchall()
    watermarks = []
    for dataset, day, updated, encoded in rows:
        if not dataset or not WATERMARK.fullmatch(dataset) or not timestamp(updated):
            continue
        try:
            detail = json.loads(encoded)
        except (ValueError, TypeError):
            detail = {}
        if not isinstance(detail, dict):
            detail = {}
        watermarks.append(dict(dataset=dataset, last_date=day, updated_at=timestamp(updated),
                               status=one_of(detail.get("status"), ("ok", "empty", "failed", "audit_findings")),
                               rows=detail.get("rows") if type(detail.get("rows")) is int else None,
                               requested_through=date_value(detail.get("requested_through"))))
    return watermarks


def read_futures(conn):
    rows = conn.execute("""
        SELECT underlying,trade_date,dominant_contract,cont_close,
               100*momentum_20d AS momentum_20d_pct,100*momentum_60d AS momentum_60d_pct,
               total_vol,unit,100*destock_5d AS destock_5d_pct,100*destock_20d AS destock_20d_pct
        FROM v_cn_futures_inventory_signals
        WHERE underlying IN (SELECT unnest(?)) AND dominant_contract IS NOT NULL
        QUALIFY row_number() OVER (PARTITION BY underlying ORDER BY trade_date DESC)=1
        ORDER BY underlying
    """, [list(ALL_PRODUCTS)]).fetchall()
    futures = []
    for product, day, contract, close, mom20, mom60, total, unit, d5, d20 in rows:
        if re.fullmatch(r"[A-Z]{1,3}[0-9]{3,4}\.[A-Z]{2,5}", contract):
            futures.append(dict(underlying=product, trade_date=day, dominant_contract=contract,
                                cont_close=number(close), momentum_20d_pct=number(mom20),
                                momentum_60d_pct=number(mom60), total_vol=number(total),
                                unit=unit if UNITS.fullmatch(unit or "") else None,
                                destock_5d_pct=number(d5), destock_20d_pct=number(d20)))
    return futures


def catalog_busy(exc):
    if isinstance(exc, OSError) and (exc.errno in (errno.EBUSY, errno.EAGAIN)
                                      or getattr(exc, "winerror", None) in (32, 33)):
        return True
    message = str(exc).casefold()
    return any(marker in message for marker in (
        "could not set lock on file", "conflicting lock is held", "database is locked",
        "same database file with a different configuration than existing connections",
        "the process cannot access the file because it is being used by another process",
    ))


def read_catalog(root, path, snapshot):
    try:
        import duckdb
        import_module("pyarrow")
    except (ImportError, OSError):
        return "deps_missing", "缺少可用的数据湖依赖。"
    errors = (duckdb.Error, OSError, RuntimeError, ValueError, TypeError)
    try:
        runner.checked_path(path)
        try:
            mode = path.stat().st_mode
        except FileNotFoundError:
            return "uninitialized", "尚未建立数据湖目录文件。"
        if not stat.S_ISREG(mode):
            raise ValueError("Invalid catalog file")
        with runner.local_catalog(root) as conn:
            snapshot.coverage["catalog"] = "ok"
            busy = False
            for name, output, read in (("sync_watermarks", "watermarks", read_watermarks),
                                       ("v_cn_futures_inventory_signals", "futures", read_futures)):
                try:
                    setattr(snapshot, output, read(conn))
                    snapshot.coverage[name] = "ok"
                except errors as exc:
                    snapshot.coverage[name] = "failed"
                    busy |= catalog_busy(exc)
    except errors as exc:
        snapshot.coverage["catalog"] = "failed"
        if catalog_busy(exc):
            return "busy", "目录文件正被占用，请稍后重试。"
        return "degraded", "无法读取本地数据湖目录文件。"
    if busy:
        return "busy", "读取必需数据时遇到锁竞争，请稍后重试。"
    if "failed" in snapshot.coverage.values():
        return "degraded", "未能读取全部必需表或视图。"
    return "ready", None


def lake_snapshot(root):
    path = root / "meta/catalog.duckdb"
    snapshot = LakeSnapshot()
    snapshot.status, snapshot.diagnostic = read_catalog(root, path, snapshot)
    with _last_success_lock:
        if snapshot.status == "ready":
            _last_success_by_catalog[path.absolute()] = datetime.now(timezone.utc)
        snapshot.last_success_at = _last_success_by_catalog.get(path.absolute())
    return snapshot


def read_equity(path):
    try:
        runner.checked_path(path)
        if path.stat().st_size > 5_000_000:
            return []
        with path.open(encoding="utf-8", newline="") as stream:
            rows = []
            for row in csv.DictReader(stream):
                day = date_value(row["date"])
                values = {key: number(float(row[key])) for key in MODELS}
                if day and all(v is not None for v in values.values()):
                    rows.append(dict(date=day, **values))
        if len(rows) <= 241:
            return rows
        return [rows[i * (len(rows) - 1) // 240] for i in range(241)]
    except (OSError, RuntimeError, KeyError, ValueError, TypeError):
        return []


def study_snapshot(root, reports_dir, runs):
    for run in runs:
        if run.state == "succeeded" and (run.result_summary or {}).get("verdict") in VERDICTS:
            data = read_study(root / "studies" / str(run.id))
            if data:
                return data
    return read_study(reports_dir / "phase21_multimarket_lake")


def read_study(folder):
    value = json_file(folder / "phase21_verdict.json")
    verdict = one_of(value.get("status"), VERDICTS)
    execution = one_of(value.get("execution_granularity"), ("minute", "daily_proxy"))
    if not verdict or not execution:
        return {}
    rows = []
    results = value.get("results")
    for row in results if isinstance(results, list) else []:
        if (isinstance(row, dict) and row.get("model") in MODELS and row.get("window") in ("IS", "OOS")
                and date_value(row.get("first")) and date_value(row.get("last")) and type(row.get("sessions")) is int):
            rows.append({k: row[k] for k in ("model", "window", "first", "last", "sessions")} |
                        {k: number(row.get(k)) for k in ("cagr", "max_drawdown", "sharpe", "calmar")})
    comparisons = []
    source = value.get("oos_comparisons")
    if isinstance(source, dict):
        for key in MODELS[1:]:
            row = source.get(key)
            if isinstance(row, dict):
                comparisons.append(dict(baseline=key, observed_calmar_lift=number(row.get("observed_calmar_lift")),
                                        p_upper=number(row.get("p_upper"))))
    summary = None
    try:
        report = runner.checked_path(folder / "phase21_report.md")
        with report.open(encoding="utf-8") as stream:
            header = stream.read(2048)
        if header.startswith("# Phase 21 美股 ETF 研究"):
            summary = f"裁决 {verdict}，执行粒度 {execution}。样本外对照采用 200 次 20 日块配对置换。"
    except (OSError, RuntimeError, ValueError):
        pass
    observations = value.get("observations")
    return dict(status="ready", verdict=verdict, execution_granularity=execution, metrics=rows, comparisons=comparisons,
                observations=observations if type(observations) is int else None,
                equity=read_equity(folder / "phase21_equity.csv"), report_summary=summary)


def overview(settings):
    root = runner.lake_root()
    lake = lake_snapshot(root)
    return DataCenterOverview(
        environment=dict(api_read_only=settings.api_read_only,
                         auto_refresh_enabled=not settings.api_read_only and os.getenv("PHASE11_AUTO_REFRESH") == "1",
                         lake_deps_ready=lake.status != "deps_missing", credentials=credentials(),
                         lake_dir=str(root), runtime_dir=str(settings.shadow_dir)),
        ashare_status=ashare_status(settings), lake_status=lake.status, lake_watermarks=lake.watermarks,
        lake_coverage=lake.coverage, lake_last_success_at=lake.last_success_at, lake_diagnostic=lake.diagnostic,
        cn_futures_snapshot=lake.futures, us_etf_study=study_snapshot(root, settings.reports_dir, runner.reconcile_runs(settings)),
        active_locks=runner.active_locks(settings),
    )
