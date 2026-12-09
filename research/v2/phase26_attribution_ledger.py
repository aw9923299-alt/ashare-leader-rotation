"""Recover and reconcile signed stock-sleeve holdings without fitting forecasts."""

from collections import Counter, defaultdict
import csv
import gzip
from hashlib import sha256
import json

import numpy as np

from research.lake.offline import digest, load
from research.v2.frictions import fees
from research.v2.phase10_factors import StockBook
from research.v2.phase25_arena import feature_frames
from research.v2.phase25_cost_calibration import standardize
from research.v2.unified_book import STOCK
from scripts import run_phase25_cost_calibration as sealed
from scripts import run_phase25_turnover_attribution as turnover
from scripts.run_phase25_ridge_carry_gate import ReplayState, advance


CAPITALS = (450_000, 2_000_000)
CASES = ((sealed.MONTHLY, 'NO_GATE'), (sealed.RIDGE, 'NO_GATE'), (sealed.RIDGE, 'ORIGINAL_COST'))
P0 = sealed.ROOT / 'reports/phase26_std_turn_ablation'
OOS_FIRST = '2023-01-30'
COSTS = ('commission_cents', 'stamp_cents', 'transfer_fee_cents', 'slippage_cents')


def csv_rows(path):
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rt', encoding='utf-8-sig', newline='') as stream:
        return list(csv.DictReader(stream))


def signed_archives():
    receipts = {}
    for folder in (sealed.OUT, turnover.OUT):
        records = load(folder / 'verdict.json')['evidence_sha256']
        for name, expected in records.items():
            path = folder / name
            if digest(path) != expected:
                raise ValueError(f'Signed artifact differs: {path}')
            receipts[path.relative_to(sealed.ROOT).as_posix()] = expected
    lock = load(sealed.OUT / 'verdict.json')['is_lock_sha256']
    if digest(sealed.OUT / 'is_lock.json') != lock or load(turnover.OUT / 'verdict.json')['source_is_lock_sha256'] != lock:
        raise ValueError('Phase 25 archives do not share the signed experiment lock')
    if digest(P0 / 'is_lock.json') != load(P0 / 'verdict.json')['is_lock_sha256']:
        raise ValueError('Phase 26 verdict does not bind its experiment lock')
    phase26 = load(P0 / 'median_placebo_attribution/summary.json')['p0_sha256']
    for name in ('oos_daily_books.csv', 'checkpoints.json'):
        path = P0 / name
        if digest(path) != phase26[name]:
            raise ValueError(f'Phase 26 publication differs: {name}')
        receipts[path.relative_to(sealed.ROOT).as_posix()] = phase26[name]
    return receipts, load(sealed.OUT / 'is_lock.json')


def locked_predictions(market, industries, *, models=(sealed.MONTHLY, sealed.RIDGE)):
    frames, features = feature_frames(market, industries, len(market.days))
    frames = {i: frames[i] for i in sorted(market.month_end & frames.keys())}
    designs = sealed.monthly_designs(frames, models)
    audit = load(sealed.OUT / 'forecast_audit.json')['20D']
    index = {day: i for i, day in enumerate(market.days)}
    scores, expected, value_hashes = {}, {}, 0
    for model in models:
        scores[model], expected[model] = {}, {}
        for row in audit[model]:
            if not row['matched']:
                continue
            i = index[row['signal']]
            x, names = designs[model][i], frames[i][0]
            # An additive intercept cancels in both standardization and cross-sectional ordering.
            raw = x[:, 0] if model == sealed.MONTHLY else x @ np.asarray(row['beta'])
            valid = np.isfinite(raw)
            names, score = names[valid], standardize(raw)[valid]
            if len(names) != row['scores'] or row['gamma'] is None:
                raise ValueError(f'Sealed forecast coverage differs on {row["signal"]} for {model}')
            if model == sealed.MONTHLY:
                values = [(market.stock.codes[c], float(value)) for c, value in zip(names, score, strict=True)]
                signature = sha256(json.dumps(values, separators=(',', ':'), allow_nan=False).encode()).hexdigest()
                if signature != row['score_sha256']:
                    raise ValueError(f'ValueDiv score digest differs on {row["signal"]}')
                value_hashes += 1
            scores[model][i] = dict(zip(names, raw[valid], strict=True))
            expected[model][i] = dict(zip(names, row['gamma'] * score, strict=True))
    if len(models) > 1 and any(scores[model].keys() != scores[models[0]].keys() for model in models[1:]):
        raise ValueError('The sealed paths do not have the same matched decision months')
    return scores, expected, features, value_hashes


def market_values(positions, marks):
    return {int(code): int(marks[code]) * shares for code, shares in positions.items() if shares}


def shares_at(book):
    return {int(code): position.shares for code, position in book.positions.items()}


def marked_pnl(book, values):
    pnl = Counter({code: cents for (sleeve, code), cents in book.account.pnl.items() if sleeve == STOCK})
    pnl.update(values)
    return pnl


def replay(market, industries, capital, gate, scores, forecasts, signed, *, carry_gate=None):
    """Use the published coefficients and frozen order rules, then reconcile every session."""
    state = ReplayState(StockBook(market, sealed.SPANS['W1'], capital, 3, detail=True, industries=industries))
    book, output = state.book, []
    account = book.account

    def observe(_, i):
        nonlocal after_actions, at_open
        after_actions = Counter(shares_at(book))
        at_open = marked_pnl(book, market_values(after_actions, market.open_ticks[STOCK][i]))

    previous_pnl, previous_marks = Counter(), {}
    after_actions, at_open = None, None
    for i in range(book.first, book.end):
        day = market.days[i]
        prior_nav = book.nav[-1] if book.nav else account.initial
        before_fills, prior_costs = len(account.fills), account.stats.copy()
        active_gate = carry_gate if carry_gate and day < OOS_FIRST else gate
        advance(state, i, i + 1, active_gate, scores, forecasts, observe=observe)
        published = signed.get(day)
        receipt = (prior_nav, book.nav[-1], book.daily_gross[-1])
        if receipt != published:
            raise ValueError(f'{capital}/{gate}/{carry_gate or gate} differs from signed NAV or gross on {day}: '
                             f'{receipt} versus {published}')
        pnl_at_close = marked_pnl(book, close_marks := market_values(shares_at(book), market.close_ticks[STOCK][i]))
        overnight = at_open.copy()
        overnight.subtract(previous_pnl)
        intraday = pnl_at_close.copy()
        intraday.subtract(at_open)
        costs, security_costs, fill_tax = Counter(), Counter(), Counter()
        new_fills = account.fills[before_fills:]
        for fill in new_fills:
            c = fill['code']
            gross = fill['gross_cents']
            commission, stamp, transfer = fees(gross, day, sell=fill['sell'], etf=False, transfer=True)
            if fill['settlement'] and commission + stamp + transfer > gross:
                commission = gross - stamp - transfer
            slip = 0 if fill['settlement'] else abs(gross - fill['shares'] * int(market.open_ticks[STOCK][i, c]))
            expense = commission + stamp + transfer + slip
            costs.update(dict(zip(COSTS, (commission, stamp, transfer, slip), strict=True)))
            intraday[c] += expense
            security_costs[c] += expense
            fill_tax[c] += fill['dividend_tax_cents']
            if not fill['settlement']:
                after_actions[c] += -fill['shares'] if fill['sell'] else fill['shares']
        if any(costs[key] != account.stats[key] - prior_costs[key] for key in COSTS):
            raise ValueError(f'Order friction differs on {day}')
        tax = account.stats['dividend_tax_cents'] - prior_costs['dividend_tax_cents']
        interest = account.stats['cash_interest_cents'] - prior_costs['cash_interest_cents']
        stock_pnl = overnight.copy()
        stock_pnl.update(intraday)
        if book.nav[-1] - prior_nav != stock_pnl.total() - costs.total() - tax + interest:
            raise ValueError(f'Security P&L does not reconcile to the cent on {day}')
        stock_pnl.subtract(security_costs)
        stock_pnl.subtract(fill_tax)
        output.append(dict(day=day, prior_nav_cents=prior_nav, nav_cents=book.nav[-1], gross_cents=receipt[2],
                           overnight_marks=previous_marks, intraday_marks=market_values(after_actions, market.open_ticks[STOCK][i]),
                           overnight_pnl={c: v for c, v in overnight.items() if v},
                           intraday_pnl={c: v for c, v in intraday.items() if v}, close_marks=close_marks,
                           held_shares=shares_at(book), net_stock_pnl={c: v for c, v in stock_pnl.items() if v},
                           cash_cents=account.cash, receivable_cents=account.receivable[STOCK],
                           fees_cents=sum(costs[key] for key in COSTS[:-1]), slippage_cents=costs[COSTS[-1]],
                           dividend_tax_cents=tax, cash_interest_cents=interest,
                           non_security_net_cents=interest - tax + fill_tax.total(), fills=len(new_fills)))
        previous_pnl, previous_marks = pnl_at_close, close_marks
    if len(output) != len(signed):
        raise ValueError('Signed daily evidence has extra or missing sessions')
    return output


def signed_books():
    by_case, p0 = defaultdict(dict), defaultdict(dict)
    for row in csv_rows(turnover.OUT / 'daily_books.csv.gz'):
        capital, model, gate = int(row['capital_rmb']), row['model'], row['mechanism']
        if (model, gate) in CASES and capital in CAPITALS:
            by_case[capital, model, gate][row['session']] = daily_receipt(row)
    detailed = {}
    for row in csv_rows(P0 / 'oos_daily_books.csv'):
        capital, gate = int(row['capital']), row['gate']
        if row['arm'] == 'A':
            p0[capital, gate][row['session']] = daily_receipt(row)
            detailed[capital, gate, row['session']] = (float(row['bank_pct']), int(row['fills']))
    histogram = defaultdict(Counter)
    for row in csv_rows(turnover.OUT / 'held_composition.csv'):
        key = int(row['capital_rmb']), row['model'], row['mechanism']
        if key[1:] in CASES:
            histogram[key].update({(row['ts_code'], int(mark)): count
                                   for mark, count in json.loads(row['close_cents_histogram']).items()})
    return by_case, p0, detailed, histogram


def daily_receipt(row):
    return tuple(int(row[key]) for key in ('prior_nav_cents', 'nav_cents', 'gross_cents'))


def check_holdings(rows, market, expected):
    actual = Counter((market.stock.codes[c], int(market.close_ticks[STOCK][i, c]))
                     for i, row in zip(range(market.days.index(rows[0]['day']), len(market.days)), rows, strict=True)
                     if row['day'] >= OOS_FIRST for c in row['held_shares'])
    if actual != expected:
        raise ValueError('OOS holding-session counts or closing marks differ from the published composition')
