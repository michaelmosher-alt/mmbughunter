#!/bin/sh
# Local loop: start the deployment, run the first test command, let the
# workload run for ${1:-300} seconds, then copy the driver's SDK output and
# logs to a fresh directory under local-runs/.
set -u
cd "$(dirname "$0")/../config"
export COMPOSE_FILE=docker-compose.yaml:docker-compose.coverage.yaml
out=../local-runs/$(date +%Y%m%d-%H%M%S); mkdir -p "$out"
docker compose down -v >/dev/null 2>&1
docker compose up -d &&
timeout 900 docker compose exec -T driver /opt/antithesis/test/v1/main/first_start_workload &&
timeout 600 sh -c 'until docker compose exec -T driver grep -qs antithesis_setup /tmp/sdk.jsonl; do sleep 5; done' &&
sleep "${1:-300}"
docker compose cp driver:/tmp/sdk.jsonl "$out/sdk.jsonl"
docker compose logs --no-color > "$out/compose.log" 2>&1
docker compose stop
echo "local run output: $out"
jq -rs '[.[].antithesis_assert // empty] | group_by(.message)[]
  | select(if .[0].assert_type == "sometimes" then any(.hit and .condition) | not
           else any(.hit and (.condition | not)) or (.[0].must_hit and (any(.hit) | not)) end)
  | "WOULD FAIL\t\(.[0].display_type)\t\(.[0].message)"' "$out/sdk.jsonl"
