"""Partition realized Brinson contributions with a common CH-3 design."""

from math import isclose

import numpy as np

from research.v2.external_style_attribution import FACTOR_COLUMNS, active_link, compound, newey_west


COMPONENTS = ('bank_allocation', 'other_allocation', 'selection', 'interaction', 'friction_effect')
FACTORS = FACTOR_COLUMNS[1:4]


def control_brinson(portfolio, benchmark, components, factors):
    """Keep the OLS intercept in the ex-post remainder and link on signed wealth."""
    p, b = np.asarray(portfolio, dtype=float), np.asarray(benchmark, dtype=float)
    y, x = np.asarray(components, dtype=float), np.asarray(factors, dtype=float)
    if (p.ndim != 1 or not p.size or p.shape != b.shape or y.shape != (len(p), len(COMPONENTS))
            or x.shape != (len(p), len(FACTORS)) or not all(np.isfinite(v).all() for v in (p, b, y, x))):
        raise ValueError('Brinson returns and CH-3 factors must share a finite daily axis')
    active = p - b
    raw_error = float(np.max(np.abs(y.sum(axis=1) - active)))
    if raw_error >= 1e-8:
        raise ValueError(f'Daily Brinson effects do not match the signed active return: {raw_error}')

    # Identical regressors and observations make the individual slopes add to the total active-return slopes.
    series = np.column_stack((y, active))
    fits = [newey_west(column, x, 20, FACTORS, 242) for column in series.T]
    if any(fit['status'] != 'EVALUATED' for fit in fits):
        raise ValueError('Insufficient common sessions or rank for CH-3 control')
    betas = np.array([[fit['betas'][factor]['estimate'] for factor in FACTORS] for fit in fits]).T
    systematic = x @ betas
    remainder = series - systematic
    projection_error = float(np.max(np.abs(systematic[:, :-1].sum(axis=1) - systematic[:, -1])))
    remainder_error = float(np.max(np.abs(remainder[:, :-1].sum(axis=1) - remainder[:, -1])))
    if max(projection_error, remainder_error) >= 1e-8:
        raise ValueError('CH-3 projections and remainders must add to the corresponding total active effects')

    weights = active_link(p, b)
    linked_raw, linked_style, linked_remaining = (weights @ values for values in (series, systematic, remainder))
    net_active = compound(p) - compound(b)
    if (not isclose(net_active, linked_raw[-1], rel_tol=0, abs_tol=1e-10)
            or not np.allclose(linked_raw, linked_style + linked_remaining, atol=1e-10, rtol=0)
            or not np.allclose([linked_style[:-1].sum(), linked_remaining[:-1].sum()],
                               [linked_style[-1], linked_remaining[-1]], atol=1e-10, rtol=0)):
        raise ValueError('Linked CH-3 and Brinson effects do not reconcile to compounded active return')

    contribution_by_factor = (weights @ x)[:, None] * betas
    effects = {}
    for i, name in enumerate((*COMPONENTS, 'net_active')):
        effects[name] = dict(raw=float(linked_raw[i]), ch3=float(linked_style[i]),
                             remainder=float(linked_remaining[i]),
                             ch3_by_factor=dict(zip(FACTORS, map(float, contribution_by_factor[:, i]), strict=True)),
                             hac=fits[i])
    summary = dict(portfolio_net_return=compound(p), benchmark_return=compound(b), effects=effects,
                   max_abs_daily_reconciliation_error=max(raw_error, projection_error, remainder_error))
    return summary, (weights, series, systematic, remainder)


def holm_adjust(rows, component):
    tests = [row['effects'][component]['hac']['alpha'] for row in rows]
    valid = sorted((test for test in tests if test['p'] is not None), key=lambda test: test['p'])
    largest = 0.
    for index, test in enumerate(valid):
        largest = max(largest, min(1., (len(valid) - index) * test['p']))
        test['holm_p'] = largest
