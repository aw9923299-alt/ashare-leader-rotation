"""Adversarial checks for the Phase 25 turnover controls."""

from types import SimpleNamespace
from unittest import TestCase


class TurnoverAttributionTests(TestCase):
    def test_uniform_35bp_treats_equal_advantages_the_same_at_5_and_100_yuan(self):
        from research.v2.phase25_turnover_attribution import choose_targets

        ranks = (0, 1, 2, 3, 4, 5, 6)
        prices = (5_000, 1_000, 1_000, 5_000, 5_000, 500, 10_000)
        held = {0: SimpleNamespace(shares=2_000), 5: SimpleNamespace(shares=20_000),
                6: SimpleNamespace(shares=1_000)}
        forecasts = {0: .005, 1: .0036, 2: .0036, 5: 0., 6: 0.}
        choices, swaps = choose_targets(ranks, held, prices, 10_000_000, "2026-01-05", "UNIFORM_35BP", forecasts)
        self.assertEqual(choices, (0, 1, 2))
        self.assertEqual([(r["old"], r["allowed"], r["cost"]) for r in swaps], [(5, True, .0035), (6, True, .0035)])
        choices, swaps = choose_targets(ranks, held, prices, 10_000_000, "2026-01-05", "ORIGINAL_COST", forecasts)
        self.assertEqual([(r["old"], r["allowed"]) for r in swaps], [(5, False), (6, True)])
        self.assertEqual(choices, (0, 5, 2))

    def test_max_one_keeps_two_of_three_incumbents_outside_top_five(self):
        from research.v2.phase25_turnover_attribution import choose_targets

        ranks = tuple(range(8))
        held = {c: SimpleNamespace(shares=2_000) for c in (5, 6, 7)}
        choices, swaps = choose_targets(ranks, held, (5_000,) * 8, 10_000_000, "2026-01-05", "MAX_1_SWAP", None)
        self.assertEqual(set(choices), {0, 5, 6})
        self.assertEqual(sum(r["allowed"] for r in swaps), 1)
        self.assertEqual([(r["old"], r["new"]) for r in swaps if r["allowed"]], [(7, 0)])
