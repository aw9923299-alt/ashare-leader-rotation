from unittest import TestCase

import numpy as np

from research.v2.phase26_std_turn import FEATURE, annual_log_difference, shuffle_groups, shuffled_designs, turnover_std


class TestTurnoverDispersion(TestCase):
    def test_appended_future_rows_leave_historical_feature_byte_identical(self):
        rates = np.arange(96, dtype=float).reshape(32, 3)
        opened = np.ones(rates.shape, dtype=bool)
        suspended = np.zeros_like(opened)
        opened[12:17, 1] = False
        suspended[12:17, 1] = True
        rates[11, 0] = np.nan
        rates[9:15, 2] = np.nan
        names = np.array([0, 1, 2])
        base, counts = turnover_std(rates, opened, suspended, 25, names)
        future_tail = np.full((40, 3), 10_000.)
        extended_rates = np.vstack((rates, future_tail))
        extended_rates[25:] = 80_000.
        future_opened = np.vstack((opened, np.ones(future_tail.shape, dtype=bool)))
        future_suspended = np.vstack((suspended, np.zeros(future_tail.shape, dtype=bool)))
        extended, after = turnover_std(extended_rates, future_opened, future_suspended, 25, names)
        self.assertEqual(base.tobytes(), extended.tobytes())
        self.assertEqual({k: v.tobytes() for k, v in counts.items()}, {k: v.tobytes() for k, v in after.items()})
        self.assertAlmostEqual(base[0], np.delete(rates[5:25, 0], 6).std(ddof=1))
        self.assertAlmostEqual(base[1], np.r_[rates[5:12, 1], rates[17:25, 1]].std(ddof=1))
        self.assertTrue(np.isnan(base[2]))
        self.assertEqual(counts["valid"].tolist(), [19, 15, 14])
        self.assertEqual(counts["suspended"].tolist(), [0, 5, 0])
        self.assertEqual(counts["missing_on_open"].tolist(), [1, 0, 6])

    def test_placebo_keeps_the_old_columns_and_neutral_positions_fixed(self):
        values = np.arange(101, dtype=float)
        feature = values.copy()
        feature[-1] = np.nan
        fields = {"ValueDiv_v2": values, "log_float_mv": values, "LOW_TURNOVER_20D": -values, FEATURE: feature}
        x = np.column_stack((np.tile(values[:, None], (1, 11)), np.nan_to_num(feature)))
        groups = shuffle_groups(fields)
        moved = shuffled_designs({40: x}, {40: groups}, np.random.default_rng(260121))[40]
        np.testing.assert_array_equal(moved[:, :-1], x[:, :-1])
        self.assertEqual(moved[-1, -1], x[-1, -1])
        self.assertFalse(np.array_equal(moved[:, -1], x[:, -1]))
        for group in groups:
            np.testing.assert_array_equal(np.sort(moved[group, -1]), np.sort(x[group, -1]))

    def test_growth_uses_aligned_daily_log_returns_and_starting_equity(self):
        a, b = np.array([100, 103, 105]), np.array([100, 108, 112])
        self.assertAlmostEqual(annual_log_difference(a, b), 121 * np.log(112 / 105))
