"""Offline adversaries for the signed three-pillar stress experiment."""

from datetime import date, timedelta
import os
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

import numpy as np


def synthetic_market():
    calendar = [date(2020, 1, 3)+timedelta(days=i) for i in (0, 3, 4, 5, 6, 7)]
    days = [d.isoformat() for d in calendar]
    stock_open = np.full((len(days), 2), 1000, dtype=int)
    etf_open = np.full((len(days), 3), 1000, dtype=int)
    stock_close = stock_open.copy()
    stock_close[2, 0] = 100_000_000
    opens = (stock_open, etf_open)
    false_book = dict(events={}, transfer_credit={}, transfer_records={}, terminal={})
    stock = SimpleNamespace(codes=("000001.SZ", "000002.SZ"), **false_book)
    etf = SimpleNamespace(codes=("510050.SH", "511010.SH", "513100.SH"), events={})
    return SimpleNamespace(days=days, ordinals=[d.toordinal() for d in calendar], open_ticks=opens,
                           close_ticks=(stock_close, etf_open.copy()), stock=stock, etf=etf,
                           weeks=(1,), week=np.asarray([False, True, False, False, False, False]),
                           weak=np.asarray([False, True, False, False, False, False]),
                           year_start={2}, month_end={1}, member=np.ones_like(stock_open, dtype=bool),
                           lower=tuple(np.zeros_like(a) for a in opens), upper=tuple(np.zeros_like(a) for a in opens),
                           buyable=tuple(np.ones_like(a, dtype=bool) for a in opens),
                           sellable=tuple(np.ones_like(a, dtype=bool) for a in opens),
                           adv=tuple(np.full_like(a, 100_000_000) for a in opens))


class StressTests(TestCase):
    def test_adverse_opening_slippage_is_monotone_and_respects_ticks_and_limits(self):
        from research.v2.three_pillar_v3_stress import STRESSES, stress_price

        base, seven, fifteen, delayed = STRESSES.values()
        self.assertEqual([(s.stock_bp, s.etf_bp, s.delay) for s in STRESSES.values()],
                         [(2, 2, 0), (7, 7, 0), (7, 15, 0), (2, 2, 1)])
        for sell, points in ((False, (10002, 10007, 10015)), (True, (9998, 9993, 9985))):
            self.assertEqual(tuple(stress_price(10_000, None, sell=sell, bps=bps) for bps in
                                   (base.stock_bp, seven.stock_bp, fifteen.etf_bp)), points)
        self.assertEqual(stress_price(100, None, sell=False, bps=fifteen.etf_bp), 101)
        self.assertEqual(stress_price(100, None, sell=True, bps=delayed.etf_bp), 99)
        self.assertEqual(stress_price(10_000, 10_009, sell=False, bps=15), 10_009)
        self.assertEqual(stress_price(10_000, 9_991, sell=True, bps=15), 9_991)

    def test_t2_uses_original_signal_and_executes_one_session_later(self):
        from research.v2.phase13_study import make_settings
        from research.v2.three_pillar_v3_stress import STRESSES, defense_book, macro_book
        from research.v2.unified_book import ANN, STOCK, ETF

        market = synthetic_market()
        settings = make_settings("E4M", ANN, 3)
        span = market.days[1], market.days[-1]
        def stock_etf_book(stress):
            return defense_book(market, span, 450_000, settings, {1: (0,), 2: (1,)}, {1: (0,)},
                                ("银行", "工业"), stress, weak_bond=True)
        def macro(stress):
            return macro_book(market, span, 450_000, settings, {1: {2: 1.}}, stress)

        early, late = (STRESSES[k] for k in ("S0_BASE_L3", "S3_DELAY_T2"))
        for factory, expected in ((stock_etf_book, {(STOCK, 0), (ETF, 1)}), (macro, {(ETF, 2)})):
            with self.subTest(factory=factory.__name__):
                books = factory(early), factory(late)
                for idx, book in zip((2, 3), books, strict=True):
                    self.assertEqual(book["fills"][0]["day"], market.days[idx])
                    self.assertEqual({(f["sleeve"], f["code"]) for f in book["fills"]
                                      if f["day"] == market.days[idx] and not f["sell"]}, expected)

    def test_s0_matches_signed_summaries_and_reconstructed_nav_to_the_cent(self):
        from scripts.run_three_pillar_v3_stress import run_signed_s0

        source = os.environ.get("THREE_PILLAR_SIGNED_SOURCE")
        if not source:
            self.skipTest("Set THREE_PILLAR_SIGNED_SOURCE to the local signed input repository")
        _, _, books, audit = run_signed_s0(Path(source))
        self.assertEqual(len(books), 2)
        self.assertEqual(audit["daily_cent_matches"], 4)
        self.assertEqual(audit["signed_window_summary_matches"], 20)
