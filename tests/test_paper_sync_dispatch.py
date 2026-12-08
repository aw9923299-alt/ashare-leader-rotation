"""Phase 26 background sync handoff and recovery."""

from dataclasses import replace
import json
import os
from pathlib import Path
import socket
import sqlite3
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend.app.config import Settings
from backend.app.services.wallet_service import isolated_sqlite_path
from core.integrity import IntegrityError
from scripts import bundle_deploy_data as bundle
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

    def test_canonical_runtime_parent_still_rejects_linked_children(self):
        root = self.settings.shadow_dir
        (root / "nested").mkdir()
        alias = root / "nested" / ".."
        settings = replace(self.settings, shadow_dir=alias)
        (root / "paper").mkdir()
        (root / "paper" / dispatch.REQUEST).touch()
        file = root / "paper" / "test.sqlite3"
        file.touch()
        self.assertEqual(dispatch.queue_dir(settings), root.resolve() / "paper")
        self.assertEqual(isolated_sqlite_path(alias, "paper", file.name, ()), file.resolve())
        (root / "paper" / dispatch.REQUEST).unlink()
        file.unlink()
        def assert_refused():
            with self.assertRaises(IntegrityError):
                dispatch.queue_dir(settings)
            with self.assertRaises(IntegrityError):
                isolated_sqlite_path(alias, "paper", file.name, ())

        try:
            (root / "paper" / dispatch.REQUEST).symlink_to(root / "outside")
            file.symlink_to(root / "outside")
        except OSError:
            linked = {root.resolve() / "paper" / dispatch.REQUEST, file.resolve()}
            with patch.object(Path, "is_symlink", lambda path: path in linked):
                assert_refused()
        else:
            assert_refused()

    def test_corrupt_queue_records_failure_and_worker_backs_off_with_cap(self):
        dispatch.enqueue(self.settings, "2026-12-07")
        directory = self.settings.shadow_dir / "paper"
        (directory / dispatch.REQUEST).write_text('{"unfinished":', encoding="utf-8")
        with patch.object(dispatch, "sync_once") as sync:
            failure = dispatch.process_pending(self.settings)
            sync.assert_not_called()
        self.assertEqual(failure["state"], "failed")
        self.assertEqual(failure["market_http_requests"], 0)
        self.assertIn("JSONDecodeError", failure["error"])
        self.assertIn("line 1", failure["error"])
        self.assertEqual(json.loads((directory / dispatch.STATUS).read_bytes()), failure)
        recovered = {"state": "succeeded", "market_http_requests": 0}
        with patch.object(dispatch, "process_pending", side_effect=[failure] * 6 + [recovered]), patch(
                "builtins.print"), patch.object(dispatch.time, "sleep", side_effect=[None] * 6 + [KeyboardInterrupt]) as sleep:
            with self.assertRaises(KeyboardInterrupt):
                dispatch.serve(self.settings)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [30, 60, 120, 240, 300, 300, 2])

    def test_bundle_snapshots_committed_paper_wal_and_ci_runs_paper_tests(self):
        root = self.settings.shadow_dir
        paper = root / "paper" / "paper_portfolios.sqlite3"
        paper.parent.mkdir()
        sqlite3.connect(root / bundle.SIGNED_LEDGER.name).close()
        db = sqlite3.connect(paper)
        self.addCleanup(db.close)
        db.executescript("PRAGMA journal_mode=WAL; CREATE TABLE sample(amount); INSERT INTO sample VALUES(123);")
        archive = root / "bundle.tar.gz"
        with patch.object(bundle, "signed_hashes", return_value={}), patch.object(
                bundle.subprocess, "check_output", return_value=b""), patch.dict(os.environ, {"PHASE7A_DIR": str(root)}):
            bundle.export_bundle(root, archive, include_runtime=True)
        with tarfile.open(archive) as tar:
            name = "deploy-runtime/shadow/paper/paper_portfolios.sqlite3"
            self.assertIn(name, tar.getnames())
            self.assertNotIn(name + "-wal", tar.getnames())
            restored = root / "restored.sqlite3"
            with tar.extractfile(name) as snapshot:
                restored.write_bytes(snapshot.read())
        check = sqlite3.connect(restored)
        try:
            self.assertEqual(check.execute("SELECT amount FROM sample").fetchone(), (123,))
        finally:
            check.close()
        repo = Path(__file__).resolve().parents[1]
        self.assertIn("**/paper/", (repo / ".dockerignore").read_text(encoding="utf-8").splitlines())
        ci = (repo / ".github/workflows/ci.yml").read_text(encoding="utf-8").split("  fullstack-contract:", 1)[1]
        self.assertIn("python -B -X utf8 -m unittest -v tests/test_paper_portfolios.py tests/test_paper_sync_dispatch.py",
                      ci.split("  lake-tests:", 1)[0])


if __name__ == "__main__":
    unittest.main()
