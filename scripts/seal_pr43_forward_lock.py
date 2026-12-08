#!/usr/bin/env python3
"""Create an immutable PR43 draft, request an RFC 3161 stamp, or activate offline."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.app.services.phase19_offline import forbid_http
from research.pit.pit_dataset import writer_lock
from research.v2.phase25_forward_registration import (ACTIVATION, DEFAULT_DATES, MAX_PROOF_BYTES, PROOF_DIR,
                                                        checked_activation, missing_registration_inputs, openssl,
                                                        read_proof, safe_bytes, schedule, verify_timestamp)
from research.v2.phase25_turnover_forward import BASE, OUT, ROOT, WAITING, RunStore


def json_config(path):
    if path is None:
        return {}
    result = json.loads(safe_bytes(path))
    if not isinstance(result, dict) or "launch" in result:
        raise ValueError("Launch schedule and Git commit are supplied by init-formal")
    return result


def git_head():
    check = subprocess.run(["git", "-C", str(ROOT), "merge-base", "--is-ancestor", BASE, "HEAD"],
                           capture_output=True, timeout=15)
    if check.returncode:
        raise ValueError("Git HEAD does not contain the historical PR43 baseline")
    return subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True, timeout=15).strip()


def init_formal(store, config, dates):
    launch = dict(git_head=git_head(), schedule=schedule(*dates), method="RFC3161")
    status = store.lock(config | {"launch": launch})
    path = store.path / "lock.json"
    path.chmod(0o444)
    locked = store.configuration()
    return status | dict(lock_path=str(path), lock_sha256=sha256(safe_bytes(path)).hexdigest(),
                         git_head=launch["git_head"], schedule=launch["schedule"],
                         missing_registration_inputs=missing_registration_inputs(locked["config"]))


def request_timestamp(url, query):
    """The only outbound operation. Transmit a digest and nonce in an RFC 3161 query."""
    from urllib.parse import urlsplit
    from urllib.request import HTTPRedirectHandler, Request, build_opener

    endpoint = urlsplit(url)
    if endpoint.scheme != "https" or not endpoint.hostname or endpoint.username or endpoint.password or endpoint.fragment:
        raise ValueError("RFC 3161 TSA endpoint must be an HTTPS URL without credentials")

    class NoRedirect(HTTPRedirectHandler):
        def redirect_request(self, *args, **kwargs):
            return None

    request = Request(url, data=query, headers={"Content-Type": "application/timestamp-query",
                                                "Accept": "application/timestamp-reply"}, method="POST")
    with build_opener(NoRedirect()).open(request, timeout=30) as response:
        if response.headers.get_content_type() != "application/timestamp-reply":
            raise ValueError("TSA did not return an RFC 3161 response")
        body = response.read(MAX_PROOF_BYTES + 1)
    if not body or len(body) > MAX_PROOF_BYTES:
        raise ValueError("Empty or oversized RFC 3161 response")
    return body


def stamp(store, *, url, ca_cert, tsa_cert):
    with writer_lock(store.path):
        locked = store.configuration()
        config = locked["config"]
        missing = missing_registration_inputs(config)
        if missing:
            raise ValueError(f"Independent registration inputs missing: {', '.join(missing)}")
        if config.get("launch", {}).get("method") != "RFC3161":
            raise ValueError("Timestamp acquisition requires an init-formal lock")
        raw = safe_bytes(store.path / "lock.json")
        ca, tsa = safe_bytes(ca_cert), safe_bytes(tsa_cert)
        if sha256(ca).hexdigest() != config["tsa_ca_sha256"]:
            raise ValueError("CA supplied to stamp-tsa does not match the registered fingerprint")
        destination = store.path / PROOF_DIR
        if destination.exists() or destination.is_symlink():
            checked = verify_timestamp(raw, read_proof(destination), config["tsa_ca_sha256"])
            return dict(status="STAMP_ALREADY_SAVED", formal=store.registration(locked)[0] == "REGISTERED",
                        evidence_dir=str(destination), **checked)
        with TemporaryDirectory(prefix=".tsa-", dir=store.path) as scratch:
            stage = Path(scratch) / PROOF_DIR
            stage.mkdir()
            query_file = stage / "lock.tsq"
            openssl("ts", "-query", "-data", store.path / "lock.json", "-sha256", "-cert", "-out", query_file)
            query = safe_bytes(query_file)
            proof = {"lock.tsq": query, "lock.tsr": request_timestamp(url, query), "cacert.pem": ca, "tsa.crt": tsa}
            with forbid_http():
                checked = verify_timestamp(raw, proof, config["tsa_ca_sha256"])
            for name, blob in proof.items():
                if name != "lock.tsq":
                    (stage / name).write_bytes(blob)
            stage.rename(destination)
        return dict(status="STAMP_SAVED", formal=False, evidence_dir=str(destination), **checked)


def activate(store):
    with writer_lock(store.path):
        locked = store.configuration()
        if locked["config"].get("launch", {}).get("method") != "RFC3161":
            raise ValueError("RFC 3161 activation requires an init-formal lock")
        proof = checked_activation(store, locked)
        path = store.path / ACTIVATION
        if path.is_symlink() or path.exists():
            if store.read(ACTIVATION) != proof:
                raise ValueError("Immutable activation conflicts with the verified timestamp")
        else:
            store.publish(ACTIVATION, proof)
        for file in (path, store.path / "lock.json"):
            file.chmod(0o444)
        return proof | {"status": WAITING}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    init = commands.add_parser("init-formal")
    init.add_argument("--config", type=Path)
    for flag, default in zip(("--warmup-date", "--fork-date", "--first-month-end"), DEFAULT_DATES, strict=True):
        init.add_argument(flag, default=default)
    acquire = commands.add_parser("stamp-tsa")
    acquire.add_argument("--tsa-url", default="https://freetsa.org/tsr")
    acquire.add_argument("--ca-cert", type=Path, required=True)
    acquire.add_argument("--tsa-cert", type=Path, required=True)
    commands.add_parser("verify-and-activate")
    args = parser.parse_args(argv)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", args.run_id) or OUT.resolve() != OUT:
        parser.error("Unsafe run ID or report root")
    audit = {"market_http_requests": 0}
    try:
        store = RunStore(OUT / args.run_id)
        if args.command == "stamp-tsa":
            result = stamp(store, url=args.tsa_url, ca_cert=args.ca_cert, tsa_cert=args.tsa_cert)
        else:
            with forbid_http() as audit:
                result = (init_formal(store, json_config(args.config),
                                      (args.warmup_date, args.fork_date, args.first_month_end))
                          if args.command == "init-formal" else activate(store))
                if audit["market_http_requests"]:
                    raise ValueError("Offline registration attempted network access")
        print(json.dumps(result | audit, ensure_ascii=False))
        return 0
    except (ValueError, OSError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError) as exc:
        print(json.dumps(dict(status="ERROR", error=str(exc)) | audit, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
