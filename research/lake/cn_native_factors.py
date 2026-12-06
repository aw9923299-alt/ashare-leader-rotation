"""Resumable native announcement tapes and strictly previous-date PIT features."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from math import isfinite
from pathlib import Path
import re

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from research.lake.build import CN300_MANIFEST, STOCK_ARRAYS, as_date, read_panel
from research.lake.offline import digest, dump, load
from research.lake.phase21_storage import atomic_parquet, day, open_catalog, parquet_view, watermark
from research.lake.schemas import D, F, S, schema

CODE = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
QUARTER = re.compile(r"[12][0-9]{3}Q[1-4]")
SOURCE_QUARTER = re.compile(r"[12][0-9]{3}Q[1-9]")
START, END = date(2015, 10, 1), date(2026, 12, 3)
HOLDERS = "stk_holdertrade"
CONSENSUS = "report_rc"
NATIVE = Path("cn_equity/native")
REPORT_PAGE = 5000
REPORT_PROVIDER_CAP = 3000
REPORT_MAX_PAGES = 20
REPORT_PEAK_VERSION = 3
REPORT_NORMALIZATION_VERSION = 1
CONSENSUS_LOOKBACK_DAYS = 120
SIGNAL_UNIVERSE = NATIVE / "signal_universe.parquet"
SIGNAL_UNIVERSE_VERSION = 2


@dataclass(frozen=True)
class Source:
    date_field: str
    days: int
    fields: tuple
    arrow: pa.Schema


SOURCES = {
    HOLDERS: Source("ann_date", 30,
                    tuple("ts_code ann_date holder_name holder_type in_de change_vol change_ratio after_share".split()),
                    schema((S, "ts_code holder_key holder_type in_de"), (D, "ann_date"),
                           (F, "change_vol change_ratio after_share"))),
    CONSENSUS: Source("report_date", 7, tuple("ts_code report_date org_name quarter eps".split()),
                      schema((S, "ts_code org_name quarter"), (D, "report_date"), (F, "eps"))),
}


class NativeAdmissionError(ValueError):
    def __init__(self, reason, **evidence):
        super().__init__(reason)
        self.diagnostic = dict(reason=reason, **evidence)


class PaginationUnsupported(ValueError):
    """Offset pagination could not establish complete coverage."""


def date_windows(start, end, size):
    while start <= end:
        stop = min(start + timedelta(days=size-1), end)
        yield start, stop
        start = stop + timedelta(days=1)


def needs_split(dataset, count, first, start):
    if dataset == HOLDERS:
        return count >= 2900
    # The shadow gateway has returned 5,000 rows. Exactly 3,000 may also be
    # the official endpoint's capacity, even with a row on the first day.
    return (count >= 4800 or count == REPORT_PROVIDER_CAP
            or (count >= REPORT_PROVIDER_CAP and first > start + timedelta(days=1)))


def optional_number(value):
    if value is None or not str(value).strip():
        return None
    number = float(value)
    if not isfinite(number):
        raise ValueError("Nonfinite provider number")
    return number


def normalize_row(dataset, raw, stamped):
    code = str(raw["ts_code"]).strip().upper()
    if not CODE.fullmatch(code):
        raise ValueError("Unexpected security identifier")
    if dataset == HOLDERS:
        holder = " ".join(str(raw["holder_name"] or "").split())
        direction = str(raw["in_de"]).upper()
        role = str(raw["holder_type"] or "").upper()
        if direction not in ("IN", "DE") or not holder or role not in ("C", "P", "G"):
            raise ValueError("Missing holder identity, type or direction")
        key = hashlib.sha256((code + "|" + holder).encode()).hexdigest()
        vol, ratio, after = (optional_number(raw[name]) for name in ("change_vol", "change_ratio", "after_share"))
        limit = 1000 if direction == "IN" else 100
        if vol is None or vol < 0 or (ratio is not None and not 0 <= ratio <= limit) or (after is not None and after < 0):
            raise ValueError("Invalid holding change")
        return dict(ts_code=code, ann_date=stamped, holder_key=key, holder_type=role, in_de=direction,
                    change_vol=vol, change_ratio=ratio / 100 if ratio is not None else None, after_share=after)
    org = " ".join(str(raw["org_name"] or "").split()).casefold()
    quarter = str(raw["quarter"] or "").strip().upper()
    eps = optional_number(raw["eps"])
    # Preserve the provider's numbered periods as source evidence. The
    # consensus view below only admits a standard annual reporting period.
    if not org or (quarter and not SOURCE_QUARTER.fullmatch(quarter)) or (not quarter and eps is not None):
        raise ValueError("Invalid institution or fiscal quarter")
    return dict(ts_code=code, report_date=stamped, org_name=org, quarter=quarter or None, eps=eps)


def numeric_excerpt(raw, dataset):
    numbers = ("change_vol", "change_ratio", "after_share") if dataset == HOLDERS else ("eps",)
    result = {}
    for key in numbers:
        try:
            result[key] = optional_number(raw.get(key))
        except (ValueError, TypeError):
            result[key] = "invalid_number"
    return result


def checked_dates(raw, field, left, right):
    bounds = dict(start_date=left.isoformat(), end_date=right.isoformat())
    try:
        stamps = [day(r[field]) for r in raw]
    except (KeyError, TypeError, ValueError):
        raise NativeAdmissionError("invalid_source_date", rows=len(raw), **bounds) from None
    if any(not left <= stamp <= right for stamp in stamps):
        raise NativeAdmissionError("provider_ignored_date_window", rows=len(raw), **bounds)
    return stamps


def checked_rows(dataset, raw, stamps, bounds):
    rows = []
    for item, stamp in zip(raw, stamps, strict=True):
        try:
            rows.append(normalize_row(dataset, item, stamp))
        except (KeyError, ValueError, TypeError):
            security = str(item.get("ts_code", "")).upper()
            raise NativeAdmissionError("invalid_native_row", date=stamp.isoformat(),
                                       ts_code=security if CODE.fullmatch(security) else None,
                                       null_fields=[key for key in SOURCES[dataset].fields if item.get(key) is None],
                                       numeric_sample=numeric_excerpt(item, dataset), rows=len(raw), **bounds) from None
    return rows


def report_key(row):
    return tuple(row[key] for key in ("ts_code", "report_date", "org_name", "quarter", "eps"))


def unique_reports(rows):
    return {report_key(row): row for row in rows}


def report_row_counts(rows):
    return dict(rows=len(rows), non_forecast_rows=sum(row["quarter"] is None for row in rows),
                nonstandard_quarter_rows=sum(bool(row["quarter"]) and not QUARTER.fullmatch(row["quarter"])
                                             for row in rows))


def peak_report_rows(root, base, stamp, fetch, *, resume, audit, initial):
    fields = SOURCES[CONSENSUS].fields
    date_key = stamp.strftime("%Y%m%d")
    bounds = dict(start_date=stamp.isoformat(), end_date=stamp.isoformat())
    params = dict(start_date=date_key, end_date=date_key)

    def normalized(raw):
        return checked_rows(CONSENSUS, raw, checked_dates(raw, "report_date", stamp, stamp), bounds)

    if initial is None:
        initial = fetch(CONSENSUS, params, fields)
    if not initial:
        raise NativeAdmissionError("peak_probe_empty", **bounds)
    observed = set(unique_reports(normalized(initial)))
    merged = {}
    offset = 0
    full_page = False

    def confirm_boundary(expected):
        # An overlap can expose a skipped row even when the next large page is empty.
        raw = fetch(CONSENSUS, params | dict(limit=2, offset=offset - 1), fields)
        keys = [report_key(row) for row in normalized(raw)]
        observed.update(keys)
        if keys != expected:
            raise PaginationUnsupported

    try:
        for _ in range(REPORT_MAX_PAGES):
            raw = fetch(CONSENSUS, params | dict(limit=REPORT_PAGE, offset=offset), fields)
            if not raw:
                if offset < len(initial) or not observed.issubset(merged):
                    raise PaginationUnsupported
                confirm_boundary([last_key])
                if offset == len(initial) == REPORT_PROVIDER_CAP:
                    # A day ending exactly at the provider cap is ambiguous on this route.
                    raise PaginationUnsupported
                return list(merged.values()), "offset_paginated"
            if len(raw) > REPORT_PAGE:
                raise PaginationUnsupported
            rows = normalized(raw)
            page = unique_reports(rows)
            if not page.keys() - merged.keys():
                raise PaginationUnsupported
            merged.update(page)
            if full_page:
                confirm_boundary([last_key, report_key(rows[0])])
            last_key = report_key(rows[-1])
            full_page = len(raw) in (REPORT_PROVIDER_CAP, REPORT_PAGE)
            # The upstream cap can be lower than the requested limit.
            offset += len(raw)
        raise PaginationUnsupported
    except PaginationUnsupported:
        roster = peak_members(root, stamp)
        required = {symbol: set() for symbol in roster}
        for key in observed.union(merged):
            if key[0] in required:
                required[key[0]].add(key)
        local = base / "checkpoints" / "peak_day" / date_key
        merged = {}

        def checked_symbol(raw, symbol):
            if needs_split(CONSENSUS, len(raw), stamp, stamp):
                raise NativeAdmissionError("peak_symbol_saturated", ts_code=symbol, rows=len(raw), **bounds)
            rows = normalized(raw)
            if any(row["ts_code"] != symbol for row in rows):
                raise NativeAdmissionError("provider_ignored_peak_symbol", ts_code=symbol, rows=len(raw), **bounds)
            return unique_reports(rows)

        for symbol in roster:
            file = local / f"{symbol}.json"
            if resume and file.is_file():
                cached = load(file)
                if cached["date"] != stamp.isoformat() or cached["symbol"] != symbol:
                    raise NativeAdmissionError("peak_symbol_checkpoint_identity_mismatch", ts_code=symbol, **bounds)
                rows = checked_symbol(cached["rows"], symbol)
                if required[symbol].issubset(rows):
                    audit["reused_peak_symbols"] += 1
                    merged.update(rows)
                    continue
            raw = fetch(CONSENSUS, params | {"ts_code": symbol}, fields)
            rows = checked_symbol(raw, symbol)
            if missing := required[symbol].difference(rows):
                raise NativeAdmissionError("peak_symbol_missing_observed_reports", ts_code=symbol,
                                           missing_rows=len(missing), rows=len(raw), **bounds)
            dump(file, dict(date=stamp.isoformat(), symbol=symbol, rows=raw))
            merged.update(rows)
        return list(merged.values()), "pit300_symbol_fallback"


def report_peak_current(root, receipt):
    if receipt.get("report_peak_version") != REPORT_PEAK_VERSION:
        return False
    if receipt["peak_mode"] == "offset_paginated":
        return True
    path = root / SIGNAL_UNIVERSE
    return (receipt["peak_mode"] == "pit300_symbol_fallback" and path.is_file()
            and receipt.get("signal_universe_sha256") == digest(path))


HOLDER_RECONCILIATIONS = Path(__file__).resolve().parents[2] / "data/verified/phase25_holdertrade_reconciliations.json"
HOLDER_NUMBERS = ("change_vol", "change_ratio", "after_share")
HOLDER_CASE_METRICS = ("excluded_holder_cases", "corrected_holder_cases")


def holder_case_digest(case):
    return hashlib.sha256(json.dumps(case, ensure_ascii=False, sort_keys=True,
                                      separators=(",", ":")).encode()).hexdigest()


def verify_holder_evidence(root, case_id, case):
    folder = root / "evidence/holdertrade" / case_id
    for source in case["official_disclosures"]:
        file = folder / source["file"]
        if not file.is_file() or digest(file) != source["sha256"]:
            raise NativeAdmissionError("holder_exclusion_evidence_missing_or_changed", case=case_id,
                                       source_url=source["url"])


def verify_holder_reconciliation(root, receipt, cases):
    groups = {key: receipt[key] for key in HOLDER_CASE_METRICS if receipt.get(key)}
    matched = {case_id for counts in groups.values() for case_id in counts}
    if not matched:
        return groups
    expected = {case_id: holder_case_digest(cases[case_id]) for case_id in matched}
    if receipt.get("holder_reconciliation_sha256") != expected:
        raise NativeAdmissionError("holder_reconciliation_changed", **receipt.get("bounds", {}))
    for case_id in matched:
        verify_holder_evidence(root, case_id, cases[case_id])
    return groups


def reconcile_holder_rows(root, raw, stamps, cases):
    kept, dates, groups = [], [], {}
    for row, stamp in zip(raw, stamps, strict=True):
        for case_id, case in cases.items():
            expected = case["provider_row"]
            if row.get("ts_code") != expected["ts_code"] or stamp != day(expected["ann_date"]):
                continue
            try:
                same = all((optional_number(row[key]) == expected[key] if key in HOLDER_NUMBERS
                            else str(row[key]) == expected[key]) for key in expected if key != "ann_date")
            except (KeyError, ValueError, TypeError):
                same = False
            if same:
                verify_holder_evidence(root, case_id, case)
                if changes := case.get("corrected_fields"):
                    if not changes.keys() <= set(HOLDER_NUMBERS):
                        raise NativeAdmissionError("unsupported_holder_correction", case=case_id)
                    kept.append(row | changes)
                    dates.append(stamp)
                    metric = "corrected_holder_cases"
                else:
                    metric = "excluded_holder_cases"
                amounts = groups.setdefault(metric, {})
                amounts[case_id] = amounts.get(case_id, 0) + 1
                break
        else:
            kept.append(row)
            dates.append(stamp)
    return kept, dates, groups


def collect_windows(root, dataset, start, end, fetch, *, resume, audit):
    spec = SOURCES[dataset]
    base = root / NATIVE / dataset
    cases = load(HOLDER_RECONCILIATIONS) if dataset == HOLDERS else {}
    count = 0
    earliest, latest = None, None
    receipts = []

    def collect(left, right):
        nonlocal count, earliest, latest
        bounds = dict(start_date=left.isoformat(), end_date=right.isoformat())
        key = f"{left:%Y%m%d}_{right:%Y%m%d}"
        receipt_path = base / "checkpoints" / f"{key}.json"
        output = base / "slices" / f"{key}.parquet"
        audit["pending_slice"] = bounds
        receipt = raw = None
        stale_peak = False
        if resume and receipt_path.is_file():
            receipt = load(receipt_path)
            if receipt["dataset"] != dataset or receipt["bounds"] != bounds:
                raise NativeAdmissionError("checkpoint_identity_mismatch", **bounds)
            if dataset == CONSENSUS and receipt.get("peak_mode") and not report_peak_current(root, receipt):
                stale_peak = True
                receipt = None
        if receipt is not None:
            audit["reused_slices"] += 1
        else:
            params = dict(start_date=f"{left:%Y%m%d}", end_date=f"{right:%Y%m%d}")
            raw = fetch(dataset, params, spec.fields)
            stamps = checked_dates(raw, spec.date_field, left, right)
            first = min(stamps) if stamps else None
            last = max(stamps) if stamps else None
            split = stale_peak or needs_split(dataset, len(raw), first, left)
            receipt = dict(dataset=dataset, bounds=bounds, raw_rows=len(raw), status="split" if split else "accepted",
                           first=first.isoformat() if first else None, last=last.isoformat() if last else None,
                           captured_at_utc=datetime.now(timezone.utc).isoformat())
            if not split:
                if dataset == HOLDERS:
                    raw, stamps, groups = reconcile_holder_rows(root, raw, stamps, cases)
                    if groups:
                        first, last = (min(stamps), max(stamps)) if stamps else (None, None)
                        receipt.update(**groups, rows=len(raw),
                                       first=first.isoformat() if first else None,
                                       last=last.isoformat() if last else None,
                                       holder_reconciliation_sha256={
                                           case_id: holder_case_digest(cases[case_id])
                                           for counts in groups.values() for case_id in counts})
                rows = checked_rows(dataset, raw, stamps, bounds)
                if dataset == CONSENSUS:
                    rows = list(unique_reports(rows).values())
                    receipt.update(normalization_version=REPORT_NORMALIZATION_VERSION, **report_row_counts(rows))
                atomic_parquet(output, pa.Table.from_pylist(rows, schema=spec.arrow))
                receipt["sha256"] = digest(output)
            dump(receipt_path, receipt)
        if receipt["status"] == "split":
            audit["split_slices"] += 1
            if left < right:
                stop = left + timedelta(days=((right-left).days-1)//2)
                collect(left, stop)
                collect(stop + timedelta(days=1), right)
                return
            if dataset != CONSENSUS:
                audit["saturated_terminal_slices"] += 1
                raise NativeAdmissionError("terminal_slice_saturated", rows=receipt["raw_rows"], **bounds)
            try:
                rows, mode = peak_report_rows(root, base, left, fetch, resume=resume, audit=audit,
                                              initial=raw)
            except (OSError, ValueError, KeyError):
                audit["saturated_terminal_slices"] += 1
                raise
            atomic_parquet(output, pa.Table.from_pylist(rows, schema=spec.arrow))
            volume = len(rows)
            receipt.update(status="accepted", peak_mode=mode, report_peak_version=REPORT_PEAK_VERSION,
                           trigger_rows=receipt["raw_rows"],
                           normalization_version=REPORT_NORMALIZATION_VERSION, **report_row_counts(rows),
                           sha256=digest(output), first=left.isoformat() if volume else None,
                           last=left.isoformat() if volume else None)
            if mode == "pit300_symbol_fallback":
                receipt["signal_universe_sha256"] = digest(root / SIGNAL_UNIVERSE)
            dump(receipt_path, receipt)
        if not output.is_file() or digest(output) != receipt["sha256"]:
            raise NativeAdmissionError("checkpoint_partition_digest_mismatch", **bounds)
        if dataset == CONSENSUS and receipt.get("normalization_version") != REPORT_NORMALIZATION_VERSION:
            old_rows = pq.ParquetFile(output).read().to_pylist()
            rows = list(unique_reports(old_rows).values())
            if len(old_rows) != len(rows):
                atomic_parquet(output, pa.Table.from_pylist(rows, schema=spec.arrow))
            receipt.update(normalization_version=REPORT_NORMALIZATION_VERSION, sha256=digest(output),
                           **report_row_counts(rows))
            dump(receipt_path, receipt)
            audit["normalized_legacy_slices"] += 1
        admitted = receipt.get("rows", receipt["raw_rows"])
        count += admitted
        audit["completed_leaf_slices"] += 1
        entry = dict(key=key, sha256=receipt["sha256"], rows=admitted)
        if dataset == CONSENSUS:
            entry["normalization_version"] = receipt["normalization_version"]
            for metric in ("non_forecast_rows", "nonstandard_quarter_rows"):
                entry[metric] = receipt.get(metric, 0)
                audit[metric] += entry[metric]
        if groups := verify_holder_reconciliation(root, receipt, cases):
            entry.update(**groups, holder_reconciliation_sha256=receipt["holder_reconciliation_sha256"])
            for metric, counts in groups.items():
                recorded = audit.setdefault(metric, {})
                for case_id, amount in counts.items():
                    recorded[case_id] = recorded.get(case_id, 0) + amount
        if mode := receipt.get("peak_mode"):
            audit["peak_days_handled"][left.isoformat()] = mode
            entry.update({field: receipt[field] for field in ("peak_mode", "report_peak_version",
                          "signal_universe_sha256") if field in receipt})
        receipts.append(entry)
        if receipt["first"]:
            earliest = min(earliest or receipt["first"], receipt["first"])
            latest = max(latest or receipt["last"], receipt["last"])

    audit.update(reused_slices=0, completed_leaf_slices=0, split_slices=0, saturated_terminal_slices=0,
                 peak_days_handled={}, reused_peak_symbols=0, normalized_legacy_slices=0, non_forecast_rows=0, nonstandard_quarter_rows=0)
    for left, right in date_windows(start, end, spec.days):
        collect(left, right)
    if not count:
        raise NativeAdmissionError("empty_native_history")
    provenance = dict(start=start.isoformat(), requested_through=end.isoformat(), first=earliest, last=latest,
                      rows=count, partitions=receipts, **{k:v for k,v in audit.items() if k != "pending_slice"})
    dump(base / "coverage.json", provenance)
    audit.pop("pending_slice")
    return provenance


def signal_universe_current(root, source):
    path = root / SIGNAL_UNIVERSE
    file = path.with_suffix(".json")
    if not file.is_file():
        return False
    receipt = load(file)
    if receipt["input_manifest_sha256"] != digest(source / CN300_MANIFEST):
        raise ValueError("Native signal universe differs from its signed PIT300 input")
    if "version" not in receipt:
        # Legacy files could encode compact YYYYMMDD strings as years.
        return False
    if receipt["version"] != SIGNAL_UNIVERSE_VERSION or receipt["sha256"] != digest(path):
        raise ValueError("Native signal universe version or digest differs")
    return True


def materialize_signal_universe(root, source):
    if signal_universe_current(root, source):
        return
    path = root / SIGNAL_UNIVERSE
    panel = read_panel(source / STOCK_ARRAYS["PIT300"])
    no_star = np.array([not str(c).startswith(("688","689")) for c in panel["codes"]])
    dates = np.array([as_date(d) for d in panel["dates"]], dtype="datetime64[D]")
    i, c = np.nonzero(panel["is_csi300_pit"] & panel["is_open"] & no_star)
    atomic_parquet(path, pa.table({"trade_date": pa.array(dates[i], type=D),
                                  "ts_code": pa.array(panel["codes"][c], type=S)}))
    dump(path.with_suffix(".json"), dict(version=SIGNAL_UNIVERSE_VERSION,
                                       input_manifest_sha256=digest(source / CN300_MANIFEST), sha256=digest(path)))


def peak_members(root, stamp):
    # Use the same signal rows and date bounds as the consensus PIT join.
    through = stamp + timedelta(days=CONSENSUS_LOOKBACK_DAYS)
    lookup = pq.read_table(root / SIGNAL_UNIVERSE, columns=["ts_code"],
                           filters=[("trade_date", ">", stamp), ("trade_date", "<=", through)])
    if not lookup.num_rows:
        raise NativeAdmissionError("peak_day_outside_signed_membership", date=stamp.isoformat())
    return sorted(set(lookup["ts_code"].to_pylist()))


def register_native(conn, root, *, signal_days=None):
    signal_view = "v_cn_native_signal_universe" if signal_days is None else "v_cn_native_all_signal_rows"
    parquet_view(conn, signal_view, root, SIGNAL_UNIVERSE.as_posix(),
                 (("trade_date", "DATE"), ("ts_code", "VARCHAR")))
    if signal_days is not None:
        # The PIT aggregations partition by signal day. Restrict that side
        # before the lookback joins while keeping the full announcement tape.
        conn.execute("CREATE TEMP TABLE phase25_signal_dates AS SELECT DISTINCT unnest(?::DATE[]) AS trade_date",
                     [list(signal_days)])
        conn.execute("""
            CREATE OR REPLACE VIEW v_cn_native_signal_universe AS
            SELECT u.* FROM v_cn_native_all_signal_rows u JOIN phase25_signal_dates USING (trade_date)
        """)
    for dataset, spec in SOURCES.items():
        parquet_view(conn, f"v_cn_native_{dataset}", root, (NATIVE/dataset/"slices/*.parquet").as_posix(),
                     tuple((f.name, {S:"VARCHAR", D:"DATE", F:"DOUBLE"}[f.type]) for f in spec.arrow))
    conn.execute(f"""
        CREATE OR REPLACE VIEW v_cn_pit_holdertrade_90d AS
        WITH totals AS (
        SELECT u.trade_date, u.ts_code,
            coalesce(sum(h.change_ratio) FILTER (WHERE h.in_de='DE'),0) AS de_ratio_90d,
            coalesce(sum(h.change_ratio) FILTER (WHERE h.in_de='IN'),0) AS in_ratio_raw,
            count(h.ann_date) FILTER (WHERE h.in_de='DE') AS de_events_90d
        FROM v_cn_native_signal_universe u LEFT JOIN (SELECT DISTINCT * FROM v_cn_native_stk_holdertrade) h
          ON u.ts_code=h.ts_code AND h.ann_date < u.trade_date AND h.ann_date >= u.trade_date - INTERVAL 90 DAY
        GROUP BY u.trade_date, u.ts_code
        )
        SELECT trade_date,ts_code,de_ratio_90d,
               least(.20,greatest(-.20,in_ratio_raw)) AS in_ratio_90d,
               least(.20,greatest(-.20,in_ratio_raw-de_ratio_90d)) AS net_insider_90d,
               de_events_90d FROM totals;

        CREATE OR REPLACE VIEW v_cn_pit_consensus_60d AS
        WITH reporting AS (
            SELECT ts_code, report_date, org_name, cast(left(quarter,4) AS INTEGER) AS fy,
                   median(DISTINCT eps) AS eps
            FROM v_cn_native_report_rc WHERE regexp_full_match(quarter, '[12][0-9][0-9][0-9]Q4') AND eps IS NOT NULL
            GROUP BY ALL
        ), eligible AS (
            SELECT u.trade_date,u.ts_code,r.report_date,r.org_name,r.fy,r.eps,
                   r.report_date >= u.trade_date - INTERVAL 60 DAY AS recent,
                   row_number() OVER (PARTITION BY u.trade_date,u.ts_code,r.fy,r.org_name
                                      ORDER BY r.report_date DESC) AS position90
            FROM v_cn_native_signal_universe u JOIN reporting r ON u.ts_code=r.ts_code
                AND r.report_date < u.trade_date AND r.report_date >= u.trade_date - INTERVAL {CONSENSUS_LOOKBACK_DAYS} DAY
                AND (r.fy=year(u.trade_date) OR (month(u.trade_date)>=11 AND r.fy=year(u.trade_date)+1))
        ), institutions AS (
            SELECT trade_date,ts_code,fy,org_name,
                   arg_max(eps,report_date) FILTER (WHERE recent) AS present,
                   arg_max(eps,report_date) FILTER (WHERE NOT recent) AS past
            FROM eligible GROUP BY ALL
        ), by_fy AS (
            SELECT trade_date,ts_code,fy, (avg(present)-avg(past))/nullif(abs(avg(past)),0) AS revision
            FROM institutions GROUP BY trade_date,ts_code,fy HAVING count(present)>=2 AND count(past)>=2
        ), revisions AS (
            SELECT trade_date,ts_code,avg(revision) AS revision FROM by_fy GROUP BY ALL
        ), upgrades_org AS (
            SELECT trade_date,ts_code,org_name,fy,
                   max(eps) FILTER (WHERE position90=1) AS eps_new,
                   max(eps) FILTER (WHERE position90=2) AS eps_old
            FROM eligible WHERE report_date >= trade_date - INTERVAL 90 DAY GROUP BY ALL
        ), org_flags AS (
            SELECT trade_date,ts_code,org_name,
                   avg(cast(eps_new > eps_old AS DOUBLE)) FILTER (WHERE eps_old IS NOT NULL) AS upgraded
            FROM upgrades_org GROUP BY ALL
        ), upgrades AS (
            SELECT trade_date,ts_code,avg(upgraded) AS upgrade_ratio_90d,count(*) AS analyst_cov_90d
            FROM org_flags GROUP BY trade_date,ts_code
        ), panel AS (
            SELECT u.trade_date,u.ts_code,r.revision,g.upgrade_ratio_90d,coalesce(g.analyst_cov_90d,0) AS analyst_cov_90d,
                   quantile_cont(r.revision,.01) OVER (PARTITION BY u.trade_date) AS lo,
                   quantile_cont(r.revision,.99) OVER (PARTITION BY u.trade_date) AS hi
            FROM v_cn_native_signal_universe u LEFT JOIN revisions r USING (trade_date,ts_code)
                LEFT JOIN upgrades g USING (trade_date,ts_code)
        )
        SELECT trade_date,ts_code,CASE WHEN revision IS NOT NULL THEN least(hi,greatest(lo,revision)) END AS eps_rev_60d,
               upgrade_ratio_90d,analyst_cov_90d FROM panel;
    """)


def synchronize_native(root, dataset, start, end, fetch, *, resume, audit):
    if dataset not in SOURCES or start > end:
        raise ValueError("Invalid native data request")
    result = collect_windows(root, dataset, start, end, fetch, resume=resume, audit=audit)
    with open_catalog(root) as db:
        register_native(db, root)
        watermark(db, f"cn_equity/{dataset}", date.fromisoformat(result["last"]), status="ok", rows=result["rows"],
                  first=result["first"], requested_through=result["requested_through"],
                  saturated_terminal_slices=result["saturated_terminal_slices"],
                  peak_days_handled=result["peak_days_handled"])
    return result
