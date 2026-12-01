"""Daily prefix bases and constant-factor point-in-time price/volume lookup."""
from datetime import datetime, time, timezone
from pathlib import Path

import pyarrow as pa

from research.lake.phase21_storage import atomic_parquet, open_catalog, parquet_view
from research.lake.us_equity_schema import FACTORS, NY, US_DATA, rth_close

DUCK_TYPES = {"string":"VARCHAR","double":"DOUBLE","date32[day]":"DATE","timestamp[us, tz=UTC]":"TIMESTAMPTZ",
              "int8":"TINYINT","uint32":"UINTEGER"}
FACTOR_PATH = "us_equity/derived/daily_pit_factors.parquet"


def register_us_views(conn, root):
    for name,(pattern,fields) in US_DATA.items():
        parquet_view(conn, "v_"+name, root, pattern, [(f.name,DUCK_TYPES[str(f.type)]) for f in fields])
    conn.execute("""
        CREATE OR REPLACE VIEW v_us_selected_1d AS
          SELECT * FROM v_us_raw_bars_1d
          QUALIFY row_number() OVER (PARTITION BY symbol,trading_date ORDER BY source)<2;
        CREATE OR REPLACE VIEW v_us_selected_1m AS
          SELECT b.* FROM v_us_raw_bars_1m b JOIN v_us_selected_1d d
            ON b.symbol=d.symbol AND b.trading_date=d.trading_date AND b.source=d.source;
        CREATE OR REPLACE VIEW v_us_selected_splits AS
          SELECT * FROM v_us_splits
          QUALIFY dense_rank() OVER (PARTITION BY symbol,ex_date ORDER BY source)<2;
        CREATE OR REPLACE VIEW v_us_selected_dividends AS
          SELECT * FROM v_us_dividends
          QUALIFY dense_rank() OVER (PARTITION BY symbol,ex_date ORDER BY source)<2;
    """)
    for grain in ("1m","1d"):
        volumes = "b.volume * f.p_split / a.p_split AS adj_volume"
        conn.execute(f"""
            CREATE OR REPLACE MACRO pit_bars_{grain}(target_symbol,start_date,as_of_date) AS TABLE
            WITH anchor AS (
              SELECT p_split,p_total FROM v_us_daily_pit_factors
              WHERE symbol=target_symbol AND trading_date<=as_of_date
              ORDER BY trading_date DESC LIMIT 1
            )
            SELECT b.*, b.close AS raw_close,
                   b.open * a.p_total / f.p_total AS adj_open,
                   b.high * a.p_total / f.p_total AS adj_high,
                   b.low * a.p_total / f.p_total AS adj_low,
                   b.close * a.p_total / f.p_total AS adj_close,
                   {volumes}, b.close / f.p_total AS tr_close
            FROM v_us_selected_{grain} b
            JOIN v_us_daily_pit_factors f ON b.symbol=f.symbol AND b.trading_date=f.trading_date
            CROSS JOIN anchor a
            WHERE b.symbol=target_symbol AND b.trading_date BETWEEN start_date AND as_of_date
        """)


def _factor_rows(conn, changed_from):
    return conn.execute("""
        WITH cutoff AS (SELECT coalesce(?::DATE, DATE '0001-01-01') AS refresh),
        first_bars AS (
          SELECT symbol,min(trading_date) AS first_day FROM v_us_selected_1d GROUP BY symbol
        ), splits AS (
          SELECT symbol,ex_date,exp(sum(ln(split_from/split_to))) AS r_split
          FROM v_us_selected_splits, cutoff WHERE ex_date>=refresh GROUP BY symbol, ex_date
        ), dividends AS (
          SELECT symbol,ex_date,sum(cash_amount) AS cash
          FROM v_us_selected_dividends, cutoff WHERE ex_date>=refresh GROUP BY symbol, ex_date
        ), events AS (
          SELECT coalesce(s.symbol,d.symbol) AS symbol, coalesce(s.ex_date,d.ex_date) AS ex_date,
                 coalesce(s.r_split,1.0) AS r_split, coalesce(d.cash,0.0) AS cash
          FROM splits s FULL JOIN dividends d USING (symbol,ex_date)
        ), active_events AS (
          SELECT e.* FROM events e JOIN first_bars f USING(symbol) WHERE e.ex_date>f.first_day
        ), effects AS (
          SELECT a.symbol,a.ex_date,a.r_split,
                 CASE WHEN a.cash=0 THEN 1.0
                      WHEN b.close>0 THEN greatest(0.000001,1.0-a.cash/(b.close*a.r_split))
                      ELSE error('Dividend lacks prior RTH close') END AS r_div
          FROM active_events a ASOF LEFT JOIN v_us_selected_1d b
            ON a.symbol=b.symbol AND a.ex_date>b.trading_date
        ), dates AS (
          SELECT symbol,trading_date FROM v_us_selected_1d,cutoff WHERE trading_date>=refresh
          UNION
          SELECT symbol,ex_date FROM effects
        ), saved AS (
          SELECT f.* FROM v_us_daily_pit_factors f,cutoff WHERE f.trading_date<refresh
        ), seed AS (
          SELECT symbol,arg_max(p_split,trading_date) AS initial_split,
                 arg_max(p_total,trading_date) AS initial_total FROM saved GROUP BY symbol
        ), recalculated AS (
          SELECT c.symbol,c.trading_date,
                 coalesce(s.initial_split,1) * exp(sum(ln(coalesce(e.r_split,1))) OVER w) AS p_split,
                 coalesce(s.initial_total,1) * exp(sum(ln(coalesce(e.r_split*e.r_div,1))) OVER w) AS p_total
          FROM dates c LEFT JOIN effects e ON c.symbol=e.symbol AND c.trading_date=e.ex_date
          LEFT JOIN seed s ON c.symbol=s.symbol
          WINDOW w AS (PARTITION BY c.symbol ORDER BY c.trading_date ROWS UNBOUNDED PRECEDING)
        )
        SELECT * FROM saved UNION ALL SELECT * FROM recalculated ORDER BY symbol,trading_date
    """,[changed_from]).fetchall()


def rebuild_us_daily_pit_factors(lake_root, catalog_db=None, *, changed_from=None):
    root = Path(lake_root)
    if catalog_db is None:
        with open_catalog(root) as conn:
            return rebuild_us_daily_pit_factors(root,conn,changed_from=changed_from)
    conn = catalog_db
    register_us_views(conn,root)
    path = root / FACTOR_PATH
    rows = _factor_rows(conn,changed_from if path.is_file() else None)
    fields = FACTORS.names
    atomic_parquet(path,pa.Table.from_pylist([dict(zip(fields,r,strict=True)) for r in rows],schema=FACTORS))
    register_us_views(conn,root)
    return len(rows)


def audit_us_lake_quality(conn):
    """Return every unexplained total-return jump over 45% and missing factor join."""
    rows = conn.execute("""
        WITH returns AS (
          SELECT b.symbol,b.trading_date,
            (b.close/f.p_total)/lag(b.close/f.p_total) OVER (PARTITION BY b.symbol ORDER BY b.trading_date)-1 AS tr_return,
            f.p_total IS NULL AS missing_factor
          FROM v_us_selected_1d b LEFT JOIN v_us_daily_pit_factors f USING (symbol,trading_date)
        )
        SELECT r.symbol,r.trading_date,r.tr_return,
               CASE WHEN r.missing_factor THEN 'missing_factor' ELSE 'unexplained_jump' END
        FROM returns r
        WHERE r.missing_factor OR abs(r.tr_return)>.45 AND NOT EXISTS (
            SELECT 1 FROM v_us_selected_splits s WHERE s.symbol=r.symbol AND s.ex_date=r.trading_date
        ) ORDER BY r.symbol,r.trading_date
    """).fetchall()
    return [dict(symbol=s,trading_date=d,return_pct=ret*100 if ret is not None else None,issue=issue)
            for s,d,ret,issue in rows]


def densify_rth_minute_grid(conn,symbol,trade_date,*,close_at=None):
    """Return an in-memory RTH grid. Mark absent trades explicitly for callers."""
    start,end = (datetime.combine(trade_date,t,NY).astimezone(timezone.utc)
                 for t in (time(9,30),close_at or rth_close(trade_date)))
    return conn.execute("""
        WITH marked AS (
          SELECT g.ts_utc, b.open,b.high,b.low,b.close,b.volume,b.vwap,b.trades,b.ts_utc IS NOT NULL AS observed,
                 last_value(b.close IGNORE NULLS) OVER (ORDER BY g.ts_utc) AS prior_close
          FROM range(?::TIMESTAMPTZ,?::TIMESTAMPTZ,INTERVAL 1 MINUTE) g(ts_utc)
          LEFT JOIN v_us_selected_1m b ON b.ts_utc=g.ts_utc AND b.symbol=? AND b.trading_date=? AND b.session=1
        )
        SELECT ts_utc,coalesce(open,prior_close) AS open,coalesce(high,prior_close) AS high,
               coalesce(low,prior_close) AS low,coalesce(close,prior_close) AS close,coalesce(volume,0) AS volume,
               vwap,coalesce(trades,0) AS trades,observed
        FROM marked ORDER BY ts_utc
    """,[start,end,symbol,trade_date]).fetch_arrow_table()
