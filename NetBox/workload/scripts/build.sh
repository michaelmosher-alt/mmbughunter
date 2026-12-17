#!/bin/sh
# Build every image the deployment names.
set -eu
cd "$(dirname "$0")/.."
docker build -f netbox/Dockerfile -t netbox-antithesis:latest .
docker build -f postgres/Dockerfile -t netbox-postgres:latest .
docker build -f driver/Dockerfile -t netbox-driver:latest .
