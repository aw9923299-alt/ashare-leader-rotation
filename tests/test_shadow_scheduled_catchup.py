import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.app.schemas import JobRequest
from backend.app.services import ops_service
from scripts import catch_up_shadow as scheduler
from scripts import run_phase7a_shadow as runner


class ScheduledCatchupTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory()))
        self.database = sqlite3.connect(self.out / "shadow_v7a.sqlite3")
        self.addCleanup(self.database.close)
        self.database.execute("PRAGMA journal_mode=WAL")
        self.database.execute("CREATE TABLE sessions(day TEXT PRIMARY KEY, parts TEXT)")
        self.calendar = ["2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08", "2026-12-09"]
        self.commit("2026-12-03")
        self.stage("2026-12-08")
        self.calls = []
        self.pending_day = None

    def commit(self, day):
        with self.database:
            self.database.execute("INSERT OR IGNORE INTO sessions VALUES (?, ?)",
                                  (day, json.dumps({"calendar": {"sessions": self.calendar}})))
        (self.out / "shadow_status.json").write_text(json.dumps({"latest_session": day}))

    def stage(self, day):
        packet = self.out / "daypacks" / day / "session.json"
        packet.parent.mkdir(parents=True, exist_ok=True)
        packet.write_text(json.dumps({"day": day, "provenance_mode": "live_timely_verified"}))

    def run_job(self, script, args):
        day = args[-1]
        if script == "collect_forward_session.py":
            self.calls.append(("collect", day))
            if day == self.pending_day:
                return 10
            self.stage(day)
        else:
            self.assertEqual((script, args[:-1]), ("run_phase7a_shadow.py", ["--ingest-ready", "--through"]))
            self.calls.append(("ingest", day))
            self.assertTrue((self.out / "daypacks" / day / "session.json").exists())
            self.commit(day)
        return 0

    def test_fills_gap_in_order_and_reuses_staged_day(self):
        self.assertEqual(scheduler.catch_up(self.out, "2026-12-08", self.run_job), 0)
        self.assertEqual(self.calls, [
            ("collect", "2026-12-04"), ("ingest", "2026-12-04"),
            ("collect", "2026-12-07"), ("ingest", "2026-12-07"), ("ingest", "2026-12-08"),
        ])
        status = json.loads((self.out / "last_collection_status.json").read_bytes())
        self.assertEqual((status["day"], status["state"], status["http_requests"]),
                         ("2026-12-08", "already_collected", 0))
        self.calls.clear()
        self.assertEqual(scheduler.catch_up(self.out, "2026-12-08", self.run_job), 0)
        self.assertEqual(self.calls, [])

    def test_pending_earliest_day_stops_then_retries_from_committed_day(self):
        self.pending_day = "2026-12-07"
        self.assertEqual(scheduler.catch_up(self.out, "2026-12-08", self.run_job), 10)
        self.assertEqual(self.calls, [("collect", "2026-12-04"), ("ingest", "2026-12-04"),
                                      ("collect", "2026-12-07")])
        self.pending_day = None
        self.calls.clear()
        self.assertEqual(scheduler.catch_up(self.out, "2026-12-08", self.run_job), 0)
        self.assertEqual(self.calls, [("collect", "2026-12-07"), ("ingest", "2026-12-07"),
                                      ("ingest", "2026-12-08")])

    def test_cutoff_excludes_cached_later_packet_and_skips_weekend(self):
        self.assertEqual(scheduler.catch_up(self.out, "2026-12-06", self.run_job), 0)
        self.assertEqual(self.calls, [("collect", "2026-12-04"), ("ingest", "2026-12-04")])

    def test_rebuilds_exports_after_interrupted_ingest(self):
        self.stage("2026-12-04")
        self.commit("2026-12-04")
        (self.out / "shadow_status.json").unlink()
        self.assertEqual(scheduler.catch_up(self.out, "2026-12-04", self.run_job), 0)
        self.assertEqual(self.calls, [("ingest", "2026-12-04")])

    def test_daily_wrapper_propagates_pending_without_running_sidecar(self):
        request = JobRequest(action="DailyAll", day="2026-12-08", allow_market_http=True)
        with (patch.object(scheduler, "output_root", return_value=self.out),
              patch.object(scheduler, "catch_up", return_value=10) as catch_up,
              patch.object(ops_service.subprocess, "run") as run):
            self.assertEqual(ops_service.execute(request, scheduled_catchup=True), 10)
        self.assertEqual(catch_up.call_args.args[:2], (self.out, "2026-12-08"))
        run.assert_not_called()

    def test_offline_ingest_bounds_even_with_future_packets_on_disk(self):
        for day in ("2026-12-04", "2026-12-08"):
            self.stage(day)
        signed = {f"daypacks/{day}/session.json": "test-digest" for day in runner.BRIDGE}
        load = runner.fs.load
        with (patch.dict("os.environ", {"PHASE7A_SQLITE_WAL": "0"}),
              patch.object(runner.fs, "load", side_effect=lambda path:
                           {"artifact_sha256": signed} if path.name == "phase5a_manifest.json" else load(path)),
              patch.object(runner, "sha256_file", return_value="test-digest"),
              patch.object(runner, "bridge_parity", return_value={}),
              patch.object(runner.shared, "export", return_value={}),
              patch.object(runner.ledger, "Ledger") as ledger):
            runner.ingest(self.out, through="2026-12-04")
        book = ledger.return_value.__enter__.return_value
        self.assertEqual([call.args[0].parent.name for call in book.append.call_args_list],
                         [*runner.BRIDGE, "2026-12-04"])
        self.assertEqual(load(self.out / "bridge_acceptance.json")["market_http_requests"], 0)


if __name__ == "__main__":
    unittest.main()
