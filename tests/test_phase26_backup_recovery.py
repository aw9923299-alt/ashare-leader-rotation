"""Offline backup, interrupted consumption and recovery against isolated SQLite ledgers."""

from contextlib import closing, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from backend.app.config import ROOT, Settings
from backend.app.phase26_schemas import PaperCreate
from backend.app.services import paper_portfolio_service as paper, wallet_service as wallet
from backend.app.services.paper_market import Bar, Market, Model, Signal, Target
from backend.app.services.phase19_offline import forbid_http
from research.pit import multi_shadow_ledger as shadow
from research.v2 import phase15_three_pillar_observer as observer
from scripts import sync_paper_portfolios as dispatch


PAPER = Path("paper/paper_portfolios.sqlite3")
SHADOW = Path("shadow_v7a.sqlite3")
WALLET = Path("wallet/wallet_user.sqlite3")
OBSERVER = Path("observer_v15/observer_v15.sqlite3")
DAYS = ("2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09")
CODE = "600001.SH"
MODEL = "THREE_PILLAR_V3"
CHECKS = {"nav_equation", "cash_from_fills", "position_from_fills", "fills_without_rebalance",
          "cursor_vs_nav", "duplicate_active_defaults", "foreign_keys"}


def settings_at(root):
    return replace(Settings.from_env(), shadow_dir=root, database=root / SHADOW, api_read_only=False)


def market_at(days):
    model = Model(MODEL, [Signal(DAYS[0], (Target(CODE, CODE, "stock", .8),))], dict.fromkeys(DAYS, 100.0))
    return Market(list(days), {MODEL: model}, {(day, CODE): Bar(1000, 1000, 1100, 900) for day in DAYS}, {},
                  membership={(day, CODE): True for day in DAYS})


def crash_worker(root, where):
    """Child exits without finally blocks or a SQLite close at the injected boundary."""
    save_fill, write_json = paper.save_fill, dispatch.write_json

    def write_fill(*args):
        save_fill(*args)
        os._exit(71 if audit["market_http_requests"] == 0 else 74)

    def write_status(path, result):
        if result.get("state") == "succeeded":
            os._exit(72 if result["market_http_requests"] == 0 else 74)
        write_json(path, result)

    with forbid_http() as audit, patch.object(paper, "load_market", return_value=market_at(DAYS[:2])):
        if where == "before_commit":
            with patch.object(paper, "save_fill", side_effect=write_fill):
                dispatch.process_pending(settings_at(Path(root)))
        else:
            with patch.object(dispatch, "write_json", side_effect=write_status):
                dispatch.process_pending(settings_at(Path(root)))
    raise SystemExit(73)


class Phase26Recovery(unittest.TestCase):
    def setUp(self):
        self.work = Path(self.enterContext(TemporaryDirectory()))
        self.root = self.work / "runtime"
        self.root.mkdir()
        self.dest = self.work / "backups"
        self.settings = settings_at(self.root)
        self.audit = self.enterContext(forbid_http())
        self.market = market_at(DAYS[:1])
        self.enterContext(patch.object(paper, "load_market", return_value=self.market))

    def tearDown(self):
        self.assertEqual(self.audit["market_http_requests"], 0)

    def prepare(self, *, wallet_and_observer=True, buy=False):
        definitions = {SHADOW: shadow.SCHEMA}
        if wallet_and_observer:
            definitions.update({WALLET: wallet.SCHEMA, OBSERVER: observer.SCHEMA})
        for relative, schema in definitions.items():
            path = self.root / relative
            path.parent.mkdir(exist_ok=True)
            with closing(sqlite3.connect(path)) as db:
                db.executescript(schema)
        self.add_sessions(DAYS[:2])
        if wallet_and_observer:
            with closing(sqlite3.connect(self.root / OBSERVER)) as db, db:
                db.executemany("INSERT INTO daily VALUES (?,?,450000,10000,10000,0)",
                               [(DAYS[0], observer.PRIMARY), (DAYS[1], observer.V3)])
        if buy:
            self.market.days.append(DAYS[1])
        payload = PaperCreate(name="recovery fixture", model_key=MODEL, initial_cash_cents=1_000_000,
                              auto_rebalance=True, execute_immediately=buy)
        return paper.create(self.settings, payload)["portfolio"]["id"]

    def add_sessions(self, days):
        with closing(sqlite3.connect(self.root / SHADOW)) as db, db:
            db.executemany("INSERT INTO sessions VALUES (?,'fixture','fixture','','{}','{}','{}','{}')",
                           [(day,) for day in days])

    def child(self, code, *args):
        # Deny and measure outgoing network calls in subprocesses as well as the test process.
        guarded = ("import sys\nfrom backend.app.services.phase19_offline import forbid_http\n"
                   "with forbid_http() as audit:\n try:\n  exec(sys.argv.pop(1))\n"
                   " finally:\n  if audit['market_http_requests']: raise SystemExit(74)\n")
        return subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", guarded, code, *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True, encoding="utf-8", timeout=60)

    def cli(self, script, *args, expected=0):
        call = self.child("import runpy; from pathlib import Path; sys.argv.pop(0); "
                          "sys.path.insert(0, str(Path(sys.argv[0]).parent)); runpy.run_path(sys.argv[0], run_name='__main__')",
                          ROOT / "scripts" / f"{script}.py", *args)
        self.assertEqual(call.returncode, expected, call.stdout + call.stderr)
        data = json.loads(call.stdout)
        self.assertEqual(data["market_http_requests"], 0)
        return data

    def backup_args(self):
        return ("create", "--root", self.root, "--dest", self.dest, "--release", "test-release", "--timeout", "3")

    def create_backup(self, *args):
        result = self.cli("backup_phase26", *self.backup_args(), *args)
        batch = Path(result["batch"])
        raw = (batch / "manifest.json").read_bytes()
        self.assertEqual(result["manifest_sha256"], sha256(raw).hexdigest())
        return batch, result["manifest_sha256"], json.loads(raw)

    def diagnose(self, root=None, *, expected=0):
        return self.cli("diagnose_paper", "--root", root or self.root, "--digest", expected=expected)

    def assert_clean_ledger(self, data):
        self.assertEqual(data["mismatch_counts"], dict.fromkeys(CHECKS, 0))

    def process(self, settings=None):
        result = dispatch.process_pending(settings or self.settings)
        self.assertEqual((result["state"], result["market_http_requests"]), ("succeeded", 0))
        return result

    def test_wal_only_committed_rows_and_independent_verify_detects_tamper(self):
        self.prepare()
        request = dispatch.enqueue(self.settings, DAYS[0])
        self.assertEqual(request["market_http_requests"], 0)
        self.process()
        queue = {name: (self.root / "paper" / name).read_bytes() for name in (dispatch.REQUEST, dispatch.STATUS)}
        with closing(sqlite3.connect(self.root / PAPER)) as writer, closing(sqlite3.connect(self.root / PAPER)) as pending:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("UPDATE paper_portfolios SET notes='committed'")
            writer.commit()
            self.assertGreater((self.root / (str(PAPER) + "-wal")).stat().st_size, 32)
            pending.execute("UPDATE paper_portfolios SET notes='uncommitted'")
            batch, trusted, manifest = self.create_backup("--require-wallet", "--require-observer")
            with closing(sqlite3.connect(batch / "data" / PAPER)) as db:
                self.assertEqual(db.execute("SELECT notes FROM paper_portfolios").fetchone(), ("committed",))
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
        self.root.rename(self.work / "retired")
        self.assertEqual(manifest["release"], "test-release")
        self.assertEqual(manifest["capture_mode"], "databases_with_queue_evidence")
        self.assertEqual({p.relative_to(batch / "data") for p in (batch / "data").rglob("*") if p.is_file()},
                         {SHADOW, PAPER, WALLET, OBSERVER})
        for name, raw in queue.items():
            self.assertEqual((batch / "evidence/paper" / name).read_bytes(), raw)
        self.cli("backup_phase26", "verify", batch, "--manifest-sha256", trusted)
        self.cli("backup_phase26", "verify", batch, "--manifest-sha256", "0" * 64, expected=1)
        for path in (batch / "data" / PAPER, batch / "evidence/paper" / dispatch.STATUS):
            with self.subTest(file=path.name):
                raw = path.read_bytes()
                path.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
                self.cli("backup_phase26", "verify", batch, "--manifest-sha256", trusted, expected=1)
                path.write_bytes(raw)
        extra = batch / "data/paper/sync_status.json"
        extra.write_bytes(queue[dispatch.STATUS])
        self.cli("backup_phase26", "verify", batch, expected=1)
        extra.unlink()
        (batch / "evidence/paper" / dispatch.STATUS).unlink()
        self.cli("backup_phase26", "verify", batch, expected=1)

    def test_verify_checks_sqlite_and_queue_even_if_file_hashes_match(self):
        self.prepare()
        dispatch.enqueue(self.settings, DAYS[0])
        batch, _, manifest = self.create_backup()
        snapshot = batch / "data" / PAPER
        original = snapshot.read_bytes()

        def rehash(relative):
            raw = (batch / relative).read_bytes()
            manifest["files"][relative] = {"size_bytes": len(raw), "sha256": sha256(raw).hexdigest()}
            manifest_path = batch / "manifest.json"
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            return sha256(manifest_path.read_bytes()).hexdigest()

        for statement, error in (
                ("DROP TABLE paper_rebalances", "missing core tables"),
                ("INSERT INTO paper_positions VALUES ('orphan','code','name','stock',100,100,'2026-11-02')",
                 "foreign_key_check"),
                ("PRAGMA journal_mode=WAL", "self-contained rollback-journal")):
            with self.subTest(statement=statement):
                with closing(sqlite3.connect(snapshot)) as db, db:
                    db.execute(statement)
                trusted = rehash(f"data/{PAPER.as_posix()}")
                failed = self.cli("backup_phase26", "verify", batch, "--manifest-sha256", trusted, expected=1)
                self.assertIn(error, failed["error"])
                self.assertFalse(Path(f"{snapshot}-wal").exists())
                self.assertFalse(Path(f"{snapshot}-shm").exists())
                snapshot.write_bytes(original)
        rehash(f"data/{PAPER.as_posix()}")
        queue_relative = f"evidence/paper/{dispatch.REQUEST}"
        (batch / queue_relative).write_bytes(b'{"request_id":"invalid","day":"not-a-date"}')
        trusted = rehash(queue_relative)
        failed = self.cli("backup_phase26", "verify", batch, "--manifest-sha256", trusted, expected=1)
        self.assertIn(dispatch.REQUEST, failed["error"])

    def test_queue_damage_db_only_and_optional_databases(self):
        self.prepare()
        dispatch.enqueue(self.settings, DAYS[0])
        self.process()
        status = self.root / "paper" / dispatch.STATUS
        for bad in (b'{"state":', b'{"state":"succeeded"}'):
            status.write_bytes(bad)
            self.cli("backup_phase26", *self.backup_args(), expected=1)
            self.assertEqual(list(self.dest.glob("*")), [])
        batch, _, manifest = self.create_backup("--db-only", "--require-wallet", "--require-observer")
        self.assertEqual(manifest["capture_mode"], "databases_only")
        self.assertEqual(manifest["queue"], {name: {"observed": False, "present": None}
                                             for name in (dispatch.REQUEST, dispatch.STATUS)})
        self.assertEqual({p.relative_to(batch / "data") for p in (batch / "data").rglob("*") if p.is_file()},
                         {SHADOW, PAPER, WALLET, OBSERVER})
        self.assertFalse((batch / "evidence").exists())
        self.cli("backup_phase26", "verify", batch)
        (self.root / WALLET).unlink()
        (self.root / OBSERVER).unlink()
        for flag in ("--require-wallet", "--require-observer"):
            self.cli("backup_phase26", *self.backup_args(), "--db-only", flag, expected=1)
        _, _, optional = self.create_backup("--db-only")
        for path in (WALLET, OBSERVER):
            self.assertFalse(optional["databases"][path.as_posix()]["present"])

    def test_capture_rejects_queue_generations_and_database_replacement(self):
        from scripts import backup_phase26 as backup

        self.prepare()
        dispatch.enqueue(self.settings, DAYS[0])
        original = backup.snapshot_database

        def inject(after_first, *options):
            def snapshot(src, *args, **kwargs):
                original(src, *args, **kwargs)
                if src.name == SHADOW.name:
                    after_first()

            with patch.object(backup, "snapshot_database", side_effect=snapshot), redirect_stdout(StringIO()):
                self.assertEqual(backup.main([*map(str, self.backup_args()), *options]), 1)
            self.assertEqual(list(self.dest.glob("*")), [])

        inject(lambda: dispatch.enqueue(self.settings, DAYS[1]))
        inject((self.root / WALLET).unlink, "--db-only")

        def replace_source():
            incoming = self.work / "shadow-copy"
            shutil.copyfile(self.root / SHADOW, incoming)
            incoming.replace(self.root / SHADOW)

        inject(replace_source, "--db-only")

    def test_abrupt_exit_before_commit_and_after_commit_before_receipt(self):
        self.prepare()
        before = self.diagnose()["digest"]
        request = dispatch.enqueue(self.settings, DAYS[1])
        self.market.days.append(DAYS[1])
        source = Path(__file__).resolve()
        command = "import runpy; runpy.run_path(sys.argv[1])['crash_worker'](*sys.argv[2:])"
        crash = self.child(command, source, self.root, "before_commit")
        self.assertEqual(crash.returncode, 71, crash.stderr)
        rolled_back = self.diagnose()
        self.assertEqual(rolled_back["digest"], before)
        self.assertEqual(rolled_back["queue"]["state"], "running")
        self.assertEqual(rolled_back["portfolios"][0]["pending_sessions"], 1)
        self.assertEqual((recovered := self.process())["fills_written"], 1)
        self.assertEqual(recovered["request_id"], request["request_id"])

        # Re-run that same transaction from its unfilled starting state in another runtime.
        first_root = self.root
        self.root = self.work / "second-runtime"
        self.root.mkdir()
        self.settings = settings_at(self.root)
        self.market.days[:] = DAYS[:1]
        self.prepare()
        request = dispatch.enqueue(self.settings, DAYS[1])
        self.market.days.append(DAYS[1])
        crash = self.child(command, source, self.root, "after_commit")
        self.assertEqual(crash.returncode, 72, crash.stderr)
        committed = self.diagnose()
        self.assertEqual(committed["queue"]["state"], "running")
        self.assertEqual(committed["portfolios"][0]["fill_count"], 1)
        retried = self.process()
        self.assertEqual((retried["request_id"], retried["fills_written"]), (request["request_id"], 0))
        self.assertEqual(self.diagnose()["digest"], committed["digest"])
        self.assertEqual(self.diagnose(first_root)["portfolios"][0]["fill_count"], 1)

    def test_old_snapshot_with_new_success_skips_then_new_request_recovers(self):
        self.prepare()
        batch, trusted, _ = self.create_backup()
        self.cli("backup_phase26", "verify", batch, "--manifest-sha256", trusted)
        old_request = dispatch.enqueue(self.settings, DAYS[1])
        self.market.days.append(DAYS[1])
        self.assertEqual(self.process()["fills_written"], 1)
        restored = self.work / "restore"
        shutil.copytree(batch / "data", restored)
        for name in (dispatch.REQUEST, dispatch.STATUS):
            shutil.copyfile(self.root / "paper" / name, restored / "paper" / name)
        settings = settings_at(restored)
        self.assertIsNone(dispatch.process_pending(settings))
        stale = self.diagnose(restored)
        self.assertEqual(stale["queue"]["generation"], "matched")
        self.assertEqual(stale["queue"]["state"], "succeeded")
        self.assertEqual(stale["portfolios"][0]["fill_count"], 0)
        self.assertEqual(stale["portfolios"][0]["pending_sessions"], 1)

        quarantine = self.work / "quarantine"
        quarantine.mkdir()
        for name in (dispatch.REQUEST, dispatch.STATUS, dispatch.LOCK):
            (restored / "paper" / name).rename(quarantine / name)
        fresh = dispatch.enqueue(settings, DAYS[1])
        self.assertNotEqual(fresh["request_id"], old_request["request_id"])
        self.assertEqual(self.process(settings)["fills_written"], 1)
        after = self.diagnose(restored)
        self.assertEqual(after["portfolios"][0]["pending_sessions"], 0)
        self.assert_clean_ledger(after)
        dispatch.enqueue(settings, DAYS[1])
        self.assertEqual(self.process(settings)["fills_written"], 0)
        self.assertEqual(self.diagnose(restored)["digest"], after["digest"])

    def test_corporate_actions_diagnosis_and_full_backup_restore_digest(self):
        self.prepare(buy=True)
        self.market.events[CODE] = [
            {"day": DAYS[2], "kind": "ex", "cash_per_share": 1},
            {"day": DAYS[3], "kind": "ex", "shares_per_share": 1},
        ]
        self.market.delisted[CODE] = DAYS[5]
        self.market.bars[DAYS[2], CODE] = Bar(900, 900, 990, 810)
        for day in DAYS[3:5]:
            self.market.bars[day, CODE] = Bar(450, 450, 495, 405)
        self.add_sessions(DAYS[2:])
        self.market.days.extend(DAYS[2:5])
        dispatch.enqueue(self.settings, DAYS[4])
        self.process()
        self.assert_clean_ledger(self.diagnose())  # Shares doubled and are still held.
        self.market.days.append(DAYS[5])
        dispatch.enqueue(self.settings, DAYS[5])
        self.assertEqual(self.process()["fills_written"], 1)
        with paper.connection(self.settings) as db:
            self.assertEqual([tuple(r) for r in db.execute(
                "SELECT action_type,cash_delta_cents,tax_cents,shares_delta FROM paper_corporate_actions ORDER BY day")],
                [("dividend", 64_000, 16_000, 0), ("bonus", 0, 0, 800), ("delist", 720_000, 0, -1600)])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM paper_positions").fetchone()[0], 0)
        original = self.diagnose()
        self.assert_clean_ledger(original)
        self.assertEqual(original["schema"]["version"], "six_table")
        self.assertIn("paper_corporate_actions", original["digest"]["tables"])
        self.assertEqual(original["coverage"]["observer_latest_by_route"],
                         {observer.PRIMARY: DAYS[0], observer.V3: DAYS[1]})
        portfolio, = original["portfolios"]
        self.assertEqual((portfolio["missing_nav_days"], portfolio["pending_sessions"],
                          portfolio["provisional_nav_days"], portfolio["fill_count"]), (0, 0, 0, 2))
        batch, trusted, _ = self.create_backup("--require-wallet", "--require-observer")
        self.cli("backup_phase26", "verify", batch, "--manifest-sha256", trusted)
        restored = self.work / "new-runtime"
        shutil.copytree(batch / "data", restored)
        actual = self.diagnose(restored)
        self.assertEqual(actual["digest"], original["digest"])
        self.assert_clean_ledger(actual)
        self.assertEqual(actual["queue"]["request"]["file"], "absent")
        with closing(sqlite3.connect(restored / PAPER)) as db, db:
            db.execute("UPDATE paper_portfolios SET cash_cents=cash_cents+1")
        broken = self.diagnose(restored, expected=1)
        self.assertEqual(broken["mismatch_counts"]["cash_from_fills"], 1)
        self.assertNotEqual(broken["digest"], original["digest"])

    def test_legacy_five_table_database_is_unchanged_and_missing_is_reported(self):
        self.assertEqual(self.diagnose()["file"], "absent")
        self.assertEqual(list(self.root.iterdir()), [])
        self.prepare(buy=True)
        source = self.root / PAPER
        with closing(sqlite3.connect(source)) as db, db:
            db.executescript("""
                DROP INDEX paper_default_suite_active;
                ALTER TABLE paper_portfolios DROP COLUMN is_default_suite;
                ALTER TABLE paper_portfolios DROP COLUMN auto_rebalance_since;
                ALTER TABLE paper_rebalances DROP COLUMN status;
                ALTER TABLE paper_rebalances DROP COLUMN retry_codes;
                ALTER TABLE paper_nav_daily DROP COLUMN is_provisional;
                DROP TABLE paper_corporate_actions;
                PRAGMA user_version=0;
            """)
        before = sha256(source.read_bytes()).hexdigest()
        (self.root / "paper" / dispatch.REQUEST).write_bytes(b"{bad")
        data = self.diagnose()
        self.assert_clean_ledger(data)
        self.assertEqual(data["queue"]["request"]["file"], "invalid")
        self.assertEqual(data["schema"]["version"], "five_table")
        portfolio, = data["portfolios"]
        for field in ("default_flag", "auto_rebalance_since", "provisional_nav_days"):
            self.assertIsNone(portfolio[field])
        self.assertIsNone(portfolio["rebalance_status_counts"])
        self.assertNotIn("paper_corporate_actions", data["digest"]["tables"])
        self.assertEqual(sha256(source.read_bytes()).hexdigest(), before)
        batch, trusted, _ = self.create_backup("--db-only")
        self.cli("backup_phase26", "verify", batch, "--manifest-sha256", trusted)

    def test_diagnose_reports_queue_mismatch_skips_and_nav_coverage(self):
        self.prepare(buy=True)
        self.market.days.extend(DAYS[2:4])
        self.add_sessions(DAYS[2:])
        dispatch.enqueue(self.settings, DAYS[3])
        self.process()
        status = self.root / "paper" / dispatch.STATUS
        raw = json.loads(status.read_bytes())
        raw["skipped"] = {"example": "missing quote"}
        status.write_text(json.dumps(raw), encoding="utf-8")
        dispatch.enqueue(self.settings, DAYS[5])
        with closing(sqlite3.connect(self.root / PAPER)) as db, db:
            db.execute("DELETE FROM paper_nav_daily WHERE day=?", (DAYS[2],))
            db.execute("UPDATE paper_nav_daily SET is_provisional=1 WHERE day=?", (DAYS[3],))
        data = self.diagnose()
        found, = data["portfolios"]
        self.assertEqual((found["missing_nav_days"], found["first_missing_nav_days"], found["pending_sessions"],
                          found["provisional_nav_days"]), (1, [DAYS[2]], 2, 1))
        self.assertEqual((data["queue"]["generation"], data["queue"]["skipped"]), ("mismatched", raw["skipped"]))
        with patch.object(dispatch, "sync_once", side_effect=RuntimeError("simulated")):
            self.assertEqual(dispatch.process_pending(self.settings)["market_http_requests"], 0)
        failed = self.diagnose()["queue"]
        self.assertEqual((failed["generation"], failed["state"]), ("matched", "failed"))

    def test_normalized_parent_and_hardlinked_database_or_snapshot(self):
        self.prepare()
        alias = self.root / "paper/.."
        self.diagnose(alias)
        created = self.cli("backup_phase26", "create", "--root", alias, "--dest", self.dest)
        batch = Path(created["batch"])
        alias_file = self.work / "hardlink"
        os.link(self.root / PAPER, alias_file)
        self.diagnose(expected=1)
        self.cli("backup_phase26", *self.backup_args(), expected=1)
        alias_file.unlink()
        os.link(batch / "data" / PAPER, alias_file)
        self.cli("backup_phase26", "verify", batch, expected=1)

    def test_symlink_parent_is_allowed_but_linked_children_are_rejected(self):
        self.prepare()

        def link_dir(alias, target):
            try:
                alias.symlink_to(target, target_is_directory=True)
            except OSError:
                if os.name != "nt":
                    raise
                subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(alias), str(target)],
                               capture_output=True, timeout=15, check=True)

        alias = self.work / "runtime-alias"
        link_dir(alias, self.root)
        self.diagnose(alias)
        dest_alias = self.work / "backup-alias"
        self.dest.mkdir()
        link_dir(dest_alias, self.dest)
        made = self.cli("backup_phase26", "create", "--root", alias, "--dest", dest_alias)
        batch = Path(made["batch"])
        self.cli("backup_phase26", "verify", dest_alias / batch.name)
        snap = (batch / "data" / PAPER).parent
        real_snapshot = self.work / "original-snapshot"
        snap.rename(real_snapshot)
        link_dir(snap, real_snapshot)
        self.cli("backup_phase26", "verify", batch, expected=1)
        real_paper = self.root / "real-paper"
        (self.root / PAPER).parent.rename(real_paper)
        link_dir((self.root / PAPER).parent, real_paper)
        self.diagnose(alias, expected=1)
        self.cli("backup_phase26", *self.backup_args(), expected=1)

    def test_file_symlink_refused(self):
        self.prepare()
        source = self.root / PAPER
        moved = source.with_suffix(".source")
        source.rename(moved)
        try:
            source.symlink_to(moved)
        except OSError as exc:
            if os.name != "nt" or exc.winerror != 1314:
                raise
            # Windows CI runners without SeCreateSymbolicLinkPrivilege can still test the path check.
            from scripts import phase26_storage as storage

            real_is_symlink = Path.is_symlink
            moved.rename(source)
            with patch.object(Path, "is_symlink", lambda path: path == source or real_is_symlink(path)):
                with self.assertRaisesRegex(storage.StorageError, "Linked path"):
                    storage.database_path(self.root.resolve(), PAPER.as_posix())
        else:
            self.diagnose(expected=1)
            self.cli("backup_phase26", *self.backup_args(), expected=1)

    def test_bootstrap_receipt_records_success_and_failure_between_commits(self):
        self.prepare()
        self.market.days.append(DAYS[1])
        request = dispatch.enqueue(self.settings, DAYS[1])
        request_path = self.root / "paper" / dispatch.REQUEST
        raw = request_path.read_bytes()
        directory = self.root / "paper/bootstrap_receipts"
        args = ["sync_paper_portfolios", "--bootstrap-default", "--capital", "210000", "--start-mode", "latest"]
        with patch.object(dispatch.Settings, "from_env", return_value=self.settings), patch.object(sys, "argv", args):
            with patch.object(paper, "sync", side_effect=RuntimeError("before second commit")), self.assertRaises(RuntimeError):
                dispatch.main()
            failed, = [json.loads(p.read_bytes()) for p in directory.glob("*.json")]
            self.assertEqual((failed["exit_code"], failed["bootstrap"]["state"], failed["sync"]["state"]),
                             (1, "succeeded", "failed"))
            self.assertEqual(failed["bootstrap"]["result"]["created_count"], 1)
            with redirect_stdout(StringIO()) as stdout:
                dispatch.main()
        result = json.loads(stdout.getvalue())
        self.assertEqual((result["existing_count"], result["market_http_requests"]), (1, 0))
        self.assertNotIn("run_id", result)
        receipts = [json.loads(p.read_bytes()) for p in directory.glob("*.json")]
        self.assertEqual(len({row["run_id"] for row in receipts}), 2)
        success, = [row for row in receipts if row["exit_code"] == 0]
        self.assertEqual(success["parameters"], {"capital": 210000, "start_mode": "latest"})
        self.assertEqual(success["bootstrap"]["result"]["items"], result["items"])
        self.assertEqual(success["sync"]["result"], result["sync"])
        self.assertTrue(all(row["market_http_requests"] == 0 for row in receipts))
        self.assertEqual(request_path.read_bytes(), raw)
        self.assertEqual(json.loads(raw)["request_id"], request["request_id"])
        self.assertFalse((self.root / "paper" / dispatch.STATUS).exists())


if __name__ == "__main__":
    unittest.main()
