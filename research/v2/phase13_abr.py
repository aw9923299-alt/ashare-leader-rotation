"""Close-timed abnormal announcement returns on the signed stock calendar."""

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass

import numpy as np

from core.factor_court import cross_section, hac_t, mean
from research.v2.phase10_factors import weighted_quintiles
from research.v2.phase13_track_a import extreme_tail
from scripts.run_phase4a_research import open_returns, spearman

RULES = {"ABR_VETO_NEW_5PCT": False, "ABR_VETO_NEW_Q1": False, "ABR_VETO_ALL_5PCT": True}
AGE = 60
FACTORS = ("ABR", "ValueDiv_v2", "IVOL_60D", "LOW_TURNOVER_20D")


@dataclass(frozen=True)
class Announcement:
    code: int
    period: str
    actual_date: str
    first_session: int
    effective_session: int
    visible_session: int
    abr: float


def announcement_returns(days, columns, adj, index, opened, suspensions, terminal, rows):
    outcomes, audit = [], Counter()
    shifts = []
    index = np.asarray(index, dtype=float)
    for row in rows:
        code = columns[row["ts_code"]]
        # The compiled table supplies ISO values. Missing actual dates have no substitute.
        actual = row.get("actual_date")
        if not actual:
            audit["missing_actual_date"] += 1
            continue
        first = i = bisect_left(days, actual)
        retirement = terminal.get(code, len(days))
        if i < len(days) and suspensions[i, code]:
            while i < min(retirement, len(days)) and suspensions[i, code] and not opened[i, code]:
                i += 1
            if i > first:
                audit["suspended_shift"] += 1
                shifts.append(dict(ts_code=row["ts_code"], end_date=row["end_date"], actual_date=actual,
                                   initial_session=days[first], resumed_session=days[i] if i < min(retirement, len(days))
                                   and opened[i, code] else None, shifted_sessions=i - first))
        if i < 2 or i + 1 >= min(retirement, len(days)):
            audit["out_of_window_or_delisted"] += 1
            continue
        prices = adj[i - 2:i + 2, code]
        ix = index[i - 2:i + 2]
        if not (opened[i - 2:i + 2, code].all() and np.isfinite(prices).all() and (prices > 0).all()
                and np.isfinite(ix).all() and (ix > 0).all()):
            audit["incomplete_return_window"] += 1
            if i > first:
                audit["shifted_incomplete_return_window"] += 1
            continue
        relative = (prices[-1] / prices[0] - 1) - (ix[-1] / ix[0] - 1)
        outcomes.append(Announcement(code, row["end_date"], actual, first, i, i + 1, float(relative)))
    audit["eligible"] = len(outcomes)
    return outcomes, dict(audit, shifts=shifts)


def visible_panel(shape, events):
    result = np.full(shape, np.nan)
    for event in sorted(events, key=lambda e: (e.visible_session, e.period, e.actual_date)):
        start = event.visible_session
        result[start:start + AGE, event.code] = event.abr
    return result


def abr_vetoes(market, panel, sessions):
    by_threshold, by_quintile = {}, {}
    for i in sessions:
        values = np.where(market.member[i], panel[i], np.nan)
        by_threshold[i] = frozenset(map(int, np.flatnonzero(values <= -.05)))
        worst = extreme_tail(values, .20, highest=False)
        by_quintile[i] = frozenset(map(int, worst[values[worst] < 0]))
    return {key: (by_quintile if key.endswith("Q1") else by_threshold, force) for key, force in RULES.items()}


def factor_court(market, features, panel, span, window):
    series, correlation = defaultdict(list), defaultdict(list)
    for frequency, dates, spacing in (("monthly", market.month_end, 20), ("weekly", market.weeks, 5)):
        for i in sorted(dates):
            if not span[0] <= market.days[i] <= span[1]:
                continue
            names = np.flatnonzero(market.member[i] & market.stock.opened[i])
            score = panel[i, names]
            data = features.at(i, names) | {"ABR": score}
            data["IVOL_60D"] = -data["IVOL_60D"]
            for a_pos, a in enumerate(FACTORS):
                for b in FACTORS[a_pos:]:
                    correlation[frequency, a, b].append(spearman(data[a], data[b]))
            mv = market.stock.panel["circ_mv"][i - 1, names]
            main = features.mainboard[names] & np.isfinite(mv) & (mv > 0)
            for horizon in (20, 60):
                j = i + 1 + horizon
                if j >= len(market.days) or market.days[j] > span[1]:
                    continue
                labels = open_returns(market.stock, i + 1, j)[names]
                for weighting, mask in (("EW", np.ones(len(names), dtype=bool)), ("Mainboard-VW", main)):
                    x, y = score[mask], labels[mask]
                    row = cross_section(x, y)
                    q = (weighted_quintiles(x, y, mv[mask]) if weighting == "Mainboard-VW"
                         else [row[f"q{k}_pct"] for k in range(1, 6)])
                    spread = q[-1] - q[0] if all(value is not None for value in q) else None
                    series[frequency, horizon, weighting, horizon // spacing].append((row["ic"], spread, row["labelled"]))
    stats = []
    for (frequency, horizon, weighting, lag), results in series.items():
        ic, spread, count = zip(*results)
        valid = np.asarray([v for v in ic if v is not None], dtype=float)
        sd = valid.std(ddof=1) if len(valid) > 1 else 0.
        stats.append(dict(window=window, freq=frequency, horizon=horizon, factor="ABR", weighting=weighting,
                          signals=len(count), labels=sum(count), rank_ic=mean(ic), icir=float(valid.mean() / sd) if sd else None,
                          ic_t_hac=hac_t(ic, lag), q5_q1_pp=mean(spread), spread_t_hac=hac_t(spread, lag), hac_lags=lag))
    matrices = []
    for freq in ("monthly", "weekly"):
        for a in FACTORS:
            for b in FACTORS:
                k = (freq, a, b) if FACTORS.index(a) <= FACTORS.index(b) else (freq, b, a)
                values = correlation[k]
                matrices.append(dict(window=window, freq=freq, factor=a, other_factor=b,
                                     rank_corr=mean(values), signals=sum(v is not None for v in values)))
    return stats, matrices
