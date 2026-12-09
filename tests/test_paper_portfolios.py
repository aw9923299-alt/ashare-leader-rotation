import hashlib
import sqlite3
from contextlib import closing, nullcontext
from dataclasses import replace
from datetime import date, timedelta
from io import StringIO
import json
from math import sqrt
import os
from pathlib import Path
from statistics import mean, stdev
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.app.config import ROOT, Settings
from backend.app.main import create_app
from backend.app.services import paper_portfolio_service as paper
from backend.app.services import paper_analytics, paper_market
from backend.app.services.market_service import MarketView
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
            membership={(day, code): True for day in DAYS for code in (A, B, C, D)},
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
        self.market.membership[DAYS[3], "600005.SH"] = True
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
        plan = self.call("POST", f"/portfolios/{uid}/rebalance-preview", {"price_overrides": {A: 10.05}})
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
        self.assertEqual(first["tracking"]["extra_slippage_override_bp"], 0)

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

    def test_late_sidecar_retries_only_on_a_new_session(self):
        uid = self.create(auto_rebalance=True)
        self.market.days.extend(DAYS[2:6])
        self.market.models["THREE_PILLAR_V3"].signals.append(Signal(DAYS[2], (target(B, .8),)))
        missing = {(day, B): self.market.bars.pop((day, B)) for day in DAYS[3:6]}
        self.assertEqual(self.call("POST", "/sync")["fills_written"], 0)
        self.assertEqual(self.call("GET", f"/portfolios/{uid}/analytics")["curve"][-1]["day"], DAYS[5])
        self.market.bars.update(missing)
        self.assertEqual(self.call("POST", "/sync")["fills_written"], 0)
        self.market.days.append(DAYS[6])
        self.assertEqual(self.call("POST", "/sync")["fills_written"], 1)
        fill, = self.call("GET", f"/portfolios/{uid}/fills")["items"]
        self.assertEqual((fill["signal_day"], fill["trade_day"]), (DAYS[2], DAYS[6]))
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

    def test_empty_portfolio_list_does_not_load_market(self):
        with patch.object(paper, "load_market", side_effect=AssertionError("empty list must not load market")):
            self.assertEqual(self.call("GET", "/portfolios?status=all"), [])
            with paper.connection(self.settings, write=True):
                pass
            self.assertEqual(self.call("GET", "/portfolios?status=active"), [])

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
        self.market.membership[DAYS[3], "600099.SH"] = True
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
            db.execute("PRAGMA user_version=0")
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

    def ledger(self, sql, *params):
        with paper.connection(self.settings) as db:
            return [tuple(row) for row in db.execute(sql, params)]

    def test_cash_dividend_locked_bonus_and_delist_settlement(self):
        uid = self.create(cents=1_000_000)
        path = f"/portfolios/{uid}"
        self.market.bars[DAYS[1], A] = Bar(1000, 1000, 1100, 900)
        self.call("POST", path + "/rebalance", {})
        before = self.call("GET", path + "/analytics")
        shares = before["positions"][0]["shares"]
        cash = before["portfolio"]["cash_cents"]
        original_cost = before["positions"][0]["avg_cost_cents"]
        self.market.events = {A: [
            {"day": DAYS[2], "kind": "ex", "cash_per_share": 1},
            {"day": DAYS[3], "kind": "ex", "shares_per_share": 1, "div_listdate": DAYS[5]},
        ]}
        self.market.delisted = {A: DAYS[5]}
        self.market.bars[DAYS[2], A] = Bar(900, 900, 990, 810)
        for day in DAYS[3:5]:
            self.market.bars[day, A] = Bar(450, 450, 495, 405)
        self.market.days.append(DAYS[2])
        self.call("POST", "/sync")
        after = self.call("GET", path + "/analytics")
        self.assertEqual(after["portfolio"]["cash_cents"], cash + 80 * shares)
        self.assertEqual(after["curve"][-1]["nav_cents"], before["curve"][-1]["nav_cents"] - 20 * shares)
        self.call("POST", "/sync")
        self.assertEqual(self.ledger("SELECT cash_delta_cents,tax_cents FROM paper_corporate_actions WHERE portfolio_id=?", uid),
                         [(80 * shares, 20 * shares)])
        self.market.days.append(DAYS[3])
        self.market.models["THREE_PILLAR_V3"].signals.append(Signal(DAYS[2], ()))
        self.call("POST", "/sync")
        bonus = self.call("GET", path + "/analytics")
        self.assertEqual(bonus["positions"][0]["shares"], shares * 2)
        self.assertLessEqual(abs(bonus["positions"][0]["avg_cost_cents"] * 2 - original_cost), 1)
        self.assertEqual(bonus["positions"][0]["avg_cost_rmb"], after["positions"][0]["avg_cost_rmb"] / 2)
        self.assertEqual(bonus["curve"][-1]["nav_cents"], after["curve"][-1]["nav_cents"])
        plan = self.call("POST", path + "/rebalance-preview", {})
        self.assertEqual(plan["diff_legs"][0]["shares"], shares)
        self.assertEqual([b["reason"] for b in plan["blockers"]], ["t1_locked"])
        self.market.days.extend(DAYS[4:6])
        self.call("POST", "/sync")
        settled = self.call("GET", path + "/analytics")
        fills = self.call("GET", path + "/fills")["items"]
        self.assertEqual((fills[0]["reason"], fills[0]["price_ticks"], fills[0]["shares"]),
                         ("delist_settlement", 450, 2 * shares))
        self.assertEqual(settled["positions"], [])
        self.assertEqual(settled["portfolio"]["cash_cents"], cash + 980 * shares)
        initial = fills[1]["gross_cents"] + paper.fee_total(fills[1])
        self.assertEqual(settled["top"][0]["realized_pnl_cents"], 980 * shares - initial)

    def test_retry_zero_and_partial_automatic_and_manual(self):
        for partial, automatic in ((False, True), (True, True), (True, False)):
            with self.subTest(partial=partial, automatic=automatic):
                self.market.days[:] = DAYS[:2]
                model = self.market.models["THREE_PILLAR_V3"]
                model.signals[:] = [Signal(DAYS[0], (target(A, .9),))]
                uid = self.create(auto_rebalance=automatic, execute_immediately=automatic)
                prefix = f"/portfolios/{uid}"
                if not automatic:
                    self.call("POST", prefix + "/rebalance", {})
                self.market.days.extend(DAYS[2:4])
                model.signals.append(Signal(DAYS[2], (target(B, .02 if partial else .9),)))
                self.market.bars[DAYS[3], A] = Bar(900, 900, 1100, 900)
                self.market.bars[DAYS[3], B] = Bar(1000 if partial else 1100, 1100, 1100, 900)
                if automatic:
                    self.call("POST", "/sync")
                else:
                    self.call("POST", prefix + "/rebalance", {})
                query = "SELECT status,trade_day FROM paper_rebalances WHERE portfolio_id=? AND signal_day=?"
                self.assertEqual(self.ledger(query, uid, DAYS[2]), [("partial" if partial else "pending_retry", DAYS[3])])
                self.market.days.append(DAYS[4])
                if automatic:
                    self.call("POST", "/sync")
                else:
                    plan = self.call("POST", prefix + "/rebalance-preview", {})
                    self.call("POST", prefix + "/rebalance", {"preview_token": plan["preview_token"]})
                self.assertEqual(self.ledger(query, uid, DAYS[2]), [("completed", DAYS[4])])
                self.assertFalse(self.call("GET", prefix + "/analytics")["portfolio"]["pending_rebalance"])

    def test_enable_auto_never_rewrites_manual_history(self):
        uid = self.create()
        prefix = f"/portfolios/{uid}"
        model = self.market.models["THREE_PILLAR_V3"]
        self.market.days.extend(DAYS[2:8])
        model.signals.extend(Signal(DAYS[i], (target(B, .8),)) for i in (2, 4))
        self.call("POST", "/sync")
        before = self.ledger("SELECT * FROM paper_nav_daily WHERE portfolio_id=? ORDER BY day", uid)
        self.call("PATCH", prefix, {"auto_rebalance": True})
        self.call("POST", "/sync")
        self.assertEqual(self.call("GET", prefix + "/fills")["items"], [])
        self.assertEqual(self.ledger("SELECT * FROM paper_nav_daily WHERE portfolio_id=? ORDER BY day", uid), before)
        self.assertEqual(self.ledger("SELECT auto_rebalance_since FROM paper_portfolios WHERE id=?", uid), [(DAYS[7],)])
        model.signals.append(Signal(DAYS[8], (target(C, .8),)))
        self.market.days.extend(DAYS[8:10])
        self.call("POST", "/sync")
        self.assertEqual([f["trade_day"] for f in self.call("GET", prefix + "/fills")["items"]], [DAYS[9]])

    def test_t1_and_zero_fill_confirmation_enforce_time_order(self):
        model = self.market.models["THREE_PILLAR_V3"]
        model.signals[:] = [Signal("2026-10-30", (target(A, .95),), opening=DAYS[1])]
        uid = self.create()
        prefix = f"/portfolios/{uid}"
        self.call("POST", prefix + "/rebalance", {})
        model.signals.append(Signal(DAYS[0], (), opening=DAYS[1]))
        plan = self.call("POST", prefix + "/rebalance-preview", {})
        self.assertEqual(plan["diff_legs"], [])
        self.assertEqual([b["reason"] for b in plan["blockers"]], ["t1_locked"])
        self.call("POST", prefix + "/rebalance", {"preview_token": plan["preview_token"]}, 409)
        other = self.create(cents=200_000)
        path = f"/portfolios/{other}"
        self.market.days.extend(DAYS[2:5])
        model.signals.extend([Signal(DAYS[2], ()), Signal(DAYS[3], ())])
        self.call("POST", path + "/rebalance", {})
        self.call("POST", path + "/rebalance-preview", {"trade_day": DAYS[3]}, 409)

    def test_pure_shadow_targets_ignore_retained_shares_and_reference_capital(self):
        shadow = paper_market.shadow
        ranked = [A, B, C, D, "600005.SH", "600006.SH"]
        states = [
            {"defense_due": True, "defense": ranked, "attack_due": True, "attack": [],
             "m200": {"attack_cap_pct": 50}},
            {"core_due": True, "core": ranked, "m200": {"attack_cap_pct": 50}},
        ]
        entries = [(DAYS[i], {}, state) for i, state in enumerate(states)]
        old = "600099.SH"
        official = {key: {450_000: {DAYS[0]: 100, DAYS[1]: 100}} for key in (shadow.C3, shadow.E4M)}
        with patch.object(shadow, "fills_for", return_value=[("stock", old, "buy", 100)]) as fills_for:
            models = paper_market.shadow_models(self.settings, entries, official, DAYS)
            fills_for.assert_not_called()
        signals = {key: model.latest for key, model in models.items()}
        self.assertEqual([t.code for t in signals[shadow.C3].targets], ranked[:5])
        self.assertNotIn(old, {t.code for t in signals[shadow.C3].targets})
        self.assertLessEqual(sum(t.weight for t in signals[shadow.C3].targets), 1)
        self.assertEqual([t.code for t in signals[shadow.E4M].targets], ranked[:3])
        self.assertLessEqual(sum(t.weight for t in signals[shadow.E4M].targets), .5)
        model = self.market.models["E4M"]
        model.signals[:] = [Signal(DAYS[0], (target(A, .5 / 3),))]
        model.official_by_capital = {2_000_000: {DAYS[1]: 200, DAYS[2]: 220}}
        self.market.bars[DAYS[1], A] = Bar(100000, 100000, 110000, 90000)
        small = self.create("E4M", 45_000_000)
        large = self.create("E4M", 200_000_000)
        self.call("POST", f"/portfolios/{small}/rebalance", {}, 409)
        self.call("POST", f"/portfolios/{large}/rebalance", {})
        self.market.days.append(DAYS[2])
        self.call("POST", "/sync")
        self.assertEqual(self.call("GET", f"/portfolios/{large}/analytics")["curve"][-1]["official_model_nav_norm"], 1.1)

    def test_defense_scope_and_provisional_marks_repair_without_trading(self):
        macro = "511010.SH"
        bond = Target(macro, macro, "etf", .4)
        model = self.market.models["THREE_PILLAR_V3"]
        model.signals[:] = [Signal(DAYS[0], (bond, target(A, .3)))]
        self.market.bars[DAYS[1], macro] = Bar(10000, 10000, 11000, 9000)
        uid = self.create(auto_rebalance=True, execute_immediately=True)
        self.assertTrue(self.call("GET", f"/portfolios/{uid}/analytics")["portfolio"]["weak_bond_active"])
        self.market.days.extend(DAYS[2:4])
        signal = Signal(DAYS[2], (bond, target(B, .3)))
        object.__setattr__(signal, "rebalance_scope", frozenset({"defense"}))
        model.signals.append(signal)
        self.market.bars[DAYS[2], macro] = Bar(20000, 20000, 22000, 18000)
        self.call("POST", "/sync")
        query = "SELECT nav_cents,is_provisional FROM paper_nav_daily WHERE portfolio_id=? AND day=?"
        before, = self.ledger(query, uid, DAYS[3])
        self.assertEqual(before[1], 1)
        self.market.bars[DAYS[3], macro] = Bar(21000, 21000, 23100, 18900)
        self.assertEqual(self.call("POST", "/sync")["fills_written"], 0)
        after, = self.ledger(query, uid, DAYS[3])
        self.assertEqual(after[1], 0)
        self.assertGreater(after[0], before[0])
        self.assertEqual(self.ledger("SELECT trade_day FROM paper_fills WHERE portfolio_id=? AND code=?", uid, macro), [(DAYS[1],)])

    def test_observer_ignores_warmup_weights_and_preserves_attack_on_strong_week(self):
        observer = paper_market.observer
        calendar = ["2026-10-30", "2026-11-02", "2026-11-06", "2026-11-09", "2026-11-27",
                    "2026-11-30", "2026-12-01", "2026-12-04", "2026-12-07"]
        days = [calendar[i] for i in (1, 2, 4, 5, 7)]
        sessions = [(day, {}, {}) for day in days]
        broad = "510300.SH"
        nav_rows = [(route, day, 450_000, 100) for route in observer.ROUTES for day in days]
        database = SimpleNamespace(execute=lambda query: nav_rows)

        def market_prefix(entries):
            prefix = [calendar[0], *(day for day, _ in entries)]
            return SimpleNamespace(days=prefix, weeks=list(range(len(prefix))), weak=[False] * len(prefix),
                                   stock=SimpleNamespace(codes=[A]), member=None, names={},
                                   etf=SimpleNamespace(codes=[broad], adjusted=None, opened=None))

        macro = [{"code": observer.GOLD, "name": "黄金", "weight_pct": 100}]
        with (patch.object(paper_market, "read_snapshot", return_value=nullcontext(database)),
              patch.object(observer, "journal_path"),
              patch.object(observer, "anchors", return_value={}),
              patch.object(observer, "quote_prefix", return_value=dict.fromkeys(days, {})),
              patch.object(observer, "signed_funds", return_value=(None, None, None, None)),
              patch.object(observer, "forward_market", side_effect=market_prefix),
              patch.object(observer, "xasset_tape", return_value=SimpleNamespace(etf=None, names={})),
              patch.object(observer, "stock_order", return_value=[0]),
              patch.object(observer, "OpenSessionMomentum", return_value=SimpleNamespace(rank=lambda *_: [0])),
              patch.object(observer, "current_targets", return_value=macro) as macro_targets):
            models = paper_market.observer_models(self.settings, sessions, calendar)
        self.assertEqual(macro_targets.call_count, 1)
        signals = {signal.day: signal for signal in models[observer.V3].signals}
        self.assertEqual({t.code for t in signals[days[1]].targets}, {A})
        self.assertEqual(signals[days[1]].rebalance_scope, {"defense"})
        self.assertEqual(signals[days[3]].rebalance_scope, {"attack", "macro"})
        self.assertEqual(signals[days[4]].rebalance_scope, {"defense"})
        self.assertEqual({t.code for t in signals[days[4]].targets}, {A, broad, observer.GOLD})

    def test_old_fill_constraint_migration_preserves_trades_and_supports_split_then_delist(self):
        etf = "510300.SH"
        model = self.market.models["E4M"]
        model.signals[:] = [Signal(DAYS[0], (Target(etf, etf, "etf", .5),))]
        self.market.bars[DAYS[1], etf] = Bar(2000, 2000, 2200, 1800)
        uid = self.create("E4M")
        path = f"/portfolios/{uid}"
        self.call("POST", path + "/rebalance", {})
        original, = self.call("GET", path + "/fills")["items"]
        with closing(sqlite3.connect(paper.paper_path(self.settings))) as db, db:
            definition, = db.execute("SELECT sql FROM sqlite_schema WHERE name='paper_fills'").fetchone()
            db.execute("ALTER TABLE paper_fills RENAME TO old_fills")
            db.execute(definition.replace(",'delist_settlement'", ""))
            db.execute("INSERT INTO paper_fills SELECT * FROM old_fills")
            db.execute("DROP TABLE old_fills")
            db.execute("ALTER TABLE paper_rebalances DROP COLUMN status")
            db.execute("ALTER TABLE paper_rebalances DROP COLUMN retry_codes")
            db.execute("ALTER TABLE paper_nav_daily DROP COLUMN is_provisional")
            db.execute("ALTER TABLE paper_portfolios DROP COLUMN auto_rebalance_since")
            db.execute("DROP TABLE paper_corporate_actions")
            db.execute("PRAGMA user_version=0")
        self.assertEqual(self.call("GET", path + "/fills")["items"], [original])
        self.market.days.append(DAYS[2])
        self.market.bars[DAYS[2], etf] = Bar(4000, 4000, 4400, 3600)
        self.market.events[etf] = [{"day": DAYS[2], "kind": "split", "ratio_numerator": 1, "ratio_denominator": 2}]
        self.call("POST", "/sync")
        split = self.call("GET", path + "/analytics")
        self.assertEqual(split["positions"][0]["shares"], original["shares"] // 2)
        self.assertEqual(split["curve"][0]["nav_cents"], split["curve"][1]["nav_cents"])
        self.market.delisted[etf] = DAYS[3]
        self.market.days.append(DAYS[3])
        self.assertEqual(self.call("POST", "/sync")["fills_written"], 1)
        self.assertEqual(self.call("GET", path + "/fills")["items"][1], original)
        self.assertEqual(self.ledger("PRAGMA foreign_key_check"), [])

    def test_first_open_attribution_and_fractional_budget_adv(self):
        model = self.market.models["THREE_PILLAR_V3"]
        self.market.days.extend(DAYS[2:5])
        uid = self.create(start_mode="backfill", start_day=DAYS[3], auto_rebalance=False)
        fill, = self.call("GET", f"/portfolios/{uid}/fills")["items"]
        self.assertEqual((fill["signal_day"], fill["trade_day"]), (DAYS[0], DAYS[3]))
        summary = self.call("GET", f"/portfolios/{uid}/analytics")
        self.assertAlmostEqual(summary["tracking"]["delay_missed_bp"], 0)
        trades = [dict(fill, slippage_cents=10000, standard_slippage_cents=fill["slippage_cents"])]
        tracking = paper.tracking(self.market, model, summary["portfolio"] | {"start_day": DAYS[3]},
                                  summary["curve"], trades)
        self.assertAlmostEqual(tracking["extra_slippage_override_bp"], 0)
        with patch.object(self.market, "adv_cap", return_value=50_000):
            cash, holdings = paper_analytics.fractional_orders(
                self.market, DAYS[3], Signal(DAYS[0], (target(A, 1),)), {}, 100_000, DAYS[2])
        self.assertGreaterEqual(cash, 0)
        self.assertLessEqual(holdings[A][0] * 1001, 50_000)
        cash, _ = paper_analytics.fractional_orders(
            self.market, DAYS[3], Signal(DAYS[0], (target(A, 1),)), {}, 100_000, DAYS[2])
        self.assertGreaterEqual(cash, 0)

    def test_override_requires_matching_preview_and_zero_difference_can_confirm(self):
        uid = self.create(cents=150_000)
        path = f"/portfolios/{uid}"
        plan = self.call("POST", path + "/rebalance-preview", {})
        self.call("POST", path + "/rebalance", {"preview_token": plan["preview_token"], "price_overrides": {A: 10.05}}, 409)
        overrides = {"price_overrides": {A: 9999}}
        self.market.bars[DAYS[1], A] = Bar(1000, 1050, None, 900)
        blocked = self.call("POST", path + "/rebalance-preview", overrides)
        self.assertEqual(blocked["diff_legs"], [])
        detail = self.call("POST", path + "/rebalance", overrides | {"preview_token": blocked["preview_token"]}, 409)
        self.assertEqual(detail["detail"]["blockers"][0]["reason"], "insufficient_cash")
        self.market.days.extend(DAYS[2:4])
        self.market.models["THREE_PILLAR_V3"].signals.append(Signal(DAYS[2], ()))
        zero = self.call("POST", path + "/rebalance-preview", {})
        self.assertEqual((zero["diff_legs"], zero["blockers"]), ([], []))
        self.call("POST", path + "/rebalance", {"preview_token": zero["preview_token"]})
        self.assertFalse(self.call("GET", path + "/analytics")["portfolio"]["pending_rebalance"])

    def test_sidecar_price_uses_etf_calendar(self):
        import numpy as np

        view = MarketView.__new__(MarketView)
        view.dates, view.fund_dates = DAYS[:1], DAYS[:2]
        view.cols, view.fund_cols, view.delisted = {}, {"511010.SH": 0}, {}
        view.etf = {"close": np.array([[10.0], [11.0]])}
        view.fund_opened = np.ones((2, 1), dtype=bool)
        self.assertEqual(view.price("511010.SH", 1), (11.0, DAYS[1]))

    def test_odd_lot_cannot_overdraw_and_fifo_survives_missing_calendar(self):
        held = {A: {"code": A, "name": A, "shares": 1, "avg_cost_cents": 100, "asset_class": "stock"}}
        self.market.bars[DAYS[1], A] = Bar(100, 100, 110, 90)
        plan = paper.plan_orders(self.market, DAYS[1], Signal(DAYS[0], ()), held, 0, "l3_2bp", {})
        self.assertEqual(plan["diff_legs"], [])
        self.assertEqual(plan["blockers"][0]["reason"], "insufficient_cash")
        uid = self.create(cents=150_000)
        path = f"/portfolios/{uid}"
        self.market.bars[DAYS[1], A] = Bar(1000, 1000, 1100, 900)
        self.call("POST", path + "/rebalance", {})
        self.market.days.extend(DAYS[2:4])
        self.market.models["THREE_PILLAR_V3"].signals.append(Signal(DAYS[2], ()))
        self.call("POST", path + "/rebalance", {})
        self.market.days.clear()
        result = self.call("GET", path + "/analytics")
        self.assertEqual(result["fifo"]["avg_holding_days"], 2)

    def test_sqlite_integrity_error_maps_to_conflict(self):
        with patch.object(paper, "insert_portfolio", side_effect=sqlite3.IntegrityError("constraint details")):
            result = self.call("POST", "/portfolios", {"name": "冲突", "model_key": "E4M", "initial_cash_cents": 100_000}, 409)
        self.assertNotIn("constraint details", result["message"])

    def deadband_client(self, trade=5000, drift=1.5):
        self.client.app.state.settings = replace(
            self.settings, paper_rebalance_min_trade_rmb=trade, paper_rebalance_min_drift_pct=drift)
        return self.client

    def deadband_small_legs(self, *, automatic=False):
        model = self.market.models["THREE_PILLAR_V3"]
        model.signals[:] = [Signal(DAYS[0], (target(A, .0031), target(B, .005)))]
        for day in (DAYS[1], DAYS[3]):
            self.market.bars[day, A] = Bar(674, 674, 740, 607)
            self.market.bars[day, B] = Bar(2021, 2021, 2223, 1819)
        uid = self.create(cents=45_000_000, auto_rebalance=automatic)
        path = f"/portfolios/{uid}"
        initial = self.call("POST", path + "/rebalance", {}, client=self.deadband_client())
        self.assertEqual(initial["estimated_cash_after_cents"], 44_661_797)
        self.assertEqual({leg["code"]: leg["shares"] for leg in initial["diff_legs"]}, {A: 200, B: 100})
        self.market.days.extend(DAYS[2:4])
        model.signals.append(Signal(DAYS[2], (target(A, .0017), target(B, .0095))))
        return path

    def test_deadband_zero_exact_and_skipped_legs_match_execute(self):
        path = self.deadband_small_legs()
        baseline = self.call("POST", path + "/rebalance-preview", {}, client=self.deadband_client(0, 0))
        self.assertEqual([(leg["code"], leg["side"], leg["shares"], leg["gross_cents"])
                          for leg in baseline["diff_legs"]], [(A, "SELL", 100, 67_300), (B, "BUY", 100, 202_200)])
        self.assertEqual((baseline["estimated_cash_after_cents"], baseline["total_fee_cents"],
                          baseline["total_slippage_cents"]), (44_525_860, 1037, 200))
        for trade, drift in ((5000, 0), (0, 1.5), (5000, 1.5)):
            with self.subTest(trade=trade, drift=drift), self.assertLogs(paper.__name__, "INFO") as audit:
                client = self.deadband_client(trade, drift)
                preview = self.call("POST", path + "/rebalance-preview", {}, client=client)
                self.assertEqual((preview["diff_legs"], preview["blockers"]), ([], []))
                self.assertEqual((preview["total_fee_cents"], preview["total_slippage_cents"]), (0, 0))
            self.assertTrue(any("estimated_gross_cents=67400" in row for row in audit.output))
            self.assertTrue(any("estimated_gross_cents=202100" in row for row in audit.output))
        self.call("POST", path + "/rebalance", {"preview_token": baseline["preview_token"]}, 409, client=client)
        result = self.call("POST", path + "/rebalance", {"preview_token": preview["preview_token"]}, client=client)
        self.assertEqual(result, preview)
        self.assertEqual(len(self.call("GET", path + "/fills")["items"]), 2)

    def test_deadband_threshold_equality_and_price_override(self):
        path = self.deadband_small_legs()
        boundary = self.call("POST", path + "/rebalance-preview", {}, client=self.deadband_client(674, 0))
        self.assertEqual([leg["code"] for leg in boundary["diff_legs"]], [A, B])
        client = self.deadband_client()
        override = {"price_overrides": {B: 20.21}}
        plan = self.call("POST", path + "/rebalance-preview", override, client=client)
        self.assertEqual([(leg["code"], leg["price_ticks"]) for leg in plan["diff_legs"]], [(B, 2021)])
        self.assertEqual(self.call("POST", path + "/rebalance",
                                   override | {"preview_token": plan["preview_token"]}, client=client), plan)
        self.assertTrue(any(fill["code"] == B and fill["reason"] == "manual_override"
                            for fill in self.call("GET", path + "/fills")["items"]))

    def test_deadband_automatic_sync_completes_skipped_signal(self):
        path = self.deadband_small_legs(automatic=True)
        client = self.deadband_client()
        synced = self.call("POST", "/sync", client=client)
        self.assertEqual((synced["fills_written"], synced["market_http_requests"]), (0, 0))
        self.assertEqual(len(self.call("GET", path + "/fills", client=client)["items"]), 2)
        self.call("POST", path + "/rebalance-preview", {}, 409, client=client)

    def test_deadband_preserves_small_stock_exit_and_replacement(self):
        path = self.deadband_small_legs()
        model = self.market.models["THREE_PILLAR_V3"]
        model.signals[-1] = Signal(DAYS[2], (target(B, .005), target(C, .003)))
        result = self.call("POST", path + "/rebalance", {}, client=self.deadband_client())
        self.assertFalse(result["weak_bond_active"])
        self.assertEqual([(leg["code"], leg["side"], leg["shares"]) for leg in result["diff_legs"]],
                         [(A, "SELL", 200), (C, "BUY", 100)])
        self.assertTrue(all(leg["gross_cents"] < 500_000 for leg in result["diff_legs"]))

    def test_deadband_leaves_weak_bond_switch_and_retry_exempt(self):
        attack, bond = "510050.SH", "511010.SH"
        model = self.market.models["THREE_PILLAR_V3"]
        model.signals[:] = [Signal(DAYS[0], (target(A, .005), Target(attack, attack, "etf", .003)))]
        for day in DAYS[1:5]:
            for code in (attack, bond):
                self.market.bars[day, code] = Bar(3000, 3000, 3300, 2700)
        client = self.deadband_client()
        path = f"/portfolios/{self.create(cents=45_000_000)}"
        built = self.call("POST", path + "/rebalance", {}, client=client)
        self.assertEqual({leg["code"] for leg in built["diff_legs"]}, {A, attack})
        self.market.days.extend(DAYS[2:4])
        self.market.bars[DAYS[3], A] = Bar(1000, 1000, 1100, 1000)
        model.signals.append(Signal(DAYS[2], (target(A, .003), Target(bond, bond, "etf", .003)), weak_bond=True))
        switched = self.call("POST", path + "/rebalance", {}, client=client)
        self.assertTrue(switched["weak_bond_active"])
        self.assertEqual([(leg["code"], leg["side"]) for leg in switched["diff_legs"]],
                         [(attack, "SELL"), (bond, "BUY")])
        self.assertIn((A, "limit_down"), {(block["code"], block["reason"]) for block in switched["blockers"]})
        self.market.days.append(DAYS[4])
        plan = self.call("POST", path + "/rebalance-preview", {}, client=client)
        self.assertEqual([(leg["code"], leg["side"], leg["shares"]) for leg in plan["diff_legs"]],
                         [(A, "SELL", 100)])
        self.assertEqual(self.call("POST", path + "/rebalance", {"preview_token": plan["preview_token"]},
                                   client=client), plan)

    def test_deadband_trim_cannot_starve_new_position(self):
        self.market.bars[DAYS[1], B] = Bar(500, 500, 550, 450)
        held = {A: {"code": A, "name": A, "shares": 1000, "avg_cost_cents": 1000, "asset_class": "stock"}}
        signal = Signal(DAYS[0], (target(A, .9), target(B, .07)))
        args = (self.market, DAYS[1], signal, held, 0, "l3_2bp", {})
        baseline = paper.plan_orders(*args)
        self.assertEqual([(leg["code"], leg["side"]) for leg in baseline["diff_legs"]],
                         [(A, "SELL"), (B, "BUY")])
        with self.assertLogs(paper.__name__, "INFO") as audit:
            enabled = paper.plan_orders(*args, min_trade_cents=500_000)
        self.assertEqual(enabled, baseline)
        self.assertIn("required_fill_funding", audit.output[0])

    def test_deadband_environment_defaults_and_invalid_values(self):
        vars_ = ("ASHARE_PAPER_MIN_REBALANCE_TRADE_RMB", "ASHARE_PAPER_MIN_REBALANCE_DRIFT_PCT")
        with patch.dict(os.environ):
            for name in vars_:
                os.environ.pop(name, None)
            settings = Settings.from_env()
            self.assertEqual((settings.paper_rebalance_min_trade_rmb, settings.paper_rebalance_min_drift_pct), (0, 0))
        with patch.dict(os.environ, dict(zip(vars_, ("5000", "1.5"), strict=True))):
            settings = Settings.from_env()
            self.assertEqual((settings.paper_rebalance_min_trade_rmb, settings.paper_rebalance_min_drift_pct), (5000, 1.5))
        for name in vars_:
            for value in ("-1", "inf", "nan", "invalid"):
                with self.subTest(name=name, value=value), patch.dict(os.environ, {name: value}):
                    with self.assertRaisesRegex(ValueError, name):
                        Settings.from_env()


if __name__ == "__main__":
    unittest.main()
