"""Phase 25 allocation controls using the original stock ledger and execution rules."""

from collections import Counter

import numpy as np

from research.v2.frictions import SLIP_TICK, affordable, execution_price
from research.v2.phase10_factors import StockBook
from research.v2.phase25_arena import allows_swap, swap_cost
from research.v2.unified_book import STOCK, targets

MECHANISMS = ("NO_GATE", "ORIGINAL_COST", "UNIFORM_35BP", "RETAIN_10", "MAX_1_SWAP")
COST_GATES = frozenset(("ORIGINAL_COST", "UNIFORM_35BP"))
UNIFORM_COST = 0.0035
SLOTS = 3


def choose_targets(ranks, held, prices, budget, day, mechanism, forecast):
    retain = 10 if mechanism == "RETAIN_10" else 5
    ordering = {code: index for index, code in enumerate(ranks)}
    priority = (code for code in ranks[:retain] if code in held)
    choices = [code for code in dict.fromkeys((*priority, *ranks)) if 105 * int(prices[code]) <= budget][:SLOTS]
    incumbents = [code for code in held if code in ordering and code not in choices]
    if mechanism in COST_GATES:
        incumbents.sort(key=lambda code: (-forecast.get(code, -np.inf), int(code)))
    elif mechanism == "MAX_1_SWAP":
        incumbents.sort(key=ordering.__getitem__, reverse=True)
    else:
        incumbents.sort(key=ordering.__getitem__)
    entries = [code for code in choices if code not in held]
    decisions = []
    for index, (old, new) in enumerate(zip(incumbents, entries)):
        old_price, new_price = int(prices[old]), int(prices[new])
        cost, advantage, tick_cost = None, None, None
        if mechanism in COST_GATES:
            cost = (UNIFORM_COST if mechanism == "UNIFORM_35BP" else
                    swap_cost(old_price, new_price, held[old].shares, budget, day))
            old_estimate, new_estimate = forecast.get(old, np.nan), forecast.get(new, np.nan)
            allowed = allows_swap(new_estimate, old_estimate, cost)
            if np.isfinite(new_estimate - old_estimate):
                advantage = float(new_estimate - old_estimate)
            if mechanism == "ORIGINAL_COST" and np.isfinite(cost):
                new_shares = affordable(new_price+1, budget, budget//new_price, day, etf=False, transfer=True)
                tick_cost = (held[old].shares + new_shares) / (new_price * new_shares)
        else:
            allowed = mechanism != "MAX_1_SWAP" or index == 0
        if not allowed:
            choices[choices.index(new)] = old
        decisions.append(dict(old=old, new=new, allowed=allowed, advantage=advantage,
                              cost=cost if cost is not None and np.isfinite(cost) else None,
                              tick_cost=tick_cost,
                              old_close_cents=old_price, new_close_cents=new_price))
    return tuple(choices), decisions


def replay_control(market, span, capital, scores, expected, industries, mechanism, *, oos_first):
    """Use the Phase 25 next-open orders, logging actual end-of-session holdings."""
    if mechanism not in MECHANISMS:
        raise ValueError(f"Unknown allocation mechanism: {mechanism}")
    book = StockBook(market, span, capital, 3, detail=True, industries=industries)
    account = book.account
    pending, chosen, plan = set(), (), {}
    decisions, held_marks = [], Counter()
    bank_days, oos_carry = 0, []
    for session in range(book.first, book.end):
        previous = session - 1
        book.begin(session)
        if previous in scores:
            signal = scores[previous]
            ranks = sorted(signal, key=lambda code: (-signal[code], int(code)))
            held = book.positions
            budget = (book.nav[-1] if book.nav else account.initial) // SLOTS
            prices = market.close_ticks[STOCK][previous]
            forecast = expected.get(previous, {}) if mechanism in COST_GATES else None
            chosen, proposals = choose_targets(ranks, held, prices, budget, market.days[session], mechanism, forecast)
            plan = {}
            for code in chosen:
                mark = int(prices[code])
                price = execution_price(mark, None, sell=False, mode=SLIP_TICK)
                plan[code] = budget, affordable(price, budget, budget//price, market.days[previous], etf=False, transfer=True)
            pending = set(chosen) | held.keys()
            account.stats["rebalance_events"] += 1
            decisions.append(dict(day=market.days[previous], swaps=proposals,
                                  forced_exits=sum(code not in signal for code in held),
                                  voluntary_exits=sum(code in signal and code not in chosen for code in held)))
        if pending:
            targets(account, market, session, (pending, set()), (chosen, ()),
                    (book.equity(session, close=False), 0), (SLOTS, 1), plan)
        book.finish(session, pending)
        if session == oos_first-1:
            oos_carry = [dict(code=market.stock.codes[code], industry=industries[code],
                              close_rmb=int(market.close_ticks[STOCK][session, code])/100)
                         for code in sorted(book.positions)]
        if session >= oos_first:
            marks = market.close_ticks[STOCK][session]
            for code in book.positions:
                held_marks[code, int(marks[code])] += 1
            bank_days += any(industries[code] == "银行" for code in book.positions)
    result = book.result()
    result.update(decisions=decisions, held_marks=held_marks, bank_days=bank_days, oos_carry=oos_carry)
    return result
