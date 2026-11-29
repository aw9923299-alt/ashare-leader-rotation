"""Fail-closed Phase 13 replay, timing and evidence checks."""

import gzip
import io
import json
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.request import Request

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.research_service import phase13_archive
from research.pit.pit_backtest_engine import read_rows
from research.v2.phase13_abr import Announcement, abr_vetoes, announcement_returns, visible_panel
from research.v2.phase13_artifacts import MANIFEST, OUT, PRIOR, protection, read, write
from research.v2.phase13_study import ANN, DRAWS, Phase13Study, verify_draws
from research.v2.phase13_track_a import ETFMomentum, extreme_tail, select_defense, x3_weights
from scripts.fetch_phase13_earnings_dates import (
    API, BUDGET, DATES, FIELDS, INTERVAL, LIMIT, BudgetExceeded, EvidenceTransport, clean, coverage, fetch,
)
from scripts.run_phase5a_multi_shadow import forbid_http


class Phase13Tests(unittest.TestCase):
    def setUp(self):
        self.network = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.network["attempts"], 0))

    def test_ivol_tail_retains_buffer_and_missing(self):
        scores = np.array([np.nan, .01, .09, .02, .3, .03, .05])
        tail = frozenset(extreme_tail(scores, .15, highest=True))
        self.assertEqual(tail, {4})
        marks = [100] * 7
        rank = tuple(range(7))
        for fraction in (.10, .15):
            blocked = frozenset(extreme_tail(scores, fraction, highest=True))
            veto = {10: blocked}
            self.assertEqual(select_defense(rank, {4}, marks, 30_000, ((veto, False),), 10), (4, 0, 1))
            self.assertEqual(select_defense((4, 0, 1, 2), (), marks, 30_000, ((veto, False),), 10), (0, 1, 2))
            self.assertEqual(select_defense(rank, {4}, marks, 30_000, ((veto, True),), 10), (0, 1, 2))

    def test_signed_anchors_and_integrity(self):
        snapshot, errors = protection()
        self.assertFalse(errors)
        manifest = read(MANIFEST)
        self.assertEqual(manifest["before"], manifest["after"])
        self.assertEqual(snapshot, manifest["before"])
        self.assertEqual(manifest["protected_count"], 391)
        self.assertEqual(manifest["phase9a_source_count"], 11)
        self.assertTrue({PRIOR, "frontend/package-lock.json", "backend/openapi.json"} <= snapshot.keys())
        results = Phase13Study().anchors(("IS",))
        self.assertEqual(len(results), 20)
        self.assertTrue(any(r["clock"] == ANN and r["key"] == "E4M_ANN" for r in results))
        for row in results:
            self.assertEqual(row["daily_nav_and_cash_max_error_cents"], 0)
            self.assertEqual(row["archive_final_nav_error_cents"], 0)

    def test_open_session_volatility_and_temporal_prefix(self):
        opened = np.ones((400, 3), dtype=bool)
        opened[::3, 0] = False
        prices = np.arange(1200, dtype=float).reshape(400, 3) + 1.
        prices[~opened] = 9000.
        i = 377
        observed = prices[:i + 1, 0][opened[:i + 1, 0]][-61:]
        expected = (observed[1:] / observed[:-1] - 1).std(ddof=1) * np.sqrt(242)
        full, prefix = ETFMomentum(prices, opened), ETFMomentum(prices[:i + 1], opened[:i + 1])
        self.assertAlmostEqual(full.volatility(i, 0), expected, places=15)
        self.assertEqual(full.volatility(i, 0), prefix.volatility(i, 0))
        self.assertEqual(full.score(i, 0), prefix.score(i, 0))
        self.assertTrue(np.isnan(full.volatility(20, 0)))
        self.assertTrue(np.isnan(full.volatility(375, 0)))

    def test_sharpe_ranking_bond_and_invv_weight(self):
        momentum = SimpleNamespace(score=lambda i, c: (.40, .20, -.01, .02)[c],
                                   volatility=lambda i, c: (.90, .04, .20, .20)[c])
        self.assertEqual(x3_weights(momentum, 0, (0, 1), 3, "X3_SHARPE_MOM"), {1: .5, 0: .5})
        self.assertEqual(x3_weights(momentum, 0, (0, 1), 3, "X3_SHARPE_INVVOL"), {1: .75, 0: .25})
        self.assertEqual(x3_weights(momentum, 0, (1, 2), 3, "X3_SHARPE_INVVOL"), {1: .5, 3: .5})
        self.assertEqual(x3_weights(momentum, 0, (2,), 3, "X3_SHARPE_MOM"), {3: 1.})

    def abr_fixture(self, suspended=False):
        dates = [date(2020, 1, 1) + timedelta(days=d) for d in range(130)]
        days = [d.isoformat() for d in dates if d.weekday() < 5]
        prices = np.full((len(days), 1), 100.)
        prices[3:, 0] = 91.
        index = np.full(len(days), 100.)
        opened = np.ones_like(prices, dtype=bool)
        suspension = np.zeros_like(opened)
        if suspended:
            suspension[3:5, 0], opened[3:5, 0], prices[3:5, 0] = True, False, np.nan
        events = [dict(ts_code="A", end_date="2019-12-31", actual_date=days[3]),
                  dict(ts_code="A", end_date="2019-09-30", actual_date="", pre_date=days[2])]
        timeline, audit = announcement_returns(days, {"A": 0}, prices, index, opened, suspension, {}, events)
        return days, opened, timeline, audit

    def test_abr_ann_day_drop_does_not_leak(self):
        _, opened, events, audit = self.abr_fixture()
        ev, = events
        self.assertEqual((ev.first_session, ev.effective_session, ev.visible_session), (3, 3, 4))
        self.assertAlmostEqual(ev.abr, -.09)
        panel = visible_panel(opened.shape, events)
        self.assertTrue(np.isnan(panel[3, 0]))
        self.assertAlmostEqual(panel[4, 0], -.09)
        self.assertAlmostEqual(panel[63, 0], -.09)
        self.assertTrue(np.isnan(panel[64, 0]))
        self.assertEqual(audit["missing_actual_date"], 1)
        replacement = Announcement(0, "2020-03-31", "2020-04-24", 30, 30, 31, .1)
        panel = visible_panel(opened.shape, [replacement, ev])
        self.assertAlmostEqual(panel[30, 0], -.09)
        self.assertAlmostEqual(panel[31, 0], .1)
        self.assertAlmostEqual(panel[64, 0], .1)

    def test_abr_suspension_shifts_with_signed_missing_close_gate(self):
        days, _, events, audit = self.abr_fixture(suspended=True)
        self.assertEqual(audit["suspended_shift"], 1)
        self.assertEqual(audit["shifts"][0]["resumed_session"], days[5])
        self.assertEqual(audit["shifted_incomplete_return_window"], 1)
        self.assertEqual(events, [])

    def test_abr_only_negative_and_no_forced_buffer_exit(self):
        panel = np.array([[-.20, -.04, .01, .03, .02, np.nan]])
        market = SimpleNamespace(member=np.ones_like(panel, dtype=bool))
        rules = abr_vetoes(market, panel, [0])
        expected = {0}
        for map_, _ in rules.values():
            self.assertEqual(map_[0], expected)
        rank = tuple(range(6))
        self.assertEqual(select_defense(rank, {0}, [100] * 6, 30_000, (rules["ABR_VETO_NEW_5PCT"],), 0), (0, 1, 2))
        self.assertEqual(select_defense(rank, {0}, [100] * 6, 30_000, (rules["ABR_VETO_ALL_5PCT"],), 0), (1, 2, 3))

    def test_actual_date_deduplicates_before_freeze(self):
        base = dict(ts_code="000001.SZ", end_date="20260930", pre_date="20261022", ann_date=None, modify_date=None)
        dates = ("", "20260901", "20261031", "20261029", "20261121", "20261029", "20260230")
        rows, audit = clean([dict(base, actual_date=day) for day in dates], {"000001.SZ"})
        self.assertEqual(rows["000001.SZ", "2026-09-30"]["actual_date"], "2026-10-29")
        self.assertEqual(audit, dict(missing_or_invalid=3, duplicate_records=2,
                                     conflicting_actual_dates=1, after_freeze=1))
        self.assertEqual((len(DATES), DATES[0], DATES[-1]), (48, "20141231", "20260930"))

    def test_coverage_uses_signed_compact_calendar_and_quarter_membership(self):
        panel = {"dates": ["20150105", "20150331", "20150401"],
                 "codes": ["000001.SZ", "000002.SZ", "688001.SH"],
                 "is_csi300_pit": np.array([[True, False, True], [False, False, True], [False, True, True]])}
        measured = coverage(panel, ("20150331", "20150630"), {("000001.SZ", "2015-03-31"): {}})
        self.assertEqual((measured["coverage_pct"], measured["pit_stock_count"]), (50., 2))
        self.assertEqual(measured["by_quarter"]["2015-03-31"], {"expected": 1, "matched": 1})

    def test_transport_budget_cadence_and_redaction(self):
        tick = 0.

        def clock():
            return tick

        def pause(delay):
            nonlocal tick
            tick += delay

        def opener(request, *, timeout):
            return io.BytesIO(b'{"code":0,"token":"synthetic-test-secret","msg":"echo synthetic-test-secret"}')

        with tempfile.TemporaryDirectory() as path:
            raw = Path(path)
            transport = EvidenceTransport(raw, opener=opener, clock=clock, pause=pause)
            transport.page = DATES[0], 0
            params = dict(end_date=DATES[0], offset=0, limit=LIMIT)
            request = Request("https://fixture.invalid", data=json.dumps(
                dict(api_name=API, token="synthetic-test-secret", params=params)).encode())
            for _ in range(3):
                transport(request, timeout=1)
            self.assertEqual(transport.count, 3)
            receipts = [read(p) for p in sorted(raw.glob("*.receipt.json"))]
            self.assertTrue(all(r["interval_seconds"] >= INTERVAL for r in receipts[1:]))
            self.assertTrue(all(b"synthetic-test-secret" not in gzip.decompress(p.read_bytes())
                                for p in raw.glob("*.json.gz")))
            transport.count = BUDGET
            with self.assertRaises(BudgetExceeded):
                transport(request, timeout=1)

    def test_pagination_and_duplicate_page_fail_closed(self):
        period = DATES[0]
        row = dict.fromkeys(FIELDS)
        row["end_date"] = period
        with patch("scripts.fetch_phase13_earnings_dates.LIMIT", 3):
            page = [dict(row, ts_code=f"{j:06d}.SZ") for j in range(3)]
            transport = SimpleNamespace(fetch_page=lambda _, __, offset: (page if not offset else page[:1], offset),
                                        count=0, initial_count=0)
            rows, completed, offsets, error = fetch(transport, None, [period])
            self.assertEqual((len(rows), completed, offsets, error), (4, [period], [0, 3], None))
            transport.fetch_page = lambda _, __, offset: (page, offset)
            rows, completed, _, error = fetch(transport, None, [period])
            self.assertFalse(rows or completed)
            self.assertIn("重复", error)

    def test_stage1_cache_rereads_verified_page_without_dispatch(self):
        with tempfile.TemporaryDirectory() as path:
            raw = Path(path)
            period = DATES[0]
            params = dict(end_date=period, offset=0, limit=LIMIT)
            frame = {"code": 0, "data": {"fields": list(FIELDS), "items": [["000001.SZ", None, period, None, "20150201", None]]}}
            transport = EvidenceTransport(raw, opener=lambda request, timeout: io.BytesIO(json.dumps(frame).encode()))
            transport.page = period, 0
            request = Request("https://fixture.invalid", data=json.dumps(
                dict(api_name=API, token="synthetic-test-secret", params=params)).encode())
            transport(request, timeout=1)
            cache = EvidenceTransport(raw)
            rows, _ = cache.fetch_page(SimpleNamespace(configured=False), period, 0)
            self.assertEqual(rows[0]["actual_date"], "20150201")
            self.assertEqual(cache.count - cache.initial_count, 0)

    def test_paired_coverage_fails_if_a_locked_window_is_missing(self):
        selected = {"candidate": "base"}
        rows = [dict(key="candidate", window=w, metric=m, kind="draw", draw=j)
                for w in ("IS", "OOS") for m in ("calmar", "stock_hit_rate_20d_pct")
                for j in range(1, DRAWS + 1)]
        verify_draws(selected, rows)
        with self.assertRaises(AssertionError):
            verify_draws(selected, rows[:-1])
        with self.assertRaises(AssertionError):
            verify_draws(selected | {"uncovered": "base"}, rows)
        recorded = read_rows(OUT / "phase13_placebo_mc.csv")
        lock = read(OUT / "phase13_track_a_is_lock.json")
        verify_draws(lock["selected"], [r for r in recorded if r["track"] == "A"])
        other = read(OUT / "phase13_is_selection_lock.json")
        verify_draws(other["selected"], [r for r in recorded if r["track"] == "B"])

    def test_research_archive_optional_and_hash_bound(self):
        live = phase13_archive(SimpleNamespace(reports_dir=OUT.parent))
        self.assertEqual(live["paired_draws"], DRAWS)
        self.assertTrue(live["rows"])
        with tempfile.TemporaryDirectory() as path:
            directory = Path(path) / OUT.name
            settings = SimpleNamespace(reports_dir=directory.parent)
            self.assertIsNone(phase13_archive(settings))
            write(directory / "phase13_manifest.json", {"report_sha256": {"phase13_verdict.json": "bad"}})
            write(directory / "phase13_verdict.json", live)
            with self.assertLogs("backend.app.services.research_service", level="WARNING"):
                self.assertIsNone(phase13_archive(settings))


if __name__ == "__main__":
    unittest.main()
