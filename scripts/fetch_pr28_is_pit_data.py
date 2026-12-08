#!/usr/bin/env python3
"""Archive PR #28 IS-only external PIT inputs. This is the only provider-facing entry point."""

import argparse
import csv
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sys

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import sha256_file
from research.v2.pr28_is_evidence import (FIRST_MARKET, FIRST_STATEMENT, PANELS, THROUGH, VALUE_COLUMNS, atomic_bytes,
                                          calendar_check, clean_panel, iso_day, read_json, security)
from research.v2.pr28_roe_erp_fractal import PE_SOURCE, RESEARCH_ID, canonical

ROOT = Path(__file__).resolve().parents[1]
STAGING = ROOT / "data/pr28_roe_erp_fractal/staging/pit"


def table(root, stem):
    paths = [root / f"{stem}{suffix}" for suffix in (".csv", ".parquet")]
    present = [path for path in paths if path.is_file()]
    if len(present) != 1:
        raise ValueError(f"Expected exactly one CSV or Parquet input for {stem} in {root}")
    path = present[0]
    raw = path.read_bytes()
    if path.suffix == ".csv":
        with StringIO(raw.decode("utf-8-sig"), newline="") as stream:
            reader = csv.DictReader(stream)
            if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise ValueError(f"Duplicate or missing CSV columns: {path}")
            rows = list(reader)
            if any(None in row or None in row.values() for row in rows):
                raise ValueError(f"Row width disagrees with CSV header: {path}")
    else:
        try:
            import pyarrow as pa
            import pyarrow.parquet as parquet
        except ImportError as exc:
            raise ValueError("Reading Parquet requires pyarrow. CSV imports have no optional dependency.") from exc
        rows = parquet.read_table(pa.BufferReader(raw)).to_pylist()
    return rows, dict(path=str(path.resolve()), sha256=sha256(raw).hexdigest())


def tushare_provider(local_root, codes_path, raw_dir):
    """Reuse the project gateway transport, without writing to its live fetch cache."""
    from tushare_client import CAP, TushareClient, TushareError, source_id

    class BoundedClient(TushareClient):
        def query(self, api, params, fields):
            if not params.get("end_date") or params["end_date"] > THROUGH.replace("-", ""):
                raise ValueError("Tushare request lacks the IS cutoff")
            label = source_id(api, params)
            frame = self._frame(api, params, fields, label)
            receipt = sha256(canonical(dict(api=api, params=params, fields=fields, frame=frame))).hexdigest()
            self.receipts[receipt] = dict(api=api, params=params, fields=fields, source=label,
                                          retrieved=frame["retrieved"], sha256=receipt)
            return [dict(row, evidence=f"{label}#{receipt}") for row in frame["rows"]]

    client = BoundedClient(local_root)
    if not client.configured:
        raise ValueError("Tushare requires TUSHARE_HTTP_URL and TUSHARE_TOKEN")
    if codes_path is None:
        raise ValueError("Tushare requires --codes with the exported IS PIT300 member axis")
    members = read_json(codes_path)
    if members.get("through") != THROUGH or not members.get("codes"):
        raise ValueError("Invalid IS PIT300 member axis")
    codes = [security(value) for value in members["codes"]]
    if codes != sorted(set(codes)):
        raise ValueError("IS PIT300 member axis must be sorted and unique")

    def load(kind):
        receipts_before = set(client.receipts)
        if kind in VALUE_COLUMNS:
            fields = ("ts_code", "ann_date", "f_ann_date", "end_date", "report_type", "update_flag", VALUE_COLUMNS[kind])
            rows = []
            for code in codes:
                query = dict(ts_code=code, start_date=FIRST_STATEMENT.replace("-", ""),
                             end_date=THROUGH.replace("-", ""))
                api = "income" if kind == "income" else "balancesheet"
                batch = client.query(api, query, fields)
                if len(batch) >= CAP or any(row["ts_code"] != code for row in batch):
                    raise ValueError(f"Incomplete or misidentified {api} response: {code}")
                rows.extend(batch)
            source = [dict(path=str(codes_path.resolve()), sha256=sha256_file(codes_path))]
        elif kind == "pe":
            clocks, source_clock = table(raw_dir, "c1_csi300_pe_ttm_clocks")
            by_day = {}
            for row in clocks:
                day = iso_day(row["day"])
                if not day or not FIRST_MARKET <= day <= THROUGH or day in by_day:
                    raise ValueError(f"Invalid or duplicate CSI300 PE release receipt: {day}")
                if not row.get("evidence"):
                    raise ValueError(f"Missing independent CSI300 PE release evidence: {day}")
                by_day[day] = row
            rows = []
            for row in client.dated("index_dailybasic", {"ts_code": "000300.SH"},
                                    ("ts_code", "trade_date", "pe_ttm"), FIRST_MARKET, THROUGH):
                day = iso_day(row["trade_date"])
                if row["ts_code"] != "000300.SH" or day not in by_day:
                    raise ValueError(f"Missing clock proof or wrong CSI300 index identity: {day}")
                clock = by_day[day]
                rows.append(dict(day=day, value=row["pe_ttm"], unit="multiple", source=PE_SOURCE,
                                 published_at=clock["published_at"], available_at=clock["available_at"],
                                 evidence=row["evidence"] + " | " + clock["evidence"]))
            source = [source_clock]
        else:
            # Provider snapshots without historical visibility or curve clocks cannot enter the PIT archive.
            rows, receipt = table(raw_dir, PANELS[kind])
            return rows, [receipt]
        source += [client.receipts[key] for key in sorted(set(client.receipts) - receipts_before)]
        return rows, source

    return load


def archive(args, days, load):
    entries, gaps = {}, {}
    for kind, label in PANELS.items():
        try:
            records, provenance = load(kind)
            rows, audit = clean_panel(kind, records, days)
            raw = canonical(rows)
            digest = sha256(raw).hexdigest()
            rel = f"{label}-{digest}.json"
            atomic_bytes(args.stage / rel, raw)
            entries[kind] = dict(path=rel, sha256=digest, provenance=provenance, pit_audit=audit)
        except (OSError, ValueError, TypeError, KeyError, ConnectionError) as exc:
            gaps[kind] = str(exc)
    result = dict(research_id=RESEARCH_ID, through=THROUGH, OOS_opened=False, provider=args.provider,
                  status="READY" if not gaps else "BLOCKED", artifacts=entries, gaps=gaps,
                  exchange_sha256=sha256(canonical(days)).hexdigest())
    atomic_bytes(args.stage / "pit_import.json", canonical(result))
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=("local_staging", "tushare"), required=True)
    parser.add_argument("--raw-dir", required=True, type=Path)
    parser.add_argument("--calendar", required=True, type=Path, help="exported exchange_sessions.json")
    parser.add_argument("--stage", type=Path, default=STAGING)
    parser.add_argument("--local-root", type=Path, default=ROOT, help="checkout with the existing Tushare configuration")
    parser.add_argument("--codes", type=Path, help="exported pit300_members.json for the Tushare adapter")
    parser.add_argument("--allow-network", action="store_true", help="explicitly allow the separate Tushare acquisition")
    args = parser.parse_args(argv)
    if args.allow_network != (args.provider == "tushare"):
        parser.error("Only the Tushare provider requires --allow-network")
    stage = args.stage.resolve()
    for root in (ROOT, args.local_root.resolve()):
        if stage.is_relative_to((root / "reports").resolve()):
            parser.error("PIT staging must be outside reports")
        data = (root / "data").resolve()
        if stage.is_relative_to(data) and not stage.is_relative_to(data / "pr28_roe_erp_fractal"):
            parser.error("PIT staging must be separate from existing source data")
    if args.stage.resolve().is_relative_to((ROOT / "data/pr28_roe_erp_fractal/is").resolve()):
        parser.error("PIT staging must be outside the sealed bundle")
    try:
        days = read_json(args.calendar)
        calendar_check(days)
        if args.provider == "tushare":
            result = archive(args, days, tushare_provider(args.local_root, args.codes, args.raw_dir))
        else:
            def local(kind):
                rows, receipt = table(args.raw_dir, PANELS[kind])
                return rows, [receipt]
            with forbid_http() as http:
                result = archive(args, days, local) | http
    except (ValueError, OSError, TypeError, KeyError) as exc:
        result = dict(status="BLOCKED", OOS_opened=False, error=str(exc))
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] == "READY" else 1


if __name__ == "__main__":
    raise SystemExit(main())
