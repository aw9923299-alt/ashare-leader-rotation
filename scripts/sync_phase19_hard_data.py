"""Explicitly collect warehouse totals, USD/CNH and SGE gold into the observer WAL."""

import argparse
from datetime import date, datetime, timedelta
import json
from math import isfinite
import os
from pathlib import Path
import re
import sqlite3
import sys
from unicodedata import normalize
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile
from zoneinfo import ZoneInfo

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.config import ROOT, Settings
from backend.app.db import read_snapshot
from backend.app.services.phase19_storage import observer_path
from scripts.phase19_market import MarketDispatch, MarketRequestError
from tushare_client import TushareError

WSR = ("trade_date", "symbol", "fut_name", "warehouse", "pre_vol", "vol", "vol_chg", "unit")
WSR_CLASSIFIERS = ("year", "grade", "brand", "place", "is_ct")
WSR_DETAILS = (*WSR, "wh_id", "area", *WSR_CLASSIFIERS)
WSR_LIMIT = 1000
FX = ("ts_code", "trade_date", "bid_close", "ask_close")
GOLD = ("ts_code", "trade_date", "close", "vol")
PRODUCTS = {"CU": "SHF", "AL": "SHF", "LH": "DCE"}
GOLD_CODES = {"AU99.99", "AU99.95", "AU100G", "AU50G", "AU99.5"}


def warehouse_site(row, name):
    """Identify a published site and the separately reported receipt categories."""
    site = str(row.get("wh_id") or "").strip() or name
    qualifiers = tuple("" if row.get(key) is None else str(row[key]).strip() for key in WSR_CLASSIFIERS)
    return site, str(row.get("area") or "").strip(), qualifiers


def warehouse_scope(rows, product, exchange):
    if product != "CU" or exchange not in {"SHF", "SHFE"}:
        return rows
    # Some Tushare responses use CU for both SHFE copper and INE bonded copper.
    international = re.compile(r"国际|保税|(?<![A-Z])BC(?![A-Z])")
    return [row for row in rows if not international.search(normalize("NFKC", row.get("fut_name") or "").upper())]


class WarehouseLimit(ValueError):
    pass


class WarehouseEvidenceError(ValueError):
    pass


def numeric(value):
    try:
        value = float(value)
        return value if isfinite(value) and value >= 0 else None
    except (TypeError, ValueError):
        return None


def warehouse(rows, day, code, *, products=PRODUCTS, identity=None, czce_workbook=None, ine_report=None):
    if len(rows) >= WSR_LIMIT:
        raise WarehouseLimit("Warehouse response may be truncated")
    exchange = products[code]
    product = code + r"(?:\.(?:" + exchange + ("|SHFE" if exchange == "SHF" else "") + r"))?"
    evidence = None
    if czce_workbook is not None:
        from research.lake.czce_warehouse import PICKUP_PRODUCTS, reconcile_pickups

        if code in PICKUP_PRODUCTS:
            stamp = date.fromisoformat(day)
            try:
                rows, evidence = reconcile_pickups(rows,stamp,code,czce_workbook)
            except (OSError, ValueError, KeyError, TypeError, IndexError, BadZipFile, ParseError) as exc:
                raise WarehouseEvidenceError(
                    f"czce_pickup_evidence_rejected:{code}:{stamp}:{type(exc).__name__}"
                ) from None
            if evidence is not None and identity is None:
                identity = warehouse_site
    distinct, names = {}, {}
    for row in rows:
        name = (row["warehouse"] or "").strip()
        unit = (row["unit"] or "").strip()
        volume = numeric(row["vol"])
        if (row["trade_date"] != day or not re.fullmatch(product, row["symbol"] or "", re.IGNORECASE)
                or not name or name in {"合计", "小计", "总计", "总量", "全部", "Total"}
                or not unit or len(unit) > 16 or volume is None):
            continue
        key = name if identity is None else identity(row, name)
        if key in distinct and distinct[key] != (volume, unit):
            raise ValueError("Conflicting warehouse totals")
        distinct[key] = volume, unit
        names[key] = name
    if distinct:
        units = {unit for _, unit in distinct.values()}
        unit_evidence = None
        from research.lake.ine_warehouse import STOCK_UNITS, verify_stock_units

        if code in STOCK_UNITS:
            expected_unit = STOCK_UNITS[code][2]
            if "吨" in units and units <= {expected_unit, "吨"}:
                positive_units = {unit for volume, unit in distinct.values() if volume > 0}
                if positive_units == {expected_unit}:
                    units = {expected_unit}
                elif ine_report is None:
                    raise ValueError("Mixed warehouse units or unverified tonne label")
                else:
                    stamp = date.fromisoformat(day)
                    observed = [(names[key], volume) for key, (volume, _) in distinct.items() if volume > 0]
                    try:
                        unit_evidence = verify_stock_units(ine_report(stamp), stamp, observed, code)
                    except (OSError, ValueError, KeyError, TypeError) as exc:
                        raise WarehouseEvidenceError(
                            f"ine_warehouse_evidence_rejected:{code}:{stamp}:{type(exc).__name__}"
                        ) from None
                    units = {expected_unit}
        if len(units) != 1:
            raise ValueError("Mixed warehouse units")
        total = sum(value for value, _ in distinct.values())
        details = {"warehouses": len(distinct)}
        if unit_evidence is not None:
            details["unit_evidence"] = unit_evidence
        if evidence is not None:
            if total != evidence["verified_total"]:
                raise WarehouseEvidenceError(f"czce_pickup_daily_total_differs:{code}:{stamp}")
            details["pickup_evidence"] = evidence
        return total, units.pop(), details
    return None


def fx(rows, day):
    prices = set()
    for row in rows:
        if row["trade_date"] == day and row["ts_code"] == "USDCNH.FXCM":
            quotes = [value for side in ("bid_close", "ask_close") if (value := numeric(row[side]))]
            if quotes:
                prices.add((sum(quotes) / len(quotes), len(quotes)))
    if len(prices) > 1:
        raise ValueError("Conflicting FX prices")
    if prices:
        value, sides = prices.pop()
        return value, "CNH/USD", {"quote_sides": sides}
    return None


def gold(rows, day):
    valid = {(code, close, numeric(row["vol"]) or 0.) for row in rows
             if row["trade_date"] == day and (code := (row["ts_code"] or "").upper()) in GOLD_CODES
             and (close := numeric(row["close"]))}
    if not valid:
        return None
    if len({code for code, _, _ in valid}) != len(valid):
        raise ValueError("Conflicting SGE prices")
    code, close, _ = max(valid, key=lambda row: (row[0] == "AU99.99", row[2], row[0]))
    return close, "元/克", {"contract": code}


def missing_observations(settings, sessions):
    from backend.app.services.hard_data_service import DATABASE, FEEDS

    expected = {(feed, day) for day in sessions for feed in FEEDS}
    path = observer_path(settings, DATABASE)
    if expected and path.is_file():
        with read_snapshot(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hard_data_series'").fetchone():
                expected.difference_update(tuple(row) for row in db.execute(
                    "SELECT feed_key, trade_date FROM hard_data_series WHERE trade_date BETWEEN ? AND ?",
                    (min(sessions), max(sessions))))
    return expected


def fetch_observation(market, feed, stamp):
    if feed.endswith("_WSR"):
        code = feed.removesuffix("_WSR")
        rows = market.fetch("fut_wsr", {"trade_date": stamp, "symbol": code}, WSR_DETAILS)
        if len(rows) >= WSR_LIMIT:
            raise WarehouseLimit("Warehouse response may be truncated")
        return warehouse(warehouse_scope(rows, code, PRODUCTS[code]), stamp, code, identity=warehouse_site)
    if feed == "USDCNH":
        return fx(market.fetch("fx_daily", {"ts_code": "USDCNH.FXCM", "trade_date": stamp}, FX), stamp)
    return gold(market.fetch("sge_daily", {"trade_date": stamp}, GOLD), stamp)


def synchronize(settings, end, days, market, *, missing=None, refresh_sessions=()):
    from backend.app.services.hard_data_service import FEEDS, write_series

    if missing is None:
        window = (end - timedelta(days=offset) for offset in range(days))
        refresh_sessions = (day.isoformat() for day in window if day.weekday() < 5)
    observations = set(missing or ()) | {(feed, day) for day in refresh_sessions for feed in FEEDS}
    feed_order = {feed: index for index, feed in enumerate(FEEDS)}

    records, failed_feeds = [], {}
    had_error = False
    for feed, day in sorted(observations, key=lambda item: (item[1], feed_order[item[0]])):
        detail = dict(trade_date=day)
        try:
            result = fetch_observation(market, feed, day.replace("-", ""))
        except WarehouseLimit:
            had_error = True
            detail.update(reason="warehouse_response_may_be_truncated", row_limit=WSR_LIMIT)
        except MarketRequestError as exc:
            had_error = True
            detail.update(reason="market_request_failed", **exc.diagnostic)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            had_error = True
            detail.update(reason="feed_unavailable_or_invalid", error_type=type(exc).__name__)
        else:
            if result is not None:
                records.append((feed, day, *result))
                continue
            detail.update(reason="no_admissible_observation")
        failed_feeds.setdefault(feed, []).append(detail)
    if records:
        status = "partial" if failed_feeds else "ok"
    else:
        status = "failed" if had_error else "empty" if failed_feeds else "ok"
    write_series(settings, end, records, status, market.requests)
    return dict(status=status, rows=len(records), failed_feeds=failed_feeds, market_http_requests=market.requests)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    days = parser.add_mutually_exclusive_group()
    days.add_argument("--days", type=int, default=5)
    days.add_argument("--backfill-days", type=int)
    parser.add_argument("--date", type=date.fromisoformat)
    args = parser.parse_args()
    count = args.backfill_days if args.backfill_days is not None else args.days
    if not 1 <= count <= 60:
        parser.error("days must be between 1 and 60")
    end = args.date or datetime.now(ZoneInfo("Asia/Shanghai")).date()
    market = None
    try:
        if not os.environ.get("PHASE7A_DIR"):
            raise ValueError("Explicit observer runtime required")
        market = MarketDispatch(ROOT)
        result = synchronize(Settings.from_env(), end, count, market)
    except (TushareError, ValueError, OSError, sqlite3.Error):
        result = dict(status="failed", market_http_requests=market.requests if market else 0)
    print(json.dumps(result, ensure_ascii=False))
    return int(result["status"] in {"failed", "partial"})


if __name__ == "__main__":
    raise SystemExit(main())
