"""Phase 20 offline entry points and protected-file fingerprints."""
import hashlib
import json
import os
import subprocess
from pathlib import Path

from scripts.run_phase5a_multi_shadow import forbid_http

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / "reports/phase20_lake_and_extremes"
FROZEN = {
    "engine.py": "090dc7f92ca6f90f4e76ad07a5606dfbbac7a044e87ab572215dce54d38bda80",
    "offline/engine.js": "26094e36ba5c79a243cce72fa5604e723fd485f851da237360b6228bc05ef945",
}
BASE = "bb7a14b65695482b89f8b5eefd0cb7d9c8e5cd9f"
PROTECTED = (*FROZEN, "engine_integrity.json", "policy.json", "inputs.py", "offline/input.js",
             "deploy/requirements-cloud.txt", "backend/requirements-api.txt", "docker-compose.yml")
SQLITE = {"shadow_v7a.sqlite3", "wallet_user.sqlite3", "observer_v15.sqlite3"}


def digest(path):
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def load(path):
    return json.loads(path.read_bytes())


def dump(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8", newline="\n") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")
    os.replace(temp, path)


def capture(repo=ROOT):
    files = subprocess.check_output(
        ["git", "ls-tree", "-r", "--name-only", "-z", BASE, "reports", "backend"], cwd=repo
    ).decode("utf-8").split("\0")
    paths = set(PROTECTED) | {p for p in files if p.startswith(("reports/", "backend/openapi"))}
    paths.update(p.relative_to(repo).as_posix() for p in (repo / "backend").glob("openapi*.json"))
    result = {p: digest(repo / p) for p in sorted(paths)}
    for root in (repo, repo.with_name("ashare-leader-rotation")):
        for prefix in (root, root / "data", root / "reports/phase7a_service_shadow"):
            for name in SQLITE:
                for folder in (prefix, prefix / "wallet", prefix / "observer_v15"):
                    p = folder / name
                    result[f"{root.name}/{p.relative_to(root).as_posix()}"] = digest(p) if p.is_file() else None
    if any(result[name] != sha for name, sha in FROZEN.items()):
        raise ValueError("Frozen engine identity differs")
    return result


def validate_after(before, network, repo=ROOT):
    after = capture(repo)
    if before != after or network["attempts"]:
        changes = [k for k in before.keys() | after.keys() if before.get(k) != after.get(k)]
        raise RuntimeError(f"Phase 20 integrity failure: {changes}, network attempts={network['attempts']}")
    return after
