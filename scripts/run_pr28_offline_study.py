#!/usr/bin/env python3
"""PR #28 offline IS admission and independent one-time historical adjudication."""
import argparse
from bisect import bisect_left, bisect_right
from collections import Counter
import csv
from datetime import date
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from zipfile import ZipFile

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import sha256_file, verify_frozen_locks
from research.pit.pit_dataset import PANEL_FILE
from research.v2.phase14_books import BASE, BOND, defense_replay
from research.v2.phase20_satellite import baseline_context, summary
from research.v2.pr28_experiment import (ARMS, BASES, PRIMARY_PAIRS, a_books, c1_replay, c2_replay, geometry_tapes,
                                         ledger_identity, macro_tape, paired_verdict, shadow_exits)
from research.v2.pr28_is_evidence import (MOTHER, PANELS, SEAL_VERSION, bounded_day, calendar_check,
                                          check_registration, read_json, validate_ledger, validate_mother,
                                          validate_panel)
from research.v2.pr28_roe_erp_fractal import (CAPITAL, IS, OOS, RESEARCH_ID, Industry, Statement, Valuation,
                                              canonical, open_oos_once, research_lock)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "reports/pr28_roe_erp_fractal"
SPEC_BLOB = "f0407f5e42a1767b0fd40948d39e9004dcdddd01"
A_SOURCES = ("income", "equity", "industry")
C2_SOURCES = MOTHER
IS_MARKET = {"PIT300": ("pit_csi300", PANEL_FILE), "ETF5": ("pit_etf", "pit_etf_panel.npz"),
             "ETF9": ("pit_phase14", "pit_phase14_etf_panel.npz")}
ENTRY_SLOTS, ENTRY_RETAIN = 2, 4
COLS = ("open", "high", "low", "close", "adj_factor")


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True, encoding="utf-8").strip()


def shared_git():
    return Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()


def publish(path, value, *, immutable=False):
    raw = value if isinstance(value, bytes) else canonical(value)
    if immutable:
        try:
            with path.open("xb") as stream:
                stream.write(raw)
        except FileExistsError:
            if path.read_bytes() != raw:
                raise ValueError(f"Existing immutable IS lock differs: {path}") from None
        return
    from tempfile import NamedTemporaryFile

    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        stream.write(raw)
        temporary = Path(stream.name)
    try:
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def safe_rel(base, name):
    relative = Path(name)
    if not relative.parts or relative.is_absolute() or relative.drive or ".." in relative.parts:
        raise ValueError(f"Invalid bundle path: {name}")
    path = base / relative
    if not path.resolve().is_relative_to(base) or not path.is_file():
        raise ValueError(f"Missing or linked bundle file: {name}")
    if any(p.is_symlink() for p in (*path.parents, path) if p != base and p.is_relative_to(base)):
        raise ValueError(f"Linked bundle file: {name}")
    return path


def index_prefix(path, through):
    result = []
    with path.open(encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            day = date.fromisoformat(row["date"]).isoformat()
            if day > through:
                break
            if result and day <= result[-1][0]:
                raise ValueError("Index dates must be sorted and unique")
            result.append((day, float(row["close"])))
    return result


def prefix_npy(zipped, key, length=None):
    """Decode only requested sessions. Skip post-cutoff values in Fortran columns."""
    with zipped.open(key + ".npy") as source:
        version = np.lib.format.read_magic(source)
        headers = {(1,0):np.lib.format.read_array_header_1_0, (2,0):np.lib.format.read_array_header_2_0}
        shape, fortran, dtype = headers[version](source)
        if dtype.hasobject or len(shape) not in (1,2):
            raise ValueError(f"Unsupported panel array: {key}")
        length = shape[0] if length is None else length
        if length > shape[0]:
            raise ValueError(f"Incomplete panel: {key}")
        if len(shape) == 1:
            return np.frombuffer(source.read(length*dtype.itemsize), dtype, count=length)
        if not fortran:
            return np.frombuffer(source.read(length*shape[1]*dtype.itemsize),dtype,count=length*shape[1]).reshape(length,shape[1])
        result = np.empty((length,shape[1]),dtype)
        for c in range(shape[1]):
            result[:,c] = np.frombuffer(source.read(length*dtype.itemsize),dtype,count=length)
            if c+1 < shape[1]:
                source.seek((shape[0]-length)*dtype.itemsize,1)
        return result


def panel_coverage(path, days, *, stocks):
    if not path.is_file():
        return {"status":"missing","path":str(path)}
    with ZipFile(path) as panel:
        count = len(days)
        observed = [date.fromisoformat(str(d)).isoformat() for d in prefix_npy(panel,"dates",count)]
        if observed != days:
            raise ValueError("IS panel dates disagree with exchange/index sessions")
        codes = [str(c) for c in prefix_npy(panel,"codes")]
        opened = prefix_npy(panel,"is_open",count)
        members = (prefix_npy(panel,"is_csi300_pit",count) & np.array(
            [not c.startswith(("688","689")) for c in codes])) if stocks else np.ones_like(opened)
        valid = opened & members
        prices = [prefix_npy(panel,key,count) for key in COLS]
        priced = np.logical_and.reduce([np.isfinite(p) & (p > 0) for p in prices])
        start = bisect_left(days,IS[0])
        inside = slice(start,None)
        basis = sha256()
        for values in (opened,members,*prices):
            basis.update(np.ascontiguousarray(values).tobytes())
        report = dict(status="IS_prefix_inspected", path=str(path), first=days[start], last=days[-1],
                      sessions=count-start, securities=int(np.any(members[inside],axis=0).sum()),
                      open_member_rows=int(valid[inside].sum()), complete_open_rows=int((valid & priced)[inside].sum()),
                      open_price_or_factor_gaps=int((valid & ~priced)[inside].sum()),
                      prefix_sha256=basis.hexdigest(), admitted_for_replay=False)
        if stocks:
            report["explicit_suspension_member_rows"] = int((members & prefix_npy(
                panel,"is_full_suspended",count))[inside].sum())
            report["inferred_suspension_member_rows"] = int((members & prefix_npy(
                panel,"is_inferred_suspended",count))[inside].sum())
        else:
            report["by_code_open_rows"] = dict(zip(codes,map(int,valid[inside].sum(axis=0)),strict=True))
    return report


def local_files(source):
    data = source/"data"
    native = data/"lake/cn_equity/native"
    coverage = {}
    for name, key in (("income","income"),("equity","balancesheet"),("industry","industry_member"),
                      ("pe","index_dailybasic"),("yield","yc_cb")):
        names = [p.relative_to(data).as_posix() for p in data.glob(f"**/{key}") if p.is_dir()
                 and "fetch_cache" not in p.parts]
        coverage[name] = {"status":"unadmitted" if names else "missing", "local_matching_directories":sorted(names)}
    for name in ("report_rc","stk_holdertrade"):
        counts = []
        for path in (native/name/"slices").glob("*.parquet"):
            match = re.fullmatch(r"(\d{8})_(\d{8})",path.stem)
            if match and match[2] <= IS[1].replace("-",""):
                counts.append(match.groups())
        coverage[name] = dict(status="unadmitted" if counts else "missing", IS_dated_slices=len(counts),
                              first_slice=min(counts,default=[None])[0], last_slice=max(counts,default=[None,None])[1])
    static_catalog = data/"pit_csi300/compiled/pit_universe_catalog.csv"
    coverage["industry_static_catalog"] = {"status":"static_only" if static_catalog.is_file() else "missing"}
    return coverage


def read_bundle(source, through, *, pinned_manifest=None, days=None, closes=None):
    """Open only the manifest registered for this window and its hashed local files."""
    if not source.is_dir():
        if pinned_manifest:
            raise ValueError("Missing input bundle for the supplied manifest SHA-256")
        return {}, {}
    source = source.resolve(strict=True)
    manifest_path = safe_rel(source, "manifest.json")
    raw = manifest_path.read_bytes()
    observed = sha256(raw).hexdigest()
    if pinned_manifest is not None and observed != pinned_manifest:
        raise ValueError("Input manifest differs from its pinned SHA-256")
    manifest = read_json(manifest_path, data=raw)
    if manifest.get("through") != through or manifest.get("research_id") != RESEARCH_ID:
        raise ValueError("Input manifest is not registered for this research window")
    sealed_is = through == IS[1]
    if sealed_is:
        # An independently registered future OOS hash is metadata and never opens an OOS payload.
        check_registration(manifest, allow_oos_pin=True)
        if (days is None or closes is None or manifest.get("is_seal_version") != SEAL_VERSION
                or manifest.get("IS") != list(IS) or manifest.get("market_http_requests") != 0
                or manifest.get("sessions") != len(calendar_check(days))
                or manifest.get("exchange_sha256") != sha256(canonical(days)).hexdigest()
                or manifest.get("index_prefix_sha256") != sha256(canonical(closes)).hexdigest()
                or set(manifest.get("artifacts", {})) != set((*PANELS, *BASES, *MOTHER, "signed_baselines"))
                or set(manifest.get("pit_audit", {})) != set(PANELS)):
            raise ValueError("IS manifest is not a complete offline seal")
        validate_market(source, manifest.get("market_files"), days, closes)
        verify_sealed_tree(source, manifest)
    files = {}
    for name, entry in manifest.get("artifacts",{}).items():
        artifact = safe_rel(source,entry["path"])
        if artifact.stat().st_nlink != 1 or sha256_file(artifact) != entry["sha256"] or not entry.get("provenance"):
            raise ValueError(f"Unverified input artifact: {name}")
        files[name] = read_json(artifact)
    if sealed_is:
        for name in PANELS:
            observed_audit = validate_panel(name, files[name], days)
            if any(manifest["pit_audit"][name].get(key) != value for key, value in observed_audit.items()
                   if key in {"records", "through", "required_sessions", "missing_sessions",
                              "historical_removals", "valid_by_period"}):
                raise ValueError(f"IS PIT audit disagrees with sealed rows: {name}")
        inside = calendar_check(days)
        if {name: validate_ledger(name, files[name], inside) for name in BASES} != files["signed_baselines"]:
            raise ValueError("Signed IS reference ledger identity differs")
        market_dir, stock_panel = IS_MARKET["PIT300"]
        with ZipFile(safe_rel(source, f"data/{market_dir}/compiled/{stock_panel}")) as archive:
            validate_mother(files, days, list(map(str, prefix_npy(archive, "codes"))))
    for key, cls in (("income",Statement),("equity",Statement),("industry",Industry),("pe",Valuation),("yield",Valuation)):
        if key not in files:
            continue
        rows = [cls(**x) for x in files[key]]
        for row in rows:
            if not row.evidence:
                raise ValueError(f"Missing row evidence: {key}")
            if key in ("income","equity"):
                if row.kind != key or any(d and d > through for d in (
                        row.f_ann_date,row.ann_date,row.available_date,row.period)):
                    raise ValueError(f"Financial statement outside its sealed prefix: {key}")
            elif key == "industry" and (row.effective_from > through or row.visible_date > through):
                raise ValueError("Historical industry row outside its registered window")
            elif key in ("pe","yield") and row.day > through:
                raise ValueError(f"Valuation row outside its registered window: {key}")
        files[key] = rows
    for key in ("value_div","report_rc","trend_signals","trend_ma60"):
        if key in files and any(day > through for day in files[key]):
            raise ValueError(f"Signal row outside its registered window: {key}")
    if any(row["day"] > through for row in files.get("frozen_entries",())):
        raise ValueError("Frozen entry outside its registered window")
    return files, manifest | {"manifest_sha256":observed}


def verify_sealed_tree(source, manifest):
    items = [entry["path"] for entry in manifest["artifacts"].values()]
    items.extend(manifest["market_files"])
    items.append("manifest.json")
    if len(items) != len(set(items)):
        raise ValueError("Duplicate file in IS manifest")
    expected = set(items)
    actual = set()
    for path in source.rglob("*"):
        if path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            raise ValueError("Linked content inside sealed IS tree")
        if not path.is_dir():
            if not path.is_file():
                raise ValueError("Non-file content inside sealed IS tree")
            actual.add(path.relative_to(source).as_posix())
    if actual != expected:
        raise ValueError("Sealed IS tree contains missing or unregistered files")


def reject_future_metadata(value, key=""):

    """Reject future dated market metadata before it is copied into the sealed tree."""
    if isinstance(value, dict):
        for name, item in value.items():
            if re.fullmatch(r"\d{8}|\d{4}-\d{2}-\d{2}", name):
                bounded_day(name, "market metadata date key")
            reject_future_metadata(item, name)
    elif isinstance(value, list):
        for item in value:
            reject_future_metadata(item, key)
    elif isinstance(value, str) and (key.endswith(("date", "dates", "day", "start", "through", "end", "until", "_session"))
                                     or key in {"first", "last", "as_of"}):
        if re.match(r"^\d{4}-\d{2}-\d{2}", value):
            bounded_day(value[:10], f"market metadata {key}")
        elif re.fullmatch(r"\d{8}", value):
            bounded_day(value, f"market metadata {key}")


def validate_market(source, registered, days, closes):
    index_rel = "data/index.csv"
    directories = {f"data/{folder}/compiled": panel for folder, panel in IS_MARKET.values()}
    if not registered or index_rel not in registered or any(
            name != index_rel and Path(name).parent.as_posix() not in directories for name in registered):
        raise ValueError("Market files must be registered in the three IS compiled input directories")
    expected_formats = {".csv", ".json", ".npz"}
    for name, expected in registered.items():
        path = safe_rel(source, name)
        if path.stat().st_nlink != 1 or path.suffix not in expected_formats:
            raise ValueError(f"Unexpected IS market file: {name}")
        if path.suffix == ".npz":
            if directories.get(Path(name).parent.as_posix()) != path.name:
                raise ValueError(f"Unexpected IS market panel: {name}")
            with ZipFile(path) as archive:
                with archive.open("dates.npy") as stream:
                    shape, _, _ = np.lib.format.read_array_header_1_0(stream) if (
                        np.lib.format.read_magic(stream) == (1, 0)) else np.lib.format.read_array_header_2_0(stream)
                if shape != (len(days),) or list(map(str, prefix_npy(archive, "dates"))) != days:
                    raise ValueError(f"Market panel is not a physical IS-only prefix: {name}")
                codes = list(map(str, prefix_npy(archive, "codes")))
                names = archive.namelist()
                if len(names) != len(set(names)) or len(codes) != len(set(codes)) or not codes:
                    raise ValueError(f"Duplicate or missing market axes: {name}")
                code_count = len(codes)
                for member in names:
                    if member in {"dates.npy", "codes.npy"}:
                        continue
                    with archive.open(member) as stream:
                        version = np.lib.format.read_magic(stream)
                        header = (np.lib.format.read_array_header_1_0 if version == (1, 0)
                                  else np.lib.format.read_array_header_2_0)
                        shape, _, dtype = header(stream)
                    if shape != (len(days), code_count) or dtype.hasobject:
                        raise ValueError(f"Market array is not an IS-only price matrix: {name}/{member}")
        elif path.suffix == ".json":
            reject_future_metadata(read_json(path))
        else:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                for row in csv.DictReader(stream):
                    reject_future_metadata(row)
        if sha256_file(path) != expected:
            raise ValueError(f"Market file differs from the independently pinned source: {name}")
    if index_prefix(safe_rel(source, index_rel), IS[1]) != closes:
        raise ValueError("Market index close prefix differs from the local CSI300 close")
    for directory, panel in directories.items():
        if f"{directory}/{panel}" not in registered:
            raise ValueError(f"Missing physical IS-only market panel: {directory}/{panel}")


def market_context(source, manifest, days):
    if "market_files" not in manifest:
        return None
    required = IS_MARKET
    registered = manifest["market_files"]
    source = source.resolve(strict=True)
    paths = {key:source/"data"/folder/"compiled" for key,(folder,_) in required.items()}
    for key,(_,panel) in required.items():
        relative = (paths[key]/panel).relative_to(source).as_posix()
        if relative not in registered:
            raise ValueError(f"Market panel not pinned: {key}")
        with ZipFile(safe_rel(source,relative)) as archive:
            dates = [date.fromisoformat(str(d)).isoformat() for d in prefix_npy(archive,"dates",len(days))]
            with archive.open("dates.npy") as handle:
                version = np.lib.format.read_magic(handle)
                shape, _, _ = (np.lib.format.read_array_header_1_0 if version == (1,0)
                                 else np.lib.format.read_array_header_2_0)(handle)
                excess = shape[0] - len(days)
        if dates != days or excess:
            raise ValueError(f"Market panel must be sealed to this exact prefix: {key}")
    for relative, expected in registered.items():
        if sha256_file(safe_rel(source,relative)) != expected:
            raise ValueError(f"Market source hash differs: {relative}")
    for directory in paths.values():
        for path in directory.iterdir():
            if path.relative_to(source).as_posix() not in registered:
                raise ValueError(f"Unregistered compiled input: {path.name}")
    if "data/index.csv" not in registered:
        raise ValueError("Index prefix is not pinned")
    return baseline_context(source,paths,days,end=days[-1])


def run_ablations(source, files, manifest, days, log):
    context = market_context(source,manifest,days)
    if context is None:
        return {}, {}, {}
    market, settings, defense, attack, industries, _ = context
    if [row["close"] for row in log.rows] != market.stock.index_close:
        raise ValueError("Sealed replay and ERP log disagree on the index close tape")
    span = IS[0], days[-1]
    end = len(days)
    books, details = {}, {}
    books["C1_M200"] = defense_replay(market,span,CAPITAL,settings,BASE,defense,attack,industries)
    if BOND in market.etf.codes:
        books["C1_bond"] = c1_replay(context,span,log,unlock=False)
        details["c1_bond_allocations"] = books["C1_bond"]["allocations"]
        if any(row["ecdf"] is not None for row in log.rows):
            books["C1_ERP"] = c1_replay(context,span,log,unlock=True)
            details["c1_erp_allocations"] = books["C1_ERP"]["allocations"]
    if all(key in files for key in A_SOURCES):
        books_a, details["a_coverage"] = a_books(market,span,files,end)
        books.update(books_a)
    if all(key in files for key in C2_SOURCES):
        code_index = {c:i for i,c in enumerate(market.stock.codes)}
        day_index = {d:i for i,d in enumerate(days)}

        def indexed(key):
            return {day_index[d]:tuple(code_index[c] for c in codes) for d,codes in files[key].items()}

        orders, exits = indexed("trend_signals"), indexed("trend_ma60")
        if not orders.keys() <= set(market.weeks):
            raise ValueError("Signed trend handoff must use the mother weekly clock")
        codes = {c for names in orders.values() for c in names} | {code_index[f["code"]] for f in files["frozen_entries"]}
        details["c2_geometry"] = {}
        tapes = geometry_tapes(market,codes,end,diagnostics=details["c2_geometry"])
        details["c2_frozen_exit_paths"] = shadow_exits(market,span,tapes,files["frozen_entries"],exits)
        for arm in ARMS:
            books[f"C2_{arm}"] = c2_replay(market,span,tapes,orders,exits,arm,slots=ENTRY_SLOTS,retain=ENTRY_RETAIN)
        details["c2_exit_attempts"] = {arm:books[f"C2_{arm}"]["exit_attempts"] for arm in ARMS}
        details["c2_price_gaps"] = {market.stock.codes[c]:days[next(i for i,r in enumerate(t[0]) if r.status=="gap")]
                                   for c,t in tapes.items() if any(r.status=="gap" for r in t[0])}
    signed = files.get("signed_baselines",{})
    names = {"A_ValueDiv":"A_ValueDiv","C1_M200":"C1_M200","C2_signed_MA60":"C2_ma60"}
    parity = {}
    for key in BASES:
        actual = ledger_identity(books[names[key]]) if names[key] in books else None
        expected = signed.get(key)
        parity[key] = dict(status="matched" if actual is not None and actual==expected else
                           "mismatch" if actual is not None and expected else "awaiting_signed_reference_or_input",
                           expected=expected, actual=actual)
    return books, details, parity



def protocol_hashes():
    return {path:sha256_file(ROOT/path) for path in (
        "docs/design_spec_roe_erp_fractal.md","docs/design_spec_roe_erp_fractal_addendum_v1_1.md",
        "core/factor_court.py","core/research_ledger.py","research/v2/pr28_roe_erp_fractal.py",
        "research/v2/pr28_experiment.py","research/v2/phase14_books.py","research/v2/phase25a_zero_http_audit.py",
        "research/v2/phase25_arena.py","research/v2/frictions.py","research/v2/unified_book.py","research/v2/eligibility.py",
        "research/v2/phase10_factors.py","research/v2/inputs.py","research/v2/phase20_satellite.py",
        "research/v2/phase20_extremes_resonance.py","scripts/run_phase9b_xasset_tr.py",
        "scripts/run_pr28_offline_study.py","research/v2/pr28_is_evidence.py",
        "scripts/export_pr28_local_baselines.py","scripts/fetch_pr28_is_pit_data.py")}


def evaluate_is(checkout, source, http, *, pinned_manifest=None):
    sessions = index_prefix(checkout/"data/index.csv",IS[1])
    days, closes = map(list,zip(*sessions,strict=True))
    if IS[0] not in days or days[-1] != IS[1]:
        raise ValueError("Local index is missing the registered IS boundary")
    exchange = []
    with (checkout/"data/calendar.csv").open(encoding="utf-8",newline="") as stream:
        for row in csv.DictReader(stream):
            if row["date"] > IS[1]:
                break
            exchange.append(row["date"])
    if exchange != days:
        raise ValueError("Local IS exchange calendar and index dates disagree")
    files, manifest = read_bundle(source,IS[1],days=days,closes=sessions,pinned_manifest=pinned_manifest)
    coverage = local_files(checkout)
    for name in (*A_SOURCES,"pe","yield","report_rc",*C2_SOURCES,"signed_baselines"):
        if name in files:
            coverage[name] = dict(status="sealed_bundle", records=len(files[name]))
        elif name not in coverage:
            coverage[name] = {"status":"missing"}
    for key,relative,stocks in (("PIT300_ex688","pit_csi300/compiled/"+PANEL_FILE,True),
                                ("ETF5","pit_etf/compiled/pit_etf_panel.npz",False),
                                ("ETF9","pit_phase14/compiled/pit_phase14_etf_panel.npz",False)):
        coverage[key] = panel_coverage(checkout/"data"/relative,days,stocks=stocks)
    log, gaps = macro_tape(days,closes,files.get("pe",()),files.get("yield",()))

    from tests.test_pr28_roe_erp_fractal import PR28
    import unittest
    from io import StringIO

    measures = unittest.TextTestRunner(stream=StringIO()).run(unittest.defaultTestLoader.loadTestsFromTestCase(PR28))
    if not measures.wasSuccessful():
        raise ValueError(f"Synthetic PR28 contracts failed: {measures.failures + measures.errors}")
    books, details, parity = run_ablations(source,files,manifest,days,log) if manifest else ({}, {}, {})
    if not parity:
        parity = {key:{"status":"awaiting_signed_reference_or_input"} for key in BASES}
    stats = {name:summary(book,days) for name,book in books.items()}
    contrasts = {}
    for name, reference, candidate in PRIMARY_PAIRS:
        if reference in stats and candidate in stats:
            contrasts[name] = {"reference":reference,"candidate":candidate,
                               "net_return_delta_pp":stats[candidate]["net_return_pct"]-stats[reference]["net_return_pct"]}
    coverage["CSI300_close"] = dict(status="IS_prefix_inspected", first=IS[0], last=IS[1],
                                   sessions=sum(d>=IS[0] for d in days), warmup=sum(d<IS[0] for d in days),
                                   prefix_sha256=sha256(canonical(sessions)).hexdigest())
    regime = Counter(row["m200"] or "unready" for row in log.rows if row["day"]>=IS[0])
    comparisons = {}
    for name, control, candidate in (("C1_bond_vs_M200","C1_M200","C1_bond"),
                                     ("C2_chandelier_vs_ma60","C2_ma60","C2_chandelier"),
                                     ("C2_fractal_vs_chandelier","C2_chandelier","C2_fractal"),
                                     ("A_report_rc_increment","A_report_rc_matched","A_report_rc_plus_Q")):
        if control in stats and candidate in stats:
            comparisons[name] = stats[candidate]["net_return_pct"]-stats[control]["net_return_pct"]
    report = dict(research_id=RESEARCH_ID, IS=list(IS), OOS_opened=False, sources=coverage,
                  erp_by_source=gaps, M200_IS=regime,
                  ERP_valid_IS=sum(row["day"]>=IS[0] and row["erp"] is not None for row in log.rows),
                  ERP_ecdf_IS=sum(row["day"]>=IS[0] and row["ecdf"] is not None for row in log.rows),
                  baseline_parity=parity, synthetic_tests=measures.testsRun, market_http_requests=http["market_http_requests"],
                  stats=stats, contrasts=contrasts, auxiliary_deltas_pp=comparisons, details=details, macro_log=log.rows)
    eligible = (bool(manifest) and all(row["status"] == "matched" for row in parity.values())
                and len(contrasts) == len(PRIMARY_PAIRS) and report["ERP_valid_IS"] == len(calendar_check(days))
                and report["ERP_ecdf_IS"] > 0)
    pinned = manifest.get("oos_manifest_sha256")
    oos_eligible = eligible and isinstance(pinned, str) and bool(re.fullmatch(r"[0-9a-f]{64}", pinned))
    report["IS_admitted"] = eligible
    lock = research_lock(dict(admitted=oos_eligible, IS_admitted=eligible, OOS_opened=False,
                              parity=parity, contrasts=contrasts, through=days[-1],
                              IS_books={name:ledger_identity(book) for name,book in books.items()}),
                         dict(spec_blob=SPEC_BLOB, git_base=git("rev-parse","HEAD"), code_sha256=protocol_hashes(),
                              frozen_sha256=verify_frozen_locks(ROOT), index_prefix_sha256=coverage["CSI300_close"]["prefix_sha256"],
                              exchange_prefix_sha256=sha256(canonical(exchange)).hexdigest(),
                              market_prefixes={key:row["prefix_sha256"] for key,row in coverage.items()
                                               if "prefix_sha256" in row},
                              input_manifest_sha256=manifest.get("manifest_sha256"),
                              pinned_oos_manifest_sha256=manifest.get("oos_manifest_sha256")))
    return report, lock


def markdown(report, lock):
    out = ["# PR #28 · IS 离线审计", "", f"研究 ID {RESEARCH_ID}。",
           f"IS {IS[0]} 至 {IS[1]}。合成测试 {report['synthetic_tests']} 项，行情请求 {report['market_http_requests']}。",
           "历史 OOS 保持封存。", "", "## 逐源数据准入", "",
           "| 来源 | 状态 | 本地覆盖 |", "| --- | --- | --- |"]
    for key, row in sorted(report["sources"].items()):
        observed = [f"{k}={row[k]}" for k in ("sessions","securities","complete_open_rows","open_price_or_factor_gaps",
                                              "IS_dated_slices","first_slice","last_slice","records") if k in row]
        out.append(f"| {key} | {row['status']} | {'，'.join(observed) or '无已接纳记录'} |")
    m200 = report["M200_IS"]
    out.extend(["","## 状态与消融","",
                f"M200 在 IS 的强态 {m200.get('strong',0)} 日，弱态 {m200.get('weak',0)} 日，未就绪 {m200.get('unready',0)} 日。",
                f"有效 ERP 日 {report['ERP_valid_IS']}，有效 ECDF 日 {report['ERP_ecdf_IS']}。", ""])
    if report["stats"]:
        for name, stats in report["stats"].items():
            out.append(f"- {name} · {json.dumps(stats,ensure_ascii=False,allow_nan=False)}")
    else:
        out.extend(["- A 缺可核对的两表首发、历史行业及同资格 ValueDiv 回放接线。",
                    "- C1 缺全沪深 300 PE 和可核历史发布时钟的中债 10Y。国债 ETF 行情仅用于执行层。",
                    "- C2 已检查 PIT 复权开市行情前缀，仍缺母腿逐日 MA60 退出、冻结入场批次及同窗口逐分参考。",
                    "- 各路线暂缺可裁决的真实费后消融。"])
    out.extend(["","## 旧基线与研究锁",""])
    for name, parity in report["baseline_parity"].items():
        out.append(f"- {name} · {parity['status']}")
    out.extend(["",f"研究锁 SHA-256 为 {lock['lock_sha256']}。费后 IS 准入 {'通过' if lock['evidence'].get('IS_admitted') else '待补证'}。",
                "冻结文件实测哈希见 is_lock.json。本次未生成现役回放或实盘记录。",""])
    return "\n".join(out).encode()


def historical_once(oos_source, lock, recorded, output, http):
    pinned = lock["inputs"]["pinned_oos_manifest_sha256"]
    if not isinstance(pinned,str) or not re.fullmatch(r"[0-9a-f]{64}",pinned):
        raise ValueError("IS lock requires a separately pinned historical OOS manifest")

    def open_data():
        files, manifest = read_bundle(oos_source,OOS[1],pinned_manifest=pinned)
        if not files or not manifest:
            raise ValueError("The pinned sealed OOS bundle is missing")
        sessions = index_prefix(oos_source/"data/index.csv",OOS[1])
        days, closes = map(list,zip(*sessions,strict=True))
        if days[-1] != OOS[1]:
            raise ValueError("Historical OOS input boundary differs")
        prefix = [row for row in sessions if row[0]<=IS[1]]
        if sha256(canonical(prefix)).hexdigest() != lock["inputs"]["index_prefix_sha256"]:
            raise ValueError("OOS index history does not preserve the IS prefix")
        log, _ = macro_tape(days,closes,files.get("pe",()),files.get("yield",()))
        books, _, _ = run_ablations(oos_source,files,manifest,days,log)
        finish = bisect_right(days,IS[1])
        for name, expected in lock["evidence"]["IS_books"].items():
            book = books[name]
            length = finish-book["first"]
            before = {key:book[key][:length] for key in ("nav","cash","daily_gross")}
            before["fills"] = [f for f in book["fills"] if f["day"]<=IS[1]]
            if ledger_identity(before) != expected:
                raise ValueError(f"OOS input failed to reproduce locked IS cents: {name}")
        return dict(OOS=list(OOS),comparisons=paired_verdict(books,days),market_http_requests=http["market_http_requests"])

    return open_oos_once(shared_git()/"alr-research",recorded,lock,output,open_data)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output",type=Path,default=OUT)
    parser.add_argument("--local-root",type=Path,help="Checkout holding local data; defaults to the main checkout")
    parser.add_argument("--is-input",type=Path)
    parser.add_argument("--manifest-sha256",help="independent pin of the sealed IS manifest")
    parser.add_argument("--require-sealed-is",action="store_true",help="publish only a fully reconciled IS run")
    parser.add_argument("--oos-input",type=Path)
    parser.add_argument("--run-oos-once",action="store_true")
    args = parser.parse_args(argv)
    if args.manifest_sha256 and not re.fullmatch(r"[a-fA-F0-9]{64}", args.manifest_sha256):
        parser.error("--manifest-sha256 must be a 64-digit SHA-256")
    if args.run_oos_once != bool(args.oos_input):
        parser.error("--run-oos-once and --oos-input must be supplied together")
    output = args.output.resolve()
    with forbid_http() as http:
        checkout = (args.local_root or shared_git().parent).resolve(strict=True)
        for reports in (ROOT/"reports", checkout/"reports", shared_git().parent/"reports"):
            if output.is_relative_to(reports) and not output.is_relative_to(OUT):
                parser.error("Choose an output outside historical reports")
        own_bundle = ROOT / "data/pr28_roe_erp_fractal/is"
        prefix_source = args.is_input or (own_bundle if own_bundle.is_dir() else checkout/"data/pr28_roe_erp_fractal/is")
        verify_frozen_locks(ROOT)
        options = {"pinned_manifest": args.manifest_sha256.lower()} if args.manifest_sha256 else {}
        report, lock = evaluate_is(checkout,prefix_source,http,**options)
        if args.run_oos_once:
            recorded = json.loads((output/"is_lock.json").read_bytes())
            result = historical_once(args.oos_input,lock,recorded,output,http)
            publish(output/"oos_verdict.json",result)
        else:
            if (args.require_sealed_is or prefix_source.is_dir()) and not lock["evidence"].get("IS_admitted"):
                print(json.dumps(dict(IS_admitted=False, OOS_opened=False, market_http_requests=http["market_http_requests"],
                                      parity=report["baseline_parity"], contrasts=sorted(report["contrasts"]))))
                return 1
            output.mkdir(parents=True,exist_ok=True)
            publish(output/"is_lock.json",lock,immutable=True)
            publish(output/"is_coverage_audit.json",report)
            publish(output/"is_report.md",markdown(report,lock))
        if http["market_http_requests"] != 0:
            raise RuntimeError("Offline contract was violated")
        verify_frozen_locks(ROOT)
        print(json.dumps(dict(output=str(output), OOS_opened=args.run_oos_once,
                              admitted=lock["evidence"]["admitted"], IS_admitted=lock["evidence"].get("IS_admitted", False),
                              market_http_requests=0,
                              synthetic_tests=report["synthetic_tests"]),ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

