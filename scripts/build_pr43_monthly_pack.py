#!/usr/bin/env python3
"""Build, verify and archive journal-bound PR43 monthly input packs offline."""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from research.pit.pit_dataset import writer_lock
from research.v2.phase25_forward_ledger import canonical, digest
from research.v2.phase25_forward_pack import FILES, MAX_INPUT, build_pack, identity, parse_json, verify_pack
from research.v2.phase25_forward_registration import ACTIVATION, DIGEST, PROOF_DIR, PROOF_FILES, safe_bytes
from research.v2.phase25_turnover_forward import OUT, ROOT, RunStore


def backup_handoff(run_id, month, commit_sha256):
    release = f"pr43-{run_id}-{month}-{commit_sha256}"
    return dict(release=release, batch_contents="Phase 26 database backup plus separately stored PR43 evidence bundle",
                create=["scripts/backup_phase26.py", "create", "--root", "<isolated_phase26_runtime>",
                        "--dest", "<phase26_backup_dir>", "--release", release],
                verify=["scripts/backup_phase26.py", "verify", "<batch>", "--manifest-sha256", "<trusted_sha256>"])


def verify_backup(tool, batch, trusted, release):
    if not batch or not tool or not trusted or not DIGEST.fullmatch(trusted.lower()):
        raise ValueError("Archive linking needs a Phase 26 verifier, batch and independently recorded manifest SHA-256")
    manifest_path = batch / "manifest.json"
    raw = safe_bytes(manifest_path)
    if sha256(raw).hexdigest() != trusted.lower() or parse_json(raw).get("release") != release:
        raise ValueError("Phase 26 batch does not bind this PR43 month and commit")
    tool = tool.resolve(strict=True)
    if tool.name != "backup_phase26.py":
        raise ValueError("Pass the Phase 26 backup_phase26.py verifier")
    guarded = (
        "import runpy, sys\n"
        "from pathlib import Path\n"
        "script = Path(sys.argv.pop(1))\n"
        "sys.path[:0] = [str(script.parent), str(script.parent.parent)]\n"
        "from backend.app.services.phase19_offline import forbid_http\n"
        "with forbid_http() as audit:\n"
        "    try:\n"
        "        runpy.run_path(str(script), run_name='__main__')\n"
        "    finally:\n"
        "        if audit['market_http_requests']:\n"
        "            raise SystemExit(74)\n"
    )
    completed = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", guarded, str(tool), "verify",
                                str(batch.resolve(strict=True)), "--manifest-sha256", trusted.lower()],
                               cwd=tool.parent.parent, capture_output=True, timeout=90, check=False)
    if completed.returncode:
        message = (completed.stdout or completed.stderr).decode("utf-8", "replace").strip()
        raise ValueError(f"Phase 26 backup verification failed: {message}")
    result = parse_json(completed.stdout)
    if result.get("manifest_sha256") != trusted.lower() or result.get("market_http_requests") != 0:
        raise ValueError("Phase 26 verifier did not confirm the pinned batch")
    return raw


def archive(store, pack, trusted, dest, *, phase26_tool, batch, batch_sha):
    _, receipt = verify_pack(store, pack, trusted, committed=True)
    link = backup_handoff(store.path.name, receipt["month"], receipt["commit_sha256"])
    backup = verify_backup(phase26_tool, batch, batch_sha, link["release"])
    pack = Path(pack)
    known_files = {f"pack/{name}": safe_bytes(pack / name, MAX_INPUT) for name in (*FILES, "manifest.json")}
    known_files["lock.json"] = safe_bytes(store.path / "lock.json")
    name = f"commit-{receipt['sequence']:08d}.json"
    known_files[name] = safe_bytes(store.path / name, 2 * MAX_INPUT)
    copied_manifest = parse_json(known_files["pack/manifest.json"])
    committed = parse_json(known_files[name])
    if (sha256(known_files["pack/manifest.json"]).hexdigest() != receipt["manifest_sha256"]
            or any(identity(known_files[f"pack/{leaf}"]) != copied_manifest["files"][leaf] for leaf in FILES)
            or sha256(known_files["lock.json"]).hexdigest() != copied_manifest["lock_sha256"]
            or committed["commit_sha256"] != receipt["commit_sha256"]
            or digest({k: v for k, v in committed.items() if k != "commit_sha256"}) != receipt["commit_sha256"]):
        raise ValueError("Archive sources changed after verification")
    known_files["phase26-manifest.json"] = backup
    if not store.synthetic:
        known_files[ACTIVATION] = safe_bytes(store.path / ACTIVATION)
        known_files.update({f"{PROOF_DIR}/{name}": safe_bytes(store.path / PROOF_DIR / name) for name in PROOF_FILES})
    dest = dest.resolve()
    protected = (ROOT / "data", ROOT / "reports")
    if dest.is_relative_to(batch.resolve()) or any(dest.is_relative_to(path) for path in protected):
        raise ValueError("The PR43 evidence archive must be outside the checkout data, reports and Phase 26 batch")
    dest.mkdir(parents=True, exist_ok=True)
    target = dest / f"{store.path.name}-{receipt['month']}"
    manifest = dict(format="pr43-forward-archive-v1", run_id=store.path.name, synthetic=store.synthetic,
                    month=receipt["month"], sequence=receipt["sequence"],
                    previous_commit_sha256=receipt["previous_sha256"], previous_state_sha256=receipt["pre_state_sha256"],
                    commit_sha256=receipt["commit_sha256"], state_sha256=receipt["state_sha256"],
                    pack_manifest_sha256=receipt["manifest_sha256"], phase26_manifest_sha256=batch_sha.lower(),
                    phase26_release=link["release"], files={name: identity(raw) for name, raw in known_files.items()})
    manifest_raw = canonical(manifest)
    if target.exists() or target.is_symlink():
        expected = set(known_files) | {"manifest.json"}
        actual = {file.relative_to(target).as_posix() for file in target.rglob("*") if not file.is_dir()}
        if target.is_symlink() or expected != actual or safe_bytes(target / "manifest.json") != manifest_raw or any(
                safe_bytes(target / name, 2 * MAX_INPUT) != old for name, old in known_files.items()):
            raise ValueError("Existing PR43 evidence archive differs")
    else:
        with TemporaryDirectory(prefix=".pr43-archive-", dir=dest) as scratch:
            stage = Path(scratch) / "archive"
            stage.mkdir()
            for name, contents in (known_files | {"manifest.json": manifest_raw}).items():
                file = stage / name
                file.parent.mkdir(parents=True, exist_ok=True)
                with file.open("xb") as stream:
                    stream.write(contents)
                    stream.flush()
                    os.fsync(stream.fileno())
                file.chmod(0o444)
            stage.rename(target)
    return dict(status="ARCHIVED", archive=str(target), manifest_sha256=sha256(manifest_raw).hexdigest(),
                phase26_manifest_sha256=batch_sha.lower(), month=receipt["month"], market_http_requests=0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--synthetic", action="store_true")
    parser.add_argument("--test-root", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("build")
    create.add_argument("--input", required=True, type=Path, help="Already authenticated exchange/provider packet JSON")
    check = sub.add_parser("verify-pack")
    check.add_argument("pack", type=Path)
    check.add_argument("--manifest-sha256", required=True)
    check.add_argument("--after-append", action="store_true")
    save = sub.add_parser("archive")
    save.add_argument("pack", type=Path)
    save.add_argument("--manifest-sha256", required=True)
    save.add_argument("--dest", type=Path, required=True)
    save.add_argument("--phase26-tool", type=Path, default=ROOT / "scripts/backup_phase26.py")
    save.add_argument("--phase26-batch", type=Path, required=True)
    save.add_argument("--phase26-manifest-sha256", required=True)
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", args.run_id):
        parser.error("Invalid run ID")
    if args.synthetic != bool(args.test_root):
        parser.error("Synthetic operations require a separate temporary test root")
    root = args.test_root.resolve(strict=True) if args.test_root else OUT
    if (args.synthetic and root.is_relative_to(ROOT)) or root.resolve() != root:
        parser.error("Unsafe test or report root")
    with forbid_http() as audit:
        try:
            store = RunStore(root / args.run_id, synthetic=args.synthetic)
            with writer_lock(store.path):
                if args.command == "build":
                    result = build_pack(store, parse_json(safe_bytes(args.input, MAX_INPUT)))
                elif args.command == "verify-pack":
                    _, result = verify_pack(store, args.pack, args.manifest_sha256, committed=args.after_append)
                    if args.after_append:
                        result["phase26"] = backup_handoff(store.path.name, result["month"], result["commit_sha256"])
                else:
                    result = archive(store, args.pack, args.manifest_sha256, args.dest, phase26_tool=args.phase26_tool,
                                     batch=args.phase26_batch, batch_sha=args.phase26_manifest_sha256)
            if audit["market_http_requests"]:
                raise ValueError("An offline PR43 pack operation attempted network access")
            print(json.dumps(result | audit, ensure_ascii=False))
            return 0
        except (ValueError, OSError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
            print(json.dumps(dict(status="ERROR", error=str(exc)) | audit, ensure_ascii=False))
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
