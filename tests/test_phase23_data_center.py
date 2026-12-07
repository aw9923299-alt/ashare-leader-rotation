"""Data Center tests with isolated runtime files and no market access."""
import builtins
from contextlib import closing
from dataclasses import replace
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from fastapi.testclient import TestClient

from backend.app.config import ROOT, Settings
from backend.app.main import create_app
from backend.app.services import data_center_read as read, data_center_service as runs, ops_service
from backend.app.services import observer_service, shadow_service, workbench_service
from backend.app.services.phase19_offline import forbid_http
from backend.export_openapi import HISTORICAL_CONTRACTS, contents
from research.pit import forward_session as fs
from scripts import poll_local_shadow

PREFIX = "/api/v1/data-center"
HEADERS = {"X-Shadow-Ops": "1", "Origin": "http://localhost"}
ASHARE = {"task_type": "ashare_sync", "allow_market_http": True}
STUDY = {"task_type": "lake_us_study", "allow_market_http": False, "start_date": "2020-01-02",
         "is_end": "2024-06-28", "end_date": "2025-01-03"}
DAY = "2026-11-24"
SECRET = "fixture-secret-that-must-never-appear"
WORKER_WAIT = 20 if os.name == "nt" else 6

SYNTHETIC_WORKER = """
import os
import sys
from pathlib import Path
from time import sleep
from uuid import UUID
from backend.app.config import Settings
from backend.app.services import data_center_service as runner
from backend.app.services.phase19_offline import forbid_http

def task(settings, run, progress):
    print(os.environ["ALPACA_API_SECRET"], flush=True)
    progress(runner.STAGES[run.task_type][0], 1, 4, "合成窗口已落盘", {"current_item": "2026-11-24"})
    root = Path(os.environ["ASHARE_LAKE_DIR"])
    mode = os.environ["PHASE23_FIXTURE_MODE"]
    if mode in ("cancel", "hold"):
        if mode == "cancel" and not (root / "fixture-release").exists():
            import subprocess
            child_code = "from pathlib import Path; import sys,time; time.sleep(3); Path(sys.argv[1]).write_text('escaped')"
            subprocess.Popen([sys.executable, "-B", "-X", "utf8", "-c", child_code, str(root / "escaped")])
            (root / "fixture-child-started").touch()
        for _ in range(300):
            if (root / "fixture-release").exists():
                break
            sleep(.05)
    elif mode == "crash":
        os._exit(19)
    progress(runner.STAGES[run.task_type][-1], 1, 1, "合成结果完成")
    return {"updated_count": 1}

runner.execute_task = task
with forbid_http() as audit:
    result = runner.work(Settings.from_env(), UUID(sys.argv[1]))
    assert audit["market_http_requests"] == 0
raise SystemExit(result)
"""


def hash_bytes(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestDataCenter(TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.audit["market_http_requests"], 0))
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.runtime = self.temp / "runtime"
        self.runtime.mkdir()
        self.lake = self.temp / "lake"
        self.lake.mkdir()
        self.reports = self.temp / "reports"
        self.enterContext(patch.object(read, "ROOT", self.temp / "fixture"))
        self.enterContext(patch.object(runs, "credential_root", return_value=self.temp / "fixture"))
        self.signed = self.reports / "phase7a_service_shadow/shadow_v7a.sqlite3"
        self.signed.parent.mkdir(parents=True)
        self.make_ledger(self.signed)
        self.digest = hash_bytes(self.signed)
        self.addCleanup(lambda: self.assertEqual(hash_bytes(self.signed), self.digest))
        self.enterContext(patch.dict(os.environ, {"ASHARE_LAKE_DIR": str(self.lake),
                                                 "PHASE11_LOCAL_RUNTIME": str(self.runtime),
                                                 "PHASE11_AUTO_REFRESH": "0",
                                                 "PHASE7A_API_READ_ONLY": "0", "API_READ_ONLY": "0",
                                                 "ALPACA_API_KEY": "mock-key", "ALPACA_API_SECRET": SECRET}))
        self.settings = replace(Settings.from_env(), shadow_dir=self.runtime, database=self.runtime / "shadow_v7a.sqlite3",
                                ops_lock=self.runtime / "ops/execution.lock", reports_dir=self.reports,
                                api_read_only=False, basic_auth_user="", basic_auth_password="", live_quotes_enabled=False)
        self.client = self.client_for(self.settings)

    def client_for(self, settings):
        return self.enterContext(TestClient(create_app(settings), base_url="http://localhost"))

    def make_ledger(self, path):
        sessions = {"calendar": {"sessions": [DAY, "2026-11-25", "2026-11-26"]}}
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE sessions(day TEXT PRIMARY KEY, parts TEXT)")
            db.execute("INSERT INTO sessions VALUES (?,?)", (DAY, json.dumps(sessions)))

    def get(self, path):
        response = self.client.get(PREFIX + path)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn(SECRET, response.text)
        body = response.json()
        if isinstance(body, list):
            self.assertTrue(all(row["market_http_requests"] == 0 for row in body))
        else:
            self.assertEqual(body["market_http_requests"], 0)
        return body

    def start(self, body, status=202, **kwargs):
        response = self.client.post(PREFIX + "/runs", json=body, headers=kwargs.get("headers", HEADERS))
        self.assertEqual(response.status_code, status, response.text)
        self.assertNotIn(SECRET, response.text)
        return response.json()

    def eventually(self, lookup, predicate, timeout=WORKER_WAIT):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            value = lookup()
            if predicate(value):
                return value
            sleep(.05)
        self.fail("isolated worker did not reach expected state")

    def launch_fixture_workers(self, mode):
        original = subprocess.Popen
        children, draining = [], []
        original_drain = runs.drain_worker

        def cleanup():
            for child in children:
                if child.poll() is None:
                    child.kill()
                child.wait(timeout=3)
            for done in draining:
                self.assertTrue(done.wait(WORKER_WAIT), "worker log drain did not close")

        self.addCleanup(cleanup)

        def drain(*args):
            done = Event()
            draining.append(done)
            try:
                original_drain(*args)
            finally:
                done.set()

        def spawn(args, **kwargs):
            env = kwargs["env"] | {"PHASE23_FIXTURE_MODE": mode}
            child = original([args[0], "-B", "-X", "utf8", "-c", SYNTHETIC_WORKER, args[-1]], **(kwargs | {"env": env}))
            children.append(child)
            return child

        self.enterContext(patch.object(runs.subprocess, "Popen", side_effect=spawn))
        self.enterContext(patch.object(runs, "drain_worker", side_effect=drain))

    def test_empty_and_missing_dependencies_are_offline_and_redacted(self):
        result = self.get("/overview")
        expected = "uninitialized" if importlib.util.find_spec("duckdb") and importlib.util.find_spec("pyarrow") else "deps_missing"
        self.assertEqual(result["lake_status"], expected)
        self.assertTrue(result["environment"]["credentials"]["alpaca_ready"])
        self.assertEqual(result["lake_watermarks"], [])
        self.assertEqual(result["us_etf_study"]["status"], "not_run")
        self.assertEqual(len(result["ashare_status"]["brief_summary"]["hard_data_items"]), 5)
        self.assertFalse(runs.run_dir(self.settings).exists())
        real_import = builtins.__import__

        def without_duckdb(name, *args, **kwargs):
            if name == "duckdb":
                raise ImportError("simulated absence")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=without_duckdb):
            result = self.get("/overview")
        self.assertEqual(result["lake_status"], "deps_missing")
        self.assertFalse(result["environment"]["lake_deps_ready"])

    def test_catalog_study_and_ashare_reads_no_database_writes(self):
        if not importlib.util.find_spec("duckdb") or not importlib.util.find_spec("pyarrow"):
            self.skipTest("catalog fixture requires optional research dependencies")
        from research.lake.catalog import connect

        path = self.lake / "meta/catalog.duckdb"
        path.parent.mkdir()
        with connect(path) as conn:
            conn.execute("""
                CREATE TABLE sync_watermarks(dataset VARCHAR, last_date DATE, updated_at TIMESTAMPTZ, details_json JSON);
                CREATE VIEW v_cn_futures_inventory_signals AS
                    SELECT 'CU' AS underlying, DATE '2026-11-24' AS trade_date, 'CU2612.SHF' AS dominant_contract,
                        80000 AS cont_close, .03 AS momentum_20d, -.15 AS momentum_60d, 12345 AS total_vol,
                        '吨' AS unit, .10 AS destock_5d, .20 AS destock_20d;
            """)
            conn.execute("INSERT INTO sync_watermarks VALUES ('cn_futures/daily_bars',?::DATE,now(),?::JSON)",
                         [DAY, json.dumps({"rows": 42, "status": "ok", "credential": SECRET})])
        catalog_hash = hash_bytes(path)
        self.make_ledger(self.settings.database)
        local_hash = hash_bytes(self.settings.database)
        report = self.reports / "phase21_multimarket_lake"
        fs.write(report / "phase21_verdict.json", {
            "status": "OOS_INCONCLUSIVE", "execution_granularity": "daily_proxy", "observations": 2,
            "results": [{"model": "spy_buy_hold", "window": "OOS", "first": DAY, "last": DAY,
                         "sessions": 2, "cagr": .10, "calmar": .50}],
            "oos_comparisons": {"spy_buy_hold": {"p_upper": .25}}, "private": SECRET,
        })
        (report / "phase21_equity.csv").write_text("date," + ",".join(read.MODELS) + "\n"
                                                  + DAY + ",10000,10010,10020,10030\n", encoding="utf-8")
        (report / "phase21_report.md").write_text("# Phase 21 美股 ETF 研究\n" + SECRET, encoding="utf-8")
        fs.write(self.settings.ops_lock.parent / "phase19_refresh_status.json",
                 {"latest_session": DAY, "hard_data": {"status": "ok", "lookback_days": 5, "error": SECRET}})
        order = {"account": "E4M", "code": "600000.SH", "opening_day": "2026-11-25", "shares": "100"}
        with (patch.object(shadow_service, "ticket_rows", return_value=[order]),
              patch.object(observer_service, "three_pillar", return_value={
                  "macro_allocations": [{"name": "黄金", "weight_pct": 40}]}),
              patch.object(workbench_service, "extremes_scan", return_value={
                  "summary": dict.fromkeys(read.SUMMARY_KEYS, 2)})):
            body = self.get("/overview")
        self.assertEqual(body["lake_status"], "ready")
        self.assertEqual(body["lake_watermarks"][0]["rows"], 42)
        self.assertEqual(body["cn_futures_snapshot"][0]["momentum_60d_pct"], -15)
        self.assertEqual(body["cn_futures_snapshot"][0]["destock_5d_pct"], 10)
        self.assertEqual(body["us_etf_study"]["comparisons"][0]["p_upper"], .25)
        self.assertEqual(body["us_etf_study"]["equity"][0]["spy_buy_hold"], 10020)
        self.assertEqual(body["ashare_status"]["brief_summary"]["e4m_orders_preview"][0]["shares"], 100)
        self.assertEqual(body["ashare_status"]["phase19_last_status"]["hard_data"]["lookback_days"], 5)
        self.assertEqual(hash_bytes(path), catalog_hash)
        self.assertEqual(hash_bytes(self.settings.database), local_hash)
        self.assertFalse(path.with_suffix(".duckdb.wal").exists())

    def test_write_guards_and_strict_request_fields(self):
        readonly = self.client_for(replace(self.settings, api_read_only=True))
        self.assertEqual(readonly.post(PREFIX + "/runs", json=ASHARE, headers=HEADERS).status_code, 403)
        self.assertEqual(readonly.post(f"{PREFIX}/runs/{uuid4()}/cancel", headers=HEADERS).status_code, 403)
        self.start(ASHARE, 403, headers={})
        self.start(ASHARE, 403, headers=HEADERS | {"Origin": "https://example.invalid"})
        self.assertEqual(self.client.post(f"{PREFIX}/runs/{uuid4()}/cancel").status_code, 403)
        for body in (ASHARE | {"max_sessions": "15"}, ASHARE | {"allow_market_http": 1},
                     ASHARE | {"allow_market_http": False}, ASHARE | {"secret": SECRET},
                     STUDY | {"start_date": "2020/01/02"}, STUDY | {"dividend_tax": "0.3"},
                     STUDY | {"execution": "../tmp"}, STUDY | {"allow_market_http": True},
                     {"task_type": SECRET},
                     {"task_type": "lake_us_sync", "symbols": ["QQQ;RUN"], "allow_market_http": True},
                     {"task_type": "lake_futures_sync", "products": ["CU", "BAD"], "allow_market_http": True}):
            with self.subTest(task=body.get("task_type")):
                self.start(body, 422)
        signed = self.client_for(replace(self.settings, shadow_dir=self.signed.parent, database=self.signed,
                                         ops_lock=self.signed.parent / "ops/execution.lock"))
        self.assertEqual(signed.post(PREFIX + "/runs", json=ASHARE, headers=HEADERS).status_code, 403)
        self.assertFalse((self.signed.parent / "ops").exists())

    def test_same_domain_conflict_independent_domains_progress_and_log(self):
        self.launch_fixture_workers("hold")
        with ops_service.lock(self.settings.ops_lock):
            self.start(ASHARE, 409)
            lake = self.start(STUDY)
        a = self.start(ASHARE)
        self.start(ASHARE, 409)
        self.start(STUDY, 409)
        status = self.eventually(lambda: self.get(f"/runs/{lake['id']}"),
                                 lambda status: status["completed_units"] == 1)
        self.assertEqual(status["total_units"], 4)
        self.assertEqual(status["stage"], "加载 DuckDB 行情切片")
        self.assertGreater(status["progress_pct"], 0)
        self.assertEqual(status["current_item"], DAY)
        log = self.eventually(lambda: self.get(f"/runs/{lake['id']}/logs"), lambda log: "合成窗口" in log["text"])
        self.assertIn("合成窗口已落盘", log["text"])
        self.assertEqual(self.get("/overview")["active_locks"], {"ashare_busy": True, "lake_busy": True})
        (self.lake / "fixture-release").touch()
        for item in (a, lake):
            actual = self.eventually(lambda: self.get(f"/runs/{item['id']}"), lambda state: state["state"] == "succeeded")
            self.assertEqual((actual["progress_pct"], actual["exit_code"]), (100, 0))
        bounded = self.get(f"/runs/{lake['id']}/logs?max_bytes=256")
        self.assertTrue(bounded["truncated"])
        self.assertLessEqual(len(bounded["text"].encode()), 258)
        self.assertEqual(len(self.get("/runs?limit=1")), 1)

    def test_cancel_terminates_worker_group_and_allows_resume(self):
        self.launch_fixture_workers("cancel")
        lake = self.start(STUDY)
        path = f"/runs/{lake['id']}"
        self.eventually(lambda: (self.lake / "fixture-child-started").exists(), bool)
        response = self.client.post(PREFIX + path + "/cancel", headers=HEADERS)
        self.assertEqual(response.status_code, 200)
        actual = self.eventually(lambda: self.get(path), lambda state: state["state"] == "cancelled")
        self.assertEqual(actual["state"], "cancelled")
        self.assertIn("收到中止请求", self.get(path + "/logs")["text"])
        self.assertEqual(self.client.post(PREFIX + path + "/cancel", headers=HEADERS).status_code, 409)
        sleep(3.2)
        self.assertFalse((self.lake / "escaped").exists(), "child survived cancellation")
        (self.lake / "fixture-release").touch()
        retry = self.start(STUDY)
        self.eventually(lambda: self.get(f"/runs/{retry['id']}"), lambda state: state["state"] == "succeeded")

    def test_orphan_is_reconciled_after_worker_exit(self):
        self.launch_fixture_workers("crash")
        job = self.start(STUDY)
        result = self.eventually(lambda: self.get(f"/runs/{job['id']}"),
                                 lambda state: state["state"] == "interrupted")
        self.assertIsNotNone(result["finished_at"])
        self.assertEqual(result["completed_units"], 1)
        offline = self.get("/overview")
        self.assertFalse(offline["active_locks"]["lake_busy"])

    def test_progress_callbacks_keep_the_existing_catchup_and_stage_semantics(self):
        self.make_ledger(self.settings.database)
        events = []
        steps = [dict(state="updated", latest_session="2026-11-25"), dict(state="up_to_date", latest_session="2026-11-25")]
        with patch.object(poll_local_shadow, "refresh", side_effect=steps):
            result = poll_local_shadow.catchup(self.runtime, fs.instant("2026-11-26", 14),
                                               on_progress=lambda *args: events.append(args))
        self.assertEqual(result["updated_sessions"], ["2026-11-25"])
        self.assertEqual(events[-1][:3], ("追平 A 股主账本", 1, 1))
        self.assertEqual(events[-1][4]["current_item"], "2026-11-25")

    def test_signed_openapi_contracts_and_existing_ops_routes_exact(self):
        self.assertEqual(len(HISTORICAL_CONTRACTS), 11)
        self.assertIn("openapi_phase23.json", HISTORICAL_CONTRACTS)
        for name, sha in HISTORICAL_CONTRACTS.items():
            self.assertEqual(hash_bytes(ROOT / "backend" / name), sha)
        for path, output in contents().items():
            self.assertEqual(path.read_bytes(), output.encode("utf-8"))
        signed = json.loads((ROOT / "backend/openapi_phase22.json").read_bytes())
        live = self.client.get("/openapi.json").json()
        for path, operation in signed["paths"].items():
            self.assertEqual(live["paths"][path], operation)
