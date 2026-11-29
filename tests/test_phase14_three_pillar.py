"""Phase 14 acceptance tests. Every case is guarded against outbound sockets."""

import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from shutil import copyfile
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.research_service import phase14_archive
from research.v2.audit import digest
from research.v2.phase13_artifacts import read, write
from research.v2.phase13_study import make_settings
from research.v2.phase13_track_a import ETFMomentum
from research.v2.phase14_artifacts import DATA, MANIFEST, OUT, ROOT
from research.v2.phase14_books import (GB, GNB, BOND, DECAY, GOLD, HYBRID, NASDAQ, HybridAccount,
                                      macro_replay, macro_schedule, macro_weights, select)
from research.v2.phase14_study import PRIMARY, Study, load_compiled
from research.v2.phase14_walkforward import DRAWS, FOLDS, select_in_train, splice
from research.v2.unified_book import ANN, ETF, Account
from scripts.reconcile_phase14_nasdaq_etf import reconcile, archived_rows, signed, INPUT_MANIFEST
from scripts.run_phase5a_multi_shadow import forbid_http


class Phase14Tests(unittest.TestCase):
    def setUp(self):
        self.network = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.network["attempts"], 0))

    def test_signed_protection_and_phase9b_read_only(self):
        manifest = read(MANIFEST)
        self.assertEqual(len(manifest["before"]), 404)
        self.assertEqual(manifest["before"], manifest["after"])
        self.assertEqual(manifest["phase9b_compiled_before"], manifest["phase9b_compiled_after"])
        expected = manifest["before"] | manifest["phase9b_compiled_before"]
        self.assertEqual({name: digest(ROOT / name) for name in expected}, expected)

    def test_split_exact_share_ledger_and_open_session_prefix(self):
        info, panel, actions = load_compiled()
        self.assertEqual(info["tushare_http_requests"], 0)
        self.assertEqual(info["raw_suspension_days"], ["20220113"])
        if info["nasdaq_status"] != "verified":
            self.assertNotIn(NASDAQ, actions)
            dates = [str(d).replace("-", "") for d in panel["dates"]]
            event = dict(type="split", ann_date="2022-01-04", record_date="2022-01-12", ex_date="2022-01-14",
                         suspend_dates=["2022-01-13"], ratio_numerator=5, ratio_denominator=1)
            cols, events, _ = reconcile(dates, archived_rows(read(signed.COMPILED / INPUT_MANIFEST)), event)
            from research.pit.etf_ledger import Tape
            calendars = [date.fromisoformat(d).isoformat() for d in dates]
            etf = Tape(calendars, (), None, {k: v[:, None] for k, v in cols.items()} | {"codes": [NASDAQ]}, {NASDAQ: events})
        else:
            self.assertEqual(info["raw_daily_rows"], 2886)
            self.assertAlmostEqual(float(info["split_audit"]["factor_difference_bp"]), 3.8)
            split = read(DATA / "verified_splits.json")["events"][0]
            self.assertEqual(digest(DATA / split["announcement_file"]), split["announcement_sha256"])
            from research.pit.etf_ledger import Tape
            calendars = [date.fromisoformat(str(d)).isoformat() for d in panel["dates"]]
            etf = Tape(calendars, (), None, panel, actions)
        c = etf.codes.index(NASDAQ)
        day = calendars.index("2022-01-14")
        self.assertFalse(etf.opened[day - 1, c])
        self.assertTrue(np.isnan(etf.adjusted[day - 1, c]))
        account = Account(PRIMARY * 100, make_settings("E4M", ANN, 3), detail=True)
        account.position(ETF, c).buy(day - 5, 300)
        stock = SimpleNamespace(events={}, transfer_credit={})
        market = SimpleNamespace(etf=etf, stock=stock)
        account.corporate_actions(market, day - 1)
        self.assertEqual(account.positions[ETF][c].shares, 300)
        account.corporate_actions(market, day)
        self.assertEqual(account.positions[ETF][c].shares, 1500)
        prefix = ETFMomentum(etf.adjusted[:day + 1], etf.opened[:day + 1])
        full = ETFMomentum(etf.adjusted, etf.opened)
        for getter in ("score", "volatility"):
            x, y = getattr(prefix, getter)(day, c), getattr(full, getter)(day, c)
            self.assertTrue(np.isfinite(x))
            self.assertEqual(x, y)

    def test_negative_macro_routes_to_bond_and_exact_trade_accounting(self):
        mock = SimpleNamespace(score=lambda i, c: -.01, volatility=lambda i, c: .3)
        codes = (GOLD, NASDAQ, BOND)
        for model in (*GNB, GB[1]):
            self.assertEqual(macro_weights(model, mock, 4, codes), {2: 1.})
        rising = SimpleNamespace(score=lambda i, c: .01 if c == 0 else -.01, volatility=lambda i, c: .3)
        self.assertEqual(macro_weights(GNB[2], rising, 4, codes), {0: .5, 2: .5})
        study = Study()
        span = "2022-01-04", "2022-04-29"
        for level in (3, 4):
            schedule = macro_schedule(study.market, GB[0], study.days.index(span[1]) + 1)
            book = macro_replay(study.market, span, PRIMARY, make_settings("E4M", ANN, level), GB[0], schedule)
            self.assertTrue(book["fills"])
            self.assertTrue(all(fill["sleeve"] == ETF for fill in book["fills"]))
            self.assertFalse(book["holdings"])
            self.assertEqual(book["gross"], sum(book["daily_gross"]))
            self.assertEqual(sum(book["pnl"].values()) + book["costs"].get("cash_interest_cents", 0),
                             int(book["nav"][-1]) - book["initial"])
            self.assertTrue(all(book["costs"].get(k, 0) == 0
                                for k in ("stamp_cents", "transfer_fee_cents", "dividend_tax_cents")))

    def test_hybrid_capital_attribution_and_retained_soft_decay(self):
        settings = make_settings("E4M", ANN, 3)
        acc = HybridAccount(PRIMARY * 100, settings, 1)
        acc.cash -= 27_000_000
        acc.rebalance([6_000_000, 21_000_000], PRIMARY * 100, 7_000_000)
        stock, etf = acc.sleeve_equity([6_000_000, 21_000_000])
        div = 7_000_000 + acc.dividend_cash
        self.assertEqual((stock, div, etf - div), (11_250_000, 11_250_000, 22_500_000))
        ranks = (0, 1, 2, 3, 4, 5)
        scores = dict(zip(ranks, (1., .99, .92, .75, .70, .1)))
        prices, industries = [100] * len(ranks), ("铝", "铝", "酒", "银行", "铝", "其他")
        picked = select(ranks, {4}, prices, 11_000, industries, DECAY, scores)
        self.assertEqual(picked, (4, 2, 0))
        self.assertEqual(select(ranks, {4}, prices, 11_000, industries, HYBRID), (4, 0, 1))

    def test_every_fold_locks_prefix_and_is_invariant_to_test_return_mutation(self):
        start = date(2016, 1, 4)
        end = date(2026, 11, 20)
        days = [(start + timedelta(days=i)).isoformat() for i in range((end - start).days + 1)]
        self.assertEqual(len(FOLDS), 6)
        for n, (train_end, test_start, _) in enumerate(FOLDS):
            self.assertLess(train_end, test_start)
            if n:
                self.assertEqual(train_end, FOLDS[n - 1][2])
            cut = days.index(test_start)
            series = np.resize(np.array([1.003, .998, 1.004]), len(days))
            calls = []

            def book(key, span):
                calls.append(span)
                stop = days.index(span[1]) + 1
                nav = 100_000 * np.cumprod(series[:stop])
                return dict(nav=nav, cash=np.zeros(stop), first=0, end=stop, initial=100_000, gross=25_000,
                            idle=None, pnl={})

            study = SimpleNamespace(book=book, macros=GB, days=days)
            first = select_in_train(study, train_end)
            series[cut:] = .70
            self.assertEqual(select_in_train(study, train_end), first)
            self.assertTrue(all(t[1] == train_end for t in calls))

    def test_stitch_has_continuous_equity_and_exact_switch_cost(self):
        def piece(start):
            return dict(first=start, end=start + 2, initial=10000, nav=np.array([10100, 10201]),
                        cash=np.zeros(2), daily_gross=np.zeros(2), etf_forecasts={}, industry_exposure=np.zeros((2, 0)))
        without = splice([piece(0), piece(2)], [0, 0], capital=100)
        with_fee = splice([piece(0), piece(2)], [0, .4], capital=100)
        self.assertEqual(with_fee["costs"]["blend_transfer_cost_cents"], 8)
        self.assertEqual(list(without["nav"][:2]), list(with_fee["nav"][:2]))
        self.assertLess(with_fee["nav"][-1], without["nav"][-1])

    def test_pairing_archive_covers_every_key_and_both_benchmarks(self):
        import csv
        with (OUT / "phase14_placebo_mc.csv").open(encoding="utf-8", newline="") as stream:
            rows = list(csv.DictReader(stream))
        selected = read(OUT / "phase14_study_status.json")["selected"]
        for key in selected:
            for window in (("WF_OOS",) if key.startswith("WF_") else ("IS", "OOS")):
                for base in ("E4M", "BLEND_E4M_XASSET_60_40"):
                    matching = [r for r in rows if (r["key"], r["window"], r["baseline"]) == (key, window, base)]
                    for metric in ("calmar", "max_dd_improvement_pp"):
                        draws = [int(r["draw"]) for r in matching if r["kind"] == "draw" and r["metric"] == metric]
                        self.assertEqual(sorted(draws), list(range(1, DRAWS + 1)))

    def test_phase14_archive_fails_closed(self):
        actual = phase14_archive(SimpleNamespace(reports_dir=OUT.parent))
        self.assertEqual(len(actual["folds"]), 18)
        with tempfile.TemporaryDirectory() as path:
            settings = SimpleNamespace(reports_dir=Path(path))
            self.assertIsNone(phase14_archive(settings))
            directory = settings.reports_dir / OUT.name
            write(directory / "phase14_archive.json", actual)
            for invalid_hashes in (None, {"phase14_archive.json": "wrong"}):
                write(directory / "phase14_manifest.json", {"report_sha256": invalid_hashes})
                self.assertIsNone(phase14_archive(settings))
            for name in ("phase14_archive.json", "phase14_pillar_summary.csv", "phase14_soft_defense_summary.csv",
                         "phase14_walkforward_folds.csv", "phase14_verdict.json", MANIFEST.name):
                copyfile(OUT / name, directory / name)
            (directory / "phase14_pillar_summary.csv").write_text("bad\n", encoding="utf-8")
            self.assertIsNone(phase14_archive(settings))


if __name__ == "__main__":
    unittest.main()
