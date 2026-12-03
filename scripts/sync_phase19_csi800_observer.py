"""Seed or explicitly synchronize the CSI 800 monthly paper observer."""

import argparse
from bisect import bisect_left
import csv
from datetime import date
import hashlib
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
import sys

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.config import ROOT, Settings
from backend.app.db import read_snapshot
from backend.app.services.csi800_observer_service import cache_keys, publish, put_market, replay_inputs
from backend.app.services.phase19_offline import forbid_http
from research.v2.phase19_csi800_observer import FIELDS, FLOW_FIELDS, NOMINAL_RMB, big_net, observe
from scripts.phase19_market import MarketDispatch, MarketRequestError
from tushare_client import TushareError

FREEZE = "2026-11-20"
HISTORY = 65
SEED_HASH = "b55225859a2c6059472fe30d1a310e651ab4b6f81eebb42602d18ea0c6f89d3f"
CODE = re.compile(r"(?:00\d{4}\.SZ|30\d{4}\.SZ|60\d{4}\.SH)")
QUOTES = ("open", "close", "pre_close", "amount")
BASIC = ("pe_ttm", "dv_ttm", "turnover_rate_f")
APIS = {
    "daily": QUOTES, "daily_basic": BASIC, "adj_factor": ("adj_factor",),
    "moneyflow": (*FLOW_FIELDS, "net_mf_amount"),
}
SYNC_ERRORS = (TushareError, ValueError, OSError, sqlite3.Error, KeyError, TypeError, IndexError)


def numeric(value):
    return float(value) if value is not None and value != "" and isfinite(float(value)) else None


def iso(text):
    return date.fromisoformat(str(text)).isoformat()


def collect_daily_feed(market, name, fields, stamp):
    try:
        rows = market.fetch(name, {"trade_date": stamp}, ("ts_code", "trade_date", *fields))
        if not rows or len(rows) >= 6000:
            raise ValueError("Bulk market section empty or potentially truncated")
        accepted = {}
        for row in rows:
            code = row["ts_code"]
            if row["trade_date"] != stamp or code in accepted:
                raise ValueError("Bulk market section crossed the requested identity")
            accepted[code] = row
        return accepted
    except MarketRequestError:
        raise
    except SYNC_ERRORS as exc:
        raise MarketRequestError(name, type(exc).__name__) from None


def collect_day(market, day):
    stamp = day.replace("-", "")
    feeds = {name: collect_daily_feed(market, name, fields, stamp) for name, fields in APIS.items()}
    result = {}
    for code in feeds["daily"].keys() | feeds["adj_factor"].keys():
        if not CODE.fullmatch(code):
            continue
        quote = feeds["daily"].get(code)
        bar = [numeric(quote[k]) for k in QUOTES] if quote else [None] * len(QUOTES)
        if quote and (any(value is None or value <= 0 for value in bar[:3]) or bar[3] is None or bar[3] < 0):
            raise ValueError("Bulk open quote failed admission")
        adj = numeric(feeds["adj_factor"].get(code, {}).get("adj_factor"))
        if adj is not None and adj <= 0:
            raise ValueError("Invalid bulk adjustment factor")
        vals = [numeric(feeds["daily_basic"].get(code, {}).get(k)) for k in BASIC]
        flow = feeds["moneyflow"].get(code, {})
        big = numeric(big_net([numeric(flow.get(k)) for k in FLOW_FIELDS]))
        result[code] = [*bar, adj, *vals, big, None, None]
    if not any(bar[0] is not None for bar in result.values()):
        raise ValueError("Bulk equity quotes unavailable")
    return result


def collect_month(market, days, month):
    cutoff = next((d for d in reversed(days) if d[:7] < month), None)
    if cutoff is None:
        raise ValueError("No previous trading month for the membership")
    stamp = cutoff.replace("-", "")
    union = set()
    for index, count in (("000300.SH", 300), ("000905.SH", 500)):
        rows = market.fetch("index_weight", dict(index_code=index, start_date=stamp[:6] + "01", end_date=stamp),
                            ("index_code", "con_code", "trade_date", "weight"))
        known = [row["con_code"] for row in rows if row["trade_date"] == stamp and row["index_code"] == index
                 and (numeric(row["weight"]) or 0) > 0]
        codes = set(known)
        if len(rows) >= 5000 or len(known) != count or len(codes) != count or union & codes:
            raise ValueError("Official month-end component counts did not match")
        union.update(codes)
    return sorted(code for code in union if CODE.fullmatch(code))


def seed(settings, directory):
    manifest = (directory / "pit_csi800_manifest.json").read_bytes()
    if hashlib.sha256(manifest).hexdigest() != SEED_HASH:
        raise ValueError("Signed CSI 800 compiler manifest mismatch")
    evidence = json.loads(manifest)
    if evidence["status"] != "verified" or iso(evidence["freeze"]) != FREEZE:
        raise ValueError("CSI 800 compiler freeze mismatch")
    panel_file, flow_file = (directory / f"pit_csi800_{name}.npz" for name in ("panel", "moneyflow"))
    for path in (panel_file, flow_file):
        with path.open("rb") as source:
            if hashlib.file_digest(source, "sha256").hexdigest() != evidence["compiled_sha256"][path.name]:
                raise ValueError("Signed CSI 800 input digest mismatch")
    with np.load(panel_file, allow_pickle=False) as p, np.load(flow_file, allow_pickle=False) as f:
        days, codes = [iso(day) for day in p["dates"]], p["codes"]
        if (not np.array_equal(p["dates"], f["dates"]) or not np.array_equal(codes, f["codes"])
                or days[-1] != FREEZE or days != sorted(set(days))):
            raise ValueError("Seed panel and moneyflow axes mismatch")
        selected = slice(-HISTORY, None)
        lookup = np.flatnonzero([bool(CODE.fullmatch(code)) for code in codes])
        fields = {k: p[k][selected].copy() for k in FIELDS if k != "big_net"}
        fields["big_net"] = big_net([f[k][selected].copy() for k in FLOW_FIELDS])
        opened, mask = p["is_open"][selected], p["is_csi800_pit"][selected]
        market_days, memberships = {}, {}
        for i, day in enumerate(days[selected]):
            month = day[:7]
            codes_today = codes[lookup[mask[i, lookup]]].tolist()
            if not codes_today or memberships.setdefault(month, codes_today) != codes_today:
                raise ValueError("Signed CSI 800 membership moved within a month")
            market_days[day] = {
                str(codes[j]): [numeric(fields[k][i, j]) if opened[i, j] or k == "adj_factor" else None
                                for k in FIELDS]
                for j in lookup
            }
    put_market(settings, market_days, memberships)
    return {"status": "seeded", "sessions": len(market_days), "market_http_requests": 0}


def signed_inputs(settings, stop):
    if not settings.database.is_file():
        raise ValueError("Read-only admitted main ledger missing")
    with (ROOT / "data/index.csv").open(encoding="utf-8", newline="") as source:
        index = {row["date"]: float(row["close"]) for row in csv.DictReader(source) if row["date"] <= stop}
    actions, limits, etf = {}, {}, {}
    with read_snapshot(settings.database) as db:
        for d, packed in db.execute("SELECT day,parts FROM sessions WHERE day<=? ORDER BY day", (stop,)):
            data = json.loads(packed)
            quote = data["etf_quotes"]["rows"].get("510500.SH", {})
            if quote.get("close") and quote.get("adj_factor"):
                etf[d] = float(quote["close"]) * float(quote["adj_factor"])
            if d <= FREEZE:
                continue
            index[d] = float(data["index_quote"]["row"]["close"])
            actions[d] = [
                (row["code"], dict(holder_cash=row["holder_cash"], ref_cash=row["ref_cash"], bonus=row["bonus"],
                                   pay_date=row.get("pay_date"), div_listdate=row.get("share_date"))
                 if row["type"] == "ex" else None)
                for row in data["stocks_actions"]["events"]
            ]
            limits[d] = {c: (row["up_limit"], row["down_limit"]) for c, row in data["stocks_opening"]["rows"].items()
                         if row["status"] == "open" and row.get("up_limit") and row.get("down_limit")}
        e4m = dict(db.execute("SELECT day,nav_cents FROM daily WHERE day<=? AND account='E4M' AND capital=?",
                              (stop, NOMINAL_RMB)).fetchall())
    return index, actions, limits, e4m, etf


def failure(exc, stage, market, failed_api=None):
    diagnostic = dict(exc.diagnostic) if isinstance(exc, MarketRequestError) else {"error_type": type(exc).__name__}
    return dict(status="failed", stage=stage, failed_api=diagnostic.pop("api", failed_api),
                market_http_requests=market.requests if market else 0, **diagnostic)


def synchronize(settings, stop, market):
    stage = "load_inputs"
    failed_api = None
    try:
        with forbid_http():
            index, actions, limits, e4m, etf = signed_inputs(settings, stop)
            calendar = sorted(index)
            cached_days, cached_months, first = cache_keys(settings)
        if len(calendar) < HISTORY or calendar[-1] <= FREEZE or (first and first > calendar[-1]):
            return dict(status="awaiting_first_snapshot", market_http_requests=market.requests)
        first = first or calendar[-1]
        start = bisect_left(calendar, first)
        if start < HISTORY - 1 or calendar[start] != first:
            raise ValueError("Incomplete admitted history before observer enrollment")
        days = calendar[start - HISTORY + 1:]
        stage, failed_api = "collect_month", "index_weight"
        for month in sorted({day[:7] for day in calendar[start - 1:]} - cached_months):
            members = collect_month(market, calendar, month)
            with forbid_http():
                put_market(settings, {}, {month: members})
        stage, failed_api = "collect_day", None
        for day in days:
            if day not in cached_days:
                rows = collect_day(market, day)
                with forbid_http():
                    put_market(settings, {day: rows}, {})
        stage = "observe"
        with forbid_http():
            bars, members = replay_inputs(settings, days[0], days[-1])
            for day, evidence in limits.items():
                for code, pair in evidence.items():
                    if code in bars.get(day, {}):
                        bars[day][code][-2:] = pair
            result = observe(days, bars, members, index, actions, e4m, etf, first)
            publish(settings, first, result)
        return dict(status=result.status, as_of=result.as_of, holdings=len(result.holdings),
                    market_http_requests=market.requests)
    except SYNC_ERRORS as exc:
        return failure(exc, stage, market, failed_api)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat)
    parser.add_argument("--seed-from-compiled", nargs="?", type=Path, const=ROOT / "data/pit_phase18b/compiled")
    args = parser.parse_args()
    market = None
    stage = "configure"
    try:
        if not os.environ.get("PHASE7A_DIR"):
            raise ValueError("Explicit observer runtime required")
        settings = Settings.from_env()
        if args.seed_from_compiled:
            stage = "seed"
            with forbid_http():
                result = seed(settings, args.seed_from_compiled)
        else:
            market = MarketDispatch(ROOT)
            result = synchronize(settings, (args.date or date.today()).isoformat(), market)
    except SYNC_ERRORS as exc:
        result = failure(exc, stage, market)
    print(json.dumps(result, default=str, ensure_ascii=False))
    return int(result["status"] in {"failed", "awaiting_evidence"})


if __name__ == "__main__":
    raise SystemExit(main())
