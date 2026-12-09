"""Compare synchronized paper holdings with local corporate-action evidence."""

import argparse
from collections import Counter, defaultdict
import csv
from dataclasses import replace
from pathlib import Path
import sqlite3
import sys

from backend.app.config import ROOT, Settings
from backend.app.db import read_snapshot, rows
from backend.app.services import market_service, paper_portfolio_service as paper
from backend.app.services.paper_analytics import fifo_lots
from backend.app.services.paper_market import distribution_terms


def archive_events(view):
    events = defaultdict(list)
    for code, distributions in view.events.items():
        for event in distributions:
            events[code.split('.')[0], event['day']].append(event)
    archived = set(events)
    # The verified legacy table also covers some positions outside the PIT universe.
    with (ROOT / 'data/verified/actions.csv').open(encoding='utf-8-sig', newline='') as stream:
        for row in csv.DictReader(stream):
            key = row['code'], row['ex_date']
            if key not in archived:
                events[key].append(market_service.record_event(row['ex_date'], row))
    return events


def overnight_positions(positions, fills, actions, synced_days):
    """Walk back from current positions, undoing each day's trades and share credits."""
    holdings = Counter({row['code']: row['shares'] for row in positions})
    changes = defaultdict(Counter)
    for fill in fills:
        direction = 1 if fill['side'] == 'BUY' else -1
        changes[fill['trade_day']][fill['code']] += direction * fill['shares']
    for action in actions:
        if action['action_type'] in {'bonus', 'split'}:
            changes[action['day']][action['code']] += action['shares_delta']
    for day in sorted(set(changes) | synced_days, reverse=True):
        for code, delta in changes[day].items():
            holdings[code] -= delta
            if holdings[code] < 0:
                raise ValueError(f'Cannot reconstruct overnight shares for {code} on {day}')
            if not holdings[code]:
                del holdings[code]
        if day in synced_days:
            yield day, holdings.copy()


def distribution_gap(code, day, shares, etf, events, fills, actions, posted):
    gross = tax = share_delta = 0
    lots = None
    for event in events:
        cash, factor = distribution_terms(event, etf)
        if cash > 0:
            gross += paper.rounded_cents(shares * cash * 100)
            if not etf:
                if lots is None:
                    lots = fifo_lots([fill for fill in fills if fill['trade_day'] < day],
                                     [action for action in actions if action['day'] < day])[code]
                if sum(lot.shares for lot in lots) == shares:
                    tax += paper.dividend_tax(lots, day, cash)
        share_delta += paper.rounded_cents(shares * factor) - shares if etf else int(shares * (factor - 1))
    net_paid = sum(row['cash_delta_cents'] for row in posted if row['action_type'] == 'dividend')
    tax_paid = sum(row['tax_cents'] for row in posted if row['action_type'] == 'dividend')
    shares_posted = sum(row['shares_delta'] for row in posted if row['action_type'] in {'bonus', 'split'})
    gross_gap = max(0, gross - net_paid - tax_paid)
    net_gap = max(0, gross - tax - net_paid) if gross_gap else 0
    shares_gap = max(0, share_delta - shares_posted) if share_delta >= 0 else min(0, share_delta - shares_posted)
    return gross_gap, net_gap, shares_gap


def audit(db, view, events):
    gaps = []
    coverage = Counter()
    stock_days, fund_days = set(view.dates), set(view.fund_dates)
    covered_days = set()
    for account in rows(db, 'SELECT id, name, start_day, last_synced_day FROM paper_portfolios ORDER BY id'):
        uid = account['id']
        synced = {row[0] for row in db.execute('SELECT day FROM paper_nav_daily WHERE portfolio_id=? AND day<=?',
                                              (uid, account['last_synced_day']))}
        if not synced:
            continue
        coverage['accounts'] += 1
        coverage['account_sessions'] += len(synced)
        covered_days.update(synced)
        positions = list(paper.positions(db, uid).values())
        fills, actions = paper.fill_rows(db, uid), paper.action_rows(db, uid)
        assets = {row['code']: row['asset_class'] for row in fills + positions}
        posted = defaultdict(list)
        for action in actions:
            posted[action['code'], action['day']].append(action)
        for day, held in overnight_positions(positions, fills, actions, synced - {account['start_day']}):
            for code, shares in held.items():
                key = code.split('.')[0], day
                etf = assets[code] == 'etf'
                terms = events.get(key)
                if not terms:
                    codes, days = (view.fund_cols, fund_days) if etf else (view.cols, stock_days)
                    coverage['uncovered_holding_days'] += code not in codes or day not in days
                    continue
                coverage['distribution_days'] += 1
                gross, net, shares_gap = distribution_gap(code, day, shares, etf, terms, fills, actions,
                                                          posted[code, day])
                if gross or shares_gap:
                    gaps.append((account['name'], uid, code, day, gross, net, shares_gap))
    return sorted(gaps), dict(coverage), sorted(covered_days)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--paper-db', type=Path, help='Local paper SQLite database, defaults to PHASE7A_DIR/paper')
    parser.add_argument('--shadow-dir', type=Path, help='Local shadow directory for committed corporate actions')
    args = parser.parse_args()
    settings = Settings.from_env()
    if args.shadow_dir:
        shadow = args.shadow_dir.resolve()
        settings = replace(settings, shadow_dir=shadow, database=shadow / 'shadow_v7a.sqlite3')
    path = args.paper_db or paper.paper_path(settings)
    if not path.is_file():
        parser.exit(1, f'Paper database missing: {path}\n')
    try:
        view = market_service.market_view(settings)
        events = archive_events(view)
        with read_snapshot(path) as db:
            gaps, coverage, days = audit(db, view, events)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f'Paper dividend audit incomplete: {exc}\n')
    writer = csv.writer(sys.stdout, lineterminator='\n')
    writer.writerow(('account', 'portfolio_id', 'code', 'ex_date', 'gross_gap_cents', 'net_gap_cents', 'shares_gap'))
    writer.writerows(gaps)
    span = f'{days[0]}..{days[-1]}' if days else 'none'
    print(f'Synced coverage {span}; accounts={coverage.get("accounts", 0)}; '
          f'account_sessions={coverage.get("account_sessions", 0)}; '
          f'event_checks={coverage.get("distribution_days", 0)}; '
          f'uncovered_holding_days={coverage.get("uncovered_holding_days", 0)}; gaps={len(gaps)}', file=sys.stderr)


if __name__ == '__main__':
    main()
