"""Operate the US dual-source lake under an explicit provider invocation."""
from datetime import timedelta

from research.lake.cn_futures import register_futures
from research.lake.phase21_storage import open_catalog, register_phase20, require_unique, upsert, watermark
from research.lake.us_equity_schema import DIVIDENDS, SPLITS, daily_from_rth, symbol_code, write_daily, write_minutes
from research.lake.us_pit_factors import audit_us_lake_quality, rebuild_us_daily_pit_factors


def synchronize_us(root, provider, symbols, start, end, timeframe, *, corp_backfill_days=7, flat=False):
    symbols = tuple(sorted({symbol_code(s) for s in symbols}))
    if not symbols or start>end or corp_backfill_days<0 or timeframe not in ("1d","1m","both"):
        raise ValueError("Invalid US synchronization parameters")
    if flat and provider.name!="massive":
        raise ValueError("Flat Files belong to Massive")
    # Minute data always supplies RTH reference closes, including for daily-only studies.
    include_minutes = timeframe in ("1m","both")
    quote_start = start-timedelta(days=10)
    corp_start = min(start,end-timedelta(days=corp_backfill_days))
    counts = dict(raw_bars_1d=0,splits=0,dividends=0,daily_pit_factors=0)
    if include_minutes:
        counts["raw_bars_1m"] = 0
    last = {}
    with open_catalog(root) as conn:
        try:
            register_phase20(conn,root)
            register_futures(conn,root)
            for chunk in provider.minutes(symbols,quote_start,end,conn,flat=flat):
                require_unique(chunk,("symbol","ts_utc","source"))
                if any(r["symbol"] not in symbols or r["source"]!=provider.name
                       or not quote_start<=r["trading_date"]<=end for r in chunk):
                    raise ValueError("US bar outside requested source, symbols or dates")
                daily = list(daily_from_rth(chunk))
                write_daily(root,daily)
                counts["raw_bars_1d"] += len(daily)
                last["raw_bars_1d"] = max((r["trading_date"] for r in daily),default=last.get("raw_bars_1d"))
                minutes = [r for r in chunk if r["trading_date"]>=start]
                if include_minutes:
                    write_minutes(root,minutes)
                    counts["raw_bars_1m"] += len(minutes)
                    last["raw_bars_1m"] = max((r["trading_date"] for r in minutes),default=last.get("raw_bars_1m"))
            if not counts["raw_bars_1d"]:
                raise ValueError("Provider returned no RTH bars")
            actions = {True:{},False:{}}
            for is_split,record in provider.actions(symbols,corp_start,end):
                if (record["symbol"] not in symbols or record["source"]!=provider.name
                        or not corp_start<=record["ex_date"]<=end):
                    raise ValueError("US corporate action outside requested source, symbols or dates")
                existing = actions[is_split].setdefault(record["event_id"],record)
                if existing!=record:
                    raise ValueError("Conflicting corporate action event identity")
            for is_split, key, fields in ((True,"splits",SPLITS),(False,"dividends",DIVIDENDS)):
                records = list(actions[is_split].values())
                path = root / f"us_equity/corp_actions/{key}.parquet"
                upsert(path,fields,("event_id",),records)
                counts[key] = len(records)
                last[key] = max((r["ex_date"] for r in records),default=None)
            counts["daily_pit_factors"] = rebuild_us_daily_pit_factors(root,conn,changed_from=min(quote_start,corp_start))
            last["daily_pit_factors"] = conn.execute("SELECT max(trading_date) FROM v_us_daily_pit_factors").fetchone()[0]
            conn.execute("""
                INSERT INTO dim_security
                SELECT symbol,symbol,min(trading_date),NULL,NULL FROM v_us_selected_1d
                WHERE symbol NOT IN (SELECT security_id FROM dim_security)
                GROUP BY symbol
            """)
            findings = audit_us_lake_quality(conn)
        except Exception:
            for key in counts:
                watermark(conn,f"us_equity/{provider.name}/{key}",None,status="failed")
            raise
        for key,size in counts.items():
            watermark(conn,f"us_equity/{provider.name}/{key}",last.get(key),
                      status="audit_findings" if key=="daily_pit_factors" and findings else "ok" if size else "empty",
                      rows=size,requested_through=end.isoformat())
    return counts,findings
