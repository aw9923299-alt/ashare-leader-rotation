"""Adversarial checks for the isolated Phase 25 cost experiment."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from research.v2.phase25_arena import allows_swap, fit_ridge, swap_cost, tail_preserving_horizon_returns


def linear_panel():
    days = [(date(2017, 1, 1) + timedelta(days=i)).isoformat() for i in range(2300)]
    x = np.linspace(-1., 1., 31)[:, None]
    signals = range(15, 2290, 30)
    designs = {i: x.copy() for i in signals}
    samples = {i: (matrix, .05 * matrix[:, 0] + .2 * (-1) ** (i // 30),
                   np.full(len(matrix), i + 21)) for i, matrix in designs.items()}
    return days, designs, samples


class CostCalibrationTests(TestCase):
    def test_ridge_grid_uses_cross_sectional_units_and_passes_only_worthwhile_swaps(self):
        from research.v2 import phase25_cost_calibration as study

        days, designs, samples = linear_panel()
        is_end = days.index("2023-01-20") + 1
        lock = study.lock_ridge_alpha(samples, days, is_end, horizon=20, signal_days=designs)
        shifted = {i: (x, y + (i % 7) * 100., available) for i, (x, y, available) in samples.items()}
        other = study.lock_ridge_alpha(shifted, days, is_end, horizon=20)
        self.assertEqual(lock["alpha"], .01)
        self.assertEqual(other["alpha"], lock["alpha"])
        self.assertEqual(tuple(row["alpha"] for row in lock["trials"]), (.01, .1, 1., 10., 100., 1000.))
        self.assertGreater(lock["trials"][0]["median_beta_l2"], .04)
        np.testing.assert_allclose([row["mse"] for row in lock["trials"]],
                                   [row["mse"] for row in other["trials"]], atol=1e-13)
        row = study.causal_forecasts(designs, samples, lock["alpha"], horizon=20)[max(designs)]
        self.assertAlmostEqual(row.expected[-1] - row.expected[0], .1, places=12)
        cost = swap_cost(1000, 1000, 1000, 1_050_000, "2026-11-20")
        self.assertTrue(allows_swap(row.expected[-1], row.expected[0], cost))
        self.assertFalse(allows_swap(row.expected[1], row.expected[0], cost))

        boundary = days.index("2020-01-01")
        reversed_future = {i: (x, -y if i > boundary else y, available)
                           for i, (x, y, available) in samples.items()}
        changed = study.lock_ridge_alpha(reversed_future, days, is_end, horizon=20, signal_days=designs)
        self.assertNotEqual(lock["alpha"], changed["alpha"])
        self.assertEqual({day: a for day, a in lock["is_alpha_by_signal"].items() if day <= days[boundary]},
                         {day: a for day, a in changed["is_alpha_by_signal"].items() if day <= days[boundary]})

    def test_gamma_uses_historical_ridge_predictions_frozen_at_each_signal(self):
        from research.v2 import phase25_cost_calibration as study

        x = np.array([[-1., 0.], [0., -1.], [1., 0.], [0., 1.]])
        designs = {i: x.copy() for i in (100, 130, 160, 190, 220)}
        samples = {i: (x, y, np.full(len(x), i + 21)) for i, y in zip(
            designs, (.1*x[:, 0], .3*x[:, 1], .1*x[:, 0], .8*x[:, 1], -.5*x[:, 0]), strict=True)}
        with patch.object(study, "MIN_TRAIN_MONTHS", 1):
            rows = study.causal_forecasts(designs, samples, .01, horizon=20)
            future_designs = designs | {220: x[:, ::-1] * 100}
            future_samples = samples | {220: (future_designs[220], x[:, 1] * 100, samples[220][2])}
            changed = study.causal_forecasts(future_designs, future_samples, .01, horizon=20)

        def z(values):
            return (values - np.mean(values)) / np.std(values)

        independent_oof = []
        for day in (130, 160):
            known = [samples[i] for i in samples if i + 21 < day]
            _, beta = fit_ridge(np.concatenate([a for a, _, _ in known]),
                                np.concatenate([y - y.mean() for _, y, _ in known]), .01)
            independent_oof.append(z(x @ beta))
            np.testing.assert_allclose(rows[day].score, independent_oof[-1])
        target = np.concatenate([samples[day][1] for day in (130, 160)])
        historical = np.concatenate(independent_oof)
        expected = max(0., np.cov(historical, target, ddof=0)[0, 1] / np.var(historical))
        hindsight = max(0., np.cov(np.tile(z(x @ rows[190].beta), 2), target, ddof=0)[0, 1])
        self.assertGreater(abs(expected - hindsight), .04)
        self.assertEqual(rows[190].calibration_months, 2)
        self.assertAlmostEqual(rows[190].gamma, expected)
        for day in (130, 160, 190):
            np.testing.assert_array_equal(rows[day].score, changed[day].score)
            self.assertEqual(rows[day].gamma, changed[day].gamma)

    def test_60d_due_and_bonus_unlock_exclude_rows_from_both_fits(self):
        from research.v2 import phase25_cost_calibration as study

        days = [(date(2020, 1, 1) + timedelta(days=i)).isoformat() for i in range(330)]
        opens = np.full((len(days), 4), 10.)
        opened = np.ones_like(opens, dtype=bool)
        sellable = opened.copy()
        sellable[237, 0] = False
        opens[238, 0] = 750.
        tape = SimpleNamespace(days=days, codes=tuple("ABCD"), member=opened, opened=opened, buyable=opened,
                               sellable=sellable, star=(False,) * 4, marks=np.rint(100 * opens).astype(int),
                               panel={"open": opens}, terminal={}, session=days.index, transfer_credit={},
                               transfer_records={}, events={172: {0: [{"holder_cash": 0., "bonus": 1.,
                                                                       "div_listdate": days[237]}]}})
        labelled = tail_preserving_horizon_returns(tape, 170, 60)
        self.assertEqual(tuple(labelled.available_session), (238, 230, 230, 230))
        self.assertEqual(labelled.reason[0], "delayed_open")
        x = np.linspace(-1., 1., 4)[:, None]
        designs = {day: x for day in (70, 140, 169, 177, 198, 238, 239)}
        samples = {day: (x, .1*x[:, 0], np.full(len(x), day + 61)) for day in designs}
        # The short purge would pass day 198. Give the synthetic row an early
        # availability as well to test that the nominal bound is enforced independently.
        samples[198] = x, x[:, 0] * 300, np.full(len(x), 219)
        samples[177] = x, x[:, 0] * 100, np.full(len(x), 237)  # Exactly at the 60D deadline.
        samples[169] = x, labelled.returns, labelled.available_session
        removed = {day: value for day, value in samples.items() if day not in (177, 198)}
        removed[169] = x, np.where(np.arange(len(x)) == 0, np.nan, labelled.returns), labelled.available_session
        with patch.object(study, "MIN_TRAIN_MONTHS", 1):
            rows = study.causal_forecasts(designs, samples, .01, horizon=60)
            control = study.causal_forecasts(designs, removed, .01, horizon=60)
        self.assertEqual((rows[238].train_rows, rows[238].calibration_rows), (11, 7))
        np.testing.assert_array_equal(rows[238].beta, control[238].beta)
        self.assertEqual(rows[238].gamma, control[238].gamma)
        self.assertEqual((rows[239].train_rows, rows[239].calibration_rows), (16, 12))
        self.assertNotEqual(rows[239].gamma, control[239].gamma)
