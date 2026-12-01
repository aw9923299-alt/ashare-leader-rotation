"""Verify local signed sources and compile the Chinese market into Parquet."""
from datetime import date
from fractions import Fraction
from pathlib import Path
from time import perf_counter

import numpy as np
import pyarrow as pa

from research.lake.catalog import DB_NAME, connect, register_views
from research.lake.offline import digest, load
from research.lake.schemas import DATASETS, STOCK_FIELDS, write_partition
from research.pit.pit_backtest_engine import read_rows

CN300_MANIFEST = "pit_manifest.json"
CN800_MANIFEST = "pit_csi800_manifest.json"
ETF5_MANIFEST = "pit_etf_manifest.json"
ETF9_MANIFEST = "pit_phase14_manifest.json"
STOCK_ARRAYS = {"PIT300": "pit_panel_snapshot.npz", "PIT800": "pit_csi800_panel.npz"}
MEMBER = {f"PIT{n}": f"is_csi{n}_pit" for n in (300, 500, 800)}
ACTIONS = "pit_corporate_actions_compiled.json"
FIELDS = {field: field for field in STOCK_FIELDS.split()} | {"turnover_rate": "turnover_rate_f"}
ETF_FILES = {"ETF5": ("pit_etf_panel.npz", "pit_etf_actions_compiled.json"),
             "ETF9": ("pit_phase14_etf_panel.npz", "pit_phase14_actions.json")}
ETF5 = {"510050.SH", "510300.SH", "510500.SH", "159915.SZ", "588000.SH"}
CROSS = {"510880.SH", "511010.SH", "513100.SH", "518880.SH"}


def find_source(options, filename):
    for directory in options:
        if (directory / filename).is_file():
            return directory.resolve()
    raise FileNotFoundError(f"Missing signed {filename}; checked {options}")


def resolve_sources(repo, pit18b=None, pit300=None):
    main = repo.with_name("ashare-leader-rotation")
    phase18 = repo.with_name("ashare-leader-rotation-phase18b")
    paths = {}
    for group, folder, manifest in (("PIT300", "pit_csi300", CN300_MANIFEST),
                                     ("PIT800", "pit_phase18b", CN800_MANIFEST),
                                     ("ETF5", "pit_etf", ETF5_MANIFEST),
                                     ("ETF9", "pit_phase14", ETF9_MANIFEST)):
        override = {"PIT300": pit300, "PIT800": pit18b}.get(group)
        candidates = [Path(override)] if override else [r / "data" / folder / "compiled" for r in (repo, main, phase18)]
        paths[group] = find_source(candidates, manifest)
    return paths


def verify_directory(directory, filename):
    metadata = load(directory / filename)
    signed = metadata["compiled_sha256"]
    if not signed or any(Path(name).name != name or digest(directory / name) != sha for name, sha in signed.items()):
        raise ValueError(f"Signed compiled input differs: {directory / filename}")
    return metadata


def verify_sources(repo, paths):
    reference = load(repo / "reports/phase19_workbench_upgrade/phase19_manifest.json")["csi800_observer"]
    sha800 = digest(paths["PIT800"] / CN800_MANIFEST)
    if sha800 != reference["compiled_manifest_sha256"]:
        raise ValueError("Phase 18B compiled_manifest_sha256 differs from signed Phase 19")
    metadata = {key: verify_directory(paths[key], name) for key, name in {
        "PIT300": CN300_MANIFEST, "PIT800": CN800_MANIFEST, "ETF5": ETF5_MANIFEST, "ETF9": ETF9_MANIFEST
    }.items()}
    m300, m800 = metadata["PIT300"], metadata["PIT800"]
    if (not m300["complete_full_dataset"] or m300["failed_stock_checks"] or m800["status"] != "verified"
            or m800["csi300_manifest_sha256"] != digest(paths["PIT300"] / CN300_MANIFEST)
            or m300["calendar_sha256"] != m800["calendar_sha256"]):
        raise ValueError("PIT300/PIT800 signature or coverage differs")
    if not (metadata["ETF5"]["status"] == "verified" and metadata["ETF5"]["reconciliation_passed"]
            and not metadata["ETF5"]["errors"] and metadata["ETF9"]["nasdaq_status"] == "verified"
            and set(metadata["ETF9"]["eligible_etfs"]) == ETF5 | CROSS):
        raise ValueError("ETF verification or roster incomplete")
    return metadata


def read_panel(path):
    with np.load(path, allow_pickle=False) as archive:
        return dict(archive.items())


def as_date(value):
    return date.fromisoformat(str(value)) if value else None


def write_table(root, name, records, **parts):
    spec = DATASETS[name]
    write_partition(root, name, pa.Table.from_pylist(records, schema=spec.columns), **parts)


def write_bars(root, name, panel, fields):
    days, codes = panel["dates"], panel["codes"]
    years = days.astype("U4")
    for year in np.unique(years) if DATASETS[name].partitions else (None,):
        ix = years == year if year is not None else np.ones(len(days), dtype=bool)
        columns = {"trade_date": np.repeat(np.array([as_date(d) for d in days[ix]], dtype="datetime64[D]"), len(codes)),
                   "ts_code": np.tile(codes, ix.sum())}
        for output, raw in fields.items():
            columns[output] = panel[raw][ix].ravel()
        spec = DATASETS[name]
        table = pa.Table.from_arrays([pa.array(columns[f.name], type=f.type, from_pandas=True)
                                      for f in spec.columns], schema=spec.columns)
        write_partition(root, name, table, **({"year": year} if spec.partitions else {}))


def instruments(paths, metadata, panels):
    contracts = {}
    raw = paths["PIT800"].parent / "raw"
    for status in ("L", "D", "P"):
        filename = f"catalog/stock_basic_{status}.csv"
        path = raw / filename
        if digest(path) != metadata["PIT800"]["reused_sources_sha256"][filename]:
            raise ValueError(f"Signed instrument catalog differs: {path}")
        contracts.update((r["ts_code"], r) for r in read_rows(path))
    p300 = {r["ts_code"]: r for r in read_rows(paths["PIT300"] / "pit_universe_catalog.csv")}
    p800 = panels["PIT800"]
    industries = dict(zip(p800["codes"], p800["industry"], strict=True))
    for code in sorted(industries.keys() | p300.keys()):
        r = p300.get(code) or contracts.get(code)
        if r is None:
            raise ValueError(f"Missing signed instrument metadata for {code}")
        yield dict(ts_code=str(code), name=r["name"], industry=str(industries.get(code) or r.get("industry_clean") or r["industry"] or ""),
                   list_date=as_date(r["list_date"]), delist_date=as_date(r["delist_date"]),
                   is_star=code.startswith(("688", "689")) and code.endswith(".SH"))


def corporate_actions(stock, funds):
    for code, pack in stock.items():
        for event in pack["events"]:
            yield dict(ts_code=code, asset="stock", action_type="distribution", ann_date=as_date(event["imp_ann_date"]),
                       ex_date=as_date(event["ex_date"]), pay_date=as_date(event["pay_date"]),
                       div_cash=event["holder_cash"], ratio=event["bonus"])
        for notices in pack["holder_transfers"].values():
            for notice in notices:
                yield dict(ts_code=code, asset="stock", action_type="holder_transfer",
                           ann_date=as_date(notice["disclosure_date"]), ex_date=None, pay_date=None,
                           div_cash=None, ratio=(notice["transferred_shares"] / notice["eligible_shares"]
                                                if "eligible_shares" in notice else float(notice["per_ten_shares"]) / 10))
    for code, events in funds.items():
        for event in events:
            ratio = (float(Fraction(event["ratio_numerator"]) / Fraction(event["ratio_denominator"]))
                     if event["type"] == "split" else None)
            yield dict(ts_code=code, asset="etf", action_type=event["type"], ann_date=as_date(event.get("ann_date")),
                       ex_date=as_date(event["ex_date"]), pay_date=as_date(event.get("pay_date")),
                       div_cash=float(event["div_cash"]) if event.get("div_cash") is not None else None,
                       ratio=ratio)


def write_members(root, pool, panel):
    # Membership disks only store true rows. Absence is false on the signed calendar.
    ii, jj = np.nonzero(panel[MEMBER[pool]])
    spec = DATASETS["cn_equity_index_members"]
    table = pa.Table.from_arrays([
        pa.array(np.array([as_date(d) for d in panel["dates"]], dtype="datetime64[D]")[ii], type=pa.date32()),
        pa.array(panel["codes"][jj], type=pa.string()),
        pa.array(np.full(len(ii), pool), type=pa.string()),
        pa.array(np.ones(len(ii), dtype=bool), type=pa.bool_()),
    ], schema=spec.columns)
    write_partition(root, "cn_equity_index_members", table, pool=pool)


def sample_parity(conn, panels):
    result = {}
    for pool, panel in panels.items():
        rng = np.random.default_rng(20261120)
        ii = np.sort(rng.choice(len(panel["dates"]), 20, replace=False))
        jj = np.sort(rng.choice(len(panel["codes"]), 50, replace=False))
        days, codes = [as_date(d) for d in panel["dates"][ii]], panel["codes"][jj].tolist()
        view = "v_cn_equity_pit300_bars" if pool == "PIT300" else "v_cn_equity_daily_bars"
        names = ["open", "high", "low", "close", "vol", "adj_factor"]
        selected = ", ".join("b." + key for key in names)
        out = conn.execute(f"""
            SELECT {selected}, b.is_open, coalesce(m.in_pool, false) AS in_pool
            FROM {view} b LEFT JOIN v_cn_equity_index_members m
              ON b.trade_date=m.trade_date AND b.ts_code=m.ts_code AND m.pool=?
            WHERE b.trade_date IN (SELECT unnest(?::DATE[])) AND b.ts_code IN (SELECT unnest(?::VARCHAR[]))
            ORDER BY b.trade_date, b.ts_code
        """, [pool, days, codes]).fetchnumpy()
        max_error = {}
        for field in names + ["is_open", "in_pool"]:
            expected = panel[MEMBER[pool] if field == "in_pool" else field][np.ix_(ii, jj)].ravel()
            actual = out[field]
            if field in {"is_open", "in_pool"}:
                err = float(np.any(expected != actual))
            else:
                actual = np.ma.filled(actual, np.nan)
                np.testing.assert_array_equal(np.isnan(actual), np.isnan(expected))
                mask = np.isfinite(expected)
                err = float(np.max(np.abs(expected[mask] - actual[mask]), initial=0))
            if err >= 1e-10:
                raise ValueError(f"{pool} {field} parity error {err}")
            max_error[field] = err
        result[pool] = dict(sample_rows=1000, max_abs_error=max_error)
    return result


def build_lake(repo, root, paths):
    start = perf_counter()
    metadata = verify_sources(repo, paths)
    panels = {pool: read_panel(paths[pool] / filename) for pool, filename in STOCK_ARRAYS.items()}
    p300, p800 = panels["PIT300"], panels["PIT800"]
    np.testing.assert_array_equal(p300["dates"], p800["dates"])
    if len(p800["codes"]) != metadata["PIT800"]["stocks"] or not np.array_equal(
            p800[MEMBER["PIT800"]], p800[MEMBER["PIT300"]] | p800[MEMBER["PIT500"]]):
        raise ValueError("PIT800 universe or membership union differs")
    for pool, name in (("PIT800", "cn_equity_daily_bars"), ("PIT300", "cn_equity_pit300_bars")):
        write_bars(root, name, panels[pool], FIELDS | {"is_open": "is_open"})
    write_table(root, "cn_equity_instruments", list(instruments(paths, metadata, panels)))
    for pool in MEMBER:
        write_members(root, pool, p300 if pool == "PIT300" else p800)
    base_fund, funds = [read_panel(paths[key] / ETF_FILES[key][0]) for key in ("ETF5", "ETF9")]
    np.testing.assert_array_equal(funds["dates"], p300["dates"])
    np.testing.assert_array_equal(base_fund["dates"], funds["dates"])
    if set(base_fund["codes"]) != ETF5 or set(funds["codes"]) != ETF5 | CROSS:
        raise ValueError("ETF panel roster differs")
    write_bars(root, "cn_equity_etf_daily_bars", funds,
               {name: name for name in "open high low close pre_close vol amount adj_factor official_adj_factor is_open".split()})
    stock_events = load(paths["PIT300"] / ACTIONS) | load(paths["PIT800"] / ACTIONS)
    fund_events = load(paths["ETF9"] / ETF_FILES["ETF9"][1])
    write_table(root, "cn_equity_corp_actions", list(corporate_actions(stock_events, fund_events)))
    coverage = {}
    for j, code in enumerate(funds["codes"]):
        ix = np.flatnonzero(funds["is_open"][:, j])
        coverage[str(code)] = dict(rows=len(ix), first=str(as_date(funds["dates"][ix[0]])),
                                   last=str(as_date(funds["dates"][ix[-1]])), availability="trade_date_close",
                                   official_factor_rows=int(np.isfinite(funds["official_adj_factor"][ix, j]).sum()))
    with connect(root / DB_NAME) as conn:
        register_views(conn, root)
        conn.execute("CREATE OR REPLACE TABLE lake_metadata (source VARCHAR PRIMARY KEY, manifest_sha256 VARCHAR)")
        conn.executemany("INSERT INTO lake_metadata VALUES (?, ?)",
                         [(key, digest(paths[key] / filename)) for key, filename in
                          zip(("PIT300", "PIT800", "ETF5", "ETF9"),
                              (CN300_MANIFEST, CN800_MANIFEST, ETF5_MANIFEST, ETF9_MANIFEST), strict=True)])
        samples = sample_parity(conn, panels)
    return dict(seconds=perf_counter() - start, parity=samples, etf_coverage=coverage,
                stock_issues=0, etf_issues=len(metadata["ETF5"]["errors"]),
                production_replay="not_run_phase20_research_only",
                manifest_hashes={k: digest(paths[k] / n) for k, n in zip(paths,
                    (CN300_MANIFEST, CN800_MANIFEST, ETF5_MANIFEST, ETF9_MANIFEST), strict=True)})
