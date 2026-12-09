"""Point-in-time turnover dispersion and the locked Phase 26 randomizations."""

from math import sqrt

import numpy as np

from core.factor_court import cross_section, mean, midranks
from research.v2.phase25a_zero_http_audit import require_permutation_resolution

FEATURE = "TURNOVER_STD_20D"
WINDOW = 20
MIN_OBSERVATIONS = 15
STRATA = 5
CONTROL_FIELDS = ("LOW_TURNOVER_20D", "AB_TURN_20_240", "ILLIQ_20D", "log_float_mv")


def turnover_std(turnover, opened, suspended, signal, names):
    """Sample dispersion in [signal-20, signal), in the source turnover units."""
    if not WINDOW <= signal <= len(turnover):
        raise ValueError("A full 20-session turnover window is required")
    window = slice(signal - WINDOW, signal)
    rate = np.asarray(turnover[window, names], dtype=float)
    trading = opened[window, names]
    halted = suspended[window, names]
    if np.any(trading & halted):
        raise ValueError("A PIT observation is marked both open and suspended")
    valid = trading & np.isfinite(rate) & (rate >= 0)
    counts = valid.sum(axis=0)
    values = np.full(len(names), np.nan)
    for j in np.flatnonzero(counts >= MIN_OBSERVATIONS):
        values[j] = rate[valid[:, j], j].std(ddof=1)
    return values, {
        "valid": counts, "suspended": halted.sum(axis=0),
        "missing_on_open": (trading & ~valid).sum(axis=0),
        "outside_lifetime": (~(trading | halted)).sum(axis=0),
    }


def factor_section(fields, labels):
    eligible = np.isfinite(fields["ValueDiv_v2"])
    signal = fields[FEATURE][eligible]
    target = labels[eligible]
    row = cross_section(signal, target)
    baseline = mean(target)
    row["eligible"] = int(eligible.sum())
    row["pool_pct"] = 100 * baseline if baseline is not None else None
    row["q5_vs_pool_pp"] = row["q5_pct"] - row["pool_pct"] if row["q5_pct"] is not None else None

    controls = np.column_stack([fields[k][eligible] for k in CONTROL_FIELDS])
    keep = np.isfinite(signal) & np.isfinite(controls).all(axis=1)
    residual = np.full(len(signal), np.nan)
    if keep.sum() > len(CONTROL_FIELDS) + 1:
        x = np.column_stack([np.ones(keep.sum()), *(midranks(col) for col in controls[keep].T)])
        y = midranks(signal[keep])
        residual[keep] = y - x @ np.linalg.lstsq(x, y, rcond=None)[0]
    tested = cross_section(residual, target)
    row.update(residual_ic=tested["ic"], residual_labelled=tested["labelled"])
    return row


def shuffle_groups(fields):
    """Stable size quintiles, then mean-turnover quintiles within each size group."""
    size, turnover = fields["log_float_mv"], -fields["LOW_TURNOVER_20D"]
    eligible = np.flatnonzero(np.isfinite(fields["ValueDiv_v2"] + fields[FEATURE] + size + turnover))
    sizes = np.array_split(eligible[np.argsort(size[eligible], kind="stable")], STRATA)
    return [group for bucket in sizes
            for group in np.array_split(bucket[np.argsort(turnover[bucket], kind="stable")], STRATA) if len(group) > 1]


def shuffled_designs(designs, strata, rng):
    result = {}
    for day, x in designs.items():
        moved = x.copy()
        for group in strata[day]:
            moved[group, -1] = x[rng.permutation(group), -1]
        result[day] = moved
    return result


def mc_summary(observed, draws):
    if not np.isfinite(observed) or not np.isfinite(draws).all():
        raise ValueError("The registered contrast and every null draw must be finite")
    n = len(draws)
    b = int(np.count_nonzero(draws >= observed - 1e-12))
    p = (1 + b) / (n + 1)
    return dict(draws=n, exceedances=b, p_upper=p, mc_se=sqrt(n * p * (1 - p)) / (n + 1),
                null_p05=float(np.quantile(draws, .05)), null_median=float(np.median(draws)),
                null_p95=float(np.quantile(draws, .95)))


def annual_log_difference(a, b):
    """Annualized arithmetic mean of paired daily log growth differences."""
    if len(a) != len(b) or len(a) < 2 or np.any(np.asarray(a) <= 0) or np.any(np.asarray(b) <= 0):
        raise ValueError("Aligned positive-equity paths, including the starting close, are required")
    return 242 * float(np.diff(np.log(b) - np.log(a)).mean())


def paired_blocks(a, b, *, block, draws, seed, alpha):
    require_permutation_resolution(1, draws, alpha)
    observed = annual_log_difference(a, b)
    values = np.diff(np.log(b) - np.log(a))
    sums = np.add.reduceat(values, np.arange(0, len(values), block))
    signs = np.random.default_rng(seed).choice((-1., 1.), (draws, len(sums)))
    return mc_summary(observed, (242 / len(values)) * (signs @ sums)) | {"blocks": len(sums)}
