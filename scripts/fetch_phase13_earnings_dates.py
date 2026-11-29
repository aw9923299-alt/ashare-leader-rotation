"""Only Phase 13 stage authorized to contact the market data provider."""

import csv
import gzip
import hashlib
import io
import json
import re
import sys
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from urllib.error import HTTPError
from urllib.request import build_opener

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np

from research.pit.pit_dataset import load_pit_snapshot, writer_lock
from research.v2.audit import digest
from research.v2.phase13_artifacts import DATA, FREEZE, ROOT, read, utc_now, write, write_bytes, write_csv
from tushare_client import NoRedirect, TushareClient, TushareError, source_id

RAW = DATA / "raw/disclosure_date"
COMPILED = DATA / "compiled"
AUDIT = COMPILED / "pit_earnings_audit.json"
TABLE = COMPILED / "pit_earnings_dates.csv"
TRUTH = ROOT / "data/research/600428_earnings_announcements.csv"
FIELDS = ("ts_code", "ann_date", "end_date", "pre_date", "actual_date", "modify_date")
DATES = tuple(f"{year}{q}" for year in range(2014, 2027) for q in ("0331", "0630", "0930", "1231")
              if "20141231" <= f"{year}{q}" <= "20260930")
BUDGET, INTERVAL, LIMIT = 120, 1.15, 3000
FREEZE_DATE = date.fromisoformat(FREEZE)
API = "disclosure_date"


def parse_day(text):
    if not isinstance(text, str) or not re.fullmatch(r"\d{8}|\d{4}-\d{2}-\d{2}", text):
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def clean(rows, allowed):
    pairs, stats = {}, Counter()
    for raw in rows:
        code = raw["ts_code"]
        if code not in allowed:
            continue
        actual, period = parse_day(raw["actual_date"]), parse_day(raw["end_date"])
        if not actual or not period or actual < period:
            stats["missing_or_invalid"] += 1
            continue
        if actual > FREEZE_DATE:
            stats["after_freeze"] += 1
            continue
        key = code, period.isoformat()
        event = dict(raw, end_date=key[1], actual_date=actual.isoformat())
        if key in pairs:
            stats["duplicate_records"] += 1
            if pairs[key]["actual_date"] != event["actual_date"]:
                stats["conflicting_actual_dates"] += 1
        if key not in pairs or event["actual_date"] < pairs[key]["actual_date"]:
            pairs[key] = event
    return pairs, dict(stats)


def coverage(panel, periods, pairs, *, exclude_star=True):
    days = [date.fromisoformat(str(day)).isoformat() for day in panel["dates"]]
    codes = list(map(str, panel["codes"]))
    member = panel["is_csi300_pit"]
    if exclude_star:
        member = member & np.array([not c.startswith(("688", "689")) for c in codes])
    expected, quarters = set(), {}
    for raw in periods:
        period = parse_day(raw)
        if period.year < 2015:
            continue
        lo = period.replace(month=period.month - 2, day=1).isoformat()
        hi = period.isoformat()
        first, end = bisect_left(days, lo), bisect_right(days, hi)
        needed = {(codes[c], hi) for c in np.flatnonzero(member[first:end].any(axis=0))}
        expected.update(needed)
        quarters[hi] = dict(expected=len(needed), matched=len(needed & pairs.keys()))
    matches = len(expected & pairs.keys())
    if not expected:
        raise ValueError("Signed PIT membership did not overlap the requested reporting periods")
    return dict(expected=len(expected), matched=matches, coverage_pct=100 * matches / len(expected),
                pit_stock_count=int(member.any(axis=0).sum()), by_quarter=quarters,
                basis="at least one in-market PIT constituent session during the reporting quarter")


def official_truth(pairs, *, path=TRUTH):
    rows = []
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reports = list(csv.DictReader(stream))
    for row in reports:
        # The repository file contains official full annual reports plus flash reports/forecasts.
        if row["kind"] != "annual":
            continue
        stamp, printed = datetime.fromisoformat(row["published_at"]), date.fromisoformat(row["date"])
        year = re.search(r"(20\d{2})年", row["title"])
        period = f"{int(year[1]) if year else printed.year - 1}-12-31"
        event = pairs.get(("600428.SH", period))
        actual = date.fromisoformat(event["actual_date"]) if event else None
        rows.append(dict(end_date=period, official_published_at=stamp.isoformat(),
                         official_report_date=printed.isoformat(), actual_date=event["actual_date"] if event else None,
                         offset_to_publication_days=(actual - stamp.date()).days if actual else None,
                         offset_to_official_report_days=(actual - printed).days if actual else None,
                         after_close=stamp.hour >= 15))
    offsets = Counter(r["offset_to_publication_days"] for r in rows if r["actual_date"])
    document_offsets = Counter(r["offset_to_official_report_days"] for r in rows if r["actual_date"])
    matched = sum(offsets.values())
    return dict(official_periods=len(rows), matched_periods=matched, rows=rows,
                publication_day_exact_pct=100 * offsets[0] / matched if matched else None,
                official_report_day_exact_pct=100 * document_offsets[0] / matched if matched else None,
                offset_to_publication_days=dict(offsets), offset_to_official_report_days=dict(document_offsets),
                after_close_following_calendar_day=sum(r["after_close"] and r["offset_to_publication_days"] == 1
                                                       for r in rows), source_sha256=digest(path))


class BudgetExceeded(RuntimeError):
    pass


def sanitize(raw, token, endpoint):
    """Remove credentials from structured bodies before preserving the full response."""
    secrets = tuple(v for v in (token, endpoint) if v)
    try:
        payload = json.loads(raw)
    except (ValueError, UnicodeError):
        payload = {"unparsed_response": raw.decode("utf-8", errors="replace")}

    def scrub(obj):
        if isinstance(obj, dict):
            return {scrub(k): "[redacted]" if k.casefold() in ("token", "authorization", "api_key", "password")
                    else scrub(v) for k, v in obj.items()}
        if isinstance(obj, list):
            return [scrub(v) for v in obj]
        if isinstance(obj, str):
            for secret in secrets:
                obj = obj.replace(secret, "[redacted]")
        return obj

    return json.dumps(scrub(payload), ensure_ascii=False, allow_nan=False).encode("utf-8")


class EvidenceTransport:
    def __init__(self, raw=RAW, *, opener=None, clock=monotonic, pause=sleep):
        self.raw, self.clock, self.pause = raw, clock, pause
        self.opener = opener or build_opener(NoRedirect()).open
        self.count = len(list(raw.glob("*.dispatch.json")))
        self.initial_count = self.count
        self.last = None
        self.page = None

    def __call__(self, request, *, timeout):
        if self.count >= BUDGET:
            raise BudgetExceeded("Phase 13 disclosure_date reached the HTTP budget")
        prior = self.last
        now = self.clock()
        while prior is not None and now - prior < INTERVAL:
            self.pause(INTERVAL - (now - prior))
            now = self.clock()
        request_body = json.loads(request.data)
        params = request_body["params"]
        assert request_body["api_name"] == API
        assert self.page == (params["end_date"], params["offset"])
        self.count += 1
        stem = f"{params['end_date']}_offset{params['offset']:05d}.attempt{self.count:03d}"
        dispatch = self.raw / f"{stem}.dispatch.json"
        receipt = dict(params=params, api=API, dispatch_index=self.count,
                       dispatch_monotonic=now, interval_seconds=now - prior if prior is not None else None,
                       dispatched_at_utc=utc_now())
        # Persist a budget reservation before transport and record the actual dispatch separately.
        write(dispatch, receipt)
        self.last = self.clock()
        receipt.update(dispatch_monotonic=self.last, interval_seconds=self.last - prior if prior is not None else None)
        status, body = None, b"{}"
        try:
            try:
                with self.opener(request, timeout=timeout) as response:
                    status, body = getattr(response, "status", 200), response.read()
            except HTTPError as exc:
                status, body = exc.code, exc.read()
                raise
            return io.BytesIO(body)
        finally:
            safe = sanitize(body, request_body["token"], request.full_url)
            compressed = gzip.compress(safe, mtime=0)
            artifact = self.raw / f"{stem}.json.gz"
            write_bytes(artifact, compressed)
            receipt.update(http_status=status, response=artifact.name,
                           compressed_sha256=hashlib.sha256(compressed).hexdigest(), redact=True)
            write(self.raw / f"{stem}.receipt.json", receipt)

    def fetch_page(self, client, period, offset):
        self.page = period, offset
        params = dict(end_date=period, limit=LIMIT, offset=offset)
        for file in sorted(self.raw.glob(f"{period}_offset{offset:05d}.*.receipt.json"), reverse=True):
            rec = read(file)
            if rec.get("params") != params or rec.get("http_status") != 200:
                continue
            artifact = self.raw / rec["response"]
            if digest(artifact) != rec["compressed_sha256"]:
                raise ValueError(f"Disclosure cache hash differs: {file.name}")
            frame = json.loads(gzip.decompress(artifact.read_bytes()))
            if frame.get("code") == 0:
                return response_rows(frame), file
        if not client.configured:
            raise TushareError("disclosure_date 缺少有效的本地凭据配置")
        # Use the client transport and parser while keeping all caches under pit_phase13.
        frame = client._frame(API, params, FIELDS, source_id(API, params))
        receipt = self.raw / f"{period}_offset{offset:05d}.attempt{self.count:03d}.receipt.json"
        return frame["rows"], receipt


def response_rows(frame):
    data = frame["data"]
    columns, items = data["fields"], data["items"]
    if columns == [] and items == []:
        return []
    if set(columns) != set(FIELDS) or len(columns) != len(FIELDS):
        raise ValueError("Cached disclosure columns do not match")
    return [dict(zip(columns, values, strict=True)) for values in items]


def fetch(transport, client, periods):
    all_rows, completed, used = [], [], []
    for period in periods:
        fingerprints, period_rows, offset = set(), [], 0
        try:
            while True:
                rows, receipt = transport.fetch_page(client, period, offset)
                used.append(receipt)
                first_page = offset == 0
                if not rows and first_page:
                    raise ValueError(f"{period} 首分页无记录")
                if any(parse_day(row["end_date"]) != parse_day(period) for row in rows):
                    raise ValueError(f"{period} 回包跨报告期")
                fingerprint = hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()
                if rows and fingerprint in fingerprints:
                    raise ValueError(f"{period} 回包重复，API 未执行分页")
                fingerprints.add(fingerprint)
                period_rows.extend(rows)
                if len(rows) not in (LIMIT, 4000, 5000):
                    break
                offset += len(rows)
        except (TushareError, BudgetExceeded, ValueError, OSError, KeyError) as exc:
            return all_rows, completed, used, str(exc) if isinstance(exc, (TushareError, BudgetExceeded, ValueError)) else type(exc).__name__
        all_rows.extend(period_rows)
        completed.append(period)
        print(f"Phase 13 {period} 完成 {len(period_rows)} 行，新增 HTTP {transport.count - transport.initial_count}", flush=True)
    return all_rows, completed, used, None


def run():
    assert len(DATES) == 48
    panel = load_pit_snapshot(ROOT / "data/pit_csi300/compiled")
    member = panel["is_csi300_pit"].any(axis=0)
    allowed = {str(c) for c in panel["codes"][member] if not c.startswith(("688", "689"))}
    all_signed = set(map(str, panel["codes"][member]))
    assert len(all_signed) == 667 and allowed
    transport = EvidenceTransport()
    client = TushareClient(ROOT, transport=transport, request_interval=INTERVAL)
    raw, completed, receipts, reason = fetch(transport, client, DATES)
    rows, clean_counts = clean(raw, allowed)
    full_rows, _ = clean(raw, all_signed)
    truth_rows, _ = clean(raw, {"600428.SH"})
    measured = coverage(panel, DATES, rows)
    full_coverage = coverage(panel, DATES, full_rows, exclude_star=False)
    truth = official_truth(truth_rows)
    if not reason and measured["coverage_pct"] < 80:
        reason = "PIT 实际披露日覆盖低于 80%"
    receipt_records = [read(p) for p in RAW.glob("*.receipt.json")]
    intervals = [r["interval_seconds"] for r in receipt_records if r["interval_seconds"] is not None]
    assert len(receipt_records) <= transport.count <= BUDGET
    assert all(x >= INTERVAL for x in intervals)
    write_csv(TABLE, [event for _, event in sorted(rows.items())], FIELDS)
    cleaning = dict.fromkeys(("missing_or_invalid", "after_freeze", "duplicate_records", "conflicting_actual_dates"), 0)
    cleaning.update(clean_counts)
    result = dict(stage1_status="blocked" if reason else "verified", reason=reason, freeze_date=FREEZE,
                  requested_periods=list(DATES), completed_periods=completed,
                  stage1_http_requests=transport.count - transport.initial_count,
                  stage1_total_http_requests=transport.count, stage1_http_budget=BUDGET,
                  stage1_min_dispatch_interval_seconds=min(intervals, default=None),
                  receipt_sha256={receipt.name: digest(receipt) for receipt in receipts},
                  raw_receipts=len(receipt_records), accepted_pages=len(receipts),
                  raw_rows=len(raw), compiled_rows=len(rows), compiled_sha256=digest(TABLE),
                  cleaning=cleaning, coverage=measured, coverage_full_signed_667=full_coverage,
                  excluded_star_stocks=len(all_signed - allowed), official_600428=truth,
                  completed_at_utc=utc_now())
    write(AUDIT, result)
    print(f"Phase 13 Stage 1 {result['stage1_status']} | HTTP {result['stage1_http_requests']} | "
          f"PIT 覆盖 {measured['coverage_pct']:.2f}% | {reason or '已核验'}", flush=True)


if __name__ == "__main__":
    DATA.mkdir(parents=True, exist_ok=True)
    with writer_lock(DATA):
        run()
