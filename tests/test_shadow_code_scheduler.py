import json
import unittest
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from backend.app.config import Settings
from backend.app.services import ops_service, shadow_scheduler as scheduler


class ShadowCodeSchedulerTests(unittest.TestCase):
    def setUp(self):
        self.out = Path(self.enterContext(TemporaryDirectory()))
        with patch.dict("os.environ", {"PHASE7A_DIR": str(self.out), "PHASE7A_OPS_LOCK": str(self.out / "ops" / "execution.lock")}):
            self.settings = Settings.from_env()
        self.run = Mock(return_value=0)

    def check(self, stamp):
        return scheduler.poll(self.settings, datetime.fromisoformat(stamp), run=self.run)

    def test_finishes_only_once_for_the_same_trading_day(self):
        receipt = self.check("2026-12-08T11:08:00+00:00")
        self.assertEqual((receipt["day"], receipt["slot"], receipt["state"]),
                         ("2026-12-08", "2026-12-08T19:00:00+08:00", "succeeded"))
        self.run.assert_called_once_with(self.settings, date(2026, 12, 8), notify_pending=False)
        self.assertIsNone(self.check("2026-12-08T22:10:00+08:00"))
        self.assertEqual(self.run.call_count, 1)

    def test_pending_and_failure_are_retried_at_later_slots(self):
        self.run.side_effect = [10, 1, 0]
        self.assertEqual(self.check("2026-12-08T19:00:01+08:00")["state"], "pending_upstream_publication")
        self.assertIsNone(self.check("2026-12-08T19:50:00+08:00"))
        self.assertEqual(self.check("2026-12-08T20:30:01+08:00")["state"], "failed")
        self.assertEqual(self.check("2026-12-08T22:00:01+08:00")["state"], "succeeded")
        self.run.assert_called_with(self.settings, date(2026, 12, 8), notify_pending=True)

    def test_restart_resumes_an_interrupted_slot(self):
        status = self.settings.ops_lock.parent / scheduler.STATUS
        status.parent.mkdir()
        status.write_text(json.dumps({"slot": "2026-12-08T19:00:00+08:00", "state": "running"}))
        self.assertEqual(self.check("2026-12-08T19:40:00+08:00")["state"], "succeeded")

    def test_missed_slots_choose_last_due_workday(self):
        receipt = self.check("2026-12-14T11:08:00+08:00")
        self.assertEqual(receipt["slot"], "2026-12-11T22:00:00+08:00")
        self.run.assert_called_once_with(self.settings, date(2026, 12, 11), notify_pending=True)

    def test_first_start_uses_existing_successful_day_until_next_slot(self):
        (self.out / "shadow_status.json").write_text(json.dumps({"latest_session": "2026-12-07"}))
        self.assertEqual(self.check("2026-12-08T11:08:00+08:00")["state"], "already_current")
        self.run.assert_not_called()
        self.assertEqual(self.check("2026-12-08T19:00:01+08:00")["state"], "succeeded")

    def test_existing_ingest_lock_leaves_slot_unclaimed(self):
        with ops_service.lock(self.settings.ops_lock):
            self.assertIsNone(self.check("2026-12-08T19:01:00+08:00"))
        self.run.assert_not_called()
        self.assertEqual(self.check("2026-12-08T19:02:00+08:00")["state"], "succeeded")


if __name__ == "__main__":
    unittest.main()
