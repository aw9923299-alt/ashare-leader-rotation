"""Offline coverage for the committed market cache and local warmup."""

import asyncio
import os
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch
from weakref import ref

import numpy as np

from backend.app.services import auto_refresh, market_service as market
from backend.app.services.overheat_lock_service import wilder_rsi
from backend.app.services.phase19_offline import forbid_http
from backend.app.services.phase22_extremes_service import stock_states


class MarketCacheTest(TestCase):
    def setUp(self):
        audit = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(audit["market_http_requests"], 0))
        root = Path(self.enterContext(TemporaryDirectory()))
        self.settings = SimpleNamespace(database=root / "ledger.sqlite3", shadow_dir=root)
        self.db = self.enterContext(closing(sqlite3.connect(self.settings.database)))
        self.db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE sessions(day TEXT PRIMARY KEY, packet_sha256 TEXT, parts TEXT);
            CREATE TABLE holdings(day TEXT, capital INTEGER, code TEXT, asset TEXT, account TEXT, shares INTEGER);
        """)

    def test_wal_touch_and_uncommitted_writes_keep_view_new_commit_rebuilds(self):
        self.db.execute("INSERT INTO sessions VALUES ('2026-11-20', 'freeze', '{}')")
        self.db.commit()
        packet = '{"calendar":{"sessions":["2026-11-20","2026-11-23"]}}'
        with (patch.object(market, "_view_entry", None),
              patch.object(market, "panels", return_value=(["2026-11-20"],)),
              patch.object(market, "MarketView", side_effect=lambda base, entries, sidecar: SimpleNamespace(entries=entries)) as build,
              patch.object(market.phase15, "quote_prefix", return_value={})):
            original = market.market_view(self.settings)
            wal = self.settings.database.with_name(self.settings.database.name + "-wal")
            info = wal.stat()
            os.utime(wal, ns=(info.st_atime_ns, info.st_mtime_ns - 1_000_000_000))
            self.assertIs(market.market_view(self.settings), original)
            self.db.execute("INSERT INTO sessions VALUES ('2026-11-23', 'next', ?)", (packet,))
            self.assertIs(market.market_view(self.settings), original)
            self.db.commit()
            admitted = market.market_view(self.settings)
            self.assertIsNot(admitted, original)
            self.assertEqual(admitted.entries[0][0], "2026-11-23")
            self.db.execute("UPDATE sessions SET packet_sha256='revised' WHERE day='2026-11-23'")
            self.db.commit()
            self.assertIsNot(market.market_view(self.settings), admitted)
            self.assertEqual(build.call_count, 3)

    def test_market_response_caches_match_uncached_calculations(self):
        view = market.MarketView.__new__(market.MarketView)
        view.dates = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(265)]
        view.as_of = view.dates[-1]
        view.fund_dates = view.dates
        view.codes, view.funds = ("600000.SH", "600001.SH"), ("510500.SH",)
        view.cols = {code: j for j, code in enumerate(view.codes)}
        view.fund_cols = {view.funds[0]: 0}
        view.names = {code: (code, "test") for code in (*view.codes, *view.funds)}
        offsets = np.arange(265, dtype=float)
        price = 100 + offsets / 15 + np.sin(offsets / 3)
        view.index = price.tolist()
        view.tr = [dict(date=day, tr_close=float(p)) for day, p in zip(view.dates, price)]
        prices = np.column_stack((price, price * 1.5 + np.cos(offsets)))
        view.stock = {key: prices for key in market.PRICE + market.BASIC + ("up_limit", "down_limit")}
        view.opened = view.member = np.ones_like(prices, dtype=bool)
        view.delisted = {}
        view.etf = dict(close=prices[:, :1], adj_factor=np.ones_like(prices[:, :1]))
        view.fund_opened = view.opened[:, :1]
        view.xmanifest = dict(etfs={}, eligible_etfs=view.funds)
        view.features = SimpleNamespace(adjusted=prices)
        view.ranks = lambda _: ({code: (j + 1, .7) for code, j in view.cols.items()}, {}, {})
        identity = ref(view)
        database = self.settings.database
        with patch.object(market, "market_view", return_value=view):
            for cache, retrieve, args in (
                (market.cached_radar, lambda: market.radar(self.settings), (identity,)),
                (market.cached_correlation, lambda: market.correlation(self.settings, 80, 450000),
                 (identity, database, 80, 450000)),
                (market.cached_universe, lambda: market.universe(self.settings, "all", "", "", 450000),
                 (identity, database, "all", "", "", 450000)),
            ):
                before = cache.cache_info()
                expected = cache.__wrapped__(*args)
                self.assertEqual(retrieve(), expected)
                self.assertEqual(retrieve(), expected)
                after = cache.cache_info()
                self.assertEqual((after.hits - before.hits, after.misses - before.misses), (1, 1))

    def test_wilder_prefix_preserves_dynamic_adjustment_and_suspensions(self):
        x = np.arange(240)
        close = (26 + x / 200 + np.cos(x))[:, None]
        factor = np.where(x < 205, 1., 1.2)[:, None]
        opened = x % 12 != 2
        px = dict.fromkeys(("pre_close", "open", "high", "low", "vol"), close)
        px.update(close=close, adj_factor=factor)
        view = SimpleNamespace(series=lambda _: (px, opened, 0), stock_name_at=lambda *_: ("test", "test"),
                               stock_valuation_at=lambda *_: (12., 3.))
        for i, row in stock_states(view, "test", 231, 239):
            values = (close[:i+1, 0] * factor[:i+1, 0])[opened[:i+1]]
            self.assertLess(abs(row.rsi - wilder_rsi(values.tolist())), 1e-12)
            self.assertLess(abs(row.ma200 - values[-200:].mean() / factor[i, 0]), 1e-12)


class WarmupTest(IsolatedAsyncioTestCase):
    async def test_local_lifespan_yields_while_warming_and_delays_first_refresh(self):
        audit = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(audit["market_http_requests"], 0))
        started, release = Event(), Event()
        self.addCleanup(release.set)
        polled = asyncio.Event()

        def warm(_):
            started.set()
            release.wait(timeout=5)

        async def poll():
            polled.set()

        settings = SimpleNamespace(api_read_only=False, database=Path(__file__))
        app = SimpleNamespace(state=SimpleNamespace(settings=settings))
        with (patch.dict(os.environ, PHASE11_AUTO_REFRESH="1"), patch.object(auto_refresh, "warm_market", warm),
              patch.object(auto_refresh, "run_refresh_loop", AsyncMock(side_effect=poll)) as runner):
            async with auto_refresh.lifespan(app):
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                runner.assert_not_called()
                release.set()
                await asyncio.wait_for(polled.wait(), timeout=2)
                runner.assert_awaited_once()
