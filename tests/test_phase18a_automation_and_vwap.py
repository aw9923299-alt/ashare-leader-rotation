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


class GuardTests(Offline):
    SYMBOL = "000001.SZ"

    def make_service(self, *, readonly=False, hour=10, quotes=True):
        from datetime import datetime
        from types import SimpleNamespace

        from backend.app.services import execution_guard_service as guard

        self.minute_calls = []
        self.quote_calls = []
        self.timer = 0
        stamp = datetime(2026, 11, 30, hour, 1, tzinfo=guard.l1.CN)

        def level1(url, headers):
            self.quote_calls.append(url)
            fields = [""] * 49
            for i, value in {1: "平安银行", 3: "6.82", 4: "6.80", 5: "6.80", 9: "6.81", 19: "6.83",
                             30: "20261130100100", 47: "7.48", 48: "6.12"}.items():
                fields[i] = value
            return ('v_sz000001="' + "~".join(fields) + '";').encode("gb18030")

        def minutes(url, headers):
            self.minute_calls.append(url)
            return json.dumps(dict(data=dict(code="000001", klines=[
                "2026-11-30 09:35,6.80,6.81,6.83,6.79,10,6800",
                "2026-11-30 09:40,6.82,6.84,6.85,6.79,10,6840",
                "2026-11-30 09:45,7.00,7.00,7.00,7.00,0,0",
                "2026-11-30 10:05,9.00,9.00,9.00,9.00,10,9000",
                "2026-11-27 15:00,2.00,2.00,2.00,2.00,10,2000",
            ]))).encode()

        return guard.ExecutionGuard(
            SimpleNamespace(api_read_only=readonly, live_quotes_enabled=quotes, live_quotes_provider="tencent_https"),
            quote_transport=level1, minute_transport=minutes, clock=lambda: stamp, timer=lambda: self.timer,
            close_state=lambda: ("2026-11-27", ["2026-11-27", "2026-11-30"]),
            instruments=lambda *args: {self.SYMBOL: {"BUY": False, "SELL": False}},
        )

    def test_closed_and_disabled_do_not_dispatch(self):
        for service, state in ((self.make_service(readonly=True), "disabled"),
                               (self.make_service(quotes=False), "disabled"),
                               (self.make_service(hour=12), "market_closed")):
            with self.subTest(state=state):
                result = service.snapshot()
                self.assertEqual(result["status"], state)
                self.assertEqual(result["market_http_requests"], 0)
                self.assertEqual(result["items"], [])
        self.assertEqual(self.quote_calls + self.minute_calls, [])

    def test_vwap_is_turnover_weighted_and_excludes_future_bars_with_ttl(self):
        service = self.make_service()
        first = service.snapshot()
        self.assertEqual(first["status"], "live")
        self.assertEqual(first["market_http_requests"], 0)
        self.assertTrue(first["is_intraday_estimate"])
        buy, sell = first["items"]
        self.assertAlmostEqual(buy["intraday_vwap"], 6.82)
        self.assertEqual(buy["tick_impact_bp"], 14.66)
        self.assertEqual(buy["guard_level"], "LIMIT_OPTIMAL")
        self.assertEqual((buy["recommended_limit_low"], buy["recommended_limit_high"]), (6.81, 6.82))
        self.assertEqual((sell["recommended_limit_low"], sell["recommended_limit_high"]), (6.82, 6.83))
        self.timer = 29.9
        self.assertEqual(service.snapshot(), first)
        self.assertEqual(len(self.quote_calls), 1)
        self.assertEqual(len(self.minute_calls), 1)
        self.timer = 30
        service.snapshot()
        self.assertEqual(len(self.minute_calls), 2)

    def test_chase_only_buy_and_halt_overrides(self):
        from backend.app.services.execution_guard_service import assess

        quote = dict(last_rmb=10.3, previous_close_rmb=10, opening=10.3, best_bid_rmb=10.29, best_ask_rmb=10.31)
        self.assertEqual(assess(self.SYMBOL, "BUY", quote, 10)["guard_level"], "CHASE_WARN")
        self.assertEqual(assess(self.SYMBOL, "SELL", quote, 10)["guard_level"], "LIMIT_OPTIMAL")
        quote.update(limit_up=10.30, limit_down=9.0)
        self.assertEqual(assess(self.SYMBOL, "BUY", quote, 10)["guard_level"], "LIMIT_LOCKED")
        self.assertEqual(assess(self.SYMBOL, "SELL", {"suspended": True}, None)["guard_level"], "LIMIT_LOCKED")
        self.assertEqual(assess(self.SYMBOL, "BUY", {}, None)["guard_level"], "UNAVAILABLE")

    def test_target_priority_deduplicates_and_caps_thirty_symbols(self):
        from backend.app.services import execution_guard_service as guard

        plans = [dict(symbol="000001.SZ", side=side, status="pending", asset_class="cn_equity")
                 for side in ("BUY", "SELL")]
        tickets = [dict(code="600001.SH", side="buy", as_of="2026-11-27", state="PROXY_ORDER",
                        opening_day="2026-11-30", asset="stock")]
        holdings = [dict(code=f"{i:06d}.SZ") for i in range(1, 35)]
        with patch.object(guard, "list_trade_plans", return_value=plans), \
                patch.object(guard, "ticket_rows", return_value=tickets), \
                patch.object(guard, "latest_snapshots", return_value=(None, holdings, None, [])):
            result = guard.targets(None, "2026-11-27", "2026-11-30")
        self.assertEqual(len(result), 30)
        self.assertEqual(list(result)[:2], ["000001.SZ", "600001.SH"])
        self.assertEqual(set(result["000001.SZ"]), {"BUY", "SELL"})
        self.assertEqual(result["000002.SZ"], {"HOLD": False})

    def test_allowlist_blocks_before_transport(self):
        from backend.app.services.execution_guard_service import minute_url, fetch_minutes

        url = minute_url(self.SYMBOL, "2026-11-30")
        for altered in (url.replace(".eastmoney.com", ".eastmoney.com.invalid"),
                        url.replace("https://", "http://"), url.replace("klt=5", "klt=60"), url + "&klt=5"):
            with self.subTest(url=altered), patch("backend.app.services.execution_guard_service.build_opener") as opener:
                with self.assertRaises(ValueError):
                    fetch_minutes(altered, {})
                opener.assert_not_called()


class ReleaseTests(Offline):
    def test_phase17_contract_is_exactly_additive(self):
        from backend.app.config import ROOT
        from backend.app.main import create_app

        frozen = json.loads((ROOT / "backend/openapi_phase17.json").read_bytes())
        live = create_app().openapi()
        self.assertTrue(live["openapi"].startswith("3.1."))
        for old, new in ((frozen["paths"], live["paths"]), (frozen["components"]["schemas"], live["components"]["schemas"])):
            self.assertEqual({key: new[key] for key in old}, old)
        self.assertEqual(set(live["paths"]) - set(frozen["paths"]),
                         {"/api/v1/workbench/execution-guard", "/api/v1/ops/sidecar-status"})

    def test_all_protected_paths_match_manifest(self):
        from hashlib import sha256

        from backend.app.config import ROOT

        path = ROOT / "reports/phase18a_automation_and_vwap/phase18a_manifest.json"
        manifest = json.loads(path.read_bytes())
        before = manifest["before"]
        phase16 = json.loads((ROOT / "reports/phase16_wallet_and_wechat/phase16_manifest.json").read_bytes())
        self.assertEqual(manifest["protected_paths"], len(before))
        self.assertEqual(before, manifest["after"])
        for path, digest in before.items():
            with self.subTest(path=path):
                self.assertEqual(sha256((ROOT / path).read_bytes()).hexdigest(), digest)
        self.assertEqual(len(phase16["before"]), 414)
        for path, digest in phase16["before"].items():
            self.assertEqual(before[path], digest)
