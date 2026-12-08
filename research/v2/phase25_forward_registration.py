"""Offline RFC 3161 trust and scheduling for the PR43 launch."""
from datetime import datetime, timezone
from hashlib import sha256
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory

from research.v2.phase25_forward_ledger import canonical

PROOF_FILES = ("lock.tsq", "lock.tsr", "cacert.pem", "tsa.crt")
PROOF_DIR = "timestamp"
ACTIVATION = "activation.json"
DIGEST = re.compile(r"[a-f0-9]{64}")
DEFAULT_DATES = ("2026-12-31", "2027-01-29", "2027-02-26")
MAX_PROOF_BYTES = 1024 * 1024


def exact_json(data):
    return canonical(data).removesuffix(b"\n")


def schedule(warmup_date, fork_date, first_month_end):
    from research.v2.phase25_turnover_forward import MIN_DATE, check_day, month_number

    dates = [check_day(d) for d in (warmup_date, fork_date, first_month_end)]
    if dates[0] <= MIN_DATE or any(month_number(a) + 1 != month_number(b) for a, b in zip(dates, dates[1:])):
        raise ValueError("Preparation, fork and first observation end must be consecutive forward month ends")
    return dict(warmup_date=dates[0], fork_date=dates[1], first_month_end=dates[2])


def missing_registration_inputs(config):
    from research.v2.phase25_turnover_forward import SOURCE_ROLES

    missing = []
    if (not isinstance(config.get("sources"), dict) or set(config["sources"]) != set(SOURCE_ROLES)
            or any(not isinstance(v, str) or not v.strip() for v in config["sources"].values())):
        missing.append("sources")
    for key in ("bank_industry", "packet_public_key_pem"):
        if not isinstance(config.get(key), str) or not config[key].strip():
            missing.append(key)
    packet_key = config.get("packet_public_key_pem", "")
    if ("packet_public_key_pem" not in missing and
            (not packet_key.strip().startswith("-----BEGIN PUBLIC KEY-----")
             or not packet_key.strip().endswith("-----END PUBLIC KEY-----"))):
        missing.append("packet_public_key_pem")
    for key in ("warmup_sha256", "tsa_ca_sha256"):
        if not isinstance(config.get(key), str) or not DIGEST.fullmatch(config[key]):
            missing.append(key)
    return missing


def openssl(*args, verification=False):
    command = shutil.which("openssl")
    if not command:
        raise ValueError("OpenSSL 3 is required for RFC 3161 operations")
    env = os.environ | {"LC_ALL": "C"}
    if verification or (len(args) > 1 and args[:2] == ("ts", "-query")):
        env["OPENSSL_CONF"] = os.devnull
    result = subprocess.run([command, *map(str, args)], env=env, capture_output=True, timeout=30, check=False)
    if result.returncode:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise ValueError(f"OpenSSL RFC 3161 operation failed: {detail}")
    return result.stdout


def safe_bytes(path, maximum=MAX_PROOF_BYTES):
    path = Path(path)
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or path.is_symlink() or info.st_nlink != 1
            or info.st_size > maximum):
        raise ValueError(f"Blocked unsafe or oversized evidence file: {path.name}")
    raw = path.read_bytes()
    if not raw or len(raw) > maximum:
        raise ValueError(f"Empty or oversized evidence file: {path.name}")
    return raw


def read_proof(directory):
    directory = Path(directory)
    if directory.is_symlink() or directory.resolve() != directory.absolute():
        raise ValueError("Linked timestamp evidence directory")
    return {name: safe_bytes(directory / name) for name in PROOF_FILES}


def verify_timestamp(raw_lock, proof, trusted_ca, *, openssl_time=None):
    """Verify nonce, SHA-256 imprint and signed chain against the pinned root offline."""
    if set(proof) != set(PROOF_FILES) or not DIGEST.fullmatch(trusted_ca or ""):
        raise ValueError("Complete RFC 3161 evidence and a pinned CA SHA-256 are required")
    if sha256(proof["cacert.pem"]).hexdigest() != trusted_ca or proof["cacert.pem"].count(
            b"-----BEGIN CERTIFICATE-----") != 1:
        raise ValueError("RFC 3161 CA certificate differs from the independently pinned root")
    with TemporaryDirectory(prefix="pr43-rfc3161-") as directory:
        root = Path(directory)
        for name, blob in proof.items():
            (root / name).write_bytes(blob)
        lock = root / "lock.json"
        lock.write_bytes(raw_lock)
        response = root / "lock.tsr"
        description = openssl("ts", "-reply", "-in", response, "-text", verification=True).decode("ascii")
        if not re.search(r"^Hash Algorithm: sha256\s*$", description, re.MULTILINE | re.IGNORECASE):
            raise ValueError("RFC 3161 message imprint must use SHA-256")
        stamp_match = re.search(r"^Time stamp: (\w+ +\d{1,2} \d{2}:\d{2}:\d{2})(?:\.(\d+))? (\d{4}) GMT\s*$",
                                description, re.MULTILINE)
        if not stamp_match:
            raise ValueError("Invalid RFC 3161 UTC time")
        seconds, fraction, year = stamp_match.groups()
        stamped = datetime.strptime(f"{seconds} {year}", "%b %d %H:%M:%S %Y").replace(
            tzinfo=timezone.utc, microsecond=int((fraction or "").ljust(6, "0")[:6]))
        if stamped > (openssl_time or datetime.now(timezone.utc)):
            raise ValueError("RFC 3161 time is in the future")
        query = root / "lock.tsq"
        query_text = openssl("ts", "-query", "-in", query, "-text", verification=True).decode("ascii")
        if not re.search(r"^Nonce: (?!unspecified)\S+\s*$", query_text, re.MULTILINE | re.IGNORECASE):
            raise ValueError("RFC 3161 request nonce is required")
        empty_ca_path = root / "untrusted-defaults-disabled"
        empty_ca_path.mkdir()
        flags = ("ts", "-verify", "-in", response, "-CAfile", root / "cacert.pem", "-CApath", empty_ca_path,
                 "-untrusted", root / "tsa.crt", "-check_ss_sig", "-auth_level", "2",
                 "-attime", str(int(stamped.timestamp())))
        openssl(*flags, "-data", lock, verification=True)
        openssl(*flags, "-queryfile", query, verification=True)
    return dict(issued_at_utc=stamped.isoformat(), lock_sha256=sha256(raw_lock).hexdigest(),
                receipt_sha256=sha256(proof["lock.tsr"]).hexdigest(),
                files={name: sha256(blob).hexdigest() for name, blob in sorted(proof.items())})


def checked_activation(store, locked):
    from research.v2.phase25_turnover_forward import CN, MIN_DATE

    config = locked["config"]
    missing = missing_registration_inputs(config)
    if missing:
        raise ValueError(f"Independent registration inputs missing: {', '.join(missing)}")
    raw_lock = safe_bytes(store.path / "lock.json")
    if raw_lock != exact_json(locked):
        raise ValueError("The immutable lock is not canonical or was modified")
    result = verify_timestamp(raw_lock, read_proof(store.path / PROOF_DIR), config["tsa_ca_sha256"])
    stamped = datetime.fromisoformat(result["issued_at_utc"]).astimezone(CN)
    if not MIN_DATE < stamped.date().isoformat() <= config["launch"]["schedule"]["warmup_date"]:
        raise ValueError("Verified TSA time is outside the prospective registration window")
    return dict(result, formal=True, registration_status="REGISTERED", method="RFC3161",
                protocol_sha256=locked["protocol_sha256"], market_http_requests=0)


def registration_status(store, locked):
    path = store.path / ACTIVATION
    if not path.exists() and not path.is_symlink():
        return "DRAFT", None
    recorded = store.read(ACTIVATION)
    expected = checked_activation(store, locked)
    if recorded != expected:
        raise ValueError("Immutable RFC 3161 activation differs from the verified evidence")
    return "REGISTERED", expected["issued_at_utc"]
