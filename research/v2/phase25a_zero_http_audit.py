"""Cash controls, bond fallbacks, and calm trend under the signed L3 ledger."""

from collections import defaultdict
from dataclasses import replace
import json
from math import isfinite, sqrt
from pathlib import Path

import numpy as np

from core.factor_court import midranks
from research.lake.build import ETF5
from research.lake.factors import wilder_rsi
from research.v2.factors import OpenSessionMomentum
from research.v2.phase13_track_a import ETFMomentum
from research.v2.phase14_books import BASE, BOND, Trace, defense_replay, macro_replay, select
from research.v2.phase14_study import blend
from research.v2.phase15_three_pillar_observer import MACRO
from research.v2.phase20_extremes_resonance import BLOCK, DRAWS, SPANS as ORIGINAL_SPANS, windows
from research.v2.phase20_satellite import annual_path, book_window, summary
from research.v2.portfolio_blend import returns
from research.v2.unified_book import ETF, STOCK, Account, targets

SPANS = ORIGINAL_SPANS | {"Y2026": ("2026-01-05", "2026-11-20")}
UMBRELLAS = ("U1_WEAK_BOND", "U2_ABSMOM_BOND", "U3_MULTIPERIOD_BOND",
             "U4_BOND_WEAK_TO_CASH_U1", "U4_BOND_WEAK_TO_CASH_U2")
U4_MACRO = "U4_BOND_WEAK_TO_CASH_MACRO_GNB"
CALM_LOCK = Path(__file__).resolve().parents[2] / "reports/phase25a_zero_http_audit/phase25a_is_lock.json"
SIGNIFICANCE_ALPHA = .05


def load_calm_rules():
    try:
        rules = json.loads(CALM_LOCK.read_bytes())["protocol"]["calm"]
        slots, retain, short = (rules[key] for key in ("slots", "retain", "short_trade_sessions"))
        bias, rsi, atr = (rules[key] for key in ("bias20_max", "wilder_rsi14_max", "atr_multiple"))
        if (any(type(value) is not int for value in (slots, retain, short))
                or not 0 < slots <= retain or short <= 0
                or any(type(value) not in (int, float) or not isfinite(value) or value <= 0
                       for value in (bias, rsi, atr)) or rsi > 100):
            raise ValueError("Invalid calm rules")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise ValueError(f"Missing or invalid calm protocol in lock {CALM_LOCK}") from exc
    return rules


def cash_book(template, capital):
    nav = np.full(len(template["nav"]), capital * 100, dtype=np.int64)
    zero = np.zeros_like(nav)
    return dict(first=template["first"], end=template["end"], initial=capital * 100,
                nav=nav, cash=nav, daily_gross=zero, daily_cost=zero, gross=0, pnl={}, idle=None)


def annual_volatility(values):
    return float(np.std(values, ddof=1) * sqrt(242))


def match_is_cash_weight(core, mixed, days, span=SPANS["IS"]):
    """Match the executed B4 overlay with the same core path and inert cash."""
    core, mixed = book_window(core, days, span), book_window(mixed, days, span)
    core_returns = returns(core)
    target = annual_volatility(returns(mixed))
    zero = np.zeros_like(core_returns)
    sessions = days[core["first"]:core["end"]]

    def realized(core_weight):
        nav, _ = annual_path(core_returns, zero, sessions, mixed["initial"], core_weight=core_weight)
        return annual_volatility(nav / np.r_[mixed["initial"], nav[:-1]] - 1)

    if target > realized(1.) + 1e-9:
        return dict(status="unattainable", target_is_vol=target, max_cash_control_is_vol=realized(1.))
    lo, hi = 0., 1.
    for _ in range(38):
        mid = (lo + hi) / 2
        if realized(mid) < target:
            lo = mid
        else:
            hi = mid
    weight = min((lo, hi), key=lambda value: abs(realized(value) - target))
    fitted = realized(weight)
    if abs(fitted - target) > 2e-8:
        raise ValueError("IS cash volatility match exceeded cent-rounding tolerance")
    return dict(status="matched", core_weight=weight, cash_weight=1-weight,
                target_is_vol=target, fitted_is_vol=fitted, difference=fitted-target)


def benchmark_books(context, span, capital):
    market, settings, defense, attack, industries, schedule = context
    core = defense_replay(market, span, capital, settings, BASE, defense, attack, industries)
    equity = capital * 3 // 5
    e4m = defense_replay(market, span, equity, settings, BASE, defense, attack, industries)
    gnb = macro_replay(market, span, capital - equity, settings, MACRO, schedule)
    return {"E4M": core, "THREE_PILLAR_60_40": blend(e4m, gnb, market.days, capital, .60)}


def bond_or_cash(picks, bond, bond_momentum):
    if tuple(picks) == (bond,) and np.isfinite(bond_momentum) and bond_momentum <= 0:
        return ()
    return tuple(picks)


def umbrella_rules(market, attack, schedule, end):
    etf = market.etf
    bond = etf.codes.index(BOND)
    risk = tuple(i for i, code in enumerate(etf.codes) if code in ETF5)
    if len(risk) != 5:
        raise ValueError("Expected the five signed broad-market ETFs")
    momentum = ETFMomentum(etf.adjusted[:end], etf.opened[:end])
    absolute, multi = {}, {}
    for i, picks in attack.items():
        slow = [momentum.score(i, c) for c in risk]
        absolute[i] = (bond,) if all(np.isfinite(value) and value <= 0 for value in slow) else picks
        scores = {}
        for c in risk:
            vol = momentum.volatility(i, c)
            raw = [momentum.score(i, c, period, 5) for period in (20, 60, 120)]
            if np.isfinite(vol) and vol > 0 and all(map(np.isfinite, raw)):
                scores[c] = float(np.mean(raw) / vol)
        if scores:
            best = max(scores, key=scores.__getitem__)
            multi[i] = (best,) if scores[best] > 0 else (bond,)
        else:
            multi[i] = ()

    bond_60d = {i: momentum.score(i, bond, 60, 0) for i in set(market.weeks) | attack.keys() | schedule.keys()
                if i < end}

    def weak_bond(i, active, picks):
        return (bond,) if active == .5 else picks

    def cash_if_weak(i, picks):
        return bond_or_cash(picks, bond, bond_60d.get(i, np.nan))

    def u1_cash(i, active, picks):
        return cash_if_weak(i, weak_bond(i, active, picks))

    def u2_cash(i, active, picks):
        return cash_if_weak(i, picks)

    macro_cash = {i: weights if cash_if_weak(i, weights) else {} for i, weights in schedule.items()}
    return dict(zip(UMBRELLAS, ((attack, weak_bond), (absolute, None), (multi, weak_bond),
                                (attack, u1_cash), (absolute, u2_cash)), strict=True)), macro_cash


def umbrella_books(context, span, capital, *, selected=None, rules=None):
    market, settings, defense, attack, industries, schedule = context
    if rules is None:
        rules = umbrella_rules(market, attack, schedule, windows(market.days, span)[1])
    candidates, macro_cash = rules
    e4m = {name: defense_replay(market, span, capital, settings, BASE, defense, picks, industries,
                                attack_override=override) for name, (picks, override) in candidates.items()
           if selected is None or name == selected}
    macro = {name: macro_replay(market, span, capital, settings, MACRO, plan)
             for name, plan in ((MACRO, schedule), (U4_MACRO, macro_cash))}
    return e4m, macro


def wilder_atr(high, low, close):
    result = np.full(len(close), np.nan)
    if len(close) < 14:
        return result
    tr = high - low
    tr[1:] = np.maximum.reduce((tr[1:], np.abs(high[1:] - close[:-1]), np.abs(low[1:] - close[:-1])))
    result[13] = tr[:14].mean()
    for i in range(14, len(result)):
        result[i] = (13 * result[i-1] + tr[i]) / 14
    return result


def chandelier_hit(close, peak, atr, *, multiple=None):
    if multiple is None:
        multiple = load_calm_rules()["atr_multiple"]
    return bool(np.isfinite(atr) and close < peak - multiple * atr)


def calm_features(market, industries, end, *, filtered):
    rules = load_calm_rules()
    bias_max, rsi_max = rules["bias20_max"], rules["wilder_rsi14_max"]
    stock = market.stock
    opened = stock.opened[:end]
    factor = stock.panel["adj_factor"][:end]
    close = stock.panel["close"][:end] * factor
    high = stock.panel["high"][:end] * factor
    low = stock.panel["low"][:end] * factor
    momentum = OpenSessionMomentum(close, opened)
    bias, rsi, atr, fip = (np.full_like(close, np.nan) for _ in range(4))
    for c in range(len(stock.codes)):
        sessions = np.flatnonzero(opened[:, c])
        prices = close[sessions, c]
        if not len(prices):
            continue
        moving = np.convolve(prices, np.ones(20) / 20, mode="valid") if len(prices) >= 20 else []
        if len(moving):
            bias[sessions[19:], c] = prices[19:] / moving - 1
        if len(prices) > 60:
            fip[sessions[60:], c] = np.convolve(np.diff(prices) > 0, np.ones(60) / 60, mode="valid")
        rsi[sessions, c] = wilder_rsi(prices)
        atr[sessions, c] = wilder_atr(high[sessions,c], low[sessions,c], prices)
    rank = {}
    for i in sorted(market.month_end):
        if not i < end:
            break
        codes = np.flatnonzero(market.member[i] & opened[i])
        sectors = defaultdict(list)
        for c in codes:
            move = momentum.score(i, c, 120, 20)
            if np.isfinite(move):
                sectors[industries[c]].append(move)
        order = {key: value for key, value in zip(sectors, midranks([np.mean(v) for v in sectors.values()]), strict=True)}
        moves = {c: momentum.score(i, c, 240, 20) for c in codes if industries[c] in order}
        moves = {c: value for c, value in moves.items() if np.isfinite(value)}
        scores = {}
        for c, stock_rank in zip(moves, midranks(list(moves.values())), strict=True):
            if filtered and not (bias[i,c] <= bias_max and rsi[i,c] <= rsi_max and np.isfinite(fip[i,c])):
                continue
            score = .5 * (order[industries[c]] + stock_rank)
            scores[c] = score * fip[i,c] if filtered else score
        rank[i] = tuple(sorted(scores, key=lambda c: (-scores[c], int(c))))
    return rank, close, high, atr, bias


def calm_replay(context, span, capital, features, *, filtered, slots=None, retain=None):
    rules = load_calm_rules()
    for key, requested in (("slots", slots), ("retain", retain)):
        if requested is not None and (type(requested) is not int or requested != rules[key]):
            raise ValueError(f"Calm {key} differs from the protocol lock")
    slots, retain = rules["slots"], rules["retain"]
    market, settings, _, _, industries, _ = context
    rank, close, high, atr, bias = features
    first, end = windows(market.days, span)
    account = Account(capital * 100, replace(settings, model="T_CALM_IND_MOM"), detail=True)
    account.virtual = [account.initial, 0]
    trace = Trace(market, first, end, industries)
    pending, chosen, highs, stopped = (set(), set()), (), {}, set()
    entries, closed = {}, []
    signal = None
    for i in range(first, end):
        gross = account.stats["gross"]
        account.corporate_actions(market, i)
        held = account.positions[STOCK]
        opening = account.holdings([price[i] for price in market.open_ticks])
        budget = account.cash + sum(account.receivable) + sum(opening)
        if i-1 in rank:
            signal = i - 1
            ranking = tuple(c for c in rank[i-1] if c not in stopped)
            chosen = select(ranking, held, market.close_ticks[STOCK][i-1], budget//slots, industries, None,
                            slot_policy=(slots, retain))
            pending[STOCK].update(set(chosen) | held.keys())
        owned = set(held)
        targets(account, market, i, pending, (chosen, ()), (budget, 0), (slots, 1), None)
        account.terminal(market, i, pending[STOCK])
        for c in owned - held.keys():
            since, entry_bias = entries.pop(c)
            closed.append(dict(entry=since, exit=i, sessions=i-since, bias=entry_bias, stopped=c in stopped))
            highs.pop(c, None)
            stopped.discard(c)
        for c in held.keys() - owned:
            entries[c] = i, float(bias[signal,c])
        if filtered:
            for c in held:
                if not market.stock.opened[i,c]:
                    continue
                highs[c] = max(highs.get(c, -np.inf), high[i,c])
                if c not in stopped and chandelier_hit(
                        close[i,c], highs[c], atr[i,c], multiple=rules["atr_multiple"]):
                    stopped.add(c)
                    chosen = tuple(k for k in chosen if k != c)
                    pending[STOCK].add(c)
        trace.close(account, i, gross)
    result = trace.finish(account, {}, {})
    result["calm_trades"] = closed
    result["calm_open"] = list(entries.values())
    return result


def calm_diagnostics(book, days, span):
    first, end = windows(days, span)
    closed = [row for row in book["calm_trades"] if first <= row["entry"] < end]
    open_positions = [dict(entry=i, bias=bias) for i, bias in book["calm_open"] if first <= i < end]
    bias = [r["bias"] for r in (*closed, *open_positions) if np.isfinite(r["bias"])]
    observed = [row for row in closed if row["exit"] < end]
    short_limit = load_calm_rules()["short_trade_sessions"]
    short = sum(row["sessions"] <= short_limit for row in observed)
    path = book_window(book, days, span)
    nav = np.r_[path["initial"], path["nav"]]
    highs = np.flatnonzero(nav == np.maximum.accumulate(nav))
    longest = max(np.diff(np.r_[highs, len(nav)]) - 1)
    return dict(entries=len(closed) + len(open_positions), completed=len(observed), short_trades=short,
                short_trade_fraction=short/len(observed) if observed else None,
                mean_entry_bias=float(np.mean(bias)) if bias else None, longest_underwater_sessions=int(longest))


def require_permutation_resolution(m, n_perm, alpha=SIGNIFICANCE_ALPHA):
    if type(m) is not int or m < 1 or type(n_perm) is not int or n_perm < 1 or not 0 < alpha < 1:
        raise ValueError("Permutation resolution requires positive integer m and n_perm and 0 < alpha < 1")
    floor = m / (n_perm + 1)
    if floor >= alpha:
        raise ValueError(f"Insufficient Holm permutation resolution: m={m}, n_perm={n_perm}, "
                         f"minimum Holm p={floor:.8g} >= alpha={alpha:g}; increase n_perm")


def paired_effect(core, candidate, days, seed, *, n_perm=DRAWS, m=1, alpha=SIGNIFICANCE_ALPHA):
    require_permutation_resolution(m, n_perm, alpha)
    first, end = core["first"], core["end"]
    if (first, end) != (candidate["first"], candidate["end"]) or not (
            BLOCK * 5 <= end - first == len(core["nav"]) == len(candidate["nav"]) and 0 <= first < end <= len(days)):
        raise ValueError("The paired contrast requires a common session window")
    a, b = returns(core), returns(candidate)
    sessions = days[first:end]
    years = max((np.datetime64(sessions[-1]) - np.datetime64(sessions[0])).astype(int), 1) / 365.25

    def metrics(values):
        path = np.cumprod(1. + values, axis=-1)
        dd = np.min(path / np.maximum(1., np.maximum.accumulate(path, axis=-1)) - 1, axis=-1)
        final = path[..., -1]
        with np.errstate(divide="ignore", invalid="ignore"):
            calmar = np.where(dd < 0, (final ** (1 / years) - 1) / -dd, np.nan)
        return np.stack((final - 1, calmar), axis=-1)

    measured = metrics(b) - metrics(a)
    blocks = (len(a) + BLOCK - 1) // BLOCK
    switches = np.random.default_rng(seed).integers(0, 2, size=(n_perm, blocks), dtype=bool)
    exceedances = np.zeros(2, dtype=int)
    valid = np.isfinite(measured)
    for start in range(0, n_perm, 512):
        mask = np.repeat(switches[start:start + 512], BLOCK, axis=1)[:, :len(a)]
        null = metrics(np.where(mask, a, b)) - metrics(np.where(mask, b, a))
        valid &= np.isfinite(null).all(axis=0)
        exceedances += np.count_nonzero(null >= measured - 1e-12, axis=0)
    result = dict(draws=n_perm, block_sessions=BLOCK, sessions=len(a))
    for i, name in enumerate(("net", "calmar")):
        count = int(exceedances[i]) if valid[i] else None
        p = (1 + count) / (n_perm + 1) if count is not None else None
        result[name] = dict(delta=float(measured[i]) if np.isfinite(measured[i]) else None,
                            p_upper=p, exceedances=count,
                            mc_se=sqrt(n_perm * p * (1 - p)) / (n_perm + 1) if p is not None else None)
    return result


def adjust_family(rows, *, alpha=SIGNIFICANCE_ALPHA, m=None, n_perm=None):
    """Use the locked family size when provided, including its untestable hypotheses."""
    registered = m is not None or n_perm is not None
    if registered:
        require_permutation_resolution(m, n_perm, alpha)
        if len(rows) != m:
            raise ValueError("Paired contrasts differ from the registered family size")
        for row in rows:
            if (row.get("unavailable") is not None and row["draws"] == 0
                    and all(row[metric]["p_upper"] is None for metric in ("net", "calmar"))):
                continue
            if row["draws"] != n_perm:
                raise ValueError("Paired contrast differs from the registered draw count")
    eligible = {metric: [row for row in rows if row[metric]["p_upper"] is not None] for metric in ("net", "calmar")}
    if not registered:
        for valid in eligible.values():
            for draws in {row["draws"] for row in valid}:
                require_permutation_resolution(len(valid), draws, alpha)
    for metric, valid in eligible.items():
        ranked = sorted((row[metric] for row in valid), key=lambda test: test["p_upper"])
        family_size = m if registered else len(ranked)
        largest = 0.
        for rank, test in enumerate(ranked):
            largest = max(largest, min(1., (family_size-rank) * test["p_upper"]))
            test["holm_p"] = largest
    return dict(contrasts=len(rows), tested={metric: len(valid) for metric, valid in eligible.items()})


def summarize_book(book, days):
    return {name: summary(book_window(book, days, span), days) for name, span in SPANS.items()}
