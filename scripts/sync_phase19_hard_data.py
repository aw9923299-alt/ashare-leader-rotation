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
from zoneinfo import ZoneInfo

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.config import ROOT, Settings
from scripts.phase19_market import MarketDispatch
from tushare_client import TushareError

WSR = ("trade_date", "symbol", "fut_name", "warehouse", "pre_vol", "vol", "vol_chg", "unit")
FX = ("ts_code", "trade_date", "bid_close", "ask_close")
GOLD = ("ts_code", "trade_date", "close", "vol")
PRODUCTS = {"CU": "SHF", "AL": "SHF", "LH": "DCE"}
GOLD_CODES = {"AU99.99", "AU99.95", "AU100G", "AU50G", "AU99.5"}


def numeric(value):
    try:
        value = float(value)
        return value if isfinite(value) and value >= 0 else None
    except (TypeError, ValueError):
        return None


def warehouse(rows, day, code, *, products=PRODUCTS, identity=None):
    if len(rows) >= 1500:
        raise ValueError("Warehouse response may be truncated")
    exchange = products[code]
    product = code + r"(?:\.(?:" + exchange + ("|SHFE" if exchange == "SHF" else "") + r"))?"
    distinct = {}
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
    if distinct:
        units = {unit for _, unit in distinct.values()}
        if len(units) != 1:
            raise ValueError("Mixed warehouse units")
        return sum(value for value, _ in distinct.values()), units.pop(), {"warehouses": len(distinct)}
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


def synchronize(settings, end, days, market):
    from backend.app.services.hard_data_service import write_series

    records, failed = [], False
    try:
        for offset in range(days - 1, -1, -1):
            day = end - timedelta(days=offset)
            if day.weekday() >= 5:
                continue
            stamp = day.strftime("%Y%m%d")
            for code in PRODUCTS:
                rows = market.fetch("fut_wsr", {"trade_date": stamp, "symbol": code}, WSR)
                if result := warehouse(rows, stamp, code):
                    records.append((code + "_WSR", day.isoformat(), *result))
            rows = market.fetch("fx_daily", {"ts_code": "USDCNH.FXCM", "trade_date": stamp}, FX)
            if result := fx(rows, stamp):
                records.append(("USDCNH", day.isoformat(), *result))
            rows = market.fetch("sge_daily", {"trade_date": stamp}, GOLD)
            if result := gold(rows, stamp):
                records.append(("SGE_GOLD", day.isoformat(), *result))
    except (TushareError, ValueError):
        failed = True
    status = "partial" if failed and records else "failed" if failed else "ok" if records else "empty"
    write_series(settings, end, records, status, market.requests)
    return dict(status=status, rows=len(records), market_http_requests=market.requests)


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
