"""Registered synchronous month-block inference for PR43."""
from collections import Counter
from datetime import date
from fractions import Fraction
from hashlib import sha256
from math import isfinite, log

import numpy as np

SEED = 430001
DRAWS = 19999
BLOCKS = (3,1,6)
FAMILIES = ("CASH","NATURAL","BANK","NONBANK","MIX")
INDUSTRY_GROUPS = ("BANK","A","D")
STATES = ("UP","DOWN","TRANSITION")


def daily_pair(base,treatment):
    a,b = (base[k] for k in ("prior_nav_cents","nav_cents"))
    c,d = (treatment[k] for k in ("prior_nav_cents","nav_cents"))
    growth = (log(d/c)-log(b/a)) if min(a,b,c,d)>0 else None
    saving = base["gross_cents"]/(2*a)-treatment["gross_cents"]/(2*c) if min(a,c)>0 else None
    return growth,saving


def weighted_pairs(rows):
    rows = [(Fraction(w), pair) for w,pair in rows]
    total = sum(w for w,_ in rows)
    if not total:
        return None,None
    return tuple(None if any(pair[j] is None for _,pair in rows)
                 else float(sum(w*Fraction(pair[j]) for w,pair in rows)/total) for j in (0,1))


def stationary_indices(months, block, draws=DRAWS, seed=SEED):
    if months < 1 or block < 1 or draws < 1:
        raise ValueError("Need a positive month count, block length and number of draws")
    rng = np.random.Generator(np.random.PCG64(seed))
    idx = np.empty((draws,months),dtype=np.int32)
    idx[:,0] = rng.integers(0,months,size=draws)
    for j in range(1,months):
        restart = rng.random(draws)<1/block
        new = rng.integers(0,months,size=draws)
        idx[:,j] = np.where(restart,new,(idx[:,j-1]+1)%months)
    return idx


def effect(numerators, days, indices):
    days = np.asarray(days,dtype=float)
    raw = np.array([np.nan if n is None else n for n in numerators],dtype=float)
    keep = days>0
    draws = len(indices)
    base = dict(value=None,p=1.,lower95=None,upper95=None,identifiable=False,empty_draws=None,
                months=int(keep.sum()),sessions=int(days.sum()))
    if not keep.any() or not np.isfinite(raw[keep]).all():
        return base | {"issue":"empty_environment" if not keep.any() else "capital_exhausted"}
    est = float(242*raw[keep].sum()/days.sum())
    denominator = days[indices].sum(axis=1)
    empty = denominator == 0
    base.update(value=est,empty_draws=int(empty.sum()))
    density = raw[keep]/days[keep]
    if len(density)<2 or np.ptp(density)==0:
        return base | {"issue":"no_estimable_variation"}
    sample = np.divide(242*np.where(keep,raw,0.)[indices].sum(axis=1),denominator,
                       out=np.full(draws,np.nan),where=~empty)
    err = sample-est
    p = (1+int(np.count_nonzero(empty | (err>=est))))/(1+draws)
    lower = est-np.quantile(np.where(empty,np.inf,err),.95,method="inverted_cdf")
    upper = est-np.quantile(np.where(empty,-np.inf,err),.05,method="inverted_cdf")
    return base | dict(p=p,lower95=float(lower) if isfinite(lower) else None,upper95=float(upper) if isfinite(upper) else None,
                       lower_unbounded=not isfinite(lower),upper_unbounded=not isfinite(upper),identifiable=True)


def episodes(states,name):
    return sum(s==name and (j==0 or states[j-1]!=name) for j,s in enumerate(states))


def holm(pvalues):
    running, result = 0., {}
    for i,(name,p) in enumerate(sorted(pvalues.items(),key=lambda item:(item[1],item[0]))):
        running = max(running,min(1.,p*(len(pvalues)-i)))
        result[name] = running
    return result


def comparable_trades(rows):
    return [(f["code"],f["sell"],f["shares"],f["price"]) for f in rows]


def compare(rows, books, count, index_sets, *, control="B", state=None):
    month_states = [None]*count
    for day in rows:
        index = day["period"]-1
        if month_states[index] not in (None,day["state"]):
            raise ValueError("Market state was changed inside an observed holding month")
        month_states[index] = day["state"]
    monthly = [[0.,0.,0] for _ in range(count)]
    divergent, optional = set(),set()
    all_equal = True
    for day in rows:
        period = day["period"]
        in_environment = state is None or day["state"]==state
        subset = []
        for key,meta in books.items():
            lhs,rhs = (day["accounts"][key][arm] for arm in (control,"C"))
            subset.append((meta["weight"],daily_pair(lhs,rhs)))
            if in_environment and (comparable_trades(lhs["fills"])!=comparable_trades(rhs["fills"])
                                   or lhs["nav_cents"]!=rhs["nav_cents"] or lhs["holdings"]!=rhs["holdings"]):
                all_equal = False
            executed = set(f["signal_period"] for f in lhs["fills"]+rhs["fills"])
            for signal in executed:
                if not 1 <= signal <= count or (state is not None and month_states[signal-1]!=state):
                    continue
                base = [f for f in lhs["fills"] if f["signal_period"]==signal]
                treatment = [f for f in rhs["fills"] if f["signal_period"]==signal]
                if comparable_trades(base)!=comparable_trades(treatment):
                    divergent.add(signal)
                    changed = lhs["holdings"].keys() | rhs["holdings"].keys()
                    changed = {c for c in changed if lhs["holdings"].get(c,0)!=rhs["holdings"].get(c,0)}
                    btr,ctr = Counter(comparable_trades(base)),Counter(comparable_trades(treatment))
                    if any(f["cause"]=="optional" and f["code"] in changed and
                           (f["code"],f["sell"],f["shares"],f["price"]) in (btr-ctr if entries is base else ctr-btr)
                           for entries in (base,treatment) for f in entries):
                        optional.add(signal)
        if not in_environment:
            continue
        d,u = weighted_pairs(subset)
        row = monthly[period-1]
        row[:2] = [None if x is None or y is None else x+y for x,y in zip(row[:2],(d,u),strict=True)]
        row[2] += 1
    d,u,n = zip(*monthly,strict=True)
    samples = {str(block):dict(theta=effect(d,n,indices),tau=effect(u,n,indices))
               for block,indices in index_sets.items()}
    cover = len(divergent)>=6 and bool(optional)
    if state:
        cover = cover and sum(bool(k) for k in n)>=8 and episodes(month_states,state)>=3
    return dict(covered=cover,all_equal=all_equal,divergence_signal_months=sorted(divergent),
                optional_holding_divergence_months=sorted(optional),episodes=episodes(month_states,state) if state else None,
                state=state,monthly=[dict(period=i+1,D=x,U=y,sessions=z,state=month_states[i])
                                     for i,(x,y,z) in enumerate(monthly)],
                theta=samples["3"]["theta"],tau=samples["3"]["tau"],sensitivity={k:v for k,v in samples.items() if k!="3"})


def path_metrics(rows, codes):
    result = {}
    for key,arms in codes.items():
        result[key] = {}
        for arm in arms:
            days = [d["accounts"][key][arm] for d in rows if key in d["accounts"]]
            if not days:
                continue
            nav = np.array([days[0]["prior_nav_cents"],*(d["nav_cents"] for d in days)])
            first,last = (date.fromisoformat(rows[0]["start_signal"]),date.fromisoformat(rows[-1]["day"]))
            dd = float(np.min(nav/np.maximum.accumulate(nav)-1)) if nav[0]>0 else None
            cagr = (nav[-1]/nav[0])**(365.25/max(1,(last-first).days))-1 if nav[0]>0 else None
            mean_nav = np.mean(nav[1:])
            total_gross = sum(x["gross_cents"] for x in days)
            initial_names = days[0].get("seed_holdings",[])
            utilization = Counter(c for d in days for c in d["holdings"])
            origin_held = {c:sum(c in d["holdings"] for d in days) for c in initial_names}
            sector,security = Counter(),Counter()
            daily_hhi = []
            for row in days:
                weights = row["holding_values"]
                total = sum(weights.values())
                if total:
                    daily_hhi.append(sum((v/total)**2 for v in weights.values()))
                sector.update(row.get("industry_values",{}))
                security.update(row.get("reference_security_pnl_cents",{}))
            result[key][arm] = dict(net_return_pct=float(100*(nav[-1]/nav[0]-1)) if nav[0]>0 else None,
                                    end_nav_cents=int(nav[-1]),start_nav_cents=int(nav[0]),max_drawdown=dd,
                                    calmar=float(cagr/-dd) if dd and cagr is not None else None,
                                    cash_rate=float(np.mean([x["cash_cents"]/x["nav_cents"] for x in days]))
                                    if min(nav)>0 else None,
                                    ann_oneway_turnover_pct_true=float(100*total_gross/(2*mean_nav)*242/len(days))
                                    if mean_nav>0 else None, exhausted=bool(min(nav)<=0),sessions=len(days),
                                    occupancy=dict(utilization),seed_holding_sessions=origin_held,
                                    cum_industry_value_cents=dict(sector),
                                    largest_security_reference_cents=[list(pair) for pair in
                                        sorted(security.items(),key=lambda pair:(-abs(pair[1]),pair[0]))[:1]],
                                    mean_equity_hhi=float(np.mean(daily_hhi)) if daily_hhi else None,
                                    explicit_fees_cents=sum(d["bridge"]["fees_cents"] for d in days),
                                    dividend_tax_cents=sum(d["bridge"]["dividend_tax_cents"] for d in days),
                                    simulated_slippage_cents=sum(d["bridge"]["slippage_cents"] for d in days),
                                    company_actions_at_open_cents=sum(d["bridge"]["corporate_at_open_cents"] for d in days))
        data = result[key]
        if "B" in data and "C" in data:
            a,b = data["B"]["net_return_pct"],data["C"]["net_return_pct"]
            data["C_minus_B_terminal_pp"] = b-a if None not in (a,b) else None
    return result


def adjudicate(rows, books, count, *, draws=DRAWS, invalid=(), industry_proven=True):
    index_sets = {b:stationary_indices(count,b,draws) for b in BLOCKS}
    roots = {k:v for k,v in books.items() if v["group"]=="MAIN"}
    if not roots or not rows:
        raise ValueError("Complete paired rows are required for adjudication")
    primary = compare(rows,roots,count,index_sets)
    environments = {f"family_{f}":compare(rows,{k:v for k,v in roots.items() if v["family"]==f},count,index_sets)
                    for f in FAMILIES}
    environments.update({f"industry_{s}":compare(rows,{k:v for k,v in books.items() if v["group"]==s},count,index_sets)
                         for s in INDUSTRY_GROUPS})
    environments.update({f"state_{s}":compare(rows,roots,count,index_sets,state=s) for s in STATES})
    comparisons = {key:compare(rows,roots,count,index_sets,control=c)
                   for key,c in (("C_gt_H","H"),("C_gt_U","U"))}

    def usable(test, fields):
        return test["covered"] and all(test[f]["identifiable"] for f in fields)

    p0 = max(primary[f]["p"] for f in ("theta","tau"))
    ok = not invalid and usable(primary,("theta","tau")) and p0<=.05
    env_p = max(max(t["theta"]["p"],t["tau"]["p"]) if usable(t,("theta","tau")) and
                (industry_proven or not k.startswith("industry_")) else 1. for k,t in environments.items())
    pvalues = {"migration":env_p} | {k:t["theta"]["p"] if usable(t,("theta",)) else 1. for k,t in comparisons.items()}
    adjusted = holm(pvalues) if ok else dict.fromkeys(pvalues)
    if invalid:
        verdict = "INVALID_EVIDENCE"
    elif primary["covered"] and primary["theta"]["upper95"] is not None and primary["theta"]["upper95"]<0:
        verdict = "HARM"
    elif not usable(primary,("theta","tau")):
        verdict = "UNIDENTIFIABLE"
    elif not ok:
        verdict = "PRIMARY_NOT_ESTABLISHED"
    elif adjusted["migration"]<=.05:
        verdict = "MIGRATION_SUPPORTED"
    else:
        verdict = "AVERAGE_EFFECT_ONLY"
    contribution = {k:sum(m["D"] for m in v["monthly"] if m["D"] is not None)/5
                    for k,v in environments.items() if k.startswith("family_")}
    largest = max(contribution,key=lambda k:(abs(contribution[k]),k)).removeprefix("family_")
    shortened = {k:v for k,v in roots.items() if v["family"]!=largest}
    descriptive = compare(rows,shortened,count,index_sets) if shortened else None
    influence = dict(largest_family=largest,design_weighted_log_parts=contribution,
                      theta_without_largest=descriptive["theta"]["value"] if descriptive else None,
                      tau_without_largest=descriptive["tau"]["value"] if descriptive else None)
    paths = path_metrics(rows,{k:tuple("BCHU" if v["group"]=="MAIN" else "BC") for k,v in books.items()})
    return dict(verdict=verdict,primary_passed=ok,p0=p0,primary=primary,environments=environments,
                secondary=comparisons,secondary_p=pvalues,secondary_holm=adjusted,
                industry_proven=industry_proven,invalid=list(invalid),paths=paths,influence=influence,
                bootstrap=dict(draws=draws,seed=SEED,generator="PCG64",shared_index_sha256={
                    str(b):sha256(idx.astype("<i4",copy=False).tobytes()).hexdigest() for b,idx in index_sets.items()}),
                metrics_units=dict(theta="annualized net log growth difference",tau="annualized one-way turnover saving"))

