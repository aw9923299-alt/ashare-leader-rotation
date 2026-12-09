"""Two-leg Brinson accounting for net stock sleeves on actual held shares."""

from collections import Counter, defaultdict
from math import fsum, isclose

import numpy as np

from research.v2.external_style_attribution import EFFECTS, active_link, brinson, compound, newey_west


BENCHMARKS = ('PIT300_EQUAL', 'PIT300_FLOAT_CAP')
CASH = '现金及应收'
BANK = '银行'


def industry_totals(industries, weights, contributions, denominator):
    amounts = defaultdict(lambda: [0, 0])
    for code, value in weights.items():
        amounts[industries[code] or '未分类'][0] += value
    for code, value in contributions.items():
        amounts[industries[code] or '未分类'][1] += value
    result = {name: (weight / denominator, contribution / denominator) for name, (weight, contribution) in amounts.items()}
    result[CASH] = (1 - fsum(weight for weight, _ in result.values()), 0.)
    return result


def benchmark_days(market, industries):
    """Prior-close dynamic membership, with suspended constituents carried at signed marks."""
    tape = market.stock
    shares_basis = tape.panel['circ_mv']
    last_mv = np.full(len(tape.codes), np.nan)
    result = {}
    industry_groups = {name: np.asarray(industries) == name for name in sorted(set(industries))}
    for i in range(1, len(market.days)):
        prior, opening, close = tape.marks[i - 1], tape.openmark[i], tape.marks[i]
        mv = shares_basis[i - 1]
        last_mv = np.where(np.isfinite(mv) & (mv > 0), mv, last_mv)
        eligible = market.member[i - 1]
        usable = eligible & (prior > 0) & (opening > 0) & (close > 0)
        cap_usable = usable & np.isfinite(last_mv)
        if not usable.any() or not cap_usable.any():
            continue
        stock_open = opening.astype(float)
        dividends = np.zeros_like(stock_open)
        for code, events in tape.events.get(i, {}).items():
            stock_open[code] *= 1 + sum(event['bonus'] for event in events)
            dividends[code] = 100 * sum(event['holder_cash'] for event in events)
        stock_growth = np.divide(stock_open, prior, out=np.ones_like(stock_open), where=usable)
        cash_growth = np.divide(dividends, prior, out=np.zeros_like(dividends), where=usable)
        r1 = stock_growth + cash_growth - 1
        r2 = np.divide(close, opening, out=np.ones_like(stock_open), where=usable) - 1
        group_rows = {}
        for label, weights in zip(BENCHMARKS, (usable.astype(float), np.where(cap_usable, last_mv, 0.)), strict=True):
            weights /= weights.sum()
            opening_growth = float(np.dot(weights, 1 + r1))
            drifted = weights * stock_growth / opening_growth
            c1, c2 = weights * r1, drifted * r2
            first, second = {}, {}
            for group, mask in industry_groups.items():
                first[group or '未分类'] = (float(weights[mask].sum()), float(c1[mask].sum()))
                second[group or '未分类'] = (float(drifted[mask].sum()), float(c2[mask].sum()))
            second[CASH] = (float(np.dot(weights, cash_growth)) / opening_growth, 0.)
            group_rows[label] = dict(overnight=first, intraday=second)
        result[market.days[i]] = dict(benchmarks=group_rows, eligible=int(eligible.sum()), priced=int(usable.sum()),
                                     cap_weighted=int(cap_usable.sum()), classification='STATIC_SNAPSHOT')
    return result


def decompose(row, benchmark, industries):
    prior, close = row['prior_nav_cents'], row['nav_cents']
    open_nav = prior + sum(row['overnight_pnl'].values())
    if min(prior, open_nav, close) <= 0:
        raise ValueError(f'Nonpositive valuation on {row["day"]}')
    p1 = industry_totals(industries, row['overnight_marks'], row['overnight_pnl'], prior)
    p2 = industry_totals(industries, row['intraday_marks'], row['intraday_pnl'], open_nav)
    b1, b2 = benchmark['overnight'], benchmark['intraday']
    gross_overnight = open_nav / prior - 1
    benchmark_overnight = fsum(c for _, c in b1.values())
    benchmark_intraday = fsum(c for _, c in b2.values())
    benchmark_return = (1 + benchmark_overnight) * (1 + benchmark_intraday) - 1
    early, late = (brinson(p, b, zero_weight_returns={CASH: 0.}) for p, b in ((p1, b1), (p2, b2)))
    effects = {name: tuple(x * (1 + benchmark_intraday) + y * (1 + gross_overnight)
                           for x, y in zip(early.get(name, (0.,) * 3), late.get(name, (0.,) * 3), strict=True))
               for name in sorted(early.keys() | late.keys())}
    all_effects = dict(zip(EFFECTS, map(fsum, zip(*effects.values(), strict=True)), strict=True))
    expenses = ('fees_cents', 'slippage_cents', 'dividend_tax_cents')
    drag_cents = sum(row[key] for key in expenses) - row['cash_interest_cents']
    gross_cents = sum(row['overnight_pnl'].values()) + sum(row['intraday_pnl'].values())
    if (gross_cents - drag_cents != close - prior
            or sum(row['net_stock_pnl'].values()) + row['non_security_net_cents'] != close - prior):
        raise ValueError(f'Gross or net P&L fails signed cent reconciliation on {row["day"]}')
    active, friction = (close - prior) / prior - benchmark_return, drag_cents / prior
    residual = fsum(all_effects.values()) - friction - active
    if abs(residual) >= 1e-8:
        raise ValueError(f'Brinson identity fails on {row["day"]}: {residual}')
    return dict(all_effects, effects=effects, portfolio_return=(close - prior) / prior, friction=friction,
                active_return=active, benchmark_return=benchmark_return, residual=residual,
                bank_weight=sum(value for c, value in row['close_marks'].items() if industries[c] == BANK) / close,
                bank_benchmark_weight=sum(b2.get(BANK, (0., 0.))) / (1 + benchmark_intraday), bank_gross_cents=sum(
                    value for phase in ('overnight_pnl', 'intraday_pnl') for c, value in row[phase].items() if industries[c] == BANK))


def selection_by_security(row, benchmark, industries):
    """Allocate pure selection to each security relative to its own benchmark industry."""
    prior = row['prior_nav_cents']
    open_nav = prior + sum(row['overnight_pnl'].values())
    benchmark_intraday_growth = 1 + fsum(value for _, value in benchmark['intraday'].values())
    by_security = Counter()
    for phase, link in (('overnight', benchmark_intraday_growth), ('intraday', open_nav / prior)):
        marks, pnl = row[f'{phase}_marks'], row[f'{phase}_pnl']
        industry_marks = Counter()
        for code, value in marks.items():
            industry_marks[industries[code] or '未分类'] += value
        for code in marks.keys() | pnl.keys():
            sector = industries[code] or '未分类'
            weight, contribution = benchmark[phase].get(sector, (0., 0.))
            if not weight or not industry_marks[sector]:
                continue
            benchmark_return = contribution / weight
            by_security[code] += link * weight * (pnl.get(code, 0) - marks.get(code, 0) * benchmark_return) / industry_marks[sector]
    return dict(by_security)


def summarize(rows, days, industries):
    """Link active effects to terminal wealth and rank actual security P&L."""
    p = np.asarray([row['portfolio_return'] for row in days])
    b = np.asarray([row['benchmark_return'] for row in days])
    link = active_link(p, b)
    own_link = active_link(p, np.zeros_like(p))
    weighted = {key: float(np.dot(link, [row[key] for row in days])) for key in (*EFFECTS, 'friction')}
    sectors, stock, active_stock = defaultdict(lambda: np.zeros(3)), Counter(), Counter()
    for ledger, row, own, relative in zip(rows, days, own_link, link, strict=True):
        for name, effects in row['effects'].items():
            sectors[name] += np.asarray(effects) * relative
        for code, cents in ledger['net_stock_pnl'].items():
            share = cents / ledger['prior_nav_cents']
            stock[code] += share * own
            active_stock[code] += share * relative
    portfolio, benchmark = compound(p), compound(b)
    active = portfolio - benchmark
    if not isclose(fsum(weighted[key] for key in EFFECTS) - weighted['friction'], active, abs_tol=1e-10):
        raise ValueError('Window link does not reconcile to terminal wealth')
    other = fsum(row['non_security_net_cents'] / row['prior_nav_cents'] * weight for row, weight in zip(rows, own_link, strict=True))
    if not isclose(stock.total() + other, portfolio, abs_tol=1e-10):
        raise ValueError('Linked security P&L does not reconcile to the net portfolio return')
    sorted_stocks = sorted(stock, key=lambda code: (-stock[code], code))

    def security(code):
        return dict(code=code, industry=industries[code], net_contribution=float(stock[code]),
                    pct_of_net_return=float(stock[code] / portfolio * 100) if abs(portfolio) > 1e-12 else None,
                    active_linked_contribution=float(active_stock[code]))

    top = [security(code) for code in sorted_stocks if stock[code] > 0][:3]
    bottom = [security(code) for code in reversed(sorted_stocks) if stock[code] < 0][:3]
    held_bank = np.asarray([row['bank_weight'] for row in days])
    bank_bench = np.asarray([row['bank_benchmark_weight'] for row in days])
    components = {key: fsum(row[key] / row['prior_nav_cents'] * weight for row, weight in zip(rows, link, strict=True))
                  for key in ('fees_cents', 'slippage_cents', 'dividend_tax_cents', 'cash_interest_cents')}
    inference = newey_west([row['selection'] for row in days], np.empty((len(days), 0)), 20, (), 242)
    bank_allocation = float(sectors[BANK][0]) if BANK in sectors else 0.
    return dict(weighted, portfolio_net_return=portfolio, benchmark_return=benchmark, net_active_return=active,
                linked_friction_components=components, max_abs_identity_error=max(abs(row['residual']) for row in days),
                sectors={name: dict(zip(EFFECTS, map(float, values), strict=True)) for name, values in sectors.items()},
                bank=dict(mean=float(held_bank.mean()), peak=float(held_bank.max()), above50=float(np.mean(held_bank > .5)),
                          above80=float(np.mean(held_bank > .8)), benchmark_mean=float(bank_bench.mean()),
                          allocation=bank_allocation, share_of_net_active=bank_allocation / active if active > 1e-12 else None,
                          net_security_contribution=fsum(value for code, value in stock.items() if industries[code] == BANK),
                          gross_net_path_contribution=fsum(row['bank_gross_cents'] / ledger['prior_nav_cents'] * weight
                                                         for ledger, row, weight in zip(rows, days, own_link, strict=True))),
                selection_share_of_net_active=weighted['selection'] / active if active > 1e-12 else None,
                selection_hac=inference, top3=top, bottom3=bottom, securities=[security(code) for code in sorted_stocks],
                net_active_without_top3=active - fsum(row['active_linked_contribution'] for row in top),
                non_security_net_contribution=other)
