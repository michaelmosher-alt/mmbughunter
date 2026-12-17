#!/bin/sh
# Build, validate and launch an Antithesis run.
# Usage: scripts/launch.sh <max-compute-hours> [description] [tier: standard|fast|turbo]
set -eu
hours=$1; desc=${2:-"NetBox v4.7.7 workload"}; tier=${3:-standard}
cd "$(dirname "$0")/.."
scripts/build.sh
# Remove any leftover local project (validate refuses to reuse one).
COMPOSE_FILE=config/docker-compose.yaml:config/docker-compose.coverage.yaml docker compose down -v >/dev/null 2>&1 || true
snouty validate config
snouty launch --config config \
  --max-compute-hours "$hours" \
  --performance-tier "$tier" \
  --fault-tolerance high_availability \
  --fault-exclusions '^driver$' \
  --description "$desc" \
  --param attrs.sut=netbox --param attrs.sut_version=v4.7.7 \
  --param attrs.plugin_version=0.3.0
