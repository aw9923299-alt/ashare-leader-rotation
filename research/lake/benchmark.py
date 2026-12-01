"""Measure equivalent NPZ and DuckDB factor paths over the signed W1 calendar."""
from time import perf_counter

import numpy as np

from research.lake.build import STOCK_ARRAYS, read_panel
from research.lake.factors import materialize_features, wilder_rsi
from research.lake.catalog import literal

METRICS = ("bias20","rsi14","volratio20","ret60")


def mask_from_panel(panel, pool):
    codes = panel["codes"]
    star = np.char.startswith(codes,"688") | np.char.startswith(codes,"689")
    key = "is_csi300_pit" if pool=="PIT300_ex688" else "is_csi800_pit"
    allowed = panel[key] & ~star
    if pool=="PIT800":
        p = panel["pre_close"]
        flagged = (p>0) & (abs(panel["up_limit"]-p*1.05)<=.005001) & (abs(panel["down_limit"]-p*.95)<=.005001)
        allowed &= ~flagged
    return allowed


def numpy_summary(paths, pool, start, industries):
    timer = perf_counter()
    raw = "PIT300" if pool=="PIT300_ex688" else "PIT800"
    p = read_panel(paths[raw]/STOCK_ARRAYS[raw])
    allowed = mask_from_panel(p,pool)
    first = p["dates"].searchsorted(start.replace("-",""))
    codes = p["codes"]
    classes = {c:i for i,c in enumerate(sorted(set(industries.values()) - {"","行业未分类"}))}
    counts = np.zeros((len(p["dates"]),len(classes)), dtype=np.int32)
    rising, ret_sum = np.zeros_like(counts), np.zeros(counts.shape)
    count, sums = np.zeros(4,dtype=np.int64), np.zeros(4)
    for j, code in enumerate(codes):
        ix = np.flatnonzero(p["is_open"][:,j] & (p["adj_factor"][:,j]>0) & (p["close"][:,j]>0))
        x = p["close"][ix,j]*p["adj_factor"][ix,j]
        v = p["vol"][ix,j]
        bias,vol,ret = (np.full(len(ix),np.nan) for _ in range(3))
        if len(ix)>=20:
            c = np.r_[0,np.cumsum(x)]
            u = np.r_[0,np.cumsum(v)]
            bias[19:] = x[19:] / ((c[20:]-c[:-20])/20)-1
            vol[19:] = v[19:] / ((u[20:]-u[:-20])/20)
        ret[60:] = x[60:]/x[:-60]-1
        rsi = np.asarray(wilder_rsi(x),dtype=float)
        in_pool = (ix>=first) & allowed[ix,j]
        day_return = p["close"][ix,j]/p["pre_close"][ix,j]-1
        for k, a in enumerate((bias,rsi,vol,ret)):
            keep = in_pool & np.isfinite(a)
            count[k] += keep.sum()
            sums[k] += a[keep].sum()
        label = industries.get(code,"")
        keep = in_pool & np.isfinite(rsi) & np.isfinite(bias) & np.isfinite(day_return)
        if label in classes:
            k = classes[label]
            counts[ix[keep],k] += 1
            rising[ix[keep],k] += day_return[keep]>0
            ret_sum[ix[keep],k] += day_return[keep]
    ok = counts>=3
    return dict(elapsed_seconds=perf_counter()-timer, values=[int(x) for x in count]+sums.tolist()+
                [int(ok.sum()),float(np.sum(ret_sum[ok]/counts[ok])),float(np.sum(rising[ok]/counts[ok]))])


def duckdb_summary(conn, pool, start, end):
    timer = perf_counter()
    materialize_features(conn,pool,start,end)
    counts = ", ".join(f"count({field})" for field in METRICS)
    sums = ", ".join(f"sum({field})" for field in METRICS)
    line, = conn.execute(f"""
        WITH eligible AS (SELECT * FROM phase20_features WHERE eligible AND trade_date>=DATE {literal(start)})
        , sectors AS (
            SELECT avg(daily_ret) AS sector_ret, avg((daily_ret>0)::INT) AS rising_share
            FROM eligible
            WHERE industry<>'' AND industry<>'行业未分类' AND daily_ret IS NOT NULL
              AND rsi14 IS NOT NULL AND bias20 IS NOT NULL
            GROUP BY trade_date, industry HAVING count(*)>=3
        )
        SELECT * FROM (SELECT {counts}, {sums} FROM eligible),
                      (SELECT count(*),sum(sector_ret),sum(rising_share) FROM sectors)
    """).fetchall()
    conn.execute("DROP TABLE phase20_features")
    return dict(elapsed_seconds=perf_counter()-timer, values=list(line))


def compare(conn, paths, pool, span, industries):
    a = duckdb_summary(conn,pool,*span)
    b = numpy_summary(paths,pool,span[0],industries)
    difference = np.abs(np.asarray(a["values"]) - b["values"])
    np.testing.assert_allclose(a["values"],b["values"],atol=.0001,rtol=1e-10)
    return dict(duckdb=a,npz=b,max_abs_aggregate_difference=float(difference.max()),
                value_columns=[*("count_"+m for m in METRICS),*("sum_"+m for m in METRICS),
                               "sector_days","sum_sector_equal_weight_return","sum_sector_rising_fraction"],
                duckdb_over_npz_time=a["elapsed_seconds"]/b["elapsed_seconds"])
