import csv
import json
from functools import lru_cache
from logging import getLogger

from core.integrity import IntegrityError
from research.v2.audit import digest
from research.v2.phase10_factors import NEW

from .governance import ADDENDUM, risk_label
from .observer_service import ARCHIVE

log = getLogger(__name__)


@lru_cache(maxsize=24)
def signed_archive(path, expected, _mtime):
    if not expected or digest(path) != expected:
        raise IntegrityError(f"Research artifact hash differs: {path.name}")
    return _load(path, path.stat().st_mtime_ns, path.stat().st_size)


def checked_archive(path, expected):
    return signed_archive(path, expected, path.stat().st_mtime_ns)


def multialpha(settings):
    base = settings.reports_dir
    ninth, cross, tenth = (base / p for p in ("phase9a_v2_engine", "phase9b_xasset_and_docker", "phase10_multialpha"))
    manifest9 = json.loads((ninth / "phase9a_manifest.json").read_bytes())
    manifest10 = json.loads((tenth / "phase10_manifest.json").read_bytes())
    archived = manifest10["artifacts_sha256"]

    def phase10(name):
        return checked_archive(tenth / name, archived.get(name))

    w9 = "phase9a_waterfall_summary.csv"
    w9b = "phase9b_summary.csv"
    court = phase10("phase10_factor_court.csv")
    ablation = []
    for row in checked_archive(ninth / w9, manifest9["artifact_sha256"].get(w9)):
        cagr = float(row["cagr_pct"])
        delta = float(row["delta_cagr_pp"] or cagr)
        ablation.append(dict(row, waterfall_base_pct=min(cagr, cagr - delta),
                             waterfall_gain_pp=max(0, delta), waterfall_loss_pp=max(0, -delta)))
    return dict(phase9a=ablation,
                phase9b=checked_archive(cross / w9b, manifest10["phase9b_stage2_artifact_sha256"].get(w9b)),
                factor_court=[r for r in court if r["weighting"] == "Mainboard-VW" and r["factor"] in NEW],
                vpb_verdict=phase10("phase10_verdict.json"), vpb_results=phase10("phase10_vpb_summary.csv"),
                blends=phase10("phase10_blend_summary.csv"), correlations=phase10("phase10_corr_matrix.csv"),
                phase12_indcap_ablation=phase12_archive(settings),
                phase12_blend_placebo=phase12_blend_placebo(settings),
                phase13_winrate_and_abr=phase13_archive(settings),
                phase14_three_pillar=phase14_archive(settings))


def phase14_archive(settings):
    directory = settings.reports_dir / "phase14_three_pillar"
    manifest = directory / "phase14_manifest.json"
    if not manifest.is_file() or not (directory / "phase14_archive.json").is_file():
        return None
    try:
        hashes = _archive(manifest)["report_sha256"]
        for name in ("phase14_pillar_summary.csv", "phase14_soft_defense_summary.csv",
                     "phase14_walkforward_folds.csv", "phase14_verdict.json"):
            checked_archive(directory / name, hashes[name])
        return checked_archive(directory / "phase14_archive.json", hashes["phase14_archive.json"])
    except (IntegrityError, OSError, ValueError, KeyError, TypeError):
        log.warning("Phase 14 research archive failed verification")
        return None


def phase13_archive(settings):
    directory = settings.reports_dir / "phase13_winrate_and_abr"
    path = directory / "phase13_verdict.json"
    manifest = directory / "phase13_manifest.json"
    if not path.is_file() or not manifest.is_file():
        return None
    try:
        return checked_archive(path, _archive(manifest).get("report_sha256", {}).get(path.name))
    except (IntegrityError, OSError, ValueError):
        log.warning("Phase 13 research archive failed verification")
        return None


def phase12_blend_placebo(settings):
    directory = settings.reports_dir / ARCHIVE
    manifest_path = directory / "phase12_manifest.json"
    if not manifest_path.is_file():
        return None
    hashes = _archive(manifest_path).get("report_sha256", {})
    csv_name = "phase12_blend_placebo_mc.csv"
    status_name = "phase12_blend_placebo_status.json"
    if csv_name not in hashes and status_name not in hashes:
        return None
    status = checked_archive(directory / status_name, hashes.get(status_name))
    rows = [row for row in checked_archive(directory / csv_name, hashes.get(csv_name))
            if row["kind"] == "distribution" and row["metric"] == "calmar"]
    by_case = {(row["window"], row["cap_mode"]): row for row in rows}
    windows = ("IS", "OOS")
    modes = ("UNCAP", "INDCAP2", "INDCAP_MINUS_BASE")
    if (len(rows) != 6 or set(by_case) != {(window, mode) for window in windows for mode in modes}
            or status["locked_indcap"] != "INDCAP2" or status["market_http_requests"] != 0):
        raise IntegrityError("Phase 12 blend placebo archive is incomplete or has inconsistent scope")

    def scores(row):
        return dict(actual_calmar=row["actual"], permutation_median=row["permutation_median"])

    comparisons = []
    for window in windows:
        base, indcap2, paired = (by_case[window, mode] for mode in modes)
        span = {field: base[field] for field in ("first", "last", "sessions")}
        if any(row[field] != value for row in (indcap2, paired) for field, value in span.items()) or any(
                row["capital"] != str(status["capital_rmb"]) or row["level"] != str(status["level"])
                for row in (base, indcap2, paired)):
            raise IntegrityError("Phase 12 blend placebo rows do not match the signed window or capital")
        comparisons.append(dict(window=window, **span, base=scores(base), indcap2=scores(indcap2),
                                paired_p_upper=paired["p_upper"]))
    return dict(capital_rmb=status["capital_rmb"], level=status["level"],
                paired_paths_per_window=status["paired_paths_per_window"], windows=comparisons)


def phase12_archive(settings, *, capital=None, route=None):
    if route == "X3_XASSET":
        tenth = settings.reports_dir / "phase10_multialpha" / "phase10_manifest.json"
        path = settings.reports_dir / "phase9b_xasset_and_docker" / "phase9b_summary.csv"
        if not tenth.is_file() or not path.is_file():
            return []
        expected = json.loads(tenth.read_bytes())["phase9b_stage2_artifact_sha256"][path.name]
        return [dict(row, cap_mode="UNCAP", top_industry_max_pct=None) for row in checked_archive(path, expected)
                if row["key"] == "X3_TOP2_ABSMOM_BOND_ANN" and row["status"] == "verified"
                and int(row["capital"]) == capital and row["window"] in ("W1", "IS", "OOS", "W_Bear")]
    name = "phase12_blend_summary.csv" if route == "BLEND_60_40" else "phase12_indcap_ablation.csv"
    path = settings.reports_dir / ARCHIVE / name
    if not path.is_file():
        return []
    data = _archive(path)
    if capital is None:
        return data
    return [row for row in data if int(row["capital"]) == capital and row["window"] in ("W1", "IS", "OOS", "W_Bear")
            and (route != "E4M_INDCAP1" or row["key"] == "E4M_ANN")]

PHASES = {
    "4a":"phase4a_research",
    "4b":"phase4b_portfolio",
    "4c":"phase4c_etf_barbell",
    "6a":"phase6a_vol_and_pit_probe",
}

ACCOUNT_KEYS = {
    "DEF50":"DEF50","E4M":"E4M","V5_E4_M200_TV15_CAP":"V5","C3":"C3",
    "PROP":"PIT300_ex688_EW_PROP","PIT300_ex688_EW_PROP":"PIT300_ex688_EW_PROP","INDEX":"CSI300_Index",
}

PORTFOLIOS = (("4b","portfolio_summary"),("4c","portfolio_summary"),("6a","target_vol_summary"))
YEARS = (("4b","yearly_returns"),("4c","yearly_returns"),("6a","target_vol_yearly"))
DRAWDOWNS = (("4b","drawdown_episodes"),("4c","drawdown_episodes"),("6a","target_vol_drawdowns"))
PLACEBOS = (("4b","timing_placebo_mc"),("4c","timing_placebo_mc"),("6a","target_vol_placebo_mc"))
PRIMARY = {
    "4b": ("PIT300_ex688", {"DEF50","C3","PROP","INDEX"}),
    "4c": ("ETF5", {"E4M"}),
    "6a": ("ETF5", {"V5_E4_M200_TV15_CAP"}),
}


@lru_cache(maxsize=64)
def _load(path, mtime_ns, size):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        if path.suffix==".json":
            return json.load(stream)
        return tuple({key:value if value not in ("","nan","NaN") else None for key,value in row.items()}
                     for row in csv.DictReader(stream))


def _file(settings, phase, stem, suffix="csv"):
    path = settings.reports_dir/PHASES[phase]/f"phase{phase}_{stem}.{suffix}"
    return _archive(path)


def _archive(path):
    stat = path.stat()
    return _load(path,stat.st_mtime_ns,stat.st_size)


def _records(settings, datasets, *, phase=None, key=None, pool=None):
    for source, stem in datasets:
        if phase is not None and phase!=source:
            continue
        for data in _file(settings,source,stem):
            account = ACCOUNT_KEYS.get(data["key"])
            if key is not None and key not in (data["key"],account):
                continue
            if pool is not None and data["pool"]!=pool:
                continue
            if phase is None and key is None and pool is None:
                preferred_pool,preferred_keys = PRIMARY[source]
                if data["pool"]!=preferred_pool or data["key"] not in preferred_keys:
                    continue
            yield dict(data,source=f"phase{source}",account=account,risk_label=risk_label(settings, account))


def portfolios(settings, *, window, capital, scenario, **filters):
    return [dict(row,capital_rmb=row["capital"]) for row in _records(settings,PORTFOLIOS,**filters)
            if row["window"]==window and int(row["capital"])==int(capital) and row["scenario"]==scenario]


def years(settings, **filters):
    return [dict(row,opening_nav_rmb=row["opening_nav"],closing_nav_rmb=row["closing_nav"])
            for row in _records(settings,YEARS,**filters)]


def drawdowns(settings, scope, **filters):
    result = []
    for row in _records(settings,DRAWDOWNS,**filters):
        if (row.get("scope") or row.get("window") or "W1")!=scope:
            continue
        recovered = row["recovery_date"] not in (None,"unrecovered")
        result.append(dict(row,scope=scope,recovered=recovered,
                           recovery_date=row["recovery_date"] if recovered else None))
    return result


def factor_court(settings, pool, window, factor):
    return [row for row in _file(settings,"4a","offensive_factor_court")
            if row["pool"]==pool and row["window"]==window and (factor is None or row["factor"]==factor)]


def placebos(settings, phase, window, key, include_draws):
    def filtered(source, rows):
        for row in rows:
            if row["window"]!=window or key is not None and row["key"]!=key or not include_draws and row["kind"]=="draw":
                continue
            metric = row["metric"]
            unit = "pct" if metric=="max_dd_pct" else "ratio" if metric else None
            # The v1 Placebo schema exposes timing, with roles used when the
            # archive has no separate timing label for the row.
            yield dict(row,source=source,metric_unit=unit,timing=row.get("timing") or row.get("role"))

    result = []
    if phase in (None, "6a"):
        path = settings.reports_dir / ADDENDUM / "phase7c_v5_placebo_mc.csv"
        try:
            result.extend(filtered("phase7c_addendum", _archive(path)))
        except FileNotFoundError:
            pass
    for source,stem in PLACEBOS:
        if phase is None or source==phase:
            result.extend(filtered(f"phase{source}", _file(settings,source,stem)))
    return result


def coverage(settings):
    return _file(settings,"6a","manifest","json")["market_input_audit"]
