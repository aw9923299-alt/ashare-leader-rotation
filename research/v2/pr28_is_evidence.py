"""PIT validation shared by PR #28 import, offline seal and IS replay."""

from collections import Counter, defaultdict
from datetime import date, datetime, time
import math
import re

from research.v2.pr28_roe_erp_fractal import CN, IS, PE_SOURCE, YIELD_SOURCE, canonical

FIRST_STATEMENT = "2014-01-01"
FIRST_MARKET = "2015-01-01"
THROUGH = IS[1]
PANELS = {
    "income": "a_income_first_pub",
    "equity": "a_equity_first_pub",
    "industry": "a_industry_versioned",
    "pe": "c1_csi300_pe_ttm",
    "yield": "c1_cgb10y",
}
VALUE_COLUMNS = {"income": "n_income_attr_p", "equity": "total_hldr_eqy_exc_min_int"}
IS_SESSIONS = 1717
WARMUP_SESSIONS = 244
SEAL_VERSION = 1


def calendar_check(days):
    if (len(days) != IS_SESSIONS + WARMUP_SESSIONS or days != sorted(set(days))
            or days[0] != "2015-01-05" or days[WARMUP_SESSIONS] != IS[0] or days[-1] != THROUGH):
        raise ValueError("Expected exactly 244 warmup and 1,717 registered exchange sessions")
    return days[WARMUP_SESSIONS:]


def iso_day(value):
    if value is None or value == "":
        return None
    return date.fromisoformat(str(value)).isoformat()


def bounded_day(value, label, *, start=None, optional=False):
    day = iso_day(value)
    if day is None and optional:
        return None
    if day is None or day > THROUGH or (start and day < start):
        raise ValueError(f"{label} outside its registered date range: {day}")
    return day


def required_text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"Missing {label}")
    return value.strip()


def security(value):
    code = required_text(value, "security code")
    if not re.fullmatch(r"\d{6}\.(SH|SZ)", code):
        raise ValueError(f"Invalid exchange-qualified security code: {code}")
    return code


def field(row, preferred, alias):
    return row[preferred] if preferred in row else row.get(alias)


def number(value, label, *, optional=False):
    if optional and (value is None or value == ""):
        return None
    if isinstance(value, bool) or value is None or value == "":
        raise ValueError(f"Invalid {label}")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError(f"Nonfinite {label}")
    return result


def statement_panel(kind, records):
    groups = defaultdict(list)
    audit = Counter(revisions_ignored=0, other_report_types=0, duplicates_removed=0,
                    later_rows_ignored=0, earlier_periods_ignored=0)
    for raw in records:
        f_ann = bounded_day(raw.get("f_ann_date"), "f_ann_date", optional=True)
        ann = bounded_day(raw.get("ann_date"), "ann_date", optional=True)
        available = bounded_day(raw.get("available_date"), "available_date", optional=True)
        visible_input = bounded_day(raw.get("visible_date"), "visible_date", optional=True)
        period = bounded_day(field(raw, "period", "end_date"), "end_date")
        if period < FIRST_STATEMENT:
            audit["earlier_periods_ignored"] += 1
            continue
        report = str(raw.get("report_type")).strip()
        update = str(raw.get("update_flag")).strip()
        if not report.isdigit() or not update.isdigit():
            raise ValueError("Statements require explicit report_type and update_flag")
        if report != "1":
            audit["other_report_types"] += 1
            continue
        if update != "0":
            audit["revisions_ignored"] += 1
            continue
        released = f_ann or ann
        if not released or released < period or period[5:] not in {"03-31", "06-30", "09-30", "12-31"}:
            raise ValueError(f"Invalid first publication for statement period {period}")
        if available and available < released:
            raise ValueError("Statement available_date precedes the first publication")
        if visible_input and visible_input != (available or released):
            raise ValueError("Statement visible_date disagrees with its release and availability")
        if raw.get("kind", kind) != kind:
            raise ValueError(f"Wrong statement kind: {kind}")
        row = dict(code=security(field(raw, "code", "ts_code")), kind=kind, period=period,
                   value=number(field(raw, "value", VALUE_COLUMNS[kind]), kind, optional=True),
                   f_ann_date=f_ann, ann_date=ann, report_type="1", update_flag="0",
                   available_date=available, evidence=required_text(raw.get("evidence"), "statement evidence"))
        groups[row["code"], period].append(row)
    rows = []
    conflicts = []
    for (code, period), options in sorted(groups.items()):
        first_day = min(row["f_ann_date"] or row["ann_date"] for row in options)
        first = [row for row in options if (row["f_ann_date"] or row["ann_date"]) == first_day]
        audit["later_rows_ignored"] += len(options) - len(first)
        values = {row["value"] for row in first}
        if len(values) != 1:
            conflicts.append(dict(code=code, period=period, visible_date=first_day))
            continue
        # If both tables cite the same first value, prefer the earlier proved availability.
        rows.append(min(first, key=lambda row: (row["available_date"] or first_day,
                                                row["f_ann_date"] is None, canonical(row))))
        audit["duplicates_removed"] += len(first) - 1
    periods = Counter(row["period"] for row in rows if row["value"] is not None)
    return rows, dict(audit, first_release_conflicts=conflicts, valid_by_period=dict(sorted(periods.items())),
                      codes=len({row["code"] for row in rows}),
                      delayed_availability=sum(row["available_date"] is not None and row["available_date"] >
                                               (row["f_ann_date"] or row["ann_date"]) for row in rows),
                      ann_date_fallback=sum(row["f_ann_date"] is None for row in rows))


def industry_panel(records, *, redact):
    rows = {}
    redacted = 0
    for raw in records:
        start = bounded_day(field(raw, "effective_from", "in_date"), "industry in_date")
        visible = bounded_day(raw.get("visible_date"), "industry visible_date")
        until = iso_day(field(raw, "effective_until", "out_date"))
        out_visible = iso_day(raw.get("out_visible_date"))
        if until and until <= start:
            raise ValueError("Industry interval is empty or reversed")
        if until and until > THROUGH and redact:
            redacted += 1
            until = out_visible = None
        until = bounded_day(until, "industry out_date", optional=True)
        out_visible = bounded_day(out_visible, "industry out_visible_date", optional=True)
        if (until and (not out_visible or out_visible > until)) or (out_visible and not until):
            raise ValueError("Historical industry removal needs proof it was visible by its effective date")
        row = dict(code=security(field(raw, "code", "ts_code")),
                   industry=required_text(raw.get("industry"), "historical industry"),
                   effective_from=start, visible_date=visible, effective_until=until, out_visible_date=out_visible,
                   evidence=required_text(raw.get("evidence"), "industry evidence"))
        key = row["code"], start, visible
        if key in rows and any(rows[key][k] != row[k] for k in ("industry", "effective_until")):
            raise ValueError("Conflicting industry versions at the same effective and visible date")
        rows[key] = min(rows.get(key, row), row, key=canonical)
    historical = sum(row["effective_until"] is not None for row in rows.values())
    if not historical:
        raise ValueError("Industry panel is static: no evidenced historical removal")
    audit = dict(historical_removals=historical, future_expiries_redacted=redacted,
                 codes=len({row["code"] for row in rows.values()}),
                 industries=len({row["industry"] for row in rows.values()}),
                 first_in_date=min(row["effective_from"] for row in rows.values()),
                 last_in_date=max(row["effective_from"] for row in rows.values()))
    return [rows[key] for key in sorted(rows)], audit


def valuation_panel(kind, records, days):
    expected_source, unit = (PE_SOURCE, "multiple") if kind == "pe" else (YIELD_SOURCE, "percent")
    observed = {}
    for raw in records:
        day = bounded_day(field(raw, "day", "trade_date"), "valuation date", start=FIRST_MARKET)
        if raw.get("source") != expected_source or raw.get("unit") != unit:
            raise ValueError(f"Expected {expected_source} in {unit}")
        value = number(field(raw, "value", "pe_ttm" if kind == "pe" else "yield_percent"), kind)
        if kind == "pe" and value <= 0:
            raise ValueError(f"Nonpositive full CSI300 PE_TTM on {day}")
        published, available = [datetime.fromisoformat(required_text(raw.get(k), k))
                                for k in ("published_at", "available_at")]
        if published.utcoffset() is None or available.utcoffset() is None:
            raise ValueError(f"Publication and availability clocks must have explicit timezones: {day}")
        published, available = published.astimezone(CN), available.astimezone(CN)
        if published.date().isoformat() != day or available < published:
            raise ValueError(f"Inconsistent same-day publication clock: {day}")
        if available > datetime.combine(date.fromisoformat(day), time(18), CN):
            raise ValueError(f"{expected_source} published or available after 18:00 CST: {day}")
        row = dict(day=day, value=value, unit=unit, source=expected_source,
                   published_at=published.isoformat(), available_at=available.isoformat(),
                   evidence=required_text(raw.get("evidence"), "release-clock evidence"))
        key = day, row["published_at"]
        if key in observed and observed[key]["value"] != value:
            raise ValueError(f"Conflicting valuation records at first-release clock: {day}")
        observed[key] = min(observed.get(key, row), row, key=lambda item: (item["available_at"], item["evidence"]))
    first = {}
    for key in sorted(observed):
        first.setdefault(key[0], observed[key])
    required = [day for day in days if kind == "yield" or day >= IS[0]]
    missing = sorted(set(required) - first.keys())
    if missing:
        raise ValueError(f"{expected_source} missing {len(missing)} exchange sessions: {', '.join(missing)}")
    warmup_missing = sorted({day for day in days if day < IS[0]} - first.keys())
    return [first[day] for day in sorted(first)], dict(missing_sessions=missing, warmup_missing=warmup_missing,
                                                       required_sessions=len(required), cutoff="18:00+08:00",
                                                       first_day=min(first), last_day=max(first))


def clean_panel(kind, records, days, *, redact=True):
    if not records:
        raise ValueError(f"Missing rows for {PANELS[kind]}")
    if kind in VALUE_COLUMNS:
        rows, audit = statement_panel(kind, records)
        if not audit["valid_by_period"]:
            raise ValueError(f"No usable first-publication rows for {PANELS[kind]}")
    elif kind == "industry":
        rows, audit = industry_panel(records, redact=redact)
    else:
        rows, audit = valuation_panel(kind, records, days)
    return rows, dict(audit, records=len(rows), through=THROUGH)


def validate_panel(kind, rows, days):
    normalized, audit = clean_panel(kind, rows, days, redact=False)
    if canonical(normalized) != canonical(rows):
        raise ValueError(f"{PANELS[kind]} is not the canonical PIT view")
    return audit


def read_json(path, *, data=None):
    import json

    def invalid_constant(value):
        raise ValueError(f"Nonfinite JSON value in {path.name}: {value}")

    def unique_object(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError(f"Duplicate JSON key in {path.name}")
        return result

    return json.loads(path.read_bytes() if data is None else data,
                      parse_constant=invalid_constant, object_pairs_hook=unique_object)


def atomic_bytes(path, data):
    import os
    from pathlib import Path
    from tempfile import NamedTemporaryFile

    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def check_registration(manifest, *, allow_oos_pin=False):
    from research.v2.pr28_roe_erp_fractal import RESEARCH_ID

    if (manifest.get("research_id") != RESEARCH_ID or manifest.get("through") != THROUGH
            or manifest.get("OOS_opened") is not False
            or (not allow_oos_pin and "oos_manifest_sha256" in manifest)):
        raise ValueError("Evidence must be registered to the closed IS window")


BASELINES = ("A_ValueDiv", "C1_M200", "C2_signed_MA60")
MOTHER = ("trend_signals", "trend_ma60", "frozen_entries")
IDENTITY = ("nav", "cash", "daily_gross", "fills")


def validate_ledger(name, book, days):
    from research.v2.pr28_experiment import ledger_identity

    if book["days"] != days:
        raise ValueError(f"{name} is not aligned to all {len(days)} IS sessions")
    for key in IDENTITY[:3]:
        values = book[key]
        if len(values) != len(days) or any(type(value) is not int or value < 0 for value in values):
            raise ValueError(f"Invalid integer-cent time series: {name}/{key}")
    fills = book["fills"]
    session_gross = Counter()
    last = ""
    allowed = set(days)
    for row in fills:
        day = row["day"]
        if day not in allowed or day < last:
            raise ValueError(f"Unordered or out-of-range fill: {name}/{day}")
        last = day
        for key in ("code", "sleeve", "shares", "price", "gross_cents", "cash_cents",
                    "dividend_tax_cents", "transfer_fee_cents"):
            if type(row[key]) is not int or row[key] < 0:
                raise ValueError(f"Invalid fill integer: {name}/{day}/{key}")
        if (type(row["sell"]) is not bool or type(row["settlement"]) is not bool
                or row["shares"] < 1 or (not row["settlement"] and row["price"] < 1)):
            raise ValueError(f"Invalid fill side, quantity or price: {name}/{day}")
        session_gross[day] += row["gross_cents"]
    if list(book["daily_gross"]) != [session_gross[day] for day in days]:
        raise ValueError(f"Signed day gross does not agree with its fills: {name}")
    return ledger_identity(book)


def validate_mother(files, days, codes):
    from research.v2.inputs import weeks_from_dates
    from research.v2.unified_book import STOCK

    inside = calendar_check(days)
    dates = [date.fromisoformat(day) for day in days]
    weekly = {day for day, week in zip(days, weeks_from_dates(dates), strict=True)
              if week and day >= days[WARMUP_SESSIONS - 1]}
    market_codes = set(codes)
    for key, required in (("trend_signals", weekly), ("trend_ma60", set(inside))):
        if key not in files:
            continue
        if set(files[key]) != required:
            raise ValueError(f"{key} does not cover its registered signal clock")
        for day, signals in files[key].items():
            if (not isinstance(signals, list) or len(signals) != len(set(signals))
                    or any(security(code) not in market_codes for code in signals)):
                raise ValueError(f"Invalid or duplicate code in {key}: {day}")
    if "frozen_entries" not in files:
        return
    registered = set(inside)
    previous_day = ""
    fills = files.get("C2_signed_MA60", {}).get("fills")
    buys = Counter()
    if fills is not None:
        for fill in fills:
            if not fill["sell"] and fill["sleeve"] == STOCK:
                if not 0 <= fill["code"] < len(codes):
                    raise ValueError("C2 ledger uses a stock outside the signed market axis")
                buys[fill["day"], codes[fill["code"]], fill["shares"], fill["price"]] += 1
    entries = files["frozen_entries"]
    if not entries:
        raise ValueError("Signed C2 handoff contains no actual initial fills")
    rounds = set()
    for row in entries:
        day, code, shares, price = (row[k] for k in ("day", "code", "shares", "price"))
        if (day not in registered or day < previous_day or security(code) not in market_codes
                or type(shares) is not int or type(price) is not int or shares <= 0 or price <= 0):
            raise ValueError(f"Invalid C2 frozen entry: {day}/{code}")
        if (day, code) in rounds:
            raise ValueError(f"Duplicate C2 initial opening fill: {day}/{code}")
        rounds.add((day, code))
        previous_day = day
        if fills is not None:
            tag = day, code, shares, price
            if buys[tag] <= 0:
                raise ValueError(f"C2 entry absent from signed initial fills: {day}/{code}")
            buys[tag] -= 1
