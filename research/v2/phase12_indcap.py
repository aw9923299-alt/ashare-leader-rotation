"""Phase 12 defense cap on the signed v2 accounting and execution primitives.

Replicates the signed session schedule and sizing. Enforces the cap during
selection and after sells, so a blocked exit cannot create overlapping exposure.
"""
from bisect import bisect_left, bisect_right
from collections import Counter

import numpy as np

from research.pit.pit_backtest_engine import DEF, TREND, read_rows
from research.v2.frictions import CashInterest, affordable, clip_order, execution_price, notional
from research.v2.unified_book import ANN, CONT, ETF, STOCK, Account, budgets, targets

CATALOG = "data/pit_csi300/compiled/pit_universe_catalog.csv"
CAPS = {"UNCAP": None, "INDCAP2": 2, "INDCAP1": 1}


def catalog(root):
    return {row["ts_code"]: row for row in read_rows(root / CATALOG)}


def industries_for(root, codes):
    rows = catalog(root)
    return tuple(rows.get(code, {}).get("industry_clean", "").strip() or "行业未分类" for code in codes)


def select_defense(rank, held, industries, max_per_industry, prices, slot_budget):
    if max_per_industry not in CAPS.values():
        raise ValueError(max_per_industry)
    priority = [code for code in rank[:5] if code in held]
    selected, counts = [], Counter()
    for code in dict.fromkeys((*priority, *rank)):
        industry = industries[code]
        if 105 * int(prices[code]) > slot_budget:
            continue
        if max_per_industry is not None and counts[industry] >= max_per_industry:
            continue
        selected.append(code)
        counts[industry] += 1
        if len(selected) == 3:
            break
    return tuple(selected)


def snapshot(account, market, i):
    return [
        dict(asset="etf" if sleeve == ETF else "stock", code=tape.codes[c], shares=pos.shares,
             market_value_cents=notional(int(market.close_ticks[sleeve][i, c]), pos.shares, sleeve == ETF))
        for sleeve, tape in ((STOCK, market.stock), (ETF, market.etf))
        for c, pos in sorted(account.positions[sleeve].items())
    ]


def capped_targets(account, market, i, pending, chosen, sleeves, slots, standalone_plan, industries, limit):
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
                price = execution_price(mark, int(market.lower[s][i, c]) or None,
                                        sell=True, mode=account.settings.slip)
                cap = int(market.adv[s][i, c]) if account.settings.real else None
                size, clipped = clip_order(size, price, cap, etf=etf)
                account.stats["liquidity_cap_hits"] += clipped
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
    stock_entitlements = {code for code, notice in account.recorded if account.recorded[code, notice]}
    for s, c, wanted, budget in sorted(buy_orders, key=lambda x: (x[0], order[x[0]][x[1]])):
        if not market.buyable[s][i, c] or s == STOCK and not market.member[i, c]:
            continue
        owned = account.positions[s]
        if c not in owned and len(owned) >= slots[s]:
            continue
        if s == STOCK and c not in owned and sum(
                industries[name] == industries[c] for name in owned.keys() | (stock_entitlements - {c})) >= limit:
            continue  # An outgoing holding may still be blocked by the limit or 1% ADV.
        etf = s == ETF
        mark = int(opening[s][c])
        value = notional(mark, owned[c].shares, etf) if c in owned else 0
        price = execution_price(mark, int(market.upper[s][i, c]) or None,
                                sell=False, mode=account.settings.slip)
        available = min(account.cash, account.virtual[s], budget - value)
        if standalone_plan is not None:
            available = min(available, sleeves[STOCK] - stock_exposure)
        size = affordable(price, available, wanted, market.days[i], etf=etf, transfer=account.settings.real)
        cap = int(market.adv[s][i, c]) if account.settings.real else None
        size, clipped = clip_order(size, price, cap, etf=etf)
        account.stats["liquidity_cap_hits"] += clipped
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


def replay(market, span, capital, settings, defense, attack, industries, *,
           max_per_industry=None, weak=None, trace=False, initial_signal=None):
    if settings.model not in ("DEF50", "E4M") or settings.clock not in (ANN, CONT):
        raise ValueError(settings)
    first = bisect_left(market.days, span[0])
    end = bisect_right(market.days, span[1])
    assert 0 < first < end and capital > 0
    barbell = settings.model in ("E4M", "V5")
    slots = (3, 1)
    weak = market.weak if weak is None else weak
    account = Account(capital * 100, settings, trace)
    interest = CashInterest(settings.cash_yield)
    chosen = [(), ()]
    pending = (set(), set())
    standalone_plan = None if barbell else {}
    prior_index = bisect_left(market.weeks, first) - 1
    previous_week = market.weeks[prior_index] if prior_index >= 0 else None
    active = .5 if previous_week is not None and weak[previous_week] else 1.
    last_nav = account.initial
    last_sleeves = account.virtual.copy()
    navs, cash_path, daily_gross, actual_weights = [], [], [], []
    position_path, receivables, stock_sleeve_close_cents = [], [], []
    peak_industry, max_industry_count = 0., 0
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
            base = .5 if previous_week is not None and weak[previous_week] else 1.
            flip = base != active
            if monthly or flip:
                active = base
        sleeve_nav = account.sleeve_equity(opening)
        caps = budgets(settings, open_nav, sleeve_nav, active)
        signal = prev if prev in defense else initial_signal if i == first else None
        if signal is not None:
            rank = defense[signal]
            held = account.positions[STOCK]
            slot_budget = (caps[STOCK] if barbell else budgets(settings, last_nav, last_sleeves, active)[STOCK]) // slots[0]
            new = select_defense(rank, held, industries, max_per_industry,
                                 market.close_ticks[STOCK][prev], slot_budget)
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
            if max_per_industry is None:
                targets(account, market, i, pending, chosen, caps, slots, standalone_plan)
            else:
                capped_targets(account, market, i, pending, chosen, caps, slots, standalone_plan,
                               industries, max_per_industry)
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
        counts = Counter(industries[c] for c in account.positions[STOCK])
        day_max = max(counts.values(), default=0)
        assert max_per_industry is None or day_max <= max_per_industry, market.days[i]
        max_industry_count = max(max_industry_count, day_max)
        if counts:
            values = Counter()
            for c, pos in account.positions[STOCK].items():
                values[industries[c]] += notional(int(market.close_ticks[STOCK][i, c]), pos.shares, False)
            peak_industry = max(peak_industry, 100 * max(values.values()) / last_nav)
        if trace:
            position_path.append(snapshot(account, market, i))
            receivables.append(sum(account.receivable))
            stock_sleeve_close_cents.append(last_sleeves[STOCK])
        actual_weights.append((close[STOCK] / last_nav, close[ETF] / last_nav))
    pnl = {(DEF if s == STOCK else TREND, c): flow for (s, c), flow in account.pnl.items()}
    for s in (STOCK, ETF):
        for c, pos in account.positions[s].items():
            key = (DEF if s == STOCK else TREND, c)
            pnl[key] = pnl.get(key, 0) + notional(int(market.close_ticks[s][end - 1, c]), pos.shares, s == ETF)
    assert sum(pnl.values()) + account.stats["cash_interest_cents"] - account.stats["dividend_tax_cents"] == last_nav - account.initial
    return dict(nav=np.array(navs), cash=np.array(cash_path), first=first, end=end, initial=account.initial,
                gross=account.stats["gross"], pnl=pnl, idle=None, costs=dict(account.stats),
                fills=account.fills, actual_weights=np.array(actual_weights), daily_gross=np.array(daily_gross),
                max_same_industry_count=max_industry_count, top_industry_max_pct=peak_industry,
                positions=position_path, receivables=receivables, stock_sleeve_close_cents=stock_sleeve_close_cents,
                final_targets=[tuple(group) for group in chosen],
                unpaid_interest_cents=interest.unpaid_cents)
