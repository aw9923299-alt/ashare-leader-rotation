"""PR43 v1 prospective registration, daily journal and point-in-time Ridge adapter."""
from collections import Counter, defaultdict
from copy import deepcopy
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from heapq import nsmallest
from itertools import combinations, product
import base64
import json
from math import isfinite
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory

import numpy as np

from backend.app.services.phase19_offline import forbid_http
from core.integrity import sha256_file, verify_frozen_locks
from research.pit.pit_dataset import writer_lock
from research.v2.frictions import SLIP_TICK, affordable, execution_price
from research.v2.phase25_arena import EXISTING, MIN_TRAIN_MONTHS, feature_matrix, fit_ridge
from research.v2.phase25_cost_calibration import purged_sections, stacked_training, standardize
from research.v2.phase25_forward_ledger import ARMS, CAPITAL, Branch, canonical, day_market, digest, plan_targets, validate_record_dates
from research.v2.phase25_forward_statistics import BLOCKS, DRAWS, SEED, adjudicate, path_metrics

ROOT = Path(__file__).resolve().parents[2]
BASE = "480ff4b10fc44adea3ca8fd2a2a7a33c47e78e60"
VERSION = "1.0"
PROTOCOL_ATTACHMENT = "14b0f0e5a42dc9a6309242c055950295146bbb58f11c9ede8cbb3dfd6e8bfd5e"
REPORTS = ROOT/"reports/phase25_native_factors/cost_calibration_v2"
OUT = ROOT/"reports/phase25_turnover_forward"
ARM_NAMES = dict(B="NO_GATE",C="ORIGINAL_COST",H="HOLD_OPTIONAL",U="UNIFORM_35BP")
RESEARCH_ID = "ALR-PR43-v1"
MONTHS = 60
RESTARTS = (13,25,37,49)
CN = timezone(timedelta(hours=8))
SECURITY = re.compile(r"\d{6}\.(SH|SZ)")
SHA256 = re.compile(r"[0-9a-f]{64}")
MIN_DATE = "2026-11-20"
BENCHMARK = "510300.SH"
SOURCE_ROLES = ("calendar","quotes","features","members","industry","benchmark","labels","actions")
WAITING = "WAITING_FOR_FORWARD_DATA"


def utc_time(value):
    result = datetime.fromisoformat(value)
    if result.utcoffset() is None:
        raise ValueError("An explicit timezone is required")
    return result.astimezone(timezone.utc)


def check_day(value):
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("Expected an ISO date")
    return value


def canonical_code(code):
    return SECURITY.fullmatch(code) and not code.startswith(("688","689"))


def month_number(day):
    value = date.fromisoformat(day)
    return value.year*12+value.month


def protected_hashes():
    fixed = verify_frozen_locks(ROOT)
    fixed["engine_integrity.json"] = sha256_file(ROOT/"engine_integrity.json")
    fixed.update({p.relative_to(ROOT).as_posix():sha256_file(p) for p in sorted(REPORTS.rglob("*")) if p.is_file()})
    return fixed


def code_hashes():
    names = ("research/v2/phase25_turnover_forward.py","research/v2/phase25_forward_ledger.py",
             "research/v2/phase25_forward_statistics.py","scripts/run_phase25_turnover_forward.py",
             "research/v2/phase25_forward_registration.py","research/v2/phase25_forward_pack.py",
             "scripts/seal_pr43_forward_lock.py","scripts/build_pr43_monthly_pack.py",
             "research/v2/phase25_arena.py","research/v2/phase25_turnover_attribution.py",
             "research/v2/phase25_cost_calibration.py","research/v2/phase10_factors.py",
             "research/v2/unified_book.py","research/v2/frictions.py","research/v2/eligibility.py")
    return {name:sha256_file(ROOT/name) for name in names if (ROOT/name).is_file()}


def protocol(config, synthetic):
    return dict(research=RESEARCH_ID, version=VERSION, attachment_sha256=PROTOCOL_ATTACHMENT, historical_base=BASE,
                timezone="Asia/Shanghai", window="(s0,s60]", months=MONTHS, capital_rmb=CAPITAL, slots=3, retain=5,
                predictor=dict(name="RIDGE_EXISTING",features=list(EXISTING),alpha=1000,horizon=20, min_months=MIN_TRAIN_MONTHS,
                               frequency="monthly",calibration="settled and visible earlier labels, originally issued z"),
                execution=dict(level=3,clock="next_open",slippage=SLIP_TICK,adv="signed previous session ADV cap",
                               stock_round_lot=100,fees="signed_v2",cash_yield=0,bonus_face_tax=False),
                arms=ARM_NAMES, threshold_U=.0035, F="proposal_shadow_only", setup_family_weights="five equal families",
                seed_format="ALR-PR43-v1|setup-YYYY-MM-DD|family-id|code1,code2,code3",
                mother_counts=dict(CASH=1,NATURAL=1,BANK=4,NONBANK_A=4,NONBANK_D=4,MIX=4),
                industries=["BANK","A","D"],states=["UP","DOWN","TRANSITION","UNKNOWN"],market_index=BENCHMARK,
                market_ma=[20,60], restart_periods=list(RESTARTS),restart_length=12,
                stats=dict(draws=DRAWS,seed=SEED,bit_generator="PCG64",blocks=list(BLOCKS),coverage_months=6,
                           state_months=8,state_episodes=3,p0="max(p_theta,p_tau)",
                           secondary=["migration_11_environments_22_one_sided_tests","C_gt_H","C_gt_U"],
                           correction="gated Holm .05",annual_sessions=242,
                           illustrative_power=dict(tracking_error_annual=[.02,.05,.08],
                                                   years=5,power=.8,alpha=.05,
                                                   minimum_effect=[(1.645+.842)*x/(5**.5) for x in (.02,.05,.08)],
                                                   evidence="synthetic Gaussian approximation")),
                synthetic=synthetic,config=config,software=dict(python=platform.python_version(),numpy=np.__version__,
                                                               system=platform.system(),machine=platform.machine()),
                code_sha256=code_hashes(),protected_sha256=protected_hashes())


def verify_external(signed, public_key):
    """Verify a detached signature made by the configured independent party, entirely offline."""
    if not public_key or not signed or not isinstance(signed.get("payload"),dict):
        raise ValueError("Independent signed evidence is required")
    command = shutil.which("openssl")
    if not command:
        raise ValueError("OpenSSL is required to verify supplied external signatures")
    try:
        signature = base64.b64decode(signed["signature_b64"],validate=True)
    except (KeyError,ValueError) as exc:
        raise ValueError("Malformed external signature") from exc
    with TemporaryDirectory(prefix="pr43-proof-") as folder:
        files = Path(folder)
        (files/"key.pem").write_text(public_key,encoding="ascii")
        (files/"payload.json").write_bytes(canonical(signed["payload"]))
        (files/"signature").write_bytes(signature)
        call = subprocess.run([command,"pkeyutl","-verify","-pubin","-inkey",str(files/"key.pem"),
                               "-rawin","-in",str(files/"payload.json"),"-sigfile",str(files/"signature")],
                              stdout=subprocess.PIPE,stderr=subprocess.PIPE,timeout=15,check=False)
    if call.returncode:
        raise ValueError("Independent signature verification failed")
    return signed["payload"]


def market_state(closes):
    if len(closes)<60 or any(x is None or not isfinite(x) or x<=0 for x in closes[-60:]):
        return "UNKNOWN"
    price = closes[-1]
    ma20,ma60 = sum(closes[-20:])/20,sum(closes[-60:])/60
    if price>ma20>ma60:
        return "UP"
    if price<ma20<ma60:
        return "DOWN"
    return "TRANSITION"


def asof_rows(rows, cutoff):
    last = {}
    instant = utc_time(cutoff)
    for row in rows:
        known, vintage, applies = (utc_time(row[k]) for k in ("available_at","as_of","effective_at"))
        if max(known,vintage,applies)>instant:
            continue
        if not row.get("source") or not row.get("version") or not canonical_code(row["code"]):
            raise ValueError("Invalid PIT source, version or canonical code")
        end = row.get("effective_until")
        if end and instant>=utc_time(end):
            continue
        key = applies,vintage,known
        old = last.get(row["code"])
        if old is None or key>old[0]:
            last[row["code"]] = key,row
        elif key==old[0] and row!=old[1]:
            raise ValueError(f"Conflicting simultaneous PIT version for {row['code']}")
    return {c:r for c,(_,r) in sorted(last.items())}


def industry_asof(rows,cutoff):
    return {c:r.get("industry") or "UNKNOWN" for c,r in asof_rows(rows,cutoff).items()}


def forecast_at(signal,codes,x,history,labels):
    labels = [row for row in labels if row.get("settled") is True and row["signal"]+21<signal
              and 0<=row["available_session"]<signal and row["value"] is not None and isfinite(row["value"])]
    settled = {}
    for row in sorted(labels,key=lambda r:(r["available_session"],r["signal"],r["code"])):
        key = row["signal"],row["code"]
        prior = settled.get(key)
        if prior and row["available_session"]==prior["available_session"] and row["value"]!=prior["value"]:
            raise ValueError("Conflicting label at the same available session")
        settled[key] = row
    samples, masks = {}, {}
    for key,entry in sorted(history.items(),key=lambda kv:int(kv[0])):
        past = int(key)
        if past+21>=signal:
            continue
        options = [settled.get((past,c)) for c in entry["codes"]]
        design = np.asarray(entry["x"],dtype=float)
        if not options:
            continue
        present = [r if np.isfinite(design[j]).all() else None for j,r in enumerate(options)]
        y = np.array([r["value"] if r else np.nan for r in present])
        available = np.array([r["available_session"] if r else -1 for r in present])
        samples[past] = design,y,available
    sections = list(purged_sections(samples,signal,20))
    for past, keep, _, _, last in sections:
        masks[str(past)] = dict(codes=[c for c,k in zip(history[str(past)]["codes"],keep,strict=True) if k],
                                available_through=last)
    receipt = dict(codes=codes,x=x,z=None,ranking=[],expected={},beta=None,gamma=None,
                   training_months=len(sections),training_rows=sum(len(row[3]) for row in sections),
                   calibration_rows=0,calibration_months=0,masks=masks,
                   train_last_available=max((s[4] for s in sections),default=None),
                   calibration_last_available=None)
    if len(sections)<MIN_TRAIN_MONTHS or not codes:
        return receipt
    train_x,train_y = stacked_training(sections)
    intercept,beta = fit_ridge(train_x,train_y,1000)
    raw = intercept+np.asarray(x,dtype=float)@beta
    score = standardize(raw)
    train_z,fit_y,last_times = [],[],[]
    for past,keep,_,target,last in sections:
        old = history[str(past)].get("z")
        if old is None:
            continue
        z = np.asarray(old,dtype=float)[keep]
        valid = np.isfinite(z)
        if valid.sum()>=2:
            train_z.extend(z[valid])
            fit_y.extend(target[valid])
            last_times.append(last)
    gamma = None
    if train_z:
        z,y = np.asarray(train_z),np.asarray(fit_y)
        center = z-z.mean()
        variance = np.mean(center**2)
        gamma = max(0.,float(np.mean(center*y)/variance)) if variance else 0.
    receipt.update(z=score.tolist(),beta=beta.tolist(),gamma=gamma,
                   ranking=sorted(codes,key=lambda c:(-raw[codes.index(c)],c)) if gamma is not None else [],
                   expected={c:gamma*float(v) for c,v in zip(codes,score,strict=True)} if gamma is not None else {},
                   calibration_rows=len(train_z),calibration_months=len(last_times),
                   calibration_last_available=max(last_times,default=None))
    return receipt


def initial_design(feature_rows,candidates):
    names = sorted(feature_rows.keys() & candidates)
    if not names:
        return [],[]
    fields = {k:np.asarray([feature_rows[c].get(k) for c in names],dtype=float) for k in EXISTING}
    return names,feature_matrix(fields,EXISTING).tolist()


def sample_quartet(day,family,triples):
    def key(triple):
        return sha256(f"{RESEARCH_ID}|setup-{day}|{family}|{','.join(triple)}".encode()).digest(),triple
    return nsmallest(4,(tuple(sorted(t)) for t in triples),key=key)


def choose_mothers(day,ranking,prices,industries,bank,*,fixed=None):
    # Use the original budget admission and additionally require one actual affordable L3 lot.
    budget = CAPITAL*100//3
    def affordable_now(c):
        px = prices.get(c,0)
        return px>0 and 105*px<=budget and affordable(execution_price(px,None,sell=False,mode=SLIP_TICK),
                                                      budget,budget//px,day,etf=False,transfer=True)>=100
    names = [c for c in ranking if affordable_now(c)]
    groups = defaultdict(list)
    for c in sorted(names):
        if industries.get(c) not in (None,"UNKNOWN"):
            groups[industries[c]].append(c)
    if fixed is None:
        sorted_groups = sorted((key for key in groups if key!=bank),key=lambda k:(-len(groups[k]),k))
        if len(sorted_groups)<2:
            return None,{},dict(populations={k:len(v) for k,v in groups.items()})
        fixed = {"BANK":bank,"A":sorted_groups[0],"D":sorted_groups[1]}
    if min((len(groups[k]) for k in fixed.values()),default=0)<6:
        return fixed,{},dict(populations={k:len(v) for k,v in groups.items()})
    rows = {"CASH":dict(family="CASH",sector=None,weight="1/5",setup_targets=[]),
            "NATURAL":dict(family="NATURAL",sector=None,weight="1/5",setup_targets=names[:3])}
    for tag,label,family,weight in (("BANK","BANK","BANK","1/20"),("A","NONBANK-A","NONBANK","1/40"),
                                    ("D","NONBANK-D","NONBANK","1/40"),
                                    ("MIX","MIX","MIX","1/20")):
        if tag == "MIX":
            triples = product(*(groups[fixed[s]] for s in ("BANK","A","D")))
        else:
            triples = combinations(groups[fixed[tag]],3)
        for i,chosen in enumerate(sample_quartet(day,label,triples),1):
            rows[f"{label}-{i}"] = dict(family=family,sector=tag,weight=weight,setup_targets=list(chosen))
    assert len(rows)==18
    return fixed,rows,dict(populations={k:len(v) for k,v in groups.items()},
                           repeated_setup_combinations=sum(n-1 for n in Counter(
                               tuple(sorted(m["setup_targets"])) for m in rows.values()).values()))



def is_month_end(day):
    return month_number(day["day"]) != month_number(day["next_day"])


def validate_session(day, previous, config, synthetic):
    today,next_day = check_day(day["day"]),check_day(day["next_day"])
    validate_record_dates(day)
    index = day["index"]
    if type(index) is not int or index<1 or today>=next_day:
        raise ValueError("Invalid exchange session identity")
    if previous and (index!=previous["index"]+1 or today!=previous["next_day"] or day["open_at"]!=previous["next_open_at"]):
        raise ValueError("Missing or out-of-order exchange session")
    opening,cutoff,next_open = (utc_time(day[k]) for k in ("open_at","cutoff","next_open_at"))
    if not opening<cutoff<next_open or cutoff.astimezone(CN).date().isoformat()!=today or (
            opening.astimezone(CN).date().isoformat()!=today or next_open.astimezone(CN).date().isoformat()!=next_day):
        raise ValueError("Inconsistent session clocks")
    if day["month_end"] is not is_month_end(day):
        raise ValueError("Month-end flag differs from the next registered exchange session")
    if not synthetic:
        body = {k:v for k,v in day.items() if k!="source_receipt"}
        receipt = verify_external(day.get("source_receipt"),config.get("packet_public_key_pem"))
        signed_at = utc_time(receipt["issued_at"])
        if (receipt.get("type")!="pr43_session" or receipt.get("sha256")!=digest(body)
                or day.get("calendar_source")!=config["sources"]["calendar"]
                or not cutoff<=signed_at<next_open or signed_at>datetime.now(timezone.utc)):
            raise ValueError("No timely independent receipt for the session")
    for code,q in day["quotes"].items():
        if not canonical_code(code) or type(q["opened"]) is not bool or type(q["member"]) is not bool:
            raise ValueError("Malformed quote membership or opening state")
        for key in ("open_cents","close_cents","upper_cents","lower_cents","adv_cents"):
            if type(q[key]) is not int or q[key] < (1 if key in ("open_cents","close_cents") else 0):
                raise ValueError(f"Invalid cents field {key}")
        if ((q["lower_cents"] and q["open_cents"]<q["lower_cents"]) or
                (q["upper_cents"] and q["open_cents"]>q["upper_cents"])) and q["opened"]:
            raise ValueError("Price inconsistent with signed opening limits")
        if not synthetic and (q.get("source")!=config["sources"]["quotes"] or not q.get("evidence")
                              or utc_time(q["open_available_at"])>opening
                              or utc_time(q["close_available_at"])>cutoff):
            raise ValueError("Missing or late price evidence")
        if not synthetic:
            times = (utc_time(q["open_available_at"]),utc_time(q["close_available_at"]))
            if any(at.astimezone(CN).date().isoformat()!=today for at in times):
                raise ValueError("Quote vintages do not use the registered session")
    for role, key, stop in (("industry","industry",cutoff),("members","membership",cutoff),
                            ("actions","actions",opening),("actions","terminal",cutoff),
                            ("actions","transfer_records",cutoff),("actions","transfer_credits",opening)):
        for row in day.get(key,()):
            if not canonical_code(row["code"]):
                raise ValueError(f"Noncanonical security in {key}")
            if not synthetic and (row.get("source")!=config["sources"][role] or not row.get("evidence")
                                  or utc_time(row["available_at"])>stop):
                raise ValueError(f"Unverifiable or late {key} record")
    for row in day.get("actions",()):
        for cash_or_share,value in (("pay",row.get("cash_per_share",0)),("share",row.get("bonus",0))):
            if type(value) not in (int,float) or not isfinite(value) or value<0:
                raise ValueError("Invalid company action entitlement")
            if value and (row[cash_or_share+"_index"]<index or row[cash_or_share+"_date"]<today):
                raise ValueError("Company action settles before it becomes effective")
        if not synthetic and utc_time(row["announced_at"]).astimezone(CN).date().isoformat()>=today:
            raise ValueError("Company action announced on or after its effective day")
    for row in day.get("terminal",()):
        if not 0<=row["last_index"]<=index or row["last_day"]>today or row["last_close_cents"]<=0:
            raise ValueError("Unavailable terminal settlement mark")


def apply_labels(state, new, day, config, synthetic):
    i = day["index"]
    for row in new:
        past,ready = row["signal"],row["available_session"]
        if type(past) is not int or type(ready) is not int or past<0 or ready<0 or past>=i:
            raise ValueError("Label must refer to a past signal and a real session")
        if ready>i:
            # The next signed arrival can submit a future label once it is visible.
            continue
        if row.get("settled") is not True or row.get("reason")=="window_end_mark":
            continue
        if not synthetic and (row.get("source")!=config["sources"]["labels"] or not row.get("evidence")
                              or utc_time(row["published_at"])>utc_time(day["cutoff"])):
            raise ValueError("Missing or late label publication evidence")
        seq = row.get("first_seen_session", ready)
        stored = row | {"available_session":max(ready,seq,i) if day.get("warmup_loading") is not True else max(ready,seq)}
        key = f"{past}/{row['code']}/{stored['available_session']}"
        old = state["labels"].get(key)
        if old is not None and old!=stored:
            raise ValueError("Label version conflict")
        state["labels"][key] = stored


def ingest_day(state, day, config, synthetic):
    state["industry"].extend(day.get("industry",()))
    state["membership"].extend(day.get("membership",()))
    apply_labels(state,day.get("labels",()),day,config,synthetic)
    benchmark = day.get("benchmark")
    close = None
    if (benchmark and benchmark.get("code")==BENCHMARK and benchmark.get("index")==day["index"]
            and utc_time(benchmark["available_at"])<=utc_time(day["cutoff"])):
        if synthetic or benchmark.get("source")==config["sources"]["benchmark"] and benchmark.get("evidence"):
            close = benchmark["close"]
            if not isinstance(close,(int,float)) or not isfinite(close) or close<=0:
                close = None
    state["bench"].append([day["index"],close])
    state["bench"] = state["bench"][-60:]
    state["last"] = {k:day[k] for k in ("day","index","next_day","open_at","cutoff","next_open_at","month_end")}


def load_warmup(state, warmup, day, synthetic, config):
    if not synthetic and (not config.get("warmup_sha256") or digest(warmup)!=config["warmup_sha256"]):
        raise ValueError("Warmup bytes differ from the registered designs, vintages, and scores")
    for i, item in warmup.get("designs",{}).items():
        if not 0<=int(i)<day["index"] or len(item["codes"])!=len(item["x"]) or any(len(v)!=len(EXISTING) for v in item["x"]):
            raise ValueError("Warmup design must precede setup and use the signed feature dimension")
        if (any(not canonical_code(c) for c in item["codes"]) or len(set(item["codes"]))!=len(item["codes"])
                or item.get("z") is not None and len(item["z"])!=len(item["codes"])):
            raise ValueError("Invalid warmup score identities")
        if not synthetic and (not item.get("issue_evidence") or
                              utc_time(item["issued_at"])>=utc_time(day["cutoff"])):
            raise ValueError("Original historical score receipt missing")
    state["designs"] = deepcopy(warmup.get("designs",{}))
    state["industry"] = list(warmup.get("industry",[]))
    state["membership"] = list(warmup.get("membership",[]))
    before = []
    for row in warmup.get("benchmark",()):
        if utc_time(row["available_at"])<=utc_time(day["cutoff"]) and row["index"]<day["index"]:
            if synthetic or row.get("source")==config["sources"]["benchmark"] and row.get("evidence"):
                before.append([row["index"],row["close"]])
    if len({r[0] for r in before})!=len(before):
        raise ValueError("Duplicate warmup benchmark session")
    state["bench"] = sorted(before)[-59:]
    apply_labels(state,warmup.get("labels",()),day | {"warmup_loading":True},config,synthetic)


def issue_signal(state, day, config, synthetic):
    industry = industry_asof(state["industry"],day["cutoff"])
    members = asof_rows(state["membership"],day["cutoff"])
    etf = state["bench"]
    continuous = len(etf)==60 and all(b[0]==a[0]+1 for a,b in zip(etf,etf[1:]))
    regime = market_state([v for _,v in etf]) if continuous else "UNKNOWN"
    stamp = dict(signal_day=day["day"],index=day["index"],effective_from=day["next_day"],
                 cutoff=day["cutoff"],market_state=regime,industries=industry,
                 industry_receipts=asof_rows(state["industry"],day["cutoff"]),member_receipts=members,
                 input_sha256=digest(day))
    signal = day.get("signal")
    if signal is None:
        state["invalid"].append(f"missing_signal:{day['day']}")
        return stamp | {"status":"missing","ranking":[],"expected":{}}
    if synthetic and "fixture_ranking" in signal:
        ranking = signal["fixture_ranking"]
        if len(set(ranking))!=len(ranking) or any(c not in day["quotes"] for c in ranking):
            raise ValueError("Synthetic rank must refer to unique quoted securities")
        values = {c:v for c,v in signal.get("fixture_expected",{}).items() if v is not None and isfinite(v)}
        return stamp | dict(status="fixture",ranking=ranking,expected=values)
    if not synthetic and (signal.get("source")!=config["sources"]["features"] or not signal.get("evidence")
                          or utc_time(signal["available_at"])>utc_time(day["cutoff"])
                          or signal.get("industry_snapshot_sha256")!=digest(stamp["industry_receipts"])):
        raise ValueError("Unverifiable month-end feature vintage")
    if not stamp["industry_receipts"]:
        state["industry_proven"] = False
    features = signal.get("features",{})
    candidates = {c for c,r in members.items() if r.get("member") is True and c in features and c in day["quotes"]
                  and day["quotes"][c]["opened"] and features[c].get("ValueDiv_v2") is not None
                  and isfinite(features[c]["ValueDiv_v2"])}
    names,x = initial_design(features,candidates)
    results = forecast_at(day["index"],names,x,state["designs"],list(state["labels"].values()))
    state["designs"][str(day["index"])] = {key:results[key] for key in ("codes","x","z")}
    return stamp | results | {"status":"issued" if results["ranking"] else "no_legal_signal"}


def empty_state():
    return dict(phase="preparing",last=None,designs={},labels={},industry=[],membership=[],bench=[],
                cohorts={},completed=0,period_state=None,signal_day=None,invalid=[],industry_proven=True,
                setup_day=None,branch_day=None,industries=None,setup_receipt=None,prepare_return_paths={})


def make_cohort(day,signal,config,*,fixed=None,start=1):
    prices = {c:q["close_cents"] for c,q in day["quotes"].items()}
    selected,meta,evidence = choose_mothers(day["day"],signal["ranking"],prices,signal["industries"],
                                           config.get("bank_industry","BANK"),fixed=fixed)
    cohort = dict(start=start,meta=meta,stage="preparing" if meta else "insufficient",
                  setup_day=day["day"],evidence=evidence,books={},state_hashes={},days=0)
    for name, item in meta.items():
        branch = Branch()
        branch.record_close(day["day"])
        chosen = item["setup_targets"]
        if chosen:
            branch.schedule(chosen,prices,signal["signal_day"],0,cause={c:"setup" for c in chosen})
        cohort["books"][name] = {"mother":branch.snapshot()}
    return selected,cohort


def clone_cohort(cohort):
    cohort["mother_snapshots"] = {}
    for name,item in tuple(cohort["meta"].items()):
        mother = Branch.restore(cohort["books"][name]["mother"])
        cohort["state_hashes"][name] = mother.fingerprint()
        cohort["mother_snapshots"][name] = mother.snapshot()
        item["seed_holdings"] = sorted(mother.account.positions[0])
        cohort["books"][name] = {}
        restricted = item["sector"] in ("BANK","A","D")
        for arm in ARMS:
            cohort["books"][name][arm] = mother.fork().snapshot()
        if restricted:
            branch_name = "industry-"+name
            cohort["meta"][branch_name] = item | {"group":item["sector"],"weight":"1/4"}
            cohort["books"][branch_name] = {a:mother.fork().snapshot() for a in ("B","C")}
            cohort["state_hashes"][branch_name] = mother.fingerprint()
        item["group"] = "MAIN"
    cohort["stage"] = "tracking"


def execute_cohort(cohort,day,tape,sectors):
    result = {}
    for name, arms in cohort["books"].items():
        result[name] = {}
        for arm, snapshot in arms.items():
            branch = Branch.restore(snapshot)
            row = branch.execute(day,tape)
            arms[arm] = branch.snapshot()
            values = Counter()
            for code,value in row["holding_values"].items():
                values[sectors.get(code,"UNKNOWN")] += value
            row["industry_values"] = dict(values)
            row["seed_holdings"] = cohort["meta"][name].get("seed_holdings",[])
            result[name][arm] = row
    return result


def schedule_cohort(cohort,day,signal,state,period):
    prices = {c:q["close_cents"] for c,q in day["quotes"].items()}
    if not signal["ranking"]:
        return []
    decisions = []
    for name,arms in cohort["books"].items():
        item = cohort["meta"][name]
        group = item["group"]
        candidates = signal["ranking"]
        if group!="MAIN":
            candidates = [c for c in candidates if signal["industries"].get(c)==state["industries"][group]]
        for arm, snapshot in arms.items():
            branch = Branch.restore(snapshot)
            pre_state = branch.fingerprint()
            selected = plan_targets(branch,candidates,signal["expected"],prices,day["next_day"],arm,
                                    signal_day=day["day"],period=period)
            if selected["pre_state_sha256"] != pre_state:
                raise ValueError("Decision does not bind the continuous pre-trade branch state")
            arms[arm] = branch.snapshot()
            decisions.append(dict(cohort=cohort["start"],book=name,arm=arm,**selected))
    return decisions


def setup_admission(day, packet, when, synthetic, config):
    if not day["month_end"]:
        raise ValueError("Preparation must start at the first eligible exchange month end")
    if synthetic:
        return
    launch = config.get("launch")
    if launch and day["day"] != launch["schedule"]["warmup_date"]:
        raise ValueError("Preparation must start on the registered warmup date")
    previous = packet.get("previous_month_end")
    if not previous:
        raise ValueError("Previous month-end proof is required to establish the first eligible setup")
    row = verify_external(previous,config.get("packet_public_key_pem"))
    prior = utc_time(row["cutoff"])
    registered = utc_time(when)
    if (row.get("type")!="pr43_month_end" or row.get("source")!=config["sources"]["calendar"]
            or month_number(row["day"])+1!=month_number(day["day"])
            or not prior<=registered<utc_time(day["cutoff"]) or day["day"]<=MIN_DATE):
        raise ValueError("Preparation is not the first eligible month end after registration")


def apply_packet(state,packet,config,synthetic,when,mode):
    rows,decisions,signals,preparation,restarts = [],[],[],[],[]
    schedule = config.get("launch", {}).get("schedule", {})
    if state["setup_day"] is not None and "warmup" in packet:
        raise ValueError("The original warmup is immutable")
    if schedule and mode == "prepare":
        from research.v2.phase25_forward_pack import lookup_sessions, validate_actions

        axis = lookup_sessions(packet["days"])
        for day in packet["days"]:
            if not isinstance(day.get("actions"), list):
                raise ValueError("Preparation needs an explicit company action table")
            validate_actions(day, axis)
    for day in packet["days"]:
        validate_session(day,state["last"],config,synthetic)
        if mode=="prepare" and state["phase"]!="preparing":
            raise ValueError("Preparation packet has data after its branch close")
        if mode=="append" and state["phase"]!="tracking":
            raise ValueError("Observation packet has sessions outside its registered window")
        if state["setup_day"] is None:
            setup_admission(day,packet,when,synthetic,config)
            load_warmup(state,packet.get("warmup",{}),day,synthetic,config)
        ingest_day(state,day,config,synthetic)
        close_signal = None
        if state["setup_day"] is None:
            close_signal = issue_signal(state,day,config,synthetic)
            signals.append(close_signal)
            groups,cohort = make_cohort(day,close_signal,config)
            state.update(setup_day=day["day"],industries=groups,setup_receipt=cohort["evidence"])
            state["cohorts"]["main"] = cohort
            if cohort["stage"]=="insufficient":
                state["phase"] = "insufficient"
                break
            continue
        market = day_market(day)
        sectors = industry_asof(state["industry"],day["cutoff"])
        today = {}
        for name,cohort in state["cohorts"].items():
            if cohort["stage"] in ("preparing","tracking"):
                try:
                    today[name] = execute_cohort(cohort,day,market,sectors)
                except KeyError as exc:
                    raise ValueError(f"Missing required quote or action record for {exc}") from exc
                cohort["days"] += 1
        if state["phase"]=="preparing":
            fork = schedule.get("fork_date")
            if fork and (day["day"] > fork or day["month_end"] != (day["day"] == fork)):
                raise ValueError("Preparation cannot move the registered fork close")
            preparation.append(dict(day=day["day"],accounts=today["main"]))
            if day["month_end"]:
                main = state["cohorts"]["main"]
                clone_cohort(main)
                state.update(phase="tracking",branch_day=day["day"])
                state["prepare_return_paths"] = {key:item["mother"]["nav_cents"] for key,item in today["main"].items()}
            else:
                continue
        else:
            period = state["completed"]+1
            first_end = schedule.get("first_month_end")
            if period == 1 and first_end and (day["day"] > first_end or day["month_end"] != (day["day"] == first_end)):
                raise ValueError("Observation cannot move the registered first month-end close")
            rows.append(dict(day=day["day"],period=period,start_signal=state["signal_day"],
                             state=state["period_state"],accounts=today["main"]))
            for name, daily in today.items():
                if name!="main" and state["cohorts"][name]["stage"]=="tracking":
                    restarts.append(dict(cohort=name,day=day["day"],period=period,start_signal=state["signal_day"],
                                         state=state["period_state"],accounts=daily))
            if not day["month_end"]:
                continue
            state["completed"] += 1
            for name, cohort in state["cohorts"].items():
                if name!="main" and cohort["stage"]=="tracking" and cohort["start"]+11==state["completed"]:
                    cohort["stage"]="complete"
            if state["completed"]==MONTHS:
                state["phase"]="complete"
                continue
        close_signal = issue_signal(state,day,config,synthetic)
        signals.append(close_signal)
        state.update(period_state=close_signal["market_state"],signal_day=close_signal["signal_day"])
        for cohort in state["cohorts"].values():
            if cohort["stage"]=="preparing" and cohort["start"]==state["completed"]+1:
                clone_cohort(cohort)
            if cohort["stage"]=="tracking":
                decisions.extend(schedule_cohort(cohort,day,close_signal,state,state["completed"]+1))
        if (start:=state["completed"]+2) in RESTARTS:
            _,cohort = make_cohort(day,close_signal,config,fixed=state["industries"],start=start)
            state["cohorts"][str(start)] = cohort
    return dict(rows=rows,decisions=decisions,signals=signals,preparation=preparation,restart_rows=restarts)



def verdict_markdown(result):
    evidence = "合成演练" if not result["formal"] else "正式纸面前瞻"
    title = {"MIGRATION_SUPPORTED":"指定环境内支持迁移","AVERAGE_EFFECT_ONLY":"平均有效，迁移尚未建立",
             "PRIMARY_NOT_ESTABLISHED":"主机制未证实","HARM":"出现净损害方向证据",
             "UNIDENTIFIABLE":"无法识别或覆盖不足","INVALID_EVIDENCE":"证据失效"}
    lines = ["# PR43 低换手前瞻裁决", "", f"{evidence}。{result['months']} 个完整持有月。",
             f"裁决为{title[result['verdict']]}。主合取 p 值为 {result['p0']:.6g}。",
             "", "| 对照或环境 | 年化净对数增长差 | 年化换手节约 | 分歧信号月 |",
             "| --- | --- | --- | --- |"]
    for name,row in (("C−B",result["primary"]),*result["environments"].items(),*result["secondary"].items()):
        lines.append(f"| {name} | {row['theta']['value']} | {row['tau']['value']} | {len(row['divergence_signal_months'])} |")
    lines += ["","净收益、点态区间、同步抽样摘要与 Holm 结果见 verdict.json。准备期、初仓族及各次重启单列。",
              "换手节约使用前一日权益作分母，路径统计另报签发口径的年化单边换手。",
              "本报告所列撮合均为模拟，不代表实际成交。",""]
    return "\n".join(lines)


class RunStore:
    """Single-writer hash-chained commits. Each commit carries a complete recoverable state."""
    def __init__(self,path,*,synthetic=False):
        raw = Path(path).absolute()
        self.path = raw.resolve()
        self.synthetic = synthetic
        if raw.is_symlink() or (self.path.is_relative_to(ROOT/"reports") and self.path.parent!=OUT):
            raise ValueError("Run output must be isolated from historical reports")
        if synthetic and self.path.is_relative_to(ROOT):
            raise ValueError("Synthetic outputs require an external test directory")

    def publish(self,name,data):
        path = self.path/name
        if path.is_symlink():
            raise ValueError("Linked output file")
        with NamedTemporaryFile(dir=self.path,prefix=".stage-",delete=False) as stream:
            stream.write(data if isinstance(data,bytes) else canonical(data))
            stream.flush()
            os.fsync(stream.fileno())
            stage = Path(stream.name)
        try:
            stage.replace(path)
            if os.name!="nt":
                fd = os.open(self.path,os.O_RDONLY|os.O_DIRECTORY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        finally:
            stage.unlink(missing_ok=True)

    def read(self,name):
        path = self.path/name
        if path.is_symlink() or path.stat().st_nlink!=1:
            raise ValueError("Unsafe run file")
        return json.loads(path.read_bytes())

    def protocol_for_run(self,config):
        return protocol(config,self.synthetic) | dict(run_id=self.path.name,
                    idempotency="run_id + command + first and last exchange sessions + SHA-256 of input")

    def lock_content(self, definition):
        result = definition | {"protocol_sha256": digest(definition),
                               "lock_status": "SYNTHETIC" if self.synthetic else "DRAFT"}
        return result | {"formal": False} if definition["config"].get("launch") else result

    def lock(self,config,receipt=None):
        with forbid_http() as audit, writer_lock(self.path):
            definition = self.protocol_for_run(config)
            launch = config.get("launch")
            if launch and (self.synthetic or receipt):
                raise ValueError("A scheduled formal lock can only activate through offline RFC 3161 verification")
            content = self.lock_content(definition)
            if (self.path/"lock.json").exists():
                if self.read("lock.json")!=content:
                    raise ValueError("Immutable protocol lock conflict")
            else:
                from research.v2.phase25_forward_registration import exact_json

                self.publish("lock.json", exact_json(content) if launch else content)
            if receipt:
                if self.synthetic:
                    raise ValueError("Synthetic runs cannot register")
                if (self.path/"registration.json").exists():
                    if self.read("registration.json")!=receipt:
                        raise ValueError("Immutable registration conflict")
                else:
                    try:
                        if set(config.get("sources",{}))!=set(SOURCE_ROLES) or not config.get("bank_industry") or (
                                not config.get("packet_public_key_pem") or not SHA256.fullmatch(config.get("warmup_sha256",""))):
                            raise ValueError("Formal registration needs a pinned feed, history, and source roles")
                        proof = verify_external(receipt,config.get("registry_public_key_pem"))
                        stamp = utc_time(proof["registered_at"])
                        if (proof.get("type")!="pr43_registration" or proof.get("sha256")!=content["protocol_sha256"]
                                or not proof.get("receipt_id") or not proof.get("authority")
                                or stamp>datetime.now(timezone.utc) or stamp.astimezone(CN).date().isoformat()<=MIN_DATE):
                            raise ValueError("Registration receipt does not bind this protocol and clock")
                    except (KeyError,TypeError,ValueError,OSError,subprocess.TimeoutExpired) as error:
                        return dict(status="DRAFT",registered_at=None,registration_error=str(error),
                                    protocol_sha256=content["protocol_sha256"],
                                    market_http_requests=audit["market_http_requests"])
                    self.publish("registration.json",receipt)
            status,when = self.registration(content)
            return dict(status=status,formal=status=="REGISTERED" and bool(launch),registered_at=when,
                        protocol_sha256=content["protocol_sha256"],
                        market_http_requests=audit["market_http_requests"])

    def configuration(self):
        saved = self.read("lock.json")
        expected = self.protocol_for_run(saved["config"])
        if saved != self.lock_content(expected):
            raise ValueError("Installed code, input configuration or protected evidence differs from the lock")
        if saved["config"].get("launch"):
            from research.v2.phase25_forward_registration import exact_json

            if (self.path / "lock.json").read_bytes() != exact_json(saved):
                raise ValueError("Formal lock file differs from its canonical bytes")
        return saved

    def registration(self,config):
        if self.synthetic:
            return "SYNTHETIC",None
        if config["config"].get("launch"):
            from research.v2.phase25_forward_registration import registration_status

            return registration_status(self, config)
        if not (self.path/"registration.json").is_file():
            return "DRAFT",None
        proof = verify_external(self.read("registration.json"),config["config"].get("registry_public_key_pem"))
        stamp = utc_time(proof["registered_at"])
        if (proof.get("type")!="pr43_registration" or proof.get("sha256")!=config["protocol_sha256"]
                or not proof.get("receipt_id") or not proof.get("authority")
                or stamp>datetime.now(timezone.utc) or stamp.astimezone(CN).date().isoformat()<=MIN_DATE):
            raise ValueError("Invalid immutable registration evidence")
        # Legacy receipts remain readable. Only a verified timestamp can run the formal study.
        return "DRAFT", None

    def journal_files(self):
        return sorted(p.name for p in self.path.glob("commit-*.json") if re.fullmatch(r"commit-\d{8}\.json",p.name))

    def check_commit(self,record):
        if record["commit_sha256"]!=digest({k:v for k,v in record.items() if k!="commit_sha256"}):
            raise ValueError("Journal commit hash mismatch")
        if record["state_sha256"]!=digest(record["state"]):
            raise ValueError("Snapshot hash mismatch")
        if record["input_sha256"] != digest(record["input"]):
            raise ValueError("Journal input hash mismatch")
        if any(not SHA256.fullmatch(row["pre_state_sha256"]) for row in record["decisions"]):
            raise ValueError("Invalid decision pre-state hash")
        return record

    def head(self):
        last = {}
        for last in self.journal():
            pass
        return last

    def journal(self):
        previous = previous_state = None
        keys = {}
        for i,name in enumerate(self.journal_files(),1):
            row = self.check_commit(self.read(name))
            if row["sequence"]!=i or name!=f"commit-{i:08d}.json" or row["previous_sha256"]!=previous:
                raise ValueError("Journal chain break")
            if ("previous_state_sha256" in row and row["previous_state_sha256"] != previous_state
                    or row["key"] in keys):
                raise ValueError("Journal state or batch continuity break")
            keys[row["key"]] = row["input_sha256"]
            if row["keys"] != keys:
                raise ValueError("Journal business keys differ from the previous chain")
            previous, previous_state = row["commit_sha256"], row["state_sha256"]
            yield row

    def prepare(self, packet):
        return self.apply("prepare",packet)

    def append(self, packet, *, pack_sha256=None):
        return self.apply("append", packet, pack_sha256=pack_sha256)

    def apply(self, mode, packet, *, pack_sha256=None):
        with forbid_http() as audit, writer_lock(self.path):
            locked = self.configuration()
            status,when = self.registration(locked)
            if not packet or not packet.get("days"):
                return dict(status=WAITING, registration_status=status, formal=status=="REGISTERED", market_http_requests=0)
            if packet.get("synthetic") is not self.synthetic:
                raise ValueError("Synthetic and formal data namespaces cannot mix")
            if status=="DRAFT":
                return dict(status=WAITING, registration_status=status, formal=False, reason="external_registration_required",
                            market_http_requests=0)
            if not self.synthetic and any(utc_time(d["cutoff"])>datetime.now(timezone.utc) for d in packet["days"]):
                return dict(status=WAITING, registration_status=status, reason="session_not_yet_observed",market_http_requests=0)
            if mode == "append" and not self.synthetic:
                from research.v2.phase25_forward_pack import verify_pack

                if not SHA256.fullmatch(pack_sha256 or ""):
                    raise ValueError("Formal monthly append requires a verified pack manifest")
                month = check_day(packet["days"][0]["day"])[:7]
                verified, _ = verify_pack(self, self.path / "packs" / month, pack_sha256)
                if verified != packet:
                    raise ValueError("Append packet differs from the registered monthly pack")
            key = f"{mode}:{packet['days'][0]['day']}:{packet['days'][-1]['day']}"
            prior = self.head()
            checksum = digest(packet)
            if key in prior.get("keys",{}):
                if prior["keys"][key]!=checksum:
                    raise ValueError("Input digest conflict for business key")
                return dict(status="ALREADY_APPLIED",key=key,market_http_requests=0)
            if (self.path/"final.commit.json").exists():
                raise ValueError("The final adjudication has already been committed")
            state = deepcopy(prior["state"]) if prior else empty_state()
            if mode=="append" and (not prior or state["phase"]=="preparing"):
                return dict(status=WAITING, registration_status=status, reason="preparation_not_complete",
                            market_http_requests=0)
            extra = apply_packet(state,packet,locked["config"],self.synthetic,when,mode)
            number = prior.get("sequence",0)+1
            data = dict(sequence=number,key=key,previous_sha256=prior.get("commit_sha256"),input_sha256=checksum,
                        previous_state_sha256=prior.get("state_sha256"),
                        keys=prior.get("keys",{}) | {key:checksum},input=packet,state=state,
                        state_sha256=digest(state),**extra)
            if pack_sha256:
                data["pack_manifest_sha256"] = pack_sha256
            self.publish(f"commit-{number:08d}.json",data | {"commit_sha256":digest(data)})
            main = state["cohorts"].get("main",{})
            meta = main.get("meta",{})
            branches = sum(len(arms) for arms in main.get("books",{}).values()) if state["branch_day"] else 0
            status = ("PREPARATION_INSUFFICIENT" if state["phase"]=="insufficient" else
                      ("PREPARED" if state["branch_day"] else "PREPARING") if mode=="prepare"
                      else "APPENDED")
            if self.synthetic and status=="APPENDED":
                status += "_SYNTHETIC"
            return dict(status=status,market_http_requests=audit["market_http_requests"],branch_day=state["branch_day"],
                        completed_months=state["completed"],mothers=sum(not k.startswith("industry-") for k in meta),
                        branches=branches,state_sha256=data["state_sha256"])

    def finalize(self,*,test_months=None):
        with forbid_http() as audit, writer_lock(self.path):
            locked = self.configuration()
            status,_ = self.registration(locked)
            if test_months is not None and (not self.synthetic or not 1<=test_months<=MONTHS):
                raise ValueError("A short verdict requires the explicit synthetic namespace")
            if self.synthetic and test_months is None:
                raise ValueError("Specify the synthetic test month count explicitly")
            months = test_months if self.synthetic else MONTHS
            if status == "DRAFT":
                raise ValueError("Formal adjudication requires 60 complete months and verified registration")
            final_path = self.path/"final.commit.json"
            if final_path.exists():
                final = self.read(final_path.name)
                if final["sha256"]!=digest(final["verdict"]):
                    raise ValueError("Final verdict integrity check failed")
                if final["verdict"]["months"]!=months or final["verdict"]["formal"] is self.synthetic:
                    raise ValueError("A different adjudication has already been committed")
            else:
                head = self.head()
                state = head.get("state",{})
                if state.get("completed",0)!=months or state.get("last",{}).get("month_end") is not True or status=="DRAFT":
                    raise ValueError(f"Formal adjudication requires 60 complete months and registration (requested {months})")
                rows,restarts = [],defaultdict(list)
                for entry in self.journal():
                    rows.extend(entry["rows"])
                    for row in entry["restart_rows"]:
                        restarts[row["cohort"]].append(row)
                answer = adjudicate(rows,state["cohorts"]["main"]["meta"],months,invalid=state["invalid"],
                                    industry_proven=state["industry_proven"])
                cohorts = {}
                for k,cohort in state["cohorts"].items():
                    if k=="main":
                        continue
                    if cohort["stage"]=="complete":
                        rows_for_cohort = restarts[k]
                        arms = {key:list(books) for key,books in cohort["books"].items()}
                        cohorts[k] = dict(status="completed_12_months",start=cohort["start"],
                                          paths=path_metrics(rows_for_cohort,arms))
                    else:
                        cohorts[k] = dict(status=cohort["stage"],evidence=cohort["evidence"])
                for key, arms in answer["paths"].items():
                    setup_key = key.removeprefix("industry-")
                    for arm, metrics in arms.items():
                        if arm in ARMS:
                            metrics["setup_end_nav_cents"] = state["prepare_return_paths"][setup_key]
                            metrics["net_since_open_pct"] = 100*(metrics["end_nav_cents"]/(CAPITAL*100)-1)
                verdict = answer | dict(status="SYNTHETIC_FINALIZED" if self.synthetic else "FINALIZED",
                                        formal=not self.synthetic,months=months,head_sha256=head["commit_sha256"],
                                        protocol_sha256=locked["protocol_sha256"],initial_branches=state["cohorts"]["main"]["state_hashes"],
                                        setup=state["setup_receipt"],fixed_industries=state["industries"],
                                        restart_sensitivity=cohorts,market_http_requests=audit["market_http_requests"])
                final = dict(verdict=verdict,sha256=digest(verdict))
                self.publish(final_path.name,final)
            self.publish("verdict.json",final["verdict"])
            self.publish("report.md",verdict_markdown(final["verdict"]).encode())
            return final["verdict"]


def fixture_codes():
    return [f"600{i:03d}.SH" for i in range(1,19)]


def synthetic_inputs(months):
    """Deterministic fixture for the test namespace only. No market data is read."""
    if not 1<=months<=MONTHS:
        raise ValueError("Invalid synthetic month count")
    from calendar import monthrange
    months_dates = []
    for m in range(months+3):
        year,month = 2027+m//12,1+m%12
        month_last = date(year,month,monthrange(year,month)[1])
        month_first = date(year,month,1)
        while month_first.weekday()>4:
            month_first += timedelta(days=1)
        while month_last.weekday()>4:
            month_last -= timedelta(days=1)
        months_dates.append((month_first,month_last))
    calendar = [months_dates[0][1],*(d for pair in months_dates[1:-1] for d in pair),months_dates[-1][0]]
    codes = fixture_codes()
    banks = dict(zip(codes,["BANK"]*6+["A"]*6+["D"]*6,strict=True))
    days = []
    for i,(d,next_d) in enumerate(zip(calendar,calendar[1:]),120):
        ds,nd = d.isoformat(),next_d.isoformat()
        month_end = d.month!=next_d.month
        open_time = ds+"T09:30:00+08:00"
        close_time = ds+"T18:00:00+08:00"
        record = dict(day=ds,index=i,next_day=nd,open_at=open_time,cutoff=close_time,
                      next_open_at=nd+"T09:30:00+08:00",month_end=month_end,
                      benchmark=dict(code=BENCHMARK,index=i,available_at=close_time,close=100+i))
        record["quotes"] = {c:dict(open_cents=1000+(i-120)*(j%3),close_cents=1000+(i-120)*(j%3),
                                    lower_cents=800,upper_cents=2000,adv_cents=10**10,
                                    opened=True,member=True) for j,c in enumerate(codes)}
        if i == 120:
            stamps = dict(source="fixture",effective_at=open_time,as_of=close_time,available_at=close_time,
                          version="fixture-1")
            record["industry"] = [dict(stamps,code=c,industry=banks[c]) for c in codes]
            record["membership"] = [dict(stamps,code=c,member=True) for c in codes]
        if month_end:
            order = codes if i==120 else codes[(i-119)%9:] + codes[:(i-119)%9]
            record["signal"] = dict(fixture_ranking=order,fixture_expected=dict.fromkeys(codes,0.))
        days.append(record)
    warmup = {"benchmark":[dict(index=i,available_at="2027-01-28T17:00:00+08:00",close=100+i)
                            for i in range(61,120)]}
    # Pre-branch cash receivable and locked bonus shares exercise real state carry.
    days[2]["actions"] = [dict(code=codes[0],record_date=days[1]["day"],ex_date=days[2]["day"],
                                cash_per_share=.13,bonus=.1,pay_date=days[3]["day"],
                                pay_index=days[3]["index"],share_date=days[4]["day"],share_index=days[4]["index"])]
    return dict(prepare=dict(synthetic=True,days=days[:3],warmup=warmup),
                append=[dict(synthetic=True,days=days[j:j+2]) for j in range(3,len(days),2)])

