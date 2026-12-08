"""Offline monthly packet validation and journal-bound archive inputs for PR43."""
from copy import deepcopy
from datetime import datetime, time
from hashlib import sha256
import json
from math import isfinite
import os
from pathlib import Path
from tempfile import TemporaryDirectory

from research.v2.phase25_forward_ledger import canonical, digest
from research.v2.phase25_forward_registration import DIGEST, safe_bytes
from research.v2.phase25_turnover_forward import (CN, apply_packet, asof_rows, canonical_code, check_day,
                                                  empty_state, month_number, utc_time, validate_session)

SCHEMA = "pr43-forward-month-v1"
DATASETS = {"membership": "membership.json", "industry": "industry.json", "labels": "settled_20d_labels.json"}
FILES = ("sessions.json", *DATASETS.values())
MAX_INPUT = 256 * 1024 * 1024


def parse_json(raw):
    def unique(items):
        output = dict(items)
        if len(output) != len(items):
            raise ValueError("Duplicate JSON keys in signed input")
        return output

    def reject(value):
        raise ValueError(f"Nonfinite JSON token: {value}")

    return json.loads(raw, object_pairs_hook=unique, parse_constant=reject)


def identity(raw):
    return dict(size_bytes=len(raw), sha256=sha256(raw).hexdigest())


def lookup_sessions(rows):
    lookup = {}

    def add(day, index):
        if (day in lookup and lookup[day] != index) or (index in indexes and indexes[index] != day):
            raise ValueError(f"Conflicting exchange session identity: {day}/{index}")
        lookup[day] = index
        indexes[index] = day

    indexes = {}
    for day in rows:
        add(day["day"], day["index"])
        add(day["next_day"], day["index"] + 1)
    return lookup


def check_dated_index(axis, day, index):
    if day in axis and axis[day] != index:
        raise ValueError(f"Date/index disagrees with signed exchange sessions: {day}/{index}")


def finite_number(value):
    return type(value) in (float, int) and isfinite(value)


def validate_actions(day, axis):
    current = day["day"]
    index = day["index"]
    seen = set()
    for event in day.get("actions", ()):
        required = {"code", "cash_per_share", "bonus", "record_date", "ex_date"}
        if not required <= event.keys():
            raise ValueError("Company action fields missing: " + ", ".join(sorted(required - event.keys())))
        code = event["code"]
        if code not in day["quotes"] or not check_day(event["record_date"]) < check_day(event["ex_date"]) == current:
            raise ValueError("Company action record and ex dates or reference quote are inconsistent")
        tag = (code, event.get("event_id", ""), event["record_date"])
        if tag in seen:
            raise ValueError("Duplicate company action entitlement")
        seen.add(tag)
        if not any(event[k] for k in ("cash_per_share", "bonus")):
            raise ValueError("Company action has no cash or share entitlement")
        for quantity, field in (("cash_per_share", "pay"), ("bonus", "share")):
            value = event[quantity]
            if not finite_number(value) or value < 0:
                raise ValueError("Invalid cash or bonus entitlement")
            date_key, index_key = f"{field}_date", f"{field}_index"
            if not value and not any(event.get(k) is not None for k in (date_key, index_key)):
                continue
            if date_key not in event or index_key not in event:
                raise ValueError(f"Company action fields missing: {date_key}/{index_key}")
            effective, session = check_day(event[date_key]), event[index_key]
            if type(session) is not int or session < index or effective < current:
                raise ValueError("Company action payment or unlock cannot precede the ex date")
            check_dated_index(axis, effective, session)
    for field in ("transfer_records", "transfer_credits"):
        keys = set()
        for row in day.get(field, ()):
            key = (row["code"], row["notice_id"])
            if key in keys or not key[1] or row["code"] not in day["quotes"]:
                raise ValueError("Invalid or duplicate share-transfer notice")
            keys.add(key)
            if field == "transfer_records":
                if check_day(row["record_date"]) != current:
                    raise ValueError("Share-transfer record date differs from its exchange session")
            else:
                if not check_day(row["record_date"]) < check_day(row["credit_date"]) == current:
                    raise ValueError("Invalid share-transfer record/credit dates")
                if "eligible_shares" in row:
                    if (type(row["eligible_shares"]) is not int or row["eligible_shares"] <= 0
                            or type(row["transferred_shares"]) is not int or row["transferred_shares"] <= 0):
                        raise ValueError("Invalid share-transfer allocation base")
                elif not finite_number(row.get("per_ten_shares")) or row["per_ten_shares"] <= 0:
                    raise ValueError("Missing or invalid share-transfer ratio")


def validate_label(row, day, axis):
    past, ready, settled = (row[k] for k in ("signal", "available_session", "settled_session"))
    index = day["index"]
    if (not all(type(v) is int for v in (past, ready, settled)) or not 0 <= past < settled == past + 21 <= ready <= index
            or settled >= index or row.get("settled") is not True or row.get("reason") == "window_end_mark"
            or not finite_number(row.get("value")) or not canonical_code(row["code"])):
        raise ValueError("20D label is early, unsettled, or outside its observed session")
    first_seen = row.get("first_seen_session", ready)
    if type(first_seen) is not int or not ready <= first_seen <= index:
        raise ValueError("20D label has a future or invalid first-seen session")
    decision, settled_day = (check_day(row[k]) for k in ("signal_day", "settled_day"))
    if not decision < settled_day < day["day"]:
        raise ValueError("20D label dates expose a current or future settlement")
    check_dated_index(axis, decision, past)
    check_dated_index(axis, settled_day, settled)
    settlement = datetime.combine(datetime.fromisoformat(settled_day).date(), time(15), CN)
    if not settlement <= utc_time(row["published_at"]) <= utc_time(day["cutoff"]):
        raise ValueError("20D label publication lies outside the settlement and observation clocks")


def validate_market_fields(day, config, synthetic, axis):
    if not day["quotes"] or not isinstance(day.get("actions"), list):
        raise ValueError("Daily quotes and an explicit company action table are required")
    for quote in day["quotes"].values():
        high, low, volume = (quote[k] for k in ("high_cents", "low_cents", "volume_shares"))
        if (type(high) is not int or type(low) is not int or type(volume) is not int or volume < 0
                or not 0 < low <= min(quote["open_cents"], quote["close_cents"])
                or high < max(quote["open_cents"], quote["close_cents"])
                or (quote["trading_status"] == "OPEN") is not quote["opened"]
                or quote["trading_status"] not in {"OPEN", "SUSPENDED"}
                or (volume > 0) is not quote["opened"]):
            raise ValueError("Invalid OHLCV range or suspension status")
    validate_actions(day, axis)
    for key in ("industry", "membership"):
        items = day.get(key, [])
        for row in items:
            version = row["version"]
            if (not isinstance(version, str) or not version.strip()
                    or version.strip().lower() in {"static", "latest", "current", "unversioned"}
                    or row.get("snapshot_kind") != "PIT_VERSIONED"
                    or max(utc_time(row[field]) for field in ("effective_at", "available_at", "as_of"))
                       > utc_time(day["cutoff"])):
                raise ValueError(f"Static, future or unversioned {key} snapshot")
            if key == "membership" and type(row.get("member")) is not bool:
                raise ValueError("PIT membership requires explicit inclusion/exclusion")
            end = row.get("effective_until")
            if end and utc_time(end) <= utc_time(row["effective_at"]):
                raise ValueError(f"Invalid PIT {key} version interval")
        current = asof_rows(items, day["cutoff"])
        if day["month_end"]:
            if key == "industry" and any(not isinstance(row.get("industry"), str) or not row["industry"].strip()
                                         for row in current.values()):
                raise ValueError("PIT industry must give a class or the explicit UNKNOWN value")
            required = {code for code, quote in day["quotes"].items() if quote["member"]}
            if not current or not required <= current.keys():
                raise ValueError(f"Month-end PIT {key} snapshot does not cover all eligible quotes")
            if key == "membership" and any(row["member"] and code not in day["quotes"]
                                           for code, row in current.items()):
                raise ValueError("A month-end PIT member lacks an explicit quote or suspension row")
    if not synthetic:
        for row in day.get("labels", ()):
            if row.get("source") != config["sources"]["labels"] or not row.get("evidence"):
                raise ValueError("20D label lacks independently signed publication evidence")
    for row in day.get("labels", ()):
        validate_label(row, day, axis)


def validate_month(packet, config, synthetic, previous, history=()):
    days = packet.get("days")
    if (set(packet) != {"synthetic", "days"} or packet["synthetic"] is not synthetic
            or not isinstance(days, list) or not days):
        raise ValueError("A monthly packet needs only its explicit namespace and observed days")
    month = check_day(days[0]["day"])[:7]
    if (not previous or not previous["month_end"] or month_number(previous["day"]) + 1 != month_number(days[0]["day"])
            or any(d["day"][:7] != month for d in days) or days[-1]["month_end"] is not True):
        raise ValueError("A pack must span exactly one complete holding month starting after its predecessor")
    prior_days = [day for entry in history for day in entry["input"]["days"]]
    axis = lookup_sessions([*prior_days, *days])
    for old in prior_days:
        for action in old.get("actions", ()):
            for field in ("pay", "share"):
                if action.get(field + "_date"):
                    check_dated_index(axis, action[field + "_date"], action[field + "_index"])
    if not synthetic and any(utc_time(day["cutoff"]) > datetime.now(CN) for day in days):
        raise ValueError("A monthly pack cannot include forward sessions that have not been observed")
    for day in days:
        validate_market_fields(day, config, synthetic, axis)
        validate_session(day, previous, config, synthetic)
        previous = day
    return month


def split_packet(packet):
    datasets = {file: {} for file in DATASETS.values()}
    days = []
    for original in packet["days"]:
        day = original.copy()
        for key, file in DATASETS.items():
            if key in day:
                datasets[file][day["day"]] = day.pop(key)
        days.append(day)
    return {name: canonical(rows) for name, rows in datasets.items()} | {
        "sessions.json": canonical(dict(synthetic=packet["synthetic"], days=days))}


def reassemble(files):
    packet = parse_json(files["sessions.json"])
    days = {day["day"]: day for day in packet["days"]}
    if len(days) != len(packet["days"]):
        raise ValueError("Duplicate session dates in monthly pack")
    for key, file in DATASETS.items():
        for day, rows in parse_json(files[file]).items():
            if day not in days or key in days[day] or not isinstance(rows, list):
                raise ValueError(f"Unregistered or duplicated {key} rows")
            days[day][key] = rows
    return packet


def context(store, packet):
    previous = {}
    key = f"append:{packet['days'][0]['day']}:{packet['days'][-1]['day']}"
    entries = []
    match = None
    for row in store.journal():
        if row["key"] == key:
            match = row
        if match is None:
            previous = row
            entries.append(row)
    return key, previous, entries, match


def definition(store, packet, locked, previous, month, files):
    return dict(format=SCHEMA, run_id=store.path.name, synthetic=store.synthetic, month=month,
                sessions=len(packet["days"]), first_day=packet["days"][0]["day"],
                last_day=packet["days"][-1]["day"], input_sha256=digest(packet),
                lock_sha256=sha256(safe_bytes(store.path / "lock.json")).hexdigest(),
                previous_commit_sha256=previous["commit_sha256"], previous_state_sha256=previous["state_sha256"],
                previous_sequence=previous["sequence"], protocol_sha256=locked["protocol_sha256"],
                frozen_sha256={key: locked["protected_sha256"][key] for key in ("engine.py", "offline/engine.js")},
                files={name: identity(files[name]) for name in FILES})


def monthly_context(store, packet):
    if not isinstance(packet, dict) or not isinstance(packet.get("days"), list) or not packet["days"]:
        raise ValueError("Monthly input is missing its observed exchange sessions")
    locked = store.configuration()
    status, when = store.registration(locked)
    if status == "DRAFT":
        raise ValueError("Monthly packs require a verified, formally prepared lock")
    key, previous, history, match = context(store, packet)
    state = previous.get("state", empty_state())
    if state["phase"] != "tracking":
        raise ValueError("First complete the registered preparation and fork")
    month = validate_month(packet, locked["config"], store.synthetic, state["last"], history)
    if not store.synthetic:
        designs = state["designs"]
        known_codes = {signal: set(frame["codes"]) for signal, frame in designs.items()}
        for day in packet["days"]:
            for row in day.get("labels", ()):
                if row["code"] not in known_codes.get(str(row["signal"]), ()):
                    raise ValueError("20D label lacks a previously issued and registered decision row")
    first_close = locked["config"].get("launch", {}).get("schedule", {}).get("first_month_end")
    if state["completed"] == 0 and first_close and packet["days"][-1]["day"] != first_close:
        raise ValueError("The first monthly pack differs from the registered first observation close")
    return locked, when, key, previous, match, month


def build_pack(store, packet):
    locked, _, _, previous, match, month = monthly_context(store, packet)
    files = split_packet(packet)
    manifest = definition(store, packet, locked, previous, month, files)
    raw_manifest = canonical(manifest)
    if match is not None and match.get("pack_manifest_sha256") != sha256(raw_manifest).hexdigest():
        raise ValueError("The holding month was already committed under a different input pack")
    root = store.path / "packs"
    root.mkdir(exist_ok=True)
    if root.is_symlink() or root.resolve().parent != store.path:
        raise ValueError("Linked pack root")
    target = root / month
    if target.exists() or target.is_symlink():
        verify_pack(store, target, sha256(raw_manifest).hexdigest())
    else:
        with TemporaryDirectory(prefix=".pack-", dir=root) as scratch:
            stage = Path(scratch) / month
            stage.mkdir()
            for name, raw in (files | {"manifest.json": raw_manifest}).items():
                with (stage / name).open("xb") as stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                (stage / name).chmod(0o444)
            stage.rename(target)
    return dict(status="PACK_BUILT", pack=str(target), manifest_sha256=sha256(raw_manifest).hexdigest(),
                month=month, market_http_requests=0)


def verify_pack(store, target, trusted, *, committed=False):
    path = Path(target).absolute()
    if path.is_symlink() or not path.is_dir() or {p.name for p in path.iterdir()} != set((*FILES, "manifest.json")):
        raise ValueError("Pack contains missing, linked or unregistered files")
    if not isinstance(trusted, str) or not DIGEST.fullmatch(trusted.lower()):
        raise ValueError("Supply the independently recorded pack manifest SHA-256")
    manifest_raw = safe_bytes(path / "manifest.json")
    stamp = sha256(manifest_raw).hexdigest()
    if stamp != trusted.lower():
        raise ValueError("Monthly pack manifest SHA-256 mismatch")
    manifest = parse_json(manifest_raw)
    files = {name: safe_bytes(path / name, MAX_INPUT) for name in FILES}
    if manifest.get("files") != {name: identity(raw) for name, raw in files.items()}:
        raise ValueError("Monthly pack file SHA-256 or size mismatch")
    packet = reassemble(files)
    locked, when, key, previous, match, month = monthly_context(store, packet)
    if (path.name != month or canonical(manifest) != manifest_raw
            or manifest != definition(store, packet, locked, previous, month, files)):
        raise ValueError("Monthly pack does not bind this lock, input, and previous commit/state")
    result = dict(status="PACK_VERIFIED", month=month, pack=str(path), manifest_sha256=stamp, key=key,
                  previous_sha256=previous["commit_sha256"], pre_state_sha256=previous["state_sha256"],
                  market_http_requests=0)
    if committed and match is None:
        raise ValueError("The verified month has no committed append yet")
    if match is not None:
        from copy import deepcopy

        if match.get("pack_manifest_sha256") != stamp or match["input_sha256"] != manifest["input_sha256"]:
            raise ValueError("Committed month does not bind this pack")
        if committed:
            state = deepcopy(previous["state"])
            trace = apply_packet(state, packet, locked["config"], store.synthetic, when, "append")
            if digest(state) != match["state_sha256"] or any(match[k] != value for k, value in trace.items()):
                raise ValueError("Replayed decision pre-state or closing book differs from the committed month")
            result.update(status="COMMIT_VERIFIED", sequence=match["sequence"], commit_sha256=match["commit_sha256"],
                          state_sha256=match["state_sha256"], decisions_verified=len(trace["decisions"]))
    return packet, result
