#!/usr/bin/env bash
# Local loop: build, run the workload for SECONDS (default 240), collect
# logs and SDK output into a fresh directory, and list assertions that
# would fail in a run.
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
secs=${1:-240}
out=${OUT:-/tmp/nixdroid-local-$(date +%s)}
mkdir -p "$out"
cd "$here/config"
export COMPOSE_FILE=docker-compose.yaml:docker-compose.coverage.yaml
docker compose build -q
docker compose down -v >/dev/null 2>&1 || true
docker compose up -d
timeout 600 docker compose exec -T driver /opt/antithesis/test/v1/main/first_start_workload
sleep "$secs"
docker compose logs driver > "$out/driver.log" 2>&1
docker compose logs device > "$out/device.log" 2>&1
docker compose cp driver:/tmp/sdk.jsonl "$out/sdk.jsonl"
docker compose cp device:/data/sdk.jsonl "$out/sdk-device.jsonl" || true
docker compose stop >/dev/null
echo "evidence in $out"
jq -rs '[.[].antithesis_assert // empty] | group_by(.message)[]
  | select(if .[0].assert_type == "sometimes" then any(.hit and .condition) | not
           else any(.hit and (.condition | not)) or (.[0].must_hit and (any(.hit) | not)) end)
  | "\(.[0].display_type)\t\(.[0].message)"' "$out"/sdk*.jsonl
