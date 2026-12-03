"""Run or review the capped, aggregate-only Phase 25 A-share gateway probe."""

import argparse
from calendar import monthrange
import csv
from datetime import date, datetime
import json
from math import ceil, isfinite
from pathlib import Path
import re
import sys
from time import perf_counter
from urllib.request import build_opener

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.integrity import require_runtime_guard
from research.lake.offline import dump, load
from research.v2.signed_baselines import signed_inputs
from scripts.phase19_market import request_failure
from tushare_client import NoRedirect, TushareClient, TushareError

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "reports/phase25_native_probe/native_gateway_probe.json"
MAX_REQUESTS = 16
INTERVAL = 1.5
START, END = date(2016, 1, 1), date(2026, 12, 3)
CODE = re.compile(r"[0-9]{6}\.(?:SH|SZ|BJ)")
SPECS = {
    "report_rc": ("report_date", 3000, "ts_code report_date org_name quarter op_rt np eps rating"),
    "forecast": ("ann_date", 3500, "ts_code ann_date end_date type p_change_min p_change_max net_profit_min net_profit_max"),
    "stk_holdertrade": ("ann_date", 3000, "ts_code ann_date holder_type in_de change_vol change_ratio after_share"),
    "margin_detail": ("trade_date", 6000, "trade_date ts_code rzye rzmre rqye rzrqye"),
}


def between(start, end, **parameters):
    return {"start_date": start, "end_date": end, **parameters}


def cases():
    return {
        "report_rc": {
            "recent_week": between("20261126", "20261203"),
            "recent_month": between("20261101", "20261203"),
            "anchor_2021": between("20210420", "20210427"),
            "anchor_2016": between("20160420", "20160427"),
        },
        "forecast": {
            "recent_period": {"period": "20260930"},
            "anchor_2021": {"period": "20211231"},
            "anchor_2016": {"period": "20161231"},
            "recent_announcements": between("20261001", "20261031"),
        },
        "stk_holdertrade": {
            "recent_month": between("20261101", "20261203"),
            "recent_quarter": between("20260901", "20261203"),
            "anchor_2021": between("20210601", "20210630"),
            "anchor_2016": between("20160601", "20160630"),
        },
        "margin_detail": {
            "recent_day": {"trade_date": "20261202"},
            "anchor_2021": {"trade_date": "20210601"},
            "anchor_2016": {"trade_date": "20160603"},
            "single_security": between("20200101", "20261202", ts_code="600036.SH"),
        },
    }


class RequestBudget:
    def __init__(self, transport):
        self.transport = transport
        self.count = 0

    def __call__(self, request, **kwargs):
        if self.count >= MAX_REQUESTS:
            raise TushareError("Probe request budget exhausted")
        self.count += 1
        return self.transport(request, **kwargs)


def evidence_date(value):
    stamp = str(value)
    if re.fullmatch(r"[0-9]{8}", stamp):
        try:
            return datetime.strptime(stamp, "%Y%m%d").date()
        except ValueError:
            return None
    return None


def missing_value(value):
    return (value is None or isinstance(value,float) and not isfinite(value)
            or isinstance(value,str) and value.strip().lower() in ("","null","none","nan","--"))


def summarize_rows(api, parameters, rows, members):
    date_field, guard, field_list = SPECS[api]
    fields = field_list.split()
    dates = [evidence_date(row[date_field]) for row in rows]
    period = parameters.get("period")
    exact_day = evidence_date(parameters.get("trade_date"))
    lo, hi = (evidence_date(parameters.get(p)) for p in ("start_date", "end_date"))
    stock = parameters.get("ts_code")
    present_dates = [d for d in dates if d is not None]
    outside = sum(
        (exact_day is not None and d != exact_day)
        or (lo is not None and d is not None and not lo <= d <= hi)
        or (period is not None and str(row["end_date"]) != period)
        or (stock is not None and row["ts_code"] != stock)
        for row, d in zip(rows, dates, strict=True)
    )
    codes = {code for row in rows if CODE.fullmatch(code := str(row["ts_code"]))}
    n = len(rows)
    status = ("empty" if not n else "scope_mismatch" if outside else "missing_pit_dates" if not present_dates
              else "at_or_above_guard" if n >= guard else "ok")
    out = dict(status=status, accepted_request=True, rows=n, unique_securities=len(codes),
               pit300_ex688_unique_securities=len(codes & members), guard_rows=guard, outside_scope_rows=outside,
               pit_date_field=date_field, valid_pit_dates=len(present_dates),
               first_date=min(present_dates).isoformat() if present_dates else None,
               last_date=max(present_dates).isoformat() if present_dates else None,
               null_rate={f: round(sum(missing_value(row[f]) for row in rows)/n,6)
                          if n else None for f in fields})
    if api == "stk_holdertrade":
        out["direction_counts"] = {side: sum(row["in_de"] == side for row in rows) for side in ("DE","IN")}
        out["direction_counts"]["other"] = n - sum(out["direction_counts"].values())
    return out


def probe_api(client, api, parameters, members):
    fields = SPECS[api][2].split()
    started = perf_counter()
    try:
        rows = client._frame(api, parameters, fields, api, retry=False)["rows"]
        result = summarize_rows(api, parameters, rows, members)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        sanitized, _ = request_failure(api, exc)
        result = dict(status="request_failed", accepted_request=False, **sanitized.diagnostic)
        if str(exc) == f"{api} 响应列与请求不一致":
            result["status"] = "schema_mismatch"
    return result | {"elapsed_seconds": round(perf_counter()-started, 3)}


def coverage_plan(api, results, members, sessions):
    days = (END-START).days+1
    linear = {"report_rc": (7, "market_archive_7_day_windows"),
              "stk_holdertrade": (30, "market_announcement_30_day_windows")}
    count, basis, confirmed, alternative = None, None, False, None
    if api in linear:
        size, basis = linear[api]
        recent = "recent_week" if api == "report_rc" else "recent_month"
        if results[recent]["status"] == "at_or_above_guard":
            size, basis = (3, "market_archive_3_day_seed_windows") if api == "report_rc" else (7, "market_announcement_7_day_seed_windows")
        count = ceil(days/size)
        confirmed = all(results[label]["status"] == "ok" for label in (recent, "anchor_2016", "anchor_2021"))
    elif api == "forecast":
        quarters = sum(START <= date(y,m,monthrange(y,m)[1]) <= END
                       for y in range(START.year,END.year+1) for m in (3,6,9,12))
        verified_period = all(results[label]["status"] == "ok" and results[label]["unique_securities"] > 1
                              for label in ("recent_period", "anchor_2016", "anchor_2021"))
        if verified_period:
            count, basis, confirmed = quarters, "marketwide_by_quarter", True
        else:
            count, basis = len(members), "single_security_announcement_range_not_probed"
    else:
        count, basis = len(sessions), "full_market_by_trading_day"
        confirmed = all(results[label]["status"] == "ok" for label in ("recent_day","anchor_2021","anchor_2016"))
        latest_range = results["single_security"]
        if latest_range["status"] == "ok":
            alternative = {"method":"one_range_per_historical_member", "requests":len(members),
                           "full_window_tested":False}
    accepted = any(r["accepted_request"] for r in results.values())
    usable = any(r["status"] in ("ok", "at_or_above_guard") for r in results.values())
    seconds = [r["elapsed_seconds"] for r in results.values() if r["status"] in ("ok","at_or_above_guard")]
    observed_interval = max(INTERVAL, sum(seconds)/len(seconds)) if seconds else None
    return dict(has_accepted_query=accepted, has_usable_rows=usable, sample_supports_plan=confirmed,
                historical_anchors={k: results[k]["status"] for k in ("anchor_2016","anchor_2021")},
                planned_requests=count if usable else None, planning_basis=basis,
                pacing_floor_seconds=round(max(count-1,0)*INTERVAL,1) if usable else None,
                estimated_seconds=round(count*observed_interval,1) if observed_interval and usable else None,
                estimate_scope="planned_base_requests_before_splits_retries_or_backfill_validation",
                alternative=alternative)


def universe(repo):
    paths, _ = signed_inputs(repo)
    with np.load(paths["PIT300"] / "pit_panel_snapshot.npz", allow_pickle=False) as panel:
        members = {str(c) for c, member in zip(panel["codes"],panel["is_csi300_pit"].any(axis=0),strict=True)
                   if member and not str(c).startswith(("688","689"))}
    with (repo/"data/calendar.csv").open(encoding="utf-8-sig", newline="") as stream:
        sessions = {d for row in csv.DictReader(stream) if START <= (d := date.fromisoformat(row["date"])) <= END}
    if not members or not sessions:
        raise ValueError("Missing signed historical roster or local calendar")
    owner = repo.with_name("ashare-leader-rotation")
    forward = owner/".docker_runtime/shadow/daypacks"/END.isoformat()/"calendar.json"
    if forward.is_file():
        days = {date.fromisoformat(d) for d in load(forward)["sessions"]}
        if (days and END in days and {d for d in days if d <= max(sessions)} ==
                {d for d in sessions if d >= min(days)}):
            sessions |= {d for d in days if d <= END}
    return members, sessions


def run_probe(client, budget, members, sessions):
    started = perf_counter()
    results = {}
    for api, requests in cases().items():
        samples = {name: probe_api(client, api, parameters, members) | {"parameters": parameters}
                   for name, parameters in requests.items()}
        results[api] = {"samples": samples, "historical_plan": coverage_plan(api,samples,members,sessions)}
    return dict(status="ok", market_http_requests=budget.count, request_limit=MAX_REQUESTS, interval_seconds=INTERVAL,
                elapsed_seconds=round(perf_counter()-started,2), universe="PIT300_ex688", historical_members=len(members),
                calendar_sessions=len(sessions), local_calendar_through=max(sessions).isoformat(), interfaces=results)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fetch", action="store_true")
    args = parser.parse_args()
    require_runtime_guard()
    if not args.fetch:
        with forbid_http() as network:
            if not REPORT.is_file():
                print(json.dumps({"status":"no_saved_probe",**network}))
                return 1
            print(json.dumps(dict(load(REPORT), review_market_http_requests=network["market_http_requests"]),
                             ensure_ascii=False))
        return 0
    if REPORT.exists() or REPORT.is_symlink() or REPORT.parent.resolve() != REPORT.parent:
        print(json.dumps({"status":"report_exists_or_invalid","market_http_requests":0}))
        return 1
    budget = RequestBudget(build_opener(NoRedirect()).open)
    try:
        members, sessions = universe(ROOT)
        owner = ROOT.with_name("ashare-leader-rotation")
        client = TushareClient(ROOT if (ROOT/".env").is_file() else owner, transport=budget, request_interval=INTERVAL)
        if not client.configured:
            raise ValueError("Missing market settings")
        result = run_probe(client,budget,members,sessions)
        dump(REPORT,result)
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        print(json.dumps(dict(status="failed",error_type=type(exc).__name__,market_http_requests=budget.count)))
        return 1
    print(json.dumps(result,ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
