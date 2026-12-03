"""Monthly PIT300 industry momentum court using only signed local inputs."""

import json
from datetime import date
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import numpy as np

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from core.calendar import trading_month_ends
from core.factor_court import cross_section, hac_t, mean, midranks
from core.integrity import require_runtime_guard, verify_frozen_locks
from research.lake.build import FIELDS, as_date, write_bars, write_members, write_table
from research.lake.catalog import connect, register_views
from research.lake.offline import digest, dump
from research.lake.schemas import lake_root
from research.pit.pit_backtest_engine import read_rows
from research.pit.pit_dataset import load_pit_snapshot
from research.v2.factors import value_scores_v2
from research.v2.inputs import StockTape
from research.v2.phase10_factors import weighted_quintiles
from research.v2.signed_baselines import signed_inputs
from scripts.run_phase4a_research import open_returns

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "reports/phase25_native_probe/zero_http_industry_mom_court.json"
SPANS = {"IS":("2016-01-04","2023-01-20"), "OOS":("2023-01-21","2026-11-20")}
FACTORS = ("IND_MOM_60D","IND_MOM_120_EX20","IND_X_MOM240","IND_X_DISTHIGH120")
WEIGHTINGS = ("EW", "Mainboard-VW")
HORIZONS = (20,60)
MAINBOARD = ("000","001","002","003","600","601","603","605")

SIGNALS_SQL = """
WITH dates AS (
    SELECT trade_date,row_number() OVER (ORDER BY trade_date) AS session
    FROM (SELECT DISTINCT trade_date FROM v_cn_equity_pit300_bars)
), prices AS (
    SELECT b.ts_code,b.trade_date,d.session,b.close*b.adj_factor AS adjusted,p.industry
    FROM v_cn_equity_pit300_bars b JOIN dates d USING (trade_date)
    JOIN v_cn_equity_instruments p USING (ts_code)
    WHERE b.is_open AND b.close>0 AND b.adj_factor>0 AND NOT p.is_star
), security_signals AS (
    SELECT *, CASE WHEN session-lag(session,240) OVER w=240
                   THEN lag(adjusted,20) OVER w / nullif(lag(adjusted,240) OVER w,0)-1 END AS mom240,
           CASE WHEN count(*) OVER hh=120 AND session-min(session) OVER hh=119
                THEN adjusted / nullif(max(adjusted) OVER hh,0) END AS dist120,
           lag(adjusted) OVER w AS previous_close, lag(session) OVER w AS previous_session,
           lag(trade_date) OVER w AS previous_date
    FROM prices WINDOW w AS (PARTITION BY ts_code ORDER BY session),
         hh AS (w ROWS BETWEEN 119 PRECEDING AND CURRENT ROW)
), memberships AS (
    SELECT trade_date,ts_code FROM v_cn_equity_index_members WHERE pool='PIT300' AND in_pool
), peer_returns AS (
    SELECT p.session,p.industry,ln(1+avg(p.adjusted/p.previous_close-1)) AS log_return
    FROM security_signals p JOIN memberships m ON p.ts_code=m.ts_code AND p.previous_date=m.trade_date
    WHERE p.session=p.previous_session+1 AND p.industry<>''
    GROUP BY p.session,p.industry
), industry_names AS (
    SELECT DISTINCT industry FROM v_cn_equity_instruments WHERE NOT is_star AND industry<>''
), industry_tape AS (
    SELECT d.session,n.industry,r.log_return FROM dates d CROSS JOIN industry_names n
    LEFT JOIN peer_returns r USING (session,industry)
), industry_signals AS (
    SELECT session,industry,
           CASE WHEN count(log_return) OVER w60=60 THEN exp(sum(log_return) OVER w60)-1 END AS mom60,
           CASE WHEN count(log_return) OVER w100=100 THEN exp(sum(log_return) OVER w100)-1 END AS mom120
    FROM industry_tape WINDOW w AS (PARTITION BY industry ORDER BY session),
         w60 AS (w ROWS BETWEEN 59 PRECEDING AND CURRENT ROW),
         w100 AS (w ROWS BETWEEN 119 PRECEDING AND 20 PRECEDING)
)
SELECT p.trade_date,p.ts_code,i.mom60,i.mom120,p.mom240,p.dist120
FROM security_signals p JOIN memberships m USING (trade_date,ts_code)
LEFT JOIN industry_signals i USING (session,industry)
WHERE p.trade_date=ANY(?) ORDER BY p.trade_date,p.ts_code
"""


def has_pit300(root):
    return (any(root.glob("cn_equity/daily_bars_pit300/year=*/part.parquet"))
            and (root/"cn_equity/index_members/pool=PIT300/members.parquet").is_file()
            and (root/"cn_equity/instruments.parquet").is_file())


def local_pit300(repo, source, panel):
    local = repo/"data/lake"
    roots = dict.fromkeys((lake_root(repo), lake_root(repo.with_name("ashare-leader-rotation")), local))
    for root in roots:
        if has_pit300(root):
            receipt = root/"cn_equity/pit300_signed_source.json"
            return root, "isolated_from_signed_snapshot" if receipt.is_file() else "existing_parquet"
    local.mkdir(parents=True,exist_ok=True)
    target = local/"cn_equity"
    if target.exists():
        raise ValueError("The local research lake has an incomplete PIT300 partition")
    names = read_rows(source/"pit_universe_catalog.csv")
    expected = set(map(str,panel["codes"]))
    if {r["ts_code"] for r in names} != expected:
        raise ValueError("Signed price and industry rosters differ")
    with TemporaryDirectory(dir=local) as temporary:
        stage = Path(temporary)
        write_bars(stage,"cn_equity_pit300_bars",panel,FIELDS | {"is_open":"is_open"})
        write_members(stage,"PIT300",panel)
        write_table(stage,"cn_equity_instruments",[
            dict(ts_code=r["ts_code"],name=r["name"],industry=r["industry_clean"] or "",
                 list_date=as_date(r["list_date"]),delist_date=as_date(r["delist_date"]),
                 is_star=r["ts_code"].startswith(("688","689")))
            for r in names
        ])
        dump(stage/"cn_equity/pit300_signed_source.json",{"manifest_sha256":digest(source/"pit_manifest.json")})
        (stage/"cn_equity").rename(target)
    return local, "isolated_from_signed_snapshot"


def valid_cross_section_scores(raw):
    result = []
    for values in raw:
        values = np.asarray(values,dtype=float)
        good = np.isfinite(values)
        ranks = np.full(values.shape,np.nan)
        ranks[good] = midranks(values[good])
        result.append(ranks)
    industry60, industry120, mom240, high120 = result
    return dict(zip(FACTORS,(industry60,industry120,(industry120+mom240)/2,(industry60+high120)/2),strict=True))


def rank_correlation(x, y, weights):
    good = np.isfinite(x) & np.isfinite(y) & np.isfinite(weights) & (weights>0)
    if good.sum()<2:
        return None
    w = weights[good]
    a, b = midranks(x[good]), midranks(y[good])
    a -= np.average(a,weights=w)
    b -= np.average(b,weights=w)
    denominator = np.sqrt(np.dot(w,a*a)*np.dot(w,b*b))
    return float(np.dot(w,a*b)/denominator) if denominator else None


def observations(conn, tape):
    month_days = trading_month_ends(tape.days)
    months = [i for i,d in enumerate(tape.days) if d in month_days]
    rows = conn.execute(SIGNALS_SQL, [[date.fromisoformat(tape.days[i]) for i in months]]).fetchall()
    by_day = {i:[] for i in months}
    indexes = {d:i for i,d in enumerate(tape.days)}
    by_code = {c:i for i,c in enumerate(tape.codes)}
    for session, code, *fields in rows:
        i, j = indexes[session.isoformat()], by_code[code]
        if tape.star[j] or not (tape.opened[i,j] and tape.member[i,j]):
            raise ValueError("Parquet signal membership differs from the signed snapshot")
        by_day[i].append((j,fields))
    for i in months:
        expected = int((tape.opened[i] & tape.member[i] & ~np.asarray(tape.star)).sum())
        if len(by_day[i]) != expected:
            raise ValueError("Incomplete or duplicate Parquet signal membership")
    return by_day


def calculate_court(tape, by_day):
    returns = {}
    mainboard = np.asarray([code.startswith(MAINBOARD) for code in tape.codes])
    metrics = []
    for window,(lo,hi) in SPANS.items():
        groups = {(h,w,k):[] for h in HORIZONS for w in WEIGHTINGS for k in FACTORS}
        for i, candidates in by_day.items():
            if not candidates or not lo <= tape.days[i] <= hi:
                continue
            indexes, fields = zip(*candidates,strict=True)
            names = np.asarray(indexes)
            scores = valid_cross_section_scores(np.asarray(fields,dtype=float).T)
            value_div = value_scores_v2(tape.panel["pe_ttm"][i-1,names],tape.panel["dv_ttm"][i-1,names])[2]
            mv = tape.panel["circ_mv"][i-1,names]
            for h in HORIZONS:
                exit_index = i+1+h
                if exit_index>=len(tape.days) or tape.days[exit_index]>hi:
                    continue
                if (i,h) not in returns:
                    returns[i,h] = open_returns(tape,i+1,exit_index)
                labels = returns[i,h][names]
                for w in WEIGHTINGS:
                    mask = np.ones(len(names),dtype=bool) if w == "EW" else mainboard[names] & np.isfinite(mv) & (mv>0)
                    weights = np.ones(mask.sum()) if w == "EW" else mv[mask]
                    for name, values in scores.items():
                        x,y = values[mask],labels[mask]
                        row = cross_section(x,y)
                        if w == "EW":
                            ic = row["ic"]
                            quintiles = [row[f"q{n}_pct"] for n in range(1,6)]
                        else:
                            ic = rank_correlation(x,y,weights)
                            quintiles = weighted_quintiles(x,y,weights)
                        spread = quintiles[-1]-quintiles[0] if all(q is not None for q in quintiles) else None
                        corr = rank_correlation(x,value_div[mask],weights)
                        groups[h,w,name].append((ic,spread,corr,row["labelled"]))
        for (h,w,name), series in groups.items():
            if not series:
                raise ValueError("No signed month-end observations for a registered factor window")
            ic,spread,corr,labelled = zip(*series,strict=True)
            sample = np.asarray([v for v in ic if v is not None])
            sigma = sample.std(ddof=1) if len(sample)>1 else 0.
            lag = h//20
            metrics.append(dict(window=window,factor=name,weighting=w,horizon=h,signal_months=len(series),
                                rank_ic=mean(ic),icir=float(sample.mean()/sigma) if sigma else None,
                                hac_t=hac_t(ic,lag),hac_lags=lag,q5_q1_pp=mean(spread),
                                valuediv_rank_corr=mean(corr),valid_ic_months=len(sample),labelled=sum(labelled)))
    return metrics


def run_study(repo):
    with forbid_http() as network:
        locked = verify_frozen_locks(repo)
        paths, signed_days = signed_inputs(repo)
        panel = load_pit_snapshot(paths["PIT300"])
        tape = StockTape(panel,read_rows(repo/"data/index.csv"))
        if tape.days != signed_days:
            raise ValueError("Signed index calendar differs")
        root, source = local_pit300(repo,paths["PIT300"],panel)
        with connect() as conn:
            register_views(conn,root)
            by_day = observations(conn,tape)
        metrics = calculate_court(tape,by_day)
        if verify_frozen_locks(repo)!=locked or network["market_http_requests"]:
            raise ValueError("Frozen checksum or zero-network check failed")
        membership = tape.member & ~np.asarray(tape.star)
        result = dict(status="ok",study="monthly_industry_momentum",pool="PIT300_ex688",windows=SPANS,
                      lake_source=source,source_manifest_sha256=digest(paths["PIT300"]/"pit_manifest.json"),
                      historical_stocks=int(membership.any(axis=0).sum()),calendar_sessions=len(tape.days),
                      first_session=tape.days[0],last_session=tape.days[-1],stock_issues=len(panel["manifest"]["failed_stock_checks"]),
                      etf_issues=None,production_replay="not_run",metrics=metrics,
                      industry_method="daily_equal_weight_consecutive_close_returns_using_prior_session_members; signed industry mapping",
                      high_method="prior_120_sessions_including_signal_date_adjusted_closing_high",
                      labels="next_open_to_open_with_signed_cash_and_share_events; complete_horizon_inside_window",
                      **network)
        report = repo/REPORT.relative_to(ROOT)
        if report.is_symlink() or report.parent.resolve()!=report.parent:
            raise ValueError("Invalid native probe report destination")
        dump(report,result)
        return result


if __name__ == "__main__":
    require_runtime_guard()
    result = run_study(ROOT)
    print(json.dumps({k:result[k] for k in ("status","lake_source","historical_stocks","market_http_requests")},
                     ensure_ascii=False))
