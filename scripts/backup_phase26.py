#!/usr/bin/env python3
"""Create or independently verify an offline Phase 26 SQLite backup batch."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import file_digest, sha256
import hmac
import json
import os
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

if __package__:
    from . import phase26_storage as storage
else:
    import phase26_storage as storage


FORMAT_VERSION = 1
WITH_QUEUE = "databases_with_queue_evidence"
DB_ONLY = "databases_only"
SHA256 = re.compile(r"[0-9a-f]{64}")
REQUIRED = {storage.SHADOW, storage.PAPER}


def inventory(base):
    files = {}
    for relative in storage.CORE_TABLES:
        path = storage.database_path(base, relative)
        files[relative] = path.stat() if path.exists() else None
    return files


def queue_sample(base):
    evidence = {}
    for name in storage.QUEUE_NAMES:
        path = storage.checked_path(base, f"paper/{name}")
        if not path.exists():
            evidence[name] = None
            continue
        before = path.stat()
        raw = path.read_bytes()
        after = storage.checked_path(base, f"paper/{name}").stat()
        if not same_sample(before, after) or len(raw) != after.st_size:
            raise storage.StorageError(f"Queue changed while reading {name}; retry or use --db-only")
        try:
            storage.parse_queue(raw, name)
        except storage.StorageError as exc:
            raise storage.StorageError(f"{exc}; retry or use --db-only") from exc
        evidence[name] = (after, raw)
    return evidence


def same_sample(old, new):
    return os.path.samestat(old, new) and (old.st_mtime_ns, old.st_ctime_ns, old.st_size) == (
        new.st_mtime_ns, new.st_ctime_ns, new.st_size)


def check_queue(before, after):
    for name, prior in before.items():
        current = after[name]
        if (prior is None) != (current is None) or (
                prior is not None and (not same_sample(prior[0], current[0]) or prior[1] != current[1])):
            raise storage.StorageError(f"Queue changed during capture: {name}; retry or use --db-only")


def check_inventory(before, after):
    for relative, prior in before.items():
        current = after[relative]
        if (prior is None) != (current is None):
            raise storage.StorageError(f"Database presence changed during capture: {relative}")
        if prior is not None and not os.path.samestat(prior, current):
            raise storage.StorageError(f"Database was replaced during capture: {relative}")


def snapshot_database(source, target, timeout):
    deadline = monotonic() + timeout

    def progress(status, _remaining, _total):
        if status != sqlite3.SQLITE_DONE and monotonic() >= deadline:
            raise storage.StorageError(f"SQLite backup timed out: {source}")

    with storage.read_database(source, min(timeout, 0.25), transaction=False) as src:
        with closing(sqlite3.connect(target, timeout=min(timeout, 0.25))) as dst:
            src.backup(dst, pages=512, progress=progress, sleep=min(timeout, 0.05))
            if dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0] != "delete":
                raise storage.StorageError(f"Could not set snapshot journal mode to DELETE: {target}")


def verify_database(path, relative, timeout):
    # SQLite's header stores the write and read format at offsets 18 and 19.
    # Reject WAL-format files before opening an untrusted snapshot, including an empty WAL.
    with path.open("rb") as stream:
        header = stream.read(20)
    if header[:16] != b"SQLite format 3\x00" or header[18:20] != b"\x01\x01":
        raise storage.StorageError(f"Expected a self-contained rollback-journal SQLite snapshot: {relative}")
    with storage.read_database(path, timeout, immutable=True) as db:
        integrity = db.execute("PRAGMA integrity_check")
        first = integrity.fetchone()
        if first is None or first[0] != "ok" or integrity.fetchone() is not None:
            raise storage.StorageError(f"SQLite integrity_check failed: {relative}")
        if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise storage.StorageError(f"SQLite foreign_key_check failed: {relative}")
        storage.require_core_tables(db, relative)


def describe_file(path):
    with path.open("rb") as stream:
        return {"size_bytes": os.fstat(stream.fileno()).st_size, "sha256": file_digest(stream, "sha256").hexdigest()}


def expected_files(manifest):
    if type(manifest.get("format_version")) is not int or manifest["format_version"] != FORMAT_VERSION:
        raise storage.StorageError("Unsupported manifest format_version")
    if not isinstance(manifest.get("batch_id"), str) or not re.fullmatch(r"[0-9a-f]{32}", manifest["batch_id"]):
        raise storage.StorageError("Invalid manifest batch_id")
    if (not storage.utc_timestamp(manifest.get("started_at")) or not storage.utc_timestamp(manifest.get("finished_at"))
            or datetime.fromisoformat(manifest["started_at"]) > datetime.fromisoformat(manifest["finished_at"])
            or "release" not in manifest or not (manifest["release"] is None or isinstance(manifest["release"], str))):
        raise storage.StorageError("Invalid manifest timestamps or release")
    databases = manifest.get("databases")
    if not isinstance(databases, dict) or databases.keys() != storage.CORE_TABLES.keys():
        raise storage.StorageError("Invalid manifest database inventory")
    expected = {}
    for relative, entry in databases.items():
        if (not isinstance(entry, dict) or entry.keys() != {"required", "present"}
                or type(entry["required"]) is not bool or type(entry["present"]) is not bool
                or (relative in REQUIRED and not entry["required"]) or (entry["required"] and not entry["present"])):
            raise storage.StorageError(f"Invalid manifest database entry: {relative}")
        if entry["present"]:
            expected[f"data/{relative}"] = ("database", relative)

    mode, queue = manifest.get("capture_mode"), manifest.get("queue")
    if mode not in (WITH_QUEUE, DB_ONLY) or not isinstance(queue, dict) or queue.keys() != set(storage.QUEUE_NAMES):
        raise storage.StorageError("Invalid manifest queue inventory")
    for name, entry in queue.items():
        if mode == DB_ONLY:
            if not isinstance(entry, dict) or entry.keys() != {"observed", "present"} or (
                    entry["observed"] is not False or entry["present"] is not None):
                raise storage.StorageError(f"Invalid databases-only queue entry: {name}")
            continue
        if (not isinstance(entry, dict) or entry.keys() != {"observed", "present"}
                or entry["observed"] is not True or type(entry["present"]) is not bool):
            raise storage.StorageError(f"Invalid manifest queue entry: {name}")
        if entry["present"]:
            expected[f"evidence/paper/{name}"] = ("queue", name)
    return expected


def check_tree(batch, expected):
    files = {"manifest.json", *expected}
    folders = {p.as_posix() for name in files for p in Path(name).parents if p != Path(".")}
    pending = [batch]
    while pending:
        for path in pending.pop().iterdir():
            relative = path.relative_to(batch).as_posix()
            if relative in folders:
                pending.append(storage.checked_path(batch, relative, directory=True))
            elif relative in files:
                storage.checked_path(batch, relative)
                files.remove(relative)
            else:
                raise storage.StorageError(f"Unexpected batch entry: {relative}")
    if files:
        raise storage.StorageError(f"Missing batch files: {', '.join(sorted(files))}")


def verify_batch(batch, trusted_hash, timeout):
    if storage.is_link(batch, batch.lstat()):
        raise storage.StorageError(f"Linked batch refused: {batch}")
    batch = batch.resolve(strict=True)
    raw = storage.checked_path(batch, "manifest.json").read_bytes()
    manifest_hash = sha256(raw).hexdigest()
    if trusted_hash is not None and not hmac.compare_digest(trusted_hash, manifest_hash):
        raise storage.StorageError("Manifest SHA-256 differs from the trusted value")
    manifest = storage.parse_object(raw)
    expected = expected_files(manifest)
    recorded = manifest.get("files")
    if not isinstance(recorded, dict) or recorded.keys() != expected.keys():
        raise storage.StorageError("Manifest files do not match the declared inventory")
    check_tree(batch, expected)
    for path, (kind, name) in expected.items():
        entry = recorded[path]
        if (not isinstance(entry, dict) or entry.keys() != {"size_bytes", "sha256"}
                or type(entry["size_bytes"]) is not int or entry["size_bytes"] < 0
                or not isinstance(entry["sha256"], str) or not SHA256.fullmatch(entry["sha256"])):
            raise storage.StorageError(f"Invalid file metadata: {path}")
        file = storage.checked_path(batch, path)
        if entry != describe_file(file):
            raise storage.StorageError(f"File size or SHA-256 mismatch: {path}")
        if kind == "database":
            verify_database(file, name, timeout)
        else:
            storage.parse_queue(file.read_bytes(), name)
    return {"batch": str(batch), "batch_id": manifest["batch_id"], "manifest_sha256": manifest_hash,
            "files_verified": len(expected), "capture_mode": manifest["capture_mode"]}


def sync_directory(path):
    # Windows exposes file flushing through os.fsync but does not support directory fds here.
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def flush_batch(stage):
    for path, _, files in os.walk(stage, topdown=False):
        path = Path(path)
        for name in files:
            with (path / name).open("r+b") as stream:
                os.fsync(stream.fileno())
        sync_directory(path)


def create_batch(args):
    base = args.root.resolve(strict=True)
    if not base.is_dir():
        raise storage.StorageError(f"Runtime root is not a directory: {base}")
    dest_base = args.dest.resolve()
    started = datetime.now(timezone.utc)
    batch_id = uuid4().hex
    required = REQUIRED | {relative for relative, needed in ((storage.WALLET, args.require_wallet),
                                                             (storage.OBSERVER, args.require_observer)) if needed}
    before = inventory(base)
    for relative in sorted(required):
        if before[relative] is None:
            raise storage.StorageError(f"Required database is absent: {relative}")
    queue = None if args.db_only else queue_sample(base)
    dest_base.mkdir(parents=True, exist_ok=True, mode=0o700)
    dest_base = dest_base.resolve(strict=True)
    name = f"{started:%Y%m%dT%H%M%SZ}-{batch_id}"
    batch = storage.checked_path(dest_base, name, directory=True)
    with TemporaryDirectory(prefix=".phase26-", dir=dest_base) as temp:
        stage = Path(temp)
        manifest = dict(format_version=FORMAT_VERSION, batch_id=batch_id, started_at=started.isoformat(),
                        release=args.release, capture_mode=DB_ONLY if args.db_only else WITH_QUEUE,
                        databases={rel: {"present": info is not None, "required": rel in required} for rel, info in before.items()},
                        queue={}, files={})
        for relative, info in before.items():
            if info is not None:
                path = f"data/{relative}"
                target = storage.checked_path(stage, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                snapshot_database(storage.database_path(base, relative), target, args.timeout)
                manifest["files"][path] = describe_file(target)

        for name in storage.QUEUE_NAMES:
            sample = None if queue is None else queue[name]
            manifest["queue"][name] = {"observed": queue is not None, "present": None if queue is None else sample is not None}
            if sample is not None:
                path = f"evidence/paper/{name}"
                target = storage.checked_path(stage, path)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(sample[1])
                manifest["files"][path] = describe_file(target)
        manifest["finished_at"] = datetime.now(timezone.utc).isoformat()
        raw = (json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
        storage.checked_path(stage, "manifest.json").write_bytes(raw)
        result = verify_batch(stage, sha256(raw).hexdigest(), args.timeout)
        flush_batch(stage)
        if queue is not None:
            check_queue(queue, queue_sample(base))
        check_inventory(before, inventory(base))
        stage.rename(batch)
        sync_directory(dest_base)
    return result | {"batch": str(batch)}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="Capture and publish a backup")
    runtime = os.environ.get("PHASE7A_DIR")
    create.add_argument("--root", type=Path, default=runtime, required=not runtime, help="Runtime root (or PHASE7A_DIR)")
    create.add_argument("--dest", type=Path, required=True, help="Directory for published batches")
    create.add_argument("--timeout", type=storage.parse_timeout, default=30.0, help="SQLite backup timeout in seconds per database")
    create.add_argument("--release", help="Release or image label stored in the manifest")
    create.add_argument("--require-wallet", action="store_true")
    create.add_argument("--require-observer", action="store_true")
    create.add_argument("--db-only", action="store_true", help="Rescue databases without inspecting queue files")
    verify = commands.add_parser("verify", help="Verify a batch without opening the runtime")
    verify.add_argument("batch", type=Path)
    verify.add_argument("--manifest-sha256", type=str.lower, help="Trusted manifest SHA-256 obtained separately")
    args = parser.parse_args(argv)
    try:
        if args.command == "create":
            result = create_batch(args)
        else:
            if args.manifest_sha256 is not None and not SHA256.fullmatch(args.manifest_sha256):
                raise storage.StorageError("Expected a 64-digit manifest SHA-256")
            result = verify_batch(args.batch, args.manifest_sha256, 30.0)
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as exc:
        print(json.dumps({"status": "error", "error": str(exc), "market_http_requests": 0}, ensure_ascii=False))
        return 1
    print(json.dumps({"status": "ok", "market_http_requests": 0} | result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
