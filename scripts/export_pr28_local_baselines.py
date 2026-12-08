#!/usr/bin/env python3
"""Export local PR #28 IS evidence and seal authenticated, IS-only inputs offline."""

import argparse
import csv
from hashlib import sha256
import re
import io
import json
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import sha256_file, verify_frozen_locks
from research.pit.pit_dataset import PANEL_FILE
from research.v2.pr28_is_evidence import (BASELINES, MOTHER, PANELS, SEAL_VERSION, THROUGH, atomic_bytes,
                                          calendar_check, check_registration, number, read_json,
                                          validate_ledger, validate_mother, validate_panel)
from research.v2.pr28_roe_erp_fractal import IS, RESEARCH_ID, canonical
from scripts.run_pr28_offline_study import (ROOT, index_prefix, market_context, panel_coverage,
                                           prefix_npy, safe_rel, shared_git, validate_market, verify_sealed_tree)

STAGING = ROOT / "data/pr28_roe_erp_fractal/staging"
BUNDLE = ROOT / "data/pr28_roe_erp_fractal/is"
MARKET = {
    "PIT300_ex688": ("pit_csi300", PANEL_FILE, True),
    "ETF5": ("pit_etf", "pit_etf_panel.npz", False),
    "ETF9": ("pit_phase14", "pit_phase14_etf_panel.npz", False),
}
BLOCKERS = {
    "A_ValueDiv": "Missing independent PIT300_ex688 ValueDiv IS fills and per-session cent ledger.",
    "C1_M200": "Phase 14 aggregate anchors do not attest the complete PR #28 IS cent ledger.",
    "C2_signed_MA60": "Missing independent signed, MA60-only IS cent ledger.",
    "trend_signals": "Missing mother leg's signed weekly order and explicit empty decisions.",
    "trend_ma60": "Missing signed daily MA60 exits. Frozen Trend also tests the weekly gate.",
    "frozen_entries": "Missing signed actual opening fills for entry rounds.",
    "market_files": "Local market archives extend beyond IS. An independently sealed physical IS market package is required.",
}


def file_receipt(path, *, provenance):
    return dict(source_path=str(path.resolve()), sha256=sha256_file(path), provenance=provenance)


def csv_prefix(path):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        result = []
        for row in reader:
            if row["date"] > THROUGH:
                break
            result.append(row)
    return reader.fieldnames, result


def csv_bytes(fields, rows):
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(buffer, fields, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


def export_prefix(checkout, dest):
    index = checkout / "data/index.csv"
    _, exchange = csv_prefix(checkout / "data/calendar.csv")
    closes = index_prefix(index, THROUGH)
    days = [row[0] for row in closes]
    inside = calendar_check(days)
    if [row["date"] for row in exchange] != days or any(number(close, "CSI300 close") <= 0 for _, close in closes):
        raise ValueError("CSI300 close and exchange sessions must agree exactly with finite positive closes")
    receipt = {}
    outputs = {
        "exchange_sessions.json": (canonical(days), checkout / "data/calendar.csv"),
        "CSI300_close.csv": (csv_bytes(("date", "close"), [dict(date=day, close=close)
                                                           for day, close in closes]), index),
    }
    for name, (raw, source) in outputs.items():
        atomic_bytes(dest / name, raw)
        receipt[name] = dict(sha256=sha256(raw).hexdigest(), path=str(dest / name), source_path=str(source),
                             source_scope="IS and prewarm prefix", sessions=len(inside), prewarm=len(days) - len(inside))
    for name, (folder, panel, stocks) in MARKET.items():
        path = checkout / "data" / folder / "compiled" / panel
        receipt[name] = panel_coverage(path, days, stocks=stocks)
        if stocks and path.is_file():
            with ZipFile(path) as archive:
                axis = list(map(str, prefix_npy(archive, "codes")))
                mask = prefix_npy(archive, "is_csi300_pit", len(days))[len(days) - len(inside):].any(axis=0)
                codes = sorted(code for code, member in zip(axis, mask, strict=True)
                               if member and not code.startswith(("688", "689")))
            raw = canonical(dict(through=THROUGH, codes=codes))
            output = dest / "pit300_members.json"
            atomic_bytes(output, raw)
            receipt[output.name] = dict(path=str(output), source_path=str(path), sha256=sha256(raw).hexdigest(),
                                        securities=len(codes), source_scope="PIT300_ex688 IS membership axis")
    return days, receipt


def independently_registered(path, trusted):
    if not trusted or not re.fullmatch(r"[a-fA-F0-9]{64}", trusted):
        raise ValueError("Supply an independently recorded SHA-256 for the local signed source manifest")
    if sha256_file(path) != trusted.lower():
        raise ValueError("The local signed source manifest differs from the independently recorded SHA-256")
    manifest = read_json(path)
    check_registration(manifest)
    if manifest.get("source_kind") != "signed_pr28_is_reference":
        raise ValueError("Local source must register an independent signed IS reference")
    return manifest


def checked_entry(base, item):
    path = safe_rel(base, item["path"])
    if path.stat().st_nlink != 1:
        raise ValueError(f"Hard-linked evidence is forbidden: {item['path']}")
    if not item.get("provenance") or sha256_file(path) != item["sha256"]:
        raise ValueError(f"Bad evidence hash or provenance: {item['path']}")
    return path


def export_signed(manifest_path, trusted, days, dest, checkout):
    manifest = independently_registered(manifest_path, trusted)
    root = manifest_path.resolve().parent
    inside = calendar_check(days)
    if manifest.get("is_sessions_sha256") != sha256(canonical(inside)).hexdigest():
        raise ValueError("The signed source session axis differs from the CSI300 IS axis")
    files, info, identities, gaps = {}, {}, {}, {}
    entries = manifest.get("artifacts", {})
    if not entries.keys() <= set(BASELINES + MOTHER):
        raise ValueError("Unexpected signed source artifact")
    for name in BASELINES + MOTHER:
        if name not in entries:
            gaps[name] = BLOCKERS[name]
            continue
        path = checked_entry(root, entries[name])
        if path.suffix != ".json":
            raise ValueError(f"Signed artifacts must be JSON: {name}")
        files[name] = read_json(path)
        if name in BASELINES:
            identity = validate_ledger(name, files[name], inside)
            if identity != entries[name].get("ledger_identity"):
                raise ValueError(f"Independent reference identity differs: {name}")
            identities[name] = identity
        info[name] = file_receipt(path, provenance=entries[name]["provenance"])
    registered_market = manifest.get("market_files")
    if registered_market:
        validate_market(root, registered_market, days, index_prefix(checkout / "data/index.csv", THROUGH))
    if set(files) & set(MOTHER):
        validate_mother(files, days, market_axis(root if registered_market else checkout))
    for name, value in files.items():
        raw = canonical(value)
        target = dest / f"{name}-{sha256(raw).hexdigest()}.json"
        atomic_bytes(target, raw)
        info[name] |= dict(path=target.name, sha256=sha256(raw).hexdigest(), source_sha256=info[name]["sha256"])
    return info, identities, gaps, manifest


def market_axis(checkout):
    folder, panel, _ = MARKET["PIT300_ex688"]
    with ZipFile(checkout / "data" / folder / "compiled" / panel) as archive:
        return list(map(str, prefix_npy(archive, "codes")))


def guard_output(path, checkout, *, stage=False):
    target = path.resolve()
    protected = (checkout / "reports", ROOT / "reports", shared_git().parent / "reports")
    if any(target.is_relative_to(parent.resolve()) for parent in protected):
        raise ValueError("Evidence output must be outside reports")
    if stage and (target.is_relative_to(BUNDLE.resolve()) or BUNDLE.resolve().is_relative_to(target)):
        raise ValueError("Staging must be separate from the formal IS bundle")
    for root in {checkout, ROOT, shared_git().parent}:
        data = (root / "data").resolve()
        if target.is_relative_to(data) and not target.is_relative_to(data / "pr28_roe_erp_fractal"):
            raise ValueError("Evidence output must be separate from existing source data")


def export(checkout, dest, manifest_path=None, trusted=None):
    days, prefix = export_prefix(checkout, dest)
    info, identities, market = {}, {}, {}
    gaps = dict(BLOCKERS)
    if manifest_path is not None:
        info, identities, gaps, registered = export_signed(manifest_path, trusted, days, dest, checkout)
        market = registered.get("market_files", {})
        if not market:
            gaps["market_files"] = BLOCKERS["market_files"]
    receipt = dict(research_id=RESEARCH_ID, through=THROUGH, IS=list(IS), OOS_opened=False,
                   status="READY" if not gaps else "BLOCKED", market_http_requests=0, prefix=prefix,
                   exchange_sha256=sha256(canonical(days)).hexdigest(), artifacts=info, gaps=gaps,
                   signed_baselines=identities, market_files=market,
                   signed_source_manifest=str(manifest_path.resolve()) if manifest_path else None,
                   signed_source_manifest_sha256=trusted.lower() if trusted else None)
    atomic_bytes(dest / "local_export.json", canonical(receipt))
    return receipt


def seal(checkout, local_stage, pit_stage, output):
    local_stage, pit_stage = local_stage.resolve(), pit_stage.resolve()
    pref = read_json(safe_rel(local_stage, "local_export.json"))
    pit = read_json(safe_rel(pit_stage, "pit_import.json")) if (pit_stage / "pit_import.json").is_file() else {}
    check_registration(pref)
    if pit:
        check_registration(pit)
    if pref["status"] != "READY" or pit.get("status") != "READY":
        missing = dict(pref.get("gaps", {}))
        missing.update(pit.get("gaps", {name: "No completed PIT import" for name in PANELS}))
        return dict(status="BLOCKED", OOS_opened=False, gaps=missing, market_http_requests=0)
    days = read_json(safe_rel(local_stage, "exchange_sessions.json"))
    inside = calendar_check(days)
    session_axis = sha256(canonical(days)).hexdigest()
    if pref["exchange_sha256"] != session_axis or pit["exchange_sha256"] != session_axis:
        raise ValueError("Local and external evidence calendars differ")
    closes = index_prefix(checkout / "data/index.csv", THROUGH)
    if [day for day, _ in closes] != days:
        raise ValueError("Local exchange sessions changed since export")
    manifest_path = Path(pref["signed_source_manifest"])
    upstream = independently_registered(manifest_path, pref["signed_source_manifest_sha256"])
    source = manifest_path.resolve().parent
    registered = upstream["market_files"]
    validate_market(source, registered, days, closes)
    if (set(pref["artifacts"]) != set(BASELINES + MOTHER) or set(pit["artifacts"]) != set(PANELS)
            or set(pref["signed_baselines"]) != set(BASELINES)):
        raise ValueError("Incomplete signed local ledgers, C2 handoff or external PIT input")

    output.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".pr28-seal-", dir=output.parent) as scratch:
        staging = Path(scratch) / "bundle"
        staging.mkdir()
        for relative in registered:
            target = staging / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(safe_rel(source, relative), target)
        refs, all_rows, artifacts, audit = {}, {}, {}, {}
        for base, entries in ((local_stage, pref["artifacts"]), (pit_stage, pit["artifacts"])):
            for name, item in sorted(entries.items()):
                path = checked_entry(base, item)
                rows = read_json(path)
                all_rows[name] = rows
                if name in PANELS:
                    audit[name] = item["pit_audit"]
                    normalized = validate_panel(name, rows, days)
                    if any(audit[name].get(field) != normalized[field] for field in (
                            "records", "through", "missing_sessions", "required_sessions", "historical_removals",
                            "valid_by_period") if field in normalized):
                        raise ValueError(f"PIT import audit disagrees with sealed rows: {name}")
                else:
                    original = checked_entry(source, upstream["artifacts"][name])
                    if canonical(read_json(original)) != canonical(rows):
                        raise ValueError(f"Local export differs from its independent source: {name}")
                if name in BASELINES:
                    refs[name] = validate_ledger(name, rows, inside)
                    if refs[name] != upstream["artifacts"][name]["ledger_identity"]:
                        raise ValueError(f"Reference identity mismatch: {name}")
                rel = f"artifacts/{name}.json"
                atomic_bytes(staging / rel, canonical(rows))
                artifacts[name] = dict(path=rel, sha256=sha256_file(staging / rel), provenance=item["provenance"],
                                       source_sha256=item.get("source_sha256", item["sha256"]))
        if refs != pref["signed_baselines"]:
            raise ValueError("Exported cent ledgers differ from the signed reference index")
        validate_mother(all_rows, days, market_axis(staging))
        raw = canonical(refs)
        rel = "artifacts/signed_baselines.json"
        atomic_bytes(staging / rel, raw)
        artifacts["signed_baselines"] = dict(path=rel, sha256=sha256(raw).hexdigest(),
                                            provenance=pref["signed_source_manifest_sha256"])
        local_provenance = {name: {k: row[k] for k in ("source_path", "source_sha256", "provenance")}
                            for name, row in pref["artifacts"].items()}
        manifest = dict(research_id=RESEARCH_ID, is_seal_version=SEAL_VERSION, through=THROUGH, IS=list(IS),
                        sessions=len(inside), exchange_sha256=session_axis, OOS_opened=False, market_http_requests=0,
                        index_prefix_sha256=sha256(canonical(closes)).hexdigest(), artifacts=artifacts,
                        market_files=registered, source_manifest=file_receipt(manifest_path, provenance="independent IS reference"),
                        local_provenance=local_provenance, pit_audit=audit)
        validate_market(staging, registered, days, closes)
        market_context(staging, manifest, days)
        manifest_bytes = canonical(manifest)
        atomic_bytes(staging / "manifest.json", manifest_bytes)
        if output.exists():
            verify_sealed_tree(output.resolve(), manifest)
            if (safe_rel(output.resolve(), "manifest.json").read_bytes() != manifest_bytes
                    or any(sha256_file(safe_rel(output.resolve(), entry["path"])) != entry["sha256"]
                           for entry in artifacts.values())):
                raise ValueError("Existing sealed IS bundle differs")
            validate_market(output.resolve(), registered, days, closes)
        else:
            staging.rename(output)
    return dict(status="SEALED", manifest=str(output / "manifest.json"), OOS_opened=False,
                manifest_sha256=sha256(manifest_bytes).hexdigest(), market_http_requests=0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--local-root", type=Path, help="checkout holding source data, defaults to main checkout")
    sub = parser.add_subparsers(dest="action", required=True)
    export_cmd = sub.add_parser("export")
    export_cmd.add_argument("--stage", type=Path, default=STAGING / "local")
    export_cmd.add_argument("--signed-source", type=Path, help="independently signed, IS-only source manifest")
    export_cmd.add_argument("--signed-source-sha256")
    seal_cmd = sub.add_parser("seal")
    seal_cmd.add_argument("--local-stage", type=Path, default=STAGING / "local")
    seal_cmd.add_argument("--pit-stage", type=Path, default=STAGING / "pit")
    seal_cmd.add_argument("--output", type=Path, default=BUNDLE)
    args = parser.parse_args(argv)
    with forbid_http() as http:
        try:
            checkout = (args.local_root or shared_git().parent).resolve(strict=True)
            verify_frozen_locks(ROOT)
            if args.action == "export":
                if bool(args.signed_source) != bool(args.signed_source_sha256):
                    raise ValueError("Provide both --signed-source and --signed-source-sha256")
                guard_output(args.stage, checkout, stage=True)
                result = export(checkout, args.stage.resolve(), args.signed_source, args.signed_source_sha256)
            else:
                guard_output(args.output, checkout)
                result = seal(checkout, args.local_stage, args.pit_stage, args.output.resolve())
        except (ValueError, TypeError, OSError, KeyError, AssertionError) as exc:
            result = dict(status="BLOCKED", OOS_opened=False, error=str(exc) or type(exc).__name__)
        result.update(http)
        if http["market_http_requests"]:
            raise RuntimeError("Offline contract was violated")
        print(json.dumps(result, ensure_ascii=False))
    return 0 if result["status"] in {"READY", "SEALED"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
