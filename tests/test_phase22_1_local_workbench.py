"""Exercise the local workbench with a socket audit guard and isolated SQLite files."""

from contextlib import closing, redirect_stderr, redirect_stdout
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import Mock, call, patch

from backend.app.config import ROOT, Settings
from backend.app.phase19_schemas import Csi800ObserverSnapshot
from backend.app.services import csi800_observer_service, hard_data_service
from backend.app.services.phase19_offline import forbid_http
from scripts import local_workbench as cli, poll_local_shadow as poll
from scripts import phase19_market, sync_phase19_csi800_observer as csi, sync_phase19_hard_data as hard
from tushare_client import TushareError

DAY = "2026-11-27"
NEXT = "2026-11-30"
LAST = "2026-12-01"
STAMP = poll.fs.instant(LAST, 18)
UPDATE = dict(state="updated", latest_session=DAY)


class Offline(TestCase):
    def setUp(self):
        self.audit = self.enterContext(forbid_http())
        self.addCleanup(lambda: self.assertEqual(self.audit["market_http_requests"], 0))
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.temp / "repo"
        self.root.mkdir()
        self.enterContext(patch.object(cli, "ROOT", self.root))
        self.enterContext(patch.object(poll, "ROOT", self.root))

    def signed_fixture(self, calendar=(DAY, NEXT, LAST)):
        path = self.root / cli.SIGNED_LEDGER
        path.parent.mkdir(parents=True)
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE sessions(day TEXT PRIMARY KEY, parts TEXT)")
            db.execute("INSERT INTO sessions VALUES (?,?)",
                       (DAY, json.dumps(dict(calendar=dict(sessions=calendar)))))
        digest = sha256(path.read_bytes()).hexdigest()
        path.with_name("phase7a_manifest.json").write_text(
            json.dumps(dict(artifact_sha256={cli.SIGNED_LEDGER.as_posix(): digest})), encoding="utf-8")
        return path, digest


class CatchupTests(Offline):
    def test_commits_multiple_sessions_before_up_to_date(self):
        with patch.object(poll, "refresh", side_effect=[
                UPDATE | dict(http_requests=2), dict(state="updated", latest_session=NEXT, http_requests=3),
                dict(state="up_to_date", latest_session=NEXT)]) as refresh:
            result = poll.catchup(self.root, STAMP)
        self.assertEqual(refresh.call_args_list, [call(self.root, STAMP)] * 3)
        self.assertEqual(result, dict(state="updated", latest_session=NEXT, http_requests=5,
                                      updated_sessions=[DAY, NEXT], stop_reason="up_to_date"))

    def test_pending_and_failure_preserve_admitted_prefix(self):
        with patch.object(poll, "refresh", side_effect=[
                UPDATE, dict(state="pending_upstream_publication", latest_session=DAY, candidate_session=NEXT)]) as refresh:
            result = poll.catchup(self.root, STAMP)
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual((result["state"], result["latest_session"], result["updated_sessions"]),
                         ("pending_upstream_publication", DAY, [DAY]))
        with patch.object(poll, "refresh", side_effect=[UPDATE, RuntimeError("provider internal detail")]):
            result = poll.catchup(self.root, STAMP)
        self.assertEqual((result["state"], result["updated_sessions"]), ("failed", [DAY]))
        self.assertNotIn("provider internal detail", str(result))

    def test_does_not_start_an_extra_session_past_limit(self):
        with patch.object(poll, "refresh", side_effect=[UPDATE, dict(state="updated", latest_session=NEXT)]) as refresh:
            result = poll.catchup(self.root, STAMP, max_sessions=2)
        self.assertEqual(refresh.call_count, 2)
        self.assertEqual(result["state"], "limit_reached")
        self.assertEqual(result["updated_sessions"], [DAY, NEXT])
        with self.assertRaises(ValueError):
            poll.catchup(self.root, STAMP, max_sessions=0)

    def test_uses_repository_dotenv_for_sidecar_and_phase19(self):
        self.signed_fixture()
        (self.root / ".env").write_text(
            "TUSHARE_HTTP_URL=https://mock.example.invalid/calendar\nTUSHARE_TOKEN=mock-test-token\n",
            encoding="utf-8")
        settings = cli.bind_runtime()
        with (patch.object(poll, "catchup", return_value=UPDATE | {"updated_sessions": [DAY]}),
              patch.object(poll, "refresh_phase15") as sidecar,
              patch.object(poll, "refresh_phase19", return_value={}) as phase19,
              patch.object(poll, "refresh_observer"), patch.object(poll, "refresh_accuracy")):
            self.assertEqual(poll.refresh_cycle(settings, STAMP)["state"], "updated")
        sidecar.assert_called_once_with(settings, allow_market_http=True)
        phase19.assert_called_once_with(settings, DAY, allow_market_http=True)
        self.assertNotIn("mock-test-token",
                         (settings.ops_lock.parent / "docker_refresh_status.json").read_text(encoding="utf-8"))

    def test_later_failure_still_refreshes_sidecars_through_committed_session(self):
        signed, digest = self.signed_fixture()
        settings = cli.bind_runtime()

        def refresh(out, stamp):
            if poll.latest(settings.database)[0] == NEXT:
                raise RuntimeError("next day unavailable")
            with closing(sqlite3.connect(settings.database)) as db, db:
                parts = json.dumps(dict(calendar=dict(sessions=[DAY, NEXT, LAST])))
                db.execute("INSERT INTO sessions VALUES (?,?)", (NEXT, parts))
            return dict(state="updated", latest_session=NEXT)

        with (patch.object(poll, "refresh", side_effect=refresh),
              patch.object(poll, "TushareClient", return_value=SimpleNamespace(configured=True)),
              patch.object(poll, "refresh_phase15") as sidecar,
              patch.object(poll, "refresh_phase19", return_value={}) as phase19,
              patch.object(poll, "refresh_observer"), patch.object(poll, "refresh_accuracy")):
            result = poll.refresh_cycle(settings, STAMP)
        self.assertEqual((result["state"], result["latest_session"], result["updated_sessions"]),
                         ("failed", NEXT, [NEXT]))
        self.assertEqual(poll.latest(settings.database)[0], NEXT)
        sidecar.assert_called_once_with(settings, allow_market_http=True)
        phase19.assert_called_once_with(settings, NEXT, allow_market_http=True)
        self.assertEqual(sha256(signed.read_bytes()).hexdigest(), digest)


class Phase19ChainTests(Offline):
    def setUp(self):
        super().setUp()
        end = date.fromisoformat(LAST)
        days = [end - timedelta(days=offset) for offset in range(64, -1, -1)]
        self.calendar = [day.isoformat() for day in days if day.weekday() < 5 and day != date(2026, 10, 5)]
        self.signed_fixture(self.calendar)
        self.settings = cli.bind_runtime()
        self.seed_dir = self.root / "data/pit_phase18b/compiled"
        self.seed_dir.mkdir(parents=True)
        self.market = Mock(requests=0)
        self.enterContext(patch.object(phase19_market, "MarketDispatch", return_value=self.market))

    @staticmethod
    def feed(api, params, fields):
        stamp = params["trade_date"]
        if api == "fut_wsr":
            return [dict(trade_date=stamp, symbol=params["symbol"], warehouse="fixture", vol=12, unit="吨")]
        if api == "fx_daily":
            return [dict(trade_date=stamp, ts_code="USDCNH.FXCM", bid_close=7.1, ask_close=7.3)]
        return [dict(trade_date=stamp, ts_code="AU99.99", close=650, vol=100)]

    @staticmethod
    def publish_observer(settings, stop, market):
        snapshot = Csi800ObserverSnapshot(status="ok", as_of=date.fromisoformat(stop))
        csi800_observer_service.publish(settings, DAY, snapshot)
        return dict(status="ok", as_of=snapshot.as_of, market_http_requests=0)

    def test_first_backfill_incremental_and_same_day_idempotence(self):
        self.market.fetch.side_effect = self.feed
        with (patch.object(csi, "seed") as seed,
              patch.object(csi, "synchronize", side_effect=self.publish_observer) as observer):
            first = poll.refresh_phase19(self.settings, DAY, allow_market_http=True)
            requested_dates = {req.args[1]["trade_date"] for req in self.market.fetch.call_args_list}
            self.market.reset_mock()
            same = poll.refresh_phase19(self.settings, DAY, allow_market_http=True)
            self.market.fetch.assert_not_called()
            later = poll.refresh_phase19(self.settings, NEXT, allow_market_http=True)
        self.assertIn("20261006", requested_dates)
        self.assertNotIn("20261005", requested_dates)
        self.assertEqual(first["hard_data"]["lookback_days"], 60)
        self.assertEqual([item.args[1] for item in observer.call_args_list], [DAY, NEXT])
        seed.assert_called_once_with(self.settings, self.seed_dir)
        self.assertTrue(first["csi800"]["seeded"])
        self.assertTrue(same["hard_data"]["reused"])
        self.assertEqual(later["csi800"]["as_of"], NEXT)
        self.assertEqual(later["hard_data"]["lookback_days"], 5)
        self.assertEqual(later, json.loads((self.settings.ops_lock.parent / "phase19_refresh_status.json").read_bytes()))

    def test_partial_backfill_retries_missing_history_and_target_day(self):
        def interrupt(api, params, fields):
            if params.get("symbol") == "AL":
                raise TushareError("fixture unavailable")
            return self.feed(api, params, fields)

        self.market.fetch.side_effect = interrupt
        with patch.object(csi, "synchronize", side_effect=self.publish_observer):
            first = poll.refresh_phase19(self.settings, DAY, allow_market_http=True)["hard_data"]
            first_completed = self.market.fetch.call_args_list[0]
            self.market.reset_mock()
            self.market.fetch.side_effect = self.feed
            retry = poll.refresh_phase19(self.settings, DAY, allow_market_http=True)["hard_data"]

        self.assertEqual((first["status"], first["lookback_days"], first["rows"]),
                         ("partial", 60, 4 * len(first["failed_feeds"]["AL_WSR"])))
        self.assertEqual(set(first["failed_feeds"]), {"AL_WSR"})
        self.assertEqual((retry["status"], retry["lookback_days"]), ("ok", 60))
        self.assertNotIn(first_completed, self.market.fetch.call_args_list)
        snapshot = hard_data_service.snapshot(self.settings, date.fromisoformat(DAY))
        self.assertTrue(all(item.latest_date.isoformat() == DAY and item.chg_20d_pct is not None
                            for item in snapshot.items))

    def test_same_day_repairs_missing_feed_and_unmaterialized_observer_despite_old_ok(self):
        def late_warehouse(api, params, fields):
            if params.get("symbol") == "LH" and params["trade_date"] == DAY.replace("-", ""):
                return []
            return self.feed(api, params, fields)

        self.market.fetch.side_effect = late_warehouse
        with (patch.object(csi, "seed"),
              patch.object(csi, "synchronize", return_value={"status": "awaiting_first_snapshot"})):
            first = poll.refresh_phase19(self.settings, DAY, allow_market_http=True)
        self.assertEqual(first["hard_data"]["status"], "partial")
        # A pre-fix status file could report ok with missing rows and no materialized observer.
        prior = dict(latest_session=DAY, hard_data={"status": "ok", "lookback_days": 60}, csi800={"status": "ok"})
        poll.write_ops_status(self.settings, "phase19_refresh_status.json", prior)
        self.market.reset_mock()
        self.market.fetch.side_effect = self.feed
        with (patch.object(csi, "seed"),
              patch.object(csi, "synchronize", side_effect=self.publish_observer) as observer):
            retry = poll.refresh_phase19(self.settings, DAY, allow_market_http=True)
        observer.assert_called_once()
        self.market.fetch.assert_called_once_with("fut_wsr", {"trade_date": DAY.replace("-", ""), "symbol": "LH"},
                                                  hard.WSR_DETAILS)
        self.assertEqual(retry["hard_data"]["status"], "ok")
        self.assertEqual(retry["csi800"]["as_of"], DAY)

    def test_failure_does_not_stop_other_csi_job_or_change_ledger(self):
        digest = sha256(self.settings.database.read_bytes()).hexdigest()
        with (patch.object(hard, "synchronize", side_effect=RuntimeError("mock credential")),
              patch.object(csi, "seed"),
              patch.object(csi, "synchronize", return_value=dict(status="ok", market_http_requests=0)) as observer):
            result = poll.refresh_phase19(self.settings, DAY, allow_market_http=True)
        self.assertEqual(result["hard_data"]["status"], "failed")
        observer.assert_called_once()
        self.assertEqual(result["csi800"]["status"], "ok")
        self.assertNotIn("mock credential", str(result))
        self.assertEqual(sha256(self.settings.database.read_bytes()).hexdigest(), digest)
        with patch.object(phase19_market, "MarketDispatch") as dispatch:
            denied = poll.refresh_phase19(self.settings, DAY, allow_market_http=False)
        dispatch.assert_not_called()
        self.assertEqual(denied["market_http_requests"], 0)
        self.assertEqual(denied["hard_data"]["status"], "skipped")


class WorkbenchTests(Offline):
    def test_up_and_sync_force_isolated_runtime_paths(self):
        signed, digest = self.signed_fixture()
        custom = self.temp / "custom-shadow"
        os.environ.update(PHASE7A_DIR=str(signed.parent), PHASE7A_DB=str(signed),
                          PHASE7A_OPS_LOCK=str(signed.parent / "ops/unsafe.lock"))
        with (redirect_stdout(StringIO()), redirect_stderr(StringIO()),
              patch.object(cli, "python_module", return_value=0) as run):
            self.assertEqual(cli.main(["up", "--runtime", str(custom), "--port", "8017", "--no-build"]), 0)
        run.assert_called_once_with("uvicorn", "backend.app.main:app", "--host", "127.0.0.1",
                                    "--port", 8017, "--no-proxy-headers")
        self.assertEqual(os.environ["PHASE11_AUTO_REFRESH"], "1")
        self.assertEqual(poll.refresh_destination(Settings.from_env()), custom)
        self.assertEqual(Path(os.environ["PHASE7A_DB"]), custom / signed.name)

        with (redirect_stdout(StringIO()), patch.object(cli, "read_brief"), patch.object(cli, "emit_brief"),
              patch.object(poll, "refresh_cycle", return_value=UPDATE) as refresh):
            self.assertEqual(cli.main(["sync", "--max-sessions", "3", "--skip-phase19"]), 0)
        settings = refresh.call_args.args[0]
        self.assertEqual(settings.database, self.root / ".docker_runtime/shadow" / signed.name)
        self.assertEqual(settings.ops_lock.parent, settings.shadow_dir / "ops")
        self.assertEqual(refresh.call_args.kwargs, {"max_sessions": 3, "skip_phase19": True})
        self.assertEqual(sha256(signed.read_bytes()).hexdigest(), digest)
        with self.assertRaises(RuntimeError):
            cli.bind_runtime(signed.parent)

    def test_up_rebuilds_then_starts_with_automatic_refresh_disabled(self):
        self.signed_fixture()
        with (redirect_stdout(StringIO()), patch.object(cli, "build_frontend") as build,
              patch.object(cli, "python_module", return_value=0)):
            self.assertEqual(cli.main(["up", "--no-auto-refresh"]), 0)
        build.assert_called_once_with(self.root / "frontend")
        self.assertEqual(os.environ["PHASE11_AUTO_REFRESH"], "0")

    def test_frontend_staleness_considers_package_and_source(self):
        frontend = self.root / "frontend"
        for name in ("dist", "src"):
            (frontend / name).mkdir(parents=True, exist_ok=True)
        self.assertTrue(cli.frontend_stale(frontend))
        index, asset, pkg = (frontend / p for p in ("dist/index.html", "src/index.tsx", "package.json"))
        for path in (index, asset, pkg):
            path.write_text("fixture", encoding="utf-8")
        for path, stamp in ((index, 300), (asset, 200), (pkg, 100)):
            os.utime(path, (stamp, stamp))
        self.assertFalse(cli.frontend_stale(frontend))
        os.utime(asset, (301, 301))
        self.assertTrue(cli.frontend_stale(frontend))
        os.utime(asset, (200, 200))
        os.utime(pkg, (301, 301))
        self.assertTrue(cli.frontend_stale(frontend))

    def test_brief_json_and_text_use_the_same_offline_payload(self):
        self.signed_fixture()
        settings = cli.bind_runtime()
        pillar = dict(primary_key="THREE_PILLAR_60_40", macro_allocations=[dict(name="黄金", weight_pct=50.0)],
                      reference_tickets=[dict(route="THREE_PILLAR_60_40", opening_day=NEXT,
                                              status="ready", items=[dict(code="518880.SH", shares_delta=100)])])
        radar = dict(as_of=DAY, pool="PIT300_ex688", scanned_count=280, market_http_requests=0,
                     bottom_buckets=dict(double_click=[dict(symbol="000807.SZ", name="云铝股份")],
                                         resonance_watch=[], high_risk_isolated=[]),
                     top_buckets=dict(trim_alerts=[], trend_locks=[]), sector_breadth=[])
        rows = [dict(account="E4M", code="000807.SZ", opening_day=NEXT, side="buy", shares=100)]
        with (patch.object(cli, "ticket_rows", return_value=rows),
              patch.object(cli.observer_service, "three_pillar", return_value=pillar),
              patch.object(cli, "extremes_scan", return_value=radar),
              redirect_stdout(StringIO()) as out):
            result = cli.read_brief(settings, 450000)
            cli.emit_brief(result, as_json=True)
        parsed = json.loads(out.getvalue())
        self.assertEqual(set(parsed), {"ledger", "reference", "extremes", "hard_data", "csi800",
                                       "market_http_requests"})
        self.assertEqual(parsed["ledger"]["latest_session"], DAY)
        self.assertEqual(parsed["reference"]["e4m"][0]["code"], "000807.SZ")
        self.assertEqual(len(parsed["hard_data"]["items"]), 5)
        self.assertEqual(parsed["csi800"]["real_capital_rmb"], 0)
        self.assertEqual(parsed["market_http_requests"], 0)
        with redirect_stdout(StringIO()) as out:
            cli.emit_brief(result, as_json=False)
        for label in ("账本", "次日开盘参考", "B4 黄金双击", "产业链与跨境硬数据", "中证 800 零资金观察器"):
            self.assertIn(label, out.getvalue())

    def test_brief_against_the_locally_available_signed_panel(self):
        signed = ROOT / cli.SIGNED_LEDGER
        if not signed.is_file() or not (ROOT / "data/pit_csi300/compiled/pit_panel_snapshot.npz").is_file():
            self.skipTest("local signed panel and bridge files are optional in CI")
        digest = sha256(signed.read_bytes()).hexdigest()
        with (patch.object(cli, "ROOT", ROOT), redirect_stdout(StringIO()) as out):
            self.assertEqual(cli.main(["--runtime", str(self.temp / "signed-copy"), "brief", "--json"]), 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["ledger"]["latest_session"], data["extremes"]["as_of"])
        self.assertGreaterEqual(data["extremes"]["scanned_count"], 270)
        self.assertEqual(data["market_http_requests"], 0)
        self.assertEqual(sha256(signed.read_bytes()).hexdigest(), digest)


class LakeTests(Offline):
    def test_probe_needs_actual_rth_minutes_for_each_symbol(self):
        from research.lake.catalog import connect

        catalog = self.root / "probe.duckdb"
        with connect(catalog) as conn:
            conn.execute(
                "CREATE TABLE v_us_raw_bars_1m (symbol VARCHAR, trading_date DATE, session INT, source VARCHAR)"
            )
            conn.execute("INSERT INTO v_us_raw_bars_1m VALUES ('SPY', ?, 1, 'alpaca'), ('QQQ', ?, 2, 'alpaca')",
                         [DAY, DAY])
        target = date.fromisoformat(DAY)
        cli.validate_probe(catalog, ["SPY"], target, target, "alpaca")
        with self.assertRaisesRegex(cli.WorkbenchError, "QQQ"):
            cli.validate_probe(catalog, ["SPY", "QQQ"], target, target, "alpaca")

    def test_lake_us_missing_credentials_is_redacted(self):
        (self.root / ".env").write_text("ALPACA_API_KEY=mock-private-marker\n", encoding="utf-8")
        with (redirect_stderr(StringIO()) as err, redirect_stdout(StringIO()) as out,
              patch.object(cli, "python_module") as run):
            self.assertEqual(cli.main(["lake-us"]), 1)
        self.assertIn("缺少 ALPACA_API_SECRET", err.getvalue())
        self.assertNotIn("mock-private-marker", err.getvalue() + out.getvalue())
        self.assertFalse((self.root / ".docker_runtime").exists())
        run.assert_not_called()

    def test_lake_us_probes_before_resume_and_uses_a_fresh_report_directory(self):
        lake = self.root / "data/lake"
        lake.mkdir(parents=True)
        os.environ.update(ALPACA_API_KEY="mock-key", ALPACA_API_SECRET="mock-secret")

        def run(module, *arguments, **kwargs):
            if module == "scripts.run_phase21_us_etf_study":
                (arguments[-1] / "phase21_report.md").write_text("研究模拟通过", encoding="utf-8")
            return 0

        with (redirect_stdout(StringIO()) as out, patch.object(cli, "validate_probe") as probe,
              patch.object(cli, "python_module", side_effect=run) as child):
            self.assertEqual(cli.main(["lake-us", "--end-date", LAST]), 0)
        first, second, study = child.call_args_list
        self.assertEqual(first.args[0], "scripts.sync_us_equity_lake")
        self.assertNotIn("--resume", first.args)
        self.assertEqual(first.args[-1], date(2026, 10, 3))
        self.assertNotEqual(Path(first.kwargs["env"]["ASHARE_LAKE_DIR"]), lake)
        probe.assert_called_once()
        self.assertEqual(second.args[-1], "--resume")
        self.assertEqual(study.args[0], "scripts.run_phase21_us_etf_study")
        self.assertTrue(study.args[-1].is_relative_to(lake))
        self.assertIn("研究模拟通过", out.getvalue())
        self.assertNotIn("mock-secret", out.getvalue())

    def test_market_cutoffs_use_verified_sessions_and_no_partial_current_day(self):
        rows = [[dict(symbol="SPY", session=1, trading_date=date(2026, 11, 27)),
                 dict(symbol="SPY", session=2, trading_date=date(2026, 11, 29)),
                 dict(symbol="SPY", session=1, trading_date=date(2026, 11, 30))]]
        provider = Mock()
        provider.minutes.return_value = rows
        end = cli.latest_us_session(provider, datetime(2026, 11, 30, 19, tzinfo=timezone.utc))
        self.assertEqual(end, date(2026, 11, 27))
        self.assertEqual(provider.minutes.call_args.args[-1], date(2026, 11, 29))
        market = Mock()
        market.query.return_value = [dict(exchange="SSE", cal_date=d, is_open="1")
                                     for d in ("20261127", "20261130", "20261201")]
        self.assertEqual(cli.latest_futures_session(market, poll.fs.instant(LAST, 14, 59)), date(2026, 11, 30))
        self.assertEqual(cli.latest_futures_session(market, poll.fs.instant(LAST, 15)), date(2026, 12, 1))

    def test_lake_futures_resumes_and_reads_catalog_watermarks(self):
        from research.lake.phase21_storage import open_catalog, watermark

        lake = self.root / "data/lake"
        with open_catalog(lake) as conn:
            watermark(conn, "cn_futures/daily_bars", date.fromisoformat(DAY), rows=9, status="ok")
        with (redirect_stdout(StringIO()) as out, patch.object(cli, "TushareClient") as market,
              patch.object(cli, "python_module", return_value=0) as child):
            market.return_value.configured = True
            self.assertEqual(cli.main(["lake-futures", "--end-date", DAY]), 0)
        self.assertEqual(child.call_args.args[0], "scripts.sync_cn_futures_lake")
        self.assertEqual(child.call_args.args[-1], "--resume")
        self.assertIn("水位 2026-11-27  行数 9", out.getvalue())
