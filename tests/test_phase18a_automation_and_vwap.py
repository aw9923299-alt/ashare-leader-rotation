"""Phase 18A tests. Market and notification transports are injected."""
from contextlib import closing
from io import BytesIO
import json
from unittest import TestCase
from unittest.mock import patch
from urllib.error import HTTPError
from secrets import token_hex

from scripts import probe_phase18_gateway as gateway
from scripts.run_phase5a_multi_shadow import forbid_http


class Offline(TestCase):
    def setUp(self):
        self.network = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.network["attempts"], 0, "market_http_requests"))


class GatewayTests(Offline):
    def run_probe(self, *, drift=False, denied=False, echo=False):
        secret = token_hex(24)
        self.dispatches = 0

        def transport(request, **kwargs):
            self.dispatches += 1
            body = json.loads(request.data)
            self.assertEqual(body["token"], secret)
            api, params, fields = body["api_name"], body["params"], body["fields"].split(",")
            if denied and api == "fut_settle":
                raise HTTPError(request.full_url, 403, secret, None, None)
            values = dict.fromkeys(fields, 10)
            values.update(ts_code=params.get("ts_code"), trade_date=params.get("trade_date", gateway.DATE))
            rows = []
            if api == "fut_basic":
                exchange = next(key for key, value in gateway.EXCHANGES.items() if value == params["exchange"])
                rows = [dict(values, ts_code="AA2612." + exchange, exchange=params["exchange"],
                             list_date="20230101", delist_date="20261231")]
            elif api in gateway.FUTURES_FIELDS:
                rows = [dict(values, ts_code="AA2612." + exchange, mapping_ts_code="AA2612." + exchange)
                        for exchange in gateway.EXCHANGES]
            elif api == "stk_mins":
                rows = [dict(values, trade_time=gateway.FREEZE + " 09:35:00")]
            else:
                if drift and api == "daily" and params["ts_code"] == gateway.STOCKS[0]:
                    values["close"] = 10.01
                if echo and api == "daily" and params["ts_code"] == gateway.STOCKS[1]:
                    values["close"] = secret
                rows = [values]
            payload = {"code": 0, "data": {"fields": fields, "items": [[row[k] for k in fields] for row in rows]}}
            return BytesIO(json.dumps(payload).encode())

        symbols = (*gateway.STOCKS, *gateway.ETFS)
        baseline = {code: dict.fromkeys(("open", "high", "low", "close", "pre_close", "vol", "amount",
                                       "adj_factor", *gateway.INDICATORS[2:]), 10) for code in symbols}
        with patch("tushare_client.local_settings", return_value={"TUSHARE_HTTP_URL": "https://market.example/",
                                                                  "TUSHARE_TOKEN": secret}):
            result = gateway.probe(baseline, transport=transport, pause=lambda _: None)
        self.assertNotIn(secret, json.dumps(result))
        self.assertEqual(result["market_http_requests"], 0)
        self.assertLessEqual(self.dispatches, 25)
        return result

    def test_gateway_same_source_and_six_exchange_samples(self):
        result = self.run_probe()
        self.assertTrue(result["daily_parity_ok"] and result["sidecar_etf_ok"] and result["stk_mins_ok"])
        self.assertEqual(result["futures_exchanges"], list(gateway.EXCHANGES))
        self.assertEqual(self.dispatches, 25)

    def test_drift_permission_error_and_echo_are_isolated(self):
        result = self.run_probe(drift=True, denied=True, echo=True)
        self.assertFalse(result["daily_parity_ok"])
        self.assertTrue(result["sidecar_etf_ok"])
        self.assertEqual(result["parity"][gateway.STOCKS[0]]["daily"]["mismatches"], ["close"])
        self.assertEqual(result["parity"][gateway.STOCKS[1]]["daily"]["reason"], "credential_in_response")
        for record in result["futures"].values():
            self.assertEqual(record["fut_settle"]["reason"], "permission_denied_403")


class SidecarTests(Offline):
    def test_main_daily_success_precedes_nonblocking_failure(self):
        from types import SimpleNamespace

        from backend.app.schemas import JobRequest
        from backend.app.services import ops_service

        with patch.object(ops_service.subprocess, "run", side_effect=[
            SimpleNamespace(returncode=0), SimpleNamespace(returncode=0), SimpleNamespace(returncode=1),
        ]) as run, patch("builtins.print") as log:
            result = ops_service.execute(JobRequest(action="DailyAll", allow_market_http=True))
        self.assertEqual(result, 0)
        self.assertIn("run_phase7a_shadow.py", run.call_args_list[1].args[0][4])
        self.assertIn("collect_xasset_sidecar.py", run.call_args_list[2].args[0][4])
        self.assertIn("SIDECAR_SYNC_WARNING", log.call_args.args[0])

    def test_cached_sessions_dispatch_no_market_request(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from scripts import collect_xasset_sidecar as sidecar

        with TemporaryDirectory() as tmp, patch.object(sidecar, "baseline_rows", return_value={}), \
                patch.object(sidecar, "read_quotes", return_value={"2026-11-23": {"quotes": {}}}), \
                patch.object(sidecar, "TushareClient") as client:
            status = {"market_http_requests": 0}
            sidecar.synchronize(Path(tmp), ["2026-11-23"], None, status, calendar=["2026-11-23"])
        self.assertEqual(status["market_http_requests"], 0)
        client.assert_not_called()

    def test_sync_selects_latest_admitted_day_and_records_status(self):
        from pathlib import Path
        import sqlite3
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace

        from backend.app.services.ops_service import sidecar_status
        from scripts.collect_xasset_sidecar import sync_admitted

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            database = root / "shadow_v7a.sqlite3"
            with closing(sqlite3.connect(database)) as db:
                db.execute("CREATE TABLE sessions (day TEXT PRIMARY KEY)")
                db.executemany("INSERT INTO sessions VALUES (?)", [("2026-11-27",), ("2026-11-30",)])
                db.commit()
            settings = SimpleNamespace(shadow_dir=root, database=database)
            observer = {"xasset_quotes_as_of": "2026-11-30", "market_http_requests": 0,
                        "xasset_quotes_status": "synced", "macro_allocations": []}
            before = database.read_bytes()
            with patch("research.v2.phase15_three_pillar_observer.refresh", return_value=observer) as run, \
                    patch("research.v2.phase15_forecast.refresh") as forecast:
                for _ in range(2):
                    value = sync_admitted(settings)
                    self.assertEqual(value["state"], "synced")
                    self.assertEqual(value["market_http_requests"], 0)
                run.assert_called_with(settings, through="2026-11-30", allow_market_http=True)
                self.assertEqual(forecast.call_count, 2)
            self.assertEqual(sidecar_status(settings).last_verified_day, "2026-11-30")
            self.assertEqual(database.read_bytes(), before)

    def test_month_end_notification_and_stale_fallback(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from types import SimpleNamespace

        from scripts.notify_shadow_event import decide

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            folder = root / "observer_v15"
            folder.mkdir()
            day = "2026-11-30"
            status = dict(macro_allocations=[dict(code=code, weight_pct=weight, as_of=day) for code, weight in
                          zip(("518880.SH", "513100.SH", "511010.SH"), (25, 30, 45), strict=True)],
                          reference=dict(as_of=day, opening_day="2026-12-01"))
            (folder / "status.json").write_text(json.dumps(status), encoding="utf-8")
            sync = folder / "sidecar_sync_status.json"
            sync.write_text(json.dumps(dict(state="synced", last_verified_day=day)), encoding="utf-8")
            args = SimpleNamespace(status_dir=root, action="DailyAll", date=day, exit_code=0,
                                   dry_run=True, always=False, notify_on_pending=False)
            message = decide(args, {})["message"]
            for fragment in ("黄金｜目标权重 25.0%", "纳指100｜目标权重 30.0%", "5 年国债｜目标权重 45.0%",
                             "次月首个交易日 2026-12-01 生效", "下单前请核对券商 IOPV 溢价率"):
                self.assertIn(fragment, message)
            args.always = True
            sync.write_text(json.dumps(dict(state="failed", last_verified_day="2026-11-27")), encoding="utf-8")
            message = decide(args, {})["message"]
            self.assertIn("三柱 60/40 侧车待核验", message)
            self.assertNotIn("IOPV", message)
