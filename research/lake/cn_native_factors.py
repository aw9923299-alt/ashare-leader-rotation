"""Resumable native announcement tapes and strictly previous-date PIT features."""

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
import hashlib
from math import isfinite
from pathlib import Path
import re

import numpy as np
import pyarrow as pa

from research.lake.build import CN300_MANIFEST, STOCK_ARRAYS, read_panel
from research.lake.offline import digest, dump, load
from research.lake.phase21_storage import atomic_parquet, day, open_catalog, parquet_view, watermark
from research.lake.schemas import D, F, S, schema

CODE = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
QUARTER = re.compile(r"([12][0-9]{3})Q([1-4])")
START, END = date(2015, 10, 1), date(2026, 12, 3)
HOLDERS = "stk_holdertrade"
CONSENSUS = "report_rc"
NATIVE = Path("cn_equity/native")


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
    return count >= 4800 or count == 3000 or (count >= 3000 and first > start + timedelta(days=1))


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
        if vol is None or (ratio is not None and abs(ratio) > 100) or (after is not None and after < 0):
            raise ValueError("Invalid holding change")
        return dict(ts_code=code, ann_date=stamped, holder_key=key, holder_type=role, in_de=direction,
                    change_vol=abs(vol), change_ratio=abs(ratio) / 100 if ratio is not None else None, after_share=after)
    org = " ".join(str(raw["org_name"] or "").split()).casefold()
    quarter = str(raw["quarter"]).strip().upper()
    if not org or not QUARTER.fullmatch(quarter):
        raise ValueError("Invalid institution or fiscal quarter")
    return dict(ts_code=code, report_date=stamped, org_name=org, quarter=quarter, eps=optional_number(raw["eps"]))


def numeric_excerpt(raw, dataset):
    numbers = ("change_vol", "change_ratio", "after_share") if dataset == HOLDERS else ("eps",)
    result = {}
    for key in numbers:
        try:
            result[key] = optional_number(raw.get(key))
        except (ValueError, TypeError):
            result[key] = "invalid_number"
    return result


def collect_windows(root, dataset, start, end, fetch, *, resume, audit):
    spec = SOURCES[dataset]
    base = root / NATIVE / dataset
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
        if resume and receipt_path.is_file():
            receipt = load(receipt_path)
            if receipt["dataset"] != dataset or receipt["bounds"] != bounds:
                raise NativeAdmissionError("checkpoint_identity_mismatch", **bounds)
            audit["reused_slices"] += 1
        else:
            params = dict(start_date=f"{left:%Y%m%d}", end_date=f"{right:%Y%m%d}")
            raw = fetch(dataset, params, spec.fields)
            try:
                stamps = [day(r[spec.date_field]) for r in raw]
            except (KeyError, TypeError, ValueError):
                raise NativeAdmissionError("invalid_source_date", rows=len(raw), **bounds) from None
            if any(not left <= stamp <= right for stamp in stamps):
                raise NativeAdmissionError("provider_ignored_date_window", rows=len(raw), **bounds)
            first = min(stamps) if stamps else None
            last = max(stamps) if stamps else None
            split = needs_split(dataset, len(raw), first, left)
            receipt = dict(dataset=dataset, bounds=bounds, raw_rows=len(raw), status="split" if split else "accepted",
                           first=first.isoformat() if first else None, last=last.isoformat() if last else None,
                           captured_at_utc=datetime.now(timezone.utc).isoformat())
            if not split:
                rows = []
                for item, stamp in zip(raw, stamps, strict=True):
                    try:
                        rows.append(normalize_row(dataset, item, stamp))
                    except (KeyError, ValueError, TypeError):
                        security = str(item.get("ts_code", "")).upper()
                        raise NativeAdmissionError("invalid_native_row", date=stamp.isoformat(),
                                                   ts_code=security if CODE.fullmatch(security) else None,
                                                   null_fields=[key for key in spec.fields if item.get(key) is None],
                                                   numeric_sample=numeric_excerpt(item, dataset),
                                                   rows=len(raw), **bounds) from None
                atomic_parquet(output, pa.Table.from_pylist(rows, schema=spec.arrow))
                receipt["sha256"] = digest(output)
            dump(receipt_path, receipt)
        if receipt["status"] == "split":
            audit["split_slices"] += 1
            if left == right:
                audit["saturated_terminal_slices"] += 1
                raise NativeAdmissionError("terminal_slice_saturated", rows=receipt["raw_rows"], **bounds)
            stop = left + timedelta(days=((right-left).days-1)//2)
            collect(left, stop)
            collect(stop + timedelta(days=1), right)
            return
        if not output.is_file() or digest(output) != receipt["sha256"]:
            raise NativeAdmissionError("checkpoint_partition_digest_mismatch", **bounds)
        count += receipt["raw_rows"]
        audit["completed_leaf_slices"] += 1
        receipts.append(dict(key=key, sha256=receipt["sha256"], rows=receipt["raw_rows"]))
        if receipt["first"]:
            earliest = min(earliest or receipt["first"], receipt["first"])
            latest = max(latest or receipt["last"], receipt["last"])

    audit.update(reused_slices=0, completed_leaf_slices=0, split_slices=0, saturated_terminal_slices=0)
    for left, right in date_windows(start, end, spec.days):
        collect(left, right)
    if not count:
        raise NativeAdmissionError("empty_native_history")
    provenance = dict(start=start.isoformat(), requested_through=end.isoformat(), first=earliest, last=latest,
                      rows=count, partitions=receipts, **{k:v for k,v in audit.items() if k != "pending_slice"})
    dump(base / "coverage.json", provenance)
    audit.pop("pending_slice")
    return provenance


def materialize_signal_universe(root, source):
    path = root / NATIVE / "signal_universe.parquet"
    receipt = path.with_suffix(".json")
    manifest = digest(source / CN300_MANIFEST)
    if receipt.is_file():
        if load(receipt) != {"input_manifest_sha256": manifest, "sha256": digest(path)}:
            raise ValueError("Native signal universe differs from its signed PIT300 input")
        return
    panel = read_panel(source / STOCK_ARRAYS["PIT300"])
    no_star = np.array([not str(c).startswith(("688","689")) for c in panel["codes"]])
    i, c = np.nonzero(panel["is_csi300_pit"] & panel["is_open"] & no_star)
    dates = np.asarray(panel["dates"], dtype="datetime64[D]")
    atomic_parquet(path, pa.table({"trade_date": pa.array(dates[i], type=D),
                                   "ts_code": pa.array(panel["codes"][c], type=S)}))
    dump(receipt, dict(input_manifest_sha256=manifest, sha256=digest(path)))


def register_native(conn, root):
    parquet_view(conn, "v_cn_native_signal_universe", root, (NATIVE/"signal_universe.parquet").as_posix(),
                 (("trade_date", "DATE"), ("ts_code", "VARCHAR")))
    for dataset, spec in SOURCES.items():
        parquet_view(conn, f"v_cn_native_{dataset}", root, (NATIVE/dataset/"slices/*.parquet").as_posix(),
                     tuple((f.name, {S:"VARCHAR", D:"DATE", F:"DOUBLE"}[f.type]) for f in spec.arrow))
    conn.execute("""
        CREATE OR REPLACE VIEW v_cn_pit_holdertrade_90d AS
        SELECT u.trade_date, u.ts_code,
            coalesce(sum(h.change_ratio) FILTER (WHERE h.in_de='DE'),0) AS de_ratio_90d,
            coalesce(sum(h.change_ratio) FILTER (WHERE h.in_de='IN'),0) AS in_ratio_90d,
            in_ratio_90d - de_ratio_90d AS net_insider_90d,
            count(h.ann_date) FILTER (WHERE h.in_de='DE') AS de_events_90d
        FROM v_cn_native_signal_universe u LEFT JOIN (SELECT DISTINCT * FROM v_cn_native_stk_holdertrade) h
          ON u.ts_code=h.ts_code AND h.ann_date < u.trade_date AND h.ann_date >= u.trade_date - INTERVAL 90 DAY
        GROUP BY u.trade_date, u.ts_code;

        CREATE OR REPLACE VIEW v_cn_pit_consensus_60d AS
        WITH reporting AS (
            SELECT ts_code, report_date, org_name, cast(left(quarter,4) AS INTEGER) AS fy,
                   median(DISTINCT eps) AS eps
            FROM v_cn_native_report_rc WHERE right(quarter,2)='Q4' AND eps IS NOT NULL
            GROUP BY ALL
        ), eligible AS (
            SELECT u.trade_date,u.ts_code,r.report_date,r.org_name,r.fy,r.eps,
                   r.report_date >= u.trade_date - INTERVAL 60 DAY AS recent,
                   row_number() OVER (PARTITION BY u.trade_date,u.ts_code,r.fy,r.org_name
                                      ORDER BY r.report_date DESC) AS position90
            FROM v_cn_native_signal_universe u JOIN reporting r ON u.ts_code=r.ts_code
                AND r.report_date < u.trade_date AND r.report_date >= u.trade_date - INTERVAL 120 DAY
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
                  saturated_terminal_slices=result["saturated_terminal_slices"])
    return result
