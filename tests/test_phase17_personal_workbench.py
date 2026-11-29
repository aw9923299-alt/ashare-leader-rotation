"""Phase 17 contracts, PIT scoring and wallet transaction acceptance."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
import json
import sqlite3
import unittest
from unittest.mock import patch
from uuid import uuid4

from backend.app.config import ROOT
from backend.app.main import create_app
from backend.app.phase17_schemas import TradePlanExecute
from backend.app.services import wallet_service
from research.pit.forward_session import CN
import test_phase16_wallet_diagnosis_and_wechat as signed

sha256 = signed.sha256

PREFIX = "/api/v1/workbench"
WRITE = {"X-Shadow-Ops": "1"}


class Phase17Contract(unittest.TestCase):
    def test_phase16_contract_is_strictly_additive(self):
        old = json.loads((ROOT / "backend/openapi_phase16.json").read_bytes())
        new = create_app().openapi()
        self.assertTrue(new["openapi"].startswith("3.1."))
        for name, path in old["paths"].items():
            self.assertEqual(new["paths"][name], path, name)
        for name, schema in old["components"]["schemas"].items():
            self.assertEqual(new["components"]["schemas"][name], schema, name)
        added = new["paths"].keys() - old["paths"].keys()
        self.assertEqual(added, {f"{PREFIX}/{path}" for path in (
            "overview", "positions", "positions/{symbol}/analysis", "positions/what-if", "positions/{symbol}/cost",
            "futures/snapshot", "recommendations", "plans", "plans/{plan_id}", "plans/{plan_id}/execute",
        )})
        self.assertEqual(sum(len(new["paths"][key]) for key in added), 11)
        for key in ("WhatIfRequest", "TradePlanCreate", "TradePlanUpdate", "TradePlanExecute",
                    "PatchPositionCostInput", "FuturesPositionInput", "FuturesSnapshotInput"):
            self.assertIs(new["components"]["schemas"][key]["additionalProperties"], False)


class Phase17Workbench(unittest.TestCase):
    def setUp(self):
        fixture = signed.WalletDiagnosisTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.client, self.app = fixture.client, fixture.app
        self.folder, self.save = fixture.folder, fixture.save

    def workbench(self, method, path, *, status=200, **kwargs):
        resp = self.client.request(method, PREFIX + path, **kwargs)
        self.assertEqual(resp.status_code, status, resp.text)
        return resp.json()

    def stock(self, cost=32, cash=10_000):
        self.save([dict(code="601398.SH", shares=100, avg_cost=cost)], cash=cash)

    def plan(self, **changes):
        payload = dict(asset_class="cn_equity", symbol="601398.SH", name="工商银行",
                       side="BUY", quantity=100, reference_price=10)
        return dict(payload, **changes)

    def futures(self):
        today = datetime.now(CN).date()
        pos = dict(symbol="IF2612.CFFEX", name="沪深 300 期货", exchange="CFFEX", lots=1, multiplier=300,
                   margin_rate_pct=12, avg_cost=3900, reference_price=4000,
                   expiry_date=(today + timedelta(days=12)).isoformat())
        return dict(day=today.isoformat(), equity_rmb=750_000, available_rmb=350_000,
                    positions=[dict(pos, direction="LONG"), dict(pos, direction="SHORT")])

    def test_none_pnl_and_in_place_cost_update(self):
        self.stock(cost=0)
        diagnosed = self.client.get("/api/v1/wallet/diagnosis").json()["items"][0]
        legacy = self.client.get("/api/v1/wallet/summary").json()["positions"][0]
        self.assertIsNone(legacy["unrealized_pnl_rmb"])
        self.assertIsNone(diagnosed["unrealized_pnl_rmb"])
        self.assertIsNone(diagnosed["unrealized_pnl_pct"])
        old = self.workbench("GET", "/positions")["items"][0]
        self.assertIsNone(old["unrealized_pnl_rmb"])
        self.assertIsNone(old["unrealized_pnl_pct"])
        self.workbench("PATCH", "/positions/601398.SH/cost", json={"avg_cost": 4.25}, headers=WRITE)
        new = self.workbench("GET", "/positions")["items"][0]
        self.assertEqual(new["avg_cost"], 4.25)
        self.assertIsNotNone(new["unrealized_pnl_rmb"])

    def test_write_guards_on_every_mutation_and_patch_preflight(self):
        plan_id = str(uuid4())
        writes = [
            ("PATCH", "/positions/601398.SH/cost", {"avg_cost": 1}),
            ("POST", "/futures/snapshot", self.futures()),
            ("POST", "/plans", self.plan()),
            ("PATCH", f"/plans/{plan_id}", {"status": "checked"}),
            ("POST", f"/plans/{plan_id}/execute", {"executed_price": 10}),
        ]
        settings = replace(self.app.state.settings, api_read_only=True)
        with patch.object(self.app.state, "settings", settings):
            for method, path, body in writes:
                with self.subTest(method=method, path=path):
                    self.assertEqual(self.client.request(method, PREFIX + path, headers=WRITE, json=body).status_code, 403)
        for method, path, body in writes:
            for headers in ({}, dict(WRITE, Origin="https://other.example"),
                            dict(WRITE, **{"Sec-Fetch-Site": "cross-site"})):
                self.workbench(method, path, json=body, headers=headers, status=403)
        self.assertFalse((self.folder / "wallet").exists())
        res = self.client.options(PREFIX + "/positions/601398.SH/cost", headers={
            "Origin": "http://localhost:5173", "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "x-shadow-ops,content-type",
        })
        self.assertEqual(res.status_code, 200)
        self.assertIn("PATCH", res.headers["access-control-allow-methods"])

    def test_pit_dimensions_portfolio_reference_and_recommendation_sizing(self):
        fallback = self.workbench("GET", "/recommendations")
        self.assertEqual(fallback["reference_equity_rmb"], 450_000)
        self.assertFalse(fallback["using_real_wallet"])
        self.stock()
        details = self.workbench("GET", "/positions/601398.SH/analysis")
        dims = details["dimensions"]
        self.assertEqual([row["key"] for row in dims], ["valuation", "dividend", "ivol", "trend", "liquidity"])
        for row in dims:
            self.assertIsNotNone(row["score"], row)
            self.assertEqual(row["portfolio_avg_score"], row["score"])
            self.assertGreaterEqual(row["universe_median_score"], 0)
        expected = sum(r["score"] * w for r, w in zip(dims, (25, 25, 20, 20, 10))) / 100
        self.assertAlmostEqual(details["position"]["quant_score"], expected, places=4)
        self.assertEqual(len(details["alternatives"]), 3)
        self.assertTrue(all(len(item["dimensions"]) == 5 for item in details["alternatives"]))
        data = self.workbench("GET", "/recommendations")
        self.assertTrue(data["using_real_wallet"])
        self.assertEqual(data["reference_equity_rmb"], self.workbench("GET", "/overview")["kpi"]["total_equity_rmb"])
        self.assertTrue(all(item["sizing"]["suggested_quantity"] % 100 == 0 for item in data["items"]))

    def test_what_if_rounds_down_and_does_not_write_in_read_only(self):
        self.stock()
        path = self.folder / "wallet/wallet_user.sqlite3"
        before = sha256(path)
        settings = replace(self.app.state.settings, api_read_only=True)
        with patch.object(self.app.state, "settings", settings):
            resp = self.client.post(PREFIX + "/positions/what-if", json={"symbol": "601398.SH", "target_quantity": 267})
        self.assertEqual(resp.status_code, 200, resp.text)
        result = resp.json()
        self.assertEqual((result["suggested_quantity"], result["suggested_plan_quantity"]), (200, 100))
        self.assertGreater(result["after_position_weight_pct"], result["before_position_weight_pct"])
        self.assertLess(result["estimated_cash_release_rmb"], 0)
        self.assertEqual(sha256(path), before)

    def test_futures_dual_direction_coverage_and_independent_scopes(self):
        self.assertEqual(self.workbench("GET", "/overview")["futures_adapter_mode"], "unconfigured")
        self.stock()
        payload = self.futures()
        self.workbench("POST", "/futures/snapshot", json=payload, headers=WRITE)
        none = self.workbench("GET", "/positions?scope=cn_equity")["items"]
        future = self.workbench("GET", "/positions?scope=cn_future")["items"]
        self.assertEqual({r["direction"] for r in future}, {"LONG", "SHORT"})
        self.assertEqual(len(none), 1)
        self.assertEqual({r["quote_source"] for r in future}, {"manual_reference"})
        self.assertEqual({r["action_advice"] for r in future}, {"ROLLOVER"})
        result = self.workbench("GET", "/positions/IF2612.CFFEX/analysis?direction=SHORT")
        self.assertEqual(result["position"]["unrealized_pnl_rmb"], -30_000)
        self.assertEqual([r["status"] for r in result["dimensions"][:4]], ["na"] * 4)
        overview = self.workbench("GET", "/overview?scope=cn_future")
        self.assertEqual(overview["futures_adapter_mode"], "manual_reference")
        self.assertEqual(overview["kpi"]["net_exposure_pct"], 0)
        self.assertEqual(overview["kpi"]["total_equity_rmb"], 750_000)
        detached = replace(self.app.state.settings, database=self.folder / "unavailable.sqlite3")
        with patch.object(self.app.state, "settings", detached):
            self.assertEqual(self.workbench("GET", "/overview?scope=cn_future"), overview)
        payload["positions"].append(payload["positions"][0])
        self.workbench("POST", "/futures/snapshot", json=payload, headers=WRITE, status=422)

    def test_equity_fill_is_atomic_cent_exact_and_non_repeatable(self):
        self.stock(cost=5)
        plan = self.workbench("POST", "/plans", json=self.plan(quantity=200), headers=WRITE, status=201)
        target = "/plans/" + plan["id"]
        self.workbench("PATCH", target, json={"status": "checked"}, headers=WRITE)
        self.workbench("POST", target + "/execute", json={"executed_price": 1000}, headers=WRITE, status=409)
        self.assertEqual(self.workbench("GET", "/plans")[0]["status"], "checked")
        filled = self.workbench("POST", target + "/execute", json={"executed_price": 11.1234}, headers=WRITE)
        self.assertEqual((filled["status"], filled["executed_quantity"]), ("executed", 200))
        self.workbench("POST", target + "/execute", json={"executed_price": 11.1234}, headers=WRITE, status=409)
        path = self.folder / "wallet/wallet_user.sqlite3"
        with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)) as db:
            day, cash = db.execute("SELECT * FROM snapshots ORDER BY day DESC LIMIT 1").fetchone()
            shares, cost = db.execute("SELECT shares,avg_cost FROM positions WHERE day=?", (day,)).fetchone()
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
        self.assertEqual(day, datetime.now(CN).date().isoformat())
        self.assertEqual(cash, 777532)
        self.assertEqual(shares, 300)
        self.assertAlmostEqual(cost, (500 + 200 * 11.1234) / 300)

    def test_fill_rolls_back_wallet_if_plan_state_update_fails(self):
        self.stock(cost=5)
        plan = self.workbench("POST", "/plans", json=self.plan(), headers=WRITE, status=201)
        settings = self.app.state.settings
        path = wallet_service.wallet_path(settings)
        with closing(wallet_service.wallet_connection(path, write=True)) as db, db:
            db.execute("""CREATE TRIGGER block_fill BEFORE UPDATE OF executed_price ON trade_plans
                          BEGIN SELECT RAISE(ABORT, 'blocked by fixture'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "blocked by fixture"):
            wallet_service.execute_trade_plan(settings, plan["id"], TradePlanExecute(executed_price=4))
        rows = self.workbench("GET", "/positions")
        self.assertEqual(rows["items"][0]["quantity"], 100)
        self.assertEqual(rows["kpi"]["stock_cash_rmb"], 10_000)
        self.assertEqual(self.workbench("GET", "/plans")[0]["status"], "pending")

    def test_futures_fill_updates_available_margin_and_keeps_opposite_direction(self):
        self.workbench("POST", "/futures/snapshot", json=self.futures(), headers=WRITE)
        plan = self.workbench("POST", "/plans", json=self.plan(asset_class="cn_future", symbol="IF2612.CFFEX",
                             name="IF", side="CLOSE_SHORT", quantity=1, reference_price=4000), headers=WRITE, status=201)
        self.assertEqual(plan["estimated_cash_rmb"], 144_000)
        self.workbench("POST", f"/plans/{plan['id']}/execute", json={"executed_price": 4010}, headers=WRITE)
        result = self.workbench("GET", "/positions?scope=cn_future")
        self.assertEqual([r["direction"] for r in result["items"]], ["LONG"])
        self.assertEqual(result["kpi"]["futures_available_rmb"], 491_000)
        self.assertEqual(result["kpi"]["futures_equity_rmb"], 747_000)


if __name__ == "__main__":
    unittest.main()
