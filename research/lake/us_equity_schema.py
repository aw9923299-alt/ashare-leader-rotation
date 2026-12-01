"""Raw SIP bars, corporate actions, and PIT factor contracts."""
from collections import defaultdict
from datetime import datetime, time, timezone
from math import isfinite
import re
from zoneinfo import ZoneInfo

import pyarrow as pa

from research.lake.phase21_storage import upsert
from research.lake.schemas import D, F, OHLC, S, schema

NY = ZoneInfo("America/New_York")
MINUTE = schema((S, "symbol"), (pa.timestamp("us", "UTC"), "ts_utc"), (D, "trading_date"),
                (pa.int8(), "session"), (F, OHLC+" volume vwap"), (pa.uint32(), "trades"), (S, "source"))
DAILY = schema((S, "symbol"), (D, "trading_date"), (F, OHLC+" volume vwap"), (S, "source"))
SPLITS = schema((S, "event_id symbol"), (D, "ex_date"), (F, "split_from split_to"), (S, "adj_type source"))
DIVIDENDS = schema((S, "event_id symbol"), (D, "ex_date"), (F, "cash_amount"), (S, "div_type currency source"))
FACTORS = schema((S,"symbol"), (D,"trading_date"), (F,"p_split p_total"))
US_DATA = {
    "us_raw_bars_1m": ("us_equity/raw_bars_1m/year=*/month=*/*.parquet", MINUTE),
    "us_raw_bars_1d": ("us_equity/raw_bars_1d/year=*/bars_1d.parquet", DAILY),
    "us_splits": ("us_equity/corp_actions/splits.parquet", SPLITS),
    "us_dividends": ("us_equity/corp_actions/dividends.parquet", DIVIDENDS),
    "us_daily_pit_factors": ("us_equity/derived/daily_pit_factors.parquet", FACTORS),
}


def symbol_code(value):
    value = value.upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9.-]{0,11}", value):
        raise ValueError("Invalid US equity symbol")
    return value


def session_at(stamp):
    local = stamp.astimezone(NY)
    clock = local.time()
    session = (0 if time(4) <= clock < time(9,30) else 1 if time(9,30) <= clock < time(16)
               else 2 if time(16) <= clock < time(20) else 3)
    return local.date(), session


def rth_close(current):
    """Regular NYSE clock, including the standard published annual half-days."""
    half_day = current.weekday()<5 and (
        (current.month,current.day) in {(7,3),(12,24)}
        or current.month==11 and current.weekday()==4 and 23<=current.day<=29
    )
    return time(13) if half_day else time(16)


def prices(opening, high, low, close, volume, vwap):
    o,h,l,c,v = map(float,(opening,high,low,close,volume))
    w = float(vwap) if vwap is not None else None
    if (any(not isfinite(x) or x<=0 for x in (o,h,l,c)) or h<max(o,c) or l>min(o,c)
            or not isfinite(v) or v<0 or w is not None and (not isfinite(w) or w<=0)):
        raise ValueError("Invalid US OHLCV or VWAP")
    return dict(open=o,high=h,low=l,close=c,volume=v,vwap=w)


def minute(symbol, stamp, trades, source, *ohlcv):
    if isinstance(stamp, str):
        stamp = datetime.fromisoformat(stamp.replace("Z","+00:00"))
    if stamp.tzinfo is None or stamp.second or stamp.microsecond:
        raise ValueError("US minute timestamp must be aware and aligned")
    stamp = stamp.astimezone(timezone.utc)
    current, session = session_at(stamp)
    n = int(trades)
    if not 0<=n<=2**32-1 or n!=float(trades):
        raise ValueError("Invalid US trade count")
    return dict(symbol=symbol_code(symbol),ts_utc=stamp,trading_date=current,session=session,
                trades=n,source=source,**prices(*ohlcv))


def daily_from_rth(rows):
    groups = defaultdict(list)
    for row in rows:
        if row["session"]==1 and row["ts_utc"].astimezone(NY).time()<rth_close(row["trading_date"]):
            groups[row["symbol"],row["trading_date"],row["source"]].append(row)
    for (symbol,current,source), group in sorted(groups.items()):
        group.sort(key=lambda row: row["ts_utc"])
        volume = sum(r["volume"] for r in group)
        w = (sum(r["vwap"]*r["volume"] for r in group)/volume
             if volume and all(r["vwap"] is not None for r in group) else None)
        yield dict(symbol=symbol,trading_date=current,source=source,open=group[0]["open"],close=group[-1]["close"],
                   high=max(r["high"] for r in group),low=min(r["low"] for r in group),volume=volume,vwap=w)


def write_minutes(root, rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["trading_date"]].append(row)
    for current, records in groups.items():
        path = root / f"us_equity/raw_bars_1m/year={current.year}/month={current.month:02}/{current}.parquet"
        upsert(path, MINUTE, ("symbol","ts_utc","source"), records)


def write_daily(root, rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["trading_date"].year].append(row)
    for year, records in groups.items():
        path = root / f"us_equity/raw_bars_1d/year={year}/bars_1d.parquet"
        upsert(path, DAILY, ("symbol","trading_date","source"), records)
