"""Phase 13 selectors and traced replay using the signed v2 execution primitives."""

from bisect import bisect_left, bisect_right
from collections import Counter
from itertools import islice
from math import floor, sqrt

import numpy as np

from research.pit.pit_backtest_engine import DEF, TREND
from research.v2.factors import OpenSessionMomentum
from research.v2.frictions import CashInterest, affordable, execution_price, notional
from research.v2.phase10_factors import ivol
from research.v2.unified_book import ANN, CONT, ETF, STOCK, Account, budgets, targets
from scripts.run_phase9b_xasset_tr import ROTATION, auction, rank_slots

IVOL_RULES = {"IVOL_VETO_NEW_10": (.10, False), "IVOL_VETO_NEW_15": (.15, False),
              "IVOL_VETO_ALL_15": (.15, True)}
X3_RULES = ("X3_RAW_MOM", "X3_SHARPE_MOM", "X3_SHARPE_INVVOL")
BOND = "511010.SH"
RISK_ADDITIONS = ("518880.SH", "510880.SH")


def select_defense(rank, held, marks, slot_budget, vetoes=(), i=None):
    priority = tuple(c for c in rank[:5] if c in held)
    retained = set(priority)
    blocked = set()
    for by_day, force_exit in vetoes:
        names = by_day.get(i, frozenset())
        blocked.update(names if force_exit else names - retained)
    eligible = (c for c in dict.fromkeys((*priority, *rank))
                if c not in blocked and 105 * int(marks[c]) <= slot_budget)
    return tuple(islice(eligible, 3))


def extreme_tail(values, fraction, *, highest):
    names = np.flatnonzero(np.isfinite(values))
    scores = values[names]
    order = np.argsort(-scores if highest else scores, kind="stable")
    return names[order[:int(np.ceil(len(names) * fraction))]]


def ivol_vetoes(market, features, sessions):
    rules = {key: {} for key in IVOL_RULES}
    for i in sessions:
        if i < 60:
            continue
        names = np.flatnonzero(market.member[i])
        # Phase 10 publishes a negated residual volatility, so undo its ranking sign.
        risk = -ivol(features.returns[i - 59:i + 1, names],
                     features.index_returns[i - 59:i + 1, None], 45)
        for key, (fraction, _) in IVOL_RULES.items():
            rules[key][i] = frozenset(map(int, names[extreme_tail(risk, fraction, highest=True)]))
    return rules


class ETFMomentum(OpenSessionMomentum):
    def volatility(self, i, c):
        if not self.opened[i, c]:
            return np.nan
        age = self.age[i, c]
        prices = self.history[c][max(0, age - 61):age]
        valid = np.isfinite(prices) & (prices > 0)
        with np.errstate(invalid="ignore", divide="ignore"):
            returns = prices[1:] / prices[:-1] - 1
        returns = returns[valid[1:] & valid[:-1] & np.isfinite(returns)]
        return float(returns.std(ddof=1) * sqrt(242)) if len(returns) >= 45 else np.nan


def x3_weights(momentum, i, risk, bond, model):
    if model not in X3_RULES or bond in risk:
        raise ValueError((model, bond))
    if model == X3_RULES[0]:
        slots = rank_slots(momentum, i, risk, ROTATION[2], bond)
    else:
        eligible = []
        for c in risk:
            raw, vol = momentum.score(i, c), momentum.volatility(i, c)
            if np.isfinite(raw) and np.isfinite(vol) and vol > 0:
                eligible.append((raw / vol, c, raw))
        eligible.sort(key=lambda row: (-row[0], row[1]))
        slots = tuple(c if raw > 0 else bond for _, c, raw in eligible[:2])
        slots += (bond,) * (2 - len(slots))
    if model == X3_RULES[2] and bond not in slots:
        a, b = slots
        va, vb = momentum.volatility(i, a), momentum.volatility(i, b)
        first = float(np.clip(vb / (va + vb), .25, .75))
        return {a: first, b: 1 - first}
    return {c: slots.count(c) / 2 for c in dict.fromkeys(slots)}


def replay_x3(market, span, capital, settings, schedule):
    """ETF-only capital account. Execute weighted targets through the Phase 9B auction."""
    first = bisect_left(market.days, span[0])
    end = bisect_right(market.days, span[1])
    account = Account(capital * 100, settings, detail=True)
    account.virtual = [0, account.initial]
    interest = CashInterest(settings.cash_yield)
    navs, cash_path, daily_gross = [], [], []
    pending, weights, cap_hits = (set(), set()), {}, Counter()
    for i in range(first, end):
        prev = i - 1
        old_cash, old_gross = account.cash, account.stats["gross"]
        account.corporate_actions(market, i)
        opening = account.holdings([q[i] for q in market.open_ticks])
        open_nav = account.cash + sum(account.receivable) + sum(opening)
        monthly = prev in schedule
        reset = bool(market.week[prev]) if settings.clock == CONT else i in market.year_start
        if monthly:
            weights = schedule[prev]
        if monthly or reset:
            pending[ETF].update(weights.keys() | account.positions[ETF].keys())
        if pending[ETF]:
            target = {c: floor(open_nav * weight) for c, weight in weights.items()}
            auction(account, market, i, pending, ({}, target), (0, len(weights)), cap_hits)
        elapsed = market.ordinals[i] - market.ordinals[prev] if i > first else 0
        income = interest.accrue(elapsed, old_cash, account.cash, month_end=i in market.month_end)
        if income:
            account.move_cash(ETF, income)
            account.stats["cash_interest_cents"] += income
        close = account.holdings([q[i] for q in market.close_ticks])
        nav = account.cash + sum(account.receivable) + sum(close)
        assert account.cash >= 0 and sum(account.sleeve_equity(close)) == nav
        assert account.total_flows + sum(close) + account.stats["cash_interest_cents"] == nav - account.initial
        navs.append(nav)
        cash_path.append(account.cash)
        daily_gross.append(account.stats["gross"] - old_gross)
    pnl = {(TREND, c): flow for (_, c), flow in account.pnl.items()}
    for c, pos in account.positions[ETF].items():
        key = TREND, c
        pnl[key] = pnl.get(key, 0) + notional(int(market.close_ticks[ETF][end - 1, c]), pos.shares, True)
    account.stats["liquidity_cap_hits"] = sum(cap_hits.values())
    return dict(first=first, end=end, initial=account.initial, nav=np.array(navs), cash=np.array(cash_path),
                daily_gross=np.array(daily_gross), gross=account.stats["gross"], pnl=pnl, idle=None,
                fills=account.fills, costs=dict(account.stats), etf_forecasts=schedule)


def replay_defense(market, span, capital, settings, defense, attack, vetoes=()):
    """Phase 9A session order with a defense eligibility hook and forecast trace."""
    if settings.model not in ("DEF50", "E4M") or settings.clock not in (ANN, CONT):
        raise ValueError(settings)
    first = bisect_left(market.days, span[0])
    end = bisect_right(market.days, span[1])
    assert 0 < first < end and capital > 0
    barbell = settings.model == "E4M"
    slots = (3, 1)
    weak = market.weak
    account = Account(capital * 100, settings, detail=True)
    interest = CashInterest(settings.cash_yield)
    chosen = [(), ()]
    pending = (set(), set())
    standalone_plan = None if barbell else {}
    prior_index = bisect_left(market.weeks, first) - 1
    previous_week = market.weeks[prior_index] if prior_index >= 0 else None
    active = .5 if previous_week is not None and weak[previous_week] else 1.
    last_nav = account.initial
    last_sleeves = account.virtual.copy()
    navs, cash_path, daily_gross, holdings, forecasts = [], [], [], [], {}
    for i in range(first, end):
        prev = i - 1
        monthly, weekly = prev in attack, bool(market.week[prev])
        old_cash = account.cash
        old_gross = account.stats["gross"]
        account.corporate_actions(market, i)
        opening = account.holdings([values[i] for values in market.open_ticks])
        open_nav = account.cash + sum(account.receivable) + sum(opening)
        cross = barbell and (
            settings.clock == CONT and (weekly or monthly)
            or settings.clock == ANN and i in market.year_start)
        if cross:
            account.reset_weights(opening, open_nav)
            account.stats["rebalance_events"] += 1
        flip = False
        if barbell and (weekly or monthly):
            if weekly:
                previous_week = prev
            if monthly:
                chosen[ETF] = attack[prev]
            new_weight = .5 if previous_week is not None and weak[previous_week] else 1.
            flip = new_weight != active
            active = new_weight
        sleeve_nav = account.sleeve_equity(opening)
        caps = budgets(settings, open_nav, sleeve_nav, active)
        if prev in defense:
            rank = defense[prev]
            held = account.positions[STOCK]
            slot_budget = (caps[STOCK] if barbell else budgets(settings, last_nav, last_sleeves, active)[STOCK]) // slots[0]
            marks = market.close_ticks[STOCK][prev]
            new = select_defense(rank, held, marks, slot_budget, vetoes, prev)
            band_ok = (settings.clock == CONT and barbell
                       and abs(opening[STOCK] - caps[STOCK]) < .02 * open_nav)
            if band_ok:
                pending[STOCK].update(set(new).symmetric_difference(held))
            else:
                if not barbell:
                    pending[STOCK].clear()
                    standalone_plan = {}
                    for c in new:
                        mark = int(market.close_ticks[STOCK][prev, c])
                        price = execution_price(mark, None, sell=False, mode=settings.slip)
                        ceiling = affordable(price, slot_budget, slot_budget // price, market.days[prev],
                                             etf=False, transfer=settings.real)
                        standalone_plan[c] = slot_budget, ceiling
                pending[STOCK].update(set(new) | held.keys())
            chosen[STOCK] = new
        if cross and settings.clock != CONT:
            pending[STOCK].update(set(chosen[STOCK]) | account.positions[STOCK].keys())
        if barbell and (monthly or flip or cross):
            pending[ETF].update(set(chosen[ETF]) | account.positions[ETF].keys())
        if pending[STOCK] or pending[ETF]:
            targets(account, market, i, pending, chosen, caps, slots, standalone_plan)
        elapsed = market.ordinals[i] - market.ordinals[prev] if i > first else 0
        income = interest.accrue(elapsed, old_cash, account.cash, month_end=i in market.month_end)
        if income:
            positive = max(0, account.virtual[STOCK])
            total = positive + max(0, account.virtual[ETF])
            to_stock = income * positive // total if total else income
            account.move_cash(STOCK, to_stock)
            account.move_cash(ETF, income - to_stock)
            account.stats["cash_interest_cents"] += income
        account.terminal(market, i, pending[STOCK])
        close = account.holdings([values[i] for values in market.close_ticks])
        last_sleeves = account.sleeve_equity(close)
        last_nav = account.cash + sum(account.receivable) + sum(close)
        assert account.cash >= 0 and sum(last_sleeves) == last_nav
        assert (account.total_flows + sum(close) + account.stats["cash_interest_cents"]
                - account.stats["dividend_tax_cents"] == last_nav - account.initial), market.days[i]
        navs.append(last_nav)
        cash_path.append(account.cash)
        daily_gross.append(account.stats["gross"] - old_gross)
        owned = tuple(sorted(account.positions[STOCK]))
        holdings.append(owned)
        if i in defense:
            signal_budget = budgets(settings, last_nav, last_sleeves, active)[STOCK] // slots[0]
            forecasts[i] = select_defense(defense[i], owned, market.close_ticks[STOCK][i],
                                          signal_budget, vetoes, i)
    pnl = {(DEF if s == STOCK else TREND, c): flow for (s, c), flow in account.pnl.items()}
    for s in (STOCK, ETF):
        for c, pos in account.positions[s].items():
            key = (DEF if s == STOCK else TREND, c)
            pnl[key] = pnl.get(key, 0) + notional(int(market.close_ticks[s][end - 1, c]), pos.shares, s == ETF)
    assert sum(pnl.values()) + account.stats["cash_interest_cents"] - account.stats["dividend_tax_cents"] == last_nav - account.initial
    return dict(nav=np.array(navs), cash=np.array(cash_path), first=first, end=end, initial=account.initial,
                gross=account.stats["gross"], pnl=pnl, idle=None, costs=dict(account.stats),
                fills=account.fills, daily_gross=np.array(daily_gross), holdings=holdings, forecasts=forecasts,
                unpaid_interest_cents=interest.unpaid_cents)
