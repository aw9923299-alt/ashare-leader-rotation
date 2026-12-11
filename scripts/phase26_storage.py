"""Filesystem, SQLite and queue readers for the standalone Phase 26 tools."""

import argparse
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import sqlite3
import stat
from math import isfinite


SHADOW = "shadow_v7a.sqlite3"
PAPER = "paper/paper_portfolios.sqlite3"
WALLET = "wallet/wallet_user.sqlite3"
OBSERVER = "observer_v15/observer_v15.sqlite3"
REQUEST = "sync_request.json"
STATUS = "sync_status.json"
QUEUE_NAMES = (REQUEST, STATUS)
PAPER_KEYS = {
    "paper_portfolios": ("id",),
    "paper_positions": ("portfolio_id", "code"),
    "paper_fills": ("id",),
    "paper_nav_daily": ("portfolio_id", "day"),
    "paper_rebalances": ("portfolio_id", "signal_day"),
    "paper_corporate_actions": ("portfolio_id", "day", "code", "event_key"),
}
CORPORATE_ACTIONS = "paper_corporate_actions"
CORE_TABLES = {
    SHADOW: {"identity", "sessions", "daily", "fills", "holdings"},
    PAPER: set(PAPER_KEYS) - {CORPORATE_ACTIONS},
    WALLET: {"snapshots", "positions"},
    OBSERVER: {"daily", "fills", "costs", "metadata"},
}


class StorageError(ValueError):
    pass


def is_link(path, info):
    return path.is_symlink() or (
        os.name == "nt" and info is not None and info.st_reparse_tag == stat.IO_REPARSE_TAG_MOUNT_POINT
    )


def checked_path(base, relative, *, directory=False):
    """Resolve from a canonical base, checking each child before use."""
    relative = Path(relative)
    if not relative.parts or relative.anchor or ".." in relative.parts:
        raise StorageError(f"Unsafe relative path: {relative}")
    item = base
    for index, part in enumerate(relative.parts):
        item /= part
        try:
            info = item.lstat()
        except FileNotFoundError:
            info = None
        if is_link(item, info) or not item.resolve().is_relative_to(base):
            raise StorageError(f"Linked path refused: {item}")
        if info is None:
            continue
        if directory or index < len(relative.parts) - 1:
            if not stat.S_ISDIR(info.st_mode):
                raise StorageError(f"Expected a directory: {item}")
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StorageError(f"Expected a regular, singly linked file: {item}")
    return item


def database_path(base, relative):
    path = checked_path(base, relative)
    for suffix in ("-wal", "-shm", "-journal"):
        checked_path(base, relative + suffix)
    return path


@contextmanager
def read_database(path, timeout, *, transaction=True, immutable=False):
    query = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    with closing(sqlite3.connect(path.as_uri() + query, uri=True, timeout=timeout)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if transaction:
            db.execute("BEGIN")
        yield db


def table_names(db):
    return {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}


def columns(db, table):
    return {row[1] for row in db.execute("SELECT * FROM pragma_table_info(?)", (table,))}


def require_core_tables(db, relative, *, check_paper_version=True):
    names = table_names(db)
    missing = CORE_TABLES[relative] - names
    if missing:
        raise StorageError(f"{relative} is missing core tables: {', '.join(sorted(missing))}")
    if relative != PAPER or not check_paper_version:
        return names
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, 1, 2):
        raise StorageError(f"Unsupported {relative} user_version: {version}")
    if CORPORATE_ACTIONS in names or version >= 1:
        required = {
            CORPORATE_ACTIONS: {*PAPER_KEYS[CORPORATE_ACTIONS], "action_type", "shares_delta", "cash_delta_cents",
                                "tax_cents", "created_at", "unlock_day"},
            "paper_portfolios": {"auto_rebalance_since", "is_default_suite"},
            "paper_rebalances": {"status", "retry_codes"},
            "paper_nav_daily": {"is_provisional"},
        }
        if version == 2:
            required["paper_nav_daily"].update(("valuation_status", "valuation_reason"))
        for table, fields in required.items():
            if missing := fields - columns(db, table):
                raise StorageError(f"{table} is missing columns: {', '.join(sorted(missing))}")
    return names


def parse_timeout(text):
    try:
        seconds = float(text)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("timeout must be a positive number of seconds") from exc
    if not isfinite(seconds) or not 0 < seconds <= 2_147_483:
        raise argparse.ArgumentTypeError("timeout must be positive and fit SQLite's millisecond limit")
    return seconds


def parse_object(raw):
    def unique_object(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise StorageError("Duplicate JSON field")
        return result

    def bad_constant(value):
        raise StorageError(f"Invalid JSON constant: {value}")

    value = json.loads(raw, object_pairs_hook=unique_object, parse_constant=bad_constant)
    if not isinstance(value, dict):
        raise StorageError("Expected a JSON object")
    return value


def utc_timestamp(value):
    return isinstance(value, str) and datetime.fromisoformat(value).utcoffset() == timedelta(0)


def parse_queue(raw, name):
    try:
        row = parse_object(raw)
        state = row.get("state")
        if name == STATUS:
            if state not in ("running", "failed", "succeeded") or not utc_timestamp(row.get("started_at")):
                raise StorageError("Invalid state or started_at")
            if state != "running":
                requests = row.get("market_http_requests")
                if not utc_timestamp(row.get("finished_at")) or type(requests) is not int or requests < 0:
                    raise StorageError("Invalid finished_at or market_http_requests")
            if state == "failed" and not isinstance(row.get("error"), str):
                raise StorageError("Missing failure error")
            if state == "succeeded":
                for key in ("portfolios_synced", "fills_written", "nav_days_written"):
                    if type(row.get(key)) is not int or row[key] < 0:
                        raise StorageError(f"Invalid {key}")
                skipped = row.get("skipped")
                if not isinstance(skipped, dict) or any(not isinstance(reason, str) for reason in skipped.values()):
                    raise StorageError("Invalid skipped reasons")
        generation = {"request_id", "day", "requested_at"}
        # A worker failure while decoding a request can precede knowing its generation.
        if name == REQUEST or state != "failed" or generation & row.keys():
            if (not isinstance(row.get("request_id"), str) or not row["request_id"].strip()
                    or not isinstance(row.get("day"), str) or date.fromisoformat(row["day"]).isoformat() != row["day"]
                    or not utc_timestamp(row.get("requested_at"))):
                raise StorageError("Invalid queue generation")
        return row
    except (ValueError, RecursionError) as exc:
        raise StorageError(f"{name}: {exc}") from exc
