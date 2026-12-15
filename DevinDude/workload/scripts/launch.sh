#!/usr/bin/env bash
# Build, validate and launch the nix-android workload on Antithesis.
# Usage: scripts/launch.sh MAX_COMPUTE_HOURS
# 24 compute hours on the standard tier (48 cores) is about 30 minutes.
set -euo pipefail
hours=${1:?usage: launch.sh MAX_COMPUTE_HOURS}
here=$(cd "$(dirname "$0")/.." && pwd)
repo=321707a  # upstream nix-android main at test time
cd "$here/config"
unset COMPOSE_FILE
docker compose build -q
docker compose down -v >/dev/null 2>&1 || true
snouty validate "$here/config"
snouty launch --launcher basic_test --config "$here/config" \
  --fault-tolerance high_availability \
  --fault-exclusions '^driver$' \
  --max-compute-hours "$hours" \
  --performance-tier standard \
  --param attrs.workload=nixdroid \
  --param attrs.sut_commit="$repo" \
  --param attrs.plugin_version=0.3.0
