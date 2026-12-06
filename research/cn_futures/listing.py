"""Evidence gates for the approved Phase 24 first listing sessions."""

import csv
from datetime import date, datetime, timedelta
from math import isfinite
from pathlib import Path
import re

from research.cn_futures.cta_backtest import has_opening_limits
from research.lake.cn_futures import dominant_rank
from research.lake.offline import digest


def verified_artifact(root, name, sha, label, cache):
    path = (root / name).resolve()
    if not re.fullmatch(r"[0-9a-f]{64}", sha) or not name or not path.is_relative_to(root.resolve()):
        raise ValueError(f"{label}: invalid artifact reference")
    if not path.is_file():
        raise ValueError(f"{label}: missing original artifact {name}")
    if path not in cache:
        cache[path] = digest(path)
    if cache[path] != sha:
        raise ValueError(f"{label}: artifact digest differs for {name}")


def load_opening_limit_evidence(path):
    if path is None:
        return {}
    evidence, artifacts = {}, {}
    with Path(path).open(encoding="utf-8-sig", newline="") as stream:
        rows = csv.DictReader(stream)
        fields = {"trade_date", "contract_code", "up_limit", "down_limit", "available_at", "first_match_at",
                  "source", "artifact", "sha256"}
        if not rows.fieldnames or len(rows.fieldnames) != len(fields) or set(rows.fieldnames) != fields:
            raise ValueError("Opening-limit evidence columns differ from the receipt schema")
        for row in rows:
            if None in row or any(not value or not value.strip() for value in row.values()):
                raise ValueError(f"Incomplete opening-limit evidence at CSV line {rows.line_num}")
            day, code = date.fromisoformat(row["trade_date"]), row["contract_code"]
            if (day, code) in evidence:
                raise ValueError(f"{day} {code}: duplicate opening-limit evidence")
            up, down = float(row["up_limit"]), float(row["down_limit"])
            if not (isfinite(up) and isfinite(down) and 0 < down < up):
                raise ValueError(f"{day} {code}: invalid prices in opening-limit evidence")
            available, matching = (datetime.fromisoformat(row[field]) for field in ("available_at", "first_match_at"))
            if (available.utcoffset() != timedelta(hours=8) or matching.utcoffset() != timedelta(hours=8)
                    or matching.date() > day or available >= matching):
                raise ValueError(f"{day} {code}: evidence must be from before first matching, in +08:00")
            verified_artifact(Path(path).parent, row["artifact"], row["sha256"],
                              f"{day} {code} opening-limit evidence", artifacts)
            evidence[day, code] = dict(up_limit=up, down_limit=down, source=row["source"],
                                       artifact=row["artifact"], artifact_sha256=row["sha256"],
                                       available_at=available.isoformat(), first_match_at=matching.isoformat())
    return evidence


def matching_opening_evidence(day, code, quote, evidence):
    receipt = evidence.get((day, code))
    if (not has_opening_limits(quote) or receipt is None
            or (quote.up_limit, quote.down_limit) != (receipt["up_limit"], receipt["down_limit"])):
        raise ValueError(f"{day} {code}: missing or mismatched original opening-limit evidence")
    if quote.open is not None and not quote.down_limit <= quote.open <= quote.up_limit:
        raise ValueError(f"{day} {code}: observed open is outside the official opening limits")
    return receipt


def verify_listing_day(db, calendar, panel, tape, listed, product, policy, source_dir, evidence, end,
                       *, quarantined):
    day = date.fromisoformat(policy["launch_date"])
    following = date.fromisoformat(policy["next_session"])
    expected = sorted(policy["contracts"])
    verify_following = following <= end
    if (listed.get(product) != day or day not in calendar or (verify_following
            and next((session for session in calendar if session > day), None) != following)):
        raise ValueError("listing date or following exchange session disagrees with the approved record")
    if product in panel.get(day, {}):
        raise ValueError("unexpected dominant signal on first listing")
    verified_artifact(source_dir, policy["artifact"], policy["sha256"], "listing notice", {})
    venue = policy["exchange"]
    metadata = db.execute("""
        SELECT contract_code, exchange, delist_date, multiplier
        FROM v_cn_futures_contracts WHERE underlying=? AND list_date=? ORDER BY contract_code
    """, [product, day]).fetchall()
    if ([code for code, _, _, _ in metadata] != expected
            or any(exchange != venue for _, exchange, _, _ in metadata)):
        raise ValueError("first-listed contracts disagree with the approved notice")
    bars = db.execute("""
        SELECT trade_date, contract_code, exchange, vol, oi FROM v_cn_futures_daily_bars
        WHERE underlying=? AND trade_date<=? ORDER BY trade_date, contract_code
    """, [product, day]).fetchall()
    if ([code for _, code, _, _, _ in bars] != expected or
            any(stamp != day or exchange != venue or
                any(value is None or not isfinite(value) or value < 0 for value in (vol, oi))
                for stamp, _, exchange, vol, oi in bars)):
        raise ValueError("first-listing daily bars missing, duplicate, invalid or preceded by earlier bars")
    contracts = {code: dict(delist_date=expiry) for code, _, expiry, _ in metadata}
    candidates = [dict(contract_code=code, vol=vol, oi=oi) for _, code, _, vol, oi in bars
                  if contracts[code]["delist_date"] is not None and contracts[code]["delist_date"] >= following]
    winner = min(candidates, key=lambda row: dominant_rank(row, contracts))["contract_code"] if candidates else None
    if verify_following:
        mappings = db.execute("""
            SELECT dominant_contract, oi_as_of, is_roll_day FROM v_phase21_futures_roll
            WHERE trade_date=? AND underlying=?
        """, [following, product]).fetchall()
        signal = panel.get(following, {}).get(product)
        if (winner is None or mappings != [(winner, day, False)] or signal is None
                or signal.contract != winner or signal.roll):
            raise ValueError("first dominant mapping must use the listing session's open interest and volume")
    quotes = tape.get(day, {})
    price_receipts, unverified, failures = {}, [], []
    for (code, _, expiry, multiplier), (_, _, _, vol, _) in zip(metadata, bars, strict=True):
        quote = quotes.get(code)
        if (quote is None or quote.expiry != expiry or expiry is None or expiry < day
                or quote.multiplier != multiplier
                or any(v is None or not isfinite(v) or v <= 0 for v in (quote.settle, quote.multiplier))
                or (quote.open is None and vol != 0)
                or (quote.open is not None and (not isfinite(quote.open) or quote.open <= 0))):
            raise ValueError(f"{code}: invalid first-listing daily bars or missing quote")
        if (day, code) in quarantined and (day, code) not in evidence:
            unverified.append(code)
            continue
        try:
            receipt = matching_opening_evidence(day, code, quote, evidence)
            if datetime.fromisoformat(receipt["first_match_at"]).date() != day:
                raise ValueError(f"{day} {code}: first matching must be on the approved listing date")
            price_receipts[code] = receipt
        except ValueError as exc:
            failures.append(str(exc))
    if failures:
        raise ValueError(f"opening-limit evidence verified={len(price_receipts)}/{len(expected)}: " + " | ".join(failures))
    return dict(date=day.isoformat(), contracts=expected, next_session=following.isoformat(),
                next_dominant=winner if verify_following else None,
                oi_as_of=day.isoformat() if verify_following else None,
                signal_count=0, orders_allowed=0, opening_limits=price_receipts, unverified_opening_limits=unverified,
                notice=policy["source"], notice_sha256=policy["sha256"])


def validate_listing_days(db, calendar, panel, tape, listed, begin, end, policy, source_dir, evidence,
                          *, quarantined=frozenset()):
    accepted, failures = {}, []
    for product, listing in policy.items():
        if begin <= date.fromisoformat(listing["launch_date"]) <= end:
            try:
                accepted[product] = verify_listing_day(db, calendar, panel, tape, listed, product, listing,
                                                       source_dir, evidence, end, quarantined=quarantined)
            except ValueError as exc:
                failures.append(f"{product} {listing['launch_date']}: {exc}")
    if failures:
        raise ValueError("first listing evidence failed: " + " | ".join(failures))
    return accepted


def snapshot_gap_keys(gap_file, begin, end):
    with gap_file.open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            day = date.fromisoformat(row["date"])
            if row["reason"] == "invalid_limit" and begin <= day <= end:
                yield day, row["contract"]


def validate_snapshot_gaps(keys, tape, evidence, *, quarantined=frozenset()):
    verified, failures = [], []
    for day, code in keys:
        quote = tape.get(day, {}).get(code)
        if (day, code) in quarantined and (day, code) not in evidence and quote is not None:
            continue
        try:
            receipt = matching_opening_evidence(day, code, quote, evidence)
            verified.append(dict(trade_date=day.isoformat(), contract=code, **receipt))
        except ValueError as exc:
            failures.append(str(exc))
    if failures:
        raise ValueError(f"original opening snapshots verified={len(verified)} missing_or_invalid={len(failures)}: "
                         + " | ".join(failures))
    return verified
