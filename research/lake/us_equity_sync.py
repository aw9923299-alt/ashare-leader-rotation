"""Operate the US dual-source lake under an explicit provider invocation."""
from datetime import date, timedelta
from hashlib import sha256
from pathlib import PurePosixPath

from research.lake.cn_futures import register_futures
from research.lake.offline import dump, load
from research.lake.phase21_storage import open_catalog, register_phase20, require_unique, upsert, watermark
from research.lake.us_equity_schema import DIVIDENDS, SPLITS, daily_from_rth, symbol_code, write_daily, write_minutes
from research.lake.us_pit_factors import audit_us_lake_quality, rebuild_us_daily_pit_factors
from research.lake.us_providers import windows


def _window_receipt(root, path, expected, datasets):
    try:
        receipt = load(path)
        if any(receipt.get(key) != value for key, value in expected.items()):
            return None
        for key in datasets:
            count = receipt["rows"][key]
            last = receipt["last_dates"][key]
            if type(count) is not int or count < 0 or bool(count) != bool(last):
                return None
            if last and not expected["left"] <= date.fromisoformat(last).isoformat() <= expected["right"]:
                return None
        parts = receipt["partitions"]
        if not isinstance(parts, list) or bool(parts) != any(receipt["rows"][key] for key in datasets):
            return None
        for name in parts:
            relative = PurePosixPath(name)
            if (len(relative.parts) < 3 or relative.parts[0] != "us_equity"
                    or relative.parts[1] not in datasets or ".." in relative.parts
                    or relative.suffix != ".parquet" or not (root / relative).is_file()):
                return None
        return receipt
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _sync_window(root, provider, symbols, start, left, right, conn, *, timeframe, flat, expected):
    rows = [r for chunk in provider.minutes(symbols, left, right, conn, flat=flat) for r in chunk]
    require_unique(rows, ("symbol", "ts_utc", "source"))
    if any(r["symbol"] not in symbols or r["source"] != provider.name
           or not left <= r["trading_date"] <= right for r in rows):
        raise ValueError("US bar outside requested source, symbols or dates")
    daily = list(daily_from_rth(rows))
    write_daily(root, daily)
    datasets = {"raw_bars_1d": daily}
    parts = {f"us_equity/raw_bars_1d/year={row['trading_date'].year}/bars_1d.parquet" for row in daily}
    if timeframe in ("1m", "both"):
        minute = [r for r in rows if r["trading_date"] >= start]
        write_minutes(root, minute)
        datasets["raw_bars_1m"] = minute
        for row in minute:
            current = row["trading_date"]
            parts.add(f"us_equity/raw_bars_1m/year={current.year}/month={current.month:02}/{current}.parquet")
    return expected | {
        "rows": {key: len(records) for key, records in datasets.items()},
        "last_dates": {key: str(max(r["trading_date"] for r in records)) if records else None
                       for key, records in datasets.items()},
        "partitions": sorted(parts),
    }


def synchronize_us(root, provider, symbols, start, end, timeframe, *, corp_backfill_days=7, flat=False, resume=False,
                   on_progress=None):
    symbols = tuple(sorted({symbol_code(s) for s in symbols}))
    if not symbols or start>end or corp_backfill_days<0 or timeframe not in ("1d","1m","both"):
        raise ValueError("Invalid US synchronization parameters")
    if provider.name not in {"alpaca", "massive"} or flat and provider.name!="massive":
        raise ValueError("Invalid US provider or Flat Files mode")
    # Minute data always supplies RTH reference closes, including for daily-only studies.
    include_minutes = timeframe in ("1m","both")
    quote_start = start-timedelta(days=10)
    corp_start = min(start,end-timedelta(days=corp_backfill_days))
    counts = dict(raw_bars_1d=0,splits=0,dividends=0,daily_pit_factors=0)
    if include_minutes:
        counts["raw_bars_1m"] = 0
    datasets = ("raw_bars_1d", "raw_bars_1m") if include_minutes else ("raw_bars_1d",)
    symbol_hash = sha256(",".join(symbols).encode("ascii")).hexdigest()
    last = {}
    quote_windows = tuple(windows(quote_start, end, 7))
    bar_stage = "拉取美股 SIP 分钟线"
    if on_progress:
        on_progress(bar_stage, 0, len(quote_windows), "准备行情窗口")
    with open_catalog(root) as conn:
        try:
            register_phase20(conn,root)
            register_futures(conn,root)
            for completed, (left, right) in enumerate(quote_windows, 1):
                path = root / "us_equity/checkpoints" / provider.name / f"{left}_{right}.json"
                expected = dict(symbols_sha256=symbol_hash, left=str(left), right=str(right),
                                timeframe=timeframe, minute_start=str(start), flat_files=flat)
                receipt = _window_receipt(root, path, expected, datasets) if resume and right < end else None
                cached = receipt is not None
                if not cached:
                    # An interrupted refresh must not leave an earlier receipt valid.
                    path.unlink(missing_ok=True)
                    receipt = _sync_window(root, provider, symbols, start, left, right, conn,
                                           timeframe=timeframe, flat=flat, expected=expected)
                    dump(path, receipt)
                for key in datasets:
                    counts[key] += receipt["rows"][key]
                    if receipt["last_dates"][key]:
                        last[key] = date.fromisoformat(receipt["last_dates"][key])
                if on_progress:
                    on_progress(bar_stage, completed, len(quote_windows),
                                "命中续传回执" if cached else "行情窗口已落盘",
                                {"current_item": f"{left} 至 {right}", "cached": cached})
            if not counts["raw_bars_1d"]:
                raise ValueError("Provider returned no RTH bars")
            # Corporate actions, including the backfill tail, always query the provider.
            stage = "同步拆合股与分红事件"
            if on_progress:
                on_progress(stage, 0, 2, "读取公司行为")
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
            if on_progress:
                on_progress(stage, 2, 2, "拆合股和分红已落盘")
            stage = "重建 DuckDB PIT 复权基底"
            if on_progress:
                on_progress(stage, 0, 1, "开始更新点时因子")
            counts["daily_pit_factors"] = rebuild_us_daily_pit_factors(root,conn,changed_from=min(quote_start,corp_start))
            last["daily_pit_factors"] = conn.execute("SELECT max(trading_date) FROM v_us_daily_pit_factors").fetchone()[0]
            conn.execute("""
                INSERT INTO dim_security
                SELECT symbol,symbol,min(trading_date),NULL,NULL FROM v_us_selected_1d
                WHERE symbol NOT IN (SELECT security_id FROM dim_security)
                GROUP BY symbol
            """)
            if on_progress:
                on_progress(stage, 1, 1, "点时因子已落盘")
                on_progress("数据断层质检", 0, 1, "检查交易日价格断层")
            findings = audit_us_lake_quality(conn)
            if on_progress:
                on_progress("数据断层质检", 1, 1, f"质检发现 {len(findings)} 项异常")
        except Exception:
            for key in counts:
                watermark(conn,f"us_equity/{provider.name}/{key}",None,status="failed")
            raise
        for key,size in counts.items():
            watermark(conn,f"us_equity/{provider.name}/{key}",last.get(key),
                      status="audit_findings" if key=="daily_pit_factors" and findings else "ok" if size else "empty",
                      rows=size,requested_through=end.isoformat())
    return counts,findings
