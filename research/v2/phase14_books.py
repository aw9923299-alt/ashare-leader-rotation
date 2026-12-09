"""Phase 14 signals and account traces on the signed v2 execution primitives."""

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from math import floor
from types import SimpleNamespace

import numpy as np

from research.pit.etf_ledger import Tape
from research.pit.pit_backtest_engine import DEF, TREND
from research.v2.factors import value_scores_v2
from research.v2.frictions import CashInterest, adv_caps, notional
from research.v2.phase13_track_a import ETFMomentum
from research.v2.unified_book import ANN, CONT, ETF, STOCK, Account, budgets, targets
from scripts.run_phase9b_xasset_tr import auction

GOLD, NASDAQ, BOND, DIV = "518880.SH", "513100.SH", "511010.SH", "510880.SH"
GB = ("MACRO_GB_STATIC50", "MACRO_GB_ABSMOM")
GNB = ("MACRO_GNB_ABSMOM_EW", "MACRO_GNB_SHARPE_TOP1", "MACRO_GNB_SHARPE_INVVOL")
ALL = "MACRO_ALL_SHARPE_TOP2"
BASE = "E4M"
HYBRID = "DEF_HYBRID_50_50"
DECAY = "DEF_SOFT_DECAY_015"
SOFT = (HYBRID, DECAY, "DEF_K4_CLEAN", "DEF_K5_CLEAN")
SLOTS = {SOFT[2]: (4, 6), SOFT[3]: (5, 8)}


def join_etfs(base, panel, events):
    tape = Tape(base.days, base.weeks, base.weak, panel, events)
    return SimpleNamespace(**(vars(base) | dict(
        etf=tape, open_ticks=(base.open_ticks[STOCK], np.where(tape.opened, tape.opens, tape.marks)),
        close_ticks=(base.close_ticks[STOCK], tape.marks), upper=(base.upper[STOCK], tape.upper),
        lower=(base.lower[STOCK], tape.lower), buyable=(base.buyable[STOCK], tape.opened & (tape.opens < tape.upper)),
        sellable=(base.sellable[STOCK], tape.opened & (tape.opens > tape.lower)), adv=(base.adv[STOCK], adv_caps(panel)))))


def macro_weights(model, momentum, i, codes):
    gold, bond = codes.index(GOLD), codes.index(BOND)
    if model == GB[0]:
        return {gold: .5, bond: .5}
    if model == GB[1]:
        return {gold if momentum.score(i, gold) > 0 else bond: 1.}
    risk = [gold, codes.index(NASDAQ)] if model in GNB else [c for c in range(len(codes)) if c != bond]
    raw = {c: momentum.score(i, c) for c in risk}
    if model == GNB[0]:
        seats = [c if raw[c] > 0 else bond for c in risk]
        return {c: n / 2 for c, n in Counter(seats).items()}
    vol = {c: momentum.volatility(i, c) for c in risk}
    ranked = sorted((c for c in risk if np.isfinite(raw[c]) and np.isfinite(vol[c]) and vol[c] > 0),
                    key=lambda c: (-raw[c] / vol[c], c))
    if model == GNB[2]:
        positive = [c for c in ranked if raw[c] > 0]
        if len(positive) == 2:
            a, b = positive
            weight = float(np.clip(vol[b] / (vol[a] + vol[b]), .25, .75))
            return {a: weight, b: 1 - weight}
        return {positive[0]: .5, bond: .5} if positive else {bond: 1.}
    slots = 1 if model == GNB[1] else 2
    seats = [c if raw[c] > 0 else bond for c in ranked[:slots]]
    seats.extend([bond] * (slots - len(seats)))
    return {c: n / slots for c, n in Counter(seats).items()}


def macro_schedule(market, model, end):
    tape = market.etf
    momentum = ETFMomentum(tape.adjusted, tape.opened)
    return {i: macro_weights(model, momentum, i, tape.codes) for i in sorted(market.month_end) if i < end}


def score_map(market, defense, end):
    tape = market.stock
    p = tape.panel
    result = {}
    for i, rank in defense.items():
        if i >= end:
            break
        names = np.flatnonzero(market.member[i] & tape.opened[i] & tape.basic[i - 1])
        scores = value_scores_v2(p["pe_ttm"][i - 1, names], p["dv_ttm"][i - 1, names])[2]
        result[i] = {c: float(s) for c, s in zip(names, scores) if np.isfinite(s)}
        assert set(result[i]) == set(rank)
    return result


def select(rank, held, prices, budget, industries, model, scores=None, *, slot_policy=None):
    slots, retain = SLOTS.get(model, (3, 5)) if slot_policy is None else slot_policy
    affordable = [c for c in rank if 105 * int(prices[c]) <= budget]
    available = set(affordable)
    selected = [c for c in rank[:retain] if c in held and c in available][:slots]
    remaining = [c for c in affordable if c not in selected]
    if model != DECAY:
        return tuple((*selected, *remaining[:slots - len(selected)]))
    counts = Counter(industries[c] for c in selected)
    while remaining and len(selected) < slots:
        pick = max(remaining, key=lambda c: scores[c] - .15 * counts[industries[c]])
        selected.append(pick)
        counts[industries[pick]] += 1
        remaining.remove(pick)
    return tuple(selected)


class HybridAccount(Account):
    """Attribute the dividend ETF's cash and receivables within the v2 ETF sleeve."""

    def __init__(self, initial, settings, dividend):
        super().__init__(initial, settings, detail=True)
        self.virtual = [initial // 4, initial - initial // 4]
        self.dividend = dividend
        self.dividend_cash = initial // 4
        self.dividend_receivable = 0
        self.dividend_payments = defaultdict(list)

    def dividend_market_value(self, price):
        pos = self.positions[ETF].get(self.dividend)
        return notional(int(price), pos.shares, True) if pos else 0

    def claim(self, sleeve, code, position, cash, pay):
        super().claim(sleeve, code, position, cash, pay)
        if sleeve == ETF and code == self.dividend:
            payment = self.pending_cash[pay][-1][1]
            self.dividend_receivable += payment.gross_cents
            self.dividend_payments[pay].append(payment)

    def trade(self, market, i, sleeve, code, shares, price, **kwargs):
        before = self.cash
        super().trade(market, i, sleeve, code, shares, price, **kwargs)
        if sleeve == ETF and code == self.dividend:
            self.dividend_cash += self.cash - before

    def corporate_actions(self, market, i):
        super().corporate_actions(market, i)
        for payment in self.dividend_payments.pop(i, ()):
            self.dividend_receivable -= payment.gross_cents
            self.dividend_cash += payment.gross_cents - payment.deferred_tax_cents

    def rebalance(self, opening, nav, dividend_mark):
        self.virtual[STOCK] = nav // 4 - opening[STOCK] - self.receivable[STOCK]
        self.virtual[ETF] = self.cash - self.virtual[STOCK]
        self.dividend_cash = nav // 4 - dividend_mark - self.dividend_receivable


class Trace:
    def __init__(self, market, first, end, industries=()):
        self.market, self.first, self.end = market, first, end
        self.nav, self.cash, self.gross, self.holdings, self.forecasts = [], [], [], [], {}
        self.industries = tuple(industries)
        self.labels = tuple(sorted(set(industries)))
        lookup = {label: j for j, label in enumerate(self.labels)}
        self.columns = tuple(lookup[label] for label in industries)
        self.exposure = np.zeros((end - first, len(self.labels)))
        self.etf_cap_days = {}
        self.previous_caps = Counter()

    def close(self, account, i, old_gross):
        market = self.market
        close = account.holdings([values[i] for values in market.close_ticks])
        nav = account.cash + sum(account.receivable) + sum(close)
        assert account.cash >= 0 and sum(account.sleeve_equity(close)) == nav
        assert (account.total_flows + sum(close) + account.stats["cash_interest_cents"]
                - account.stats["dividend_tax_cents"] == nav - account.initial), market.days[i]
        self.nav.append(nav)
        self.cash.append(account.cash)
        self.gross.append(account.stats["gross"] - old_gross)
        held = account.positions[STOCK]
        if self.industries:
            self.holdings.append(tuple(sorted(held)))
            for code, position in held.items():
                value = notional(int(market.close_ticks[STOCK][i, code]), position.shares, False)
                self.exposure[i - self.first, self.columns[code]] += value / nav
        else:
            assert not held and not close[STOCK]
        return nav

    def finish(self, account, cap_hits, schedule):
        pnl = {(DEF if s == STOCK else TREND, c): flow for (s, c), flow in account.pnl.items()}
        closing = []
        for sleeve, tape in ((STOCK, self.market.stock), (ETF, self.market.etf)):
            for c, pos in account.positions[sleeve].items():
                value = notional(int(self.market.close_ticks[sleeve][self.end - 1, c]), pos.shares, sleeve == ETF)
                key = DEF if sleeve == STOCK else TREND, c
                pnl[key] = pnl.get(key, 0) + value
                closing.append(dict(asset="stock" if sleeve == STOCK else "etf", code=tape.codes[c], shares=pos.shares,
                                    market_value_cents=value, industry=self.industries[c] if sleeve == STOCK else None))
        assert sum(pnl.values()) + account.stats["cash_interest_cents"] - account.stats["dividend_tax_cents"] == self.nav[-1] - account.initial
        costs = dict(account.stats)
        costs["liquidity_cap_hits"] = costs.get("liquidity_cap_hits", 0) + sum(cap_hits.values())
        hit_codes = {self.market.etf.codes[c]: n for (s, c), n in cap_hits.items() if s == ETF}
        return dict(nav=np.asarray(self.nav), cash=np.asarray(self.cash), gross=sum(self.gross),
                    daily_gross=np.asarray(self.gross), first=self.first, end=self.end, initial=account.initial, idle=None,
                    pnl=pnl, costs=costs, etf_cap_hits=hit_codes, etf_cap_days=self.etf_cap_days, holdings=self.holdings,
                    forecasts=self.forecasts, etf_forecasts=schedule, fills=account.fills, x3=True, industry_exposure=self.exposure,
                    industries=self.labels, closing_positions=closing)

    def capacity(self, i, caps):
        for (sleeve, c), count in (caps - self.previous_caps).items():
            if sleeve == ETF:
                self.etf_cap_days.setdefault(i, {})[self.market.etf.codes[c]] = count
        self.previous_caps = caps.copy()


def credit(account, income):
    if not income:
        return
    stock_cash, etf_cash = (max(0, x) for x in account.virtual)
    total = stock_cash + etf_cash
    stock_share = income * stock_cash // total if total else income
    account.move_cash(STOCK, stock_share)
    account.move_cash(ETF, income - stock_share)
    if isinstance(account, HybridAccount) and total:
        account.dividend_cash += (income - stock_share) * min(etf_cash, max(0, account.dividend_cash)) // max(etf_cash, 1)
    account.stats["cash_interest_cents"] += income


def macro_replay(market, span, capital, settings, model, schedule):
    first, end = bisect_left(market.days, span[0]), bisect_right(market.days, span[1])
    account = Account(capital * 100, settings, detail=True)
    account.virtual = [0, account.initial]
    trace = Trace(market, first, end)
    interest = CashInterest(settings.cash_yield)
    pending, weights, cap_hits = (set(), set()), {}, Counter()
    static = model == GB[0]
    for i in range(first, end):
        prev = i - 1
        cash, gross = account.cash, account.stats["gross"]
        account.corporate_actions(market, i)
        opening = account.holdings([q[i] for q in market.open_ticks])
        nav = account.cash + sum(account.receivable) + sum(opening)
        if static:
            refresh = i == first or i in market.year_start
            if refresh:
                weights = macro_weights(model, None, prev, market.etf.codes)
        else:
            monthly = prev in schedule
            refresh = monthly or (bool(market.week[prev]) if settings.clock == CONT else i in market.year_start)
            if monthly:
                weights = schedule[prev]
        if refresh:
            pending[ETF].update(weights.keys() | account.positions[ETF].keys())
        if pending[ETF]:
            targets_etf = {c: floor(nav * w) for c, w in weights.items()}
            auction(account, market, i, pending, ({}, targets_etf), (0, len(weights)), cap_hits)
        elapsed = market.ordinals[i] - market.ordinals[prev] if i > first else 0
        account.move_cash(ETF, income := interest.accrue(elapsed, cash, account.cash, month_end=i in market.month_end))
        account.stats["cash_interest_cents"] += income
        trace.close(account, i, gross)
        trace.capacity(i, cap_hits)
    book = trace.finish(account, cap_hits, schedule)
    assert not any(book["costs"].get(k) for k in ("stamp_cents", "transfer_fee_cents", "dividend_tax_cents"))
    return book


def defense_replay(market, span, capital, settings, model, defense, attack, industries, scores=None, *,
                   legacy_x3=False, attack_override=None, audit=None):
    """Signed E4M timing with the registered defense selection and sleeve budget."""
    first, end = bisect_left(market.days, span[0]), bisect_right(market.days, span[1])
    hybrid = model == HYBRID
    static_div = market.etf.codes.index(DIV) if hybrid else None
    account = HybridAccount(capital * 100, settings, static_div) if hybrid else Account(capital * 100, settings, detail=True)
    trace = Trace(market, first, end, industries)
    interest = CashInterest(settings.cash_yield)
    pending, cap_hits = (set(), set()), Counter()
    chosen, attack_picks = (), ()
    scheduled_picks = ()
    slots = SLOTS.get(model, (3, 5))[0]
    prior_week = bisect_left(market.weeks, first) - 1
    active = .5 if not legacy_x3 and prior_week >= 0 and market.weak[market.weeks[prior_week]] else 1.
    x3_weights = {}
    forecast_etf = {}
    for i in range(first, end):
        prev = i - 1
        weekly, monthly = bool(market.week[prev]), prev in attack
        cash, gross = account.cash, account.stats["gross"]
        account.corporate_actions(market, i)
        open_values = [values[i] for values in market.open_ticks]
        opening = account.holdings(open_values)
        nav = account.cash + sum(account.receivable) + sum(opening)
        cross = (weekly or monthly) if settings.clock == CONT else i in market.year_start
        div_mark = account.dividend_market_value(open_values[ETF][static_div]) if hybrid else 0
        if cross:
            if hybrid:
                account.rebalance(opening, nav, div_mark)
            else:
                account.reset_weights(opening, nav)
            account.stats["rebalance_events"] += 1
        weight = (.5 if market.weak[prev] else 1.) if weekly and not legacy_x3 else active
        flip, active = weight != active, weight
        if monthly:
            if legacy_x3:
                x3_weights = attack[prev]
            scheduled_picks = tuple(attack[prev])
        if monthly or (attack_override is not None and weekly):
            picks = scheduled_picks if attack_override is None else attack_override(prev, active, scheduled_picks)
            flip = flip or picks != attack_picks
            attack_picks = picks
        sleeve = account.sleeve_equity(opening)
        div_value = div_mark + account.dividend_cash + account.dividend_receivable if hybrid else 0
        caps = ((max(0, sleeve[STOCK]), floor(max(0, sleeve[ETF] - div_value) * active))
                if hybrid else budgets(settings, nav, sleeve, active))
        if prev in defense:
            chosen = select(defense[prev], account.positions[STOCK], market.close_ticks[STOCK][prev],
                            caps[STOCK] // slots, industries, model, scores[prev] if scores is not None else None)
            held = account.positions[STOCK]
            if audit is not None:
                audit.selection(prev, i, held, caps[STOCK] // slots, chosen)
            band = settings.clock == CONT and abs(opening[STOCK] - caps[STOCK]) < .02 * nav
            pending[STOCK].update(set(chosen).symmetric_difference(held) if band else set(chosen) | held.keys())
        if cross and settings.clock != CONT:
            pending[STOCK].update(set(chosen) | account.positions[STOCK].keys())
        if monthly or flip or cross:
            pending[ETF].update((set(attack_picks) | account.positions[ETF].keys()) - {static_div})
        if hybrid and (cross or i == first):
            pending[ETF].add(static_div)
        if any(pending):
            if hybrid or legacy_x3:
                buys = ({c: floor(caps[ETF] * w) for c, w in x3_weights.items()} if legacy_x3
                        else dict.fromkeys(attack_picks, caps[ETF]) | {static_div: max(0, div_value)})
                auction(account, market, i, pending, (dict.fromkeys(chosen, caps[STOCK] // slots), buys),
                        (slots, len(buys)), cap_hits)
            else:
                targets(account, market, i, pending, (chosen, attack_picks), caps, (slots, 1), None)
        elapsed = market.ordinals[i] - market.ordinals[prev] if i > first else 0
        credit(account, interest.accrue(elapsed, cash, account.cash, month_end=i in market.month_end))
        account.terminal(market, i, pending[STOCK])
        close_nav = trace.close(account, i, gross)
        if audit is not None:
            audit.close(i, account, close_nav)
        trace.capacity(i, cap_hits)
        if i in defense:
            trace.forecasts[i] = select(defense[i], account.positions[STOCK], market.close_ticks[STOCK][i],
                                        close_nav // ((4 if hybrid else 2) * slots) if settings.clock == CONT
                                        else max(0, account.sleeve_equity(account.holdings([a[i] for a in market.close_ticks]))[STOCK]) // slots,
                                        industries, model, scores[i] if scores is not None else None)
        if i in attack:
            picks = attack[i]
            if legacy_x3:
                forecast_etf[i] = picks
            elif hybrid:
                forecast_etf[i] = {c: .5 for c in picks} | {static_div: .5} if picks else {static_div: 1.}
            else:
                forecast_etf[i] = dict.fromkeys(picks, 1.)
    return trace.finish(account, cap_hits, forecast_etf)
