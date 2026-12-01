"""Phase 18A tests. Market and notification transports are injected."""
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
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
    def run_probe(self, *, with_vip=False, fault=None):
        secret = token_hex(24)
        calls = []
        now = 100.0
        price = dict(open=10, high=10.2, low=9.8, close=10.1, pre_close=10, vol=120, amount=120)
        baseline = {code: {**price, "adj_factor": 10, **dict.fromkeys(gateway.INDICATORS[2:], 10)}
                    for code in (*gateway.STOCKS, *gateway.ETFS)}
        periods = ("20230331", "20230630", "20230930", "20231231",
                   "20240331", "20240630", "20240930", "20241231")
        disclosures = {"0331": "0430", "0630": "0831", "0930": "1031", "1231": "0430"}
        signed_days = gateway.signed_sessions()

        def pause(seconds):
            nonlocal now
            now += seconds

        def bars(code, freq, day):
            # Reverse chronological responses exercise sorting before open and close reconciliation.
            ends = sorted(gateway.bar_end_times(freq), reverse=True)
            amount = 120_000 if code == gateway.STOCKS[-1] else 120
            volume = 12_000 if code == gateway.STOCKS[-1] else 120
            rows = [dict(price, ts_code=code, trade_time=f"{day} {end.isoformat()}",
                         vol=volume / len(ends), amount=amount / len(ends)) for end in ends]
            for row in rows:
                row.update(open=10.05, close=10.05)
            rows[-1]["open"], rows[0]["close"] = price["open"], price["close"]
            if fault == "joint_drift" and code == gateway.STOCKS[-1] and day == gateway.FREEZE:
                rows[0]["close"] = 10.11
            if code == gateway.STOCKS[-1] and freq == "5min" and day == gateway.FREEZE:
                rows[-1]["vol"] -= 240
                rows[-1]["amount"] -= 2400
                rows.append(dict(price, ts_code=code, trade_time=f"{day} 09:30:00", vol=240, amount=2400))
            return rows

        def transport(request, **kwargs):
            self.assertTrue(not calls or now - calls[-1][0] >= gateway.INTERVAL_SECONDS - 1e-9)
            body = json.loads(request.data)
            self.assertEqual(body.pop("token"), secret)
            api, params, fields = body["api_name"], body["params"], body["fields"].split(",")
            calls.append((now, api, params))
            vals = dict.fromkeys(fields, 10)
            code = params.get("ts_code")
            day = params.get("trade_date", gateway.DATE)
            if fault == "permission" and api == "fut_daily":
                raise HTTPError(request.full_url, 403, secret, None, None)
            if fault == "rate_limited" and api == "daily":
                return BytesIO(b'{"code":429}')
            if api in gateway.STOCK_FIELDS:
                rows = [dict(vals, **price, ts_code=sample, trade_date=day)
                        for sample in dict.fromkeys((*gateway.STOCKS, *gateway.MINUTE_SYMBOLS))]
                if api == "daily" and fault == "drift":
                    rows[0]["close"] = 10.11
                if api == "daily" and fault == "joint_drift":
                    rows[1]["close"] = 10.11
                if api == "daily_basic" and fault == "echo":
                    rows[1]["pe_ttm"] = secret
            elif api == "stk_mins":
                self.assertEqual(tuple(fields), gateway.MINUTES)
                first, last = (params[key].split()[0] for key in ("start_date", "end_date"))
                freq = params["freq"]
                if first != last:
                    finish = date.fromisoformat(last)
                    days = (finish - timedelta(days=i) for i in range(265))
                    limit = 4000 if fault == "proxy_cap" else 8000
                    rows = [row for dt in days if dt.weekday() < 5 for row in bars(code, freq, dt.isoformat())][:limit]
                else:
                    rows = bars(code, freq, first)
                    if fault == "truncated_history" and first == gateway.HISTORY_DAYS[0] and freq == "5min":
                        rows.pop()
                    if fault == "minute_drift" and first == gateway.FREEZE and freq == "15min":
                        rows[0]["close"] = 10.12
                    if fault == "missing_minute_column" and freq == "60min":
                        fields.remove("amount")
            elif api == "index_weight":
                as_of = max(day for day in signed_days if params["start_date"] <= day <= params["end_date"])
                rows = [dict(index_code=params["index_code"], con_code=f"{i:06d}.SZ",
                             trade_date=as_of, weight="0.2") for i in range(1, 501)]
                if fault == "index_duplicate" and params["start_date"] == "20210101":
                    rows[-1]["con_code"] = rows[0]["con_code"]
            elif api.startswith(("fina_indicator", "income")):
                codes = (code,) if code else gateway.FINANCIAL_SYMBOLS
                report_type = params.get("report_type")
                rows = [dict(vals, ts_code=sample,
                             ann_date=str(int(end[:4]) + int(end[4:] == "1231")) + disclosures[end[4:]],
                             end_date=end, report_type=report_type, update_flag="0")
                        for sample in codes for end in ((params["period"],) if "period" in params else periods)]
                for row in rows:
                    row["f_ann_date"] = row["ann_date"]
                    if fault == "future_disclosure" and api == "income" and code == gateway.FINANCIAL_SYMBOLS[2]:
                        row["f_ann_date"] = "20270109"
                    if fault == "wrong_income_type" and api == "income" and report_type == "2":
                        row["report_type"] = "1"
            elif api == "fut_basic":
                rows = [dict(vals, ts_code=gateway.FUTURE, exchange=gateway.FUTURE_EXCHANGE, fut_code="IF")]
            elif api == "fut_daily":
                rows = [dict(vals, **price, ts_code=gateway.FUTURE, trade_date=day)]
            else:
                rows = [dict(vals, **price, ts_code=code, trade_date=day)]
            payload = {"code": 0, "data": {"fields": fields, "items": [[row[k] for k in fields] for row in rows]}}
            return BytesIO(json.dumps(payload).encode())

        with patch("tushare_client.local_settings", return_value={"TUSHARE_HTTP_URL": "https://market.example/",
                                                                  "TUSHARE_TOKEN": secret}), \
                patch("tushare_client.monotonic", side_effect=lambda: now):
            result = gateway.probe(baseline, transport=transport, pause=pause, with_vip=with_vip)
        serialized = json.dumps(result)
        self.assertNotIn(secret, serialized)
        self.assertNotIn("market.example", serialized)
        self.assertEqual(result["market_http_requests"], 0)
        self.assertEqual(result["dispatches"], len(calls))
        self.assertEqual(len(calls), 40 if with_vip else 39 if fault == "proxy_cap" else 38)
        return result

    def test_probe_covers_all_tracks_with_vip_under_hard_budget(self):
        result = self.run_probe(with_vip=True)
        self.assertEqual(result["status"], "complete")
        for capability in ("daily_parity_ok", "sidecar_etf_ok", "stk_mins_ok", "csi500_pit_ok",
                           "pit_financials_ok", "vip_financials_ok", "futures_daily_ok"):
            self.assertTrue(result[capability], capability)
        self.assertEqual(result["futures_exchanges"], ["CFFEX"])
        self.assertEqual(result["stk_mins_history_earliest"], "2019-01-02")
        self.assertEqual(result["stk_mins"]["row_limit_probe"]["gateway_row_cap"], 8000)
        snapshots = result["csi500"]["months"]["2021-01"]["snapshots"]
        self.assertEqual(snapshots["20210129"]["constituent_count"], 500)
        self.assertEqual(Decimal(snapshots["20210129"]["weight_sum_pct"]), 100)
        finances = result["pit_financials"]
        self.assertTrue(finances["securities"]["601398.SH"]["sue_input_sample_available"])
        self.assertFalse(finances["roe_ttm_ready"])

    def test_minute_price_order_units_auction_residual_and_history(self):
        result = self.run_probe(fault="truncated_history")
        self.assertTrue(result["stk_mins_ohlc_match"])
        self.assertEqual(result["vip_financials"]["reason"], "not_requested")
        sessions = result["stk_mins"]["reference_sessions"]["601398.SH"]
        self.assertEqual([sessions[freq]["regular_bars"] for freq in ("5min", "15min", "60min")], [48, 16, 4])
        reconciled = result["stk_mins"]["reconciliation"]
        self.assertEqual(reconciled["000001.SZ"]["5min"]["volume"]["detected_unit"], "lots")
        self.assertEqual(reconciled["000001.SZ"]["5min"]["amount"]["detected_unit"], "thousand_yuan")
        five = reconciled["601398.SH"]["5min"]
        self.assertEqual(Decimal(five["ohlc"]["close"]["minute"]), Decimal("10.1"))
        self.assertEqual(five["volume"]["detected_unit"], "shares")
        self.assertEqual(five["amount"]["detected_unit"], "yuan")
        self.assertEqual(Decimal(five["volume"]["ratio"]), 98)
        self.assertEqual(Decimal(five["volume"]["signed_residual_ratio"]), Decimal("-.02"))
        self.assertEqual(Decimal(five["amount"]["including_separate_opening_ratio"]), 1000)
        self.assertEqual(five["opening_auction_evidence"], "separate_opening_bars_reconcile")
        self.assertEqual(result["stk_mins"]["history"]["5min"]["2019-01-02"]["reason"], "incomplete_session")
        self.assertEqual(result["stk_mins"]["earliest_verified_by_frequency"],
                         {"5min": "2021-01-04", "15min": "2019-01-02"})

    def test_market_and_financial_faults_fail_closed_in_their_own_tracks(self):
        cases = (
            ("drift", "daily_parity_ok", ("parity", "002714.SZ", "daily"), "field_mismatch"),
            ("echo", "daily_parity_ok", ("parity", "601398.SH", "daily_basic"), "credential_in_response"),
            ("permission", "futures_daily_ok", ("futures", "CFFEX", "fut_daily"), "permission_denied_403"),
            ("minute_drift", "stk_mins_ok", ("stk_mins", "reconciliation", "601398.SH", "15min"), "ohlc_mismatch"),
            ("missing_minute_column", "stk_mins_ok", ("stk_mins", "reference_sessions", "000001.SZ", "60min"),
             "schema_mismatch"),
            ("index_duplicate", "csi500_pit_ok", ("csi500", "months", "2021-01"), "duplicate_index_constituent"),
            ("future_disclosure", "pit_financials_ok",
             ("pit_financials", "securities", "000807.SZ", "income_single_quarter"), "no_eligible_disclosure"),
            ("wrong_income_type", "pit_financials_ok",
             ("pit_financials", "securities", "002714.SZ", "income_single_quarter"), "no_eligible_disclosure"),
            ("rate_limited", "daily_parity_ok", ("parity", "002714.SZ", "daily"), "rate_limited"),
        )
        for fault, flag, path, reason in cases:
            with self.subTest(fault=fault):
                result = self.run_probe(fault=fault)
                node = result
                for key in path:
                    node = node[key]
                self.assertEqual(node["reason"], reason)
                self.assertFalse(result[flag])
                self.assertTrue(result["sidecar_etf_ok"])

    def test_matching_minute_and_proxy_daily_still_need_the_signed_daily_anchor(self):
        result = self.run_probe(fault="joint_drift")
        self.assertTrue(result["stk_mins_ohlc_match"])
        self.assertFalse(result["daily_parity_ok"])
        self.assertFalse(result["stk_mins_ok"])
        self.assertEqual(result["stk_mins"]["daily_signed_parity"]["601398.SH"], "blocked")

    def test_repeated_lower_ceiling_is_separate_from_verified_official_cap(self):
        result = self.run_probe(fault="proxy_cap")
        limit = result["stk_mins"]["row_limit_probe"]
        self.assertIsNone(limit["gateway_row_cap"])
        self.assertEqual(limit["apparent_lower_cap"], 4000)
        self.assertEqual(limit["row_cap_evidence"], "consistent_lower_ceiling")
        self.assertEqual(limit["confirmation"]["rows_observed"], 4000)

    def test_budget_refuses_any_extra_dispatch(self):
        sent = []

        def fake_transport(request):
            sent.append(request)

        limited = gateway.Budget(fake_transport)
        for i in range(gateway.MAX_REQUESTS):
            limited(i)
        with self.assertRaisesRegex(gateway.TushareError, "budget exhausted"):
            limited(gateway.MAX_REQUESTS)
        self.assertEqual(len(sent), gateway.MAX_REQUESTS)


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


class LiveQuoteCadenceTests(Offline):
    def test_page_reads_cannot_delay_deployed_ten_minute_clock_slot(self):
        from dataclasses import replace
        from datetime import datetime

        from backend.app.config import Settings
        from backend.app.services import live_quote_service as quotes

        with patch.dict("os.environ", {"PHASE12_LIVE_QUOTES_INTERVAL": "600"}):
            configured = Settings.from_env()
        self.assertEqual(configured.live_quotes_interval_sec, 600)
        settings = replace(configured, live_quotes_enabled=True, api_read_only=False,
                           live_quotes_provider="tencent_https")
        now = datetime(2026, 11, 30, 9, 39, 59, tzinfo=quotes.CN)
        calls = []

        def transport(*_):
            calls.append(now)
            return b""

        service = quotes.LiveQuoteService(settings, transport=transport, clock=lambda: now, timer=lambda: 1)
        calendar = ("2026-11-27", "2026-11-30")
        with patch.object(service, "close_state", return_value=(calendar[0], calendar)), \
                patch.object(service, "instruments", return_value=(["000001.SZ"], {})):
            self.assertEqual(service.snapshot(450000)["market_http_requests"], 0)
            service.snapshot(2000000)
            self.assertEqual(len(calls), 1)
            now += timedelta(seconds=1)
            self.assertEqual(service.snapshot(450000)["market_http_requests"], 0)
            service.snapshot(2000000)
        self.assertEqual([(x.minute, x.second) for x in calls], [(39, 59), (40, 0)])


class ReleaseTests(Offline):
    def test_phase17_contract_is_exactly_additive(self):
        from backend.app.config import ROOT
        from backend.app.main import create_app
        from backend.export_openapi import contents

        frozen = json.loads((ROOT / "backend/openapi_phase17.json").read_bytes())
        phase18a = json.loads((ROOT / "backend/openapi_phase18a.json").read_bytes())
        self.assertTrue(phase18a["openapi"].startswith("3.1."))
        for old, new in ((frozen["paths"], phase18a["paths"]),
                         (frozen["components"]["schemas"], phase18a["components"]["schemas"])):
            self.assertEqual({key: new[key] for key in old}, old)
        self.assertEqual(set(phase18a["paths"]) - set(frozen["paths"]),
                         {"/api/v1/workbench/execution-guard", "/api/v1/ops/sidecar-status"})
        live = create_app().openapi()
        detail = live["components"]["schemas"]["PositionAnalysisDetail"]
        self.assertIn("overheat_lock_hint", detail["properties"])
        self.assertNotIn("overheat_lock_hint", detail["required"])
        self.assertEqual({path: live["paths"][path] for path in phase18a["paths"]}, phase18a["paths"])
        for path, generated in contents().items():
            self.assertEqual(path.read_bytes(), generated.encode("utf-8"))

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
