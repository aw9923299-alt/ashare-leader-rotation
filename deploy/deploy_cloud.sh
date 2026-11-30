#!/usr/bin/env bash
set +x
set -euo pipefail

fail() {
    printf 'Deployment stopped at %s.\n' "$1" >&2
    exit 1
}

run_step() {
    local stage=$1
    shift
    "$@" >/dev/null 2>&1 || fail "$stage"
}

repo=/opt/ashare-leader-rotation
cd -- "$repo" 2>/dev/null || fail repository_directory
[[ $(pwd -P) == "$repo" && $(git rev-parse --show-toplevel 2>/dev/null) == "$repo" ]] || fail repository_root
[[ $(git symbolic-ref --quiet --short HEAD 2>/dev/null) == main ]] || fail main_checkout
run_step tracked_changes git diff --quiet HEAD --
tracked_runtime=$(git ls-files -- .env deploy-runtime/ 2>/dev/null) || fail runtime_paths_tracked
[[ -z $tracked_runtime ]] || fail runtime_paths_tracked
run_step env_ignore git check-ignore --quiet -- .env
run_step runtime_ignore git check-ignore --quiet -- deploy-runtime/

run_step sqlite_hot_backup bash backup-sqlite.sh
run_step fetch_main git fetch origin main
incoming_runtime=$(git ls-tree --name-only FETCH_HEAD -- .env deploy-runtime 2>/dev/null) || fail incoming_runtime_paths
[[ -z $incoming_runtime ]] || fail incoming_runtime_paths
run_step pull_main git pull --ff-only origin main

export SHADOW_COCKPIT_BIND_IP=127.0.0.1
run_step compose_config docker compose config --quiet
if ! docker compose config --format json 2>/dev/null | python3 -c '
import json, sys
ports = json.load(sys.stdin)["services"]["cockpit"].get("ports", [])
sys.exit(not (len(ports) == 1 and ports[0].get("host_ip") == "127.0.0.1"
              and str(ports[0].get("published")) == "8000" and ports[0].get("target") == 8000
              and ports[0].get("protocol", "tcp") == "tcp"))
' >/dev/null 2>&1; then fail compose_loopback_port; fi
run_step cockpit_build docker compose build cockpit
run_step cockpit_restart docker compose up -d cockpit
run_step worker_healthcheck docker compose run --rm --no-deps worker Healthcheck
sidecar=$(docker compose run --rm --no-deps worker SyncSidecar 2>/dev/null) || fail worker_sidecar_sync

container=$(docker compose ps -q cockpit 2>/dev/null) || fail cockpit_container
[[ $container =~ ^[0-9a-f]+$ ]] || fail cockpit_container
state=$(docker inspect --format '{{.State.Status}}' "$container" 2>/dev/null) || fail cockpit_state
[[ $state == running ]] || fail cockpit_state
binding=$(docker inspect --format '{{range (index .NetworkSettings.Ports "8000/tcp")}}{{println .HostIp .HostPort}}{{end}}' "$container" 2>/dev/null) || fail cockpit_listener
[[ $binding == '127.0.0.1 8000' ]] || fail cockpit_listener
if ! ss -H -ltn 'sport = :8000' 2>/dev/null | awk '$4 != "127.0.0.1:8000" { exit 1 }'; then
    fail host_listener
fi
run_step loopback_health curl --fail --silent --max-time 10 --retry 4 http://127.0.0.1:8000/api/v1/health

revision=$(git rev-parse --verify HEAD 2>/dev/null) || fail deployed_commit
[[ $revision =~ ^[0-9a-f]{40}$ ]] || fail deployed_commit
if ! printf '%s\n' "$sidecar" | python3 -c '
from datetime import date
import json, sys
row = json.loads(sys.stdin.read().strip().splitlines()[-1])
assert row["state"] == "synced"
latest = date.fromisoformat(row["latest_session"]).isoformat()
coverage = date.fromisoformat(row["last_verified_day"]).isoformat()
print("latest_session=" + latest)
print("sidecar_etf_coverage_day=" + coverage)
' 2>/dev/null; then fail sidecar_status; fi
printf 'commit=%s\ncockpit=running\nhealthcheck=ok\nsidecar=synced\nlisten=127.0.0.1:8000\n' "$revision"
