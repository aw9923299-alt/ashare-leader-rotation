"""Phase 22 offline behavior and signed local snapshot checks."""

from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json
import sqlite3

from fastapi.testclient import TestClient
import numpy as np

from backend.app.config import Settings
from backend.app.db import read_snapshot
from backend.app.main import create_app
from backend.app.services import market_service, workbench_service
from backend.app.services.extremes_radar_service import extremes_radar
from backend.app.services.overheat_lock_service import position_overheat_hint
from backend.app.services.phase19_offline import forbid_http
from backend.app.services.phase22_extremes_service import (
    CrossSection, SectorState, StockState, cross_section, enhance_hint, equity_extremes_hint,
    top_regime,
)
from backend.export_openapi import HISTORICAL_CONTRACTS, RADAR_ADDITIONS, SCAN_PATH, contents
from core.integrity import sha256_file


def synthetic_view(*, altered_future=False):
    codes = ("600001.SH", "600002.SH", "600003.SH", "600004.SH", "600005.SH", "688001.SH", "600006.SH")
    days = [(date(2026, 1, 1) + timedelta(days=k)).isoformat() for k in range(206)]
    sizes = (len(days), len(codes))
    close = np.full(sizes, 100.)
    close[-2, :5] = [85, 84, 99, 82, 81]
    stock = dict(codes=codes, corporate_actions={}, close=close, open=close.copy(),
                 high=close + 1, low=close - 1, pre_close=np.full(sizes, 100.),
                 is_open=np.ones(sizes, dtype=bool), adj_factor=np.ones(sizes),
                 vol=np.full(sizes, 100.), is_csi300_pit=np.ones(sizes, dtype=bool),
                 pe_ttm=np.tile([5, 40, 6, -5, 80, 6, 7.], (len(days), 1)),
                 dv_ttm=np.tile([9, 1, 6, 0, 0, 0, 3.], (len(days), 1)))
    stock["is_open"][-2, -1] = False
    if altered_future:
        close[-1] = 10_000
        stock["adj_factor"][-1] = .001
        stock["pe_ttm"][-1] = 1
        stock["is_csi300_pit"][-1] = False
    names = {symbol: (symbol, "有色" if col < 3 else "独立") for col, symbol in enumerate(codes)}
    etf = {"close": np.empty((len(days), 0)), "is_open": np.empty((len(days), 0), dtype=bool)}
    index = [{"close": 100}] * len(days)
    return market_service.MarketView((days, stock, names, (), etf, {}, {}, {}, index, []), [])


def top_stock(**fields):
    initial = StockState("示例", "有色", 110, 108, 113, 100, .02, 15, 1, .10, 75, 2., .10, 100, 95, 105)
    return replace(initial, **fields)


class Phase22Tests(TestCase):
    def setUp(self):
        self.live = Settings.from_env()
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.settings = replace(self.live, shadow_dir=folder, database=folder / "test_shadow.sqlite3",
                                api_read_only=True, live_quotes_enabled=False,
                                basic_auth_user="", basic_auth_password="")
        self.client = self.enterContext(TestClient(create_app(self.settings), base_url="http://localhost"))
        self.offline = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.offline["market_http_requests"], 0))

    def test_top_thresholds_priority_and_protection(self):
        crowded = SectorState(10, 0, 3, .02, 7, False)
        for fields, sector, expected in (
            (dict(open=111), crowded, "t1a_sector_climax"),
            (dict(open=111, volume_ratio=1.8), crowded, "t1b_weak_close"),
            (dict(close=107, open=106, high=120, low=100, volume_ratio=1.8), None, "t1b_weak_close"),
            (dict(close=107, open=107, high=107, low=107, volume_ratio=1.8), None, "t2_range_top"),
            ({}, None, "t1_climax"),
            (dict(volume_ratio=1.2), None, "t2_range_top"),
            (dict(volume_ratio=1.199), None, "none"),
            (dict(volume_ratio=1.49, ret60=.15, ma200=120), None, "t3_lowvol_trend_lock"),
            (dict(volume_ratio=1.5, ret60=.15, ma200=120), None, "t2_range_top"),
            (dict(volume_ratio=1.49, ret60=.15, ma20=95, ma200=100), None, "none"),
            (dict(volume_ratio=None), None, "none"),
        ):
            with self.subTest(expected=expected, fields=fields):
                self.assertEqual(top_regime(top_stock(**fields), sector), expected)

        view = synthetic_view()
        symbol = "600001.SH"
        view.stock["close"][-1, 0] = 125
        prior = position_overheat_hint(view, symbol, view.as_of)
        initial = extremes_radar(prior)
        self.assertEqual(initial.zone, "overheated")
        case = top_stock(volume_ratio=1.3, ret60=.18, ma200=120)
        enriched = enhance_hint(initial, case, CrossSection(1, {symbol: case}, {}, (), {}, {}), symbol)
        self.assertEqual(enriched.action_stance, "hold_trailing_ma10")
        self.assertEqual(enriched.ma10_trailing_price, prior.ma10_trailing_price)
        self.assertIn("切换 MA10 右侧移动保护", enriched.headline)
        self.assertNotEqual(initial.headline, enriched.headline)
        self.assertEqual(prior, position_overheat_hint(view, symbol, view.as_of))

    def test_b3_needs_both_recent_signals_and_same_day_reversal(self):
        bottom = top_stock(bias=-.08, rsi=32, pe=50)
        industry = bottom.industry
        cluster = SectorState(10, 3, 0, -.03, 0, True)
        reversal = SectorState(10, 1, 0, .015, 7, True)
        prior = ({"stock": bottom}, {industry: cluster})
        section = CrossSection(1, {"stock": bottom}, {industry: reversal}, (prior,), {}, {})
        self.assertEqual(section.bottom_tier("stock", bottom), "b3_sector_reversal")
        for bad in (({}, {industry: cluster}), ({"stock": bottom}, {})):
            self.assertEqual(replace(section, recent=(bad,)).bottom_tier("stock", bottom), "b1_fund_safe")
        self.assertEqual(replace(section, recent=()).bottom_tier("stock", bottom), "b1_fund_safe")
        self.assertEqual(section.bottom_tier("stock", replace(bottom, pe=50.0001)), "b0_raw_oversold")
        self.assertEqual(replace(section, value_ranks={"stock": 1}).bottom_tier("stock", bottom), "b4_double_click")

    def test_signed_prefix_market_data_caches_without_future(self):
        original, modified = synthetic_view(), synthetic_view(altered_future=True)
        cutoff = original.dates[-2]
        a, b = cross_section(original, cutoff), cross_section(modified, cutoff)
        self.assertIs(a, cross_section(original, cutoff))
        self.assertEqual(a, b)
        self.assertEqual(a.member_count, 6)
        self.assertEqual(len(a.stocks), 5)
        self.assertNotIn("688001.SH", a.stocks)
        self.assertNotIn("600006.SH", a.stocks)
        self.assertEqual(a.sectors["有色"].oversold, 2)
        stock = "600001.SH"
        hint = position_overheat_hint(original, stock, cutoff)
        self.assertEqual(equity_extremes_hint(original, stock, hint), equity_extremes_hint(modified, stock, hint))
        self.assertEqual(equity_extremes_hint(original, stock, hint).bottom_tier, "b4_double_click")
        self.assertAlmostEqual(a.stocks[stock].ret60, -.15)
        self.assertEqual(a.stocks[stock].volume_ratio, 1.)

    def test_scan_endpoint_keeps_personal_flags_out_of_market_cache(self):
        view = synthetic_view()
        view.as_of = view.dates[-2]
        with closing(sqlite3.connect(self.settings.database)) as db, db:
            db.executescript("""
                CREATE TABLE daily(day TEXT, nav_cents INT, account TEXT, capital INT);
                CREATE TABLE holdings(day TEXT, capital INT, account TEXT, code TEXT, shares INT,
                                      market_value_cents INT, asset TEXT);
                """)
            db.execute("INSERT INTO daily VALUES (?,100000,'E4M',450000)", (view.as_of,))
            db.execute("INSERT INTO holdings VALUES (?,450000,'E4M','600002.SH',100,100000,'stock')", (view.as_of,))
        wallet = self.settings.shadow_dir / "wallet/wallet_user.sqlite3"
        wallet.parent.mkdir()
        with closing(sqlite3.connect(wallet)) as db, db:
            db.executescript("CREATE TABLE snapshots(day TEXT); CREATE TABLE positions(day TEXT, code TEXT, shares INT);")
            db.executemany("INSERT INTO snapshots VALUES (?)", ((view.as_of,), (view.dates[-1],)))
            db.execute("INSERT INTO positions VALUES (?,'600001.SH',100)", (view.dates[-1],))
        before = {p: sha256_file(p) for p in (wallet, self.settings.database)}
        with patch.object(workbench_service, "market_view", return_value=view):
            response = self.client.get(SCAN_PATH)
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            self.assertEqual(result["market_http_requests"], 0)
            self.assertEqual(result["scanned_count"], 6)
            self.assertEqual(result["bottom_buckets"]["double_click"][0]["symbol"], "600001.SH")
            self.assertTrue(result["bottom_buckets"]["double_click"][0]["held_in_wallet"])
            self.assertTrue(result["bottom_buckets"]["resonance_watch"][0]["in_e4m_core"])
            self.assertEqual({r["symbol"] for r in result["bottom_buckets"]["high_risk_isolated"]},
                             {"600004.SH", "600005.SH"})
            self.assertEqual(before, {p: sha256_file(p) for p in before})
            self.assertFalse((self.settings.shadow_dir / "observer").exists())
            with patch.object(workbench_service.wallet, "wallet_path", return_value=wallet.with_suffix(".absent")):
                self.assertFalse(self.client.get(SCAN_PATH).json()["bottom_buckets"]["double_click"][0]["held_in_wallet"])

    def test_real_signed_2026_11_24_scan(self):
        source = self.live
        if not source.database.is_file() or not (market_service.PIT / "pit_panel_snapshot.npz").is_file():
            self.skipTest("optional locally signed PIT panel and forward ledger are absent")
        with read_snapshot(source.database) as db:
            latest = db.execute("SELECT MAX(day) FROM sessions").fetchone()[0]
        if latest != "2026-11-24":
            self.skipTest("local signed ledger has a different latest close")
        # Point the test app at the signed files with startup writers disabled.
        settings = replace(source, api_read_only=True, live_quotes_enabled=False,
                           basic_auth_user="", basic_auth_password="")
        wallet = workbench_service.wallet.wallet_path(settings)
        production = (settings.database, wallet, settings.shadow_dir / "observer_v15/observer_v15.sqlite3")
        before = {path: sha256_file(path) if path.is_file() else None for path in production}
        with patch.object(self.client.app.state, "settings", settings):
            response = self.client.get(SCAN_PATH)
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual((data["as_of"], data["pool"], data["scanned_count"], data["market_http_requests"]),
                         ("2026-11-24", "PIT300_ex688", 280, 0))
        buckets = {key: {item["symbol"]: item for item in rows} for key, rows in data["bottom_buckets"].items()}
        self.assertTrue({"000807.SZ", "002532.SZ"} <= buckets["double_click"].keys())
        self.assertIn("600111.SH", buckets["resonance_watch"])
        self.assertIsNone(buckets["high_risk_isolated"]["000002.SZ"]["pe_ttm"])
        self.assertGreater(buckets["high_risk_isolated"]["001280.SZ"]["pe_ttm"], 50)
        self.assertEqual(before, {path: sha256_file(path) if path.is_file() else None for path in production})

    def test_phase19_and_overheat_contracts_are_byte_compatible(self):
        artifacts = contents()
        for name, digest in HISTORICAL_CONTRACTS.items():
            self.assertEqual(sha256_file(market_service.ROOT / "backend" / name), digest)
        old = json.loads((market_service.ROOT / "backend/openapi_phase19.json").read_bytes())["components"]["schemas"]
        latest = self.client.get("/openapi.json").json()["components"]["schemas"]
        self.assertEqual(latest["OverheatLockHint"], old["OverheatLockHint"])
        amended = latest["ExtremesRadarHint"]
        self.assertEqual(amended["required"], old["ExtremesRadarHint"]["required"])
        self.assertEqual({k: v for k, v in amended["properties"].items() if k not in RADAR_ADDITIONS},
                         old["ExtremesRadarHint"]["properties"])
        self.assertEqual({path.name for path in artifacts},
                         {"openapi_phase23.json", "openapi_phase25.json", "api_contract_phase23.md"})
