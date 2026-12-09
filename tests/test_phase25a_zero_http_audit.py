"""Regression checks for the audit's pre-registered decisions."""

from collections import Counter
from contextlib import ExitStack
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import MagicMock, patch

import numpy as np

from backend.app.services.phase19_offline import forbid_http
from research.lake.build import ETF5
from research.v2.phase14_books import BOND
from research.v2.unified_book import Settings
from research.v2.phase20_satellite import blend_book
from research.v2.phase25a_zero_http_audit import (U4_MACRO, UMBRELLAS, bond_or_cash, calm_features, calm_replay, cash_book,
                                                 adjust_family, chandelier_hit, match_is_cash_weight, paired_effect,
                                                 require_permutation_resolution, umbrella_rules, wilder_atr)
from scripts import run_phase25a_audit_study as study


class AuditTests(TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.audit["market_http_requests"], 0))

    def test_holm_resolution_blocks_200_and_equality_but_accepts_680(self):
        for draws in (200, 679):
            with self.subTest(draws=draws):
                with self.assertRaisesRegex(ValueError, rf"m=34, n_perm={draws}.*alpha=0.05"):
                    paired_effect({}, {}, [], 25001, n_perm=draws, m=34, alpha=.05)
                rows = [dict(draws=draws, net={"p_upper": 1 / (draws + 1)}, calmar={"p_upper": None})
                        for _ in range(34)]
                with self.assertRaisesRegex(ValueError, rf"m=34, n_perm={draws}"):
                    adjust_family(rows, alpha=.05)
                self.assertNotIn("holm_p", rows[0]["net"])
        for draws in (680, 49_999):
            require_permutation_resolution(34, draws, alpha=.05)
        rows = [dict(draws=680, net={"p_upper": 1 / 681}, calmar={"p_upper": None}) for _ in range(34)]
        self.assertEqual(adjust_family(rows, alpha=.05)["tested"], {"net": 34, "calmar": 0})
        self.assertAlmostEqual(rows[0]["net"]["holm_p"], 34 / 681)

    def test_run_rejects_underpowered_families_before_inputs_or_output_changes(self):
        for controls, family_size, draws in ((study.B4_CONTROLS, 24, 200), (study.B4_CONTROLS, 24, 479),
                                             (("CORE_100",), 14, 200)):
            # With a smaller B4 family its check passes and the 14-way bond family must stop the run.
            with self.subTest(m=family_size, draws=draws), TemporaryDirectory() as tmp:
                out = Path(tmp)
                lock = out / "phase25a_is_lock.json"
                lock.write_bytes(b'{"protocol":{"prior":"retained"}}\n')
                with (patch.object(study, "B4_CONTROLS", controls),
                      patch.object(study, "protected_paths") as protected,
                      patch.object(study, "signed_inputs") as inputs,
                      patch.object(study, "evaluate") as evaluate):
                    with self.assertRaisesRegex(ValueError, rf"m={family_size}, n_perm={draws}.*alpha=0.05"):
                        study.run(out, out / "lake", False, self.audit, n_perm=draws)
                    protected.assert_not_called()
                    inputs.assert_not_called()
                    evaluate.assert_not_called()
                self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()},
                                 {lock.name: b'{"protocol":{"prior":"retained"}}\n'})

    def test_run_accepts_480_and_rejects_marker_or_receipt_before_any_read(self):
        with TemporaryDirectory() as tmp:
            out = Path(tmp)
            # Stop at the first signed-data reader. This is a boundary check without a signed data dependency.
            with (patch.object(study, "protected_paths", return_value={}),
                  patch.object(study, "signed_inputs", side_effect=LookupError("signed reader reached")) as inputs,
                  patch.object(study, "evaluate") as evaluate):
                with self.assertRaisesRegex(LookupError, "signed reader reached"):
                    study.run(out, out / "lake", False, self.audit, n_perm=480)
                inputs.assert_called_once_with(study.ROOT)
                evaluate.assert_not_called()
            self.assertEqual(list(out.iterdir()), [])
            for existing in (".oos_started", "phase25a_verdict.json"):
                with self.subTest(existing=existing):
                    archive = out / existing
                    archive.write_bytes(b"signed historical bytes\n")
                    with (patch.object(study, "signed_inputs") as inputs, patch.object(study, "evaluate") as evaluate):
                        with self.assertRaisesRegex(ValueError, "already opened"):
                            study.run(out, out / "lake", False, self.audit, n_perm=480)
                        inputs.assert_not_called()
                        evaluate.assert_not_called()
                    self.assertEqual({p.name: p.read_bytes() for p in out.iterdir()},
                                     {existing: b"signed historical bytes\n"})
                    archive.unlink()

    def test_final_holm_uses_locked_family_including_unavailable_contrasts(self):
        # Isolate the replay cost. Exercise evaluate's real contrast enumeration, pairing and final Holm wiring.
        draws, alpha = 480, .06
        sizes = {"B4": 24, "BOND_AND_MACRO": 14, "CALM": 6}
        fit = {pool: {str(capital): {name: {"status": "unmatched"} for name in study.BOOKS}
                      for capital in study.CAPITALS} for pool in study.POOLS}
        lock = dict(protocol=dict(family_sizes=sizes, paired_draws=draws, significance_alpha=alpha, calm={}),
                    b4={"hold_days": 5}, cash_controls=fit, e4m_v3=UMBRELLAS[0], macro_v3=study.MACRO)
        book = dict(first=0, end=0, nav=[], fills=[])
        e4m = dict.fromkeys(UMBRELLAS, book)
        macro = dict.fromkeys((study.MACRO, U4_MACRO), book)
        sources = {(name, cap): book for capital in study.CAPITALS
                   for cap in (capital, capital * 4 // 5) for name in study.BOOKS}
        with ExitStack() as stack:
            stack.enter_context(patch.object(study, "SIGNIFICANCE_ALPHA", alpha))
            fixtures = dict(load_calm_rules={}, baselines=sources, b4_sources=(None, [], []),
                            event_arrays=[], event_funnel={}, summary={}, replay=book, blend_book=book,
                            baseline_context=(None, Settings("C3"), {}, {}, {}, {}),
                            umbrella_rules={}, calm_features={}, umbrella_books=(e4m, macro),
                            calm_replay=book, replay_stock=book, blend=book, benchmark_books=dict.fromkeys(study.BOOKS, book),
                            calm_diagnostics={}, summarize_book={}, book_window=book)
            for name, value in fixtures.items():
                stack.enter_context(patch.object(study, name, return_value=value))

            def single_metric(*args, n_perm, m, alpha):
                return dict(draws=n_perm, net=dict(delta=1., p_upper=1 / (n_perm + 1)),
                            calmar=dict(delta=None, p_upper=None))

            paired = stack.enter_context(patch.object(study, "paired_effect", side_effect=single_metric))
            holm = stack.enter_context(patch.object(study, "adjust_family", wraps=adjust_family))
            result = study.evaluate(MagicMock(), {}, [], lock, {})
        self.assertEqual(Counter(call.kwargs["m"] for call in paired.call_args_list), {24: 16, 14: 14, 6: 6})
        self.assertTrue(all((call.kwargs["n_perm"], call.kwargs["alpha"]) == (draws, alpha)
                            for call in paired.call_args_list))
        self.assertCountEqual([call.kwargs for call in holm.call_args_list],
                              [dict(m=m, n_perm=draws, alpha=alpha) for m in sizes.values()])
        for family, m in sizes.items():
            rows = result["paired_oos"][family]
            self.assertEqual(len(rows), m)
            for row in rows:
                if row["net"]["p_upper"] is None:
                    self.assertNotIn("holm_p", row["net"])
                else:
                    self.assertAlmostEqual(row["net"]["holm_p"], m / 481)
                self.assertNotIn("holm_p", row["calmar"])
        self.assertEqual(result["multiple_testing"]["B4"]["tested"], {"net": 16, "calmar": 0})

    def test_batched_block_exchange_preserves_scalar_test(self):
        # 107 sessions include a partial block, and 680 draws cross a batch boundary.
        n, draws, seed = 107, 680, 25001
        days = [(date(2023, 1, 30) + timedelta(days=i)).isoformat() for i in range(n)]
        a = np.cos(np.arange(n)) / 100
        b = np.sin(np.arange(n)) / 110 + .0005
        books = [dict(first=0, end=n, initial=100_000, nav=100_000 * np.cumprod(1 + values)) for values in (a, b)]
        a, b = [book["nav"] / np.r_[book["initial"], book["nav"][:-1]] - 1 for book in books]

        def metrics(values):
            path = np.r_[1., np.cumprod(1 + values)]
            dd = min(path / np.maximum.accumulate(path) - 1)
            return np.array([path[-1] - 1, (path[-1] ** (365.25 / (n - 1)) - 1) / -dd])

        measured = metrics(b) - metrics(a)
        switches = np.random.default_rng(seed).integers(0, 2, size=(draws, 6), dtype=bool)
        null = [metrics(np.where(mask, a, b)) - metrics(np.where(mask, b, a))
                for row in switches for mask in (np.repeat(row, 20)[:n],)]
        expected = np.count_nonzero(null >= measured - 1e-12, axis=0)
        test = paired_effect(*books, days, seed, n_perm=draws, m=34)
        for j, metric in enumerate(("net", "calmar")):
            p = (1 + expected[j]) / (draws + 1)
            self.assertAlmostEqual(test[metric]["delta"], measured[j])
            self.assertEqual(test[metric]["exceedances"], expected[j])
            self.assertEqual(test[metric]["p_upper"], p)
            self.assertAlmostEqual(test[metric]["mc_se"], np.sqrt(draws * p * (1 - p)) / (draws + 1))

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

    def calm_fixture(self):
        days = ["2022-08-01", "2022-08-02", "2022-08-03"]
        stock_ticks = np.full((3, 6), 1000, dtype=int)
        etf_ticks = np.zeros((3, 0), dtype=int)
        flags = np.ones_like(stock_ticks, dtype=bool)
        stock = SimpleNamespace(codes=tuple("ABCDEF"), events={}, transfer_credit={}, transfer_records={}, terminal={})
        etf = SimpleNamespace(codes=(), events={})
        market = SimpleNamespace(days=days, ordinals=[date.fromisoformat(day).toordinal() for day in days],
                                 stock=stock, etf=etf, member=flags,
                                 open_ticks=(stock_ticks, etf_ticks), close_ticks=(stock_ticks, etf_ticks),
                                 upper=(stock_ticks * 2, etf_ticks), lower=(stock_ticks // 2, etf_ticks),
                                 buyable=(flags, etf_ticks), sellable=(flags, etf_ticks))
        features = ({0: (5, 0, 1, 2, 3, 4), 1: (0, 1, 2, 3, 4, 5)}, *(stock_ticks,) * 4)
        return (market, Settings("E4M"), None, None, tuple("abcdef"), None), (days[0], days[-1]), features

    def test_calm_keeps_existing_stock_ranked_sixth(self):
        context, span, features = self.calm_fixture()
        book = calm_replay(context, span, 450_000, features, filtered=False)
        self.assertIn(5, book["holdings"][-1])
        self.assertEqual(book["holdings"][-1], (0, 1, 5))

    def test_calm_rejects_parameters_that_drift_from_the_lock(self):
        context, span, features = self.calm_fixture()
        with self.assertRaisesRegex(ValueError, "retain.*lock"):
            calm_replay(context, span, 450_000, features, filtered=False, retain=5)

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
