"""Causal cross-sectional return calibration for the Phase 25 cost experiment."""

from dataclasses import dataclass

import numpy as np

from research.v2.phase25_arena import MIN_TRAIN_MONTHS, VALIDATION_YEARS, available_labels, fit_ridge

CALIBRATED_ALPHAS = (0.01, 0.1, 1.0, 10.0, 100.0, 1000.0)
WARMUP_ALPHA = 1.0


@dataclass(frozen=True)
class Forecast:
    raw: np.ndarray
    score: np.ndarray
    expected: np.ndarray | None
    gamma: float | None
    beta: np.ndarray | None
    alpha: float | None
    train_rows: int
    train_months: int
    train_last_available: int | None
    calibration_rows: int
    calibration_months: int
    calibration_last_available: int | None


def purged_sections(samples, cutoff, horizon):
    """Demean using only the outcomes actually known at this cutoff."""
    for day, (x, y, available) in samples.items():
        if day + 1 + horizon >= cutoff:
            continue
        keep = available_labels(y, available, cutoff)
        if keep.sum() >= 2:
            target = y[keep]
            yield day, keep, x[keep], target - target.mean(), int(available[keep].max())


def stacked_training(sections):
    return np.concatenate([s[2] for s in sections]), np.concatenate([s[3] for s in sections])


def lock_ridge_alpha(samples, days, is_end, *, horizon, signal_days=()):
    """Equal weight per validation month, with chronological purged refits and IS-only outcomes."""
    validation = {}
    for day, (x, y, available) in samples.items():
        if day + 1 + horizon >= is_end or days[day][:4] not in VALIDATION_YEARS:
            continue
        sections = list(purged_sections(samples, day, horizon))
        if len(sections) < MIN_TRAIN_MONTHS:
            continue
        train_x, train_y = stacked_training(sections)
        fits = {}
        for alpha in CALIBRATED_ALPHAS:
            _, beta = fit_ridge(train_x, train_y, alpha)
            fits[alpha] = (x @ beta, float(np.linalg.norm(beta)), float(np.median(abs(beta))))
        validation[day] = y, available, fits

    def trials_at(cutoff):
        trials = {alpha: [] for alpha in CALIBRATED_ALPHAS}
        for day, (y, available, fits) in validation.items():
            if day + 1 + horizon >= cutoff:
                continue
            keep = available_labels(y, available, cutoff)
            if keep.sum() < 2:
                continue
            target = y[keep] - y[keep].mean()
            for alpha, (raw, l2, median_abs) in fits.items():
                predicted = raw[keep]
                error = target - (predicted - predicted.mean())
                trials[alpha].append(dict(signal=days[day], rows=len(error), mse=float(np.mean(error**2)),
                                          beta_l2=l2, median_beta_abs=median_abs))
        return trials

    def winner(trials):
        return min(trials, key=lambda a: np.mean([r["mse"] for r in trials[a]])) if trials[CALIBRATED_ALPHAS[0]] else WARMUP_ALPHA

    trials = trials_at(is_end)
    if not trials[CALIBRATED_ALPHAS[0]]:
        raise ValueError("Missing point-in-time IS Ridge trials")
    summaries = [dict(alpha=alpha, validation_months=len(rows), mse=float(np.mean([r["mse"] for r in rows])),
                      median_beta_l2=float(np.median([r["beta_l2"] for r in rows])),
                      median_beta_abs=float(np.median([r["median_beta_abs"] for r in rows])), months=rows)
                 for alpha, rows in trials.items()]
    return dict(alpha=winner(trials), trials=summaries,
                is_alpha_by_signal={days[day]: winner(trials_at(day)) for day in sorted(signal_days) if day < is_end})


def standardize(raw):
    score = np.full(raw.shape, np.nan)
    valid = np.isfinite(raw)
    if valid.any():
        values = raw[valid]
        spread = values.std()
        score[valid] = (values - values.mean()) / spread if spread else 0.
    return score


def causal_forecasts(designs, samples, alpha, *, horizon, alpha_by_signal=None):
    """Emit each monthly score once, then calibrate on the stored earlier scores."""
    forecasts = {}
    for day, x in sorted(designs.items()):
        sections = list(purged_sections(samples, day, horizon))
        signal_alpha = alpha if alpha_by_signal is None else alpha_by_signal.get(day, alpha)
        beta = None
        train_rows, train_months, train_last = 0, 0, None
        if signal_alpha is None:
            raw = x.mean(axis=1)
        else:
            if len(sections) < MIN_TRAIN_MONTHS:
                continue
            train_x, train_y = stacked_training(sections)
            intercept, beta = fit_ridge(train_x, train_y, signal_alpha)
            raw = intercept + x @ beta
            train_rows, train_months, train_last = len(train_y), len(sections), max(s[4] for s in sections)

        score = standardize(raw)
        # The same design and eligibility mask serve both the label and the signal.
        # Past rows here are the original scores; the current beta never re-scores them.
        history = [(forecasts[past].score[keep], y, last)
                   for past, keep, _, y, last in sections if past in forecasts]
        gamma, expected, rows, last = None, None, 0, None
        if history:
            past_score = np.concatenate([item[0] for item in history])
            past_y = np.concatenate([item[1] for item in history])
            centered = past_score - past_score.mean()
            variance = np.mean(centered**2)
            gamma = max(0., float(np.mean(centered * past_y) / variance)) if variance else 0.
            expected, rows, last = gamma * score, len(past_y), max(item[2] for item in history)
        forecasts[day] = Forecast(raw, score, expected, gamma, beta, signal_alpha, train_rows, train_months, train_last,
                                  rows, len(history), last)
    return forecasts
