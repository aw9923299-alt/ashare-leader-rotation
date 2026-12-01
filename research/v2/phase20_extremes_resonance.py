"""Point-in-time extreme states, sector signals and outcome tests."""
from collections import defaultdict
from itertools import product
from time import perf_counter

import numpy as np

from research.lake.factors import materialize_features, stock_view
from research.lake.catalog import literal

SPANS = {
    "W1": ("2016-01-04", "2026-11-20"),
    "IS": ("2016-01-04", "2023-01-20"),
    "OOS": ("2023-01-21", "2026-11-20"),
    "W_Bear": ("2021-03-01", "2023-11-19"),
}
POOLS = ("PIT300_ex688", "PIT800")
BOTTOM = ("B0_RAW_STRICT_OS", "B1_FUND_SAFE", "B2_SECTOR_CLUSTER", "B3_SECTOR_REVERSAL", "B4_VALUE_DOUBLE_CLICK")
TOP = ("T0_RAW_OVERHEAT", "T1_CLIMAX_DIST", "T1a_SECTOR_OVERHEAT", "T1b_WEAK_CLOSE",
       "T2_RANGE_TOP", "T3_LOWVOL_TREND_LOCK")
SELECTORS = ("SEL_AMT_TOP2", "SEL_REV_RS_TOP2", "SEL_VAL_OS_TOP2")
HORIZONS = (5, 10, 20)
DRAWS, BLOCK = 200, 20
BELOW = ('b0', 'b1', 'b2', 'b3', 'b4')
ABOVE = ('t0', 't1', 't1a', 't1b', 't2', 't3')


def state_sql():
    return """
        , raw AS (
            SELECT *,
                   coalesce(bias20<=-.08 AND rsi14<=32,false) AS b0,
                   coalesce(bias20>=.08 AND rsi14>=70,false) AS t0,
                   coalesce(pe_ttm>0 AND pe_ttm<=50,false) AS fund_safe
            FROM factors
        ), breadth AS (
            SELECT session, industry, count(*) AS sector_n, avg(b0::INT) AS bottom_share,
                   avg(t0::INT) AS top_share, avg(daily_ret) AS sector_ret,
                   avg((daily_ret>0)::INT) AS rising_share, bool_or(b0 AND fund_safe) AS has_b1
            FROM raw
            WHERE eligible AND industry<>'' AND industry<>'行业未分类' AND bias20 IS NOT NULL
              AND daily_ret IS NOT NULL AND rsi14 IS NOT NULL
            GROUP BY session, industry HAVING count(*)>=3
        ), sector AS (
            SELECT *, coalesce(bool_or(bottom_share>=.30 AND has_b1) OVER (
                       PARTITION BY industry ORDER BY session RANGE BETWEEN 5 PRECEDING AND 1 PRECEDING
                   ),false) AS recent_cluster
            FROM breadth
        ), names AS (
            SELECT *, coalesce(bool_or(eligible AND b0) OVER (
                          PARTITION BY ts_code ORDER BY session RANGE BETWEEN 5 PRECEDING AND 1 PRECEDING
                      ), false) AS recent_os
            FROM raw
        ), value_inputs AS (
            SELECT session, ts_code,
                   CASE WHEN count(*) OVER day=1 THEN .5 ELSE
                       (rank() OVER ep - 1 + (count(*) OVER ep_ties - 1)*.5)/(count(*) OVER day-1) END AS ep_score,
                   CASE WHEN count(*) OVER day=1 THEN .5 ELSE
                       (rank() OVER dv - 1 + (count(*) OVER dv_ties - 1)*.5)/(count(*) OVER day-1) END AS dv_score
            FROM names WHERE eligible AND pe_ttm>0
            WINDOW day AS (PARTITION BY session),
                   ep AS (day ORDER BY 1/pe_ttm), ep_ties AS (PARTITION BY session, 1/pe_ttm),
                   dv AS (day ORDER BY greatest(0,coalesce(dv_ttm,0))),
                   dv_ties AS (PARTITION BY session, greatest(0,coalesce(dv_ttm,0)))
        ), value_rank AS (
            SELECT session, ts_code, (ep_score+dv_score)/2 AS value_score,
                   row_number() OVER (PARTITION BY session ORDER BY (ep_score+dv_score) DESC, ts_code)
                       <= ceil(count(*) OVER (PARTITION BY session)*.30) AS value_top
            FROM value_inputs
        ), typed AS (
            SELECT n.*, s.sector_n, s.bottom_share, s.top_share, s.sector_ret, s.rising_share,
                   s.recent_cluster, v.value_score, v.value_top,
                   b0 AND fund_safe AS b1,
                   b0 AND fund_safe AND coalesce(bottom_share>=.30,false) AS b2,
                   b0 AND fund_safe AND recent_os AND coalesce(recent_cluster AND sector_ret>=.015
                                                              AND rising_share>=.70,false) AS b3,
                   coalesce(t0 AND volratio20>=2,false) AS t1,
                   coalesce(t0 AND volratio20>=2 AND top_share>=.30,false) AS t1a,
                   coalesce(t0 AND volratio20>=1.8 AND (close<open OR (high>low AND
                             (close-low)/(high-low)<=.35)),false) AS t1b,
                   coalesce(t0 AND volratio20>=1.2 AND (ret60<.15 OR close<ma200),false) AS t2,
                   coalesce(t0 AND volratio20<1.5 AND ret60>=.15 AND ma20>ma60,false) AS t3
            FROM names n LEFT JOIN sector s USING (session, industry)
            LEFT JOIN value_rank v USING (session, ts_code)
        ), signals AS (
            SELECT *, (b2 OR b3) AND coalesce(value_top,false) AS b4 FROM typed
        )
    """


def prepare_signals(conn, pool, start, end):
    start_at = perf_counter()
    conn.execute("DROP TABLE IF EXISTS phase20_signals")
    materialize_features(conn,pool,start,end)
    start_year, end_year = int(start[:4]), int(end[:4])
    for year in range(start_year,end_year+1):
        left = max(start,f"{year}-01-01")
        right = min(end,f"{year}-12-31")
        session, = conn.execute("SELECT min(session) FROM phase20_features WHERE trade_date>=?::DATE",[left]).fetchone()
        if session is None:
            continue
        write = "CREATE TEMP TABLE phase20_signals AS" if year==start_year else "INSERT INTO phase20_signals"
        conn.execute(f"""
            {write}
            WITH factors AS (
              SELECT * FROM phase20_features WHERE session>={session-5} AND trade_date<=DATE {literal(right)}
            ) {state_sql()}
            SELECT trade_date, session, ts_code, industry, eligible, bias20, rsi14, volratio20, close, ma10,
                   pe_ttm, value_score, amt20, daily_ret, sector_n, sector_ret, rising_share, bottom_share, top_share,
                   b0, b1, b2, b3, b4, t0, t1, t1a, t1b, t2, t3
            FROM signals WHERE trade_date>=DATE {literal(left)}
        """)
    conn.execute("DROP TABLE phase20_features")
    return perf_counter() - start_at


def candidate_orders(conn):
    orders = defaultdict(lambda: defaultdict(list))
    for signal, flag in zip(BOTTOM[1:], BELOW[1:], strict=True):
        rows = conn.execute(f"""
            WITH candidates AS (
                SELECT *, rank() OVER (PARTITION BY session, industry ORDER BY bias20) AS depth_rank,
                          rank() OVER (PARTITION BY session, industry ORDER BY value_score DESC NULLS LAST) AS value_rank
                FROM phase20_signals WHERE eligible AND {flag}
            ), ranks AS (
                SELECT session, ts_code, industry, amt20, daily_ret, depth_rank+value_rank AS val_os,
                       row_number() OVER (PARTITION BY session, industry ORDER BY amt20 DESC NULLS LAST, ts_code) AS amt,
                       row_number() OVER (PARTITION BY session, industry ORDER BY daily_ret DESC NULLS LAST, ts_code) AS rs,
                       row_number() OVER (PARTITION BY session, industry ORDER BY depth_rank+value_rank, ts_code) AS val
                FROM candidates
            )
            SELECT session, ts_code, 'SEL_AMT_TOP2' AS selector, -amt20 AS priority FROM ranks WHERE amt<=2
            UNION ALL
            SELECT session, ts_code, 'SEL_REV_RS_TOP2', -daily_ret FROM ranks WHERE rs<=2
            UNION ALL
            SELECT session, ts_code, 'SEL_VAL_OS_TOP2', val_os FROM ranks WHERE val<=2
            ORDER BY session, selector, priority NULLS LAST, ts_code
        """).fetchall()
        for i, code, selector, _ in rows:
            orders[signal, selector][i].append(code)
    return orders


def exit_states(conn, days, codes):
    """Emit close decisions even for existing holdings that left the index."""
    data = conn.execute("""
                SELECT session, ts_code, t1, t2, t3, coalesce(close<ma10, false)
                       AS ma_break
                FROM phase20_signals WHERE t1 OR t2 OR t3 OR close<ma10
            """).fetchnumpy()
    cols = {code:i for i,code in enumerate(codes)}
    result = np.zeros((len(days),len(codes)),dtype=np.uint8)
    result[data["session"],[cols[c] for c in data["ts_code"]]] = (
        data["t1"]+2*data["t2"]+4*data["t3"]+8*data["ma_break"])
    return result


def event_arrays(conn, pool, end, horizon):
    """One label pass; base and event use the same signal-day PIT constituents."""
    view, _ = stock_view(pool)
    flags = ", ".join(BELOW + ABOVE)
    labels = f"""
            SELECT c.session, c.ts_code, {horizon} AS horizon, {flags},
                   (op.is_open AND (op.up_limit IS NULL OR op.open<op.up_limit)
                               AND (op.down_limit IS NULL OR op.open>op.down_limit)) AS executable,
                   CASE WHEN dest.is_open AND dest.adj_factor>0 AND op.adj_factor>0 AND op.open>0
                        THEN dest.close*dest.adj_factor/(op.open*op.adj_factor)-1 END AS label
            FROM phase20_signals c JOIN calendar entry ON entry.session=c.session+1
            JOIN calendar exitday ON exitday.session=c.session+{horizon}
            JOIN {view} op ON op.trade_date=entry.trade_date AND op.ts_code=c.ts_code
            JOIN {view} dest ON dest.trade_date=exitday.trade_date AND dest.ts_code=c.ts_code
            WHERE c.eligible
    """
    return conn.execute(f"""
        WITH calendar AS (
            SELECT trade_date, row_number() OVER (ORDER BY trade_date)::INTEGER-1 AS session
            FROM (SELECT DISTINCT trade_date FROM {view} WHERE trade_date<=DATE {literal(end)})
        ), labels AS ({labels}),
        executable_samples AS (
            SELECT *, avg(label) FILTER (WHERE executable) OVER (PARTITION BY session,horizon) AS benchmark
            FROM labels
        )
        SELECT * FROM executable_samples
    """).fetchnumpy()


def windows(days, span):
    dates = np.array(days, dtype="datetime64[D]")
    return (
        int(dates.searchsorted(np.datetime64(span[0]))), int(dates.searchsorted(np.datetime64(span[1]), side="right")))


def event_summary(data, days, pool, spans, orders, horizon):
    lo_i, codes = data["session"], data["ts_code"]
    executable = np.ma.filled(data["executable"], False)
    label = np.ma.filled(data["label"], np.nan)
    bench = np.ma.filled(data["benchmark"], np.nan)
    bottom = {name: np.asarray(data[flag], dtype=bool) for name, flag in zip(BOTTOM, BELOW, strict=True)}
    top = {name: np.asarray(data[flag], dtype=bool) for name, flag in zip(TOP, ABOVE, strict=True)}
    selection = {}
    max_session = len(days) + 1
    unique = np.unique(codes)
    code_index = {code: i for i, code in enumerate(unique)}
    key = np.searchsorted(unique, codes) * max_session + lo_i
    for name, selector in product(BOTTOM[2:4], SELECTORS):
        chosen = orders[name, selector]
        chosen_keys = [code_index[code] * max_session + i
                       for i, row in chosen.items() for code in row if code in code_index]
        selection[f"{name}/{selector}"] = np.isin(key, chosen_keys)
    rows = {"bottom": [], "top": []}
    daily = {}
    for window, span in spans.items():
        lo, hi = windows(days, span)
        window_rows = (lo_i >= lo) & (lo_i + horizon < hi) & (data["horizon"] == horizon)
        for side, masks in (("bottom", bottom | selection), ("top", top)):
            for name, mask in masks.items():
                triggered = mask & window_rows
                ok = triggered & executable
                valid = ok & np.isfinite(label)
                ret = label[valid]
                excess = ret - bench[valid]
                block_count = int(np.sum(triggered & ~executable))
                count = len(ret)
                sign = ret > 0 if side == "bottom" else ret < 0
                days_ix = lo_i[valid] - lo
                aliases = ("excess", "win", "return", "runup")
                for metric, values in zip(aliases, (excess, sign, ret, ret>.15), strict=True):
                    denominator = np.bincount(days_ix, minlength=hi-lo)
                    total = np.bincount(days_ix, weights=values, minlength=hi-lo)
                    daily[window, horizon, name, metric] = np.divide(total, denominator, where=denominator>0,
                                                                     out=np.full(hi-lo, np.nan))
                rows[side].append(dict(pool=pool, window=window, signal=name, horizon=horizon,
                    eligible_signals=int(triggered.sum()), blocked_open=block_count,
                    blocked_pct=100 * block_count / triggered.sum() if triggered.any() else None,
                    missing_exit=int(ok.sum())-count, labels=count, label_days=len(np.unique(days_ix)),
                    win_pct=100*float(sign.mean()) if count else None, mean_pct=100*float(ret.mean()) if count else None,
                    excess_pct=100*float(excess.mean()) if count else None, median_pct=100*float(np.median(ret)) if count else None,
                    p10_pct=100*float(np.quantile(ret,.10)) if count and side=="bottom" else None,
                    p90_pct=100*float(np.quantile(ret,.90)) if count and side=="top" else None,
                    up_15_pct=100*float((ret>.15).mean()) if count and side=="top" else None))
    return rows, daily


def event_inference(daily):
    """Date-clustered, 20-session sign randomization. Compare only paired event dates."""
    rng = np.random.default_rng(20020)
    def upper(a, b):
        delta = a - b
        blocks = np.add.reduceat(np.nan_to_num(delta), np.arange(0, len(delta), BLOCK))
        hit = np.isfinite(delta)
        active = int(np.count_nonzero(np.logical_or.reduceat(hit, np.arange(0, len(delta), BLOCK))))
        d = float(np.nanmean(delta)) if hit.any() else None
        null = rng.choice((-1,1), size=(4999, len(blocks))) @ blocks
        p = float((1 + np.count_nonzero(null >= blocks.sum() - 1e-13)) / 5000) if active >= 5 else None
        return dict(delta=d, p_upper=p, paired_dates=int(hit.sum()), active_blocks=active)

    stats = {}
    for window in ("IS", "OOS"):
        for a in BOTTOM[2:4]:
            stats[f"{window}:{a}:excess20"] = upper(daily[window,20,a,"excess"], daily[window,20,BOTTOM[0],"excess"])
        for h in (5, 10):
            stats[f"{window}:T1:down{h}"] = upper(daily[window,h,TOP[1],"win"], daily[window,h,TOP[0],"win"])
        x = daily[window,20,TOP[5],"return"]
        stats[f"{window}:T3:continuation20"] = upper(x, np.zeros(len(x)))
        for key in (TOP[1], TOP[4]):
            for metric in ("return", "runup"):
                stats[f"{window}:T3_vs_{key}:{metric}20"] = upper(
                    daily[window,20,TOP[5],metric], daily[window,20,key,metric])
    return stats
