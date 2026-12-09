#!/usr/bin/env python3
"""Inspect the Phase 26 paper ledger and queue without invoking application writes."""

import argparse
from collections import Counter
from contextlib import nullcontext
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3

if __package__:
    from . import phase26_storage as storage
else:
    import phase26_storage as storage


CHECKS = ("nav_equation", "cash_from_fills", "position_from_fills", "fills_without_rebalance", "cursor_vs_nav",
          "duplicate_active_defaults", "foreign_keys")
SAMPLE_LIMIT = 8
SETTLEMENT = "delist_settlement"


def read_queue(base):
    result = {}
    for key, name in (("request", storage.REQUEST), ("status", storage.STATUS)):
        path = storage.checked_path(base, f"paper/{name}")
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            result[key] = {"file": "absent"}
            continue
        try:
            result[key] = storage.parse_queue(raw, name) | {"file": "present"}
        except storage.StorageError as exc:
            result[key] = {"file": "invalid", "error": str(exc)}
    request_id = result["request"].get("request_id")
    status_id = result["status"].get("request_id")
    generation = "unknown" if request_id is None or status_id is None else (
        "matched" if request_id == status_id else "mismatched")
    return result | {"generation": generation, "state": result["status"].get("state"),
                     "skipped": result["status"].get("skipped")}


def optional_database(base, relative, timeout):
    path = storage.database_path(base, relative)
    return storage.read_database(path, timeout) if path.exists() else nullcontext(None)


def read_coverage(base, timeout):
    with optional_database(base, storage.SHADOW, timeout) as db:
        sessions = None if db is None else [r[0] for r in db.execute("SELECT day FROM sessions ORDER BY day")]
    with optional_database(base, storage.OBSERVER, timeout) as db:
        routes = None if db is None else dict(db.execute("SELECT route, MAX(day) FROM daily GROUP BY route ORDER BY route"))
    return sessions, routes


def coverage_for(account, nav, sessions, has_provisional):
    start, cursor = account["start_day"], account["last_synced_day"]
    provisional = sum(row["is_provisional"] == 1 for row in nav.values()) if has_provisional else None
    if sessions is None:
        return dict(missing_nav_days=None, first_missing_nav_days=None, pending_sessions=None,
                    provisional_nav_days=provisional)
    missing = [day for day in sessions if cursor is not None and start <= day <= cursor and day not in nav]
    pending = sum(day >= start and (cursor is None or day > cursor) for day in sessions)
    return dict(missing_nav_days=len(missing), first_missing_nav_days=missing[:SAMPLE_LIMIT], pending_sessions=pending,
                provisional_nav_days=provisional)


def ledger_totals(fills, actions, has_actions):
    cash = 0
    shares = Counter()
    for fill in fills:
        # In the six-table ledger the terminal fill mirrors the delist action.
        if has_actions and fill["reason"] == SETTLEMENT:
            continue
        sign = 1 if fill["side"] == "SELL" else -1
        shares[fill["code"]] -= sign * fill["shares"]
        cash += (sign * fill["gross_cents"] - fill["commission_cents"] - fill["stamp_cents"]
                 - fill["transfer_fee_cents"])
    for action in actions:
        # cash_delta_cents is the cash actually credited, already net of tax_cents.
        cash += action["cash_delta_cents"]
        shares[action["code"]] += action["shares_delta"]
    return cash, shares


def inspect_portfolios(db, sessions, features):
    portfolios = []
    defaults = Counter()
    counts = dict.fromkeys(CHECKS, 0)
    samples = {check: [] for check in CHECKS}

    def mismatch(check, **details):
        counts[check] += 1
        if len(samples[check]) < SAMPLE_LIMIT:
            samples[check].append(details)

    for row in db.execute("SELECT * FROM paper_portfolios ORDER BY id"):
        account = dict(row)
        uid = account["id"]
        fills = list(db.execute("SELECT * FROM paper_fills WHERE portfolio_id=? ORDER BY trade_day,id", (uid,)))
        positions = dict(db.execute("SELECT code,shares FROM paper_positions WHERE portfolio_id=?", (uid,)))
        actions = []
        if features[storage.CORPORATE_ACTIONS]:
            actions = db.execute("SELECT * FROM paper_corporate_actions WHERE portfolio_id=?", (uid,))
        cash_delta, shares = ledger_totals(fills, actions, features[storage.CORPORATE_ACTIONS])
        rebalances = {r["signal_day"]: r for r in db.execute("SELECT * FROM paper_rebalances WHERE portfolio_id=?", (uid,))}
        nav = {r["day"]: r for r in db.execute("SELECT * FROM paper_nav_daily WHERE portfolio_id=? ORDER BY day", (uid,))}
        max_nav_day = next(reversed(nav), None)
        expected_cash = account["initial_cash_cents"] + cash_delta
        if account["cash_cents"] != expected_cash:
            mismatch("cash_from_fills", portfolio_id=uid, actual_cents=account["cash_cents"], expected_cents=expected_cash)
        for code in sorted(shares.keys() | positions.keys()):
            if shares[code] != positions.get(code, 0):
                mismatch("position_from_fills", portfolio_id=uid, code=code, actual_shares=positions.get(code, 0),
                         expected_shares=shares[code])
        for fill in fills:
            # Partial retries can span multiple trade days, but all refer to a single signal row.
            if fill["reason"] != SETTLEMENT and fill["signal_day"] not in rebalances:
                mismatch("fills_without_rebalance", portfolio_id=uid, fill_id=fill["id"], signal_day=fill["signal_day"])
        for day, entry in nav.items():
            value = entry["holdings_value_cents"]
            total = entry["cash_cents"] + value if value is not None else None
            if entry["nav_cents"] != total:
                mismatch("nav_equation", portfolio_id=uid, day=day, actual_cents=entry["nav_cents"], expected_cents=total)
        if account["last_synced_day"] != max_nav_day:
            mismatch("cursor_vs_nav", portfolio_id=uid, cursor=account["last_synced_day"], max_nav_day=max_nav_day)
        default = account.get("is_default_suite")
        if default and account["status"] == "active":
            defaults[account["model_key"]] += 1
        identity = {field: account.get(field) for field in ("id", "model_key", "status", "initial_cash_cents", "cash_cents",
                                                            "start_day", "last_synced_day", "auto_rebalance",
                                                            "auto_rebalance_since", "slippage_mode")}
        portfolios.append(identity | dict(default_flag=default, fill_count=len(fills),
                                           manual_override_count=sum(f["reason"] == "manual_override" for f in fills),
                                           nav_days=len(nav), max_nav_day=max_nav_day, recorded_signal_count=len(rebalances),
                                           rebalance_status_counts=dict(Counter(r["status"] for r in rebalances.values()))
                                           if features["paper_rebalances.status"] else None)
                          | coverage_for(account, nav, sessions, features["paper_nav_daily.is_provisional"]))
    for key, count in sorted(defaults.items()):
        if count > 1:
            mismatch("duplicate_active_defaults", model_key=key, active_defaults=count)
    for table, rowid, parent, fk in db.execute("PRAGMA foreign_key_check"):
        mismatch("foreign_keys", table=table, rowid=rowid, parent=parent, fk_index=fk)
    return {"portfolios": portfolios, "mismatch_counts": counts, "mismatch_samples": samples}


def quoted(identifier):
    return '"' + identifier.replace('"', '""') + '"'


def encode_json(obj):
    return (json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def logical_digest(db, tables):
    digests = {}
    for table, primary_key in sorted(storage.PAPER_KEYS.items()):
        if table not in tables:
            continue
        fields = sorted(storage.columns(db, table))
        selected = ",".join(map(quoted, fields))
        ordering = ",".join(map(quoted, primary_key + tuple(f for f in fields if f not in primary_key)))
        digest = sha256(encode_json(fields))
        for row in db.execute(f"SELECT {selected} FROM {quoted(table)} ORDER BY {ordering}"):
            digest.update(encode_json(tuple(row)))
        digests[table] = digest.hexdigest()
    return {"sha256": sha256(encode_json(digests)).hexdigest(), "tables": digests}


def diagnose(root, timeout, *, digest=False):
    base = root.resolve(strict=True)
    if not base.is_dir():
        raise storage.StorageError(f"Runtime root is not a directory: {base}")
    result = {"queue": read_queue(base)}
    sessions, routes = read_coverage(base, timeout)
    result["coverage"] = {"shadow_session_count": None if sessions is None else len(sessions),
                          "shadow_latest_session": sessions[-1] if sessions else None,
                          "observer_latest_by_route": routes}
    with optional_database(base, storage.PAPER, timeout) as db:
        if db is None:
            return result | {"file": "absent"}
        tables = storage.require_core_tables(db, storage.PAPER, check_paper_version=False)
        features = {storage.CORPORATE_ACTIONS: storage.CORPORATE_ACTIONS in tables}
        for table, names in (("paper_portfolios", ("is_default_suite", "auto_rebalance_since")),
                             ("paper_rebalances", ("status",)), ("paper_nav_daily", ("is_provisional",))):
            existing = storage.columns(db, table)
            features.update({f"{table}.{name}": name in existing for name in names})
        result.update(file="present", schema={"version": "six_table" if features[storage.CORPORATE_ACTIONS] else "five_table",
                                              "user_version": db.execute("PRAGMA user_version").fetchone()[0],
                                              "features": features})
        result.update(inspect_portfolios(db, sessions, features))
        if digest:
            result["digest"] = logical_digest(db, tables)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    runtime = os.environ.get("PHASE7A_DIR")
    parser.add_argument("--root", type=Path, default=runtime, required=not runtime, help="Runtime root (or PHASE7A_DIR)")
    parser.add_argument("--timeout", type=storage.parse_timeout, default=5.0, help="SQLite busy timeout in seconds")
    parser.add_argument("--digest", action="store_true", help="Hash every logical row of each paper ledger table")
    args = parser.parse_args(argv)
    try:
        report = diagnose(args.root, args.timeout, digest=args.digest)
        failed = any(report.get("mismatch_counts", {}).values())
        result = {"status": "mismatch" if failed else "ok"} | report
    except (OSError, sqlite3.Error, ValueError, RuntimeError, TypeError) as exc:
        result = {"status": "error", "error": str(exc)}
        failed = True
    print(json.dumps(result | {"market_http_requests": 0}, ensure_ascii=False))
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
