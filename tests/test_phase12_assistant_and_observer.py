"""Offline integration checks for the Phase 12 book, action card, and API extensions."""
from contextlib import ExitStack, closing
from dataclasses import replace
from datetime import datetime
from datetime import date, timedelta
import json
from pathlib import Path
import shutil
import sqlite3
from statistics import median
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from fastapi.testclient import TestClient
import numpy as np

from backend.app.config import ROOT, Settings
from backend.app.db import read_snapshot
from backend.app.main import create_app
from backend.app.services.brief_service import china_now
from backend.app.services.research_service import phase12_blend_placebo
from backend.app.services.live_quote_service import LiveQuoteService, validate_url
from core.integrity import IntegrityError
from research.pit import forward_session as fs
from research.pit.pit_backtest_engine import read_rows
from research.v2 import phase12_indcap as indcap, phase12_observer as observer
from research.v2.phase12_accuracy import Evidence, prediction, score_prediction, summarize
from research.v2.audit import digest
from research.v2.inputs import Market
from research.v2.study import CAPITALS, SPANS, Study, phase6
from scripts.collect_xasset_sidecar import verify_session
from scripts.run_phase5a_multi_shadow import forbid_http
from scripts.run_phase12_observer import (
    BLEND_PLACEBO_CSV, BLEND_PLACEBO_STATUS, DRAWS, MANIFEST, METRICS, OUT, settings, verify_protection,
)


class Phase12Acceptance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with ExitStack() as stack:
            folder = Path(stack.enter_context(TemporaryDirectory()))
            db = folder / "shadow_v7a.sqlite3"
            shutil.copyfile(ROOT / "reports/phase7a_service_shadow/shadow_v7a.sqlite3", db)
            cls.config = replace(Settings.from_env(), database=db, shadow_dir=folder)
            cls.app = create_app(cls.config)
            cls.client = stack.enter_context(TestClient(cls.app, base_url="http://localhost"))
            cls.network = stack.enter_context(forbid_http())
            cls.addClassCleanup(stack.pop_all().close)

    def tearDown(self):
        self.assertEqual(self.network["attempts"], 0)
        self.app.dependency_overrides.pop(china_now, None)
        (self.config.shadow_dir / "next_open_order_ticket.csv").unlink(missing_ok=True)

    def get(self, route):
        response = self.client.get("/api/v1/" + route)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def brief_at(self, timestamp):
        self.app.dependency_overrides[china_now] = lambda: datetime.fromisoformat(timestamp).replace(tzinfo=fs.CN)
        return self.get("shadow/daily-brief?capital_rmb=450000")

    def test_action_card_clock_and_static_industry_concentration(self):
        # The signed source closes on Nov 24. Add confirmed empty trading-date
        # snapshots to this temporary database to exercise each clock branch.
        db = self.config.database
        with closing(sqlite3.connect(db)) as connection:
            row = connection.execute("SELECT * FROM sessions ORDER BY day DESC LIMIT 1").fetchone()
            self.assertEqual(row[0], "2026-11-24")
            with connection:
                for day in ("2026-11-25", "2026-11-26"):
                    connection.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?,?)", (day, *row[1:]))
                    for table in ("daily", "holdings"):
                        columns = [item[1] for item in connection.execute(f"PRAGMA table_info({table})")][1:]
                        select = ",".join(columns)
                        connection.execute(f"INSERT INTO {table} SELECT ?,{select} FROM {table} WHERE day=?", (day, row[0]))
        try:
            brief = self.brief_at("2026-11-27T11:30:00")
            self.assertEqual(brief["action_level"], "SIGNAL_TONIGHT")
            self.assertIn("18:30", brief["headline"])
            self.assertEqual(len(brief["bullets"]), 4)
            self.assertEqual(brief["bullets"][1]["tone"], "warning")
            self.assertIn("铝占 2 只", brief["bullets"][1]["text"])
            self.assertEqual(brief["e4m_summary"]["concentrated_industries"][0]["count"], 2)
            self.assertEqual(self.brief_at("2026-11-26T19:00:00")["action_level"], "HOLD_STEADY")
            self.assertEqual(self.brief_at("2026-11-27T18:30:00")["action_level"], "DATA_PENDING")
            ticket = self.config.shadow_dir / "next_open_order_ticket.csv"
            ticket.write_text("account,as_of,opening_day,state\nE4M,2026-11-26,2026-11-27,PROXY_ORDER\n", encoding="utf-8")
            opening = self.brief_at("2026-11-27T09:10:00")
            self.assertEqual(opening["action_level"], "ACTION_REQUIRED")
            self.assertEqual(opening["pending_orders_count"], 1)
            self.assertIn("9:25", opening["headline"])
        finally:
            with closing(sqlite3.connect(db)) as connection, connection:
                for table in ("daily", "holdings", "sessions"):
                    connection.execute(f"DELETE FROM {table} WHERE day>'2026-11-24'")

    def test_forward_observer_isolated_and_degrades_without_quotes(self):
        before = digest(self.config.database)
        empty = self.get("observer/nav")
        self.assertEqual(empty["points"], [])
        self.assertIn("尚无", empty["status"])
        pending = self.get("observer/summary")
        self.assertEqual(pending["xasset_quotes_as_of"], "2026-11-20")
        status = observer.refresh(self.config.shadow_dir, database=self.config.database)
        self.assertEqual(status["market_http_requests"], 0)
        for capital in CAPITALS:
            data = self.get(f"observer/summary?capital_rmb={capital}")
            self.assertEqual(data["xasset_quotes_status"], "pending_sidecar_sync")
            self.assertEqual(data["flagship_stock_industry_count"], 2)
            defense, xasset, blend = data["lines"]
            self.assertEqual(defense["stock_industry_count"], 3)
            self.assertEqual(defense["status"], "observing")
            self.assertTrue(xasset["targets"])
            self.assertEqual(blend["status"], "pending_sidecar_sync")
            self.assertIsNone(blend["nav_cents"])
            self.assertEqual({point["route"] for point in self.get(f"observer/nav?capital_rmb={capital}")["points"]},
                             {"E4M_INDCAP1"})
        self.assertEqual(digest(self.config.database), before)
        self.assertTrue((self.config.shadow_dir / "observer_v12" / observer.DB_NAME).is_file())

    def test_historical_daily_invariants_and_aligned_unlimited_baseline(self):
        phase6.runtime()
        base = Market(ROOT)
        study = Study(base, ROOT)
        study.prepare(len(base.days))
        industries = indcap.industries_for(ROOT, base.stock.codes)
        for capital in CAPITALS:
            for key in ("DEF50", "E4M_ANN", "E4M_CONT"):
                with self.subTest(capital=capital, key=key):
                    book = indcap.replay(base, SPANS["W1"], capital, settings(key, 4), study.defense[True],
                                         study.attack[True] if key != "DEF50" else {}, industries,
                                         max_per_industry=1, trace=True)
                    self.assertEqual(book["max_same_industry_count"], 1)
                    assets = (sum(row["market_value_cents"] for row in positions) for positions in book["positions"])
                    np.testing.assert_array_equal(book["cash"] + book["receivables"] + np.fromiter(assets, dtype=np.int64),
                                                  book["nav"])
                    self.assertEqual(sum(book["pnl"].values()) + book["costs"]["cash_interest_cents"]
                                     - book["costs"]["dividend_tax_cents"], book["nav"][-1] - book["initial"])
        self.assertEqual(observer.verify_offline(ROOT)["daily_rows"], 438)

    def test_contract_and_signed_evidence(self):
        current = self.client.get("/openapi.json").json()
        prior = json.loads((ROOT / "backend/openapi_phase11.json").read_bytes())
        for route, operation in prior["paths"].items():
            self.assertEqual(current["paths"][route], operation)
        actual = verify_protection()
        self.assertEqual(sum(v is not None for v in actual["protected"].values()), 391)
        self.assertEqual(len(actual["phase9a_source"]), 11)
        self.assertEqual(actual["protected"]["backend/openapi.json"], digest(ROOT / "backend/openapi.json"))
        data = self.get("research/multialpha")["phase12_indcap_ablation"]
        self.assertEqual(len(data), 288)
        self.assertEqual({r["cap_mode"] for r in data}, {"UNCAP", "INDCAP1", "INDCAP2"})
        draws = read_rows(OUT / "phase12_indcap_placebo_mc.csv")
        self.assertEqual(sum(row["kind"] == "draw" for row in draws), 800)

    def test_full_blend_placebo_anchors_and_paired_distributions(self):
        status = json.loads((OUT / BLEND_PLACEBO_STATUS).read_bytes())
        self.assertEqual((status["locked_indcap"], status["market_http_requests"]), ("INDCAP2", 0))
        self.assertEqual(status["weights"], {"e4m": .6, "xasset": .4})
        for name, sha in status["sources_sha256"].items():
            self.assertEqual(digest(OUT / name), sha)
        rows = read_rows(OUT / BLEND_PLACEBO_CSV)
        self.assertEqual(len(rows), 6 * (DRAWS + 2 + len(METRICS)))
        archive = self.get("research/multialpha")["phase12_blend_placebo"]
        self.assertEqual((archive["capital_rmb"], archive["level"], archive["paired_paths_per_window"]),
                         (450000, 3, DRAWS))
        self.assertEqual([result["window"] for result in archive["windows"]], ["IS", "OOS"])
        anchors = {(r["window"], r["key"]): r for r in read_rows(OUT / "phase12_blend_summary.csv") if r["level"] == "3"}
        for result in archive["windows"]:
            window = result["window"]
            paths = {}
            calmar = {}
            for mode in ("UNCAP", "INDCAP2", "INDCAP_MINUS_BASE"):
                trials = [r for r in rows if (r["window"], r["cap_mode"]) == (window, mode)]
                actual, = [r for r in trials if r["kind"] == "actual"]
                mirror, = [r for r in trials if r["kind"] == "inverse_mean_matched"]
                draws = {int(r["draw"]): r for r in trials if r["kind"] == "draw"}
                self.assertEqual(set(draws), set(range(1, DRAWS + 1)))
                self.assertEqual(len({r["seed"] for r in draws.values()}), DRAWS)
                paths[mode] = {r["draw"]: r for r in draws.values()}
                if mode != "INDCAP_MINUS_BASE":
                    anchor = anchors[window, actual["key"]]
                    for field in ("first", "last", "sessions", "nav_cents", "rebalance_events",
                                  "transfer_gross_cents", "blend_transfer_cost_cents"):
                        self.assertEqual(actual[field], anchor[field])
                for metric in METRICS:
                    stats, = [r for r in trials if r["kind"] == "distribution" and r["metric"] == metric]
                    if metric == "calmar":
                        calmar[mode] = stats
                    observed = float(actual[metric])
                    values = [float(r[metric]) for r in draws.values()]
                    self.assertEqual(float(stats["actual"]), observed)
                    self.assertEqual(float(stats["inverse_mean_matched"]), float(mirror[metric]))
                    self.assertEqual(float(stats["permutation_median"]), median(values))
                    self.assertEqual(float(stats["p_upper"]), (1 + sum(x >= observed for x in values)) / (DRAWS + 1))
            for field, mode in (("base", "UNCAP"), ("indcap2", "INDCAP2")):
                self.assertEqual(result[field], dict(actual_calmar=float(calmar[mode]["actual"]),
                                                     permutation_median=float(calmar[mode]["permutation_median"])))
            self.assertEqual(result["paired_p_upper"], float(calmar["INDCAP_MINUS_BASE"]["p_upper"]))
            for draw, delta in paths["INDCAP_MINUS_BASE"].items():
                base, cap = paths["UNCAP"][draw], paths["INDCAP2"][draw]
                self.assertEqual(base["seed"], cap["seed"])
                self.assertEqual(cap["seed"], delta["seed"])
                for metric in METRICS:
                    self.assertEqual(float(delta[metric]), float(cap[metric]) - float(base[metric]))

    def test_blend_placebo_archive_absence_and_hash_mismatch(self):
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = replace(self.config, reports_dir=root)
            self.assertIsNone(phase12_blend_placebo(settings))
            folder = root / OUT.name
            folder.mkdir()
            (folder / MANIFEST.name).write_text("{}", encoding="utf-8")
            self.assertIsNone(phase12_blend_placebo(settings))
            for name in (MANIFEST.name, BLEND_PLACEBO_STATUS, BLEND_PLACEBO_CSV):
                shutil.copyfile(OUT / name, folder / name)
            artifact = folder / BLEND_PLACEBO_CSV
            with artifact.open("ab") as stream:
                stream.write(b"\n")
            with self.assertRaisesRegex(IntegrityError, BLEND_PLACEBO_CSV):
                phase12_blend_placebo(settings)

    def test_sidecar_verifies_reference_price_and_factor_consistently(self):
        code = "518880.SH"
        day, prior = "2026-11-23", "2026-11-20"
        bar = dict(ts_code=code, trade_date="20261123", open=5.0, high=5.5, low=4.9, close=5.1,
                   pre_close=5.0, amount=50, vol=100)
        factor = dict(ts_code=code, trade_date="20261123", adj_factor=1)
        tape = dict(fund_daily=[bar], fund_adj=[factor], fund_div=[])
        quote, event = verify_session(code, day, prior, [prior, day], tape, dict(close=5, adj_factor=1))
        self.assertEqual(quote["close"], 5.1)
        self.assertIsNone(event)
        factor["adj_factor"] = 1.25
        with self.assertRaisesRegex(ValueError, "复权变化"):
            verify_session(code, day, prior, [prior, day], tape, dict(close=5, adj_factor=1))

    def test_maturity_does_not_use_unavailable_sessions(self):
        days = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(23)]
        stock = 100 + np.arange(len(days))[:, None] * np.array([[2, 0, -2]])
        mask = np.ones_like(stock, dtype=bool)
        codes = ("600001.SH", "600002.SH", "600003.SH")
        tape = Evidence(days, codes, stock, mask, mask, (), np.empty((23, 0)),
                        np.empty((23, 0), dtype=bool), np.full(23, 100.), {})
        pick = prediction(days[0], "stock", code=codes[0])
        rank = prediction(days[0], "rank", scores=dict(zip(codes, (3., 2., 1.))))
        swap = prediction(days[0], "swap", code=codes[0], old_code=codes[2])
        poor_swap = prediction(days[0], "swap", code=codes[2], old_code=codes[0])
        pending = [score_prediction(tape, event, days[19]) for event in (pick, rank, swap)]
        self.assertTrue(all(r["status"] == "pending_maturity" for r in pending))
        self.assertTrue(all(r["return_20d_pct"] is None for r in pending))
        self.assertIsNotNone(pending[0]["return_5d_pct"])
        mature = [score_prediction(tape, event, days[20]) for event in (pick, rank, swap, poor_swap)]
        self.assertTrue(all(r["status"] == "matured" for r in mature))
        self.assertAlmostEqual(mature[1]["rank_ic"], 1.)
        self.assertAlmostEqual(mature[2]["swap_alpha_20d_pp"], 80.)
        self.assertAlmostEqual(mature[3]["swap_alpha_20d_pp"], -80.)
        totals = summarize(mature)
        self.assertEqual((totals["stock_hit_rate_5d_pct"], totals["stock_hit_rate_20d_pct"], totals["swap_win_rate_pct"]),
                         (100., 100., 50.))
        etf = summarize([dict(kind="etf5", day=days[0], month_excess_pp=1., month_index_excess_pp=-2.)])
        self.assertEqual((etf["etf_top1_hit_rate_pct"], etf["etf_top1_index_hit_rate_pct"], etf["etf_top1_index_excess_pp"]),
                         (100., 0., -2.))

    def test_mock_quote_tencent_gate_cache_and_read_only_estimate(self):
        db_sha = digest(self.config.database)
        now = datetime(2026, 11, 25, 9, 25, tzinfo=fs.CN)
        fields = ["0"] * 32
        fields[3], fields[4], fields[9], fields[19], fields[30] = "8.12", "8.01", "8.11", "8.13", "20261125092500"
        transport = Mock(return_value=('v_sh600015="' + "~".join(fields) + '";').encode())
        settings = replace(self.config, live_quotes_enabled=True)
        service = LiveQuoteService(settings, clock=lambda: now, timer=lambda: 10, transport=transport)
        with read_snapshot(self.config.database) as source:
            prior, = source.execute("SELECT nav_cents FROM daily WHERE account='E4M' AND capital=450000 ORDER BY day DESC LIMIT 1").fetchone()
            shares, market_value = source.execute("""SELECT shares,market_value_cents FROM holdings WHERE account='E4M'
                AND capital=450000 AND code='600015.SH' ORDER BY day DESC LIMIT 1""").fetchone()
        actual = service.snapshot(450000)
        self.assertEqual(actual["status"], "live", actual)
        self.assertEqual(actual["market_http_requests"], 0)
        self.assertEqual(actual["quotes"][0]["best_bid_rmb"], 8.11)
        self.assertAlmostEqual(actual["e4m_intraday"]["nav_rmb"], (prior - market_value)/100 + shares * 8.12)
        self.assertTrue(actual["e4m_intraday"]["is_intraday_estimate"])
        self.assertEqual(service.snapshot(450000), actual)
        transport.assert_called_once()
        now = datetime(2026, 11, 25, 12, tzinfo=fs.CN)
        self.assertEqual(service.snapshot(450000)["status"], "market_closed")
        transport.assert_called_once()
        disabled = LiveQuoteService(replace(settings, api_read_only=True), clock=lambda: now, transport=transport)
        self.assertEqual(disabled.snapshot(450000)["status"], "disabled")
        transport.assert_called_once()
        for url in ("https://127.0.0.1/q=sh600015", "https://qt.gtimg.cn@evil.invalid/q=sh600015",
                    "https://qt.gtimg.cn:444/q=sh600015", "https://qt.gtimg.cn/q=http://evil.invalid"):
            with self.assertRaises(ValueError):
                validate_url(url)
        self.assertEqual(digest(self.config.database), db_sha)
