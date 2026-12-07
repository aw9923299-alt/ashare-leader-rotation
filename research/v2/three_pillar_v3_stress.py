"""Isolated execution stresses for the signed E4M and GNB books."""

from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from math import floor

import numpy as np

from research.v2.frictions import CashInterest, affordable, clip_order, notional
from research.v2.phase14_books import BASE, BOND, Trace, credit, select
from research.v2.unified_book import ANN, ETF, STOCK, Account, budgets


@dataclass(frozen=True)
class Stress:
    stock_bp: int
    etf_bp: int
    delay: int

    def quote(self, sleeve, opening, limit, *, sell):
        return stress_price(opening, limit, sell=sell, bps=self.etf_bp if sleeve == ETF else self.stock_bp)


STRESSES = {
    "S0_BASE_L3": Stress(2, 2, 0),
    "S1_SLIP_7BP": Stress(7, 7, 0),
    "S2_ETF_STRESS_15BP": Stress(7, 15, 0),
    "S3_DELAY_T2": Stress(2, 2, 1),
}


def stress_price(opening, limit, *, sell, bps):
    if opening <= 0 or bps <= 0:
        raise ValueError("Opening quote and slippage must be positive")
    sign = -1 if sell else 1
    tick = (opening * (10000 + sign*bps) + 5000) // 10000
    if sign * (tick-opening) < 1:
        tick = opening + sign
    if limit is not None:
        tick = max(limit, tick) if sell else min(limit, tick)
    assert tick > 0
    return tick


def sleeve_orders(account, market, i, pending, chosen, sleeves, slots, standalone_plan, quote, cap_hits):
    """Process sell orders first. Carry blocked or ADV-truncated orders forward."""
    opening = [values[i] for values in market.open_ticks]
    buy_orders = []
    for s in (STOCK, ETF):
        etf = s == ETF
        owned = account.positions[s]
        slot = sleeves[s] // slots[s]
        for c in sorted(pending[s]):
            pos = owned.get(c)
            shares = pos.shares if pos is not None else 0
            mark = int(opening[s][c])
            budget = slot if c in chosen[s] else 0
            divisor = 10 if etf else 100
            wanted = budget // (mark * divisor) * 100 if mark else 0
            in_plan = standalone_plan is not None and c in standalone_plan
            if in_plan:
                signal_budget, signal_quantity = standalone_plan[c]
                budget = min(budget, signal_budget)
                wanted = min(budget // (mark * divisor) * 100 if mark else 0, signal_quantity)
            needs_trim = shares > wanted and (not in_plan or shares * mark > budget)
            if needs_trim:
                if not market.sellable[s][i, c]:
                    continue
                available = pos.shares - pos.locked
                excess = shares - wanted
                if in_plan:
                    excess += 99
                size = available if not wanted else min(available // 100 * 100, excess // 100 * 100)
                if not size:
                    if not pos.locked:
                        pending[s].discard(c)
                    continue
                price = quote(s, mark, int(market.lower[s][i, c]) or None,
                                        sell=True)
                cap = int(market.adv[s][i, c]) if account.settings.real else None
                size, clipped = clip_order(size, price, cap, etf=etf)
                if clipped:
                    cap_hits[s, c] += 1
                if size:
                    account.trade(market, i, s, c, size, price, sell=True)
                if not clipped and not pos.locked:
                    pending[s].discard(c)
            elif shares < wanted:
                buy_orders.append((s, c, wanted - shares, budget))
            elif shares or not (in_plan and budget):
                pending[s].discard(c)
    # Ranking order settles competition for cash within a sleeve.
    order = [{c: k for k, c in enumerate(group)} for group in chosen]
    stock_exposure = sum(pos.shares * int(opening[STOCK][c]) for c, pos in account.positions[STOCK].items())
    for s, c, wanted, budget in sorted(buy_orders, key=lambda x: (x[0], order[x[0]][x[1]])):
        if not market.buyable[s][i, c] or s == STOCK and not market.member[i, c]:
            continue
        owned = account.positions[s]
        if c not in owned and len(owned) >= slots[s]:
            continue
        etf = s == ETF
        mark = int(opening[s][c])
        value = notional(mark, owned[c].shares, etf) if c in owned else 0
        price = quote(s, mark, int(market.upper[s][i, c]) or None,
                                sell=False)
        available = min(account.cash, account.virtual[s], budget - value)
        if standalone_plan is not None:
            available = min(available, sleeves[STOCK] - stock_exposure)
        size = affordable(price, available, wanted, market.days[i], etf=etf, transfer=account.settings.real)
        cap = int(market.adv[s][i, c]) if account.settings.real else None
        size, clipped = clip_order(size, price, cap, etf=etf)
        if clipped:
            cap_hits[s, c] += 1
        if size:
            account.trade(market, i, s, c, size, price, sell=False)
            if s == STOCK:
                stock_exposure += size * mark
        liquidity_pending = (account.cash < account.virtual[s]
                             and account.cash < budget - value and pending[1 - s])
        # The signed stock-only execution retries an unfilled entry until the next selection.
        retry_entry = standalone_plan is not None and not size and c not in owned
        if not clipped and not liquidity_pending and not retry_entry:
            pending[s].discard(c)


def weighted_orders(account, market, i, pending, targets, limits, cap_hits, quote):
    """Phase 9A prices, lot sizing, cash and FIFO applied to weighted ETF seats."""
    buy_orders = []
    for s in (STOCK, ETF):
        opened = market.open_ticks[s][i]
        ordered = {c: j for j, c in enumerate(targets[s])}
        for c in sorted(pending[s]):
            position = account.positions[s].get(c)
            shares = position.shares if position else 0
            budget = targets[s].get(c, 0)
            mark = int(opened[c])
            wanted = (budget // (mark * (100 if s == STOCK else 10))) * 100 if mark else 0
            if shares > wanted:
                if not market.sellable[s][i, c]:
                    continue
                settled = shares - position.locked
                size = settled if not wanted else min(settled, shares - wanted) // 100 * 100
                if size:
                    price = quote(s, mark, int(market.lower[s][i, c]) or None, sell=True)
                    size, hit = clip_order(size, price, int(market.adv[s][i, c]), etf=s == ETF)
                    if hit:
                        cap_hits[s, c] += 1
                    if size:
                        account.trade(market, i, s, c, size, price, sell=True)
                    if hit:
                        continue
                if not position.locked:
                    pending[s].discard(c)
            elif shares < wanted:
                buy_orders.append((s, ordered[c], c, wanted - shares, budget, mark))
            else:
                pending[s].discard(c)
    for s, _, c, wanted, budget, mark in sorted(buy_orders):
        if not market.buyable[s][i, c] or s == STOCK and not market.member[i, c]:
            continue
        owned = account.positions[s]
        if c not in owned and len(owned) >= limits[s]:
            continue
        existing = notional(mark, owned[c].shares, s == ETF) if c in owned else 0
        price = quote(s, mark, int(market.upper[s][i, c]) or None, sell=False)
        cash_limit = min(account.cash, account.virtual[s], budget - existing)
        size = affordable(price, cash_limit, wanted, market.days[i], etf=s == ETF, transfer=True)
        size, hit = clip_order(size, price, int(market.adv[s][i, c]), etf=s == ETF)
        if hit:
            cap_hits[s, c] += 1
        if size:
            account.trade(market, i, s, c, size, price, sell=False)
        cash_blocked = account.cash < account.virtual[s] and account.cash < budget - existing and pending[1 - s]
        if not hit and not cash_blocked:
            pending[s].discard(c)


def window(market, span, settings):
    if settings.clock != ANN or not settings.real or settings.cash_yield != 0:
        raise ValueError("Stress replay requires the signed ANN L3 configuration")
    return bisect_left(market.days, span[0]), bisect_right(market.days, span[1])


def macro_book(market, span, capital, settings, schedule, stress):
    first, end = window(market, span, settings)
    account = Account(capital * 100, settings, detail=True)
    account.virtual = [0, account.initial]
    trace = Trace(market, first, end)
    interest = CashInterest(settings.cash_yield)
    pending, weights, caps = (set(), set()), {}, Counter()
    for i in range(first, end):
        prev = i - 1
        signal = prev-stress.delay
        cash, gross = account.cash, account.stats["gross"]
        account.corporate_actions(market, i)
        opening = account.holdings([q[i] for q in market.open_ticks])
        nav = account.cash + sum(account.receivable) + sum(opening)
        monthly = signal in schedule
        if monthly:
            weights = schedule[signal]
        if monthly or i in market.year_start:
            pending[ETF].update(weights.keys() | account.positions[ETF].keys())
        if pending[ETF]:
            targets_etf = {c: floor(nav*w) for c, w in weights.items()}
            weighted_orders(account, market, i, pending, ({}, targets_etf), (0, len(weights)), caps, stress.quote)
        elapsed = market.ordinals[i] - market.ordinals[prev] if i > first else 0
        account.move_cash(ETF, income := interest.accrue(elapsed, cash, account.cash, month_end=i in market.month_end))
        account.stats["cash_interest_cents"] += income
        trace.close(account, i, gross)
        trace.capacity(i, caps)
    book = trace.finish(account, caps, schedule)
    assert not any(book["costs"].get(k) for k in ("stamp_cents", "transfer_fee_cents", "dividend_tax_cents"))
    return book


def defense_book(market, span, capital, settings, defense, attack, industries, stress, *, weak_bond=False):
    first, end = window(market, span, settings)
    account = Account(capital * 100, settings, detail=True)
    trace = Trace(market, first, end, industries)
    interest = CashInterest(settings.cash_yield)
    pending, cap_hits = (set(), set()), Counter()
    chosen, attack_picks, scheduled_picks = (), (), ()
    slots = 3  # Phase 14 E4M uses three seats and the default top-five buffer.
    prior_week = bisect_left(market.weeks, first-stress.delay) - 1
    active = .5 if prior_week >= 0 and market.weak[market.weeks[prior_week]] else 1.
    bond = market.etf.codes.index(BOND)
    etf_return_factors, weak_sessions, bond_sessions, broad_targets = [], [], [], []
    prior_etf_equity = account.virtual[ETF]
    for i in range(first, end):
        prev = i - 1
        signal = prev-stress.delay
        weekly, monthly = signal >= 0 and bool(market.week[signal]), signal in attack
        cash, gross = account.cash, account.stats["gross"]
        account.corporate_actions(market, i)
        opening = account.holdings([values[i] for values in market.open_ticks])
        nav = account.cash + sum(account.receivable) + sum(opening)
        transfer = 0
        cross = i in market.year_start
        if cross:
            old_etf_cash = account.virtual[ETF]
            account.reset_weights(opening, nav)
            transfer = account.virtual[ETF]-old_etf_cash
            account.stats["rebalance_events"] += 1
        weight = (.5 if market.weak[signal] else 1.) if weekly else active
        flip, active = weight != active, weight
        if monthly:
            scheduled_picks = tuple(attack[signal])
        if monthly or (weak_bond and weekly):
            picks = (bond,) if weak_bond and active == .5 else scheduled_picks
            flip = flip or picks != attack_picks
            attack_picks = picks
        caps = budgets(settings, nav, account.sleeve_equity(opening), active)
        if signal in defense:
            # Use the signal close for affordability and the original rank even under T+2.
            chosen = select(defense[signal], account.positions[STOCK], market.close_ticks[STOCK][signal],
                            caps[STOCK] // slots, industries, BASE)
            pending[STOCK].update(set(chosen) | account.positions[STOCK].keys())
        if cross:
            pending[STOCK].update(set(chosen) | account.positions[STOCK].keys())
        if monthly or flip or cross:
            pending[ETF].update(set(attack_picks) | account.positions[ETF].keys())
        if any(pending):
            sleeve_orders(account, market, i, pending, (chosen, attack_picks), caps, (slots, 1), None, stress.quote, cap_hits)
        elapsed = market.ordinals[i] - market.ordinals[prev] if i > first else 0
        credit(account, interest.accrue(elapsed, cash, account.cash, month_end=i in market.month_end))
        account.terminal(market, i, pending[STOCK])
        trace.close(account, i, gross)
        trace.capacity(i, cap_hits)
        etf_mark = sum(notional(int(market.close_ticks[ETF][i, c]), pos.shares, True)
                       for c, pos in account.positions[ETF].items())
        etf_equity = account.virtual[ETF] + account.receivable[ETF] + etf_mark
        base = prior_etf_equity + transfer
        assert base > 0 or base == etf_equity == 0
        etf_return_factors.append(etf_equity/base if base else 1.)
        prior_etf_equity = etf_equity
        weak_sessions.append(weak_bond and attack_picks == (bond,))
        bond_sessions.append(bond in account.positions[ETF])
        broad_targets.append(scheduled_picks)
    book = trace.finish(account, cap_hits, attack)
    return dict(book, etf_return_factors=np.asarray(etf_return_factors), weak_sessions=np.asarray(weak_sessions),
                bond_sessions=np.asarray(bond_sessions), broad_targets=broad_targets)

