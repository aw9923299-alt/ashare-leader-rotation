"""Causal stock features executed in DuckDB over verified Parquet."""
import numpy as np
from duckdb import list_type
from duckdb.sqltypes import DOUBLE

from research.lake.catalog import literal


def wilder_rsi(prices):
    values = np.asarray(prices, dtype=float)
    result = np.full(len(values), np.nan)
    if len(values) > 14:
        changes = np.diff(values)
        gains, losses = np.maximum(changes, 0), np.maximum(-changes, 0)
        up, down = float(gains[:14].mean()), float(losses[:14].mean())
        for i in range(14, len(values)):
            if i > 14:
                up = (13 * up + gains[i - 1]) / 14
                down = (13 * down + losses[i - 1]) / 14
            result[i] = 100 * up / (up + down) if up + down else 50
    return [float(x) if np.isfinite(x) else None for x in result]


def register_wilder(conn):
    vector = list_type(DOUBLE)
    conn.create_function("phase20_rsi", wilder_rsi, [vector], vector)


def stock_view(pool):
    if pool == "PIT300_ex688":
        return "v_cn_equity_pit300_bars", "PIT300"
    if pool == "PIT800":
        return "v_cn_equity_daily_bars", "PIT800"
    raise ValueError(pool)


def features_sql(pool, end, bucket=0, buckets=1):
    view, membership = stock_view(pool)
    screen_st = "NOT st_5pct" if pool == "PIT800" else "true"
    return f"""
        WITH calendar AS (
            SELECT trade_date, row_number() OVER (ORDER BY trade_date)::INTEGER-1 AS session
            FROM (SELECT DISTINCT trade_date FROM {view} WHERE trade_date<=DATE {literal(end)})
        ), opened AS (
            SELECT b.trade_date, b.ts_code, b.close, b.open, b.high, b.low, b.adj_factor, b.pre_close,
                   b.vol, b.amount, b.pe_ttm, b.dv_ttm,
                   c.session, b.close*b.adj_factor AS scaled, p.industry, p.is_star,
                   coalesce(m.in_pool, false) AS in_pool,
                   coalesce(b.pre_close>0 AND (
                       abs(b.up_limit - b.pre_close*1.05) <= .005001
                       AND abs(b.down_limit - b.pre_close*.95) <= .005001
                   ), false) AS st_5pct
            FROM {view} b JOIN calendar c USING (trade_date)
            JOIN v_cn_equity_instruments p USING (ts_code)
            LEFT JOIN v_cn_equity_index_members m ON b.trade_date=m.trade_date AND b.ts_code=m.ts_code
                                                   AND m.pool={literal(membership)}
            WHERE b.is_open AND b.adj_factor>0 AND b.close>0
              AND hash(b.ts_code)%{buckets}={bucket}
        ),
        rolling AS (
            SELECT *, row_number() OVER w AS ordinal,
                   avg(scaled) OVER w10 AS sm10,
                   avg(scaled) OVER w20 AS sm20, avg(scaled) OVER w60 AS sm60,
                   avg(scaled) OVER w200 AS sm200, avg(vol) OVER w20 AS vma,
                   avg(amount) OVER w20 AS ama, lag(scaled,60) OVER w AS close60,
                   count(*) OVER w20 AS n20
            FROM opened WINDOW w AS (PARTITION BY ts_code ORDER BY trade_date),
                w10 AS (w ROWS BETWEEN 9 PRECEDING AND CURRENT ROW),
                w20 AS (w ROWS BETWEEN 19 PRECEDING AND CURRENT ROW),
                w60 AS (w ROWS BETWEEN 59 PRECEDING AND CURRENT ROW),
                w200 AS (w ROWS BETWEEN 199 PRECEDING AND CURRENT ROW)
        ), rsi AS (
            SELECT ts_code, phase20_rsi(list(scaled ORDER BY ordinal)) AS r
            FROM rolling GROUP BY ts_code
        ), factors AS (
            SELECT trade_date, session, b.ts_code, industry, is_star,
                   coalesce(in_pool, false) AS in_pool, st_5pct,
                   (coalesce(in_pool, false) AND NOT is_star AND {screen_st}) AS eligible,
                   open, high, low, close, pre_close, pe_ttm, dv_ttm,
                   CASE WHEN ordinal>=10 THEN sm10/adj_factor END AS ma10,
                   CASE WHEN ordinal>=20 THEN sm20/adj_factor END AS ma20,
                   CASE WHEN ordinal>=60 THEN sm60/adj_factor END AS ma60,
                   CASE WHEN ordinal>=200 THEN sm200/adj_factor END AS ma200,
                   CASE WHEN n20=20 THEN scaled/sm20 - 1 END AS bias20,
                   r[ordinal] AS rsi14, CASE WHEN n20=20 THEN vol/nullif(vma, 0) END AS volratio20,
                   scaled/nullif(close60,0)-1 AS ret60, close/nullif(pre_close,0)-1 AS daily_ret,
                   CASE WHEN n20=20 THEN ama END AS amt20
            FROM rolling b JOIN rsi USING (ts_code)
        )
    """


def materialize_features(conn, pool, start, end):
    """Shard per-instrument rolling windows without splitting any price history."""
    buckets = 6 if pool == "PIT800" else 3
    conn.execute("DROP TABLE IF EXISTS phase20_features")
    for bucket in range(buckets):
        write = "CREATE TEMP TABLE phase20_features AS" if not bucket else "INSERT INTO phase20_features"
        conn.execute(f"{write} {features_sql(pool,end,bucket,buckets)} "
                     f"SELECT * FROM factors WHERE trade_date>=DATE {literal(start)}-INTERVAL 25 DAYS")
