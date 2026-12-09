"""Native-factor court and registered portfolio ablations."""

from collections import Counter, defaultdict
from datetime import date
from functools import lru_cache

import numpy as np

from core.factor_court import cross_section, hac_t, mean, midranks
from research.v2.phase10_factors import weighted_quintiles
from research.v2.phase14_books import BASE, defense_replay, macro_replay
from research.v2.phase14_study import blend
from research.v2.phase15_three_pillar_observer import MACRO
from research.v2.phase20_extremes_resonance import windows
from research.v2.phase25_arena import (EXISTING, HORIZON, arena_replay, feature_matrix, finite_ranks,
                                       score_forecasts, tail_preserving_horizon_returns)
from research.v2.phase25a_zero_http_audit import SPANS
from research.v2.unified_book import replay as replay_stock
from scripts.run_phase4a_research import open_returns

NATIVE_COLUMNS = ("de_ratio_90d", "net_insider_90d", "eps_rev_60d", "upgrade_ratio_90d")
FACTOR_NAMES = ("NET_INSIDER_90D", "DE_RATIO_90D", "EPS_REV_60D", "UPGRADE_RATIO_90D", "CONSENSUS_X_IND_MOM240")
NATIVE_MODELS = ("N1_HOLDER_SELL_VETO", "N2_CONSENSUS_OFFENSE", "N3_NATIVE_THREE_LEG",
                 "N4_VALUEDIV_CONSENSUS_BLEND", "N5_RIDGE_PLUS_NATIVE")
MAINBOARD = ("000","001","002","003","600","601","603","605")
HORIZONS = (20, 60)
BIAS_MAX = .10


def attach_native(db, market, frames):
    securities = {code: c for c, code in enumerate(market.stock.codes)}
    sessions = {date.fromisoformat(market.days[i]): i for i in frames}
    rows = db.execute("""
        SELECT h.trade_date,h.ts_code,h.de_ratio_90d,h.net_insider_90d,c.eps_rev_60d,c.upgrade_ratio_90d
        FROM v_cn_pit_holdertrade_90d h JOIN v_cn_pit_consensus_60d c USING (trade_date,ts_code)
        WHERE h.trade_date=ANY(?)
    """, [list(sessions)]).fetchall()
    signals = defaultdict(dict)
    for day, code, *values in rows:
        if code in securities:
            signals[sessions[day]][securities[code]] = values
    expected = sum(len(names) for names, _ in frames.values())
    observed = 0
    for i, (names, fields) in frames.items():
        block = np.asarray([signals[i].get(c, [np.nan]*len(NATIVE_COLUMNS)) for c in names], dtype=float)
        block = block.reshape(len(names), len(NATIVE_COLUMNS))
        observed += sum(c in signals[i] for c in names)
        fields.update(zip(NATIVE_COLUMNS, block.T, strict=True))
    if expected != observed:
        raise ValueError("The native signal universe is missing eligible signed price rows")
    return {key: sum(int(np.isfinite(fields[key]).sum()) for _,fields in frames.values())
            for key in NATIVE_COLUMNS}


def training_samples(stock, frames, monthly, end, keys=EXISTING, labels=None, *, constituent_required=True):
    samples = {}
    for i in sorted(frames.keys() & monthly):
        if i + HORIZON + 1 >= end:
            continue
        names, fields = frames[i]
        y = (labels[i, HORIZON] if labels is not None else
             tail_preserving_horizon_returns(stock, i+1, end=end, constituent_required=constituent_required))
        if getattr(y, "constituent_required", None) is not constituent_required:
            raise ValueError("Cached entry labels lack the matching membership requirement")
        available = y.available_session[names]
        eligible = np.isfinite(fields["ValueDiv_v2"])
        samples[i] = feature_matrix(fields, keys), np.where(eligible, y.returns[names], np.nan), available
    return samples


def tail_audit(stock, frames, monthly, end, *, constituent_required=True):
    labels, outcomes = {}, {}
    for horizon in HORIZONS:
        count = Counter()
        entry_blockers = Counter()
        sample, original = [], []
        constrained_returns = []
        for i in sorted(monthly & frames.keys()):
            if i+1+horizon >= end:
                continue
            result = tail_preserving_horizon_returns(stock, i+1, horizon, end=end,
                                                    constituent_required=constituent_required)
            labels[i,horizon] = result
            if stock.days[i] < SPANS["W1"][0]:
                continue
            candidates = np.asarray(frames[i][0], dtype=int)
            entry_blockers.update(reason for reason in result.entry_blocker[candidates] if reason is not None)
            keep = np.isfinite(result.returns)
            previous = open_returns(stock, i+1, i+1+horizon)
            sample.extend(result.returns[keep])
            original.extend(previous[keep & np.isfinite(previous)])
            constrained_returns.extend(result.returns[result.exit_constrained])
            count.update(result.reason[keep])
        def distribution(values):
            if not len(values):
                return dict(count=0)
            q = np.quantile(values, (.1,.5,.9))
            return dict(count=len(values), mean=float(np.mean(values)), p10=float(q[0]), p50=float(q[1]), p90=float(q[2]))
        outcomes[str(horizon)] = dict(reasons=dict(count), entry_blockers=dict(entry_blockers),
                                      tail_preserving=distribution(sample),
                                      conditional_exits=distribution(original), constrained=distribution(constrained_returns))
    return labels, outcomes


def holder_veto(decrease):
    observed = decrease[np.isfinite(decrease)]
    cutoff = float(np.quantile(observed, .90)) if len(observed) else np.inf
    return np.isfinite(decrease) & ((decrease >= .005) | ((decrease > 0) & (decrease >= cutoff)))


def native_signals(frames):
    screened, offense, value_blend = {}, {}, {}
    for i, (names, data) in frames.items():
        value = data["ValueDiv_v2"]
        veto = holder_veto(data["de_ratio_90d"])
        screened[i] = set(names[np.isfinite(value) & ~veto])
        revisions = finite_ranks(data["eps_rev_60d"])
        consensus = .5 * (revisions + data["IND_X_MOM240"])
        take = ~veto & (data["bias20"] <= BIAS_MAX) & np.isfinite(consensus)
        offense[i] = dict(zip(names[take], consensus[take], strict=True))
        mix = np.where(np.isfinite(revisions), .60 * value + .40 * revisions, value)
        take = ~veto & np.isfinite(mix)
        value_blend[i] = dict(zip(names[take], mix[take], strict=True))
    return screened, offense, value_blend


def ranked_correlation(x, y, weight):
    keep = np.isfinite(x) & np.isfinite(y) & np.isfinite(weight) & (weight > 0)
    if keep.sum() < 2:
        return None
    w = weight[keep]
    a, b = midranks(x[keep]), midranks(y[keep])
    a -= np.average(a, weights=w)
    b -= np.average(b, weights=w)
    norm = np.sqrt(np.dot(w,a*a)*np.dot(w,b*b))
    return float(np.dot(w,a*b)/norm) if norm else None


def factor_court(market, frames, end):
    stock = market.stock
    main = np.asarray([code.startswith(MAINBOARD) for code in stock.codes])
    outcomes, correlations = [], []
    for window, span in (("IS", SPANS["IS"]), ("OOS", SPANS["OOS"])):
        first, stop = windows(market.days, span)
        stop = min(stop, end)
        groups, corr = defaultdict(list), defaultdict(list)
        for i in sorted(index for index in market.month_end & frames.keys() if first <= index < stop):
            names, x = frames[i]
            revision = finite_ranks(x["eps_rev_60d"])
            combined = .5 * (revision + x["IND_X_MOM240"])
            scores = dict(zip(FACTOR_NAMES, (x["net_insider_90d"], -x["de_ratio_90d"], x["eps_rev_60d"],
                                              x["upgrade_ratio_90d"], np.where(x["bias20"] <= BIAS_MAX, combined, np.nan)),
                              strict=True))
            scores["ValueDiv_v2"] = x["ValueDiv_v2"]
            mv = stock.panel["circ_mv"][i-1,names]
            universe = main[names] & (mv > 0) & np.isfinite(mv)
            for key, value in scores.items():
                for other, other_values in scores.items():
                    corr[key,other].append(ranked_correlation(value, other_values, np.ones(len(names))))
            for horizon in HORIZONS:
                if i+1+horizon >= stop:
                    continue
                labels = tail_preserving_horizon_returns(stock, i+1, horizon, end=stop).returns[names]
                for key, values in scores.items():
                    section = cross_section(values, labels)
                    q = [section[f"q{j}_pct"] for j in range(1,6)]
                    spread = q[-1]-q[0] if q[-1] is not None and q[0] is not None else None
                    groups[horizon,"EW",key].append((section["ic"], spread, section["labelled"]))
                    vx, vy, vw = values[universe], labels[universe], mv[universe]
                    q = weighted_quintiles(vx, vy, vw)
                    spread = q[-1]-q[0] if q[-1] is not None and q[0] is not None else None
                    groups[horizon,"Mainboard-VW",key].append(
                        (ranked_correlation(vx, vy, vw), spread, int((np.isfinite(vx)&np.isfinite(vy)).sum())))
        for (horizon, weight, key), values in groups.items():
            ic, spread, n = zip(*values, strict=True)
            outcomes.append(dict(window=window, monthly=True, horizon=horizon, weighting=weight, factor=key,
                                 labels=sum(n), sessions=len(n), rank_ic=mean(ic), ic_hac_t=hac_t(ic,horizon//20),
                                 q5_q1_pp=mean(spread), spread_hac_t=hac_t(spread,horizon//20)))
        correlations += [dict(window=window,factor=key,other=other,rank_corr=mean(values),
                              samples=sum(v is not None for v in values)) for (key,other),values in corr.items()]
    return outcomes, correlations


def native_books(context, frames, alpha, labels, capital, *, trained=None):
    market, settings, defense, attack, industries, schedule = context
    span = SPANS["W1"]
    screened, offense, value_blend = native_signals(frames)
    screened_defense = {i: tuple(c for c in rank if c in screened.get(i, ())) for i,rank in defense.items()}
    monthly = market.month_end
    if trained is None:
        keys = EXISTING + NATIVE_COLUMNS
        samples = training_samples(market.stock, frames, monthly, len(market.days), keys, labels=labels)
        trained, expected = score_forecasts(frames, samples, alpha, monthly, keys=keys)
        trained = trained["RIDGE_EXISTING"], expected["RIDGE_EXISTING"]
    ridge_native, ridge_expected = trained

    @lru_cache(maxsize=2)
    def n2(amount):
        leg = amount // 2
        guard = replay_stock(market, span, leg, type(settings)("DEF50", settings.clock, settings.slip, real=True),
                             screened_defense, {}, {}, detail=True)
        by_day = Counter()
        for fill in guard["fills"]:
            by_day[fill["day"]] += fill["gross_cents"]
        guard["daily_gross"] = np.asarray([by_day[d] for d in market.days[guard["first"]:guard["end"]]])
        guard["etf_forecasts"] = {}
        attack_book = arena_replay(market, span, amount-leg, {i:v for i,v in offense.items() if i in monthly},
                                  slots=5, retain=10, industries=industries)
        return blend(guard, attack_book, market.days, amount, .50)

    equity = capital * 3 // 5
    gnb = macro_replay(market, span, capital-equity, settings, MACRO, schedule)
    result = {
        NATIVE_MODELS[0]: defense_replay(market, span, capital, settings, BASE, screened_defense, attack, industries),
        NATIVE_MODELS[1]: n2(capital),
        NATIVE_MODELS[2]: blend(n2(equity), gnb, market.days, capital, .60),
        NATIVE_MODELS[3]: arena_replay(market, span, capital, {i:v for i,v in value_blend.items() if i in monthly},
                                      industries=industries),
        NATIVE_MODELS[4]: arena_replay(market, span, capital, ridge_native, expected=ridge_expected, industries=industries),
    }
    return result, trained
