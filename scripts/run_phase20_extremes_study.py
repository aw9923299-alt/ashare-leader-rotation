"""Lock the IS-only Phase 20 model, then publish a single offline OOS evaluation."""
import csv
from itertools import product
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.lake.offline import OUT, ROOT, capture, digest, dump, forbid_http, load, validate_after


def write_csv(path, rows):
    fields = list(dict.fromkeys(key for row in rows for key in row))
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file,fieldnames=fields,lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


def lock_model(conn, repo, paths, source_hashes, industries, output):
    import numpy as np
    from research.v2.phase20_extremes_resonance import POOLS, SPANS, candidate_orders, exit_states, prepare_signals
    from research.v2.phase20_satellite import is_grid, stock_market

    path = output/"phase20_is_lock.json"
    study_code = [repo/name for name in (
        "research/lake/factors.py", "research/v2/phase20_extremes_resonance.py", "research/v2/phase20_satellite.py",
        "scripts/run_phase20_extremes_study.py")]
    identity = {p.relative_to(repo).as_posix():digest(p) for p in study_code}
    if path.exists():
        existing = load(path)
        if existing["inputs"] != source_hashes or existing["study_code_sha256"] != identity:
            raise ValueError("Existing IS lock belongs to a different code or source identity")
        return existing

    rows = {}
    for pool in POOLS:
        print(f"IS {pool}: computing features, then evaluating 24 candidates", flush=True)
        prepare_signals(conn,pool,*SPANS["IS"])
        market = stock_market(conn,repo,paths,pool,SPANS["IS"][1])
        orders = candidate_orders(conn)
        exits = exit_states(conn,market.days,market.stock.codes)
        rows[pool] = is_grid(market,orders,exits,industries)
        del market,orders,exits

    def stable_rank(row):
        calmar = row["calmar"] if row["calmar"] is not None else -np.inf
        sharpe = row["sharpe"] if row["sharpe"] is not None else -np.inf
        return -calmar, -sharpe, row["signal"], row["selector"], row["hold_days"]

    rank_maps = [{(r["signal"],r["selector"],r["hold_days"]):j for j,r in enumerate(sorted(rows[p],key=stable_rank))}
                 for p in POOLS]
    # Equal standing for the two pools. Exact ties favor the PIT300 rank and the registered case key.
    winner = min(rank_maps[0],key=lambda case:(sum(r[case] for r in rank_maps),rank_maps[0][case],case))
    selected = dict(zip(("signal","selector","hold_days"),winner,strict=True))
    receipt = dict(status="locked",selection=selected,train=SPANS["IS"],inputs=source_hashes,
                   study_code_sha256=identity,capital_rmb=450000,
                   ranking="Sum of IS ranks across both pools, then PIT300 rank; per pool Calmar, Sharpe, case key",
                   pool_candidates=rows,governance=dict(hold_window_grid=[20,30],slots=5,industry_limit=2,
                   sell_stop_pct=-10,entry_order_expiry_sessions=5,annual_blend_fee_bp_per_side=10,
                   pit800_st_status="signed_price_limit_proxy_only"))
    dump(path,receipt)
    return load(path)


def evaluate(conn, paths, root, industries, lock):
    import numpy as np
    from research.lake.benchmark import compare
    from research.v2.phase20_extremes_resonance import (
        HORIZONS, POOLS, SPANS, candidate_orders, event_arrays, event_inference, event_summary, exit_states,
        prepare_signals, windows,
    )
    from research.v2.phase20_satellite import (
        BOOKS, CAPITALS, baselines, blend_book, book_window, paired_placebo, replay, stock_market, summary,
    )

    benchmark, stats, placebo, cases, signals = {}, [], [], [], {}
    events = {"bottom":[],"top":[]}
    b = None
    chosen = lock["selection"]
    for ordinal,pool in enumerate(POOLS):
        print(f"W1 and locked OOS {pool}: building the one feature tape", flush=True)
        elapsed = prepare_signals(conn,pool,*SPANS["W1"])
        market = stock_market(conn,root,paths,pool)
        days = market.days
        if b is None:
            b = baselines(root,paths,days)
        orders = candidate_orders(conn)
        exits = exit_states(conn,days,market.stock.codes)
        daily = {}
        for h in HORIZONS:
            print(f"{pool}: evaluating {h}D event labels",flush=True)
            labels = event_arrays(conn,pool,SPANS["W1"][1],h)
            rows, by_day = event_summary(labels,days,pool,SPANS,orders,h)
            for side in events:
                events[side].extend(rows[side])
            daily.update(by_day)
            if h==20:
                rare = np.flatnonzero((labels["ts_code"]=="600111.SH") & np.ma.filled(labels["executable"],False)
                                      & np.isfinite(np.ma.filled(labels["label"],np.nan)))
                for flag in ("b2","b3","t1","t2","t3"):
                    indexes = rare[np.asarray(labels[flag][rare],dtype=bool)]
                    indexes = indexes[np.argsort(labels["session"][indexes])]
                    if len(indexes):
                        i = indexes[0]
                        session = int(labels["session"][i])
                        row, = conn.execute("""
                            SELECT trade_date,industry,sector_n,bias20,rsi14,volratio20,
                                   sector_ret,rising_share,bottom_share,top_share
                            FROM phase20_signals WHERE session=? AND ts_code='600111.SH'
                        """,[session]).fetchall()
                        fields=("date","industry","sector_n","bias20","rsi14","volratio20","sector_ret",
                                "rising_share","bottom_share","top_share")
                        case=dict(zip(fields,row,strict=True),pool=pool,flag=flag,count=len(indexes),
                                  raw_return=float(labels["label"][i]),excess=float(labels["label"][i]-labels["benchmark"][i]))
                        case["date"]=str(case["date"])
                        cases.append(case)
            del labels
        signals[pool] = event_inference(daily)
        del daily
        selected_orders = orders[chosen["signal"],chosen["selector"]]
        satellites = {}
        for capital in (*CAPITALS,*(c//5 for c in CAPITALS)):
            satellites[capital] = replay(market,SPANS["W1"],capital,selected_orders,exits,chosen["hold_days"],industries)
        for capital in CAPITALS:
            portfolio = {"SATELLITE":satellites[capital]}
            for key in BOOKS:
                portfolio[key] = b[key,capital]
                portfolio[f"{key}_80_SATELLITE_20"] = blend_book(b[key,capital*4//5],satellites[capital//5],days,capital)
            for window,span in SPANS.items():
                slices = {key:book_window(book,days,span) for key,book in portfolio.items()}
                for key,book in slices.items():
                    row = dict(pool=pool,capital=capital,window=window,book=key,**summary(book,days))
                    if "_80_" in key:
                        old = summary(slices[key.split("_80_")[0]],days)
                        row.update(calmar_lift=row["calmar"]-old["calmar"],max_dd_change_pp=row["max_dd_pct"]-old["max_dd_pct"],
                                   rebalance_friction_rmb=float(book["daily_cost"].sum())/100)
                    stats.append(row)
                if window=="OOS":
                    for k,key in enumerate(BOOKS):
                        p,rows = paired_placebo(slices[key],slices[f"{key}_80_SATELLITE_20"],days,
                                                20000+ordinal*100+capital+k)
                        placebo.extend(dict(pool=pool,capital=capital,baseline=key,**row) for row in rows)
        del market, orders, exits
        conn.execute("DROP TABLE phase20_signals")
        print(f"{pool}: measuring the equivalent DuckDB and NPZ paths",flush=True)
        benchmark[pool] = compare(conn,paths,pool,SPANS["W1"],industries)
        benchmark[pool]["duckdb_features_and_signals_seconds"] = elapsed
        benchmark[pool]["calendar"] = {name:dict(first=days[a],last=days[z-1],sessions=z-a)
                                       for name,span in SPANS.items() for a,z in [windows(days,span)]}
    return events,stats,placebo,signals,cases,benchmark


def court(rows, draws, events, signals):
    from research.v2.phase20_extremes_resonance import BOTTOM, POOLS, TOP
    from research.v2.phase20_satellite import BOOKS, CAPITALS

    lookup={(r["pool"],r["capital"],r["book"],r["window"]):r for r in rows}
    pvals={(r["pool"],r["capital"],r["baseline"]):r["p_upper"] for r in draws}
    cases={}
    for pool in POOLS:
        def significant(key):
            result=signals[pool][key]
            return result["p_upper"] is not None and result["p_upper"]<=.05 and result["delta"]>0

        checks = {}
        for capital in CAPITALS:
            def row(key, window):
                return lookup[pool,capital,key,window]

            oos=row("SATELLITE","OOS")
            positive = oos["cagr_pct"]>0
            sat_calmar = oos["calmar"] is not None and oos["calmar"]>=.6
            mixes={}
            for key in BOOKS:
                mixed=f"{key}_80_SATELLITE_20"
                info = dict(oos_calmar_lift=row(mixed,"OOS")["calmar_lift"],
                           bear_max_dd_change_pp=row(mixed,"W_Bear")["max_dd_change_pp"],p_upper=pvals[pool,capital,key])
                mixes[key]=dict(info,passed=info["oos_calmar_lift"]>0 and info["p_upper"]<=.10
                                and info["bear_max_dd_change_pp"]>=-1.5)
            checks[str(capital)]=dict(positive_oos_cagr=positive,calmar_at_least_point_six=sat_calmar,mixes=mixes,
                                      passed=positive and sat_calmar and all(r["passed"] for r in mixes.values()))
        continuation = {r["window"]:r["mean_pct"] for r in events["top"]
                        if r["pool"]==pool and r["signal"]==TOP[5] and r["horizon"]==20 and r["window"] in ("IS","OOS")}
        alert = dict(bottom_both_windows=any(all(significant(f"{w}:{signal}:excess20") for w in ("IS","OOS"))
                                           for signal in BOTTOM[2:4]),
                     t1_both_horizons_windows=all(significant(f"{w}:T1:down{h}") for w,h in product(("IS","OOS"),(5,10))),
                     t3_positive_continuation=all(continuation.get(w) is not None and continuation[w]>0 for w in ("IS","OOS")))
        trial_status=("PASS_SATELLITE_SHADOW_CANDIDATE" if all(c["passed"] for c in checks.values())
                      else "ALERT_ONLY_RADAR_UPGRADE" if all(alert.values()) else "ARCHIVE_ONLY")
        cases[pool]=dict(research_status=trial_status,
                         qualified=(pool=="PIT300_ex688"),capital_checks=checks,alert_checks=alert)
    return dict(verdict=cases["PIT300_ex688"]["research_status"],
                full_acceptance="BLOCKED_PIT800_SIGNED_HISTORICAL_ST_UNAVAILABLE",
                pool_results=cases,event_inference=signals,case_requirement="Both core blends at both capital levels",
                draws=200,block_length=20,market_http_requests=0)


def main():
    with forbid_http() as network:
        from research.lake.catalog import DB_NAME, connect
        from research.lake.factors import register_wilder
        from research.lake.schemas import lake_root
        from research.lake.build import verify_sources
        from research.v2.phase20_report import render

        before = capture()
        root=lake_root(ROOT)
        OUT.mkdir(parents=True,exist_ok=True)
        result=None
        try:
            audit=load(root/"build_audit.json")
            if audit["protected_sha256"] != before or audit["market_http_requests"]:
                raise ValueError("Lake build integrity or network audit differs")
            paths={k:Path(v) for k,v in audit["sources"].items()}
            verify_sources(ROOT,paths)
            with connect(root/DB_NAME,read_only=True) as conn:
                actual = dict(conn.execute("SELECT source,manifest_sha256 FROM lake_metadata").fetchall())
                if actual != audit["manifest_hashes"]:
                    raise ValueError("Catalog source identity differs")
                industries=dict(conn.execute("SELECT ts_code,industry FROM v_cn_equity_instruments").fetchall())
                register_wilder(conn)
                lock=lock_model(conn,ROOT,paths,actual,industries,OUT)
                print("IS lock written and read back. Running the locked evaluation.",flush=True)
                result=evaluate(conn,paths,ROOT,industries,lock)
        finally:
            after=validate_after(before,network)

        events, stats, draws, signals, cases, benchmark=result
        verdict=court(stats,draws,events,signals)
        build={k:v for k,v in audit.items() if k not in {"protected_sha256","sources"}}
        dump(OUT/"lake_benchmark.json",dict(build,benchmark=benchmark))
        dump(OUT/"phase20_verdict.json",verdict)
        for name,rows in (("phase20_bottom_events.csv",events["bottom"]),("phase20_top_events.csv",events["top"]),
                          ("phase20_satellite_l3_summary.csv",stats),("phase20_blend_placebo_mc.csv",draws)):
            write_csv(OUT/name,rows)
        (OUT/"phase20_report.md").write_text(
            render(lock,verdict,events,stats,draws,cases,benchmark,build),encoding="utf-8",newline="\n")
        files={p.name:digest(p) for p in sorted(OUT.iterdir()) if p.is_file() and p.name!="phase20_manifest.json"}
        dump(OUT/"phase20_manifest.json",dict(phase=20,market_http_requests=network["attempts"],
             lake_build_market_http_requests=audit["market_http_requests"],before=before,after=after,
             before_after_sha256_equal=before==after,source_manifests=audit["manifest_hashes"],report_sha256=files,
             pit800_st_source="5pct_band_proxy",north_rare_earth_examples=cases))
        print(f"Audit written. {verdict['verdict']}; {verdict['full_acceptance']}.",flush=True)


if __name__=="__main__":
    main()
