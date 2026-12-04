"""Regression checks for the audit's pre-registered decisions."""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest import TestCase

import numpy as np

from backend.app.services.phase19_offline import forbid_http
from research.lake.build import ETF5
from research.v2.phase14_books import BOND
from research.v2.phase20_satellite import blend_book
from research.v2.phase25a_zero_http_audit import (U4_MACRO, UMBRELLAS, bond_or_cash, calm_features, cash_book,
                                                 chandelier_hit, match_is_cash_weight, umbrella_rules,
                                                 wilder_atr)


class AuditTests(TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.audit["market_http_requests"], 0))

    def test_cash_fit_stops_at_is_and_matches_executed_volatility(self):
        days = [(date(2020, 9, 1)+timedelta(days=i)).isoformat() for i in range(280)]
        n = len(days)
        initial = 1_000_000
        book = cash_book(dict(first=0, end=n, nav=np.ones(n)), initial)
        track = .001 + .01 * np.cos(np.arange(n))
        core = dict(book, nav=np.round(book["initial"] * np.cumprod(1 + track)))
        mixed = blend_book(core, book, days, initial, core_weight=.68)
        span = (days[0], days[199])
        fit = match_is_cash_weight(core, mixed, days, span)
        self.assertEqual(fit["status"], "matched")
        self.assertAlmostEqual(fit["core_weight"], .68, places=6)
        self.assertAlmostEqual(fit["fitted_is_vol"], fit["target_is_vol"], places=8)
        mixed["nav"][200:] *= .70
        core["nav"][200:] *= 1.80
        self.assertEqual(match_is_cash_weight(core, mixed, days, span), fit)

    def test_only_a_full_bond_fallback_moves_to_cash(self):
        codes = sorted(ETF5) + [BOND]
        n = 300
        prices = np.tile(np.linspace(115, 90, n)[:, None], (1, len(codes)))
        tape = SimpleNamespace(codes=codes, adjusted=prices, opened=np.ones_like(prices, dtype=bool))
        market = SimpleNamespace(etf=tape, weeks=[260, 265, 270])
        bond = codes.index(BOND)
        rules, macro = umbrella_rules(market, {260:(0,)}, {260:{bond:1.}, 270:{0:.5,bond:.5}}, 271)
        self.assertEqual(rules[UMBRELLAS[1]][0][260], (bond,))
        self.assertEqual(rules[UMBRELLAS[2]][0][260], (bond,))
        self.assertEqual(rules[UMBRELLAS[0]][1](260, .5, (0,)), (bond,))
        self.assertEqual(rules[UMBRELLAS[3]][1](260, .5, (0,)), ())
        self.assertEqual(rules[UMBRELLAS[4]][1](260, 1., (bond,)), ())
        self.assertEqual(macro, {260:{}, 270:{0:.5,bond:.5}})
        self.assertEqual(bond_or_cash((bond,), bond, np.nan), (bond,))
        self.assertEqual(bond_or_cash((bond,), bond, 0.), ())

    def test_anti_climax_and_atr_decisions_are_prefix_invariant(self):
        n = 300
        t = np.arange(n)
        series = 20 + .01*t + .2*np.sin(t)
        prices = np.column_stack([series, series * 2])
        prices[260, 1] *= 1.5
        fields = dict(close=prices.copy(), high=prices*1.01, low=prices*.99, adj_factor=np.ones_like(prices))
        opened = np.ones_like(prices, dtype=bool)
        market = SimpleNamespace(stock=SimpleNamespace(codes=("A","B"), panel=fields, opened=opened), member=opened,
                                 month_end=(260, 280))
        industries = ("a", "b")
        prefix = calm_features(market, industries, 261, filtered=True)
        full = calm_features(market, industries, n, filtered=True)
        control = calm_features(market, industries, n, filtered=False)
        self.assertIn(1, control[0][260])
        self.assertEqual(full[0][260], (0,))
        self.assertEqual(prefix[0][260], full[0][260])
        np.testing.assert_array_equal(prefix[3], full[3][:261])
        self.assertAlmostEqual(wilder_atr(np.full(14, 11.), np.full(14, 9.), np.full(14, 10.))[13], 2.)
        self.assertFalse(chandelier_hit(95., 100., 2.))
        self.assertTrue(chandelier_hit(94.99, 100., 2.))
