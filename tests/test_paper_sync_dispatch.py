"""Phase 26 background sync handoff and recovery."""

from dataclasses import replace
from pathlib import Path
import socket
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend.app.config import Settings
from scripts import sync_paper_portfolios as dispatch


class PaperSyncDispatch(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.settings = replace(Settings.from_env(), shadow_dir=root, database=root / "shadow_v7a.sqlite3",
                                api_read_only=False)

    def test_enqueue_returns_without_sync_and_processes_a_new_request_during_sync(self):
        result = {"portfolios_synced": 1, "fills_written": 2, "nav_days_written": 1, "market_http_requests": 0}

        def sync_after_enqueue(_settings):
            if not next_request:
                next_request.update(dispatch.enqueue(self.settings, "2026-12-08"))
            return result

        next_request = {}
        with patch.object(dispatch, "sync_once", side_effect=sync_after_enqueue) as sync:
            request = dispatch.enqueue(self.settings, "2026-12-07")
            sync.assert_not_called()
            self.assertEqual(request["state"], "queued")
            first = dispatch.process_pending(self.settings)
            second = dispatch.process_pending(self.settings)
            self.assertEqual(first["request_id"], request["request_id"])
            self.assertEqual(second["request_id"], next_request["request_id"])
            self.assertEqual((first["state"], first["market_http_requests"]), ("succeeded", 0))
            self.assertEqual((second["state"], second["fills_written"]), ("succeeded", 2))
            self.assertIsNone(dispatch.process_pending(self.settings))
            self.assertEqual(sync.call_count, 2)

    def test_failed_request_stays_available_for_retry(self):
        request = dispatch.enqueue(self.settings, "2026-12-07")
        with patch.object(dispatch, "sync_once", side_effect=[OSError, {"market_http_requests": 0}]):
            failed = dispatch.process_pending(self.settings)
            finished = dispatch.process_pending(self.settings)
        self.assertEqual(failed["state"], "failed")
        self.assertEqual(finished["state"], "succeeded")
        self.assertEqual(finished["request_id"], request["request_id"])

    def test_background_sync_measures_and_rejects_network_access(self):
        request = dispatch.enqueue(self.settings, "2026-12-07")

        def blocked(_settings):
            socket.getaddrinfo("example.invalid", 80)

        with patch("backend.app.services.paper_portfolio_service.sync", side_effect=blocked):
            result = dispatch.process_pending(self.settings)
        self.assertEqual(result["request_id"], request["request_id"])
        self.assertEqual((result["state"], result["market_http_requests"]), ("failed", 1))

    def test_read_only_enqueue_leaves_runtime_untouched(self):
        result = dispatch.enqueue(replace(self.settings, api_read_only=True), "2026-12-07")
        self.assertEqual(result["state"], "read_only")
        self.assertFalse((self.settings.shadow_dir / "paper").exists())


if __name__ == "__main__":
    unittest.main()
