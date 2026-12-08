import hashlib
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import date, timedelta
from io import StringIO
import json
from math import sqrt
import os
from pathlib import Path
from statistics import mean, stdev
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.config import ROOT, Settings
from backend.app.main import create_app
from backend.app.services import paper_portfolio_service as paper
from backend.app.services.paper_market import Bar, Market, Model, Signal, Target
from scripts.run_phase5a_multi_shadow import forbid_http
from scripts import sync_paper_portfolios


DAYS = [(date(2026, 11, 2) + timedelta(days=i)).isoformat() for i in range(28)]
A, B, C, D = "600001.SH", "600002.SH", "600003.SH", "600004.SH"
HEADERS = {"X-Shadow-Ops": "1"}
BASE = "/api/v1/paper"
SUITE = ("THREE_PILLAR_V3", "THREE_PILLAR_60_40", "E4M", "DEF50", "MACRO_GNB_SHARPE_INVVOL", "C3")
BOOTSTRAP = "/portfolios/bootstrap-default"


def target(code, weight):
    return Target(code, code, "stock", weight)


class PaperPortfolios(unittest.TestCase):
    def setUp(self):
        work = Path(self.enterContext(TemporaryDirectory()))
        self.settings = replace(Settings.from_env(), shadow_dir=work, database=work / "shadow_v7a.sqlite3",
                                frontend_dist=work / "dist", api_read_only=False)
        self.files = [self.settings.database, work / "observer_v15/observer_v15.sqlite3",
                      work / "wallet/wallet_user.sqlite3", ROOT / "engine.py", ROOT / "offline/engine.js"]
        for path in self.files[:3]:
            path.parent.mkdir(exist_ok=True)
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE protected(value)")
        self.before = self.hashes()
        self.client = self.enterContext(TestClient(create_app(self.settings), base_url="http://localhost"))
        readonly = create_app(replace(self.settings, api_read_only=True))
        self.readonly_client = self.enterContext(TestClient(readonly, base_url="http://localhost"))
        self.network = self.enterContext(forbid_http())
        self.market = Market(
            DAYS[:2],
            {key: Model(key, [Signal(DAYS[0], (target(A, .95),))], dict.fromkeys(DAYS, 100.0))
             for key in ("THREE_PILLAR_V3", "E4M")},
            {(day, code): Bar(1000, 1050, 1100, 900) for day in DAYS for code in (A, B, C, D)},
            {day: 100 + i for i, day in enumerate(DAYS)},
        )
        self.enterContext(patch.object(paper, "load_market", return_value=self.market))

    def hashes(self):
        return [hashlib.sha256(p.read_bytes()).hexdigest() for p in self.files]

    def tearDown(self):
        self.assertEqual(self.before, self.hashes())
        self.assertEqual(self.network["attempts"], 0)

    def call(self, method, path, body=None, status=200, client=None, headers=HEADERS):
        response = (client or self.client).request(method, BASE + path, json=body, headers=headers)
        self.assertEqual(response.status_code, status, response.text)
        return response.json()

    def create(self, key="THREE_PILLAR_V3", cents=15_000_000, **extra):
        return self.call("POST", "/portfolios", {"name": key, "model_key": key,
                         "initial_cash_cents": cents, **extra}, 201)["portfolio"]["id"]

    def test_sell_first_blockers_conservation_and_isolation(self):
        first = self.create()
        second = self.create("E4M", 100_000_000)
        self.call("POST", f"/portfolios/{first}/rebalance", {})
        self.market.days.extend(DAYS[2:4])
        self.market.models["THREE_PILLAR_V3"].signals.append(Signal(DAYS[2], (
            target(B, .8), target(C, .1), target(D, .001))))
        self.market.bars[DAYS[3], B] = Bar(1000, 1050, 1100, 900)
        self.market.bars[DAYS[3], C] = Bar(1100, 1100, 1100, 900)
        self.market.bars[DAYS[3], D] = Bar(1000, 1000, 1100, 900)
        self.market.models["THREE_PILLAR_V3"].signals[-1] = Signal(DAYS[2], (
            target(B, .8), target(C, .1), target(D, .001), target("600005.SH", .01)))
        self.market.bars[DAYS[3], "600005.SH"] = Bar(None, None, None, None)
        plan = self.call("POST", f"/portfolios/{first}/rebalance-preview", {})
        self.assertEqual([(leg["code"], leg["side"]) for leg in plan["diff_legs"] if leg["shares"]],
                         [(A, "SELL"), (B, "BUY")])
        self.assertEqual({block["reason"] for block in plan["blockers"]}, {"limit_up", "below_lot", "suspended"})
        result = self.call("POST", f"/portfolios/{first}/rebalance", {"preview_token": plan["preview_token"]})
        self.assertEqual(result["estimated_cash_after_cents"], plan["estimated_cash_after_cents"])
        all_fills = self.call("GET", f"/portfolios/{first}/fills")["items"]
        summary = self.call("GET", f"/portfolios/{first}/analytics")
        cash = 15_000_000 + sum((1 if f["side"] == "SELL" else -1) * f["gross_cents"] -
                                 f["commission_cents"] - f["stamp_cents"] - f["transfer_fee_cents"] for f in all_fills)
        self.assertGreaterEqual(cash, 0)
        self.assertEqual(summary["curve"][-1]["nav_cents"], cash + sum(p["market_value_cents"] for p in summary["positions"]))
        self.assertEqual(self.call("GET", f"/portfolios/{second}/fills")["items"], [])

    def test_override_sync_idempotency_and_stale_preview(self):
        uid = self.create(auto_rebalance=True)
        plan = self.call("POST", f"/portfolios/{uid}/rebalance-preview", {})
        self.call("POST", f"/portfolios/{uid}/rebalance", {"preview_token": plan["preview_token"],
                                                          "price_overrides": {A: 10.05}})
        self.call("POST", f"/portfolios/{uid}/rebalance", {"preview_token": plan["preview_token"]}, 409)
        self.market.days.extend(DAYS[2:5])
        self.market.models["THREE_PILLAR_V3"].signals.append(Signal(DAYS[2], (target(B, .8),)))
        self.call("POST", "/sync")
        first = self.call("GET", f"/portfolios/{uid}/analytics")
        self.assertEqual(self.call("POST", "/sync")["fills_written"], 0)
        self.assertEqual(first, self.call("GET", f"/portfolios/{uid}/analytics"))
        fills = self.call("GET", f"/portfolios/{uid}/fills")["items"]
        override = next(f for f in fills if f["reason"] == "manual_override")
        self.assertEqual(override["price_ticks"], 1005)
        self.assertNotEqual(first["tracking"]["extra_slippage_override_bp"], 0)

    def test_backfill_uses_signal_then_next_open_never_future_close(self):
        self.market.days.extend(DAYS[2:8])
        self.market.models["THREE_PILLAR_V3"].signals.extend((
            Signal(DAYS[3], (target(B, .8),)), Signal(DAYS[7], (target(C, .9),))))
        self.market.bars[DAYS[4], B] = Bar(1200, 1300, 1320, 1080)
        uid = self.create(start_mode="backfill", start_day=DAYS[0])
        fills = self.call("GET", f"/portfolios/{uid}/fills")["items"]
        self.assertEqual({(f["signal_day"], f["trade_day"]) for f in fills},
                         {(DAYS[0], DAYS[1]), (DAYS[3], DAYS[4])})
        self.assertEqual(next(f for f in fills if f["code"] == B)["price_ticks"], 1201)
        self.assertEqual(self.call("GET", f"/portfolios/{uid}/analytics")["curve"][-1]["day"], DAYS[7])

    def test_compare_alignment_csv_archive_and_cascading_delete(self):
        first = self.create()
        self.call("POST", f"/portfolios/{first}/rebalance", {})
        self.market.days.extend(DAYS[2:5])
        second = self.create("E4M")
        self.call("POST", "/sync")
        common = self.call("GET", f"/compare?ids={first},{second}&align=common")
        self.assertEqual(common["common_start_day"], DAYS[4])
        self.assertEqual([item["curve"][0]["nav_norm"] for item in common["items"]], [1, 1])
        inception = self.call("GET", f"/compare?ids={first},{second}&align=inception")
        self.assertEqual([item["curve"][0]["day"] for item in inception["items"]], [DAYS[1], DAYS[4]])
        export = self.client.get(f"{BASE}/portfolios/{first}/fills?format=csv")
        self.assertEqual(export.status_code, 200)
        self.assertIn("attachment", export.headers["content-disposition"])
        self.assertIn("signal_day", export.content.decode("utf-8-sig"))
        self.call("PATCH", f"/portfolios/{first}", {"status": "archived", "name": "归档测试"})
        self.assertEqual([p["id"] for p in self.call("GET", "/portfolios?status=archived")], [first])
        self.call("POST", f"/portfolios/{first}/rebalance-preview", {}, 409)
        self.call("PATCH", f"/portfolios/{first}", {"status": "active"})
        self.call("DELETE", f"/portfolios/{first}")
        self.call("GET", f"/portfolios/{first}/analytics", status=404)
        path = self.settings.shadow_dir / "paper/paper_portfolios.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            for table in ("paper_fills", "paper_positions", "paper_nav_daily", "paper_rebalances"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table} WHERE portfolio_id=?", (first,)).fetchone(), (0,))

    def test_late_sidecar_repairs_marks_then_resumes_at_original_open(self):
        uid = self.create(auto_rebalance=True)
        self.market.days.extend(DAYS[2:6])
        self.market.models["THREE_PILLAR_V3"].signals.append(Signal(DAYS[2], (target(B, .8),)))
        saved_bar = self.market.bars.pop((DAYS[3], B))
        self.assertEqual(self.call("POST", "/sync")["fills_written"], 0)
        self.assertEqual(self.call("GET", f"/portfolios/{uid}/analytics")["curve"][-1]["day"], DAYS[5])
        self.market.bars[DAYS[3], B] = saved_bar
        self.assertEqual(self.call("POST", "/sync")["fills_written"], 1)
        fill, = self.call("GET", f"/portfolios/{uid}/fills")["items"]
        self.assertEqual((fill["signal_day"], fill["trade_day"]), (DAYS[2], DAYS[3]))
        self.assertEqual(self.call("POST", "/sync")["fills_written"], 0)

    def test_sources_unavailable_are_reported_in_chinese(self):
        with patch.object(paper, "load_market", return_value=Market([], {}, {}, {})):
            catalog = self.call("GET", "/models")
        self.assertEqual(catalog["default_comparison_models"], list(SUITE))
        items = catalog["items"]
        self.assertEqual(len(items), 8)
        self.assertTrue(all(not m["available"] and "本地模型信号" in m["unavailable_reason"] for m in items))
        self.assertEqual({m["key"] for m in items if m["in_default_comparison"]}, set(SUITE))
        self.assertFalse(paper.paper_path(self.settings).exists())

    def provide_suite(self, keys=SUITE):
        self.market.days[:] = DAYS[:5]
        self.market.models.clear()
        for i, key in enumerate(keys):
            self.market.models[key] = Model(key, [Signal(DAYS[i % 3], (target(A, .8),))],
                                            dict.fromkeys(DAYS[:5], 100.0))

    def test_default_suite_bootstrap_and_compare(self):
        self.provide_suite()
        manual = self.create("E4M")
        first = self.call("POST", BOOTSTRAP)
        self.assertEqual(first["start_day"], DAYS[2])
        self.assertEqual((first["created_count"], first["existing_count"], first["skipped_count"]), (6, 0, 0))
        self.assertEqual(first["market_http_requests"], 0)
        self.assertEqual([item["model_key"] for item in first["items"]], list(SUITE))
        self.assertTrue(all(item["status"] == "created" for item in first["items"]))
        ids = [item["portfolio_id"] for item in first["items"]]
        second = self.call("POST", BOOTSTRAP, {"initial_cash_rmb": 100000, "start_mode": "latest"})
        self.assertEqual((second["created_count"], second["existing_count"], second["skipped_count"]), (0, 6, 0))
        self.assertEqual([item["portfolio_id"] for item in second["items"]], ids)
        portfolios = self.call("GET", "/portfolios")
        self.assertEqual({row["id"] for row in portfolios if row["is_default_suite"]}, set(ids))
        self.assertFalse(next(row for row in portfolios if row["id"] == manual)["is_default_suite"])
        compared = self.call("GET", "/compare?align=common&ids=" + ",".join(ids))
        self.assertEqual(compared["common_start_day"], DAYS[2])
        self.assertEqual(len(compared["items"]), 6)
        for uid, item in zip(ids, compared["items"], strict=True):
            self.assertEqual(item["portfolio"]["id"], uid)
            self.assertTrue(item["portfolio"]["is_default_suite"])
            self.assertEqual(item["portfolio"]["initial_cash_cents"], 45_000_000)
            self.assertEqual(item["curve"][0]["nav_norm"], 1)
            self.assertEqual(item["metrics"]["sessions"], 3)
        self.assertTrue(self.call("GET", f"/portfolios/{ids[0]}/analytics")["portfolio"]["is_default_suite"])

    def test_bootstrap_skips_unavailable_and_failed_replay_independently(self):
        shadow_keys = ["E4M", "DEF50", "C3"]
        self.provide_suite(shadow_keys)
        result = self.call("POST", BOOTSTRAP, {"start_mode": "latest", "initial_cash_rmb": 320000,
                                               "slippage_mode": "stress_7bp", "auto_rebalance": False})
        self.assertEqual((result["created_count"], result["skipped_count"]), (3, 3))
        for item in result["items"]:
            if item["model_key"] not in shadow_keys:
                self.assertEqual(item["status"], "skipped_unavailable")
                self.assertIn("本地", item["reason"])
                self.assertIsNone(item["portfolio_id"])
        for row in self.call("GET", "/portfolios"):
            self.assertEqual(row["initial_cash_cents"], 32_000_000)
            self.assertEqual(row["slippage_mode"], "stress_7bp")
            self.assertFalse(row["auto_rebalance"])
        self.provide_suite()
        self.market.models[SUITE[0]].signals.append(Signal(DAYS[2], (target("600099.SH", .8),)))
        backfilled = self.call("POST", BOOTSTRAP)
        self.assertEqual((backfilled["created_count"], backfilled["existing_count"], backfilled["skipped_count"]), (2, 3, 1))
        self.assertIn("缺少", backfilled["items"][0]["reason"])
        self.assertEqual(len(self.call("GET", "/portfolios")), 5)

    def test_legacy_get_is_read_only_and_bootstrap_migrates_in_place(self):
        self.provide_suite()
        legacy = self.create("E4M")
        path = paper.paper_path(self.settings)
        with closing(sqlite3.connect(path)) as db:
            db.execute("DROP INDEX IF EXISTS paper_default_suite_active")
            if any(col[1] == "is_default_suite" for col in db.execute("PRAGMA table_info(paper_portfolios)")):
                db.execute("ALTER TABLE paper_portfolios DROP COLUMN is_default_suite")
        before = hashlib.sha256(path.read_bytes()).digest()
        self.assertFalse(self.call("GET", "/portfolios")[0]["is_default_suite"])
        self.assertFalse(self.call("GET", f"/portfolios/{legacy}/analytics")["portfolio"]["is_default_suite"])
        self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), before)
        self.call("POST", BOOTSTRAP, {}, 403, self.readonly_client)
        self.call("POST", BOOTSTRAP, {}, 403, headers={})
        self.call("POST", BOOTSTRAP, {"initial_cash_rmb": 45.5}, 422)
        result = self.call("POST", BOOTSTRAP, {"start_day": DAYS[2]})
        old_default = result["items"][2]["portfolio_id"]
        self.call("PATCH", f"/portfolios/{old_default}", {"status": "archived"})
        replaced = self.call("POST", BOOTSTRAP)
        self.assertEqual(replaced["created_count"], 1)
        self.assertNotEqual(replaced["items"][2]["portfolio_id"], old_default)
        self.call("PATCH", f"/portfolios/{old_default}", {"status": "active"}, 409)
        self.assertFalse(self.call("GET", f"/portfolios/{legacy}/analytics")["portfolio"]["is_default_suite"])

    def test_bootstrap_cli_runs_locally_with_custom_capital(self):
        self.provide_suite()
        output = StringIO()
        with patch.object(sync_paper_portfolios, "Settings") as settings, patch("sys.stdout", output), patch(
                "sys.argv", ["sync_paper_portfolios", "--bootstrap-default", "--capital", "210000", "--start-mode", "latest"]):
            settings.from_env.return_value = self.settings
            sync_paper_portfolios.main()
        result = json.loads(output.getvalue())
        self.assertEqual(result["market_http_requests"], 0)
        self.assertEqual(result["sync"]["market_http_requests"], 0)
        self.assertEqual(result["created_count"], 6)
        self.assertTrue(all(p["initial_cash_cents"] == 21_000_000 for p in self.call("GET", "/portfolios")))

    def test_metrics_and_fifo(self):
        returns = [.01, -.02, .03, -.01] * 6
        benchmark_returns = [.002, -.005, .007, .001] * 6
        values, benchmark = [1_000_000], [100.0]
        for r, b in zip(returns, benchmark_returns):
            values.append(round(values[-1] * (1 + r)))
            benchmark.append(benchmark[-1] * (1 + b))
        curve = [dict(day=day, nav_cents=nav, benchmark_nav_norm=idx, turnover_cents=0)
                 for day, nav, idx in zip(DAYS, values, benchmark)]
        metrics = paper.performance(curve, values[0])
        actual = [b / a - 1 for a, b in zip(values, values[1:])]
        excess = [r - b for r, b in zip(actual, benchmark_returns)]
        self.assertAlmostEqual(metrics["cagr_pct"], 100 * ((values[-1] / values[0]) ** (365.25 / 24) - 1))
        self.assertAlmostEqual(metrics["max_drawdown_pct"], 100 * min(v / max(values[:i+1]) - 1 for i, v in enumerate(values)))
        self.assertAlmostEqual(metrics["sharpe"], sqrt(242) * mean(actual) / stdev(actual))
        self.assertAlmostEqual(metrics["sortino"], sqrt(242) * mean(actual) / sqrt(mean(min(0, r)**2 for r in actual)))
        self.assertAlmostEqual(metrics["information_ratio"], sqrt(242) * mean(excess) / stdev(excess))

        def fill(day, side, gross):
            return dict(code=A, name=A, trade_day=day, side=side, shares=100, gross_cents=gross,
                        commission_cents=500, stamp_cents=0, transfer_fee_cents=0)
        stats, _ = paper.fifo([fill(DAYS[0], "BUY", 10000), fill(DAYS[1], "BUY", 20000),
                              fill(DAYS[2], "SELL", 14000), fill(DAYS[3], "SELL", 20000)], [], DAYS)
        self.assertEqual(stats["closed_trades"], 2)
        self.assertEqual(stats["trade_win_rate_pct"], 50)
        self.assertEqual(stats["profit_loss_ratio"], 3)
        self.assertEqual(stats["avg_holding_days"], 2)

    def test_read_only_and_path_alias(self):
        payload = {"name": "test", "model_key": "E4M", "initial_cash_cents": 100_000}
        for method, path, body in (("POST", "/portfolios", payload), ("POST", "/sync", None),
                                   ("POST", "/portfolios/foo/rebalance", {}), ("DELETE", "/portfolios/foo", None)):
            self.call(method, path, body, 403, self.readonly_client, {})
        self.call("POST", "/portfolios", payload, 403, headers={"X-Shadow-Ops": "0"})
        path = self.settings.shadow_dir / "paper/paper_portfolios.sqlite3"
        self.assertFalse(path.exists())
        path.parent.mkdir()
        os.link(self.settings.database, path)
        self.call("POST", "/portfolios", payload, 503)


if __name__ == "__main__":
    unittest.main()
