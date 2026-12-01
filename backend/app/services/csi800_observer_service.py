"""Read and materialize the independent zero-capital observation database."""

import json
import sqlite3

from ..db import read_snapshot
from ..phase19_schemas import Csi800ObserverSnapshot
from .phase19_storage import observer_path, observer_writer

DATABASE = "csi800_lvv_shadow.sqlite3"
SCHEMA = """
CREATE TABLE IF NOT EXISTS csi800_market_day (
    trade_date TEXT PRIMARY KEY, rows_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS csi800_membership (
    month TEXT PRIMARY KEY, codes_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS csi800_observation (
    id INTEGER PRIMARY KEY CHECK(id=1), first_session TEXT NOT NULL, snapshot_json TEXT NOT NULL
);
"""


def put_market(settings, market_days, memberships):
    with observer_writer(settings, DATABASE, SCHEMA) as db:
        db.executemany("INSERT OR IGNORE INTO csi800_market_day VALUES(?,?)",
                       [(day, json.dumps(rows, allow_nan=False, separators=(",", ":"))) for day, rows in market_days.items()])
        db.executemany("INSERT OR IGNORE INTO csi800_membership VALUES(?,?)",
                       [(month, json.dumps(codes, separators=(",", ":"))) for month, codes in memberships.items()])


def cache_keys(settings):
    path = observer_path(settings, DATABASE)
    if not path.is_file():
        return set(), set(), None
    with read_snapshot(path) as db:
        days = {row[0] for row in db.execute("SELECT trade_date FROM csi800_market_day")}
        months = {row[0] for row in db.execute("SELECT month FROM csi800_membership")}
        first = db.execute("SELECT first_session FROM csi800_observation WHERE id=1").fetchone()
        return days, months, first[0] if first else None


def replay_inputs(settings, begin, end):
    with read_snapshot(observer_path(settings, DATABASE)) as db:
        members = {row[0]: json.loads(row[1]) for row in db.execute("SELECT * FROM csi800_membership")}
        codes = {code for month in members.values() for code in month}
        bars = {day: {code: payload for code, payload in json.loads(raw).items() if code in codes}
                for day, raw in db.execute("SELECT trade_date, rows_json FROM csi800_market_day "
                                           "WHERE trade_date BETWEEN ? AND ? ORDER BY trade_date", (begin, end))}
    return bars, members


def publish(settings, first, snapshot):
    payload = snapshot.model_dump_json()
    with observer_writer(settings, DATABASE, SCHEMA) as db:
        prior = db.execute("SELECT first_session, snapshot_json FROM csi800_observation WHERE id=1").fetchone()
        if prior:
            old = Csi800ObserverSnapshot.model_validate_json(prior[1])
            if first != prior[0] or (old.as_of and (snapshot.as_of is None or snapshot.as_of < old.as_of)):
                raise ValueError("Observer prefix moved backwards")
            if snapshot.nav_series[:len(old.nav_series)] != old.nav_series:
                raise ValueError("Observer attempted to rewrite a committed NAV prefix")
        db.execute("""INSERT INTO csi800_observation VALUES(1,?,?) ON CONFLICT(id) DO UPDATE
                      SET snapshot_json=excluded.snapshot_json""", (first, payload))


def snapshot(settings):
    path = observer_path(settings, DATABASE)
    if not path.is_file():
        return Csi800ObserverSnapshot(status="awaiting_first_snapshot")
    try:
        with read_snapshot(path) as db:
            row = db.execute("SELECT snapshot_json FROM csi800_observation WHERE id=1").fetchone()
        result = Csi800ObserverSnapshot.model_validate_json(row[0]) if row else Csi800ObserverSnapshot(
            status="awaiting_first_snapshot")
        if result.status == "ok" and settings.database.is_file():
            with read_snapshot(settings.database) as db:
                day = db.execute("SELECT MAX(day) FROM sessions").fetchone()[0]
            if day and day > result.as_of.isoformat():
                result = result.model_copy(update={"status": "stale"})
        return result
    except (sqlite3.Error, ValueError):
        return Csi800ObserverSnapshot(status="stale")
