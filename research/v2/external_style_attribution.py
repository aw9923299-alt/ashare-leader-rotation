"""Read local CH-3 factors and attribute realized active returns."""

from collections import defaultdict
from calendar import monthrange
import csv
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
from io import StringIO
from math import erfc, fsum, sqrt
from pathlib import Path
import re

import numpy as np


FACTOR_COLUMNS = ('date', 'mkt_rf', 'smb', 'vmg', 'rf')
ALIASES = (('date', 'tradedate', 'month', 'yyyymmdd', 'yyyymm'),
           ('mktrf', 'mkt', 'marketexcess', 'exmkt'), ('smb', 'size'),
           ('vmg', 'value', 'valueminusgrowth'), ('rf', 'riskfree', 'riskfreerate'))
PENDING = 'PENDING_EXTERNAL_CH3'
EFFECTS = ('allocation', 'selection', 'interaction')
Z95 = 1.959963984540054


def newey_west(y, factors, lag, names, periods_per_year):
    """OLS with Bartlett HAC, n/(n-k) correction, and normal-reference inference."""
    y, factors = np.asarray(y, dtype=float), np.asarray(factors, dtype=float)
    if not len(y):
        return dict(status='INSUFFICIENT', n=0, hac_lag=lag)
    x = np.column_stack((np.ones(len(y)), factors))
    n, k = x.shape
    if lag < 0 or k != len(names) + 1 or not np.isfinite(x).all() or not np.isfinite(y).all():
        raise ValueError('Invalid HAC inputs')
    if n <= max(lag + 1, k + 1) or np.linalg.matrix_rank(x) != k:
        return dict(status='INSUFFICIENT', n=n, hac_lag=lag)
    coef = np.linalg.lstsq(x, y, rcond=None)[0]
    residuals = y - x @ coef
    scores = x * residuals[:, None]
    meat = scores.T @ scores
    for offset in range(1, lag + 1):
        covariance = scores[offset:].T @ scores[:-offset]
        meat += (1 - offset / (lag + 1)) * (covariance + covariance.T)
    inverse = np.linalg.inv(x.T @ x)
    variance = np.diag(inverse @ meat @ inverse) * n / (n - k)
    se = np.sqrt(np.maximum(0., variance))

    def estimate(i, multiplier=1):
        t = float(coef[i] / se[i]) if se[i] > 0 else None
        return dict(estimate=float(coef[i] * multiplier), se=float(se[i] * multiplier), t=t,
                    p=erfc(abs(t) / sqrt(2)) if t is not None else None,
                    ci95=[float((coef[i] - Z95 * se[i]) * multiplier), float((coef[i] + Z95 * se[i]) * multiplier)])

    sst = float(np.sum((y - y.mean()) ** 2))
    attribution = (factors * coef[1:]).mean(axis=0) * periods_per_year if names else []
    return dict(status='EVALUATED', n=n, hac_lag=lag, periods_per_year=periods_per_year,
                adjusted_r2=1 - float(residuals @ residuals) / sst * (n - 1) / (n - k) if sst else None,
                alpha=estimate(0, periods_per_year), betas={name: estimate(i) for i, name in enumerate(names, 1)},
                annual_factor_contribution=dict(zip(names, map(float, attribution), strict=True)),
                annual_mean_excess=float(y.mean() * periods_per_year))


@dataclass(frozen=True)
class Factors:
    receipt: dict
    values: dict


def factor_date(value):
    value = value.strip()
    if re.fullmatch(r'\d{6}|\d{4}-\d{2}', value):
        return date.fromisoformat(value.replace('-', '')[:4] + '-' + value[-2:] + '-01').isoformat(), True
    if re.fullmatch(r'\d{8}', value):
        value = f'{value[:4]}-{value[4:6]}-{value[6:]}'
    return date.fromisoformat(value).isoformat(), False


def load_ch3(path, unit='auto', frequency='auto'):
    """Load an operator-supplied local factor file and retain its raw-byte identity."""
    path = Path(path)
    receipt = dict(path=str(path), expected_columns=list(FACTOR_COLUMNS))
    if not path.exists():
        return Factors(dict(receipt, status=PENDING), {})
    payload = path.read_bytes()
    reader = csv.DictReader(StringIO(payload.decode('utf-8-sig'), newline=''))
    fields = reader.fieldnames or []
    normalized = {re.sub('[^a-z0-9]', '', key.lower()): key for key in fields}
    columns = [next((normalized[key] for key in names if key in normalized), None) for names in ALIASES]
    if len(normalized) != len(fields) or None in columns:
        raise ValueError(f'{path}: expected {", ".join(FACTOR_COLUMNS)} or unambiguous official aliases')
    parsed = []
    for row in reader:
        if None in row or any(row[key] is None for key in columns):
            raise ValueError(f'{path}: malformed row {reader.line_num}')
        stamp, month_only = factor_date(row[columns[0]])
        cells = [row[key].strip() for key in columns[1:]]
        if any(cell.upper() in ('', 'NA', 'N/A', 'NAN', '-99.99', '-999') for cell in cells):
            parsed.append((stamp, month_only, None, False))
            continue
        pct = [cell.endswith('%') for cell in cells]
        if any(pct) and not all(pct):
            raise ValueError(f'{path}: mixed percent notation in row {reader.line_num}')
        values = tuple(float(cell.rstrip('%')) for cell in cells)
        if not all(np.isfinite(values)):
            raise ValueError(f'{path}: nonfinite factor in row {reader.line_num}')
        parsed.append((stamp, month_only, values, all(pct)))
    if not parsed:
        raise ValueError(f'{path}: no factor rows')
    stamps = sorted(row[0] for row in parsed)
    if len(set(stamps)) != len(stamps):
        raise ValueError(f'{path}: duplicate dates')
    months = {stamp[:7] for stamp in stamps}
    if frequency == 'auto':
        if len(months) < len(stamps):
            frequency = 'daily'
        elif any(row[1] for row in parsed) or len(stamps) >= 3:
            frequency = 'monthly'
        else:
            raise ValueError(f'{path}: specify --ch3-frequency for a short ambiguous date series')
    if (frequency == 'monthly' and len(months) != len(stamps)) or (frequency == 'daily' and any(row[1] for row in parsed)):
        raise ValueError(f'{path}: dates disagree with {frequency} frequency')
    valid = [row for row in parsed if row[2] is not None]
    if not valid:
        raise ValueError(f'{path}: no jointly valid factor rows')
    styles = {row[3] for row in valid}
    if len(styles) != 1 or (True in styles and unit == 'decimal'):
        raise ValueError(f'{path}: inconsistent factor units')
    unit_basis = 'operator override'
    if unit == 'auto':
        if True in styles:
            unit, unit_basis = 'percent', 'percent signs'
        else:
            rf = float(np.median([abs(row[2][3]) for row in valid]))
            market = float(np.median([abs(row[2][0]) for row in valid]))
            rf_cut, market_cut = (0.001, 0.12) if frequency == 'daily' else (0.035, 0.4)
            guesses = ([rf > rf_cut] if rf else []) + ([market > market_cut] if market else [])
            if not guesses or len(set(guesses)) != 1:
                raise ValueError(f'{path}: ambiguous units; provide --ch3-unit decimal or percent')
            unit, unit_basis = ('percent' if guesses[0] else 'decimal'), 'median absolute RF and market return'
    scale = 0.01 if unit == 'percent' else 1.
    values = {(stamp[:7] if frequency == 'monthly' else stamp): tuple(x * scale for x in row)
              for stamp, _, row, _ in valid}
    if any(row[0] <= -1 or abs(row[3]) >= 1 for row in values.values()):
        raise ValueError(f'{path}: factor magnitudes fail unit sanity check')
    return Factors(dict(receipt, status='AVAILABLE', sha256=sha256(payload).hexdigest(), frequency=frequency,
                        source_unit=unit, regression_unit='decimal', unit_basis=unit_basis, first=stamps[0], last=stamps[-1],
                        rows=len(parsed), valid_rows=len(values), columns=dict(zip(FACTOR_COLUMNS, columns, strict=True))), values)


def compound(returns):
    return float(np.prod(1. + np.asarray(returns, dtype=float)) - 1.)


def ch3_attribution(book_returns, factors, calendar):
    if factors.receipt['status'] == PENDING:
        return dict(factors.receipt)
    monthly = factors.receipt['frequency'] == 'monthly'
    returns = book_returns
    partial = []
    if monthly:
        months = defaultdict(list)
        for day in calendar:
            months[day[:7]].append(day)
        returns = {}
        for month in sorted({day[:7] for day in book_returns}):
            days = months[month]
            year, number = map(int, month.split('-'))
            calendar_observed = bool(calendar) and calendar[-1] >= f'{month}-{monthrange(year, number)[1]:02d}'
            if not calendar_observed or not days or any(day not in book_returns for day in days):
                partial.append(month)
                continue
            returns[month] = compound([book_returns[day] for day in days])
    common = sorted(returns.keys() & factors.values.keys())
    data = [factors.values[day] for day in common]
    result = newey_west([returns[day] - row[3] for day, row in zip(common, data, strict=True)],
                        [row[:3] for row in data], 3 if monthly else 20, FACTOR_COLUMNS[1:4], 12 if monthly else 242)
    return dict(result, frequency=factors.receipt['frequency'], source_unit=factors.receipt['source_unit'],
                factor_sha256=factors.receipt['sha256'], overlap_first=common[0] if common else None,
                overlap_last=common[-1] if common else None, strategy_periods=len(returns),
                unmatched_strategy_periods=len(returns) - len(common), partial_months_excluded=partial)


def brinson(portfolio, benchmark, *, zero_weight_returns=None):
    """Map each industry to (weight, contribution) and return its Brinson-Fachler effects."""
    total = fsum(contribution for _, contribution in benchmark.values())
    rows = {}
    for group in sorted(portfolio.keys() | benchmark.keys()):
        wp, cp = portfolio.get(group, (0., 0.))
        wb, cb = benchmark.get(group, (0., 0.))
        rb = cb / wb if wb else (zero_weight_returns or {}).get(group, total)
        rp = cp / wp if wp else rb
        rows[group] = ((wp - wb) * (rb - total), wb * (rp - rb), (wp - wb) * (rp - rb) + (cp if not wp else 0.))
    return rows


def active_link(portfolio, benchmark):
    """Link daily arithmetic attribution to the difference in compounded terminal returns."""
    p, b = np.asarray(portfolio), np.asarray(benchmark)
    if len(p) != len(b) or not len(p):
        raise ValueError('Active linking requires matching nonempty return series')
    before = np.r_[1., np.cumprod(1 + p[:-1])]
    after = np.r_[np.cumprod(1 + b[:0:-1])[::-1], 1.]
    return before * after
